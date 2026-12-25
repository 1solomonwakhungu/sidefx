"""Ground-truth session side-effects receipt renderer and Claude Code Stop hook setup."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sidefx.config import CONFIG_FILENAME, ConfigError, SidefxConfig, load_config
from sidefx.journal import ActionRecord, ActionStatus, Journal, resolve_db_path
from sidefx.reconcilers.base import parse_summary_meta, sanitize_text
from sidefx.session import resolve_session_id

DEFAULT_CLAUDE_SETTINGS_PATH = Path(".claude") / "settings.json"
DEFAULT_STOP_HOOK_COMMAND = "sidefx hook claude-code"


def _md_code(text: str) -> str:
    """Wrap sanitized text in a Markdown inline code span safely even if it contains backticks."""
    safe = sanitize_text(text)
    if "`" not in safe:
        return f"`{safe}`"
    longest = max(len(m.group(0)) for m in re.finditer(r"`+", safe))
    fence = "`" * (longest + 1)
    if safe.startswith("`") or safe.endswith("`"):
        return f"{fence} {safe} {fence}"
    return f"{fence}{safe}{fence}"


def _clean_record_summary(record: ActionRecord) -> str:
    display, _ = parse_summary_meta(record.summary)
    return sanitize_text(display) if display else ""


@dataclass(frozen=True, slots=True)
class ReceiptData:
    """Immutable snapshot of journaled side effects loaded strictly read-only."""

    db_path: Path
    journal_exists: bool
    session_id: str | None
    actions: tuple[ActionRecord, ...]
    counts: dict[ActionStatus, int]
    other_sessions_unresolved_count: int = 0

    @property
    def total(self) -> int:
        return len(self.actions)

    @property
    def confirmed(self) -> tuple[ActionRecord, ...]:
        return tuple(a for a in self.actions if a.status == ActionStatus.CONFIRMED)

    @property
    def reconciled(self) -> tuple[ActionRecord, ...]:
        return tuple(a for a in self.actions if a.status == ActionStatus.RECONCILED)

    @property
    def failed(self) -> tuple[ActionRecord, ...]:
        return tuple(a for a in self.actions if a.status == ActionStatus.FAILED)

    @property
    def unknown(self) -> tuple[ActionRecord, ...]:
        """Return both ``unknown`` and ``pending`` unresolved actions."""
        return tuple(
            a for a in self.actions if a.status in (ActionStatus.UNKNOWN, ActionStatus.PENDING)
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a machine-readable JSON dictionary."""
        return {
            "db_path": str(self.db_path),
            "journal_exists": self.journal_exists,
            "session_id": self.session_id,
            "total": self.total,
            "counts": {s.value: self.counts[s] for s in ActionStatus},
            "unresolved_count": (
                self.counts[ActionStatus.UNKNOWN] + self.counts[ActionStatus.PENDING]
            ),
            "other_sessions_unresolved_count": self.other_sessions_unresolved_count,
            "groups": {
                "confirmed": [a.to_dict() for a in self.confirmed],
                "reconciled": [a.to_dict() for a in self.reconciled],
                "failed": [a.to_dict() for a in self.failed],
                "unknown": [a.to_dict() for a in self.unknown],
            },
            "actions": [a.to_dict() for a in self.actions],
        }


def load_receipt_data(
    db_path: Path,
    *,
    session_id: str | None = None,
) -> ReceiptData:
    """Load side-effects receipt rows strictly read-only without creating missing DBs."""
    if not db_path.exists():
        return ReceiptData(
            db_path=db_path,
            journal_exists=False,
            session_id=session_id,
            actions=(),
            counts={s: 0 for s in ActionStatus},
            other_sessions_unresolved_count=0,
        )

    with Journal.open_readonly(db_path) as journal:
        actions = tuple(
            journal.list_actions(
                session_id=session_id,
                descending=False,
            )
        )
        other_unresolved = 0
        if session_id is not None:
            all_unresolved = journal.list_actions(
                status=(ActionStatus.PENDING, ActionStatus.UNKNOWN),
                descending=False,
            )
            other_unresolved = sum(1 for a in all_unresolved if a.session_id != session_id)
    # Derive counts directly from the single snapshot of `actions` so counts and rows
    # are always 100% consistent even under concurrent writes!
    counts: dict[ActionStatus, int] = {s: 0 for s in ActionStatus}
    for action in actions:
        counts[action.status] += 1

    return ReceiptData(
        db_path=db_path,
        journal_exists=True,
        session_id=session_id,
        actions=actions,
        counts=counts,
        other_sessions_unresolved_count=other_unresolved,
    )


