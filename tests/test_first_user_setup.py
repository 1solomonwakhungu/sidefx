"""Regression tests for problems first-time users hit with receipts, setup and paths."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sidefx.cli import main
from sidefx.config import discover_config_path
from sidefx.doctor import run_doctor
from sidefx.hook import run_claude_code_stop_hook
from sidefx.journal import Journal
from sidefx.receipt import merge_claude_code_settings


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("SIDEFX_DB", "SIDEFX_CONFIG", "SIDEFX_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / ".git").mkdir()
    return path


def _write(db: Path, session: str, action: str, *, status: str = "confirmed") -> None:
    with Journal(db) as journal:
        rec = journal.begin_action(
            session_id=session,
            actor="t",
            surface="mcp",
            tool_name="create_issue",
            target="mcp:x",
            payload={"n": action},
            action_id=action,
        ).record
        if status == "confirmed":
            journal.mark_confirmed("t", "mcp:x", action, attempt=rec.attempt)
        elif status == "unknown":
            journal.mark_unknown("t", "mcp:x", action, attempt=rec.attempt, error="lost")


def _hook(cwd: Path, session: str = "claude-1", transcript: Path | None = None) -> str:
    payload = {"session_id": session, "cwd": str(cwd)}
    if transcript is not None:
        payload["transcript_path"] = str(transcript)
    result = run_claude_code_stop_hook(stdin=io.StringIO(json.dumps(payload)))
    return result["systemMessage"] if result is not None else ""


def _transcript(tmp_path: Path, started: str) -> Path:
    path = tmp_path / "transcript.jsonl"
    path.write_text('{"type":"custom-title"}\n' + json.dumps({"timestamp": started}) + "\n")
    return path


# Stop hook


def test_hook_does_not_repeat_an_old_terminal_receipt(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    _write(repo / ".sidefx/journal.db", "sess-old", "a1")
    (repo / ".sidefx/current-session").write_text("sess-old\n")
    assert _hook(repo, transcript=_transcript(tmp_path, "2099-01-01T00:00:00.000Z")) == ""
    assert "a1" in _hook(repo, transcript=_transcript(tmp_path, "2020-01-01T00:00:00.000Z"))


def test_hook_mentions_writes_a_running_proxy_filed_under_the_previous_session(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    db = repo / ".sidefx/journal.db"
    _write(db, "before-clear", "a1")
    started = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    _write(db, "before-clear", "a2")
    _write(db, "parallel-session", "a3")
    message = _hook(repo, "after-clear", _transcript(tmp_path, started))
    assert "1 more MCP write(s)" in message
    assert "sidefx report --all" in message
    assert _hook(repo, "after-clear", _transcript(tmp_path, "2099-01-01T00:00:00.000Z")) == ""


def test_hook_finds_the_project_journal_from_a_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path / "repo")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: ../repo/.git/worktrees/w\n")
    _write(repo / ".sidefx/journal.db", "s", "lost-1", status="unknown")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo))
    message = _hook(worktree)
    assert "lost-1" in message
    # A plain `sidefx reconcile` here would look at the worktree's own, empty journal.
    assert f"--db {repo / '.sidefx/journal.db'}" in message
    (repo / ".sidefx.json").write_text("{ broken")
    assert ".sidefx.json" in _hook(worktree)


def test_hook_reports_a_journal_it_cannot_read(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    (repo / ".sidefx").mkdir()
    (repo / ".sidefx/journal.db").write_bytes(b"not a database, long enough to be read" * 40)
    message = _hook(repo)
    assert "writes may be missing here" in message
    assert "sidefx doctor" in message


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every folder")
def test_hook_reports_a_journal_folder_it_cannot_open(tmp_path: Path) -> None:
    folder = tmp_path / ".sidefx"
    folder.mkdir()
    folder.chmod(0)
    try:
        assert "writes may be missing here" in _hook(tmp_path)
    finally:
        folder.chmod(0o700)


def test_hook_reports_a_broken_config_and_still_lists_unresolved_writes(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    (repo / ".sidefx.json").write_text("{ broken")
    assert ".sidefx.json" in _hook(repo)
    _write(repo / ".sidefx/journal.db", "s", "lost-1", status="unknown")
    message = _hook(repo)
    assert ".sidefx.json" in message
    assert "lost-1" in message


def test_hook_receipt_stays_short(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    for number in range(30):
        _write(repo / ".sidefx/journal.db", "claude-1", f"a{number:02}")
    message = _hook(repo)
    assert "30 confirmed" in message
    assert "10 older not shown; run `sidefx report --session-id claude-1`" in message
    assert "a29" in message
    assert "a05" not in message


# Journal and config paths


def test_packages_of_one_repository_keep_separate_journals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`publish-1.2.0` in two packages is two writes, and `init` must not hide earlier rows."""
    repo = _repo(tmp_path / "repo")
    publish = [sys.executable, "-c", "print('x', file=open('published', 'a'))"]
    for package in ("api", "web"):
        (repo / package).mkdir()
        monkeypatch.chdir(repo / package)
        assert main(["wrap", "--action-id", "publish-1.2.0", "--", *publish]) == 0
        assert main(["init"]) == 0
        assert main(["wrap", "--action-id", "publish-1.2.0", "--", *publish]) == 0
        assert (repo / package / "published").read_text() == "x\n"


