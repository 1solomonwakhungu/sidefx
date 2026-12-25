"""Claude Code hook handlers (``sidefx hook claude-code``)."""

from __future__ import annotations

import argparse
import io
import itertools
import json
import os
import shlex
import sqlite3
import sys
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from sidefx.config import ConfigError, SidefxConfig, load_config
from sidefx.journal import (
    ActionRecord,
    ActionStatus,
    Journal,
    JournalError,
    Surface,
    resolve_db_path,
)
from sidefx.receipt import ReceiptData, load_receipt_data, render_receipt_markdown
from sidefx.reconcilers.base import sanitize_text
from sidefx.session import (
    ENV_CLAUDE_CODE_SESSION_ID,
    ENV_SESSION_ID,
    read_current_session,
    resolve_session_id,
)

_MAX_HOOK_STDIN_BYTES = 1024 * 1024  # 1 MiB safety cap on hook stdin payload
_MAX_RECEIPT_ROWS = 20  # per section; the message is shown after every turn
_MAX_TRANSCRIPT_LINES = 50
_WRITER_AUTHORITATIVE_SOURCES = frozenset(
    {
        "cli",
        f"env:{ENV_SESSION_ID}",
        "config",
        f"env:{ENV_CLAUDE_CODE_SESSION_ID}",
    }
)
_USER_CHOSEN_SOURCES = frozenset({"cli", f"env:{ENV_SESSION_ID}", "config"})


def _parse_hook_stdin(stream: TextIO | None) -> tuple[dict[str, Any] | None, bool]:
    """Read and parse Claude Code Stop hook JSON from ``stream``.

    Returns ``(payload_dict_or_none, ok)``:
      - Empty input -> ``({}, True)``
      - Valid JSON object -> ``(dict, True)``
      - Malformed JSON, non-object JSON, oversized input, closed stream, or I/O error
        -> ``(None, False)``
    """
    if stream is None:
        return None, False
    try:
        raw = stream.read(_MAX_HOOK_STDIN_BYTES + 1)
    except (OSError, UnicodeDecodeError, ValueError, AttributeError):
        return None, False

    if not isinstance(raw, str) or len(raw) > _MAX_HOOK_STDIN_BYTES:
        return None, False

    trimmed = raw.strip()
    if not trimmed:
        return {}, True

    try:
        parsed = json.loads(trimmed)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None, False

    if not isinstance(parsed, dict):
        return None, False
    return parsed, True


def _claude_session_started_at(payload: dict[str, Any]) -> str | None:
    """Return the first timestamp in Claude's transcript, in the journal's UTC format."""
    raw = payload.get("transcript_path")
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        return None
    try:
        with Path(raw.strip()).expanduser().open(encoding="utf-8", errors="replace") as handle:
            for line in itertools.islice(handle, _MAX_TRANSCRIPT_LINES):
                entry = json.loads(line)
                stamp = entry.get("timestamp") if isinstance(entry, dict) else None
                if isinstance(stamp, str):
                    parsed = datetime.fromisoformat(stamp)
                    return parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    except (OSError, ValueError, RecursionError):
        return None
    return None


def _drop_older_rows(data: ReceiptData, started_at: str | None) -> ReceiptData:
    """Drop rows that were settled before ``started_at``."""
    if started_at is None:
        return data
    kept = tuple(a for a in data.actions if a.updated_at >= started_at)
    counts = {s: sum(1 for a in kept if a.status == s) for s in ActionStatus}
    return replace(data, actions=kept, counts=counts)


def _count_other_session_writes(
    db_path: Path, *, data: ReceiptData | None, started_at: str | None
) -> int:
    """Count MCP writes that a proxy from before ``started_at`` filed under its old session.

    A proxy keeps running through ``/clear`` and keeps its session ID. Only sessions that
    already had rows count, so writes of a new parallel session are not mentioned here.
    """
    if started_at is None:
        return 0
    shown = {(r.actor, r.target, r.action_id) for r in data.actions} if data is not None else set()
    with Journal.open_readonly(db_path) as journal:
        rows = journal.list_actions(surface=Surface.MCP)
    older_sessions = {r.session_id for r in rows if r.created_at < started_at}
    return sum(
        1
        for r in rows
        if r.session_id in older_sessions
        and r.status in (ActionStatus.CONFIRMED, ActionStatus.RECONCILED)
        and r.updated_at >= started_at
        and (r.actor, r.target, r.action_id) not in shown
    )


