"""Write-ahead journaled CLI mutation wrapper (`sidefx wrap`)."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from sidefx._redact import redact_secrets_in_text as _redact_secrets_in_text
from sidefx._redact import redact_url_for_display as _redact_url_for_display
from sidefx.config import MAX_TIMEOUT_SECONDS, SidefxConfig, load_config
from sidefx.guidance import (
    OUTCOME_UNKNOWN_BANNER,
    outcome_unknown_cli_hint,
    payload_mismatch_message,
)
from sidefx.journal import (
    ActionRecord,
    ActionStatus,
    BeginDecision,
    InvalidStateTransitionError,
    Journal,
    JournalError,
    PayloadMismatchError,
    StaleAttemptError,
    Surface,
    compute_payload_hash,
    derive_marker,
    resolve_db_path,
)
from sidefx.mcp_proxy import _is_ambiguous_error_text
from sidefx.reconcilers import (
    DEFAULT_GITHUB_API_URL,
    DEFAULT_MIN_RETRY_AGE_SECONDS,
    ENV_GITHUB_API_URL,
    GITHUB_MIN_RETRY_AGE_SECONDS,
    GitPushSpec,
    Reconciler,
    ReconcileResult,
    ReconcileState,
    _record_age_seconds,
    ambiguous_selectors,
    default_min_retry_age,
    default_reconcilers,
    format_summary_with_meta,
    has_reconciler,
    inject_marker_into_gh_args,
    inject_marker_into_json_body,
    inspect_git_push,
    parse_summary_meta,
    reconcile_action,
)
from sidefx.reconcilers.base import sanitize_text
from sidefx.reconcilers.git_push import (
    _resolve_push_endpoint,
    _run_git,
    is_dry_run_push,
    push_was_refused,
    redact_remote_for_display,
)
from sidefx.reconcilers.github import _is_loopback_host, parse_github_repo
from sidefx.session import resolve_session_id

EXIT_PAYLOAD_MISMATCH = 2
EXIT_OUTCOME_UNKNOWN = 75
EXIT_TIMEOUT = 124
EXIT_NOT_EXECUTABLE = 126
EXIT_NOT_FOUND = 127

_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
_GH_ISSUE_URL_RE = re.compile(r"https?://[^\s'\"<>]+/(?:issues|pull)/\d+(?:#issuecomment-\d+)?")
_GITHUB_REST_ENDPOINT_RE = re.compile(
    r"^/repos/([A-Za-z0-9._-]{1,100})/([A-Za-z0-9._-]{1,100})/"
    r"(issues|pulls|issues/(\d+)/comments)/?$"
)
_GIT_SSH_REPO_RE = re.compile(
    r"^(?:git@|ssh://git@)([^/:]+)[:/]([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?$"
)
_GIT_HTTPS_REPO_RE = re.compile(
    r"^https?://([^/]+)/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?$"
)
_GH_HOST_REPO_RE = re.compile(r"^([A-Za-z0-9.-]+)/([A-Za-z0-9._-]{1,100})/([A-Za-z0-9._-]{1,100})$")

# Curl exit codes that prove failure occurred BEFORE sending any request payload: bad usage,
# bad URL, DNS, connect, and a server certificate that was refused.
_CURL_PRE_CONNECT_EXIT_CODES = frozenset({2, 3, 5, 6, 7, 60})
_CURL_USAGE_EXIT_CODE = 2
_CURL_TIMEOUT_EXIT_CODE = 28

# How long a child gets between SIGTERM and SIGKILL to finish or roll back its write.
_TERM_GRACE_SECONDS = 3.0
# Enough of stderr to hold the final error of a script, without its earlier progress output.
_STDERR_TAIL_CHARS = 4000


class _SignalTermination(BaseException):
    """Internal control-flow exception raised when wrap receives SIGTERM/SIGHUP."""

    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"Terminated by signal {signum}")


@dataclass(frozen=True, slots=True)
class WrapResult:
    """Structured outcome of `wrap_command` for CLI and programmatic callers."""

    exit_code: int
    action_id: str
    marker: str
    target: str
    tool_name: str
    status: ActionStatus | None
    executed: bool
    replayed: bool = False
    reconciled: bool = False
    result_ref: str | None = None
    stdout: str = ""
    stderr: str = ""
    stdout_bytes: bytes = b""
    stderr_bytes: bytes = b""
    error: str | None = None
    reconcile_result: ReconcileResult | None = None
    notice: str | None = None  # printed to stderr by the CLI whatever the exit code


@dataclass(frozen=True, slots=True)
class _CommandPlan:
    tool_name: str
    target: str
    display_summary: str
    meta: dict[str, Any]
    payload: dict[str, Any]
    exec_argv: list[str]
    is_reconcilable: bool
    kind: str


_MAX_ERR_DETAIL_CHARS = 300


def _parse_gh_repo_arg(raw: str) -> tuple[str | None, str | None]:
    """Parse ``OWNER/REPO``, ``HOST/OWNER/REPO``, or URL into ``(owner/repo, host_or_none)``."""
    cleaned = raw.strip()
    m_host = _GH_HOST_REPO_RE.match(cleaned)
    if m_host and "." in m_host.group(1):
        host, owner, repo = m_host.group(1).lower(), m_host.group(2), m_host.group(3)
        parsed = parse_github_repo(f"{owner}/{repo}")
        if parsed is not None:
            return f"{parsed[0]}/{parsed[1]}", host
        return None, host

    parsed_url = urllib.parse.urlsplit(cleaned)
    if parsed_url.scheme in ("http", "https") and parsed_url.hostname:
        parsed_repo = parse_github_repo(cleaned)
        if parsed_repo is not None:
            return f"{parsed_repo[0]}/{parsed_repo[1]}", parsed_url.hostname.lower()
        return None, parsed_url.hostname.lower()

    parsed_repo = parse_github_repo(cleaned)
    if parsed_repo is not None:
        return f"{parsed_repo[0]}/{parsed_repo[1]}", None
    return None, None


def _detect_git_origin_repo(cwd: Path) -> tuple[str | None, str | None]:
    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    if proc.returncode != 0:
        return None, None
    raw = proc.stdout.strip()
    for pattern in (_GIT_SSH_REPO_RE, _GIT_HTTPS_REPO_RE):
        m = pattern.match(raw)
        if m:
            host = m.group(1).split("@")[-1].split(":")[0].lower()
            parsed = parse_github_repo(m.group(2))
            if parsed is not None:
                return f"{parsed[0]}/{parsed[1]}", host
    return None, None


def _extract_gh_repo_and_number(
    argv: Sequence[str],
    *,
    explicit_target: str | None,
    cwd: Path,
    github_api_url: str | None,
) -> tuple[str | None, int | None, bool, bool]:
    """Return ``(repo, issue_number, repo_inferred, host_unverified)`` for a ``gh`` command."""
    repo: str | None = None
    repo_host: str | None = None
    issue_number: int | None = None
    repo_inferred = False

    # Value-taking `gh` flags to skip when scanning for -R/--repo or positional issue number.
    gh_value_flags = {
        "-t",
        "--title",
        "-b",
        "--body",
        "-F",
        "--body-file",
        "-a",
        "--assignee",
        "-l",
        "--label",
        "-m",
        "--milestone",
        "-p",
        "--project",
        "-B",
        "--base",
        "-H",
        "--head",
        "-r",
        "--reviewer",
        "-T",
        "--template",
    }

    idx = 3
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--":
            break
        if tok in ("-R", "--repo") and idx + 1 < len(argv):
            repo, repo_host = _parse_gh_repo_arg(argv[idx + 1])
            idx += 2
            continue
        if tok.startswith("--repo="):
            repo, repo_host = _parse_gh_repo_arg(tok.split("=", 1)[1])
            idx += 1
            continue
        if tok.startswith("-R="):
            repo, repo_host = _parse_gh_repo_arg(tok.split("=", 1)[1])
            idx += 1
            continue
        if tok.startswith("-R") and len(tok) > 2:
            repo, repo_host = _parse_gh_repo_arg(tok[2:])
            idx += 1
            continue
        if tok in gh_value_flags:
            idx += 2
            continue
        idx += 1

    # Positional issue/PR number or URL for `gh issue comment <num|url>` / `gh pr comment <num|url>`
    if len(argv) >= 4 and argv[2].lower() == "comment":
        comment_val_flags = {"-b", "--body", "-F", "--body-file", "-R", "--repo"}
        p_idx = 3
        while p_idx < len(argv):
            tok = argv[p_idx]
            if tok == "--":
                if p_idx + 1 < len(argv):
                    cand = argv[p_idx + 1]
                    if cand.isdigit() and int(cand) > 0:
                        issue_number = int(cand)
                break
            if tok in comment_val_flags:
                p_idx += 2
                continue
            if tok.startswith("-"):
                p_idx += 1
                continue
            if tok.isdigit() and int(tok) > 0:
                issue_number = int(tok)
                break
            m = re.search(
                r"^https?://([^/\s]+)/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/(?:issues|pull)/(\d+)",
                tok,
            )
            if m:
                if repo is None:
                    repo = f"{m.group(2)}/{m.group(3)}"
                    repo_host = m.group(1).lower()
                issue_number = int(m.group(4))
                break
            p_idx += 1

    if repo is None:
        env_repo = os.environ.get("GH_REPO", "").strip()
        if env_repo:
            repo, repo_host = _parse_gh_repo_arg(env_repo)

    if repo is None and explicit_target:
        # `gh` never sees sidefx's `--target`, so a repo derived only from `--target`
        # is NOT verified to be `gh`'s destination and must be capped at UNKNOWN on 0 matches!
        target_repo, target_host = _parse_gh_repo_arg(explicit_target)
        if target_repo is not None:
            repo = target_repo
            repo_host = target_host
            repo_inferred = True
        m_num = re.search(r"#(\d+)$", explicit_target.strip())
        if issue_number is None and m_num:
            issue_number = int(m_num.group(1))

    if repo is None:
        detected_repo, detected_host = _detect_git_origin_repo(cwd)
        if detected_repo is not None:
            repo = detected_repo
            repo_host = detected_host
            repo_inferred = True

    gh_host_env = os.environ.get("GH_HOST", "").strip().lower()
    effective_host = repo_host or gh_host_env or None
    configured_api = _resolve_configured_github_api_base(github_api_url)
    api_parsed = urllib.parse.urlsplit(configured_api)
    api_host = (api_parsed.hostname or "").lower()

    if api_host == "api.github.com":
        host_unverified = effective_host is not None and effective_host != "github.com"
    elif _is_loopback_host(api_host):
        host_unverified = effective_host is not None and effective_host not in (
            "github.com",
            api_host,
        )
    else:
        # Non-default GHE/custom API host: require effective gh host to match the API host!
        host_unverified = effective_host is None or effective_host != api_host

    return repo, issue_number, repo_inferred, host_unverified


def _resolve_configured_github_api_base(github_api_url: str | None) -> str:
    raw = (
        github_api_url
        if github_api_url is not None
        else os.environ.get(ENV_GITHUB_API_URL, "").strip() or DEFAULT_GITHUB_API_URL
    )
    return raw.strip().rstrip("/")


def _inspect_curl_command(
    argv: Sequence[str], *, marker: str, configured_github_api_url: str
) -> tuple[str | None, dict[str, Any], list[str], bool]:
    """Detect ``curl`` target URL and strictly validated GitHub REST POST marker injection."""
    url: str | None = None
    method: str | None = None
    force_get = False
    data_indices: list[tuple[int, str]] = []  # (idx, "separate" | "equals" | "attached")
    value_flags = {
        "-X",
        "--request",
        "-H",
        "--header",
        "-u",
        "--user",
        "-o",
        "--output",
        "-A",
        "--user-agent",
        "-e",
        "--referer",
        "-m",
        "--max-time",
        "--connect-timeout",
        "-d",
        "--data",
        "--data-raw",
        "--data-binary",
        "--data-ascii",
        "--json",
    }

    idx = 1
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--":
            if idx + 1 < len(argv) and argv[idx + 1].startswith(("http://", "https://")):
                url = argv[idx + 1]
            break
        if tok in ("-G", "--get"):
            force_get = True
            idx += 1
            continue
        if tok in ("-X", "--request") and idx + 1 < len(argv):
            method = argv[idx + 1].upper()
            idx += 2
            continue
        if tok.startswith("--request="):
            method = tok.split("=", 1)[1].upper()
            idx += 1
            continue
        if tok.startswith("-X") and len(tok) > 2:
            method = tok[2:].upper()
            idx += 1
            continue
        if tok in (
            "-d",
            "--data",
            "--data-raw",
            "--data-binary",
            "--data-ascii",
            "--json",
        ) and idx + 1 < len(argv):
            data_indices.append((idx + 1, "separate"))
            idx += 2
            continue
        if tok.startswith("-d") and len(tok) > 2:
            data_indices.append((idx, "attached"))
            idx += 1
            continue
        matched_eq = False
        for prefix in ("--data=", "--data-raw=", "--data-binary=", "--data-ascii=", "--json="):
            if tok.startswith(prefix):
                data_indices.append((idx, "equals"))
                matched_eq = True
                break
        if matched_eq:
            idx += 1
            continue
        if tok in value_flags:
            idx += 2
            continue
        if tok == "--url" and idx + 1 < len(argv):
            if argv[idx + 1].startswith(("http://", "https://")):
                url = argv[idx + 1]
            idx += 2
            continue
        if tok.startswith("--url="):
            cand_url = tok.split("=", 1)[1]
            if cand_url.startswith(("http://", "https://")):
                url = cand_url
            idx += 1
            continue
        if tok.startswith(("http://", "https://")):
            url = tok
            idx += 1
            continue
        idx += 1

    if force_get and method is None:
        method = "GET"
    elif method is None and data_indices:
        method = "POST"

    exec_argv = list(argv)
    meta: dict[str, Any] = {}
    is_gh_post = False

    if url and method == "POST":
        parsed_url = urllib.parse.urlsplit(url)
        parsed_base = urllib.parse.urlsplit(configured_github_api_url)
        base_path = parsed_base.path.rstrip("/")

        origin_matches = (
            parsed_url.scheme.lower() == parsed_base.scheme.lower()
            and parsed_url.netloc.lower() == parsed_base.netloc.lower()
        )
        path_matches_prefix = parsed_url.path.startswith(f"{base_path}/") if base_path else True
        if origin_matches and path_matches_prefix:
            rel_path = parsed_url.path[len(base_path) :] if base_path else parsed_url.path
            m = _GITHUB_REST_ENDPOINT_RE.fullmatch(rel_path)
            if m:
                owner, repo = m.group(1), m.group(2)
                tail = m.group(3)
                issue_num = int(m.group(4)) if m.group(4) else None
                if tail == "pulls":
                    gh_kind = "pr"
                elif tail.startswith("issues/") and tail.endswith("/comments"):
                    gh_kind = "comment"
                else:
                    gh_kind = "issue"

                injected = False
                if len(data_indices) == 1:
                    d_idx, form = data_indices[0]
                    if form == "separate":
                        raw_val = exec_argv[d_idx]
                        if not raw_val.startswith("@"):
                            updated_json, injected = inject_marker_into_json_body(raw_val, marker)
                            if injected:
                                exec_argv[d_idx] = updated_json
                    elif form == "equals":
                        flag_part, raw_val = exec_argv[d_idx].split("=", 1)
                        if not raw_val.startswith("@"):
                            updated_json, injected = inject_marker_into_json_body(raw_val, marker)
                            if injected:
                                exec_argv[d_idx] = f"{flag_part}={updated_json}"
                    else:  # attached -d{...}
                        raw_val = exec_argv[d_idx][2:]
                        if not raw_val.startswith("@"):
                            updated_json, injected = inject_marker_into_json_body(raw_val, marker)
                            if injected:
                                exec_argv[d_idx] = f"-d{updated_json}"

                meta = {
                    "adapter": "github",
                    "kind": gh_kind,
                    "repo": f"{owner}/{repo}",
                    "api_base_url": configured_github_api_url,
                    "marker_injected": injected,
                }
                if issue_num is not None:
                    meta["issue_number"] = issue_num
                is_gh_post = True

    return url, meta, exec_argv, is_gh_post


_GH_DETERMINISTIC_SUBCOMMANDS = frozenset(
    {
        ("issue", "create"),
        ("pr", "create"),
        ("issue", "comment"),
        ("pr", "comment"),
    }
)
_GH_NORMALIZABLE_EQ_FLAGS = frozenset(
    {"--repo", "--title", "--body", "--body-file", "--base", "--head"}
)
# `--edit-last` is here because setting body A, then B, then A again is three real edits.
_GH_DYNAMIC_RANDOM_FLAGS = frozenset(
    {
        "-f",
        "--fill",
        "--fill-first",
        "--fill-verbose",
        "-w",
        "--web",
        "-e",
        "--editor",
        "--edit-last",
    }
)
_MAX_GH_BODY_FILE_BYTES = 4 * 1024 * 1024  # 4 MiB cap when hashing --body-file


_GH_VALUE_FLAGS = frozenset(
    {
        "-R",
        "--repo",
        "-t",
        "--title",
        "-b",
        "--body",
        "-F",
        "--body-file",
        "-a",
        "--assignee",
        "-l",
        "--label",
        "-m",
        "--milestone",
        "-p",
        "--project",
        "-B",
        "--base",
        "-H",
        "--head",
        "-r",
        "--reviewer",
        "-T",
        "--template",
    }
)


def _canonical_gh_argv(cmd: Sequence[str]) -> list[str]:
    """Rewrite ``gh issue|pr -R x new ...`` as ``gh issue|pr create -R x ...``.

    ``new`` is gh's alias for ``create`` and ``-R`` may precede the subcommand. The rest of this
    module expects the subcommand at ``argv[2]``. Every other command is returned unchanged.
    """
    argv = list(cmd)
    if not argv or os.path.basename(argv[0]).lower() not in ("gh", "gh.exe"):
        return argv
    words: list[str] = []
    repo_flags: list[str] = []
    idx = 1
    while idx < len(argv) and len(words) < 2:
        tok = argv[idx]
        width = 2 if tok in ("-R", "--repo") else 1
        if tok == "--repo" or tok.startswith(("-R", "--repo=")):
            repo_flags.extend(argv[idx : idx + width])
        elif tok.startswith("-"):
            return argv
        else:
            words.append(tok.lower())
        idx += width
    if words[1:] == ["new"]:
        words[1] = "create"
    if tuple(words) not in _GH_DETERMINISTIC_SUBCOMMANDS:
        return argv
    return [argv[0], *words, *repo_flags, *argv[idx:]]


def _gh_no_write_flag(cmd: Sequence[str]) -> str | None:
    """Return the flag that makes this ``gh`` create/comment print or open a page only."""
    if len(cmd) < 3 or os.path.basename(cmd[0]).lower() not in ("gh", "gh.exe"):
        return None
    if (cmd[1].lower(), cmd[2].lower()) not in _GH_DETERMINISTIC_SUBCOMMANDS:
        return None
    idx = 3
    while idx < len(cmd) and cmd[idx] != "--":
        tok = cmd[idx]
        if tok in ("--dry-run", "--web", "-w"):
            return tok
        idx += 2 if tok in _GH_VALUE_FLAGS else 1
    return None


def _normalize_gh_argv(cmd: Sequence[str]) -> list[str]:
    """Normalize a ``gh issue|pr create|comment`` argv for deterministic action ID derivation."""
    normalized: list[str] = ["gh", cmd[1].lower(), cmd[2].lower()]
    idx = 3
    after_double_dash = False
    while idx < len(cmd):
        tok = cmd[idx]
        if after_double_dash:
            normalized.append(tok)
            idx += 1
            continue
        if tok == "--":
            after_double_dash = True
            normalized.append(tok)
            idx += 1
            continue
        if tok in ("-R", "--repo") and idx + 1 < len(cmd):
            normalized.extend(["-R", cmd[idx + 1]])
            idx += 2
            continue
        if tok in ("-F", "--body-file") and idx + 1 < len(cmd):
            normalized.extend(["-F", cmd[idx + 1]])
            idx += 2
            continue
        if tok in ("-H", "--head") and idx + 1 < len(cmd):
            normalized.extend(["-H", cmd[idx + 1]])
            idx += 2
            continue
        if tok in _GH_VALUE_FLAGS and idx + 1 < len(cmd):
            # Preserve the flag value verbatim so values like `-Fx` are never rewritten as flags.
            normalized.extend([tok, cmd[idx + 1]])
            idx += 2
            continue
        if tok.startswith("-R="):
            normalized.extend(["-R", tok.split("=", 1)[1]])
            idx += 1
            continue
        if tok.startswith("-R") and len(tok) > 2:
            normalized.extend(["-R", tok[2:]])
            idx += 1
            continue
        if tok.startswith("--repo="):
            normalized.extend(["-R", tok.split("=", 1)[1]])
            idx += 1
            continue
        if tok.startswith("-F") and len(tok) > 2:
            normalized.extend(["-F", tok[2:].lstrip("=")])
            idx += 1
            continue
        if tok.startswith("--body-file="):
            normalized.extend(["-F", tok.split("=", 1)[1]])
            idx += 1
            continue
        if tok.startswith("-H") and len(tok) > 2:
            normalized.extend(["-H", tok[2:].lstrip("=")])
            idx += 1
            continue
        if tok.startswith("--head="):
            normalized.extend(["-H", tok.split("=", 1)[1]])
            idx += 1
            continue
        if "=" in tok:
            flag, val = tok.split("=", 1)
            if flag in _GH_NORMALIZABLE_EQ_FLAGS:
                normalized.extend([flag, val])
                idx += 1
                continue
        normalized.append(tok)
        idx += 1
    return normalized


def _resolve_git_head_identity(cwd: Path) -> tuple[str | None, str | None]:
    """Return ``(branch_or_none, head_sha_or_none)`` for ``cwd``."""
    branch: str | None = None
    head_sha: str | None = None
    try:
        b_proc = subprocess.run(
            ["git", "symbolic-ref", "-q", "--short", "HEAD"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if b_proc.returncode == 0 and b_proc.stdout.strip():
            branch = b_proc.stdout.strip()
        s_proc = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if s_proc.returncode == 0 and s_proc.stdout.strip():
            head_sha = s_proc.stdout.strip().lower()
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    return branch, head_sha


def _derive_gh_auto_context(
    cmd: Sequence[str],
    *,
    session_id: str,
    cwd: Path,
    commit: str | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Derive ``(action_id, extra_payload_fields)`` for safe ``gh`` writes, or ``None``.

    Falls back to ``None`` (caller generates a random ID) when content is dynamic or
    unhashable (``--fill``/``-f``, ``--web``, ``--editor``, ``--body-file -`` stdin,
    unreadable ``--body-file``, or ``gh pr create`` without ``--head`` outside a valid git HEAD).
    ``commit`` derives the ID the command had when HEAD was at that commit.
    """
    if len(cmd) < 3:
        return None
    exe = os.path.basename(cmd[0]).lower()
    if exe not in ("gh", "gh.exe"):
        return None
    sub1, sub2 = cmd[1].lower(), cmd[2].lower()
    if (sub1, sub2) not in _GH_DETERMINISTIC_SUBCOMMANDS:
        return None

    norm = _normalize_gh_argv(cmd)
    has_head_flag = False
    has_positional_selector = False
    body_file_digests: list[str] = []

    idx = 3
    while idx < len(norm):
        tok = norm[idx]
        if tok == "--":
            if idx + 1 < len(norm):
                has_positional_selector = True
            break
        if tok in _GH_DYNAMIC_RANDOM_FLAGS:
            return None
        if (
            tok.startswith("-")
            and not tok.startswith("--")
            and len(tok) > 2
            and not tok.startswith(("-R", "-F", "-H", "-t", "-b", "-B"))
            and (set(tok[1:]) & {"f", "w", "e"})
        ):
            return None
        if tok == "-H" and idx + 1 < len(norm):
            has_head_flag = True
            idx += 2
            continue
        if tok == "-F" and idx + 1 < len(norm):
            body_path_raw = norm[idx + 1]
            if body_path_raw == "-":
                return None
            body_path = Path(body_path_raw).expanduser()
            if not body_path.is_absolute():
                body_path = cwd / body_path
            try:
                if not body_path.is_file() or body_path.stat().st_size > _MAX_GH_BODY_FILE_BYTES:
                    return None
                content_digest = hashlib.sha256(body_path.read_bytes()).hexdigest()
            except OSError:
                return None
            body_file_digests.append(content_digest)
            idx += 2
            continue
        if tok in _GH_VALUE_FLAGS:
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        has_positional_selector = True
        idx += 1

    extra: dict[str, Any] = {}
    if body_file_digests:
        extra["body_file_sha256"] = body_file_digests

    needs_branch_context = (sub1 == "pr" and sub2 == "create" and not has_head_flag) or (
        sub1 == "pr" and sub2 == "comment" and not has_positional_selector
    )
    if needs_branch_context:
        branch, head_sha = _resolve_git_head_identity(cwd)
        if not branch and not head_sha:
            return None
        extra["pr_head_branch"] = branch
        extra["pr_head_sha"] = commit or head_sha

    encoded = json.dumps(
        ["sidefx-cli-gh-v2", session_id, norm, extra],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    return f"gh-{sub1}-{sub2}-{hashlib.sha256(encoded).hexdigest()[:16]}", extra


def _find_comment_from_before_commit(
    journal: Journal,
    cmd: Sequence[str],
    current: tuple[str, dict[str, Any]],
    *,
    session_id: str,
    actor: str,
    cwd: Path,
) -> tuple[str, dict[str, Any]] | None:
    """Return the ID of the same ``gh pr comment`` from an earlier commit if this is its retry.

    After a new commit the same comment is a new one ("/retest"), unless the earlier attempt is
    unresolved, or was only reconciled after HEAD moved here.
    """
    if cmd[2].lower() != "comment" or "pr_head_sha" not in current[1]:
        return None
    if journal.list_actions(actor=actor, action_id=current[0]):
        return None
    log = _run_git(["log", "-g", "-n", "50", "--date=unix", "--format=%H %gd", "HEAD"], cwd=cwd)
    entries = re.findall(r"^([0-9a-f]+) .*@\{(\d+)\}$", log.stdout, re.MULTILINE) if log else []
    here_since = 0
    while entries and entries[0][0] == current[1]["pr_head_sha"]:
        here_since = int(entries.pop(0)[1])
    for commit in dict.fromkeys(sha for sha, _ in entries):
        earlier = _derive_gh_auto_context(cmd, session_id=session_id, cwd=cwd, commit=commit)
        if earlier is None:
            return None
        for row in journal.list_actions(actor=actor, action_id=earlier[0]):
            if row.status in (ActionStatus.PENDING, ActionStatus.UNKNOWN) or (
                row.status == ActionStatus.RECONCILED
                and datetime.fromisoformat(row.updated_at).timestamp() >= here_since
            ):
                return earlier
    return None


def _git_push_has_set_upstream(cmd: Sequence[str]) -> bool:
    """Return True if ``git push`` arguments include ``-u`` / ``--set-upstream``."""
    try:
        push_idx = list(cmd).index("push")
    except ValueError:
        return False
    for tok in cmd[push_idx + 1 :]:
        if tok == "--":
            break
        if tok in ("-u", "--set-upstream"):
            return True
        if (
            tok.startswith("-")
            and not tok.startswith("--")
            and not tok.startswith("-o")
            and "u" in tok[1:]
        ):
            return True
    return False


def _resolved_git_push_endpoint(push_spec: GitPushSpec) -> str | None:
    if not push_spec.remote:
        return None
    repo_cwd = Path(push_spec.cwd) if push_spec.cwd else Path.cwd()
    endpoint = _resolve_push_endpoint(push_spec.remote, cwd=repo_cwd)
    return redact_remote_for_display(endpoint)


def _derive_git_push_action_id(
    push_spec: GitPushSpec,
    *,
    session_id: str,
    disambiguator: str | None = None,
) -> str | None:
    endpoint = _resolved_git_push_endpoint(push_spec)
    if endpoint and push_spec.remote_ref and push_spec.expected_sha:
        parts: list[Any] = [
            "sidefx-cli-git-push-v2",
            endpoint,
            push_spec.remote_ref,
            push_spec.expected_sha.lower(),
        ]
        if disambiguator is not None:
            parts.append(disambiguator)
        encoded = json.dumps(parts, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        return f"git-push-{hashlib.sha256(encoded).hexdigest()[:16]}"
    if push_spec.is_delete and endpoint and push_spec.remote_ref:
        parts = ["sidefx-cli-git-push-delete-v2", session_id, endpoint, push_spec.remote_ref]
        if disambiguator is not None:
            parts.append(disambiguator)
        encoded = json.dumps(parts, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        return f"git-push-del-{hashlib.sha256(encoded).hexdigest()[:16]}"
    return None


def _redact_explicit_target(raw: str) -> str:
    """Strip credentials from a URL passed as ``--target``; other labels are kept as typed.

    A digest of the original stands in for the removed part, so two targets that differ only
    there stay two targets.
    """
    target = raw.strip()
    base = target.split("#", 1)[0] if re.search(r"#\d+$", target) else target
    if "://" not in base:
        return target
    http = base.lower().startswith(("http://", "https://"))
    redacted = _redact_url_for_display(base) if http else redact_remote_for_display(base)
    if redacted.lower() == base.lower():
        return target
    digest = hashlib.sha256(target.encode("utf-8", errors="replace")).hexdigest()[:8]
    return f"{redacted} <redacted:{digest}>"


# curl's short options that matter here, by canonical long name.
_CURL_SHORT_OPTIONS = {
    "X": "request",
    "d": "data",
    "F": "form",
    "T": "upload-file",
    "w": "write-out",
    "K": "config",
    "L": "location",
    "f": "fail",
    "i": "include",
    "v": "verbose",
    "D": "dump-header",
    "G": "get",
    "I": "head",
    ":": "next",
    "g": "globoff",
}
_CURL_SHORT_WITH_VALUE = frozenset("AbcCdDeEFHKmoPQrtTuUwxXyYz")
# Long options that take a value; unlisted ones count as switches.
_CURL_LONG_WITH_VALUE_NAMES = """
aws-sigv4 cacert capath cert cert-type ciphers config connect-timeout connect-to cookie cookie-jar
data data-ascii data-binary data-raw data-urlencode dns-servers doh-url dump-header
expect100-timeout form form-string header interface json keepalive-time key key-type limit-rate
max-filesize max-redirs max-time netrc-file noproxy oauth2-bearer output output-dir pass
pinnedpubkey preproxy proto proto-redir proxy proxy-header proxy-user range rate referer request
request-target resolve retry retry-delay retry-max-time socks5 socks5-hostname speed-limit
speed-time stderr tls-max trace trace-ascii unix-socket upload-file url url-query user user-agent
write-out
"""
_CURL_LONG_WITH_VALUE = frozenset(_CURL_LONG_WITH_VALUE_NAMES.split())
_CURL_BODY_OPTIONS = frozenset(
    {
        "data",
        "data-ascii",
        "data-binary",
        "data-raw",
        "data-urlencode",
        "form",
        "form-string",
        "json",
        "upload-file",
    }
)
_CURL_STATUS_VARIABLES = ("%{http_code}", "%{response_code}")


def _curl_options(argv: Sequence[str]) -> Iterator[tuple[str, str]]:
    """Yield ``(canonical option, value)`` pairs; positional URLs come out as ``url``."""
    args = list(argv[1:])
    while args:
        tok = args.pop(0)
        if tok.startswith("--") and len(tok) > 2:
            name, eq, value = tok[2:].partition("=")
            if not eq and name in _CURL_LONG_WITH_VALUE and args:
                value = args.pop(0)
            yield name, value
        elif tok.startswith("-") and len(tok) > 1 and tok != "--":
            for pos, char in enumerate(tok[1:], start=2):
                name = _CURL_SHORT_OPTIONS.get(char, char)
                if char in _CURL_SHORT_WITH_VALUE:
                    yield name, tok[pos:] or (args.pop(0) if args else "")
                    break
                yield name, ""
        elif tok != "--":
            yield "url", tok


def _curl_file_digests(argv: Sequence[str], *, cwd: Path) -> list[str]:
    """Hash the files a curl command sends, so the same argv with new content is a new payload."""
    names: list[str] = []
    for option, value in _curl_options(argv):
        if option in ("data", "data-ascii", "data-binary", "json") and value.startswith("@"):
            names.append(value[1:])
        elif option == "data-urlencode" and (match := re.match(r"[^=@]*@(.+)", value)):
            names.append(match.group(1))
        elif option == "form" and (match := re.match(r"[^=]*=[@<]([^;]+)", value)):
            names.append(match.group(1).strip('"'))
        elif option == "upload-file":
            names.append(value)
    digests: list[str] = []
    for name in names:
        path = cwd / name
        try:
            if path.is_file():  # skips `-` (stdin), pipes and devices, which cannot be re-read
                with path.open("rb") as handle:
                    digests.append(hashlib.file_digest(handle, "sha256").hexdigest())
        except OSError:
            continue
    return digests


def _curl_only_reads(options: Sequence[tuple[str, str]]) -> bool:
    names = {option for option, _ in options}
    if names & {"next", "config"}:
        return False  # a later request, or the config file, may write
    methods = [value.upper() for option, value in options if option == "request"]
    if methods:
        return methods[-1] in ("GET", "HEAD", "OPTIONS")
    return "get" in names or not names & _CURL_BODY_OPTIONS


def _curl_has_several_requests(options: Sequence[tuple[str, str]]) -> bool:
    names = [option for option, _ in options]
    # The brackets of an IPv6 host such as `http://[::1]:80/` are not a range.
    urls = [
        re.sub(r"^(\w+://)?([^/@]*@)?\[[0-9A-Fa-f:.%]+\]", "", value)
        for option, value in options
        if option == "url"
    ]
    globbing = "globoff" not in names and any(char in url for url in urls for char in "{[")
    return len(urls) > 1 or globbing or "next" in names


def _curl_may_send_again(argv: Sequence[str]) -> bool:
    """Return True when curl may have sent a write before the request that failed."""
    options = list(_curl_options(argv))
    return not _curl_only_reads(options) and (
        _curl_has_several_requests(options)
        or any(
            option in ("location", "location-trusted", "config")
            or (option == "retry" and value != "0")
            for option, value in options
        )
    )


def _curl_visible_status(
    options: Sequence[tuple[str, str]], stdout: str, stderr: str
) -> str | None:
    """Return the final HTTP status if the curl command was asked to print it."""
    if {option for option, _ in options} & {"include", "verbose", "dump-header"}:
        seen = re.findall(r"^(?:< )?HTTP/[\d.]+ (\d{3})\b", f"{stdout}\n{stderr}", re.MULTILINE)
        if seen:
            return seen[-1]
    formats = [value for option, value in options if option == "write-out"]
    if not formats:
        return None
    text = formats[-1].replace("\\n", "\n").replace("\\t", "\t").replace("\\r", "\r")
    parts = re.split(r"(%\{[^}]*\})", text.rstrip())
    if sum(part in _CURL_STATUS_VARIABLES for part in parts) != 1:
        return None
    pattern = "".join(
        r"(\d{3})"
        if part in _CURL_STATUS_VARIABLES
        else (".*?" if part.startswith("%{") else re.escape(part))
        for part in parts
    )
    match = re.search(rf"{pattern}\Z", stdout.rstrip())
    return match.group(1) if match else None


def _curl_unproven_write(argv: Sequence[str], stdout: str, stderr: str) -> str | None:
    """Explain why exit 0 does not prove that the server accepted this curl write, or None.

    curl exits 0 for every HTTP answer, a 500 included, unless ``-f`` is given. sidefx cannot
    ask curl for the status without changing the command, so it uses the status when the command
    already prints it (``-i``, ``-v``, ``-w '%{http_code}'``) and otherwise records ``unknown``
    rather than a confirmation nobody saw. ``-f`` is taken as proof although it lets a 3xx
    redirect through: that answer is invisible here, and most ``curl -fsS`` writes never get one.
    """
    options = list(_curl_options(argv))
    names = {option for option, _ in options}
    if "config" not in names and _curl_only_reads(options):
        return None
    fails_on_error = bool(names & {"fail", "fail-with-body"})
    if _curl_has_several_requests(options) and not (fails_on_error and "fail-early" in names):
        return (
            "with several URLs its exit code covers only the last one, "
            "unless -f and --fail-early are set"
        )
    status = _curl_visible_status(options, stdout, stderr)
    if status is not None:
        return None if status.startswith("2") else f"the server answered HTTP {status}"
    if fails_on_error:
        return None
    return "without -f, curl also exits 0 when the server answers HTTP 4xx or 5xx"


def _build_command_plan(
    cmd: Sequence[str],
    *,
    actor: str,
    action_id: str,
    explicit_target: str | None,
    explicit_tool: str | None,
    cwd: Path,
    github_api_url: str | None = None,
    probe_git_remote: bool = True,
    probe_timeout_seconds: float = 15.0,
    pre_inspected_push: GitPushSpec | None = None,
    use_normalized_gh_payload: bool = False,
    gh_extra_payload: dict[str, Any] | None = None,
    use_normalized_git_push_payload: bool = False,
    as_recorded_by: str | None = None,
) -> _CommandPlan:
    """Resolve target, payload and argv for one command.

    ``as_recorded_by`` ("0.1.2" or "0.1.0") rebuilds the journal key of an older release, whose
    targets were not redacted and whose curl payload ignored the content of ``@file`` arguments.
    """
    if not cmd:
        raise ValueError("Wrapped command must not be empty")
    if explicit_target and as_recorded_by is None:
        explicit_target = _redact_explicit_target(explicit_target)

    exe = os.path.basename(cmd[0]).lower()
    orig_argv = list(cmd)
    configured_gh_api = _resolve_configured_github_api_base(github_api_url)

    # 1. `gh` commands (reconcilable writes + all other `gh` commands treated safely as kind="gh")
    if exe in ("gh", "gh.exe"):
        sub1 = cmd[1].lower() if len(cmd) >= 2 else ""
        sub2 = cmd[2].lower() if len(cmd) >= 3 else ""
        gh_kind: str | None = None
        default_tool: str | None = None
        if sub1 == "issue" and sub2 == "create":
            gh_kind = "issue"
            default_tool = "gh_issue_create"
        elif sub1 == "pr" and sub2 == "create":
            gh_kind = "pr"
            default_tool = "gh_pr_create"
        elif sub1 == "issue" and sub2 == "comment":
            gh_kind = "comment"
            default_tool = "gh_issue_comment"
        elif sub1 == "pr" and sub2 == "comment":
            gh_kind = "comment"
            default_tool = "gh_pr_comment"

        if gh_kind is not None and default_tool is not None:
            repo, issue_number, repo_inferred, host_unverified = _extract_gh_repo_and_number(
                cmd,
                explicit_target=explicit_target,
                cwd=cwd,
                github_api_url=github_api_url,
            )
            target = (
                explicit_target.strip()
                if explicit_target and explicit_target.strip()
                else (
                    f"{repo}#{issue_number}"
                    if repo and issue_number is not None
                    else (repo or "github")
                )
            )
            tool_name = explicit_tool.strip() if explicit_tool else default_tool
            marker = derive_marker(actor, target, action_id)
            exec_argv, injected = inject_marker_into_gh_args(cmd, marker)
            meta: dict[str, Any] = {
                "adapter": "github",
                "kind": gh_kind,
                "marker_injected": injected,
                "repo_inferred": repo_inferred,
                "host_unverified": host_unverified,
            }
            if repo is not None:
                meta["repo"] = repo
            if issue_number is not None:
                meta["issue_number"] = issue_number
            if (
                configured_gh_api != DEFAULT_GITHUB_API_URL
                and _redact_url_for_display(configured_gh_api) == configured_gh_api
            ):
                # A later reconcile against another API host must not read "absent" there.
                meta["api_base_url"] = configured_gh_api
            payload: dict[str, Any] = {
                "argv": _normalize_gh_argv(orig_argv) if use_normalized_gh_payload else orig_argv,
                "target": target,
                "tool_name": tool_name,
            }
            if use_normalized_gh_payload and gh_extra_payload:
                payload.update(gh_extra_payload)
            return _CommandPlan(
                tool_name=tool_name,
                target=target,
                display_summary=f"gh {sub1} {sub2} ({target})",
                meta=meta,
                payload=payload,
                exec_argv=exec_argv,
                is_reconcilable=True,
                kind="gh",
            )

        # Other `gh` subcommands (e.g., `gh api`, `gh pr merge`): non-reconcilable,
        # but STILL classified as kind="gh" so non-zero exits mark `unknown` (never double-write!).
        safe_sub = "_".join(
            re.sub(r"[^A-Za-z0-9._-]+", "_", part) for part in orig_argv[1:3] if part
        )
        tool_name = (
            explicit_tool.strip() if explicit_tool else (f"gh_{safe_sub}" if safe_sub else "gh")
        )
        target = (
            explicit_target.strip() if explicit_target and explicit_target.strip() else "github"
        )
        payload = {
            "argv": orig_argv,
            "target": target,
            "tool_name": tool_name,
        }
        return _CommandPlan(
            tool_name=tool_name,
            target=target,
            display_summary=f"gh {sub1} {sub2}".strip(),
            meta={},
            payload=payload,
            exec_argv=orig_argv,
            is_reconcilable=False,
            kind="gh",
        )

    # 2. `git push`
    push_spec = (
        pre_inspected_push
        if pre_inspected_push is not None
        else inspect_git_push(
            cmd,
            cwd=cwd,
            probe_remote=probe_git_remote,
            timeout_seconds=probe_timeout_seconds,
        )
    )
    if push_spec is not None:
        tool_name = explicit_tool.strip() if explicit_tool else "git_push"
        safe_remote = redact_remote_for_display(push_spec.remote) if push_spec.remote else None
        default_target = (
            f"{safe_remote}:{push_spec.remote_ref}"
            if safe_remote and push_spec.remote_ref
            else (safe_remote or "git")
        )
        target = (
            explicit_target.strip()
            if explicit_target and explicit_target.strip()
            else default_target
        )
        if use_normalized_git_push_payload:
            payload = {
                "endpoint": _resolved_git_push_endpoint(push_spec),
                "target": target,
                "tool_name": tool_name,
                "remote_ref": push_spec.remote_ref,
                "expected_sha": push_spec.expected_sha,
                "is_delete": push_spec.is_delete,
            }
        else:
            payload = {
                "argv": orig_argv,
                "target": target,
                "tool_name": tool_name,
                "remote": safe_remote,
                "remote_ref": push_spec.remote_ref,
                "expected_sha": push_spec.expected_sha,
                "is_delete": push_spec.is_delete,
            }
        return _CommandPlan(
            tool_name=tool_name,
            target=target,
            display_summary=f"git push {default_target}",
            meta=push_spec.to_meta(),
            payload=payload,
            exec_argv=orig_argv,
            is_reconcilable=push_spec.reconcilable,
            kind="git_push",
        )

    # 3. `curl` (including strictly validated GitHub REST POST detection)
    if exe in ("curl", "curl.exe"):
        probe_url, _, _, _ = _inspect_curl_command(
            cmd, marker="placeholder", configured_github_api_url=configured_gh_api
        )
        redacted_url = _redact_url_for_display(probe_url) if probe_url else None
        if as_recorded_by == "0.1.0":
            redacted_url = probe_url
        tool_name = explicit_tool.strip() if explicit_tool else "curl"
        target = (
            explicit_target.strip()
            if explicit_target and explicit_target.strip()
            else (redacted_url or "curl")
        )
        marker = derive_marker(actor, target, action_id)
        _, curl_meta, exec_argv, is_gh_post = _inspect_curl_command(
            cmd, marker=marker, configured_github_api_url=configured_gh_api
        )
        if is_gh_post and not explicit_tool:
            tool_name = "github_post"
        payload = {
            "argv": orig_argv,
            "target": target,
            "tool_name": tool_name,
        }
        files_sha256 = _curl_file_digests(cmd, cwd=cwd) if as_recorded_by is None else []
        if files_sha256:
            payload["files_sha256"] = files_sha256
        return _CommandPlan(
            tool_name=tool_name,
            target=target,
            display_summary=f"curl {target}",
            meta=curl_meta,
            payload=payload,
            exec_argv=exec_argv,
            is_reconcilable=is_gh_post,
            kind="curl",
        )

    # 4. Generic CLI mutation (avoid logging raw CLI arguments that may contain secrets!)
    safe_tool = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(cmd[0])) or "cli_cmd"
    tool_name = explicit_tool.strip() if explicit_tool else safe_tool
    target = explicit_target.strip() if explicit_target and explicit_target.strip() else safe_tool
    payload = {
        "argv": orig_argv,
        "target": target,
        "tool_name": tool_name,
    }
    return _CommandPlan(
        tool_name=tool_name,
        target=target,
        display_summary=f"{safe_tool} ({len(orig_argv) - 1} arg(s))",
        meta={},
        payload=payload,
        exec_argv=orig_argv,
        is_reconcilable=False,
        kind="generic",
    )


def _extract_json_html_url(stdout: str) -> str | None:
    stripped = stdout.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    try:
        parsed = json.loads(stripped)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    html_url = parsed.get("html_url")
    if isinstance(html_url, str) and html_url.strip().startswith(("http://", "https://")):
        return html_url.strip()
    return None


def _extract_result_ref(plan: _CommandPlan, stdout: str) -> tuple[str | None, bool]:
    """Extract ``(result_ref, confirmed_ok)`` from a zero-exit subprocess stdout.

    For recognized GitHub REST ``curl`` POSTs, ``curl`` exits 0 on HTTP 4xx/5xx unless
    ``-f`` was passed; therefore we confirm ONLY when a valid JSON response containing
    ``html_url`` is returned. Otherwise ``confirmed_ok=False`` so wrap marks ``unknown``
    instead of falsely confirming a rejected write!
    """
    if plan.kind == "git_push":
        remote = plan.meta.get("remote")
        remote_ref = plan.meta.get("remote_ref")
        expected_sha = plan.meta.get("expected_sha")
        if plan.meta.get("is_delete") and remote and remote_ref:
            return f"deleted {remote} {remote_ref}", True
        if remote and remote_ref and isinstance(expected_sha, str) and expected_sha:
            return f"{remote} {remote_ref}@{expected_sha[:12]}", True

    if plan.kind == "curl" and plan.meta.get("adapter") == "github":
        html_url = _extract_json_html_url(stdout)
        if html_url is not None:
            return html_url, True
        return None, False

    # Prefer JSON html_url over arbitrary URLs (such as API `url` or `documentation_url`).
    json_url = _extract_json_html_url(stdout)
    if json_url is not None:
        return json_url, True

    m_gh = _GH_ISSUE_URL_RE.search(stdout)
    if m_gh:
        return m_gh.group(0).rstrip(".,);]"), True

    m_url = _URL_RE.search(stdout)
    if m_url:
        return _redact_url_for_display(m_url.group(0).rstrip(".,);]")), True

    return None, True


# A command's stderr also names options and settings (`[--timeout TIMEOUT]`, "timeout=30s", a
# help text). Only wording that reports a timeout counts.
_TIMEOUT_EVENT_RE = re.compile(
    r"\b[A-Za-z]*(?:Time[Oo]ut(?:Error|Exception|Expired)"
    r"|(?:Read|Write|Request|Socket|Network)Timeout)\b(?!'|:\s*$)"
    r"|\bTimeout::Error\b|\(Timeout\)|\.Timeout of \d|\b(?:UND_)?ERR_[A-Z_]*TIMEOUT\b"
    r"|(?i:\b(?:i/o|gateway) time-?out\b(?!\s*[=:(]?\s*\d))"
    r"|(?i:(?:^|:\s|\b\d{3}\s|^upstream )"
    r"(?:read|write|request|response|connection|socket|network|operation) time-?out[.\"']*\s*$)"
    r"|(?i:\b(?:read|write|request|response|connection|socket|network|operation)"
    r" time-?out (?:at:|(?:while|error|on endpoint)\b))"
    r"|(?i:\btime-?out (?:was )?"
    r"(?:exceeded|expired|reached|occurred|while|waiting|awaiting|after \d))"
    r"|(?i:\btimeout (?:of )?\d+ ?m?s exceeded\b)|(?i:\bdue to (?:a )?time-?out\b)"
    r"|(?i:(?:error|failed|fatal|exception):\s*time-?out\s*$)",
    re.MULTILINE,
)


# Wording that means a lost reply in an MCP error, but not in a script's own output: a shell
# syntax error, "Operation aborted.", or an answer of "n" to a prompt.
_NOT_A_LOST_REPLY_RE = re.compile(
    r"(?i:unexpected eof while (?:looking|parsing))"
    r"|(?i:(?<!connection )(?<!request )(?<!stream )(?<!body )(?<! was )(?<! been )\baborted\b)"
    r"|(?i:^(?:error:\s*)?cancell?ed\.?\s*$)"
    r"|(?i:\byaml: line \d+: .*\bunexpected eof\b)|(?i:\bbroken pipeline)|\bEPIPE_\w+"
    r"|(?i:(?<![a-z])[a-z_-]*time[\s-]?out)",
    re.MULTILINE,
)


def _reports_lost_reply(stderr: str) -> bool:
    tail = stderr[-_STDERR_TAIL_CHARS:]
    return _TIMEOUT_EVENT_RE.search(tail) is not None or _is_ambiguous_error_text(
        _NOT_A_LOST_REPLY_RE.sub("", tail)
    )


_READ_ONLY_GIT_SUBCOMMANDS = frozenset(
    {
        "blame",
        "cat-file",
        "describe",
        "diff",
        "for-each-ref",
        "grep",
        "help",
        "log",
        "ls-files",
        "ls-remote",
        "ls-tree",
        "merge-base",
        "name-rev",
        "rev-list",
        "rev-parse",
        "shortlog",
        "show",
        "show-ref",
        "status",
        "version",
    }
)
_GIT_GLOBAL_VAL_FLAGS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
)
_READ_ONLY_GH_GROUPS = frozenset(
    {
        "attestation",
        "cache",
        "gist",
        "issue",
        "label",
        "pr",
        "project",
        "release",
        "repo",
        "ruleset",
        "run",
        "workflow",
    }
)
_READ_ONLY_GH_VERBS = frozenset({"checks", "diff", "list", "ls", "status", "view"})
_READ_ONLY_CLI_COMMANDS = frozenset(
    {
        "ag",
        "cat",
        "cmp",
        "date",
        "df",
        "diff",
        "du",
        "file",
        "grep",
        "head",
        "id",
        "jq",
        "less",
        "ls",
        "md5",
        "md5sum",
        "more",
        "printenv",
        "ps",
        "pwd",
        "rg",
        "sha256sum",
        "shasum",
        "stat",
        "tail",
        "tree",
        "type",
        "uname",
        "wc",
        "which",
        "whoami",
        "yq",
    }
)


def _is_read_only_cli_command(cmd: Sequence[str]) -> bool:
    """Return True when ``cmd`` is clearly a read-only CLI invocation."""
    if not cmd:
        return False
    exe = Path(cmd[0]).name.lower()
    if exe.endswith(".exe"):
        exe = exe[:-4]
    args = list(cmd[1:])

    if exe == "git":
        idx = 0
        while idx < len(args):
            tok = args[idx]
            if tok in ("-h", "--help", "-v", "--version"):
                return True
            if tok in _GIT_GLOBAL_VAL_FLAGS:
                idx += 2
                continue
            if tok.startswith("-"):
                idx += 1
                continue
            return tok in _READ_ONLY_GIT_SUBCOMMANDS
        return False

    if exe == "gh":
        words: list[str] = []
        idx = 0
        while idx < len(args) and len(words) < 2:
            tok = args[idx]
            if tok in ("-R", "--repo"):
                idx += 2
                continue
            if tok.startswith("-"):
                idx += 1
                continue
            words.append(tok.lower())
            idx += 1
        if not words:
            return any(tok in ("-h", "--help", "--version") for tok in args)
        first = words[0]
        if first in ("status", "version", "help", "search"):
            return True
        if first == "auth" and len(words) >= 2 and words[1] == "status":
            return True
        return first in _READ_ONLY_GH_GROUPS and len(words) >= 2 and words[1] in _READ_ONLY_GH_VERBS

    return exe in _READ_ONLY_CLI_COMMANDS


def _is_ambiguous_nonzero_exit(plan: _CommandPlan, returncode: int, stderr: str = "") -> bool:
    """Decide whether a non-zero exit could have occurred AFTER a remote side effect landed.

    Safety rules:
      - Process killed by signal (``returncode < 0``) or shell signal/timeout exit
        (``returncode >= 128`` or ``124``) is ALWAYS ambiguous -> ``unknown``.
      - Wrapped ``gh`` and ``git push`` commands exiting non-zero are treated as
        ``unknown`` so post-write response-loss crashes are reconciled on retry rather
        than blindly re-executed. The exception is a push that git's own output shows was
        refused, or that failed before it sent anything.
      - Wrapped ``curl`` commands are ``failed`` ONLY for pre-connect/usage exit codes
        (2, 3, 5, 6, 7, 60), and only when curl cannot have sent an earlier request (redirects,
        retries, several URLs); all other curl non-zero exits are ``unknown``.
      - Generic non-reconcilable commands exiting ``1..125`` (excluding 124) are ``failed``,
        unless they exit 28 (curl's timeout code, passed on by ``set -e`` scripts) or end with
        the error text of a lost connection or a timeout.
    """
    if (
        plan.kind == "git_push"
        and returncode in (1, 128)
        and push_was_refused(plan.exec_argv, stderr)
    ):
        return False
    if returncode < 0 or returncode >= 128 or returncode == EXIT_TIMEOUT:
        return True
    if plan.kind in ("gh", "git_push") or plan.is_reconcilable:
        return True
    if plan.kind == "curl":
        if returncode not in _CURL_PRE_CONNECT_EXIT_CODES:
            return True
        return returncode != _CURL_USAGE_EXIT_CODE and _curl_may_send_again(plan.exec_argv)
    return returncode == _CURL_TIMEOUT_EXIT_CODE or _reports_lost_reply(stderr)


def _signal_group(proc: subprocess.Popen[bytes], sig: int) -> bool:
    """Signal the child's process group (its own session, so the group ID is its PID)."""
    try:
        os.killpg(proc.pid, sig)
    except OSError:
        return False
    return True


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> tuple[bytes, bytes]:
    """Terminate a child and its POSIX process group, and return the output it left behind.

    The command gets ``_TERM_GRACE_SECONDS`` after SIGTERM to finish or roll back its work.
    """
    out_b, err_b = b"", b""
    if os.name == "posix":
        _signal_group(proc, signal.SIGTERM)
        deadline = time.monotonic() + _TERM_GRACE_SECONDS
        # A shell dies at once; the program it was running still gets its time.
        while time.monotonic() < deadline and (proc.poll() is None or _signal_group(proc, 0)):
            # Keep reading, so a child that logs its cleanup never blocks on a full pipe.
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.communicate(timeout=0.05)
                time.sleep(0.02)
        # ALWAYS send SIGKILL to the process group even if the leader already exited
        # so any SIGTERM-ignoring grandchildren are terminated.
        _signal_group(proc, signal.SIGKILL)
    else:
        with contextlib.suppress(OSError):
            proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        out_b, err_b = proc.communicate(timeout=2.0)
    return out_b or b"", err_b or b""


class _StopSignals:
    """Turns the first SIGINT/SIGTERM/SIGHUP into cleanup and any further one into SIGKILL.

    Raising a second time would abort the cleanup and leave the child running.
    """

    def __init__(self) -> None:
        self.proc: subprocess.Popen[bytes] | None = None
        self.first: int | None = None

    def __call__(self, signum: int, _frame: Any) -> None:
        if self.first is None:
            self.first = signum
            if self.proc is not None:
                raise _SignalTermination(signum)
        elif self.proc is not None:
            _signal_group(self.proc, signal.SIGKILL)

    def watch(self, proc: subprocess.Popen[bytes]) -> None:
        """Start covering ``proc``, acting on a signal that arrived while it was starting."""
        self.proc = proc
        if self.first is not None:
            raise _SignalTermination(self.first)


def _run_subprocess(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_seconds: float,
    env: dict[str, str] | None = None,
) -> tuple[int | None, bytes, bytes, str | None, int | None]:
    """Execute ``argv`` in binary mode with process-group isolation and signal cleanup.

    Returns ``(returncode_or_none, stdout_bytes, stderr_bytes, error_kind, term_signum)``.
    Binary capture prevents ``UnicodeDecodeError`` from crashing after a side effect lands.
    """
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": env,
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True

    installed_signals: list[tuple[int, Any]] = []
    stop_signals = _StopSignals()
    if os.name == "posix" and threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            # `nohup` and background jobs start sidefx with the signal ignored: keep it so.
            if sig != signal.SIGTERM and signal.getsignal(sig) is signal.SIG_IGN:
                continue
            with contextlib.suppress(OSError, ValueError):
                installed_signals.append((sig, signal.signal(sig, stop_signals)))

    try:
        try:
            proc = subprocess.Popen(list(argv), **popen_kwargs)
        except FileNotFoundError as exc:
            return None, b"", str(exc).encode("utf-8", errors="replace"), "not_found", None
        except PermissionError as exc:
            return None, b"", str(exc).encode("utf-8", errors="replace"), "permission", None
        except OSError as exc:
            return None, b"", str(exc).encode("utf-8", errors="replace"), "os_error", None

        try:
            stop_signals.watch(proc)
            out_b, err_b = proc.communicate(timeout=timeout_seconds)
            return proc.returncode, out_b or b"", err_b or b"", None, None
        except subprocess.TimeoutExpired as exc:
            if proc.poll() is not None:
                # The command itself finished; something it left in the background still holds
                # its output open. Report the command's own result and leave that process alone.
                return proc.returncode, exc.output or b"", exc.stderr or b"", None, None
            return None, *_kill_process_tree(proc), "timeout", None
        except _SignalTermination as exc:
            return None, *_kill_process_tree(proc), "signal", exc.signum
        except KeyboardInterrupt:
            return None, *_kill_process_tree(proc), "interrupted", signal.SIGINT
        except BaseException:
            _kill_process_tree(proc)
            raise
    finally:
        for sig, prev in installed_signals:
            with contextlib.suppress(OSError, ValueError):
                signal.signal(sig, prev)


class _JournalWriteFailed(Exception):
    """The command ran, but its outcome could not be stored. The row is still ``pending``."""


def _safe_finalize(
    journal: Journal,
    *,
    fn_name: str,
    actor: str,
    target: str,
    action_id: str,
    attempt: int,
    result_ref: str | None = None,
    error: str | None = None,
) -> tuple[ActionStatus | None, str | None, str | None]:
    """Apply an attempt-fenced journal finalizer, handling concurrent external transitions safely.

    Returns ``(final_status, final_result_ref, conflict_message_or_none)``.
    """
    try:
        if fn_name == "confirmed":
            rec = journal.mark_confirmed(
                actor, target, action_id, attempt=attempt, result_ref=result_ref
            )
        elif fn_name == "failed":
            rec = journal.mark_failed(actor, target, action_id, attempt=attempt, error=error)
        elif fn_name == "unknown":
            rec = journal.mark_unknown(actor, target, action_id, attempt=attempt, error=error)
        else:
            raise ValueError(f"Unknown finalizer: {fn_name}")
        return rec.status, rec.result_ref, None
    except (StaleAttemptError, InvalidStateTransitionError) as exc:
        if fn_name == "confirmed" and isinstance(exc, InvalidStateTransitionError):
            # Someone gave up on this attempt while it was still running, and it succeeded.
            with contextlib.suppress(StaleAttemptError, InvalidStateTransitionError):
                rec = journal.mark_reconciled(
                    actor, target, action_id, attempt=attempt, result_ref=result_ref
                )
                return rec.status, rec.result_ref, None
        latest = journal.get_action(actor, target, action_id)
        status = latest.status if latest is not None else None
        ref = latest.result_ref if latest is not None else result_ref
        return status, ref, f"Journal state changed concurrently during execution: {exc}"
    except (JournalError, sqlite3.Error) as exc:
        raise _JournalWriteFailed(str(exc)) from exc


def _find_recorded_plan(
    journal: Journal,
    plans: Sequence[_CommandPlan],
    *,
    actor: str,
    action_id: str,
) -> _CommandPlan | None:
    """Return the first plan whose exact key and payload are already in the journal."""
    for plan in plans:
        row = journal.get_action(actor, plan.target, action_id)
        if (
            row is not None
            and row.tool_name == plan.tool_name
            and row.payload_hash == compute_payload_hash(plan.payload)
        ):
            return plan
    return None


def _overwrites_unseen_commits(
    journal: Journal, spec: GitPushSpec, argv: Sequence[str], *, session_id: str, actor: str
) -> bool:
    """Return True if repeating this forced push would drop commits that sidefx did not push.

    Fine: the ref is gone, it is an ancestor of the pushed commit, or it is at a commit that a
    recorded push put there (force-pushing A, then B, then A again), or the command itself names
    that commit in ``--force-with-lease=<ref>:<sha>``.
    """
    if not spec.is_force or spec.is_delete or spec.before_sha is None or not spec.expected_sha:
        return False
    for tok in argv:
        lease = re.fullmatch(r"--force-with-lease=[^:]+:([0-9a-fA-F]{7,64})", tok)
        if lease and spec.before_sha.startswith(lease.group(1).lower()):
            return False
    ancestry = _run_git(
        ["merge-base", "--is-ancestor", spec.before_sha, spec.expected_sha], cwd=Path(spec.cwd)
    )
    if ancestry is not None and ancestry.returncode == 0:
        return False
    own_id = _derive_git_push_action_id(
        replace(spec, expected_sha=spec.before_sha), session_id=session_id
    )
    return not (
        own_id
        and any(
            row.status in (ActionStatus.CONFIRMED, ActionStatus.RECONCILED)
            for row in journal.list_actions(actor=actor, action_id=own_id)
        )
    )


def wrap_command(
    cmd: Sequence[str],
    *,
    journal: Journal,
    action_id: str | None = None,
    random_action_id: bool = False,
    session_id: str = "default",
    actor: str = "agent",
    target: str | None = None,
    tool_name: str | None = None,
    timeout_seconds: float = 30.0,
    min_retry_age_seconds: float | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    reconcilers: Sequence[Reconciler] | None = None,
    github_api_url: str | None = None,
    auto_reconcile: bool = True,
) -> WrapResult:
    """Wrap a mutating CLI command with write-ahead journaling and safe reconciliation.

    Guarantees:
      - Writes a durable ``pending`` journal row BEFORE spawning any subprocess.
      - Rejects reused ``action_id`` with modified payload before dispatch.
      - Replays already ``confirmed`` / ``reconciled`` results without re-execution.
      - Never blindly re-executes a ``pending`` or ``unknown`` action:
        - Automatically reconciles (unless ``auto_reconcile=False``).
        - On ``FOUND``: marks ``reconciled`` and returns recovered ``result_ref`` (0 writes).
        - On ``NOT_FOUND`` for an already-terminated ``unknown`` action whose age is at
          least ``min_retry_age_seconds``: marks prior attempt ``failed`` (attempt-fenced)
          and re-claims atomically to retry once.
        - On ``PENDING`` action (or ``unknown`` younger than ``min_retry_age_seconds``):
          NEVER auto-retries on ``NOT_FOUND`` because a local worker or slow remote server
          may still be committing!
        - On ``UNKNOWN``: blocks retry and returns ``EXIT_OUTCOME_UNKNOWN``.
    """
    if not cmd:
        raise ValueError("Wrapped command must not be empty")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
        or timeout_seconds > MAX_TIMEOUT_SECONDS
    ):
        raise ValueError(
            f"timeout_seconds must be a finite number > 0 and <= {int(MAX_TIMEOUT_SECONDS)}"
        )
    if min_retry_age_seconds is not None and (
        isinstance(min_retry_age_seconds, bool)
        or not isinstance(min_retry_age_seconds, (int, float))
        or not math.isfinite(min_retry_age_seconds)
        or min_retry_age_seconds < 0
    ):
        raise ValueError("min_retry_age_seconds must be a finite number >= 0")
    if action_id is not None and random_action_id:
        raise ValueError("Cannot specify both action_id and random_action_id")

    effective_cwd = (cwd if cwd is not None else Path.cwd()).resolve()
    typed_cmd = cmd
    cmd = _canonical_gh_argv(cmd)

    # Reading the remote before a push counts towards the command's own timeout.
    started = time.monotonic()
    pre_push_spec = inspect_git_push(
        cmd, cwd=effective_cwd, probe_remote=True, timeout_seconds=min(timeout_seconds, 15.0)
    )
    probe_seconds = time.monotonic() - started if pre_push_spec is not None else 0.0
    no_write_flag = (
        "--dry-run"
        if pre_push_spec is not None and is_dry_run_push(pre_push_spec)
        else _gh_no_write_flag(cmd)
    )
    if no_write_flag is not None:
        return _run_unrecorded(
            typed_cmd,
            flag=no_write_flag,
            target=target or "",
            cwd=effective_cwd,
            timeout_seconds=timeout_seconds,
            env=env,
        )
    if probe_seconds >= timeout_seconds:
        return WrapResult(
            exit_code=EXIT_TIMEOUT,
            action_id=action_id or "",
            marker="",
            target=target or "",
            tool_name=tool_name or "git_push",
            status=None,
            executed=False,
            error=(
                f"Timed out after {timeout_seconds:g}s while reading the remote before the push. "
                "This run pushed nothing and recorded nothing"
            ),
        )

    auto_gh_id = False
    gh_extra_payload: dict[str, Any] | None = None
    auto_git_push_id = False
    used_fallback_random_id = False
    if action_id is not None:
        resolved_action_id = action_id.strip()
        if not resolved_action_id:
            raise ValueError("action_id must not be empty")
    elif random_action_id:
        resolved_action_id = f"cli-{uuid.uuid4().hex[:16]}"
    else:
        gh_auto = _derive_gh_auto_context(cmd, session_id=session_id, cwd=effective_cwd)
        derived_id: str | None = None
        if gh_auto is not None:
            derived_id, gh_extra_payload = (
                _find_comment_from_before_commit(
                    journal, cmd, gh_auto, session_id=session_id, actor=actor, cwd=effective_cwd
                )
                or gh_auto
            )
            auto_gh_id = True
        elif pre_push_spec is not None:
            derived_id = _derive_git_push_action_id(pre_push_spec, session_id=session_id)
            auto_git_push_id = derived_id is not None
        if derived_id is not None:
            resolved_action_id = derived_id
        else:
            resolved_action_id = f"cli-{uuid.uuid4().hex[:16]}"
            used_fallback_random_id = True

    def plan_for(argv: Sequence[str], as_recorded_by: str | None = None) -> _CommandPlan:
        return _build_command_plan(
            argv,
            actor=actor,
            action_id=resolved_action_id,
            explicit_target=target,
            explicit_tool=tool_name,
            cwd=effective_cwd,
            github_api_url=github_api_url,
            pre_inspected_push=pre_push_spec,
            use_normalized_gh_payload=auto_gh_id,
            gh_extra_payload=gh_extra_payload,
            use_normalized_git_push_payload=auto_git_push_id,
            as_recorded_by=as_recorded_by,
        )

    plan = plan_for(cmd)
    if pre_push_spec is not None and pre_push_spec.delete_ref_guessed:
        # Neither a branch nor a tag has this name any more. If the journal knows the tag's
        # deletion, this is a retry of that one.
        branch_id, branch_spec = resolved_action_id, pre_push_spec
        ref_name = (pre_push_spec.remote_ref or "").removeprefix("refs/heads/")
        pre_push_spec = replace(pre_push_spec, remote_ref=f"refs/tags/{ref_name}")
        if auto_git_push_id:
            resolved_action_id = (
                _derive_git_push_action_id(pre_push_spec, session_id=session_id) or branch_id
            )
        tag_plan = plan_for(cmd)
        if _find_recorded_plan(journal, [tag_plan], actor=actor, action_id=resolved_action_id):
            plan = tag_plan
        else:
            resolved_action_id, pre_push_spec = branch_id, branch_spec
    if (action_id is not None or target is not None) and not _find_recorded_plan(
        journal, [plan], actor=actor, action_id=resolved_action_id
    ):
        # A row written by an older release keeps its old key, so an upgrade never re-sends it.
        older = [plan_for(typed_cmd, as_recorded_by=release) for release in ("0.1.2", "0.1.0")]
        plan = (
            _find_recorded_plan(journal, older, actor=actor, action_id=resolved_action_id) or plan
        )

    summary_str = format_summary_with_meta(plan.display_summary, plan.meta)
    expected_marker = derive_marker(actor, plan.target, resolved_action_id)

    try:
        begin_res = journal.begin_action(
            action_id=resolved_action_id,
            session_id=session_id,
            actor=actor,
            surface=Surface.CLI,
            tool_name=plan.tool_name,
            target=plan.target,
            payload=plan.payload,
            marker=expected_marker,
            summary=summary_str,
        )
    except PayloadMismatchError as exc:
        return WrapResult(
            exit_code=EXIT_PAYLOAD_MISMATCH,
            action_id=resolved_action_id,
            marker=expected_marker,
            target=plan.target,
            tool_name=plan.tool_name,
            status=None,
            executed=False,
            error=payload_mismatch_message(exc, id_source="--action-id", payload_noun="command"),
        )

    notice: str | None = (
        "sidefx: repeats are not blocked without --action-id; pass --action-id <id> to block "
        "duplicates, or --random-action-id to hide this notice."
        if used_fallback_random_id and not _is_read_only_cli_command(cmd)
        else None
    )
    if action_id is not None and begin_res.decision == BeginDecision.PROCEED:
        others = [
            row
            for row in journal.list_actions(actor=actor, action_id=resolved_action_id)
            if row.target != plan.target
        ]
        if others and not begin_res.retried:
            notice = (
                f"sidefx: warning: action ID {resolved_action_id!r} is already "
                f"{others[0].status.value} for target {_redact_secrets_in_text(others[0].target)!r}"
                f", but this command has target {_redact_secrets_in_text(plan.target)!r}, so it "
                "ran as a separate action. For a retry, repeat the command exactly or pass the "
                "same --target."
            )

    # For auto-derived `git push` IDs on REPLAY:
    #   1. If `before_known` is False (pre-push `ls-remote` probe failed/timed out), refuse
    #      to blindly replay exit 0 because the remote ref may have moved or been deleted!
    #   2. If the remote ref has moved/been deleted OR `-u`/`--set-upstream` was requested
    #      (which has a local git-config side effect even when remote is up to date), execute
    #      under a disambiguated ID instead of silently skipping.
    if (
        begin_res.decision == BeginDecision.REPLAY
        and auto_git_push_id
        and pre_push_spec is not None
    ):
        if not pre_push_spec.before_known:
            rec_unverified = begin_res.record
            msg = (
                f"OUTCOME UNKNOWN — reconcile before retrying "
                f"(action_id={rec_unverified.action_id}, marker={rec_unverified.marker}): "
                "could not verify remote ref via git ls-remote before replaying prior push"
            )
            return WrapResult(
                exit_code=EXIT_OUTCOME_UNKNOWN,
                action_id=rec_unverified.action_id,
                marker=rec_unverified.marker,
                target=rec_unverified.target,
                tool_name=rec_unverified.tool_name,
                status=rec_unverified.status,
                executed=False,
                error=msg,
            )

        if _overwrites_unseen_commits(
            journal, pre_push_spec, cmd, session_id=session_id, actor=actor
        ):
            done = begin_res.record
            return WrapResult(
                exit_code=EXIT_OUTCOME_UNKNOWN,
                action_id=done.action_id,
                marker=done.marker,
                target=done.target,
                tool_name=done.tool_name,
                status=done.status,
                executed=False,
                error=(
                    f"sidefx: not pushed. This forced push is already {done.status.value}, and "
                    f"{pre_push_spec.remote_ref} has since moved to "
                    f"{(pre_push_spec.before_sha or '')[:12]}. Forcing it again would overwrite "
                    "that commit. Fetch and look first; to overwrite it on purpose, run "
                    "`sidefx wrap --random-action-id -- <same command>`"
                ),
            )

        wants_set_upstream = _git_push_has_set_upstream(cmd)
        remote_needs_push = (
            pre_push_spec.before_sha is not None
            if pre_push_spec.is_delete
            else pre_push_spec.before_sha != pre_push_spec.expected_sha
        )
        if remote_needs_push or wants_set_upstream:
            disambig = (
                f"set-upstream:{pre_push_spec.before_sha or 'absent'}"
                if wants_set_upstream and not remote_needs_push
                else f"from:{pre_push_spec.before_sha or 'absent'}"
            )
            alt_id = _derive_git_push_action_id(
                pre_push_spec, session_id=session_id, disambiguator=disambig
            )
            if alt_id is None:
                alt_id = f"git-push-{uuid.uuid4().hex[:16]}"
            alt_marker = derive_marker(actor, plan.target, alt_id)
            alt_begin = journal.begin_action(
                action_id=alt_id,
                session_id=session_id,
                actor=actor,
                surface=Surface.CLI,
                tool_name=plan.tool_name,
                target=plan.target,
                payload=plan.payload,
                marker=alt_marker,
                summary=summary_str,
            )
            if alt_begin.decision == BeginDecision.REPLAY:
                # Remote moved/deleted a second time or `-u` repeated -> allocate fresh ID.
                alt_id = f"git-push-{uuid.uuid4().hex[:16]}"
                alt_marker = derive_marker(actor, plan.target, alt_id)
                alt_begin = journal.begin_action(
                    action_id=alt_id,
                    session_id=session_id,
                    actor=actor,
                    surface=Surface.CLI,
                    tool_name=plan.tool_name,
                    target=plan.target,
                    payload=plan.payload,
                    marker=alt_marker,
                    summary=summary_str,
                )
            resolved_action_id = alt_id
            expected_marker = alt_marker
            begin_res = alt_begin

    record = begin_res.record

    if begin_res.decision == BeginDecision.REPLAY:
        out_text = f"{record.result_ref}\n" if record.result_ref else ""
        return WrapResult(
            exit_code=0,
            action_id=record.action_id,
            marker=record.marker,
            target=record.target,
            tool_name=record.tool_name,
            status=record.status,
            executed=False,
            replayed=True,
            result_ref=record.result_ref,
            stdout=out_text,
            stdout_bytes=out_text.encode("utf-8"),
        )

    if begin_res.decision == BeginDecision.OUTCOME_UNKNOWN:
        if not auto_reconcile:
            msg = (
                f"OUTCOME UNKNOWN — reconcile before retrying "
                f"(action_id={record.action_id}, marker={record.marker})"
            )
            return WrapResult(
                exit_code=EXIT_OUTCOME_UNKNOWN,
                action_id=record.action_id,
                marker=record.marker,
                target=record.target,
                tool_name=record.tool_name,
                status=record.status,
                executed=False,
                error=msg,
            )

        active_reconcilers = (
            list(reconcilers)
            if reconcilers is not None
            else default_reconcilers(
                github_api_url=github_api_url,
                timeout_seconds=min(timeout_seconds, 15.0),
            )
        )

        # CRITICAL CONCURRENCY & SLOW-REMOTE SAFETY:
        # 1. Never transition NOT_FOUND -> failed when `status == PENDING` (live worker!).
        # 2. For `status == UNKNOWN`, require the row to be at least `min_retry_age_seconds`
        #    old so an in-flight slow remote request has time to settle before re-dispatch.
        if min_retry_age_seconds is None:
            min_retry_age_seconds = default_min_retry_age(record)
        age_seconds = _record_age_seconds(record)
        cooldown_active = (
            record.status == ActionStatus.UNKNOWN
            and min_retry_age_seconds > 0
            and (age_seconds is None or age_seconds < min_retry_age_seconds)
        )
        allow_retry_on_not_found = record.status == ActionStatus.UNKNOWN and not cooldown_active
        outcome = reconcile_action(
            journal,
            record,
            reconcilers=active_reconcilers,
            dry_run=False,
            mark_not_found_failed=allow_retry_on_not_found,
            mark_pending_not_found_failed=False,
        )

        if outcome.result.state == ReconcileState.FOUND:
            final_rec = outcome.updated_record or record
            ref = outcome.result.result_ref or final_rec.result_ref
            out_text = f"{ref}\n" if ref else ""
            return WrapResult(
                exit_code=0,
                action_id=final_rec.action_id,
                marker=final_rec.marker,
                target=final_rec.target,
                tool_name=final_rec.tool_name,
                status=final_rec.status,
                executed=False,
                reconciled=True,
                result_ref=ref,
                stdout=out_text,
                stdout_bytes=out_text.encode("utf-8"),
                reconcile_result=outcome.result,
            )

        if (
            outcome.result.state == ReconcileState.NOT_FOUND
            and allow_retry_on_not_found
            and outcome.applied
        ):
            retry_begin = journal.begin_action(
                action_id=resolved_action_id,
                session_id=session_id,
                actor=actor,
                surface=Surface.CLI,
                tool_name=plan.tool_name,
                target=plan.target,
                payload=plan.payload,
                marker=expected_marker,
                summary=summary_str,
            )
            if retry_begin.decision == BeginDecision.PROCEED:
                record = retry_begin.record
            elif retry_begin.decision == BeginDecision.REPLAY:
                rec = retry_begin.record
                out_text = f"{rec.result_ref}\n" if rec.result_ref else ""
                return WrapResult(
                    exit_code=0,
                    action_id=rec.action_id,
                    marker=rec.marker,
                    target=rec.target,
                    tool_name=rec.tool_name,
                    status=rec.status,
                    executed=False,
                    replayed=True,
                    result_ref=rec.result_ref,
                    stdout=out_text,
                    stdout_bytes=out_text.encode("utf-8"),
                    reconcile_result=outcome.result,
                )
            else:
                rec_retry = retry_begin.record
                msg = (
                    f"OUTCOME UNKNOWN — concurrent worker claimed retry "
                    f"(action_id={rec_retry.action_id}, marker={rec_retry.marker})"
                )
                return WrapResult(
                    exit_code=EXIT_OUTCOME_UNKNOWN,
                    action_id=rec_retry.action_id,
                    marker=rec_retry.marker,
                    target=rec_retry.target,
                    tool_name=rec_retry.tool_name,
                    status=rec_retry.status,
                    executed=False,
                    error=msg,
                    reconcile_result=outcome.result,
                )
        else:
            if record.status == ActionStatus.PENDING:
                extra = " (action is still pending; reconcile explicitly before retrying)"
            elif (
                cooldown_active
                and outcome.reconciler_name is not None
                and plan.meta.get("reconcilable") is not False
            ):
                age_desc = f"{age_seconds:.1f}s" if age_seconds is not None else "unknown"
                extra = (
                    f" (recently marked unknown {age_desc} ago; wait for "
                    f"{min_retry_age_seconds:g}s cooldown before retrying so in-flight "
                    "remote writes can settle)"
                )
            else:
                extra = f" ({outcome.result.details})" if outcome.result.details else ""
            msg = (
                f"OUTCOME UNKNOWN — reconcile before retrying "
                f"(action_id={record.action_id}, marker={record.marker}){extra}"
            )
            return WrapResult(
                exit_code=EXIT_OUTCOME_UNKNOWN,
                action_id=record.action_id,
                marker=record.marker,
                target=record.target,
                tool_name=record.tool_name,
                status=record.status,
                executed=False,
                error=msg,
                reconcile_result=outcome.result,
            )

    # BeginDecision.PROCEED (or safe retry after proven NOT_FOUND)
    attempt = record.attempt
    try:
        returncode, out_bytes, err_bytes, err_kind, term_signum = _run_subprocess(
            plan.exec_argv,
            cwd=effective_cwd,
            timeout_seconds=timeout_seconds - probe_seconds,
            env=env,
        )
    except BaseException as exc:
        _safe_finalize(
            journal,
            fn_name="unknown",
            actor=actor,
            target=plan.target,
            action_id=resolved_action_id,
            attempt=attempt,
            error=f"Unexpected wrapper error during execution: {exc}",
        )
        raise

    try:
        result = _record_outcome(
            journal,
            plan,
            record,
            actor=actor,
            attempt=attempt,
            timeout_seconds=timeout_seconds,
            returncode=returncode,
            out_bytes=out_bytes,
            err_bytes=err_bytes,
            err_kind=err_kind,
            term_signum=term_signum,
        )
    except _JournalWriteFailed as exc:
        exit_code, how_it_ended = _describe_exit(returncode, err_kind, term_signum)
        result = WrapResult(
            exit_code=exit_code or EXIT_OUTCOME_UNKNOWN,
            action_id=record.action_id,
            marker=record.marker,
            target=record.target,
            tool_name=record.tool_name,
            status=ActionStatus.PENDING,
            executed=err_kind not in _NOT_STARTED_KINDS,
            stdout=out_bytes.decode("utf-8", errors="replace"),
            stderr=err_bytes.decode("utf-8", errors="replace"),
            stdout_bytes=out_bytes,
            stderr_bytes=err_bytes,
            error=(
                f"{OUTCOME_UNKNOWN_BANNER} (action_id={record.action_id}, "
                f"marker={record.marker}): the command {how_it_ended}, but sidefx could not "
                f"record that ({exc})"
            ),
        )
    if notice:
        result = replace(result, notice="\n".join(filter(None, (notice, result.notice))))
    return result