def test_unexpanded_variable_in_the_journal_path_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIDEFX_DB", "$HOME/state/journal.db")
    assert main(["wrap", "--", sys.executable, "-c", "pass"]) == 1
    assert "was not expanded" in capsys.readouterr().err
    assert not (tmp_path / "$HOME").exists()
    # A folder that already has that name keeps working, from every subfolder.
    monkeypatch.delenv("SIDEFX_DB")
    _write(tmp_path / "$HOME/journal.db", "s", "a1")
    (tmp_path / ".sidefx.json").write_text('{"version": 1, "journal_path": "$HOME/journal.db"}')
    (tmp_path / "sub").mkdir()
    monkeypatch.chdir(tmp_path / "sub")
    assert main(["wrap", "--", sys.executable, "-c", "pass"]) == 0


def test_journal_gitignore_is_never_seen_half_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def killed(*_args: object) -> None:
        raise OSError("killed before the file was complete")

    monkeypatch.setattr(os, "replace", killed)
    with Journal(tmp_path / ".sidefx/journal.db"):
        pass
    assert not (tmp_path / ".sidefx/.gitignore").exists()


@pytest.mark.parametrize("kind", ["folder", "dangling link"])
def test_an_ignored_config_is_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    repo = _repo(tmp_path / "repo")
    config = repo / ".sidefx.json"
    if kind == "folder":
        config.mkdir()
    else:
        config.symlink_to(tmp_path / "gone.json")
    assert discover_config_path(repo) is None
    assert f"ignoring {config}" in capsys.readouterr().err


def test_a_config_of_another_user_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path / "repo")
    (repo / ".sidefx.json").write_text("{}")
    monkeypatch.setattr("os.getuid", lambda: 54321)
    assert discover_config_path(repo) is None
    assert "belongs to another user" in capsys.readouterr().err


def test_init_in_a_subfolder_says_that_the_outer_rules_stop_applying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    assert main(["init"]) == 0
    assert "no longer applies" not in capsys.readouterr().err
    (repo / "pkg").mkdir()
    monkeypatch.chdir(repo / "pkg")
    assert main(["init"]) == 0
    assert f"{repo / '.sidefx.json'} no longer applies" in capsys.readouterr().err


# doctor and setup


def _check(report: dict[str, object], name: str) -> dict[str, str]:
    return next(c for c in report["checks"] if c["name"] == name)  # type: ignore[attr-defined]


def test_doctor_knows_the_hook_that_comes_with_the_plugin(tmp_path: Path) -> None:
    settings = Path.home() / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text('{"enabledPlugins": {"sidefx@sidefx": true}}')
    assert _check(run_doctor(cwd=tmp_path), "claude_code_hook")["status"] == "ok"
    project = tmp_path / ".claude/settings.local.json"
    project.parent.mkdir()
    project.write_text('{"enabledPlugins": {"sidefx@sidefx": false}}')
    assert _check(run_doctor(cwd=tmp_path), "claude_code_hook")["status"] == "warn"


@pytest.fixture
def uvx_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "uv/archive-v0/abc/bin"
    folder.mkdir(parents=True)
    script = folder / "sidefx"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.setattr(sys, "executable", str(folder / "python"))


@pytest.mark.usefixtures("uvx_only")
def test_doctor_does_not_call_a_uvx_cache_an_install(tmp_path: Path) -> None:
    check = _check(run_doctor(cwd=tmp_path), "path")
    assert check["status"] == "warn"
    assert "temporary" in check["summary"]