def _load_all_unresolved(db_path: Path) -> tuple[ActionRecord, ...]:
    """Load all ``pending`` and ``unknown`` actions across every session strictly read-only."""
    if not db_path.exists():
        return ()
    with Journal.open_readonly(db_path) as journal:
        return tuple(
            journal.list_actions(
                status=(ActionStatus.PENDING, ActionStatus.UNKNOWN),
                descending=False,
            )
        )


def format_claude_code_stop_message(
    data: ReceiptData | None,
    *,
    journal_unresolved: tuple[ActionRecord, ...] = (),
    other_session_writes: int = 0,
) -> str:
    """Format the ``systemMessage`` text for a Claude Code ``Stop`` hook.

    Highlights any ``pending`` or ``unknown`` actions loudly at the top — including
    unresolved actions recorded in other sessions (e.g. a long-lived MCP proxy whose
    session ID diverged after ``/clear`` or ``--continue``).
    """
    scoped_unresolved = data.unknown if data is not None else ()
    scoped_keys = {(r.actor, r.target, r.action_id) for r in scoped_unresolved}
    other_unresolved = tuple(
        r for r in journal_unresolved if (r.actor, r.target, r.action_id) not in scoped_keys
    )
    all_unresolved = scoped_unresolved + other_unresolved

    receipt_md = (
        render_receipt_markdown(data, max_rows=_MAX_RECEIPT_ROWS)
        if data is not None and data.total > 0
        else ""
    )
    if other_session_writes:
        note = (
            f"sidefx: {other_session_writes} more MCP write(s) since this session started are "
            "recorded under an earlier session ID, as happens when the MCP proxy keeps running "
            "through `/clear`. Run `sidefx report --all` to see them."
        )
        receipt_md = f"{receipt_md}\n\n{note}" if receipt_md else note

    if not all_unresolved:
        return receipt_md

    pending_count = sum(1 for r in all_unresolved if r.status == ActionStatus.PENDING)
    unknown_count = sum(1 for r in all_unresolved if r.status == ActionStatus.UNKNOWN)
    ids = ", ".join(f"`{sanitize_text(rec.action_id)}`" for rec in all_unresolved[:8])
    if len(all_unresolved) > 8:
        ids += f", ... (+{len(all_unresolved) - 8} more)"

    warning_lines = [
        f"WARNING: {len(all_unresolved)} UNRESOLVED sidefx side effect(s) "
        f"({pending_count} pending, {unknown_count} unknown) — outcome uncertain!",
        f"Unresolved action(s): {ids}",
        "Do NOT retry blindly. Run `sidefx reconcile` (or "
        "`sidefx resolve --action-id <id> --landed|--not-landed`) before retrying.",
    ]
    if other_unresolved:
        warning_lines.append("")
        warning_lines.append(f"### Unresolved in Other Session(s) ({len(other_unresolved)})")
        for rec in other_unresolved[:10]:
            err_suffix = f" — error: `{sanitize_text(rec.error)}`" if rec.error else ""
            warning_lines.append(
                f"- `{sanitize_text(rec.action_id)}` · [{rec.status.value}] · "
                f"session `{sanitize_text(rec.session_id)}` · `{rec.surface.value}` · "
                f"`{sanitize_text(rec.tool_name)}` · target `{sanitize_text(rec.target)}`"
                f"{err_suffix} (marker: `{sanitize_text(rec.marker)}`)"
            )
        if len(other_unresolved) > 10:
            warning_lines.append(
                f"- ... (+{len(other_unresolved) - 10} more; run "
                "`sidefx status --status pending --status unknown`)"
            )
    if receipt_md:
        warning_lines.append("")
        warning_lines.append(receipt_md)
    return "\n".join(warning_lines)


