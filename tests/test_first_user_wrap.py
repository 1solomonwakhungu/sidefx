"""Regression tests for `sidefx wrap`, `reconcile` and `resolve` as a first-time user runs them.

Everything external is a local fake: bare git repositories, a small HTTP server, a fake `gh`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from sidefx.cli import main
from sidefx.guidance import replay_command
from sidefx.journal import (
    ActionRecord,
    ActionStatus,
    Journal,
    JournalError,
    StaleAttemptError,
    Surface,
)
from sidefx.reconcilers import git_push, inspect_git_push
from sidefx.wrapper import EXIT_OUTCOME_UNKNOWN, EXIT_PAYLOAD_MISMATCH, EXIT_TIMEOUT, wrap_command

GIT_ENV = {
    "GIT_AUTHOR_NAME": "T",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "T",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SIDEFX_DB", "SIDEFX_CONFIG", "SIDEFX_GITHUB_API_URL", "GH_REPO", "GH_HOST"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {**GIT_ENV, "SIDEFX_SESSION_ID": "s1", "no_proxy": "*"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(tmp_path)


def rows(db: Path) -> list[ActionRecord]:
    if not db.exists():
        return []
    with Journal.open_readonly(db) as journal:
        return journal.list_actions(descending=False)


def make_older(db: Path, seconds: int = 60) -> None:
    """Age every row, as if the user had waited."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime(time.time() - seconds))
    conn = sqlite3.connect(db)
    conn.execute("UPDATE actions SET updated_at = ?", (stamp,))
    conn.commit()
    conn.close()


def write_script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


# --------------------------------------------------------------------------------------- git