@pytest.mark.usefixtures("uvx_only")
def test_init_from_uvx_writes_a_hook_that_can_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["init", "--claude-code", "--write"]) == 0
    settings = tmp_path / ".claude/settings.json"
    assert '"uvx sidefx hook claude-code"' in settings.read_text()
    _, modified = merge_claude_code_settings(settings)
    assert modified is False
    # Repairs the entry that earlier releases wrote.
    settings.write_text(settings.read_text().replace("uvx sidefx", "sidefx"))
    assert main(["init", "--claude-code", "--write"]) == 0
    assert settings.read_text().count("uvx sidefx hook claude-code") == 1


@pytest.mark.parametrize(
    ("path", "temporary"),
    [
        ("/Users/a/.cache/uv/archive-v0/Xy_12/bin/python", True),
        ("/Users/a/Library/Caches/pipx/0a1b/bin/python", True),
        ("/Users/a/.local/pipx/.cache/0a1b/bin/python", True),
        ("/Users/a/.local/share/uv/tools/sidefx/bin/python", False),
        ("/Users/a/.local/pipx/venvs/sidefx/bin/python", False),
        ("/Users/a/code/archive-v2/.venv/bin/python", False),
    ],
)
def test_temporary_environments_are_told_from_installs(path: str, temporary: bool) -> None:
    from sidefx.receipt import running_from_tool_cache

    assert running_from_tool_cache(path) is temporary


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every folder")
def test_doctor_explains_a_journal_folder_it_cannot_read(tmp_path: Path) -> None:
    folder = tmp_path / ".sidefx"
    folder.mkdir()
    folder.chmod(0)
    try:
        check = _check(run_doctor(cwd=tmp_path), "journal")
    finally:
        folder.chmod(0o700)
    assert check["status"] == "fail"
    assert "Permission denied" in check["summary"]


# status, session, report


def test_status_says_when_the_list_is_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    for number in range(25):
        _write(tmp_path / ".sidefx/journal.db", "s", f"a{number}")
    assert main(["status"]) == 0
    assert "Showing the newest 20 of 25" in capsys.readouterr().out
    assert main(["status", "--limit", "25"]) == 0
    assert "Showing" not in capsys.readouterr().out
    assert main(["status", "--status", "unknown"]) == 0
    assert "Showing" not in capsys.readouterr().out


def test_status_with_an_empty_session_id_shows_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / ".sidefx/journal.db", "s", "a1")
    assert main(["status", "--session-id", ""]) == 0
    assert "a1" in capsys.readouterr().out


def test_session_new_says_when_the_config_overrides_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".sidefx.json").write_text('{"default_session_id": "fixed"}')
    assert main(["session", "new"]) == 0
    assert "default_session_id" in capsys.readouterr().err


def test_report_works_on_an_ascii_terminal(tmp_path: Path) -> None:
    _write(tmp_path / ".sidefx/journal.db", "s", "a1")
    result = subprocess.run(
        [sys.executable, "-m", "sidefx", "report", "--all"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONIOENCODING": "ascii"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "a1" in result.stdout


def test_proxy_waits_for_a_server_that_restarts_slowly(tmp_path: Path) -> None:
    server = tmp_path / "server.py"
    server.write_text(
        """
import json, sys, time
from pathlib import Path
starts = Path("starts")
restarted = starts.exists()
starts.touch()
if restarted:
    time.sleep(5.5)
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("method") == "tools/call":
        if msg["params"]["name"] == "create_hang":
            time.sleep(60)
        result = {"content": [{"type": "text", "text": "done"}]}
    else:
        result = {}
    if "id" in msg:
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
"""
    )
    command = [sys.executable, "-m", "sidefx", "mcp-proxy", "--deterministic-ids"]
    command += ["--restart-on-timeout", "--timeout", "0.5", "--", sys.executable, str(server)]
    proxy = subprocess.Popen(
        command, cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )

    def call(number: int, method: str, tool: str = "") -> dict[str, object]:
        message = {"jsonrpc": "2.0", "id": number, "method": method, "params": {}}
        if tool:
            message["params"] = {"name": tool, "arguments": {}}
        assert proxy.stdin is not None
        assert proxy.stdout is not None
        proxy.stdin.write(json.dumps(message) + "\n")
        proxy.stdin.flush()
        return json.loads(proxy.stdout.readline())

    with proxy:
        try:
            call(1, "initialize")
            assert "error" in call(2, "tools/call", "create_hang")
            assert "result" in call(3, "tools/list")
        finally:
            proxy.kill()
