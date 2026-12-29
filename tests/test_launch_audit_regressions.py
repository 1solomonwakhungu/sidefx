"""Regression tests for the public-launch audit and Opus R1 fixes."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from sidefx import __version__
from sidefx._redact import redact_remote_for_display, redact_secrets_in_text, redact_url_for_display
from sidefx.cli import main as cli_main
from sidefx.journal import ActionStatus, Journal, JournalError
from sidefx.mcp_proxy import (
    ERR_OUTCOME_UNKNOWN,
    JSONRPC_INVALID_REQUEST,
    MAX_MESSAGE_BYTES,
    MCPProxy,
    _is_ambiguous_error_text,
)
from sidefx.reconcilers.git_push import (
    GitPushReconciler,
    _ls_remote_ref,
    _redact_urls_in_git_text,
    inspect_git_push,
)
from sidefx.reconcilers.github import GitHubReconciler
from sidefx.session import _create_session_file_excl, ensure_persisted_session
from sidefx.wrapper import _inspect_curl_command, _redact_secrets_in_text, wrap_command


def _init_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


def test_bin_sidefx_launcher_matches_version_and_runs() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    launcher = repo_root / "bin" / "sidefx"
    text = launcher.read_text(encoding="utf-8")
    assert f"@v{__version__}" in text
    assert "@v0.1.0" not in text

    proc = subprocess.run(
        [str(launcher), "--version"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10.0,
    )
    assert proc.returncode == 0
    assert f"sidefx {__version__}" in proc.stdout


def test_git_push_redacts_secrets_in_custom_refspec_mismatch_and_ls_remote_stderr(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path)
    secret = "ghp_SUPERSECRETTOKEN1234567890"
    remote_url = f"https://x-access-token:{secret}@127.0.0.1:1/acme/missing.git"

    # 1. Custom remote.<url>.push path must redact remote & reason
    subprocess.run(
        ["git", "config", f"remote.{remote_url}.push", "refs/heads/*:refs/heads/*"],
        cwd=repo,
        check=True,
    )
    spec_custom = inspect_git_push(["git", "push", remote_url], cwd=repo, probe_remote=False)
    assert spec_custom is not None
    assert spec_custom.reconcilable is False
    assert secret not in (spec_custom.remote or "")
    assert secret not in (spec_custom.reason or "")

    # 2. push.default=simple upstream mismatch must redact remote
    subprocess.run(
        ["git", "config", "--unset-all", f"remote.{remote_url}.push"],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "config", "branch.main.remote", remote_url], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "branch.main.merge", "refs/heads/other"],
        cwd=repo,
        check=True,
    )
    spec_mismatch = inspect_git_push(["git", "push", remote_url], cwd=repo, probe_remote=False)
    assert spec_mismatch is not None
    assert spec_mismatch.reconcilable is False
    assert secret not in (spec_mismatch.remote or "")

    # 3. _ls_remote_ref failure stderr must redact inline credentials
    ok, sha, err = _ls_remote_ref(remote_url, "refs/heads/main", cwd=repo, timeout_seconds=5.0)
    assert ok is False
    assert sha is None
    assert err is not None
    assert secret not in err


@pytest.mark.parametrize(
    ("raw_url", "forbidden_secret"),
    [
        ("https://u:SUPERSECRET1@h:abc/", "SUPERSECRET1"),
        ("https://u:SUPERSECRET2@h:99999/", "SUPERSECRET2"),
        ("http://[::1/x", None),
        ("https://u:pa'ssSECRET3@example.com/repo.git", "pa'ssSECRET3"),
    ],
)
def test_h1_malformed_urls_never_crash_wrap_or_git_push_redaction(
    tmp_path: Path, raw_url: str, forbidden_secret: str | None
) -> None:
    # Direct redaction helpers never raise
    redacted_url = redact_url_for_display(raw_url)
    redacted_remote = redact_remote_for_display(raw_url)
    redacted_git_text = _redact_urls_in_git_text(f"fatal: repository '{raw_url}' not found")
    if forbidden_secret is not None:
        assert forbidden_secret not in redacted_url
        assert forbidden_secret not in redacted_remote
        assert forbidden_secret not in redacted_git_text

    # Wrapped command exiting 7 with malformed URL in stderr MUST NOT crash or stay pending
    db_path = tmp_path / ".sidefx" / "journal.db"
    stderr_line = f"curl: (7) Failed to connect to '{raw_url}'"
    script = f"import sys; sys.stderr.write({stderr_line!r} + '\\n'); sys.exit(7)"
    with Journal(db_path) as journal:
        res = wrap_command(
            [sys.executable, "-c", script],
            journal=journal,
            action_id="malformed-url-1",
        )
    assert res.exit_code == 7
    assert res.status == ActionStatus.FAILED
    with Journal.open_readonly(db_path) as journal:
        rec = journal.get_action("agent", res.target, "malformed-url-1")
        assert rec is not None
        assert rec.status == ActionStatus.FAILED
        assert rec.error is not None
        if forbidden_secret is not None:
            assert forbidden_secret not in rec.error

    # git_push inspection with malformed URL remote never crashes
    repo = _init_git_repo(tmp_path)
    spec = inspect_git_push(["git", "push", raw_url, "main"], cwd=repo, probe_remote=False)
    assert spec is not None
    if forbidden_secret is not None:
        assert forbidden_secret not in (spec.remote or "")
        assert forbidden_secret not in str(spec.to_meta())


def test_h1_wrap_fallback_when_redaction_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sidefx.wrapper as wrapper_mod

    def _boom(_text: str) -> str:
        raise RuntimeError("unexpected redactor failure")

    monkeypatch.setattr(wrapper_mod, "_redact_secrets_in_text", _boom)
    db_path = tmp_path / ".sidefx" / "journal.db"
    script = "import sys; sys.stderr.write('secret boom\\n'); sys.exit(7)"
    with Journal(db_path) as journal:
        res = wrap_command(
            [sys.executable, "-c", script],
            journal=journal,
            action_id="redactor-crash-1",
        )
    assert res.exit_code == 7
    assert res.status == ActionStatus.FAILED
    with Journal.open_readonly(db_path) as journal:
        rec = journal.get_action("agent", res.target, "redactor-crash-1")
        assert rec is not None
        assert rec.status == ActionStatus.FAILED
        assert rec.error == "exit 7: <redacted>"


def test_m1_expanded_secret_redaction_patterns() -> None:
    samples = [
        ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc.def", "eyJhbGciOiJIUzI1NiJ9"),
        ("Authorization: Basic dXNlcjpwYXNzMTIzNDU2", "dXNlcjpwYXNzMTIzNDU2"),
        ("Authorization: token ghp_AbCdEfGhIjKlMnOpQrStUv", "ghp_AbCdEfGhIjKlMnOpQrStUv"),
        ("header TOKEN abcdef1234567890 failed", "abcdef1234567890"),
        ("leaked ghp_1234567890abcdef in log", "ghp_1234567890abcdef"),
        ("leaked github_pat_11ABCDEF0123456789 in log", "github_pat_11ABCDEF0123456789"),
        ("slack xoxb-123456789012-abcdef failed", "xoxb-123456789012-abcdef"),
        ("openai sk-proj-AbCdEf1234567890 rejected", "sk-proj-AbCdEf1234567890"),
        ("stripe sk_live_AbCdEf1234567890 rejected", "sk_live_AbCdEf1234567890"),
        ("aws AKIAIOSFODNN7EXAMPLE denied", "AKIAIOSFODNN7EXAMPLE"),
        ("webhook whsec_AbCdEf1234567890 invalid", "whsec_AbCdEf1234567890"),
        ("env API_TOKEN=super_secret_val_99 failed", "super_secret_val_99"),
        ("env DB_PASSWORD=my_db_pass_42 failed", "my_db_pass_42"),
        ("env AWS_SECRET_ACCESS_KEY=xyzSecretKey123 failed", "xyzSecretKey123"),
        ("ftp://alice:ftpSecret99@files.example.com/out.csv", "ftpSecret99"),
        ("postgres://admin:pgSecret99@db.internal:5432/prod?sslmode=require", "pgSecret99"),
    ]
    for raw, secret in samples:
        redacted = redact_secrets_in_text(raw)
        assert secret not in redacted, f"secret {secret!r} leaked in {redacted!r}"
    # Verify non-HTTP schemes preserve host/path after stripping credentials & query
    assert (
        redact_secrets_in_text("postgres://admin:pgSecret99@db.internal:5432/prod?sslmode=require")
        == "postgres://db.internal:5432/prod"
    )
    assert "API_TOKEN=<redacted>" in redact_secrets_in_text("env API_TOKEN=super_secret_val_99")


def test_m2_mcp_proxy_redacts_secrets_in_upstream_errors_and_stored_snippets(
    tmp_path: Path,
) -> None:
    server_script = tmp_path / "secret_mcp.py"
    server_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    if not line.strip(): continue\n"
        "    m = json.loads(line)\n"
        "    if m.get('method') != 'tools/call': continue\n"
        "    name = m['params']['name']\n"
        "    if name == 'create_ambig':\n"
        "        msg = (\n"
        "            'request to https://api.example.com/v1?access_token=SECRET '\n"
        "            'failed, reason: ECONNRESET'\n"
        "        )\n"
        "        err = {'code': -32000, 'message': msg}\n"
        "        resp = {'jsonrpc': '2.0', 'id': m['id'], 'error': err}\n"
        "    elif name == 'create_fail':\n"
        "        txt = 'auth failed with ghp_SUPERSECRET987654321'\n"
        "        resp = {\n"
        "            'jsonrpc': '2.0', 'id': m['id'],\n"
        "            'result': {'isError': True, 'content': [{'type': 'text', 'text': txt}]},\n"
        "        }\n"
        "    else:\n"
        "        txt = 'created https://api.example.com/items/1?token=TOPSECRET999'\n"
        "        resp = {\n"
        "            'jsonrpc': '2.0', 'id': m['id'],\n"
        "            'result': {'isError': False, 'content': [{'type': 'text', 'text': txt}]},\n"
        "        }\n"
        "    sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    client_in = io.BytesIO(
        (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": "u1",
                    "method": "tools/call",
                    "params": {"name": "create_ambig", "arguments": {"_sidefx_action_id": "m2-u1"}},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": "f1",
                    "method": "tools/call",
                    "params": {"name": "create_fail", "arguments": {"_sidefx_action_id": "m2-f1"}},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": "ok1",
                    "method": "tools/call",
                    "params": {"name": "create_ok", "arguments": {"_sidefx_action_id": "m2-ok1"}},
                }
            )
            + "\n"
        ).encode("utf-8")
    )
    client_out = io.BytesIO()
    db_path = tmp_path / ".sidefx" / "journal.db"
    with Journal(db_path) as journal:
        proxy = MCPProxy(
            [sys.executable, str(server_script)],
            journal=journal,
            target="mcp:secret-test",
            client_in=client_in,
            client_out=client_out,
            err_stream=io.BytesIO(),
        )
        assert proxy.run() == 0

    responses = [json.loads(line) for line in client_out.getvalue().decode("utf-8").splitlines()]
    u1_resp = next(r for r in responses if r["id"] == "u1")
    assert u1_resp["error"]["code"] == ERR_OUTCOME_UNKNOWN
    assert "SECRET" not in u1_resp["error"]["message"]
    assert "SECRET" not in u1_resp["error"]["data"]["detail"]
    assert "https://api.example.com/v1" in u1_resp["error"]["data"]["detail"]

    with Journal.open_readonly(db_path) as journal:
        rec_u1 = journal.get_action("agent", "mcp:secret-test", "m2-u1")
        assert rec_u1 is not None and rec_u1.status == ActionStatus.UNKNOWN
        assert rec_u1.error is not None and "SECRET" not in rec_u1.error

        rec_f1 = journal.get_action("agent", "mcp:secret-test", "m2-f1")
        assert rec_f1 is not None and rec_f1.status == ActionStatus.FAILED
        assert rec_f1.error is not None and "ghp_SUPERSECRET987654321" not in rec_f1.error

        rec_ok1 = journal.get_action("agent", "mcp:secret-test", "m2-ok1")
        assert rec_ok1 is not None and rec_ok1.status == ActionStatus.CONFIRMED
        assert "TOPSECRET999" not in (rec_ok1.result_ref or "")
        assert "TOPSECRET999" not in (rec_ok1.summary or "")


def test_l1_mcp_proxy_drops_and_logs_upstream_responses_with_invalid_id(tmp_path: Path) -> None:
    server_script = tmp_path / "bad_id_upstream.py"
    server_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    if not line.strip(): continue\n"
        "    m = json.loads(line)\n"
        "    for bad_id in (True, [1, 2], {'k': 'v'}):\n"
        "        bad = {'jsonrpc': '2.0', 'id': bad_id, 'result': {}}\n"
        "        sys.stdout.write(json.dumps(bad) + '\\n')\n"
        "    ok = {'jsonrpc': '2.0', 'id': m['id'], 'result': {'ok': True}}\n"
        "    sys.stdout.write(json.dumps(ok) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    client_in = io.BytesIO(b'{"jsonrpc":"2.0","id":"valid-1","method":"tools/list"}\n')
    client_out = io.BytesIO()
    err_buf = io.BytesIO()
    with Journal(tmp_path / "journal.db") as journal:
        proxy = MCPProxy(
            [sys.executable, str(server_script)],
            journal=journal,
            client_in=client_in,
            client_out=client_out,
            err_stream=err_buf,
        )
        assert proxy.run() == 0

    responses = [json.loads(line) for line in client_out.getvalue().decode("utf-8").splitlines()]
    assert responses == [{"jsonrpc": "2.0", "id": "valid-1", "result": {"ok": True}}]
    err_text = err_buf.getvalue().decode("utf-8")
    assert err_text.count("dropped upstream response with invalid JSON-RPC id=") == 3


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink & permissions check")
def test_l2_l3_journal_rejects_symlink_and_tightens_preexisting_dot_sidefx_dir(
    tmp_path: Path,
) -> None:
    # L2: Journal must raise JournalError if db_path is a symlink (before chmod or connect)
    real_target = tmp_path / "victim.txt"
    real_target.write_text("do not touch\n", encoding="utf-8")
    os.chmod(real_target, 0o644)
    symlink_db = tmp_path / "link.db"
    symlink_db.symlink_to(real_target)
    with pytest.raises(JournalError, match="symlink"):
        Journal(symlink_db)
    assert stat.S_IMODE(real_target.stat().st_mode) == 0o644
    assert real_target.read_text(encoding="utf-8") == "do not touch\n"

    # L3: Pre-existing user-owned .sidefx/ directory with 0755 is tightened to 0700
    pre_dir = tmp_path / ".sidefx"
    pre_dir.mkdir(mode=0o755)
    os.chmod(pre_dir, 0o755)
    assert stat.S_IMODE(pre_dir.stat().st_mode) == 0o755
    with Journal(pre_dir / "journal.db"):
        pass
    assert stat.S_IMODE(pre_dir.stat().st_mode) == 0o700


def test_wrapper_redacts_secrets_in_stderr_and_supports_curl_url_flag(tmp_path: Path) -> None:
    secret_tok = "ghp_AbCdEfGhIjKlMnOpQrStUvWx123456"
    webhook_tok = "AbCdEfGhIjKlMnOpQrStUvWx1234"
    bearer_tok = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig"

    line = (
        f"POST https://user:{secret_tok}@hooks.example.test/services/T1/B1/{webhook_tok}?key=1 "
        f"failed with Authorization: Bearer {bearer_tok}"
    )
    redacted = _redact_secrets_in_text(line)
    assert secret_tok not in redacted
    assert webhook_tok not in redacted
    assert bearer_tok not in redacted
    assert "Bearer <redacted>" in redacted
    assert "https://hooks.example.test/services/T1/B1/<redacted:" in redacted

    # Persisted journal error must also be redacted
    db_path = tmp_path / ".sidefx" / "journal.db"
    script = f"import sys; sys.stderr.write({line!r} + '\\n'); sys.exit(22)"
    with Journal(db_path) as journal:
        res = wrap_command(
            [sys.executable, "-c", script],
            journal=journal,
            action_id="redact-stderr-1",
        )
    assert res.exit_code == 22
    with Journal.open_readonly(db_path) as journal:
        rec = journal.get_action("agent", res.target, "redact-stderr-1")
        assert rec is not None and rec.error is not None
        assert secret_tok not in rec.error
        assert webhook_tok not in rec.error
        assert bearer_tok not in rec.error

    # curl --url=<url> detects GitHub REST POST and injects marker
    url, meta, exec_argv, is_gh = _inspect_curl_command(
        [
            "curl",
            "-X",
            "POST",
            "--url=https://api.github.com/repos/acme/app/issues",
            "-d",
            '{"title":"Bug","body":"Details"}',
        ],
        marker="abc123marker",
        configured_github_api_url="https://api.github.com",
    )
    assert url == "https://api.github.com/repos/acme/app/issues"
    assert is_gh is True
    assert meta["repo"] == "acme/app"
    assert meta["marker_injected"] is True
    assert "<!-- sidefx:id=abc123marker -->" in exec_argv[-1]


def test_wrap_cli_inserts_newline_before_diag_when_child_stderr_has_no_newline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "journal.db"
    script = "import sys; sys.stderr.write('partial err'); sys.exit(124)"
    rc = cli_main(
        [
            "wrap",
            "--db",
            str(db_path),
            "--action-id",
            "nl-test-1",
            "--",
            sys.executable,
            "-c",
            script,
        ]
    )
    assert rc == 124
    err = capsys.readouterr().err
    assert "partial err\nOUTCOME UNKNOWN" in err


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions check")
def test_journal_wal_shm_and_session_excl_permissions(tmp_path: Path) -> None:
    db_path = tmp_path / ".sidefx" / "journal.db"
    with Journal(db_path) as journal:
        journal.begin_action(
            action_id="perm-1",
            session_id="s1",
            actor="agent",
            surface="cli",
            tool_name="deploy",
            target="prod",
            payload={"v": 1},
        )
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{db_path}{suffix}")
            if p.exists():
                assert stat.S_IMODE(p.stat().st_mode) == 0o600

    sess_dir = tmp_path / ".sidefx-excl"
    sess_dir.mkdir(mode=0o700)
    sess_file = sess_dir / "current-session"
    assert _create_session_file_excl(sess_file, "sess-test123") is True
    assert stat.S_IMODE(sess_file.stat().st_mode) == 0o600

    # ensure_persisted_session also keeps directory 0700 and file 0600
    db_path2 = tmp_path / ".sidefx-sess2" / "journal.db"
    ensure_persisted_session(db_path2)
    assert stat.S_IMODE(db_path2.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE((db_path2.parent / "current-session").stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions check")
def test_init_force_preserves_non_restrictive_config_permissions(tmp_path: Path) -> None:
    cfg_path = tmp_path / ".sidefx.json"
    assert cli_main(["init", "--path", str(cfg_path)]) == 0
    initial_mode = stat.S_IMODE(cfg_path.stat().st_mode)
    assert cli_main(["init", "--path", str(cfg_path), "--force"]) == 0
    assert stat.S_IMODE(cfg_path.stat().st_mode) == initial_mode


def test_finite_timeout_validation_across_cli_and_apis(tmp_path: Path) -> None:
    db_path = tmp_path / "journal.db"
    with Journal(db_path) as journal:
        for bad in (float("inf"), float("-inf"), float("nan"), 100_000.0):
            with pytest.raises(ValueError):
                wrap_command(["echo", "hi"], journal=journal, timeout_seconds=bad)
        for bad_age in (float("inf"), float("nan"), -1.0):
            with pytest.raises(ValueError):
                wrap_command(["echo", "hi"], journal=journal, min_retry_age_seconds=bad_age)

    for bad in (float("inf"), float("nan"), 100_000.0):
        with pytest.raises(ValueError):
            GitPushReconciler(timeout_seconds=bad)
        with pytest.raises(ValueError):
            GitHubReconciler(timeout_seconds=bad)

    for bad_argv in (
        ["wrap", "--timeout", "inf", "--", "echo", "hi"],
        ["wrap", "--min-retry-age", "inf", "--", "echo", "hi"],
        ["reconcile", "--timeout", "inf"],
        ["reconcile", "--stale-pending-after", "inf"],
    ):
        with pytest.raises(SystemExit) as exc_info:
            cli_main(bad_argv)
        assert exc_info.value.code == 2


def test_mcp_proxy_rejects_unhashable_and_bool_jsonrpc_ids(tmp_path: Path) -> None:
    server_script = tmp_path / "echo_mcp.py"
    server_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    if not line.strip(): continue\n"
        "    m = json.loads(line)\n"
        "    if 'id' in m:\n"
        "        resp = {'jsonrpc': '2.0', 'id': m['id'], 'result': {'ok': True}}\n"
        "        sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "        sys.stdout.flush()\n",
        encoding="utf-8",
    )
    client_in = io.BytesIO(
        b'{"jsonrpc":"2.0","id":[1,2],"method":"tools/list"}\n'
        b'{"jsonrpc":"2.0","id":{"a":1},"method":"initialize","params":{}}\n'
        b'{"jsonrpc":"2.0","id":true,"method":"tools/list"}\n'
        b'{"jsonrpc":"2.0","id":"ok-1","method":"tools/list"}\n'
    )
    client_out = io.BytesIO()
    err_buf = io.BytesIO()
    with Journal(tmp_path / "journal.db") as journal:
        proxy = MCPProxy(
            [sys.executable, str(server_script)],
            journal=journal,
            client_in=client_in,
            client_out=client_out,
            err_stream=err_buf,
        )
        assert proxy.run() == 0

    responses = [json.loads(line) for line in client_out.getvalue().decode("utf-8").splitlines()]
    assert len(responses) == 4
    for bad_resp in responses[:3]:
        assert bad_resp["id"] is None
        assert bad_resp["error"]["code"] == JSONRPC_INVALID_REQUEST
    assert responses[3]["id"] == "ok-1"
    assert responses[3]["result"] == {"ok": True}


def test_mcp_proxy_frame_limit_exact_boundary_and_outcome_unknown_data_sanitization(
    tmp_path: Path,
) -> None:
    with Journal(tmp_path / "journal.db") as journal:
        client_out = io.BytesIO()
        proxy = MCPProxy(
            [sys.executable, "-c", "pass"],
            journal=journal,
            client_in=io.BytesIO(),
            client_out=client_out,
        )

        # Frame of length MAX_MESSAGE_BYTES + 1 ending with '\n' MUST overflow
        oversized = (b"a" * MAX_MESSAGE_BYTES) + b"\n"
        assert len(oversized) == MAX_MESSAGE_BYTES + 1
        line, overflowed = proxy._read_framed_line(io.BytesIO(oversized + b'{"ok":true}\n'))
        assert overflowed is True
        assert line == b""

        # OUTCOME UNKNOWN error.data["detail"] must be sanitized just like error.message
        noisy = "timeout \x1b[31mred\x1b[0m \u202ereversed\nfake" + ("z" * 400)
        proxy._send_outcome_unknown(
            has_client_id=True,
            client_id="req-1",
            action_id="act-1",
            marker="m-1",
            tool_name="create_ticket",
            status=ActionStatus.UNKNOWN,
            detail=noisy,
        )
        resp = json.loads(client_out.getvalue().decode("utf-8").strip())
        assert resp["error"]["code"] == ERR_OUTCOME_UNKNOWN
        data_detail = resp["error"]["data"]["detail"]
        assert "\x1b" not in data_detail
        assert "\u202e" not in data_detail
        assert "\n" not in data_detail
        assert len(data_detail) <= 300


def test_mcp_proxy_ambiguous_error_text_recognizes_http_5xx_variants() -> None:
    for msg in (
        "HTTP Error 502: Bad Gateway",
        "HTTP 503",
        "Request failed with status code 504",
        "503 Service Temporarily Unavailable",
        "Connection closed by remote host",
        "Connection aborted while reading response",
    ):
        assert _is_ambiguous_error_text(msg) is True, f"expected ambiguous: {msg!r}"

    for msg in (
        "validation error: issue #502 not found",
        "400 Bad Request: missing title",
        "403 Forbidden: insufficient scope",
    ):
        assert _is_ambiguous_error_text(msg) is False, f"expected non-ambiguous: {msg!r}"


def test_python_sdk_tool_errors_are_ambiguous_except_pre_execution() -> None:
    # Python MCP SDK 1.x sends the exception text ("Error executing tool <name>: <msg>") for
    # crashes and deliberate failures alike, so both must block blind retries.
    for msg in (
        "Error executing tool create_refund",
        "Error executing tool create_refund\n",
        "Error executing tool create_refund: ",
        "Error executing tool create_refund:",
        "Error executing tool create_refund: billing did not reply in time",
        "Error executing tool create_refund: amount must be positive",
        "Error executing tool outer: Error executing tool inner:",
        "Error executing tool outer: Error executing tool inner",
        "Error executing tool outer: Error executing tool inner: card declined",
        "Error executing tool outer: Error executing tool inner: 1 validation error for "
        "innerArguments\namount\n  Field required",
        "Error executing tool billing:create_refund",
        "Error executing tool billing:create_refund: ",
        "Error executing tool billing:create_refund: amount must be positive",
        "Error executing tool create_refund: Error reading resource file:///rates.json",
        "Error executing tool create_refund: Error reading resource file:///rates.json: bad rate",
        "Error executing tool create_refund: Error creating resource from template rates://eu",
        "Error executing tool update_item: Error creating resource from template: "
        "Error creating resource from template: ",
        "Error executing tool create_refund: Unknown resource: file:///rates.json",
        "Error executing tool create_refund: 1 validation error for PaymentArguments\n"
        "amount\n  Field required",
        "Error executing tool billing:create-refund: 2 validation errors for "
        "create_refund_fnArguments\norder_id\n  Field required",
    ):
        assert _is_ambiguous_error_text(msg) is True, f"expected ambiguous: {msg!r}"

    # Pre-execution rejections and non-SDK sentences never reached the tool body.
    for msg in (
        "Unknown tool: no_such_tool",
        "Unknown tool: set_timeout",
        "Input validation error: 'amount' is a required property",
        "Input validation error: 'timeout' is a required property",
        "Validation failed. Error executing tool create_refund",
        "Error executing tool because arguments were invalid",
    ):
        assert _is_ambiguous_error_text(msg) is False, f"expected non-ambiguous: {msg!r}"


def test_python_sdk_output_validation_error_is_ambiguous() -> None:
    details = "\nresult\n  Input should be a valid integer [type=int_parsing]"
    for model in ("create_refundOutput", "create_refundDictOutput", "Refund"):
        msg = f"Error executing tool create_refund: 1 validation error for {model}{details}"
        assert _is_ambiguous_error_text(msg) is True, f"expected ambiguous: {msg!r}"

    # Rejected arguments never reach the tool, so nothing was written.
    for count in ("1 validation error", "2 validation errors"):
        msg = f"Error executing tool create_refund: {count} for create_refundArguments{details}"
        assert _is_ambiguous_error_text(msg) is False, f"expected non-ambiguous: {msg!r}"

    # Parameters named "timeout" still fail before the tool runs.
    assert (
        _is_ambiguous_error_text(
            "Error executing tool create_job: 1 validation error for create_jobArguments\n"
            "timeout\n  Field required [type=missing]"
        )
        is False
    )


@pytest.mark.parametrize(
    "error_text",
    [
        "Error executing tool create_refund",
        "Error executing tool create_refund: billing did not reply in time",
        "Error executing tool billing:create_refund",
        "Error executing tool create_refund: Error reading resource file:///rates.json",
        "Error executing tool update_item: Error creating resource from template: "
        "Error creating resource from template: ",
        "Error executing tool create_refund: 1 validation error for create_refundOutput\nresult",
        "Error executing tool create_refund: 1 validation error for PaymentArguments\namount",
    ],
)
def test_mcp_proxy_does_not_resend_after_sdk_tool_crash(tmp_path: Path, error_text: str) -> None:
    writes = tmp_path / "writes.txt"
    server_script = tmp_path / "crashing_upstream.py"
    server_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    if not line.strip(): continue\n"
        "    m = json.loads(line)\n"
        "    if m.get('method') != 'tools/call': continue\n"
        f"    with open({str(writes)!r}, 'a') as f: f.write('refund\\n')\n"
        f"    txt = {error_text!r}\n"
        "    result = {'isError': True, 'content': [{'type': 'text', 'text': txt}]}\n"
        "    resp = {'jsonrpc': '2.0', 'id': m['id'], 'result': result}\n"
        "    sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    db_path = tmp_path / ".sidefx" / "journal.db"
    for request_id in ("first", "retry"):
        request = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": "create_refund", "arguments": {"order_id": "order_1"}},
        }
        client_out = io.BytesIO()
        with Journal(db_path) as journal:
            proxy = MCPProxy(
                [sys.executable, str(server_script)],
                journal=journal,
                target="mcp:shop",
                session_id="same-session",
                deterministic_ids=True,
                client_in=io.BytesIO((json.dumps(request) + "\n").encode("utf-8")),
                client_out=client_out,
                err_stream=io.BytesIO(),
            )
            assert proxy.run() == 0
        response = json.loads(client_out.getvalue().decode("utf-8").splitlines()[-1])
        assert response["id"] == request_id
        assert response["error"]["code"] == ERR_OUTCOME_UNKNOWN

    assert writes.read_text(encoding="utf-8").splitlines() == ["refund"]


@pytest.mark.parametrize(
    "error_text",
    [
        "Unknown tool: no_such_tool",
        "Input validation error: 'amount' is a required property",
        "Error executing tool create_refund: 1 validation error for create_refundArguments\n"
        "amount\n  Field required [type=missing]",
    ],
)
def test_mcp_proxy_allows_retry_after_pre_execution_sdk_rejection(
    tmp_path: Path, error_text: str
) -> None:
    calls = tmp_path / "calls.txt"
    server_script = tmp_path / "rejecting_upstream.py"
    server_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    if not line.strip(): continue\n"
        "    m = json.loads(line)\n"
        "    if m.get('method') != 'tools/call': continue\n"
        f"    with open({str(calls)!r}, 'a') as f: f.write('call\\n')\n"
        f"    txt = {error_text!r}\n"
        "    result = {'isError': True, 'content': [{'type': 'text', 'text': txt}]}\n"
        "    resp = {'jsonrpc': '2.0', 'id': m['id'], 'result': result}\n"
        "    sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    db_path = tmp_path / ".sidefx" / "journal.db"
    for request_id in ("first", "retry"):
        request = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": "create_refund", "arguments": {"order_id": "order_1"}},
        }
        client_out = io.BytesIO()
        with Journal(db_path) as journal:
            proxy = MCPProxy(
                [sys.executable, str(server_script)],
                journal=journal,
                target="mcp:shop",
                session_id="same-session",
                deterministic_ids=True,
                client_in=io.BytesIO((json.dumps(request) + "\n").encode("utf-8")),
                client_out=client_out,
                err_stream=io.BytesIO(),
            )
            assert proxy.run() == 0
        response = json.loads(client_out.getvalue().decode("utf-8").splitlines()[-1])
        assert response["id"] == request_id
        assert response["result"]["isError"] is True

    assert calls.read_text(encoding="utf-8").splitlines() == ["call", "call"]


def test_mcp_proxy_renamed_tool_uses_input_schema_title_but_blocks_internal_arguments_model(
    tmp_path: Path,
) -> None:
    calls = tmp_path / "calls.txt"
    server_script = tmp_path / "renamed_upstream.py"
    server_script.write_text(
        "import json, sys\n"
        "TOOLS = [{\n"
        "    'name': 'billing:create-refund',\n"
        "    'inputSchema': {'type': 'object', 'title': 'do_refundArguments'},\n"
        "}]\n"
        "for line in sys.stdin:\n"
        "    if not line.strip(): continue\n"
        "    m = json.loads(line)\n"
        "    if m.get('method') == 'tools/list':\n"
        "        resp = {'jsonrpc': '2.0', 'id': m['id'], 'result': {'tools': TOOLS}}\n"
        "    elif m.get('method') == 'tools/call':\n"
        "        mode = m['params']['arguments'].get('mode')\n"
        f"        with open({str(calls)!r}, 'a') as f: f.write(str(mode) + '\\n')\n"
        "        if mode == 'bad_input':\n"
        "            txt = 'Error executing tool billing:create-refund: 1 validation error for '\n"
        "            txt += 'do_refundArguments\\namount\\n  Field required'\n"
        "        else:\n"
        "            txt = 'Error executing tool billing:create-refund: 1 validation error for '\n"
        "            txt += 'PaymentArguments\\namount\\n  Field required'\n"
        "        resp = {'jsonrpc': '2.0', 'id': m['id'], 'result': {\n"
        "            'isError': True, 'content': [{'type': 'text', 'text': txt}]}}\n"
        "    else:\n"
        "        continue\n"
        "    sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "billing:create-refund", "arguments": {"mode": "bad_input"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "billing:create-refund", "arguments": {"mode": "bad_input"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "billing:create-refund", "arguments": {"mode": "internal_model"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "billing:create-refund", "arguments": {"mode": "internal_model"}},
        },
    ]
    client_out = io.BytesIO()

    class _OneAtATime(io.RawIOBase):
        def __init__(self) -> None:
            self._sent = 0

        def readline(self, size: int | None = -1, /) -> bytes:
            import time

            deadline = time.monotonic() + 10
            while client_out.getvalue().count(b"\n") < self._sent:
                assert time.monotonic() < deadline, "no answer from proxy"
                time.sleep(0.002)
            if self._sent == len(requests):
                return b""
            self._sent += 1
            return json.dumps(requests[self._sent - 1]).encode("utf-8") + b"\n"

    db_path = tmp_path / ".sidefx" / "journal.db"
    with Journal(db_path) as journal:
        proxy = MCPProxy(
            [sys.executable, str(server_script)],
            journal=journal,
            target="mcp:shop",
            session_id="same-session",
            deterministic_ids=True,
            client_in=_OneAtATime(),  # type: ignore[arg-type]
            client_out=client_out,
            err_stream=io.BytesIO(),
        )
        assert proxy.run() == 0

    by_id = {
        r["id"]: r
        for r in (json.loads(line) for line in client_out.getvalue().decode("utf-8").splitlines())
    }
    assert by_id[2]["result"]["isError"] is True
    assert by_id[3]["result"]["isError"] is True
    assert by_id[4]["error"]["code"] == ERR_OUTCOME_UNKNOWN
    assert by_id[5]["error"]["code"] == ERR_OUTCOME_UNKNOWN
    assert calls.read_text(encoding="utf-8").splitlines() == [
        "bad_input",
        "bad_input",
        "internal_model",
    ]


def test_mcp_proxy_read_only_tool_sdk_error_is_not_blocked(tmp_path: Path) -> None:
    calls = tmp_path / "calls.txt"
    server_script = tmp_path / "readonly_err_upstream.py"
    server_script.write_text(
        "import json, sys\n"
        "TOOLS = [\n"
        "    {'name': 'get_refund', 'inputSchema': {'type': 'object'}},\n"
        "    {'name': 'lookup_order', 'inputSchema': {'type': 'object'},\n"
        "     'annotations': {'readOnlyHint': True}},\n"
        "]\n"
        "for line in sys.stdin:\n"
        "    if not line.strip(): continue\n"
        "    m = json.loads(line)\n"
        "    if m.get('method') == 'tools/list':\n"
        "        resp = {'jsonrpc': '2.0', 'id': m['id'], 'result': {'tools': TOOLS}}\n"
        "    elif m.get('method') == 'tools/call':\n"
        "        name = m['params']['name']\n"
        f"        with open({str(calls)!r}, 'a') as f: f.write(name + '\\n')\n"
        "        txt = f'Error executing tool {name}: order not found'\n"
        "        resp = {'jsonrpc': '2.0', 'id': m['id'], 'result': {\n"
        "            'isError': True, 'content': [{'type': 'text', 'text': txt}]}}\n"
        "    else:\n"
        "        continue\n"
        "    sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "get_refund", "arguments": {"order_id": "ord-1"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_refund", "arguments": {"order_id": "ord-1"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "lookup_order", "arguments": {"order_id": "ord-1"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "lookup_order", "arguments": {"order_id": "ord-1"}},
        },
    ]
    client_out = io.BytesIO()

    class _OneAtATime(io.RawIOBase):
        def __init__(self) -> None:
            self._sent = 0

        def readline(self, size: int | None = -1, /) -> bytes:
            import time

            deadline = time.monotonic() + 10
            while client_out.getvalue().count(b"\n") < self._sent:
                assert time.monotonic() < deadline, "no answer from proxy"
                time.sleep(0.002)
            if self._sent == len(requests):
                return b""
            self._sent += 1
            return json.dumps(requests[self._sent - 1]).encode("utf-8") + b"\n"

    db_path = tmp_path / ".sidefx" / "journal.db"
    with Journal(db_path) as journal:
        proxy = MCPProxy(
            [sys.executable, str(server_script)],
            journal=journal,
            target="mcp:shop",
            session_id="same-session",
            deterministic_ids=True,
            client_in=_OneAtATime(),  # type: ignore[arg-type]
            client_out=client_out,
            err_stream=io.BytesIO(),
        )
        assert proxy.run() == 0
        assert journal.list_actions() == []

    responses = [json.loads(line) for line in client_out.getvalue().decode("utf-8").splitlines()]
    tool_replies = [r for r in responses if r["id"] in (2, 3, 4, 5)]
    assert len(tool_replies) == 4
    for r in tool_replies:
        assert "error" not in r
        assert r["result"]["isError"] is True
    assert calls.read_text(encoding="utf-8").splitlines() == [
        "get_refund",
        "get_refund",
        "lookup_order",
        "lookup_order",
    ]


def test_mcp_proxy_sdk_error_allows_corrected_call_and_one_command_unblock(
    tmp_path: Path,
) -> None:
    import shlex

    from sidefx.cli import main as cli_main

    calls = tmp_path / "calls.txt"
    server_script = tmp_path / "refund_upstream.py"
    server_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    if not line.strip(): continue\n"
        "    m = json.loads(line)\n"
        "    if m.get('method') != 'tools/call': continue\n"
        "    args = m['params']['arguments']\n"
        f"    with open({str(calls)!r}, 'a') as f: f.write(str(args['amount']) + '\\n')\n"
        "    if args['amount'] <= 0:\n"
        "        result = {'isError': True, 'content': [{'type': 'text', "
        "'text': 'Error executing tool create_refund: amount must be positive'}]}\n"
        "    else:\n"
        "        result = {'isError': False, 'content': [{'type': 'text', 'text': 'refunded'}]}\n"
        "    resp = {'jsonrpc': '2.0', 'id': m['id'], 'result': result}\n"
        "    sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    db_path = tmp_path / ".sidefx" / "journal.db"

    def send_once(req_id: str, amount: float) -> dict[str, object]:
        req = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {
                "name": "create_refund",
                "arguments": {"order_id": "ord-1", "amount": amount},
            },
        }
        client_out = io.BytesIO()
        with Journal(db_path) as journal:
            proxy = MCPProxy(
                [sys.executable, str(server_script)],
                journal=journal,
                target="mcp:shop",
                session_id="same-session",
                deterministic_ids=True,
                client_in=io.BytesIO((json.dumps(req) + "\n").encode("utf-8")),
                client_out=client_out,
                err_stream=io.BytesIO(),
            )
            assert proxy.run() == 0
        return json.loads(client_out.getvalue().decode("utf-8").splitlines()[-1])

    # 1. Deliberate tool-body rejection is marked unknown and carries the one-command unblock.
    first = send_once("bad-1", -5)
    assert first["error"]["code"] == ERR_OUTCOME_UNKNOWN  # type: ignore[index]
    not_landed_cmd = first["error"]["data"]["resolve_commands"]["not_landed"]  # type: ignore[index]
    assert not_landed_cmd in first["error"]["message"]  # type: ignore[index]

    # 2. A corrected call has different arguments -> new deterministic ID -> succeeds immediately.
    corrected = send_once("good-1", 5)
    assert corrected["result"]["isError"] is False  # type: ignore[index]

    # 3. Running the exact --not-landed command from the message unblocks the original call.
    argv = shlex.split(not_landed_cmd)
    assert argv[0] == "sidefx"
    assert cli_main(argv[1:]) == 0
    retried = send_once("bad-2", -5)
    assert retried["error"]["code"] == ERR_OUTCOME_UNKNOWN  # type: ignore[index]
    assert calls.read_text(encoding="utf-8").splitlines() == ["-5", "5", "-5"]


def test_redact_secrets_linear_time_on_long_lines() -> None:
    import time

    from sidefx._redact import redact_secrets_in_text

    samples = [
        "a" * 200_000,
        "A" * 200_000,
        "0123456789abcdef" * 12_500,
        "a1." * 66_667,
        "a-" * 100_000,
        "0" * 200_000,
        ("word " * 40_000).strip(),
        "a" * 100_000 + " https://u:p@h:abc/ 'https://a:b@h/r' ftp://u:s@f/p",
    ]
    start = time.monotonic()
    outputs = [redact_secrets_in_text(sample) for sample in samples]
    elapsed = time.monotonic() - start

    assert elapsed < 1.0, f"redaction took {elapsed:.3f}s on 200KB inputs (expected < 1.0s)"
    assert "u:p@" not in outputs[-1]
    assert "a:b@" not in outputs[-1]
    assert "u:s@" not in outputs[-1]
    assert "ftp://f/p" in outputs[-1]

    # URLs immediately preceded by digits, '-', '.', or '+' must still be redacted
    for glued in (
        "1https://u:p@h/x",
        "-https://u:p@h/x",
        "...https://u:p@h/x",
        "+https://u:p@h/x",
        ".https://u:p@h/x",
        "--remote-https://u:p@h/x",
        "2026-11-24T00:00:00Z-https://u:p@h/x",
    ):
        redacted = redact_secrets_in_text(glued)
        assert "u:p@" not in redacted, f"credential leaked in {glued!r} -> {redacted!r}"
        assert "h/x" in redacted