# uv: <cache>/archive-v0/<id>/bin/sidefx. pipx run: ~/.cache/pipx, ~/Library/Caches/pipx or
# ~/.local/pipx/.cache.
_TOOL_CACHE_PATTERN = (
    r"/(?:archive|builds|environments)-v\d+/[^./][^/]*/(?:bin|Scripts)/"
    r"|/(?:\.cache|Caches)/pipx/|/pipx/\.cache/"
)


def running_from_tool_cache(executable: str) -> bool:
    """Tell a permanent install from the throwaway environment of ``uvx`` or ``pipx run``."""
    return re.search(_TOOL_CACHE_PATTERN, executable) is not None


def find_installed_sidefx() -> str | None:
    """Return the ``sidefx`` on PATH that a later shell or hook will also find."""
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        found = shutil.which("sidefx", path=folder) if folder else None
        if found and not running_from_tool_cache(Path(found).as_posix()):
            return found
    return None


def render_receipt_markdown(data: ReceiptData, *, max_rows: int | None = None) -> str:
    """Render a compact, human-scannable Markdown receipt strictly from journal rows.

    ``max_rows`` keeps only the newest rows of each section and says how many were left out.

    All untrusted journal fields (action_id, target, result_ref, error, summary) are
    sanitized and wrapped in inline code spans so external strings cannot inject
    Markdown links, images, or fake headings when consumed by an AI model or terminal.
    """
    session_label = _md_code(data.session_id) if data.session_id else "`all`"
    lines = [
        "## sidefx Session Receipt",
        f"- **Session:** {session_label}",
        f"- **Journal:** {_md_code(str(data.db_path))}",
    ]

    if not data.journal_exists:
        lines.append("- **Totals:** 0 actions (no journal database found).")
        return "\n".join(lines)

    unresolved = len(data.unknown)
    pending_count = data.counts[ActionStatus.PENDING]
    unknown_label = (
        f"{unresolved} unknown ({pending_count} pending)"
        if pending_count > 0
        else f"{unresolved} unknown"
    )
    lines.append(
        f"- **Totals:** {data.total} total ("
        f"{len(data.confirmed)} confirmed, "
        f"{len(data.reconciled)} reconciled, "
        f"{len(data.failed)} failed, "
        f"{unknown_label})"
    )

    if data.total == 0:
        lines.append("")
        lines.append("_No side effects recorded._")
        if data.other_sessions_unresolved_count > 0:
            lines.append("")
            lines.append(
                f"> **Warning:** {data.other_sessions_unresolved_count} unresolved "
                "(`pending`/`unknown`) action(s) exist in other session(s). "
                "Run `sidefx report --all` or `sidefx status --status pending --status unknown`."
            )
        return "\n".join(lines)

    sections: tuple[tuple[str, tuple[ActionRecord, ...], bool], ...] = (
        ("Confirmed", data.confirmed, False),
        ("Reconciled", data.reconciled, False),
        ("Failed", data.failed, False),
        ("Unknown / Unresolved", data.unknown, True),
    )

    for heading, records, is_unresolved in sections:
        if not records:
            continue
        lines.append("")
        lines.append(f"### {heading} ({len(records)})")
        hidden = max(0, len(records) - max_rows) if max_rows is not None else 0
        if hidden:
            scope = f"--session-id {shlex.quote(data.session_id)}" if data.session_id else "--all"
            lines.append(
                f"- ... {hidden} older not shown; run {_md_code(f'sidefx report {scope}')}"
            )
        for rec in records[hidden:]:
            parts = [
                _md_code(rec.action_id),
                _md_code(rec.surface.value),
                _md_code(rec.tool_name),
                f"target {_md_code(rec.target)}",
            ]
            if is_unresolved:
                parts.insert(1, f"[{rec.status.value}]")

            line = "- " + " · ".join(parts)
            if rec.result_ref:
                line += f" -> {_md_code(rec.result_ref)}"
            elif rec.error:
                line += f" — error: {_md_code(rec.error)}"
            else:
                clean_sum = _clean_record_summary(rec)
                if clean_sum:
                    line += f" — {_md_code(clean_sum)}"

            if is_unresolved:
                line += f" (marker: {_md_code(rec.marker)})"
            lines.append(line)

    if data.other_sessions_unresolved_count > 0:
        lines.append("")
        lines.append(
            f"> **Warning:** {data.other_sessions_unresolved_count} unresolved "
            "(`pending`/`unknown`) action(s) exist in other session(s). "
            "Run `sidefx report --all` or `sidefx status --status pending --status unknown`."
        )

    return "\n".join(lines)