def run_claude_code_stop_hook(
    *,
    stdin: TextIO | None = None,
    db_path_override: str | Path | None = None,
    config_path_override: str | Path | None = None,
    session_id_override: str | None = None,
    cwd_override: Path | None = None,
) -> dict[str, str] | None:
    """Evaluate the Claude Code ``Stop`` hook and return hook JSON dict or ``None`` if silent.

    Never blocks Stop. Malformed stdin, a missing DB, or zero recorded side effects (and
    zero journal-wide unresolved actions) return ``None``. A config or journal that exists
    but cannot be read returns a message, because staying silent would look like "no writes".
    """
    stream = stdin if stdin is not None else sys.stdin
    payload, ok = _parse_hook_stdin(stream)
    if not ok or payload is None:
        return None

    effective_cwd = cwd_override if cwd_override is not None else Path.cwd()
    raw_cwd = payload.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip() and "\x00" not in raw_cwd:
        candidate_cwd = Path(raw_cwd.strip()).expanduser()
        try:
            if candidate_cwd.is_dir():
                effective_cwd = candidate_cwd
        except OSError:
            pass

    try:
        effective_config: SidefxConfig = (
            load_config(config_path_override, cwd=effective_cwd)
            if config_path_override is not None
            else load_config(cwd=effective_cwd)
        )
        config_error = None
    except (ConfigError, OSError) as exc:
        effective_config = SidefxConfig()
        config_error = _broken_setup_message(str(exc))

    try:
        db_path = resolve_db_path(
            db_path_override,
            config=effective_config,
            cwd=effective_cwd,
        )
    except (ValueError, OSError) as exc:
        return _broken_setup_message(str(exc))

    # `exists()` raises when the folder itself is closed to this user.
    try:
        journal_exists = db_path.exists()
    except OSError as exc:
        return _broken_setup_message(str(exc))

    project_raw = os.environ.get("CLAUDE_PROJECT_DIR", "").strip()
    from_project = False
    if db_path_override is None and not journal_exists and project_raw:
        # Claude moved into a worktree or nested repository; writers used the project's journal.
        project_dir = Path(project_raw)
        try:
            if config_path_override is None:
                effective_config = load_config(cwd=project_dir)
            db_path = resolve_db_path(config=effective_config, cwd=project_dir)
            from_project = journal_exists = db_path.exists()
        except (ConfigError, ValueError, OSError) as exc:
            return _broken_setup_message(str(exc))

    if not journal_exists:
        return config_error

    started_at = _claude_session_started_at(payload)
    payload_session = payload.get("session_id")
    payload_session_clean = (
        payload_session.strip()
        if isinstance(payload_session, str)
        and payload_session.strip()
        and "\x00" not in payload_session
        else None
    )

    # Resolve session with writer-matching precedence so SIDEFX_SESSION_ID, config
    # default_session_id, and persisted current-session align with what writers recorded.
    writer_session, writer_source = resolve_session_id(
        explicit=session_id_override,
        config=effective_config,
        db_path=db_path,
        create=False,
    )

    try:
        journal_unresolved = _load_all_unresolved(db_path)
    except (JournalError, sqlite3.Error, ValueError, OSError) as exc:
        return _broken_setup_message(f"journal {db_path}: {exc}")

    data: ReceiptData | None = None
    try:
        if writer_source in _WRITER_AUTHORITATIVE_SOURCES and writer_session is not None:
            data = load_receipt_data(db_path, session_id=writer_session)
            if data.total == 0 and writer_source == f"env:{ENV_CLAUDE_CODE_SESSION_ID}":
                # Mixed-writer fallback: if MCP proxy wrote to current-session without
                # CLAUDE_CODE_SESSION_ID, check persisted file session when current env has 0 rows.
                file_session = read_current_session(db_path)
                if file_session is not None and file_session != writer_session:
                    file_data = load_receipt_data(db_path, session_id=file_session)
                    file_data = _drop_older_rows(file_data, started_at)
                    if file_data.total > 0:
                        data = file_data
        elif payload_session_clean is not None:
            payload_data = load_receipt_data(db_path, session_id=payload_session_clean)
            if payload_data.total > 0:
                data = payload_data
            elif writer_session is not None:
                data = _drop_older_rows(
                    load_receipt_data(db_path, session_id=writer_session), started_at
                )
            else:
                data = payload_data
        elif writer_session is not None:
            data = load_receipt_data(db_path, session_id=writer_session)

        # A session ID the user chose on purpose already says which writes to show.
        other_session_writes = (
            0
            if writer_source in _USER_CHOSEN_SOURCES
            else _count_other_session_writes(db_path, data=data, started_at=started_at)
        )
    except (JournalError, sqlite3.Error, ValueError, OSError) as exc:
        return _broken_setup_message(f"journal {db_path}: {exc}")

    scoped_total = data.total if data is not None else 0
    if scoped_total == 0 and not journal_unresolved and not other_session_writes:
        return config_error

    message = format_claude_code_stop_message(
        data,
        journal_unresolved=journal_unresolved,
        other_session_writes=other_session_writes,
    )
    if from_project:
        db_flag = f"--db {shlex.quote(str(db_path))}"
        message += (
            "\n\nThis folder does not use that journal by itself. Add "
            f"`{sanitize_text(db_flag)}` to the sidefx commands above."
        )
    if config_error is not None:
        message = f"{config_error['systemMessage']}\n\n{message}"
    return {"systemMessage": message}