_NOT_STARTED_KINDS = ("not_found", "permission", "os_error")


def _describe_exit(
    returncode: int | None, err_kind: str | None, term_signum: int | None
) -> tuple[int, str]:
    """Return the shell exit code and a few words on how the command ended."""
    if err_kind in _NOT_STARTED_KINDS:
        code = {"not_found": EXIT_NOT_FOUND, "permission": EXIT_NOT_EXECUTABLE}.get(err_kind, 1)
        return code, "could not be started"
    if err_kind == "timeout":
        return EXIT_TIMEOUT, "timed out"
    if err_kind is not None:
        return 128 + (term_signum or 0), f"was stopped by signal {term_signum}"
    assert returncode is not None
    if returncode < 0:
        return 128 - returncode, f"was killed by signal {-returncode}"
    return returncode, f"ran and exited {returncode}"


def _run_unrecorded(
    cmd: Sequence[str],
    *,
    flag: str,
    target: str,
    cwd: Path,
    timeout_seconds: float,
    env: dict[str, str] | None,
) -> WrapResult:
    """Run a command that writes nothing, without claiming a write in the journal."""
    returncode, out_bytes, err_bytes, err_kind, term_signum = _run_subprocess(
        cmd, cwd=cwd, timeout_seconds=timeout_seconds, env=env
    )
    exit_code, how_it_ended = _describe_exit(returncode, err_kind, term_signum)
    return WrapResult(
        exit_code=exit_code,
        action_id="",
        marker="",
        target=target,
        tool_name=os.path.basename(cmd[0]),
        status=None,
        executed=err_kind not in _NOT_STARTED_KINDS,
        stdout=out_bytes.decode("utf-8", errors="replace"),
        stderr=err_bytes.decode("utf-8", errors="replace"),
        stdout_bytes=out_bytes,
        stderr_bytes=err_bytes,
        error=f"The command {how_it_ended}" if err_kind is not None else None,
        notice=f"sidefx: with {flag} the command does not complete the write, so this run "
        "was not recorded in the journal.",
    )


