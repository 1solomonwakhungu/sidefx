"""Git push command inspector and read-only ``git ls-remote`` reconciler."""

from __future__ import annotations

import math
import os
import re
import subprocess
import time
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sidefx._redact import redact_remote_for_display, redact_secrets_in_text
from sidefx.config import MAX_TIMEOUT_SECONDS
from sidefx.journal import ActionRecord
from sidefx.reconcilers.base import ReconcileResult, ReconcileState, parse_summary_meta

DEFAULT_GIT_TIMEOUT = 15.0
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_GIT_PUSH_TOOLS = frozenset({"git_push", "push_branch", "git-push"})

# Global git flags that alter repo/config context and make push resolution non-trivial.
_GIT_GLOBAL_UNSUPPORTED_VALUE_FLAGS = frozenset(
    {
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--super-prefix",
        "--config-env",
        "--exec-path",
    }
)
_GIT_GLOBAL_UNSUPPORTED_PREFIXES = tuple(
    f"{flag}=" for flag in _GIT_GLOBAL_UNSUPPORTED_VALUE_FLAGS if flag.startswith("--")
)

# `git push` flags that consume a separate following argument token.
_GIT_PUSH_VALUE_FLAGS = frozenset(
    {
        "--repo",
        "--receive-pack",
        "--exec",
        "-o",
        "--push-option",
        "--recurse-submodules",
    }
)


@dataclass(frozen=True, slots=True)
class GitPushSpec:
    """Parsed and pre-inspected details of a ``git push`` invocation."""

    cwd: str
    remote: str | None
    remote_ref: str | None
    expected_sha: str | None
    before_sha: str | None
    before_known: bool
    is_delete: bool
    is_force: bool
    reconcilable: bool
    reason: str | None = None
    # A short ``--delete v1`` whose name matched neither a branch nor a tag on the remote.
    delete_ref_guessed: bool = False

    def to_meta(self) -> dict[str, Any]:
        """Serialize into compact metadata for durable storage in the journal."""
        meta: dict[str, Any] = {
            "adapter": "git_push",
            "cwd": self.cwd,
            "is_delete": self.is_delete,
            "is_force": self.is_force,
            "reconcilable": self.reconcilable,
            "before_known": self.before_known,
        }
        if self.remote is not None:
            meta["remote"] = redact_remote_for_display(self.remote)
        if self.remote_ref is not None:
            meta["remote_ref"] = self.remote_ref
        if self.expected_sha is not None:
            meta["expected_sha"] = self.expected_sha
        if self.before_sha is not None:
            meta["before_sha"] = self.before_sha
        if self.reason is not None:
            meta["reason"] = self.reason
        return meta