def render_receipt_text(data: ReceiptData) -> str:
    """Render a compact plain-text receipt strictly from journal rows."""
    session_label = sanitize_text(data.session_id) if data.session_id else "all"
    lines = [
        "sidefx Session Receipt",
        f"Session: {session_label}",
        f"Journal: {sanitize_text(str(data.db_path))}",
    ]

    if not data.journal_exists:
        lines.append("Totals: 0 actions (no journal database found).")
        return "\n".join(lines)

    unresolved = len(data.unknown)
    pending_count = data.counts[ActionStatus.PENDING]
    unknown_label = (
        f"{unresolved} unknown ({pending_count} pending)"
        if pending_count > 0
        else f"{unresolved} unknown"
    )
    lines.append(
        f"Totals: {data.total} total ("
        f"{len(data.confirmed)} confirmed, "
        f"{len(data.reconciled)} reconciled, "
        f"{len(data.failed)} failed, "
        f"{unknown_label})"
    )

    if data.total == 0:
        lines.append("No side effects recorded.")
        if data.other_sessions_unresolved_count > 0:
            lines.append(
                f"WARNING: {data.other_sessions_unresolved_count} unresolved "
                "(pending/unknown) action(s) exist in other session(s). "
                "Run `sidefx report --all` or `sidefx status --status pending --status unknown`."
            )
        return "\n".join(lines)

    sections: tuple[tuple[str, tuple[ActionRecord, ...], bool], ...] = (
        ("Confirmed", data.confirmed, False),
        ("Reconciled", data.reconciled, False),
        ("Failed", data.failed, False),
        ("Unknown / Unresolved", data.unknown, True),
    )

    for heading, records, is_unresolved in sections:
        if not records:
            continue
        lines.append("")
        lines.append(f"{heading} ({len(records)}):")
        for rec in records:
            status_tag = f"[{rec.status.value}] " if is_unresolved else ""
            base = (
                f"  - {status_tag}{sanitize_text(rec.action_id)} "
                f"({rec.surface.value} {sanitize_text(rec.tool_name)} "
                f"target={sanitize_text(rec.target)})"
            )
            if rec.result_ref:
                base += f" -> {sanitize_text(rec.result_ref)}"
            elif rec.error:
                base += f" | error: {sanitize_text(rec.error)}"
            else:
                clean_sum = _clean_record_summary(rec)
                if clean_sum:
                    base += f" | {clean_sum}"
            if is_unresolved:
                base += f" [marker={sanitize_text(rec.marker)}]"
            lines.append(base)

    if data.other_sessions_unresolved_count > 0:
        lines.append("")
        lines.append(
            f"WARNING: {data.other_sessions_unresolved_count} unresolved "
            "(pending/unknown) action(s) exist in other session(s). "
            "Run `sidefx report --all` or `sidefx status --status pending --status unknown`."
        )

    return "\n".join(lines)


def render_receipt_json(data: ReceiptData) -> str:
    """Render a machine-readable JSON receipt strictly from journal rows."""
    return json.dumps(data.to_dict(), indent=2)