def _record_outcome(
    journal: Journal,
    plan: _CommandPlan,
    record: ActionRecord,
    *,
    actor: str,
    attempt: int,
    timeout_seconds: float,
    returncode: int | None,
    out_bytes: bytes,
    err_bytes: bytes,
    err_kind: str | None,
    term_signum: int | None,
) -> WrapResult:
    """Classify how the command ended, store that, and describe it to the caller."""
    resolved_action_id = record.action_id
    stdout = out_bytes.decode("utf-8", errors="replace")
    stderr = err_bytes.decode("utf-8", errors="replace")

    if err_kind in ("not_found", "permission", "os_error"):
        err_msg = stderr or f"Failed to start command: {err_kind}"
        status, _, conflict = _safe_finalize(
            journal,
            fn_name="failed",
            actor=actor,
            target=plan.target,
            action_id=resolved_action_id,
            attempt=attempt,
            error=err_msg,
        )
        code = (
            EXIT_NOT_FOUND
            if err_kind == "not_found"
            else (EXIT_NOT_EXECUTABLE if err_kind == "permission" else 1)
        )
        return WrapResult(
            exit_code=code,
            action_id=record.action_id,
            marker=record.marker,
            target=record.target,
            tool_name=record.tool_name,
            status=status,
            executed=False,
            stdout=stdout,
            stderr=stderr,
            stdout_bytes=out_bytes,
            stderr_bytes=err_bytes,
            error=conflict or err_msg,
        )

    if err_kind == "timeout":
        timeout_msg = f"Command timed out after {timeout_seconds:g}s"
        status, _, conflict = _safe_finalize(
            journal,
            fn_name="unknown",
            actor=actor,
            target=plan.target,
            action_id=resolved_action_id,
            attempt=attempt,
            error=timeout_msg,
        )
        err_out = (
            f"OUTCOME UNKNOWN — reconcile before retrying "
            f"(action_id={record.action_id}, marker={record.marker}): {timeout_msg}"
        )
        if conflict:
            err_out = f"{err_out} ({conflict})"
        return WrapResult(
            exit_code=EXIT_TIMEOUT,
            action_id=record.action_id,
            marker=record.marker,
            target=record.target,
            tool_name=record.tool_name,
            status=status,
            executed=True,
            stdout=stdout,
            stderr=stderr,
            stdout_bytes=out_bytes,
            stderr_bytes=err_bytes,
            error=err_out,
        )

    if err_kind in ("interrupted", "signal"):
        sig_num = term_signum if term_signum is not None else signal.SIGINT
        sig_msg = f"Terminated by signal {sig_num} during execution"
        status, _, conflict = _safe_finalize(
            journal,
            fn_name="unknown",
            actor=actor,
            target=plan.target,
            action_id=resolved_action_id,
            attempt=attempt,
            error=sig_msg,
        )
        err_out = (
            f"OUTCOME UNKNOWN — reconcile before retrying "
            f"(action_id={record.action_id}, marker={record.marker}): {sig_msg}"
        )
        if conflict:
            err_out = f"{err_out} ({conflict})"
        return WrapResult(
            exit_code=128 + sig_num,
            action_id=record.action_id,
            marker=record.marker,
            target=record.target,
            tool_name=record.tool_name,
            status=status,
            executed=True,
            stdout=stdout,
            stderr=stderr,
            stdout_bytes=out_bytes,
            stderr_bytes=err_bytes,
            error=err_out,
        )

    assert returncode is not None
    if returncode == 0:
        doubt = (
            _curl_unproven_write(plan.exec_argv, stdout, stderr)
            if plan.kind == "curl" and plan.meta.get("adapter") != "github"
            else None
        )
        if doubt is not None:
            status, final_ref, conflict = _safe_finalize(
                journal,
                fn_name="unknown",
                actor=actor,
                target=plan.target,
                action_id=resolved_action_id,
                attempt=attempt,
                error=f"curl exited 0, but {doubt}",
            )
            return WrapResult(
                exit_code=0,
                action_id=record.action_id,
                marker=record.marker,
                target=record.target,
                tool_name=record.tool_name,
                status=status,
                executed=True,
                result_ref=final_ref,
                stdout=stdout,
                stderr=stderr,
                stdout_bytes=out_bytes,
                stderr_bytes=err_bytes,
                error=conflict,
                notice=(
                    f"sidefx: curl exited 0, but {doubt}. Recorded as unknown, not confirmed "
                    f"(action_id={record.action_id}). With `curl -fsS`, sidefx can tell."
                ),
            )
        result_ref, confirmed_ok = _extract_result_ref(plan, stdout)
        if not confirmed_ok:
            err_msg = (
                "Command exited 0 but response did not confirm a created GitHub resource "
                "(missing html_url)"
            )
            status, _, conflict = _safe_finalize(
                journal,
                fn_name="unknown",
                actor=actor,
                target=plan.target,
                action_id=resolved_action_id,
                attempt=attempt,
                error=err_msg,
            )
            err_out = (
                f"OUTCOME UNKNOWN — reconcile before retrying "
                f"(action_id={record.action_id}, marker={record.marker}): {err_msg}"
            )
            if conflict:
                err_out = f"{err_out} ({conflict})"
            return WrapResult(
                exit_code=EXIT_OUTCOME_UNKNOWN,
                action_id=record.action_id,
                marker=record.marker,
                target=record.target,
                tool_name=record.tool_name,
                status=status,
                executed=True,
                stdout=stdout,
                stderr=stderr,
                stdout_bytes=out_bytes,
                stderr_bytes=err_bytes,
                error=err_out,
            )

        status, final_ref, conflict = _safe_finalize(
            journal,
            fn_name="confirmed",
            actor=actor,
            target=plan.target,
            action_id=resolved_action_id,
            attempt=attempt,
            result_ref=result_ref,
        )
        # If another worker reconciled or confirmed the exact same action concurrently,
        # the side effect succeeded and is durably recorded — return 0 without error.
        benign_conflict = conflict is not None and status in (
            ActionStatus.CONFIRMED,
            ActionStatus.RECONCILED,
        )
        return WrapResult(
            exit_code=0 if (conflict is None or benign_conflict) else 1,
            action_id=record.action_id,
            marker=record.marker,
            target=record.target,
            tool_name=record.tool_name,
            status=status,
            executed=True,
            result_ref=final_ref,
            stdout=stdout,
            stderr=stderr,
            stdout_bytes=out_bytes,
            stderr_bytes=err_bytes,
            error=None if benign_conflict else conflict,
        )

    # Non-zero exit code: classify ambiguous crash/transport errors as `unknown`.
    raw_err_detail = (stderr.strip().splitlines()[-1] if stderr.strip() else None) or (
        f"Command exited with code {returncode}"
    )
    try:
        err_detail = _redact_secrets_in_text(sanitize_text(raw_err_detail))
    except Exception:
        err_detail = "<redacted>"
    if len(err_detail) > _MAX_ERR_DETAIL_CHARS:
        err_detail = f"{err_detail[: _MAX_ERR_DETAIL_CHARS - 1]}…"
    if not err_detail:
        err_detail = f"Command exited with code {returncode}"
    if _is_ambiguous_nonzero_exit(plan, returncode, stderr):
        status, _, conflict = _safe_finalize(
            journal,
            fn_name="unknown",
            actor=actor,
            target=plan.target,
            action_id=resolved_action_id,
            attempt=attempt,
            error=f"exit {returncode}: {err_detail}",
        )
        err_out = (
            f"OUTCOME UNKNOWN — reconcile before retrying "
            f"(action_id={record.action_id}, marker={record.marker}): {err_detail}"
        )
        if conflict:
            err_out = f"{err_out} ({conflict})"
        return WrapResult(
            exit_code=returncode if returncode > 0 else 128 + abs(returncode),
            action_id=record.action_id,
            marker=record.marker,
            target=record.target,
            tool_name=record.tool_name,
            status=status,
            executed=True,
            stdout=stdout,
            stderr=stderr,
            stdout_bytes=out_bytes,
            stderr_bytes=err_bytes,
            error=err_out,
        )

    status, _, conflict = _safe_finalize(
        journal,
        fn_name="failed",
        actor=actor,
        target=plan.target,
        action_id=resolved_action_id,
        attempt=attempt,
        error=f"exit {returncode}: {err_detail}",
    )
    return WrapResult(
        exit_code=returncode,
        action_id=record.action_id,
        marker=record.marker,
        target=record.target,
        tool_name=record.tool_name,
        status=status,
        executed=True,
        stdout=stdout,
        stderr=stderr,
        stdout_bytes=out_bytes,
        stderr_bytes=err_bytes,
        error=conflict or f"exit {returncode}: {err_detail}",
    )