def _redact_urls_in_git_text(text: str) -> str:
    return redact_secrets_in_text(text, remote_mode=True)


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(
    args: Sequence[str], *, cwd: Path, timeout_seconds: float = DEFAULT_GIT_TIMEOUT
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=_git_env(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _resolve_push_endpoint(remote: str, *, cwd: Path) -> str:
    """Resolve ``remote`` to its configured push URL (honoring ``pushurl``) when possible."""
    proc = _run_git(["remote", "get-url", "--push", "--", remote], cwd=cwd)
    if proc is not None and proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return remote


def _ls_remote_ref(
    remote: str,
    remote_ref: str,
    *,
    cwd: Path,
    timeout_seconds: float = DEFAULT_GIT_TIMEOUT,
) -> tuple[bool, str | None, str | None]:
    """Query a single remote ref read-only via ``git ls-remote`` against the push URL.

    Returns ``(ok, sha_or_none, error_message)``.
      - ``(True, "<40-hex-sha>", None)`` -> ref exists with exact SHA.
      - ``(True, None, None)`` -> command succeeded cleanly and ref is absent.
      - ``(False, None, "<error>")`` -> command failed, timed out, or returned ambiguous output.
    """
    endpoint = _resolve_push_endpoint(remote, cwd=cwd)
    started = time.monotonic()
    proc = _run_git(
        ["ls-remote", "--", endpoint, remote_ref],
        cwd=cwd,
        timeout_seconds=timeout_seconds,
    )
    if proc is None:
        safe_remote = redact_remote_for_display(remote)
        return False, None, f"git ls-remote failed or timed out for {safe_remote} {remote_ref}"
    if proc.returncode != 0:
        raw_err = (proc.stderr or "").strip()
        err = _redact_urls_in_git_text(raw_err) or f"exit code {proc.returncode}"
        return False, None, f"git ls-remote failed ({err})"

    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        # Over HTTP, git reads a captive portal or proxy page (200, any body) as a repository
        # without refs. Absence is only proven when the same endpoint lists some other branch.
        if urllib.parse.urlsplit(endpoint).scheme.lower() in ("http", "https"):
            left = max(0.1, timeout_seconds - (time.monotonic() - started))
            heads = _run_git(
                ["ls-remote", "--heads", "--", endpoint], cwd=cwd, timeout_seconds=left
            )
            if heads is None or heads.returncode != 0 or not heads.stdout.strip():
                safe_remote = redact_remote_for_display(remote)
                return (
                    False,
                    None,
                    f"{safe_remote} listed no branches at all, so sidefx cannot tell whether "
                    f"{remote_ref} is absent or something else answered for the remote",
                )
        return True, None, None

    matched_shas: list[str] = []
    for line in lines:
        parts = line.split("\t", 1)
        if len(parts) != 2:
            return False, None, f"Malformed git ls-remote output line: {line!r}"
        sha, ref_name = parts[0].strip().lower(), parts[1].strip()
        if not _HEX_SHA_RE.match(sha):
            return False, None, f"Invalid SHA in git ls-remote output: {sha!r}"
        if ref_name == remote_ref:
            matched_shas.append(sha)

    if len(matched_shas) == 1:
        return True, matched_shas[0], None
    if len(matched_shas) == 0:
        return True, None, None
    return False, None, f"Ambiguous git ls-remote output for {remote_ref}"


def is_git_push_command(argv: Sequence[str]) -> bool:
    """Return True if ``argv`` invokes ``git push`` (accounting for global git flags)."""
    return _extract_push_subcommand(argv, Path.cwd()) is not None


def _extract_push_subcommand(
    argv: Sequence[str], base_cwd: Path
) -> tuple[Path, list[str], str | None] | None:
    """Return ``(effective_cwd, push_args, unsupported_reason)`` if ``argv`` is ``git push``."""
    if not argv:
        return None
    exe = os.path.basename(argv[0]).lower()
    if exe not in ("git", "git.exe"):
        return None

    cwd = base_cwd
    unsupported_reason: str | None = None
    idx = 1
    while idx < len(argv):
        tok = argv[idx]
        if tok == "push":
            return cwd, list(argv[idx + 1 :]), unsupported_reason
        if tok == "-C":
            if idx + 1 >= len(argv):
                return None
            cwd = (cwd / argv[idx + 1]).resolve()
            idx += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            cwd = (cwd / tok[2:]).resolve()
            idx += 1
            continue
        if tok in _GIT_GLOBAL_UNSUPPORTED_VALUE_FLAGS:
            unsupported_reason = f"Global git flag {tok!r} alters repo/config context"
            idx += 2
            continue
        if tok.startswith(_GIT_GLOBAL_UNSUPPORTED_PREFIXES) or (
            tok.startswith("-c") and len(tok) > 2
        ):
            unsupported_reason = f"Global git flag {tok!r} alters repo/config context"
            idx += 1
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return None
    return None


def _normalize_remote_ref(raw_ref: str, *, src_full_ref: str | None = None) -> str:
    if raw_ref.startswith("refs/"):
        return raw_ref
    if src_full_ref and src_full_ref.startswith("refs/tags/"):
        return f"refs/tags/{raw_ref}"
    return f"refs/heads/{raw_ref}"


_DRY_RUN_REASON = "Dry-run git push is not reconcilable"


def is_dry_run_push(spec: GitPushSpec) -> bool:
    """Return True when ``git push`` was given ``--dry-run``/``-n`` and so writes nothing."""
    return spec.reason == _DRY_RUN_REASON


def _resolve_local_object_sha(ref: str, *, cwd: Path) -> str | None:
    """Resolve exact local git object SHA (works for commits AND annotated tags)."""
    proc = _run_git(["rev-parse", "--verify", ref], cwd=cwd)
    if proc is None or proc.returncode != 0:
        return None
    sha = proc.stdout.strip().lower()
    return sha if _HEX_SHA_RE.match(sha) else None


def _resolve_symbolic_full_name(ref: str, *, cwd: Path) -> str | None:
    proc = _run_git(["rev-parse", "--symbolic-full-name", ref], cwd=cwd)
    if proc is None or proc.returncode != 0:
        return None
    val = proc.stdout.strip()
    return val if val.startswith("refs/") else None


def _git_config_get(key: str, *, cwd: Path) -> str | None:
    proc = _run_git(["config", "--get", key], cwd=cwd)
    if proc is None or proc.returncode != 0:
        return None
    val = proc.stdout.strip()
    return val or None


def _git_config_has(key: str, *, cwd: Path) -> bool:
    proc = _run_git(["config", "--get-all", key], cwd=cwd)
    return proc is not None and proc.returncode == 0 and bool(proc.stdout.strip())


def inspect_git_push(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    probe_remote: bool = True,
    timeout_seconds: float = DEFAULT_GIT_TIMEOUT,
) -> GitPushSpec | None:
    """Inspect a ``git push`` command BEFORE execution and capture target ref + SHAs.

    Returns ``None`` if ``argv`` is not a ``git push`` command.
    """
    base_cwd = (cwd if cwd is not None else Path.cwd()).resolve()
    extracted = _extract_push_subcommand(argv, base_cwd)
    if extracted is None:
        return None

    repo_cwd, push_args, global_unsupported = extracted
    is_delete = False
    is_force = False
    is_dry_run = False
    is_multi_or_unsupported = global_unsupported is not None
    unsupported_reason: str | None = global_unsupported
    repo_flag: str | None = None
    positionals: list[str] = []

    idx = 0
    after_double_dash = False
    while idx < len(push_args):
        tok = push_args[idx]
        if after_double_dash:
            positionals.append(tok)
            idx += 1
            continue
        if tok == "--":
            after_double_dash = True
            idx += 1
            continue
        if tok in ("-d", "--delete"):
            is_delete = True
            idx += 1
            continue
        if tok in ("-f", "--force", "--force-if-includes") or tok.startswith("--force-with-lease"):
            is_force = True
            idx += 1
            continue
        if tok in ("--all", "--mirror", "--tags", "--follow-tags"):
            is_multi_or_unsupported = True
            unsupported_reason = f"Cannot safely reconcile bulk git push flag {tok!r}"
            idx += 1
            continue
        if tok in ("-n", "--dry-run"):
            is_dry_run = True
            idx += 1
            continue
        if tok == "--repo":
            if idx + 1 < len(push_args):
                repo_flag = push_args[idx + 1]
                idx += 2
            else:
                idx += 1
            continue
        if tok.startswith("--repo="):
            repo_flag = tok.split("=", 1)[1]
            idx += 1
            continue
        if tok in _GIT_PUSH_VALUE_FLAGS:
            idx += 2
            continue
        if tok.startswith("-") and not tok.startswith("--") and len(tok) > 2:
            # Handle combined short flags such as `-fd`, `-df`, `-fn`, `-fu`.
            if tok.startswith("-o"):
                idx += 1
                continue
            flags = set(tok[1:])
            if "d" in flags:
                is_delete = True
            if "f" in flags:
                is_force = True
            if "n" in flags:
                is_dry_run = True
            idx += 1
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        positionals.append(tok)
        idx += 1

    remote: str | None = positionals[0] if positionals else repo_flag
    refspecs: list[str] = positionals[1:] if len(positionals) > 1 else []

    if is_dry_run:
        is_multi_or_unsupported = True
        unsupported_reason = _DRY_RUN_REASON

    if is_multi_or_unsupported:
        return GitPushSpec(
            cwd=str(repo_cwd),
            remote=redact_remote_for_display(remote) if remote else None,
            remote_ref=None,
            expected_sha=None,
            before_sha=None,
            before_known=False,
            is_delete=is_delete,
            is_force=is_force,
            reconcilable=False,
            reason=unsupported_reason,
        )

    if len(refspecs) > 1:
        return GitPushSpec(
            cwd=str(repo_cwd),
            remote=redact_remote_for_display(remote) if remote else None,
            remote_ref=None,
            expected_sha=None,
            before_sha=None,
            before_known=False,
            is_delete=is_delete,
            is_force=is_force,
            reconcilable=False,
            reason="Cannot safely reconcile multi-refspec git push",
        )

    # Resolve current branch when remote or refspec was omitted.
    current_branch: str | None = None
    branch_proc = _run_git(["symbolic-ref", "-q", "--short", "HEAD"], cwd=repo_cwd)
    if branch_proc is not None and branch_proc.returncode == 0:
        current_branch = branch_proc.stdout.strip() or None

    branch_remote = (
        _git_config_get(f"branch.{current_branch}.remote", cwd=repo_cwd) if current_branch else None
    )
    branch_push_remote = (
        _git_config_get(f"branch.{current_branch}.pushRemote", cwd=repo_cwd)
        if current_branch
        else None
    )
    remote_push_default = _git_config_get("remote.pushDefault", cwd=repo_cwd)

    if remote is None:
        remote = branch_push_remote or remote_push_default or branch_remote or "origin"

    # Mirror remotes push all refs regardless of refspecs -> non-reconcilable.
    if (_git_config_get(f"remote.{remote}.mirror", cwd=repo_cwd) or "").lower() == "true":
        safe_remote = redact_remote_for_display(remote)
        return GitPushSpec(
            cwd=str(repo_cwd),
            remote=safe_remote,
            remote_ref=None,
            expected_sha=None,
            before_sha=None,
            before_known=False,
            is_delete=is_delete,
            is_force=is_force,
            reconcilable=False,
            reason=f"Mirror remote {safe_remote!r} cannot be safely reconciled",
        )

    remote_ref: str | None = None
    expected_sha: str | None = None
    local_src = "HEAD"
    short_delete_name: str | None = None

    if not refspecs:
        if is_delete:
            return GitPushSpec(
                cwd=str(repo_cwd),
                remote=redact_remote_for_display(remote),
                remote_ref=None,
                expected_sha=None,
                before_sha=None,
                before_known=False,
                is_delete=True,
                is_force=is_force,
                reconcilable=False,
                reason="git push --delete without refspec is not reconcilable",
            )
        if not current_branch:
            return GitPushSpec(
                cwd=str(repo_cwd),
                remote=redact_remote_for_display(remote),
                remote_ref=None,
                expected_sha=None,
                before_sha=None,
                before_known=False,
                is_delete=False,
                is_force=is_force,
                reconcilable=False,
                reason="Detached HEAD without explicit refspec cannot be reconciled",
            )
        # Custom `remote.<name>.push` refspecs alter destination arbitrarily -> do not guess.
        if _git_config_has(f"remote.{remote}.push", cwd=repo_cwd):
            safe_remote = redact_remote_for_display(remote)
            return GitPushSpec(
                cwd=str(repo_cwd),
                remote=safe_remote,
                remote_ref=None,
                expected_sha=None,
                before_sha=None,
                before_known=False,
                is_delete=False,
                is_force=is_force,
                reconcilable=False,
                reason=(
                    f"Custom remote.{safe_remote}.push refspec configured; cannot safely reconcile"
                ),
            )

        push_default = (_git_config_get("push.default", cwd=repo_cwd) or "simple").lower()
        branch_merge = _git_config_get(f"branch.{current_branch}.merge", cwd=repo_cwd)
        is_triangular = branch_remote is not None and remote != branch_remote

        if push_default == "current":
            remote_ref = f"refs/heads/{current_branch}"
        elif push_default == "simple":
            if is_triangular or not branch_merge:
                # In triangular workflows (`push.default=simple`), git pushes to same branch name.
                remote_ref = f"refs/heads/{current_branch}"
            else:
                normalized_merge = _normalize_remote_ref(branch_merge)
                if normalized_merge == f"refs/heads/{current_branch}":
                    remote_ref = normalized_merge
                else:
                    return GitPushSpec(
                        cwd=str(repo_cwd),
                        remote=redact_remote_for_display(remote),
                        remote_ref=None,
                        expected_sha=None,
                        before_sha=None,
                        before_known=False,
                        is_delete=False,
                        is_force=is_force,
                        reconcilable=False,
                        reason=(
                            f"push.default=simple mismatches upstream {normalized_merge!r} "
                            f"for branch {current_branch!r}"
                        ),
                    )
        elif push_default in ("upstream", "tracking"):
            if not is_triangular and branch_merge:
                remote_ref = _normalize_remote_ref(branch_merge)
            else:
                safe_remote = redact_remote_for_display(remote)
                return GitPushSpec(
                    cwd=str(repo_cwd),
                    remote=safe_remote,
                    remote_ref=None,
                    expected_sha=None,
                    before_sha=None,
                    before_known=False,
                    is_delete=False,
                    is_force=is_force,
                    reconcilable=False,
                    reason=(
                        f"Cannot resolve push.default={push_default} destination for remote "
                        f"{safe_remote!r}"
                    ),
                )
        else:
            # `matching`, `nothing`, or unknown push.default
            return GitPushSpec(
                cwd=str(repo_cwd),
                remote=redact_remote_for_display(remote),
                remote_ref=None,
                expected_sha=None,
                before_sha=None,
                before_known=False,
                is_delete=False,
                is_force=is_force,
                reconcilable=False,
                reason=f"Unsupported push.default={push_default!r} for reconciliation",
            )

        expected_sha = _resolve_local_object_sha("HEAD", cwd=repo_cwd)
    else:
        raw_spec = refspecs[0]
        if "*" in raw_spec:
            return GitPushSpec(
                cwd=str(repo_cwd),
                remote=redact_remote_for_display(remote),
                remote_ref=None,
                expected_sha=None,
                before_sha=None,
                before_known=False,
                is_delete=is_delete,
                is_force=is_force,
                reconcilable=False,
                reason=f"Wildcard refspec {raw_spec!r} cannot be safely reconciled",
            )
        if raw_spec.startswith("+"):
            is_force = True
            raw_spec = raw_spec[1:]
        if raw_spec == "@":
            raw_spec = "HEAD"  # git's shorthand for HEAD

        if ":" in raw_spec:
            src_ref, dst_ref = raw_spec.split(":", 1)
            if not src_ref:
                is_delete = True
                if not dst_ref:
                    return GitPushSpec(
                        cwd=str(repo_cwd),
                        remote=redact_remote_for_display(remote),
                        remote_ref=None,
                        expected_sha=None,
                        before_sha=None,
                        before_known=False,
                        is_delete=True,
                        is_force=is_force,
                        reconcilable=False,
                        reason="Empty delete refspec",
                    )
                remote_ref = _normalize_remote_ref(dst_ref)
                short_delete_name = None if dst_ref.startswith("refs/") else dst_ref
            else:
                src_full = _resolve_symbolic_full_name(src_ref, cwd=repo_cwd)
                remote_ref = _normalize_remote_ref(dst_ref or src_ref, src_full_ref=src_full)
                local_src = src_ref
                expected_sha = _resolve_local_object_sha(src_ref, cwd=repo_cwd)
        else:
            if is_delete:
                remote_ref = _normalize_remote_ref(raw_spec)
                short_delete_name = None if raw_spec.startswith("refs/") else raw_spec
            else:
                # Explicit colon-less refspecs can be remapped by `remote.<r>.push` or
                # `push.default=upstream`/`tracking` — fail closed instead of guessing!
                if _git_config_has(f"remote.{remote}.push", cwd=repo_cwd):
                    safe_remote = redact_remote_for_display(remote)
                    return GitPushSpec(
                        cwd=str(repo_cwd),
                        remote=safe_remote,
                        remote_ref=None,
                        expected_sha=None,
                        before_sha=None,
                        before_known=False,
                        is_delete=False,
                        is_force=is_force,
                        reconcilable=False,
                        reason=(
                            f"Custom remote.{safe_remote}.push refspec configured; "
                            "cannot safely reconcile colon-less refspec"
                        ),
                    )
                push_default = (_git_config_get("push.default", cwd=repo_cwd) or "simple").lower()
                src_full = _resolve_symbolic_full_name(raw_spec, cwd=repo_cwd)
                if raw_spec == "HEAD" and current_branch:
                    branch_for_merge: str | None = current_branch
                elif src_full and src_full.startswith("refs/heads/"):
                    branch_for_merge = src_full[len("refs/heads/") :]
                else:
                    branch_for_merge = None
                if push_default in ("upstream", "tracking") and branch_for_merge:
                    cfg_merge = _git_config_get(f"branch.{branch_for_merge}.merge", cwd=repo_cwd)
                    if cfg_merge:
                        return GitPushSpec(
                            cwd=str(repo_cwd),
                            remote=redact_remote_for_display(remote),
                            remote_ref=None,
                            expected_sha=None,
                            before_sha=None,
                            before_known=False,
                            is_delete=False,
                            is_force=is_force,
                            reconcilable=False,
                            reason=(
                                f"push.default={push_default} with branch.{branch_for_merge}.merge "
                                "remaps colon-less refspec; refusing to guess destination"
                            ),
                        )

                if raw_spec == "HEAD" and current_branch:
                    remote_ref = f"refs/heads/{current_branch}"
                else:
                    remote_ref = _normalize_remote_ref(raw_spec, src_full_ref=src_full)
                local_src = raw_spec
                expected_sha = _resolve_local_object_sha(raw_spec, cwd=repo_cwd)

    if remote_ref is None or (not is_delete and expected_sha is None):
        return GitPushSpec(
            cwd=str(repo_cwd),
            remote=redact_remote_for_display(remote) if remote else None,
            remote_ref=remote_ref,
            expected_sha=expected_sha,
            before_sha=None,
            before_known=False,
            is_delete=is_delete,
            is_force=is_force,
            reconcilable=False,
            reason="Could not resolve local target object SHA or remote ref",
        )

    before_known = False
    before_sha: str | None = None
    delete_ref_guessed = False
    if probe_remote and remote is not None:
        started = time.monotonic()
        ok, current_sha, _ = _ls_remote_ref(
            remote, remote_ref, cwd=repo_cwd, timeout_seconds=timeout_seconds
        )
        if ok and current_sha is None and is_delete and short_delete_name is not None:
            # `--delete v1` names a branch or a tag; git picks whichever the remote has.
            tag_ref = f"refs/tags/{short_delete_name}"
            left = max(0.1, timeout_seconds - (time.monotonic() - started))
            ok, current_sha, _ = _ls_remote_ref(remote, tag_ref, cwd=repo_cwd, timeout_seconds=left)
            if current_sha is not None:
                remote_ref = tag_ref
            else:
                delete_ref_guessed = ok
        if ok:
            before_known = True
            before_sha = current_sha
        if not is_delete:
            # The probe can take seconds; record the commit that git will push now.
            expected_sha = _resolve_local_object_sha(local_src, cwd=repo_cwd) or expected_sha

    return GitPushSpec(
        cwd=str(repo_cwd),
        remote=redact_remote_for_display(remote) if remote else None,
        remote_ref=remote_ref,
        expected_sha=expected_sha,
        before_sha=before_sha,
        before_known=before_known,
        is_delete=is_delete,
        is_force=is_force,
        reconcilable=True,
        delete_ref_guessed=delete_ref_guessed,
    )


# git prints these before it has sent anything: no local ref, no remote ref to delete, no
# destination, or no answer to the first contact ("Could not read from remote repository" and
# "unable to access" are only printed while the remote's ref list is being read).
_PUSH_NOT_SENT_RE = re.compile(
    r"^(?:"
    r"fatal: The current branch .+ has no upstream branch\.|"
    r"fatal: You are not currently on a branch\.|"
    r"fatal: No configured push destination\.|"
    r"fatal: not a git repository|"
    r"fatal: .+ does not appear to be a git repository|"
    r"fatal: Could not read from remote repository\.|"
    r"fatal: unable to access |"
    r"error: src refspec .+ does not match any|"
    r"error: unable to delete '.+': remote ref does not exist"
    r")",
    re.MULTILINE,
)
# One line per ref: a flag character, then `[summary]` or `<old>..<new>`.
_PUSH_REF_STATUS_RE = re.compile(
    r"^ ([ +*=!t-]) (\[[^\]\n]+\]|[0-9a-f]+\.{2,3}[0-9a-f]+)", re.MULTILINE
)


def push_was_refused(argv: Sequence[str], stderr: str) -> bool:
    """Return True only when git's own output proves that a failed push changed nothing."""
    if any(tok == "--quiet" or re.fullmatch(r"-[a-zA-Z]*q[a-zA-Z]*", tok) for tok in argv):
        return False  # quiet pushes hide the refs that did land
    if "--porcelain" in argv or re.search(r"RPC failed|remote end hung up", stderr):
        return False  # the ref lines are on stdout, or the reply was lost after sending
    statuses = _PUSH_REF_STATUS_RE.findall(stderr)
    if statuses:
        return all(
            flag == "!" and summary in ("[rejected]", "[remote rejected]")
            for flag, summary in statuses
        )
    # "To <remote>" heads the result of a push; git's advice also has lines starting with "To".
    contacted = re.search(r"^To (?!push the |have this )", stderr, re.MULTILINE) is not None
    return not contacted and _PUSH_NOT_SENT_RE.search(stderr) is not None


class GitPushReconciler:
    """Read-only ``git ls-remote`` reconciler for wrapped ``git push`` actions."""

    def __init__(self, *, timeout_seconds: float = DEFAULT_GIT_TIMEOUT) -> None:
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
        self._timeout_seconds = float(timeout_seconds)

    @property
    def name(self) -> str:
        return "git_push"

    def can_reconcile(self, record: ActionRecord) -> bool:
        _, meta = parse_summary_meta(record.summary)
        if meta.get("adapter") == "git_push":
            return True
        return record.tool_name.lower() in _GIT_PUSH_TOOLS

    def reconcile(self, record: ActionRecord) -> ReconcileResult:
        """Compare remote ref SHA via read-only ``git ls-remote`` against ``expected_sha``."""
        _, meta = parse_summary_meta(record.summary)
        if meta.get("reconcilable") is False:
            reason = meta.get("reason") or "git push action was marked non-reconcilable"
            return ReconcileResult(state=ReconcileState.UNKNOWN, details=str(reason))

        remote = meta.get("remote")
        remote_ref = meta.get("remote_ref")
        expected_sha = meta.get("expected_sha")
        before_sha = meta.get("before_sha")
        before_known = bool(meta.get("before_known", False))
        is_delete = bool(meta.get("is_delete", False))
        cwd_raw = meta.get("cwd")

        if not isinstance(remote, str) or not remote.strip():
            return ReconcileResult(
                state=ReconcileState.UNKNOWN,
                details="Missing remote name in git push metadata",
            )
        if not isinstance(remote_ref, str) or not remote_ref.strip():
            return ReconcileResult(
                state=ReconcileState.UNKNOWN,
                details="Missing remote_ref in git push metadata",
            )
        if not is_delete:
            if not isinstance(expected_sha, str) or not _HEX_SHA_RE.match(expected_sha.lower()):
                return ReconcileResult(
                    state=ReconcileState.UNKNOWN,
                    details="Missing or invalid expected_sha in git push metadata",
                )
            expected_sha = expected_sha.lower()

        if before_sha is not None:
            if not isinstance(before_sha, str) or not _HEX_SHA_RE.match(before_sha.lower()):
                before_known = False
                before_sha = None
            else:
                before_sha = before_sha.lower()

        repo_cwd = Path(cwd_raw) if isinstance(cwd_raw, str) and cwd_raw.strip() else Path.cwd()
        if not repo_cwd.is_dir():
            return ReconcileResult(
                state=ReconcileState.UNKNOWN,
                details=f"Recorded repository directory does not exist: {repo_cwd}",
            )

        ok, current_sha, err = _ls_remote_ref(
            remote,
            remote_ref,
            cwd=repo_cwd,
            timeout_seconds=self._timeout_seconds,
        )
        if not ok:
            return ReconcileResult(
                state=ReconcileState.UNKNOWN,
                details=err or f"git ls-remote failed for {remote} {remote_ref}",
            )

        if is_delete:
            if current_sha is None:
                if before_known and before_sha is not None:
                    return ReconcileResult(
                        state=ReconcileState.FOUND,
                        result_ref=f"deleted {remote} {remote_ref}",
                        summary=f"Confirmed deletion of {remote} {remote_ref}",
                        details=f"Remote ref {remote_ref} (was {before_sha[:12]}) is now absent",
                    )
                return ReconcileResult(
                    state=ReconcileState.UNKNOWN,
                    details=(
                        f"Remote ref {remote_ref} is absent, but pre-push state was not recorded"
                    ),
                )
            if before_known and before_sha is not None and current_sha == before_sha:
                return ReconcileResult(
                    state=ReconcileState.NOT_FOUND,
                    details=(
                        f"Remote ref {remote} {remote_ref} is still at pre-push SHA "
                        f"{before_sha[:12]}; delete did not land"
                    ),
                )
            return ReconcileResult(
                state=ReconcileState.UNKNOWN,
                details=(
                    f"Remote ref {remote} {remote_ref} is at {current_sha[:12]} "
                    f"(pre-push SHA was {before_sha[:12] if before_sha else 'unknown'}); "
                    "concurrent push detected"
                ),
            )

        assert expected_sha is not None
        if current_sha == expected_sha:
            return ReconcileResult(
                state=ReconcileState.FOUND,
                result_ref=f"{remote} {remote_ref}@{expected_sha[:12]}",
                summary=f"Confirmed push of {remote} {remote_ref} at {expected_sha[:12]}",
                details=f"git ls-remote matched expected SHA {expected_sha}",
            )

        if before_known:
            if current_sha == before_sha:
                before_desc = before_sha[:12] if before_sha else "absent"
                return ReconcileResult(
                    state=ReconcileState.NOT_FOUND,
                    details=(
                        f"Remote ref {remote} {remote_ref} is still {before_desc} "
                        f"(expected {expected_sha[:12]}); push did not land"
                    ),
                )
            curr_desc = current_sha[:12] if current_sha else "absent"
            before_desc = before_sha[:12] if before_sha else "absent"
            return ReconcileResult(
                state=ReconcileState.UNKNOWN,
                details=(
                    f"Remote ref {remote} {remote_ref} moved concurrently to {curr_desc} "
                    f"(was {before_desc}, expected {expected_sha[:12]})"
                ),
            )

        curr_desc = current_sha[:12] if current_sha else "absent"
        return ReconcileResult(
            state=ReconcileState.UNKNOWN,
            details=(
                f"Remote ref {remote} {remote_ref} is {curr_desc} (expected {expected_sha[:12]}) "
                "and the remote could not be read before the push, so sidefx cannot prove that it "
                "did not land; compare by hand and record the result with `sidefx resolve`"
            ),
        )