def render_receipt(data: ReceiptData, *, fmt: str = "markdown") -> str:
    """Render ``data`` in ``markdown``, ``text``, or ``json`` format."""
    if fmt == "markdown":
        return render_receipt_markdown(data)
    if fmt == "text":
        return render_receipt_text(data)
    if fmt == "json":
        return render_receipt_json(data)
    raise ValueError(f"Unsupported receipt format: {fmt!r}")


def _build_report_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sidefx report",
        description="Render a ground-truth session side-effects receipt from the durable journal.",
    )
    parser.add_argument("--db", dest="db_path", default=None, help="Path to SQLite journal DB.")
    parser.add_argument("--config", dest="config_path", default=None, help="Path to .sidefx.json.")
    parser.add_argument(
        "--session-id",
        dest="session_id",
        default=None,
        help="Filter receipt to a single session ID (defaults to active session when present).",
    )
    parser.add_argument(
        "--all",
        dest="all_sessions",
        action="store_true",
        help="Include actions from all sessions in the journal (overrides active-session scoping).",
    )
    parser.add_argument(
        "--format",
        dest="fmt",
        choices=("markdown", "text", "json"),
        default=None,
        help="Output format (default: markdown).",
    )
    parser.add_argument(
        "--markdown",
        dest="as_markdown",
        action="store_true",
        help="Shorthand for --format markdown.",
    )
    parser.add_argument(
        "--text",
        dest="as_text",
        action="store_true",
        help="Shorthand for --format text.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Shorthand for --format json.",
    )
    return parser


def _resolve_report_format(sub_args: argparse.Namespace) -> str:
    chosen: list[str] = []
    if sub_args.fmt is not None:
        chosen.append(sub_args.fmt)
    if sub_args.as_markdown:
        chosen.append("markdown")
    if sub_args.as_text:
        chosen.append("text")
    if sub_args.as_json:
        chosen.append("json")
    unique = list(dict.fromkeys(chosen))
    if len(unique) > 1:
        raise ValueError(f"Conflicting output format flags: {', '.join(unique)}")
    return unique[0] if unique else "markdown"


def handle_report_cli(args: argparse.Namespace, config: SidefxConfig) -> int:
    """CLI handler for ``sidefx report``."""
    parser = _build_report_parser()
    sub_args = parser.parse_args(list(getattr(args, "args", [])))
    fmt = _resolve_report_format(sub_args)

    effective_config = load_config(sub_args.config_path) if sub_args.config_path else config
    db_raw = sub_args.db_path or getattr(args, "db_path", None)
    db_path = resolve_db_path(db_raw, config=effective_config)
    if sub_args.all_sessions:
        session_id: str | None = None
    else:
        explicit_session = sub_args.session_id or getattr(args, "session_id", None)
        session_id, _ = resolve_session_id(
            explicit=explicit_session,
            config=effective_config,
            db_path=db_path,
            create=False,
        )

    data = load_receipt_data(db_path, session_id=session_id)
    print(render_receipt(data, fmt=fmt))
    return 0


def claude_code_stop_hook_snippet(
    command: str = DEFAULT_STOP_HOOK_COMMAND,
) -> dict[str, Any]:
    """Return a Claude Code ``Stop`` hook settings snippet for printing the session receipt."""
    return {
        "hooks": {
            "Stop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": command,
                        }
                    ]
                }
            ]
        }
    }


def _same_hook(existing: Any, command: str) -> bool:
    return isinstance(existing, str) and (
        existing.removeprefix("uvx ") == command.removeprefix("uvx ")
    )


def _find_stop_hook(stop_entries: list[Any], command: str) -> dict[str, Any] | None:
    for entry in stop_entries:
        if not isinstance(entry, dict):
            continue
        nested = entry.get("hooks")
        for hook in (entry, *(nested if isinstance(nested, list) else ())):
            if (
                isinstance(hook, dict)
                and hook.get("type") == "command"
                and _same_hook(hook.get("command"), command)
            ):
                return hook
    return None