def _positive_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid number: {raw!r}") from exc
    if not math.isfinite(value) or value <= 0 or value > MAX_TIMEOUT_SECONDS:
        raise argparse.ArgumentTypeError(
            f"value must be a finite number > 0 and <= {int(MAX_TIMEOUT_SECONDS)}"
        )
    return value


def _non_negative_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid number: {raw!r}") from exc
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("value must be a finite number >= 0")
    return value


def _build_wrap_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sidefx wrap",
        description="Wrap a mutating CLI command with write-ahead journaling and reconciliation.",
    )
    parser.add_argument("--db", dest="db_path", default=None, help="Path to SQLite journal DB.")
    parser.add_argument("--config", dest="config_path", default=None, help="Path to .sidefx.json.")
    parser.add_argument("--session-id", dest="session_id", default=None, help="Session identifier.")
    id_group = parser.add_mutually_exclusive_group()
    id_group.add_argument(
        "--action-id",
        dest="action_id",
        default=None,
        help=(
            "Explicit idempotency action ID (auto-derived deterministically for git push "
            "and gh issue/pr create/comment when omitted)."
        ),
    )
    id_group.add_argument(
        "--random-action-id",
        dest="random_action_id",
        action="store_true",
        help="Force a fresh random action ID (for intentional duplicate writes).",
    )
    parser.add_argument(
        "--target",
        dest="target",
        default=None,
        help="External target identifier (auto-detected for gh/git push/curl if omitted).",
    )
    parser.add_argument(
        "--tool",
        dest="tool_name",
        default=None,
        help="Override recorded tool name.",
    )
    parser.add_argument(
        "--actor",
        dest="actor",
        default=None,
        help="Override actor name (default from config).",
    )
    parser.add_argument(
        "--timeout",
        dest="timeout_seconds",
        type=_positive_float,
        default=None,
        help="Command execution timeout in seconds (default from config).",
    )
    parser.add_argument(
        "--min-retry-age",
        dest="min_retry_age_seconds",
        type=_non_negative_float,
        default=None,
        help=(
            "Minimum age in seconds since an unknown outcome before NOT_FOUND may trigger "
            f"automatic retry (default: {GITHUB_MIN_RETRY_AGE_SECONDS:g} for GitHub, "
            f"{DEFAULT_MIN_RETRY_AGE_SECONDS:g} for git push)."
        ),
    )
    parser.add_argument(
        "--github-api-url",
        dest="github_api_url",
        default=None,
        help="Override GitHub REST API base URL for automatic reconciliation.",
    )
    parser.add_argument(
        "--no-reconcile",
        dest="no_reconcile",
        action="store_true",
        help="Disable automatic reconciliation when an existing action is pending/unknown.",
    )
    return parser