class Repo:
    def __init__(self, root: Path) -> None:
        self.bare = root / "remote.git"
        self.work = root / "work"
        self.db = root / "journal.db"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.bare)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.work)], check=True)
        self.git("remote", "add", "origin", str(self.bare))
        self.commit("one")
        self.git("push", "-q", "origin", "main")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        done = subprocess.run(
            ["git", *args], cwd=cwd or self.work, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def commit(self, text: str, cwd: Path | None = None) -> str:
        (cwd or self.work).joinpath("f.txt").write_text(text, encoding="utf-8")
        self.git("add", "f.txt", cwd=cwd)
        self.git("commit", "-q", "-m", text, cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def remote(self, ref: str) -> str | None:
        done = subprocess.run(
            ["git", "rev-parse", "--verify", "-q", ref],
            cwd=self.bare,
            capture_output=True,
            text=True,
            check=False,
        )
        return done.stdout.strip() or None

    def hook(self, name: str, body: str) -> None:
        write_script(self.bare / "hooks" / name, f"#!/bin/sh\n{body}\n")

    def wrap(self, *args: str, options: tuple[str, ...] = ()) -> int:
        """Run ``sidefx wrap -- git -C <work> <args>``."""
        command = ["git", "-C", str(self.work), *args]
        return main(["wrap", "--db", str(self.db), *options, "--", *command])

    def someone_else_pushes(self, branch: str) -> str:
        other = self.work.parent / f"other-{time.monotonic_ns()}"
        subprocess.run(["git", "clone", "-q", "-b", branch, str(self.bare), str(other)], check=True)
        sha = self.commit("theirs", cwd=other)
        self.git("push", "-q", "origin", branch, cwd=other)
        return sha


@pytest.fixture()
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def test_reconcile_waits_before_calling_a_push_lost(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.commit("two")
    repo.hook("pre-receive", "sleep 20")
    assert repo.wrap("push", "origin", "main", options=("--timeout", "2")) == EXIT_TIMEOUT
    capsys.readouterr()

    assert main(["reconcile", "--db", str(repo.db), "--all"]) == 1
    assert "try again in" in capsys.readouterr().out
    assert rows(repo.db)[0].status == ActionStatus.UNKNOWN

    make_older(repo.db)
    assert main(["reconcile", "--db", str(repo.db), "--all"]) == 0
    assert rows(repo.db)[0].status == ActionStatus.FAILED


def test_reconcile_records_a_push_that_landed_at_once(repo: Repo) -> None:
    sha = repo.commit("two")
    repo.hook("post-receive", "sleep 20")
    assert repo.wrap("push", "origin", "main", options=("--timeout", "3")) == EXIT_TIMEOUT
    assert repo.remote("main") == sha
    assert main(["reconcile", "--db", str(repo.db), "--all"]) == 0
    assert rows(repo.db)[0].status == ActionStatus.RECONCILED


@pytest.mark.parametrize("flags", [("--dry-run",), ("-n",), ("-fn",)])
def test_push_dry_run_is_not_recorded(
    repo: Repo, flags: tuple[str, ...], capfd: pytest.CaptureFixture[str]
) -> None:
    before = repo.remote("main")
    repo.commit("two")
    assert repo.wrap("push", *flags, "origin", "main") == 0
    assert "not recorded" in capfd.readouterr().err
    assert repo.remote("main") == before
    assert rows(repo.db) == []


def test_tag_can_be_deleted_twice(repo: Repo) -> None:
    for _ in range(2):
        repo.git("tag", "-f", "v1")
        repo.git("push", "-q", "origin", "v1")
        assert repo.wrap("push", "origin", "--delete", "v1") == 0
        assert repo.remote("refs/tags/v1") is None
        # An immediate retry finds nothing to delete and repeats the recorded result.
        assert repo.wrap("push", "origin", "--delete", "v1") == 0
    assert {row.target for row in rows(repo.db)} == {"origin:refs/tags/v1"}


def test_at_sign_means_head(repo: Repo) -> None:
    sha = repo.commit("two")
    assert repo.wrap("push", "origin", "@") == 0
    assert repo.remote("main") == sha
    assert rows(repo.db)[0].target == "origin:refs/heads/main"


@pytest.mark.parametrize("resolve_first", [False, True])
def test_forced_push_is_not_repeated_over_new_commits(
    repo: Repo, resolve_first: bool, capfd: pytest.CaptureFixture[str]
) -> None:
    push = ("push", "--force", "origin", "main")
    repo.git("commit", "-q", "--amend", "-m", "rewritten")
    if resolve_first:
        repo.hook("pre-receive", "sleep 20")
        assert repo.wrap(*push, options=("--timeout", "2")) == EXIT_TIMEOUT
        (repo.bare / "hooks" / "pre-receive").unlink()
        action_id = rows(repo.db)[0].action_id
        assert main(["resolve", "--db", str(repo.db), "--action-id", action_id, "--landed"]) == 0
    else:
        assert repo.wrap(*push) == 0
    theirs = repo.someone_else_pushes("main")
    capfd.readouterr()

    assert repo.wrap(*push) == EXIT_OUTCOME_UNKNOWN
    err = capfd.readouterr().err
    assert "would overwrite" in err
    assert "--random-action-id" in err
    assert repo.remote("main") == theirs


def test_lease_that_names_the_commit_may_overwrite_it(repo: Repo) -> None:
    repo.git("commit", "-q", "--amend", "-m", "rewritten")
    wanted = repo.git("rev-parse", "HEAD")
    assert repo.wrap("push", "--force", "origin", "main") == 0
    theirs = repo.someone_else_pushes("main")
    assert repo.wrap("push", f"--force-with-lease=main:{theirs}", "origin", "main") == 0
    assert repo.remote("main") == wanted


def test_lost_reply_after_a_noisy_hook_is_not_a_refusal() -> None:
    argv = ["git", "push", "origin", "main"]
    noise = "fatal: not a git repository (or any of the parent directories): .git\n"
    lost = "error: RPC failed; curl 52 Empty reply from server\n"
    assert not git_push.push_was_refused(argv, noise + lost)
    assert not git_push.push_was_refused([*argv, "--porcelain"], noise)


def test_own_forced_pushes_can_alternate(repo: Repo) -> None:
    first = repo.git("rev-parse", "HEAD")
    repo.git("commit", "-q", "--amend", "-m", "variant b")
    second = repo.git("rev-parse", "HEAD")
    for sha in (second, first, second, first):
        repo.git("reset", "-q", "--hard", sha)
        assert repo.wrap("push", "-f", "origin", "main") == 0
        assert repo.remote("main") == sha


def _not_fast_forward(repo: Repo) -> tuple[str, ...]:
    repo.someone_else_pushes("main")
    repo.commit("mine")
    return ("push", "origin", "main")


def _hook_declines(repo: Repo) -> tuple[str, ...]:
    repo.hook("pre-receive", "echo no; exit 1")
    repo.commit("mine")
    return ("push", "origin", "main")


def _no_upstream(repo: Repo) -> tuple[str, ...]:
    repo.git("checkout", "-q", "-b", "feature")
    return ("push",)


@pytest.mark.parametrize(
    "prepare",
    [
        _not_fast_forward,
        _hook_declines,
        _no_upstream,
        lambda repo: ("push", "orign", "main"),
        lambda repo: ("push", "origin", "no-such-branch"),
        lambda repo: ("push", "origin", "--delete", "no-such-branch"),
        lambda repo: ("push", "origin", "main:new", ":no-such-branch"),
    ],
    ids=[
        "non-fast-forward",
        "hook-declined",
        "no-upstream",
        "unknown-remote",
        "bad-refspec",
        "delete-missing-branch",
        "delete-missing-branch-with-another-ref",
    ],
)
def test_push_that_git_refused_is_failed(
    repo: Repo, prepare: Any, capfd: pytest.CaptureFixture[str]
) -> None:
    assert repo.wrap(*prepare(repo)) not in (0, EXIT_OUTCOME_UNKNOWN)
    assert "OUTCOME UNKNOWN" not in capfd.readouterr().err
    assert [row.status for row in rows(repo.db)] == [ActionStatus.FAILED]


def test_branch_can_be_deleted_after_a_delete_that_found_nothing(repo: Repo) -> None:
    delete = ("push", "origin", "--delete", "feat")
    assert repo.wrap(*delete) not in (0, EXIT_OUTCOME_UNKNOWN)
    repo.git("push", "-q", "origin", "main:feat")
    assert repo.wrap(*delete) == 0
    assert repo.remote("feat") is None


@pytest.mark.parametrize("quiet", [(), ("-q",)])
def test_push_with_one_ref_landed_and_one_refused_stays_unknown(
    repo: Repo, quiet: tuple[str, ...]
) -> None:
    repo.someone_else_pushes("main")
    repo.commit("mine")
    repo.git("branch", "extra")
    assert repo.wrap("push", *quiet, "origin", "main", "extra") != 0
    assert repo.remote("extra") is not None
    assert rows(repo.db)[0].status == ActionStatus.UNKNOWN


def test_recorded_commit_is_the_one_that_was_pushed(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.commit("two")
    real = git_push._ls_remote_ref
    amended: list[str] = []

    def amend_meanwhile(*args: Any, **kwargs: Any) -> Any:
        if not amended:
            repo.git("commit", "-q", "--amend", "-m", "amended")
            amended.append(repo.git("rev-parse", "HEAD"))
        return real(*args, **kwargs)

    monkeypatch.setattr(git_push, "_ls_remote_ref", amend_meanwhile)
    assert repo.wrap("push", "origin", "main") == 0
    assert repo.remote("main") == amended[0]
    assert (rows(repo.db)[0].result_ref or "").endswith(f"@{amended[0][:12]}")


def test_push_works_once_an_unreachable_remote_is_back(repo: Repo, tmp_path: Path) -> None:
    sha = repo.commit("two")
    away = tmp_path / "away.git"
    repo.bare.rename(away)
    assert repo.wrap("push", "origin", "main") not in (0, EXIT_OUTCOME_UNKNOWN)
    away.rename(repo.bare)
    assert repo.wrap("push", "origin", "main") == 0
    assert repo.remote("main") == sha


def test_unprovable_push_says_to_check_by_hand(
    repo: Repo, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """The remote was unreadable before the push and the push was cut off: no safe retry."""
    repo.commit("two")
    away = tmp_path / "away.git"
    slow_git = write_script(
        tmp_path / "bin" / "git", '#!/bin/sh\ncase "$*" in *push*) sleep 20;; esac\n'
    )
    repo.bare.rename(away)
    command = [str(slow_git), "-C", str(repo.work), "push", "origin", "main"]
    args = ["wrap", "--db", str(repo.db), "--timeout", "2", "--", *command]
    assert main(args) == EXIT_TIMEOUT
    away.rename(repo.bare)
    capfd.readouterr()
    make_older(repo.db)
    assert main(args) == EXIT_OUTCOME_UNKNOWN
    err = capfd.readouterr().err
    assert "Re-run this exact command" not in err
    assert "could not be read before the push" in err


def test_push_timeout_covers_reading_the_remote(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "ext")
    repo.git("remote", "set-url", "origin", "ext::sleep 30")
    started = time.monotonic()
    assert repo.wrap("push", "origin", "main", options=("--timeout", "3")) == EXIT_TIMEOUT
    assert time.monotonic() - started < 5.5


# -------------------------------------------------------------------------------------- http


class Web:
    """Counts requests and answers with ``status`` (or a redirect to ``location``)."""

    def __init__(self) -> None:
        self.status = 200
        self.location: str | None = None
        self.body = b"ok"
        self.posts: list[bytes] = []
        web = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _answer(self) -> None:
                self.send_response(web.status)
                if web.location:
                    self.send_header("Location", web.location)
                self.send_header("Content-Length", str(len(web.body)))
                self.end_headers()
                self.wfile.write(web.body)

            def do_GET(self) -> None:  # noqa: N802
                self._answer()

            def do_POST(self) -> None:  # noqa: N802
                web.posts.append(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                self._answer()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"


@pytest.fixture()
def web() -> Iterator[Web]:
    server = Web()
    yield server
    server.server.shutdown()
    server.server.server_close()


DEAD_URL = "http://127.0.0.1:9/hook"


def wrap(db: Path, *command: str, options: tuple[str, ...] = ()) -> int:
    return main(["wrap", "--db", str(db), *options, "--", *command])


def test_portal_page_is_not_proof_that_a_branch_is_absent(repo: Repo, web: Web) -> None:
    web.body = b"<html>please log in</html>"
    repo.git("remote", "set-url", "origin", f"{web.url}/repo.git")
    spec = inspect_git_push(["git", "push", "origin", "main"], cwd=repo.work)
    assert spec is not None
    assert spec.before_known is False


@pytest.mark.parametrize("status", [200, 422, 500])
def test_curl_without_fail_flag_is_not_confirmed(
    tmp_path: Path, web: Web, status: int, capfd: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "j.db"
    web.status = status
    command = ("curl", "-sS", "-X", "POST", f"{web.url}/hook", "-d", "a=1")
    assert wrap(db, *command, options=("--action-id", "n1")) == 0
    out, err = capfd.readouterr()
    assert out == "ok"
    assert "not confirmed" in err
    assert "sidefx resolve" in err
    assert rows(db)[0].status == ActionStatus.UNKNOWN
    assert wrap(db, *command, options=("--action-id", "n1")) == EXIT_OUTCOME_UNKNOWN
    assert len(web.posts) == 1


@pytest.mark.parametrize(
    ("flags", "status", "expected"),
    [
        (("-fsS",), 200, ActionStatus.CONFIRMED),
        (("-sS", "--fail-with-body"), 200, ActionStatus.CONFIRMED),
        (("-sSi",), 201, ActionStatus.CONFIRMED),
        (("-sSi",), 500, ActionStatus.UNKNOWN),
        (("-s", "-o", os.devnull, "-w", "%{http_code}"), 204, ActionStatus.CONFIRMED),
        (("-s", "-w", "\\n%{http_code} %{time_total}\\n"), 200, ActionStatus.CONFIRMED),
        (("-s", "-w", "\\t%{http_code}\\t%{size_download}\\n"), 201, ActionStatus.CONFIRMED),
        (("-s", "-o", os.devnull, "-w", "%{http_code}"), 400, ActionStatus.UNKNOWN),
        (("-fsSi",), 302, ActionStatus.UNKNOWN),
    ],
)
def test_curl_with_a_visible_answer(
    tmp_path: Path, web: Web, flags: tuple[str, ...], status: int, expected: ActionStatus
) -> None:
    db = tmp_path / "j.db"
    web.status = status
    if status == 204:
        web.body = b""
    assert wrap(db, "curl", *flags, "-X", "POST", f"{web.url}/hook", "-d", "a=1") == 0
    assert rows(db)[0].status == expected


def test_curl_read_is_confirmed(tmp_path: Path, web: Web) -> None:
    assert wrap(tmp_path / "j.db", "curl", "-sS", f"{web.url}/status") == 0
    assert rows(tmp_path / "j.db")[0].status == ActionStatus.CONFIRMED


def test_curl_that_already_sent_one_request_is_unknown(tmp_path: Path, web: Web) -> None:
    db = tmp_path / "j.db"
    post = ("-X", "POST", "-d", "a=1", f"{web.url}/hook")
    assert wrap(db, "curl", "-fsS", *post, DEAD_URL, options=("--action-id", "two-urls")) == 7
    web.status, web.location = 307, DEAD_URL
    assert wrap(db, "curl", "-fsSL", *post, options=("--action-id", "redirect")) == 7
    assert len(web.posts) == 2
    assert {row.status for row in rows(db)} == {ActionStatus.UNKNOWN}


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (("-fsS",), ActionStatus.UNKNOWN),
        (("-sS", "--fail-early"), ActionStatus.UNKNOWN),
        (("-fsS", "--fail-early"), ActionStatus.CONFIRMED),
    ],
)
def test_curl_exit_code_covers_only_the_last_of_several_urls(
    tmp_path: Path, web: Web, flags: tuple[str, ...], expected: ActionStatus
) -> None:
    db = tmp_path / "j.db"
    assert wrap(db, "curl", *flags, "-d", "a=1", f"{web.url}/1", f"{web.url}/2") == 0
    assert rows(db)[0].status == expected


def test_curl_to_an_ipv6_address_is_one_request(tmp_path: Path) -> None:
    db = tmp_path / "j.db"
    curl = write_script(tmp_path / "bin" / "curl", "#!/bin/sh\nexit 0\n")
    assert wrap(db, str(curl), "-fsS", "-d", "a=1", "http://[::1]:8080/hook") == 0
    assert wrap(db, str(curl), "-fsS", "-d", "a=1", "http://[::1]:8080/hook[1-2]") == 0
    assert [row.status for row in rows(db)] == [ActionStatus.CONFIRMED, ActionStatus.UNKNOWN]


def test_curl_that_never_connected_is_failed(tmp_path: Path) -> None:
    db = tmp_path / "j.db"
    assert wrap(db, "curl", "-fsSL", "--retry", "0", DEAD_URL) == 7
    assert wrap(db, "curl", "-fsS", "-d", "a=1", DEAD_URL) == 7
    bad_certificate = write_script(tmp_path / "bin" / "curl", "#!/bin/sh\nexit 60\n")
    url = "https://self-signed.example"
    assert wrap(db, str(bad_certificate), "-fsS", "-d", "a=1", url) == 60
    assert [row.status for row in rows(db)] == [ActionStatus.FAILED] * 3


@pytest.mark.parametrize("form", [("-d", "@{}"), ("--data-binary", "@{}"), ("-F", "up=@{}")])
def test_changed_payload_file_is_a_different_command(
    tmp_path: Path, web: Web, form: tuple[str, str]
) -> None:
    db = tmp_path / "j.db"
    body = tmp_path / "body.json"
    command = ("curl", "-fsS", form[0], form[1].format(body), f"{web.url}/hook")
    options = ("--action-id", "n1")
    body.write_text("first", encoding="utf-8")
    assert wrap(db, *command, options=options) == 0
    assert wrap(db, *command, options=options) == 0
    assert len(web.posts) == 1
    body.write_text("second", encoding="utf-8")
    assert wrap(db, *command, options=options) == EXIT_PAYLOAD_MISMATCH
    assert len(web.posts) == 1


def record_as_older_release(db: Path, *, target: str, argv: list[str], tool: str) -> None:
    with Journal(db) as journal:
        journal.begin_action(
            action_id="n1",
            session_id="s1",
            actor="agent",
            surface=Surface.CLI,
            tool_name=tool,
            target=target,
            payload={"argv": argv, "target": target, "tool_name": tool},
        )
        journal.mark_confirmed("agent", target, "n1", attempt=1)


def test_rows_of_older_releases_are_not_sent_again(tmp_path: Path, web: Web) -> None:
    secret_url = f"{web.url}/services/T0AbCdEf12GhIj/aB3dE5gH7jK9mN1pQ3rS5tU7"
    body = tmp_path / "body.json"
    body.write_text("x", encoding="utf-8")
    cases: list[tuple[str, str, list[str], tuple[str, ...]]] = [
        ("token-in-url", secret_url, ["-d", "a", secret_url], ()),
        ("token-in-target", f"{secret_url}?k=v", ["-d", "a", web.url], ("--target",)),
        ("payload-file", f"{web.url}/hook", ["-d", f"@{body}", f"{web.url}/hook"], ()),
    ]
    for name, target, args, options in cases:
        db = tmp_path / f"{name}.db"
        argv = ["curl", "-fsS", *args]
        record_as_older_release(db, target=target, argv=argv, tool="curl")
        extra = ("--action-id", "n1", *options, *([target] if options else []))
        assert wrap(db, *argv, options=extra) == 0
        assert web.posts == [], name


def test_secret_in_explicit_target_is_not_stored(
    tmp_path: Path, web: Web, capfd: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "j.db"
    options = ("--action-id", "n1", "--target", "https://bob:hunter2@api.example/x?key=s3cr3t")
    for _ in range(2):
        assert wrap(db, "curl", "-fsS", "-d", "a", web.url, options=options) == 0
    assert len(web.posts) == 1
    stored = b"".join(path.read_bytes() for path in tmp_path.glob("j.db*"))
    out, err = capfd.readouterr()
    for secret in ("hunter2", "s3cr3t"):
        assert secret.encode() not in stored
        assert secret not in out + err
    other = (*options[:3], "https://bob:hunter2@api.example/x?key=0ther")
    assert wrap(db, "curl", "-fsS", "-d", "a", web.url, options=other) == 0
    assert len(web.posts) == 2, "targets that differ only in the hidden part stay separate"


# -------------------------------------------------------------------------- generic commands


def script(tmp_path: Path, ending: str) -> tuple[str, ...]:
    log = shlex.quote(str(tmp_path / "writes.log"))
    path = write_script(tmp_path / "deploy.sh", f"#!/bin/sh\necho write >> {log}\n{ending}\n")
    return (str(path),)


def writes(tmp_path: Path) -> int:
    log = tmp_path / "writes.log"
    return len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0


@pytest.mark.parametrize(
    "ending",
    [
        "exit 28",
        "echo 'requests.exceptions.ReadTimeout: Read timed out.' >&2; exit 1",
        "echo 'Error: read ECONNRESET' >&2; echo '    at stack' >&2; exit 1",
        "echo 'Post \"https://x\": net/http: timeout awaiting response headers' >&2; exit 1",
        "echo 'AxiosError: timeout of 5000ms exceeded' >&2; exit 1",
        "echo 'httpx.ReadTimeout' >&2; exit 1",
        "echo 'curl: (52) Empty reply from server' >&2; exit 1",
        "echo 'httpx.RemoteProtocolError: peer closed connection without sending complete '"
        "'message body' >&2; exit 1",
        "echo 'HTTP 504 Gateway Timeout' >&2; exit 1",
        "echo 'dial tcp 10.0.0.1:443: i/o timeout' >&2; exit 1",
        "echo 'Error: request timeout' >&2; exit 1",
        "echo 'java.io.InterruptedIOException: timeout' >&2; exit 1",
        "echo 'npm error code ERR_SOCKET_TIMEOUT' >&2; exit 1",
        "echo 'AbortError: This operation was aborted' >&2; exit 1",
        "echo 'Error: Request aborted' >&2; exit 1",
        "echo 'curl: (22) The requested URL returned error: 504' >&2; exit 1",
        "echo 'curl: (18) transfer closed with outstanding read data remaining' >&2; exit 1",
        "echo 'psql: error: server closed the connection unexpectedly' >&2; exit 1",
        "echo 'ERROR 2013 (HY000): Lost connection to MySQL server during query' >&2; exit 1",
        "echo 'java.io.IOException: unexpected end of stream' >&2; exit 1",
        "echo 'smtplib.SMTPServerDisconnected: Connection unexpectedly closed' >&2; exit 1",
        "echo 'StreamResetException: stream was reset: CANCEL' >&2; exit 1",
        "echo 'unexpected EOF' >&2; exit 1",
        "echo 'Error from server (Timeout): the request may still be processing' >&2; exit 1",
    ],
)
def test_script_that_lost_the_reply_is_not_repeated(tmp_path: Path, ending: str) -> None:
    db = tmp_path / "j.db"
    command = script(tmp_path, ending)
    assert wrap(db, *command, options=("--action-id", "d1")) in (1, 28)
    assert rows(db)[0].status == ActionStatus.UNKNOWN
    assert wrap(db, *command, options=("--action-id", "d1")) == EXIT_OUTCOME_UNKNOWN
    assert writes(tmp_path) == 1


@pytest.mark.parametrize(
    "error",
    [
        "bad config",
        "usage: publish.py [-h] [--timeout TIMEOUT] --config CONFIG\npublish.py: error: no config",
        "Using defaults: region=eu, timeout=30s, retries=0\nerror: VERSION file is missing",
        "TypeError: send() got an unexpected keyword argument 'timeout'",
        "ValueError: invalid value for --timeout: abc",
        "error: unknown field request_timeout in config.yml",
        "connection timeout: 30s\nerror: VERSION file is missing",
        "Setting connection timeout to 30 seconds\nerror: VERSION file is missing",
        "Error: no VERSION\n  --timeout duration   request timeout in seconds (default 30)",
        "Error: no VERSION\n  -timeout duration\n    \trequest timeout",
        "    except requests.exceptions.ReadTimeout:\nNameError: name 'ReadTimeout' is not defined",
        "error: REQUEST_TIMEOUT is not set",
        "Using gateway timeout 60 seconds\nerror: VERSION file is missing",
        "release.env: line 2: unexpected EOF while looking for matching quote",
        "error: VERSION file is missing. Operation aborted.",
        "Error: cancelled",
        "yaml: line 4: unexpected EOF",
        "found unexpected end of stream while scanning a quoted scalar at line 2 column 8",
        "curl: (56) CONNECT tunnel failed, response 403",
        "curl: (56) Received HTTP code 407 from proxy after CONNECT",
        "Error: broken pipeline definition",
        "curl: (22) The requested URL returned error: 404",
        "curl: (6) Could not resolve host: api.example",
        "curl: (7) Failed to connect to api.example port 443",
    ],
)
def test_script_with_an_ordinary_error_can_be_repeated(tmp_path: Path, error: str) -> None:
    command = script(tmp_path, f"printf '%s\\n' {shlex.quote(error)} >&2; exit 3")
    for _ in range(2):
        assert wrap(tmp_path / "j.db", *command, options=("--action-id", "d1")) == 3
    assert writes(tmp_path) == 2


def test_same_id_on_another_target_warns(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "j.db"
    (command,) = script(tmp_path, "")
    assert wrap(db, "sh", command, options=("--action-id", "d1")) == 0
    assert "warning" not in capfd.readouterr().err
    assert wrap(db, command, options=("--action-id", "d1")) == 0
    err = capfd.readouterr().err
    assert "already confirmed for target 'sh'" in err
    assert "--target" in err


def printed_commands(err: str, verb: str) -> list[list[str]]:
    return [
        shlex.split(found)
        for found in re.findall(r"`(sidefx [^`]+)`", err)
        if shlex.split(found)[1] == verb
    ]


def test_printed_commands_work_with_config_and_shared_id(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "conf dir" / "my.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"version": 1, "journal_path": "j.db"}), encoding="utf-8")
    base = ["wrap", "--config", str(config), "--action-id", "d1"]
    assert main([*base, "--target", "staging", "--", *script(tmp_path, "")]) == 0
    assert main([*base, "--target", "prod", "--", *script(tmp_path, "exit 28")]) == 28
    landed = printed_commands(capfd.readouterr().err, "resolve")[0]
    assert main(landed[1:]) == 0
    status = {row.target: row.status for row in rows(config.parent / "j.db")}
    assert status == {"staging": ActionStatus.CONFIRMED, "prod": ActionStatus.RECONCILED}


def test_printed_commands_work_for_a_pending_row(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "j.db"
    command = script(tmp_path, "")
    argv = list(command)
    with Journal(db) as journal:
        journal.begin_action(
            action_id="d1",
            session_id="s1",
            actor="agent",
            surface=Surface.CLI,
            tool_name="deploy.sh",
            target="deploy.sh",
            payload={"argv": argv, "target": "deploy.sh", "tool_name": "deploy.sh"},
        )
    assert wrap(db, *command, options=("--action-id", "d1")) == EXIT_OUTCOME_UNKNOWN
    err = capfd.readouterr().err
    assert "only once no process is running it and 30 seconds have passed since it ended" in err
    assert main(printed_commands(err, "resolve")[1][1:]) == 0
    assert rows(db)[0].status == ActionStatus.FAILED

    capfd.readouterr()
    with Journal(db) as journal:
        journal.begin_action(
            action_id="p2",
            session_id="s1",
            actor="agent",
            surface=Surface.CLI,
            tool_name="x",
            target="x",
            payload={},
        )
    assert main(["reconcile", "--db", str(db), "--all"]) == 1
    assert "--force-pending --landed" in capfd.readouterr().out


def test_resolve_tells_the_truth_about_one_time_ids(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "j.db"
    command = script(tmp_path, "exit 28")
    assert wrap(db, *command) == 28
    action_id = rows(db)[0].action_id
    capfd.readouterr()
    assert main(["resolve", "--db", str(db), "--action-id", action_id, "--landed"]) == 0
    out = capfd.readouterr().out
    assert "it would run again" in out
    assert f"--action-id {action_id}" in out
    # The advice holds: with the ID the same command replays.
    assert wrap(db, *command, options=("--action-id", action_id)) == 0
    assert writes(tmp_path) == 1


def test_printed_replay_names_the_same_journal_actor_and_target(
    tmp_path: Path, web: Web, capfd: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "my journal.db"
    web.status = 500
    script_run = (("--actor", "bot", "--target", "my app"), script(tmp_path, "exit 28"))
    hook = ("curl", "-sS", "-d", "a=1", f"{web.url}/hook?token=s3cr3t")
    for options, command in (script_run, ((), hook)):
        wrap(db, *command, options=options)
        action_id = rows(db)[-1].action_id
        assert main(["resolve", "--db", str(db), "--action-id", action_id, "--landed"]) == 0
        replay = printed_commands(capfd.readouterr().out, "wrap")[0]
        assert replay[-2:] == ["<same", "command>"]
        assert main([*replay[1:-2], *command]) == 0
    assert "--target <original target>" in replay_command("a1", db_path=db, target="token abc12345")
    assert writes(tmp_path) == 1
    assert len(web.posts) == 1


def test_mistaken_not_landed_can_be_corrected(tmp_path: Path) -> None:
    db = tmp_path / "j.db"
    command = script(tmp_path, "exit 28")
    resolve = ["resolve", "--db", str(db), "--action-id", "d1"]
    assert wrap(db, *command, options=("--action-id", "d1")) == 28
    assert main([*resolve, "--not-landed"]) == 0
    assert main([*resolve, "--landed", "--ref", "https://x.example/1"]) == 0
    assert wrap(db, *command, options=("--action-id", "d1")) == 0
    assert writes(tmp_path) == 1
    assert main([*resolve, "--not-landed"]) == 1, "a recorded write is never re-opened"


def test_late_success_corrects_only_its_own_attempt(tmp_path: Path) -> None:
    key = ("agent", "t", "a1")

    def begin(journal: Journal) -> None:
        journal.begin_action(
            action_id="a1",
            session_id="s1",
            actor="agent",
            surface=Surface.MCP,
            tool_name="x",
            target="t",
            payload={},
        )

    with Journal(tmp_path / "j.db") as journal:
        begin(journal)
        journal.mark_failed(*key, attempt=1)
        begin(journal)
        journal.mark_failed(*key, attempt=2)
        with pytest.raises(StaleAttemptError):
            journal.mark_reconciled(*key, attempt=1)
        assert journal.mark_reconciled(*key, attempt=2).status == ActionStatus.RECONCILED


def test_unwritable_journal_after_the_run_keeps_output_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    def locked(*_args: Any, **_kwargs: Any) -> None:
        raise JournalError("SQLite transaction failed: database is locked")

    monkeypatch.setattr(Journal, "mark_confirmed", locked)
    command = script(tmp_path, "echo created-42")
    options = ("--action-id", "d1")
    assert wrap(tmp_path / "j.db", *command, options=options) == EXIT_OUTCOME_UNKNOWN
    out, err = capfd.readouterr()
    assert "created-42" in out
    assert "OUTCOME UNKNOWN" in err
    assert "action_id=d1" in err
    assert "database is locked" in err


def test_emptied_journal_is_refused(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "j.db"
    command = script(tmp_path, "")
    assert wrap(db, *command, options=("--action-id", "d1")) == 0
    for path in tmp_path.glob("j.db-*"):
        path.unlink()
    db.write_bytes(b"")
    assert wrap(db, *command, options=("--action-id", "d1")) == 1
    assert "holds no sidefx journal" in capfd.readouterr().err
    assert writes(tmp_path) == 1


def test_doctor_reports_damaged_and_symlinked_journals(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "j.db"
    with Journal(db) as journal:
        for number in range(200):
            journal.begin_action(
                action_id=f"a{number}",
                session_id="s1",
                actor="agent",
                surface=Surface.CLI,
                tool_name="x",
                target="t",
                payload={"n": number},
            )
    capfd.readouterr()

    def journal_status(path: Path) -> str:
        main(["--db", str(path), "doctor", "--json"])
        checks = json.loads(capfd.readouterr().out)["checks"]
        return next(check["status"] for check in checks if check["name"] == "journal")

    assert journal_status(db) == "ok"
    link = tmp_path / "link.db"
    link.symlink_to(db)
    assert journal_status(link) == "fail"
    dangling = tmp_path / "dangling.db"
    dangling.symlink_to(tmp_path / "absent.db")
    assert journal_status(dangling) == "fail"

    data = bytearray(db.read_bytes())
    data[-4096:] = b"\xa5" * 4096
    db.write_bytes(bytes(data))
    assert journal_status(db) == "fail"


# ------------------------------------------------------------------------------ child process

# A test run started in the background inherits an ignored SIGINT; a terminal user does not.
_RUN = (
    "import signal, sys; from sidefx.cli import main; "
    "signal.signal(signal.SIGINT, signal.default_int_handler); sys.exit(main())"
)


def spawn(db: Path, *command: str, prefix: tuple[str, ...] = ()) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [*prefix, sys.executable, "-c", _RUN, "wrap", "--db", str(db), "--", *command],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )


def wait_for(path: Path, text: str = "") -> None:
    deadline = time.monotonic() + 20
    while not (path.exists() and text in path.read_text(encoding="utf-8")):
        assert time.monotonic() < deadline, f"{path} never contained {text!r}"
        time.sleep(0.02)


def trapping_child(log: Path, cleanup_seconds: float) -> tuple[str, ...]:
    code = (
        "import os, signal, sys, time\n"
        f"log = open({str(log)!r}, 'a', buffering=1)\n"
        "def stop(*_):\n"
        "    log.write('term\\n')\n"
        f"    time.sleep({cleanup_seconds})\n"
        "    log.write('cleaned\\n')\n"
        "    sys.exit(1)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "log.write(f'pid={os.getpid()}\\n')\n"
        "time.sleep(60)\n"
    )
    return (sys.executable, "-c", code)


def child_pid(log: Path) -> int:
    return int(re.findall(r"pid=(\d+)", log.read_text(encoding="utf-8"))[0])


@pytest.mark.parametrize("shell", [False, True])
def test_child_gets_time_to_clean_up(tmp_path: Path, shell: bool) -> None:
    log = tmp_path / "child.log"
    command = trapping_child(log, 1.0)
    if shell:
        command = (
            str(write_script(tmp_path / "run.sh", f"#!/bin/bash\n{shlex.join(command)}\ntrue\n")),
        )
    proc = spawn(tmp_path / "j.db", *command)
    wait_for(log, "pid=")
    proc.send_signal(signal.SIGINT)
    proc.communicate(timeout=20)
    assert proc.returncode == 130
    assert "cleaned" in log.read_text(encoding="utf-8")


def test_second_ctrl_c_does_not_leave_the_child_running(tmp_path: Path) -> None:
    log = tmp_path / "child.log"
    db = tmp_path / "j.db"
    proc = spawn(db, *trapping_child(log, 30.0))
    wait_for(log, "pid=")
    proc.send_signal(signal.SIGINT)
    wait_for(log, "term")
    proc.send_signal(signal.SIGINT)
    proc.communicate(timeout=20)
    assert proc.returncode == 130
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid(log), 0)
    assert rows(db)[0].status == ActionStatus.UNKNOWN


@pytest.mark.parametrize("merged", [False, True])
def test_reader_that_leaves_early_does_not_hide_the_exit_code(tmp_path: Path, merged: bool) -> None:
    big = write_script(
        tmp_path / "big.sh", "#!/bin/sh\nyes 'a long line of output' | head -c 400000\nexit 28\n"
    )
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    command = [sys.executable, "-c", _RUN, "wrap", "--db", str(tmp_path / "j.db"), "--", str(big)]
    with os.fdopen(write_fd, "wb") as closed_pipe:
        done = subprocess.run(
            command, stdout=closed_pipe, stderr=closed_pipe if merged else subprocess.PIPE
        )
    assert done.returncode == 28
    if not merged:
        assert b"sidefx resolve" in done.stderr
        assert b"BrokenPipe" not in done.stderr


def test_nohup_survives_a_hangup(tmp_path: Path) -> None:
    started = tmp_path / "started"
    code = f"import time; open({str(started)!r}, 'w').close(); time.sleep(1.5); print('done')"
    ignore = "import os, signal, sys; signal.signal(signal.SIGHUP, signal.SIG_IGN); "
    ignore += "os.execv(sys.argv[1], sys.argv[1:])"
    prefix = (sys.executable, "-c", ignore)
    proc = spawn(tmp_path / "j.db", sys.executable, "-c", code, prefix=prefix)
    wait_for(started)
    proc.send_signal(signal.SIGHUP)
    out, _ = proc.communicate(timeout=20)
    assert proc.returncode == 0
    assert out == b"done\n"


def test_background_process_does_not_hide_the_exit_code(tmp_path: Path) -> None:
    with Journal(tmp_path / "j.db") as journal:
        result = wrap_command(
            ["sh", "-c", "sleep 4 & echo started"],
            journal=journal,
            action_id="d1",
            timeout_seconds=1.0,
        )
    assert result.exit_code == 0
    assert result.stdout == "started\n"
    assert result.status == ActionStatus.CONFIRMED


# ---------------------------------------------------------------------------------------- gh


class Hub:
    """A fake `gh` whose creates and comments land in a file served as the GitHub REST API."""

    def __init__(self, root: Path) -> None:
        self.items = root / "items.jsonl"
        self.drop_reply = root / "drop-reply"
        self.db = root / "gh.db"
        self.gh = write_script(
            root / "bin" / "gh",
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "if '--dry-run' in args or '--web' in args or '-w' in args:\n"
            "    print('Would have created'); sys.exit(0)\n"
            "body = args[args.index('--body') + 1]\n"
            f"path = {str(self.items)!r}\n"
            "with open(path, 'a') as out:\n"
            "    out.write(json.dumps({'body': body, 'argv': args}) + '\\n')\n"
            "number = len(open(path).readlines())\n"
            f"if os.path.exists({str(self.drop_reply)!r}):\n"
            "    print('unexpected EOF', file=sys.stderr); sys.exit(1)\n"
            "print(f'https://github.com/o/r/issues/{number}')\n",
        )
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                listing = [
                    {
                        "number": n,
                        "body": item["body"],
                        "html_url": f"https://github.com/o/r/issues/{n}",
                        "user": {"login": "me"},
                    }
                    for n, item in enumerate(hub.landed(), start=1)
                ]
                raw = json.dumps(listing).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def landed(self) -> list[dict[str, Any]]:
        if not self.items.exists():
            return []
        return [json.loads(line) for line in self.items.read_text("utf-8").splitlines()]

    def wrap(self, *args: str) -> int:
        options = ("--min-retry-age", "0", "--github-api-url", self.url)
        return wrap(self.db, str(self.gh), *args, options=options)


@pytest.fixture()
def hub(tmp_path: Path) -> Iterator[Hub]:
    fake = Hub(tmp_path)
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.mark.parametrize(
    "args",
    [
        ("pr", "create", "--dry-run", "-t", "T", "--body", "B"),
        ("issue", "create", "--web", "-t", "T"),
        ("issue", "-R", "o/r", "new", "-w"),
    ],
)
def test_gh_preview_is_not_recorded(
    hub: Hub, args: tuple[str, ...], capfd: pytest.CaptureFixture[str]
) -> None:
    assert hub.wrap(*args) == 0
    assert "not recorded" in capfd.readouterr().err
    assert rows(hub.db) == []


def test_gh_flag_value_is_not_mistaken_for_dry_run(hub: Hub) -> None:
    assert hub.wrap("issue", "create", "-R", "o/r", "-t", "x", "--body", "--dry") == 0
    assert len(rows(hub.db)) == 1


def test_pr_comment_is_not_repeated_after_a_local_commit(
    hub: Hub, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo.work)
    command = ("pr", "comment", "-R", "o/r", "--body", "LGTM")
    hub.drop_reply.touch()
    assert hub.wrap(*command) == 1
    hub.drop_reply.unlink()
    repo.commit("unrelated")
    assert hub.wrap(*command) == 0
    assert len(hub.landed()) == 1


def test_same_comment_after_a_new_commit_is_sent(
    hub: Hub, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo.work)
    command = ("pr", "comment", "-R", "o/r", "--body", "/retest")
    assert hub.wrap(*command) == 0
    repo.commit("fix")
    assert hub.wrap(*command) == 0
    assert hub.wrap(*command) == 0, "without a new commit it is a repeat"
    assert len(hub.landed()) == 2


def test_pr_comment_stays_answered_after_it_was_reconciled(
    hub: Hub, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo.work)
    command = ("pr", "comment", "-R", "o/r", "--body", "/retest")
    hub.drop_reply.touch()
    assert hub.wrap(*command) == 1
    hub.drop_reply.unlink()
    repo.commit("fix")
    for _ in range(3):
        assert hub.wrap(*command) == 0
    assert len(hub.landed()) == 1


def test_editing_the_last_comment_back_is_sent(hub: Hub) -> None:
    for body in ("A", "B", "A"):
        command = ("issue", "comment", "7", "-R", "o/r", "--edit-last", "--body", body)
        assert hub.wrap(*command) == 0
    assert [item["body"] for item in hub.landed()] == ["A", "B", "A"]


@pytest.mark.parametrize(
    "words",
    [
        ("issue", "new", "-R", "o/r"),
        ("issue", "-R", "o/r", "create"),
        ("issue", "--repo=o/r", "new"),
    ],
)
def test_gh_spellings_of_create_are_recovered(hub: Hub, words: tuple[str, ...]) -> None:
    command = (*words, "--title", "T", "--body", "B")
    hub.drop_reply.touch()
    assert hub.wrap(*command) == 1
    hub.drop_reply.unlink()
    assert hub.wrap(*command) == 0
    assert len(hub.landed()) == 1
    assert rows(hub.db)[0].target == "o/r"


def test_printed_reconcile_asks_the_same_github_api(
    hub: Hub, capfd: pytest.CaptureFixture[str]
) -> None:
    hub.drop_reply.touch()
    assert hub.wrap("issue", "create", "-R", "o/r", "--title", "T", "--body", "B") == 1
    (reconcile,) = printed_commands(capfd.readouterr().err, "reconcile")
    assert main(reconcile[1:]) == 0
    assert rows(hub.db)[0].status == ActionStatus.RECONCILED


def test_issue_that_a_slow_server_creates_late_is_not_posted_twice(
    hub: Hub, capsys: pytest.CaptureFixture[str]
) -> None:
    """GitHub may take 10 seconds, so 12 seconds after a lost reply "not found" is no proof."""
    command = (str(hub.gh), "issue", "create", "-R", "o/r", "-t", "T", "--body", "B")
    api = ("--github-api-url", hub.url)
    hub.drop_reply.touch()
    assert wrap(hub.db, *command, options=api) == 1
    hub.drop_reply.unlink()
    landed = hub.items.read_text("utf-8")
    hub.items.write_text("", encoding="utf-8")  # the server has not finished yet

    make_older(hub.db, seconds=12)
    capsys.readouterr()
    assert main(["reconcile", "--db", str(hub.db), "--all", *api]) == 1
    assert "try again in" in capsys.readouterr().out
    assert wrap(hub.db, *command, options=api) == EXIT_OUTCOME_UNKNOWN

    hub.items.write_text(landed, encoding="utf-8")
    assert wrap(hub.db, *command, options=api) == 0
    assert len(hub.landed()) == 1


def test_issue_that_never_arrived_is_posted_after_the_wait(hub: Hub) -> None:
    command = (str(hub.gh), "issue", "create", "-R", "o/r", "-t", "T", "--body", "B")
    api = ("--github-api-url", hub.url)
    hub.drop_reply.touch()
    assert wrap(hub.db, *command, options=api) == 1
    hub.drop_reply.unlink()
    hub.items.write_text("", encoding="utf-8")
    make_older(hub.db, seconds=31)
    assert wrap(hub.db, *command, options=api) == 0
    assert len(hub.landed()) == 1


def test_reconcile_against_another_api_proves_nothing(hub: Hub, web: Web) -> None:
    hub.drop_reply.touch()
    assert hub.wrap("issue", "create", "-R", "o/r", "--title", "T", "--body", "B") == 1
    make_older(hub.db)
    web.body = b"[]"
    assert main(["reconcile", "--db", str(hub.db), "--all", "--github-api-url", web.url]) == 1
    assert rows(hub.db)[0].status == ActionStatus.UNKNOWN


def test_wrap_without_action_id_warns_that_repeats_are_not_blocked(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "journal.db"
    # Running a non-git/gh command without --action-id still runs both times,
    # and prints one stderr line explaining repeats are not blocked without --action-id.
    assert wrap(db, "echo", "charged") == 0
    first = capfd.readouterr()
    assert first.out.strip() == "charged"
    assert "--action-id" in first.err
    assert "not blocked" in first.err
    assert "--random-action-id" in first.err

    assert wrap(db, "echo", "charged") == 0
    second = capfd.readouterr()
    assert second.out.strip() == "charged"
    assert "--action-id" in second.err

    # Passing --action-id or --random-action-id stays quiet about the missing flag.
    assert wrap(db, "echo", "once", options=("--action-id", "demo")) == 0
    assert "--action-id" not in capfd.readouterr().err

    assert wrap(db, "echo", "explicit-rand", options=("--random-action-id",)) == 0
    assert "--action-id" not in capfd.readouterr().err


def test_timed_out_unreconcilable_command_does_not_advise_waiting_for_cooldown(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "journal.db"
    assert wrap(db, "sleep", "2", options=("--action-id", "demo", "--timeout", "0.2")) == 124
    capfd.readouterr()

    assert (
        wrap(db, "sleep", "2", options=("--action-id", "demo", "--timeout", "0.2"))
        == EXIT_OUTCOME_UNKNOWN
    )
    err = capfd.readouterr().err
    assert "No reconciler covers this command" in err
    assert "cooldown" not in err
    assert "wait for" not in err


def test_wrap_skips_missing_action_id_notice_for_read_only_commands(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "journal.db"
    # Fake git/gh scripts so the test does not depend on external network or repo state.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("git", "gh", "fd"):
        script = bin_dir / name
        script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        script.chmod(0o755)

    for argv in (
        (str(bin_dir / "git"), "status"),
        (str(bin_dir / "git"), "-C", str(tmp_path), "diff"),
        (str(bin_dir / "git"), "log", "-n", "1"),
        (str(bin_dir / "gh"), "issue", "list"),
        (str(bin_dir / "gh"), "-R", "o/r", "issue", "list"),
        (str(bin_dir / "gh"), "pr", "view", "1"),
        (str(bin_dir / "gh"), "search", "issues", "bug"),
        ("ls", str(tmp_path)),
    ):
        assert wrap(db, *argv) == 0
        captured = capfd.readouterr()
        assert "--action-id" not in captured.err, f"unexpected notice for {argv!r}: {captured.err}"

    # Mutating commands and wrappers that can execute another command (env, fd) still warn.
    for argv in (
        (str(bin_dir / "gh"), "pr", "merge", "1"),
        (str(bin_dir / "gh"), "issue", "close", "1", "--comment", "list"),
        ("env", "STAGE=prod", "echo", "deploy"),
        (str(bin_dir / "fd"), "-x", "echo"),
    ):
        assert wrap(db, *argv) == 0
        assert "--action-id" in capfd.readouterr().err, f"expected notice for {argv!r}"