def merge_claude_code_settings(
    settings_path: Path,
    *,
    command: str = DEFAULT_STOP_HOOK_COMMAND,
) -> tuple[dict[str, Any], bool]:
    """Safely merge a ``sidefx report`` Stop hook into a Claude Code ``settings.json`` file.

    Preserves symlinks (resolves symlink target before atomic replace), file permissions,
    all existing settings, other hook events, and existing ``Stop`` hooks.
    Idempotent: if the exact hook command is already registered, does not duplicate it.
    Returns ``(merged_settings_dict, modified_bool)``.
    """
    if settings_path.is_dir():
        raise ConfigError(f"Settings path is a directory, expected a JSON file: {settings_path}")

    write_target = settings_path.resolve() if settings_path.is_symlink() else settings_path
    if write_target.is_dir():
        raise ConfigError(f"Settings path resolves to a directory: {write_target}")

    existing_mode: int | None = None
    existing: dict[str, Any] = {}
    if write_target.exists():
        try:
            existing_mode = stat.S_IMODE(write_target.stat().st_mode)
            raw_text = write_target.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"Failed to read {settings_path}: {exc}") from exc
        if raw_text.strip():
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise ConfigError(
                    f"Malformed JSON in {settings_path} at line {exc.lineno}, "
                    f"column {exc.colno}: {exc.msg}"
                ) from exc
            if not isinstance(parsed, dict):
                raise ConfigError(f"Expected JSON object in {settings_path}")
            existing = parsed

    hooks = existing.get("hooks")
    if hooks is None:
        hooks = {}
        existing["hooks"] = hooks
    elif not isinstance(hooks, dict):
        raise ConfigError(f"Expected 'hooks' to be a JSON object in {settings_path}")

    stop_list = hooks.get("Stop")
    if stop_list is None:
        stop_list = []
        hooks["Stop"] = stop_list
    elif not isinstance(stop_list, list):
        raise ConfigError(f"Expected 'hooks.Stop' to be a JSON list in {settings_path}")

    present = _find_stop_hook(stop_list, command)
    if present is None:
        stop_list.append({"hooks": [{"type": "command", "command": command}]})
    elif command.startswith("uvx ") and present["command"] != command:
        present["command"] = command  # Without an install, plain `sidefx` cannot run.
    else:
        return existing, False

    content = json.dumps(existing, indent=2) + "\n"
    write_target.parent.mkdir(parents=True, exist_ok=True)
    target_mode = existing_mode if existing_mode is not None else 0o644
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=write_target.parent,
            prefix=".sidefx-claude-settings-",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(content)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.chmod(tmp_path, target_mode)
        os.replace(tmp_path, write_target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    return existing, True


def handle_init_claude_code_cli(args: argparse.Namespace, config: SidefxConfig) -> int:
    """CLI handler for ``sidefx init --claude-code``."""
    del config  # Not required to generate hook snippet.
    init_path = getattr(args, "init_path", CONFIG_FILENAME)
    explicit_settings = getattr(args, "settings_path", None)
    write_flag = bool(getattr(args, "write", False))

    if init_path and str(init_path) != CONFIG_FILENAME:
        print(
            "error: --path is for .sidefx.json config; use --settings <path> or --write "
            "with --claude-code",
            file=sys.stderr,
        )
        return 2

    cmd_parts = ["sidefx", "hook", "claude-code"]
    if running_from_tool_cache(Path(sys.executable).as_posix()) and not find_installed_sidefx():
        cmd_parts.insert(0, "uvx")  # `sidefx` alone would not be found when the hook runs.
    db_raw = getattr(args, "db_path", None)
    if db_raw:
        abs_db = str(Path(str(db_raw)).expanduser().resolve())
        cmd_parts.extend(["--db", shlex.quote(abs_db)])
    session_id = getattr(args, "session_id", None)
    if session_id:
        cmd_parts.extend(["--session-id", shlex.quote(str(session_id))])
    command = " ".join(cmd_parts)

    dest: Path | None = None
    if explicit_settings:
        dest = Path(str(explicit_settings)).expanduser()
    elif write_flag:
        dest = DEFAULT_CLAUDE_SETTINGS_PATH

    if dest is not None:
        _, modified = merge_claude_code_settings(dest, command=command)
        if modified:
            print(f"Merged sidefx Stop hook into {dest}")
        else:
            print(f"sidefx Stop hook already present in {dest} (unchanged)")
        return 0

    print(json.dumps(claude_code_stop_hook_snippet(command), indent=2))
    return 0