def _split_wrap_argv(raw_args: Sequence[str]) -> tuple[list[str], list[str]]:
    """Split ``sidefx wrap`` args at the first ``--`` so wrapped command args stay verbatim."""
    raw = list(raw_args)
    if "--" in raw:
        sep = raw.index("--")
        return raw[:sep], raw[sep + 1 :]
    return raw, []


def _write_stream(stream: Any, raw_bytes: bytes, text_fallback: str) -> None:
    if not raw_bytes and not text_fallback:
        return
    buf = getattr(stream, "buffer", None)
    if buf is not None and raw_bytes:
        try:
            buf.write(raw_bytes)
            buf.flush()
            return
        except BrokenPipeError:
            _discard_further_output(stream)
            return
        except (OSError, AttributeError):
            pass
    if text_fallback:
        try:
            stream.write(text_fallback)
            stream.flush()
        except BrokenPipeError:
            _discard_further_output(stream)


def _discard_further_output(stream: Any) -> None:
    """Point a stream whose reader left (``| head -1``) at the null device.

    The child's exit code must survive, also when Python flushes the stream while exiting.
    """
    with contextlib.suppress(OSError, ValueError):
        null_fd = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(null_fd, stream.fileno())
        finally:
            os.close(null_fd)


def _unresolved_hint(
    journal: Journal,
    res: WrapResult,
    *,
    actor: str,
    db_raw: str | None,
    config_path: str | None,
    github_api_url: str | None,
) -> str | None:
    """Next-step text for a wrap call that left its action ``pending`` or ``unknown``."""
    if res.status not in (ActionStatus.UNKNOWN, ActionStatus.PENDING):
        return None
    record: ActionRecord | None = None
    selectors: dict[str, str] = {}
    with contextlib.suppress(JournalError):
        record = journal.get_action(actor, res.target, res.action_id)
        if record is not None:
            selectors = ambiguous_selectors(journal, record)
    _, meta = parse_summary_meta(record.summary if record is not None else None)
    checkable = record is not None and has_reconciler(record)
    return outcome_unknown_cli_hint(
        res.action_id,
        db_path=db_raw,
        has_reconciler=checkable and meta.get("reconcilable") is not False,
        config_path=config_path,
        github_api_url=github_api_url,
        pending=res.status == ActionStatus.PENDING,
        retry_can_settle=meta.get("before_known") is not False,
        **selectors,
    )