def _broken_setup_message(detail: str) -> dict[str, str]:
    return {
        "systemMessage": (
            f"WARNING: sidefx could not read its own files, so writes may be missing here: "
            f"{sanitize_text(detail)}. "
            "Run `sidefx doctor`."
        )
    }


def _build_hook_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sidefx hook",
        description="Run agent harness lifecycle hooks (e.g. Claude Code Stop hook).",
    )
    subparsers = parser.add_subparsers(dest="hook_target", metavar="<harness>")

    cc = subparsers.add_parser(
        "claude-code",
        help=(
            "Handle a Claude Code Stop hook payload on stdin; stay silent when 0 side effects "
            "occurred, else emit structured hook JSON."
        ),
    )
    cc.add_argument("--db", dest="db_path", default=None, help="Path to SQLite journal DB.")
    cc.add_argument("--config", dest="config_path", default=None, help="Path to .sidefx.json.")
    cc.add_argument(
        "--session-id",
        dest="session_id",
        default=None,
        help="Override session ID instead of reading from Stop hook stdin payload.",
    )
    return parser


def handle_hook_cli(args: argparse.Namespace, config: SidefxConfig) -> int:
    """CLI handler for ``sidefx hook <harness>`` (strictly fail-open: always exits 0)."""
    del config  # Loaded relative to hook payload `cwd` or explicit `--config`.
    parser = _build_hook_parser()
    raw_args = list(getattr(args, "args", []))
    try:
        # Suppress argparse stderr noise on unexpected hook flags so Stop never fails/blocks.
        err_sink = io.StringIO()
        with redirect_stderr(err_sink):
            sub_args = parser.parse_args(raw_args)
    except SystemExit:
        return 0
    except Exception:
        return 0

    if not sub_args.hook_target:
        parser.print_help()
        return 0

    if sub_args.hook_target == "claude-code":
        try:
            db_override = sub_args.db_path or getattr(args, "db_path", None)
            cfg_override = sub_args.config_path or getattr(args, "config_path", None)
            sess_override = sub_args.session_id or getattr(args, "session_id", None)
            result = run_claude_code_stop_hook(
                stdin=sys.stdin,
                db_path_override=db_override,
                config_path_override=cfg_override,
                session_id_override=sess_override,
            )
            if result is not None:
                print(json.dumps(result))
        except Exception:
            return 0
        return 0

    return 0