def handle_wrap_cli(args: argparse.Namespace, config: SidefxConfig) -> int:
    """CLI handler for ``sidefx wrap``."""
    raw_extras = list(getattr(args, "args", []))
    wrapper_tokens, cmd_tokens = _split_wrap_argv(raw_extras)

    parser = _build_wrap_parser()
    if not cmd_tokens:
        parser.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to execute.")
        sub_args = parser.parse_args(wrapper_tokens)
        cmd_tokens = list(sub_args.cmd)
    else:
        sub_args = parser.parse_args(wrapper_tokens)

    if not cmd_tokens:
        print("error: sidefx wrap requires a command after '--'", file=sys.stderr)
        return 2

    effective_config = load_config(sub_args.config_path) if sub_args.config_path else config
    db_raw = sub_args.db_path or getattr(args, "db_path", None)
    db_path = resolve_db_path(db_raw, config=effective_config)
    resolved_session, _ = resolve_session_id(
        explicit=sub_args.session_id or getattr(args, "session_id", None),
        config=effective_config,
        db_path=db_path,
        create=True,
        fallback_prefix="sess",
    )
    session_id = resolved_session or "default"
    actor = sub_args.actor or effective_config.default_actor
    timeout_seconds = (
        sub_args.timeout_seconds
        if sub_args.timeout_seconds is not None
        else effective_config.default_timeout_seconds
    )

    with Journal(db_path) as journal:
        res = wrap_command(
            cmd_tokens,
            journal=journal,
            action_id=sub_args.action_id,
            random_action_id=sub_args.random_action_id,
            session_id=session_id,
            actor=actor,
            target=sub_args.target,
            tool_name=sub_args.tool_name,
            timeout_seconds=timeout_seconds,
            min_retry_age_seconds=sub_args.min_retry_age_seconds,
            github_api_url=sub_args.github_api_url,
            auto_reconcile=not sub_args.no_reconcile,
        )
        hint = _unresolved_hint(
            journal,
            res,
            actor=actor,
            db_raw=db_raw,
            config_path=sub_args.config_path or getattr(args, "config_path", None),
            github_api_url=sub_args.github_api_url,
        )

    try:
        _print_wrap_result(res, hint)
    except BrokenPipeError:
        _discard_further_output(sys.stderr)
    return res.exit_code


def _print_wrap_result(res: WrapResult, hint: str | None) -> None:
    """Print the child's output, then what sidefx did about it on stderr."""
    _write_stream(sys.stdout, res.stdout_bytes, res.stdout)
    _write_stream(sys.stderr, res.stderr_bytes, res.stderr)
    will_print_diag = bool(
        res.replayed
        or res.reconciled
        or (res.error and res.exit_code != 0 and res.error.strip() != res.stderr.strip())
        or hint
        or res.notice
    )
    if (res.stderr or res.stderr_bytes) and (not res.executed or will_print_diag):
        ends_with_nl = (
            res.stderr_bytes.endswith(b"\n") if res.stderr_bytes else res.stderr.endswith("\n")
        )
        if not ends_with_nl:
            sys.stderr.write("\n")

    if res.replayed:
        print(
            f"sidefx: replayed {res.status.value if res.status else 'confirmed'} "
            f"action {res.action_id}",
            file=sys.stderr,
        )
    elif res.reconciled:
        print(
            f"sidefx: reconciled action {res.action_id} without re-executing",
            file=sys.stderr,
        )
    elif res.error and res.exit_code != 0 and res.error.strip() != res.stderr.strip():
        print(res.error, file=sys.stderr)
    if res.notice:
        print(res.notice, file=sys.stderr)
    if hint:
        print(hint, file=sys.stderr)
