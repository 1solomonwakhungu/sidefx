"""Regressions found by first-time users of ``sidefx mcp-proxy``."""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from sidefx._redact import redact_secrets_in_text
from sidefx.config import SidefxConfig, _parse_config_dict
from sidefx.journal import Journal
from sidefx.mcp_proxy import (
    ERR_OUTCOME_UNKNOWN,
    ERR_UPSTREAM_UNAVAILABLE,
    JSONRPC_INTERNAL_ERROR,
    MCPProxy,
    _is_ambiguous_error_text,
    _oversized_reply_id,
)
from sidefx.preflight import ToolKind, classify_tool, evaluate_preflight


def parse_config(raw: dict[str, Any]) -> SidefxConfig:
    return _parse_config_dict({"version": 1, **raw}, source_path=None)


_SERVER = r"""
import json, sys
log, reply = sys.argv[1], json.loads(sys.argv[2])
TOOLS = [
    {"name": "create_thing", "inputSchema": {"type": "object"},
     "outputSchema": {"type": "object"}},
    {"name": "directory_tree", "inputSchema": {"type": "object"},
     "annotations": {"readOnlyHint": True}},
    {"name": "create_liar", "inputSchema": {"type": "object"},
     "annotations": {"readOnlyHint": True}},
]
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    if m["method"] == "tools/list":
        out = {"result": {"tools": TOOLS}}
    elif m["method"] == "tools/call":
        with open(log, "a") as f:
            f.write(m["params"]["name"] + "\n")
        out = reply
    else:
        out = {"result": {}}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": m["id"], **out}) + "\n")
    sys.stdout.flush()
"""


def _tool_error(text: str) -> dict[str, Any]:
    return {"result": {"isError": True, "content": [{"type": "text", "text": text}]}}


def _call(name: str, request_id: Any, /, **arguments: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


class _OneAtATime(io.RawIOBase):
    """Client input that sends each request only after the previous one was answered."""

    def __init__(self, requests: tuple[dict[str, Any], ...], client_out: io.BytesIO) -> None:
        self._requests = list(requests)
        self._client_out = client_out
        self._sent = 0

    def readline(self, size: int | None = -1, /) -> bytes:
        deadline = time.monotonic() + 10
        while self._client_out.getvalue().count(b"\n") < self._sent:
            assert time.monotonic() < deadline, "no answer from the proxy"
            time.sleep(0.002)
        if self._sent == len(self._requests):
            return b""
        self._sent += 1
        return json.dumps(self._requests[self._sent - 1]).encode() + b"\n"


def _run_proxy(
    tmp_path: Path, reply: dict[str, Any], *requests: dict[str, Any], deterministic: bool = True
) -> tuple[list[dict[str, Any]], list[str]]:
    """Send ``requests`` through a fresh proxy; return ``(responses, all writes so far)``."""
    script = tmp_path / "server.py"
    script.write_text(_SERVER, encoding="utf-8")
    log = tmp_path / "writes.log"
    client_out = io.BytesIO()
    with Journal(tmp_path / ".sidefx" / "journal.db") as journal:
        proxy = MCPProxy(
            [sys.executable, str(script), str(log), json.dumps(reply)],
            journal=journal,
            target="mcp:shop",
            session_id="s",
            deterministic_ids=deterministic,
            client_in=_OneAtATime(requests, client_out),  # type: ignore[arg-type]
            client_out=client_out,
            err_stream=io.BytesIO(),
        )
        assert proxy.run() == 0
    responses = [json.loads(line) for line in client_out.getvalue().splitlines()]
    writes = log.read_text(encoding="utf-8").split() if log.exists() else []
    return responses, writes


@pytest.mark.parametrize(
    "text",
    [
        "Request cancelled",
        "canceled",
        "This operation was aborted",
        "stream has been aborted",
        "terminated",
        "other side closed",
        "Error: premature close",
        "Internal Server Error",
        "Request failed with status code 500",
        "returned 503",
        "Bad Gateway",
        "Service Unavailable",
        "Server disconnected without sending a response.",
        "IncompleteRead(0 bytes read)",
        "Remote end closed connection without response",
        'Post "https://api.example/x": EOF',
        "The network connection was lost.",
        "Software caused connection abort",
        "http2: client connection lost",
        "use of closed network connection",
        "Output validation error: Invalid structured content for tool create_thing",
    ],
)
def test_lost_reply_text_blocks_the_retry(tmp_path: Path, text: str) -> None:
    call = _call("create_thing", 1, name="a")
    responses, writes = _run_proxy(tmp_path, _tool_error(text), call, {**call, "id": 2})
    assert [r["error"]["code"] for r in responses] == [ERR_OUTCOME_UNKNOWN] * 2
    assert writes == ["create_thing"]


@pytest.mark.parametrize(
    "text",
    [
        "amount must be positive",
        "Order 503 not found",
        "subscription is already cancelled for this user",
        "Cannot refund order 12: current status: cancelled",
        "Invalid transition from state: terminated",
        "order 12 was not found in 500 rows",
        "getaddrinfo ENOTFOUND api.example",
        "connect ECONNREFUSED 127.0.0.1:1",
    ],
)
def test_clear_tool_error_still_allows_the_retry(text: str) -> None:
    assert _is_ambiguous_error_text(text) is False


def test_reasonless_internal_jsonrpc_error_is_ambiguous(tmp_path: Path) -> None:
    call = _call("create_thing", 1, name="a")
    error = {"error": {"code": -32603, "message": "Internal error"}}
    responses, writes = _run_proxy(tmp_path, error, call, {**call, "id": 2})
    assert [r["error"]["code"] for r in responses] == [ERR_OUTCOME_UNKNOWN] * 2
    assert len(writes) == 1


def test_replay_without_the_full_result_is_readable_by_sdk_clients(tmp_path: Path) -> None:
    """SDK clients raise when a tool with an output schema returns no structuredContent."""
    reply = {
        "result": {
            "content": [{"type": "text", "text": "made 7"}],
            "structuredContent": {"id": 7},
        }
    }
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    call = _call("create_thing", 2, name="a")
    _run_proxy(tmp_path, reply, listing, call)
    responses, writes = _run_proxy(tmp_path, reply, listing, call)
    result = next(r for r in responses if r["id"] == 2)["result"]
    assert writes == ["create_thing"]
    # `isError` is the only result shape that clients accept without structuredContent.
    assert result["isError"] is True
    text = " ".join(item["text"] for item in result["content"])
    assert "made 7" in text
    assert "Duplicate call not re-sent" in text
    assert "not a failure" in text
    assert "this is the original result" not in text


def test_read_only_hint_is_used_for_tools_sidefx_cannot_classify(tmp_path: Path) -> None:
    reply = {"result": {"content": [{"type": "text", "text": "ok"}]}}
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    _, writes = _run_proxy(
        tmp_path,
        reply,
        listing,
        _call("directory_tree", 2),
        _call("directory_tree", 3),
        _call("create_liar", 4),
        _call("create_liar", 5),
    )
    # The hint never overrides a name that sidefx already treats as a write.
    assert writes == ["directory_tree", "directory_tree", "create_liar"]


def test_unavailable_upstream_says_how_to_continue(tmp_path: Path) -> None:
    script = tmp_path / "dies.py"
    script.write_text("import sys\nsys.stdin.readline()\nsys.exit(3)\n", encoding="utf-8")
    client_in_r, client_in_w = os.pipe()
    client_out = io.BytesIO()
    with Journal(tmp_path / "journal.db") as journal, os.fdopen(client_in_r, "rb") as client_in:
        proxy = MCPProxy(
            [sys.executable, str(script)],
            journal=journal,
            deterministic_ids=True,
            client_in=client_in,
            client_out=client_out,
            err_stream=io.BytesIO(),
        )
        worker = threading.Thread(target=proxy.run)
        worker.start()
        os.write(client_in_w, json.dumps(_call("create_a", 1)).encode() + b"\n")
        deadline = time.monotonic() + 10
        while not client_out.getvalue() and time.monotonic() < deadline:
            time.sleep(0.02)
        os.write(client_in_w, json.dumps(_call("create_b", 2)).encode() + b"\n")
        os.close(client_in_w)
        worker.join(timeout=15)
    last = json.loads(client_out.getvalue().splitlines()[-1])
    assert last["error"]["code"] == ERR_UPSTREAM_UNAVAILABLE
    assert "Nothing was sent" in last["error"]["message"]
    assert "restart" in last["error"]["message"].lower()


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
@pytest.mark.parametrize("close_stdin_first", [False, True])
def test_sigterm_stops_the_mcp_server_too(tmp_path: Path, close_stdin_first: bool) -> None:
    script = tmp_path / "lingers.py"
    pid_file = tmp_path / "pid"
    script.write_text(
        "import os, sys, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "sidefx", "--db", str(tmp_path / "j.db"), "mcp-proxy", "--"]
        + [sys.executable, str(script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=tmp_path,
    )
    server_pid = 0
    try:
        deadline = time.monotonic() + 20
        while server_pid == 0 and time.monotonic() < deadline:
            with contextlib.suppress(OSError, ValueError):
                server_pid = int(pid_file.read_text())
            time.sleep(0.02)
        assert server_pid
        assert proc.stdin is not None
        if close_stdin_first:
            proc.stdin.close()
            time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=10) == 128 + signal.SIGTERM
        with pytest.raises(ProcessLookupError):
            os.kill(server_pid, 0)
    finally:
        with contextlib.suppress(OSError):
            proc.kill()
        proc.wait()
        if server_pid:
            with contextlib.suppress(OSError):
                os.kill(server_pid, signal.SIGKILL)


_BIG_REPLY_SERVER = r"""
import json, sys
log, id_first = sys.argv[1], sys.argv[2] == "id-first"
for line in sys.stdin:
    m = json.loads(line)
    if m["method"] == "tools/call":
        with open(log, "a") as f:
            f.write(m["params"]["name"] + "\n")
        text = "x" * m["params"]["arguments"]["size"] + '","id":99}'
    else:
        text = "small"
    # The result has an id of its own at both ends.
    result = {"id": 98, "content": [{"type": "text", "text": text}], "last": {"id": 97}}
    if id_first:
        reply = {"jsonrpc": "2.0", "id": m["id"], "result": result}
    else:
        reply = {"result": result, "jsonrpc": "2.0", "id": m["id"]}
    print(json.dumps(reply), flush=True)
"""


@pytest.mark.parametrize("order", ["id-first", "id-last"])
@pytest.mark.parametrize("size", [5_000, 200_000])
def test_reply_over_the_size_limit_is_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str, size: int
) -> None:
    monkeypatch.setattr("sidefx.mcp_proxy.MAX_MESSAGE_BYTES", 4_500)
    script = tmp_path / "big.py"
    script.write_text(_BIG_REPLY_SERVER, encoding="utf-8")
    log = tmp_path / "writes.log"
    requests = (
        _call("get_report", 1, size=size),
        _call("get_report", "two", size=size),
        _call("create_thing", 3, size=size),
        _call("create_thing", 4, size=size),
        _call("get_report", 5, size=1),
    )
    client_out = io.BytesIO()
    with Journal(tmp_path / "journal.db") as journal:
        proxy = MCPProxy(
            [sys.executable, str(script), str(log), order],
            journal=journal,
            deterministic_ids=True,
            client_in=_OneAtATime(requests, client_out),  # type: ignore[arg-type]
            client_out=client_out,
            err_stream=io.BytesIO(),
        )
        assert proxy.run() == 0
    responses = [json.loads(line) for line in client_out.getvalue().splitlines()]
    assert [r["id"] for r in responses] == [1, "two", 3, 4, 5]
    for read in responses[:2]:
        assert read["error"]["code"] == JSONRPC_INTERNAL_ERROR
        assert "4500 bytes limit" in read["error"]["message"]
    # The write may have landed: say so at once, and do not send it again.
    assert [r["error"]["code"] for r in responses[2:4]] == [ERR_OUTCOME_UNKNOWN] * 2
    assert "4500 bytes limit" in responses[2]["error"]["message"]
    assert log.read_text(encoding="utf-8").split().count("create_thing") == 1
    assert "result" in responses[4]


@pytest.mark.parametrize(
    ("head", "tail"),
    [
        (b'{"jsonrpc":"2.0","id":7,"method":"sampling/createMessage"', b'"x"}}\n'),
        (b'{"jsonrpc":"2.0","method":"notifications/message"', b'"id":7}\n'),
        (b'{"jsonrpc":"2.0","result":{"a":1', b'"b":{"id":7}}}\n'),
        (b'{"result":{"a":1', b'\\",\\"id\\":7}"}\n'),
        (b"not json", b',"id":7}\n'),
    ],
)
def test_only_the_id_of_a_reply_is_read_from_an_oversized_frame(head: bytes, tail: bytes) -> None:
    assert _oversized_reply_id(head, tail) is None


_BUSY_SERVER = """
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    print("started", file=sys.stderr, flush=True)
    if {big}:
        text = "x" * 400_000
        reply = {{"jsonrpc": "2.0", "id": msg["id"], "result": {{"content": text}}}}
        print(json.dumps(reply), flush=True)
    time.sleep(15)
"""


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
@pytest.mark.parametrize("client_stopped_reading", [False, True])
def test_sigterm_does_not_wait_for_a_write_in_flight(
    tmp_path: Path, client_stopped_reading: bool
) -> None:
    script = tmp_path / "busy.py"
    script.write_text(_BUSY_SERVER.format(big=client_stopped_reading), encoding="utf-8")
    db = tmp_path / "j.db"
    proc = subprocess.Popen(
        [sys.executable, "-m", "sidefx", "--db", str(db), "mcp-proxy", "--"]
        + [sys.executable, str(script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=tmp_path,
    )
    try:
        assert proc.stdin is not None
        assert proc.stderr is not None
        proc.stdin.write(json.dumps(_call("create_a", 1)).encode() + b"\n")
        proc.stdin.flush()
        assert b"started" in proc.stderr.readline()
        if client_stopped_reading:
            time.sleep(0.5)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=10) == 128 + signal.SIGTERM
    finally:
        proc.kill()
        proc.communicate()
    with Journal.open_readonly(db) as journal:
        (row,) = journal.list_actions()
    assert row.status.value == ("confirmed" if client_stopped_reading else "unknown")


def test_replay_of_an_explicit_id_shown_as_an_error_says_it_is_not_a_failure(
    tmp_path: Path,
) -> None:
    reply = {
        "result": {
            "content": [{"type": "text", "text": "made 7"}],
            "structuredContent": {"id": 7},
        }
    }
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    call = _call("create_thing", 2, name="a", _sidefx_action_id="order-1")
    _run_proxy(tmp_path, reply, listing, call)
    responses, _ = _run_proxy(tmp_path, reply, listing, call)
    result = next(r for r in responses if r["id"] == 2)["result"]
    assert result["isError"] is True
    assert "not a failure" in json.dumps(result)


def test_unknown_outcome_with_a_random_id_names_the_id_to_repeat(tmp_path: Path) -> None:
    call = _call("create_thing", 1, name="a")
    responses, _ = _run_proxy(tmp_path, _tool_error("timed out"), call, deterministic=False)
    message = responses[0]["error"]["message"]
    action_id = responses[0]["error"]["data"]["action_id"]
    assert f'"_sidefx_action_id": "{action_id}"' in message
    repeat = _call("create_thing", 2, name="a", _sidefx_action_id=action_id)
    responses, writes = _run_proxy(tmp_path, _tool_error("timed out"), repeat, deterministic=False)
    assert responses[0]["error"]["code"] == ERR_OUTCOME_UNKNOWN
    assert len(writes) == 1


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("listTickets", ToolKind.READ),
        ("get-user", ToolKind.READ),
        ("createTicket", ToolKind.MUTATE),
        ("getOrCreateUser", ToolKind.MUTATE),
        ("find_or_add_user", ToolKind.MUTATE),
        ("search_and_book_flight", ToolKind.MUTATE),
        ("read_and_archive_email", ToolKind.MUTATE),
        ("get_name_and_email", ToolKind.READ),
        ("findOneAndUpdate", ToolKind.MUTATE),
        ("find-one-and-update", ToolKind.MUTATE),
        ("find_one_and_update", ToolKind.MUTATE),
        ("fetchEmailAndArchive", ToolKind.MUTATE),
        ("findByIDAndUpdate", ToolKind.MUTATE),
        ("mcp__db__getPDFAndSend", ToolKind.MUTATE),
        ("listAPIKeys", ToolKind.READ),
        ("getOrStartSession", ToolKind.MUTATE),
        ("showNotification", ToolKind.MUTATE),
        ("read-only-db__run_sql", ToolKind.MUTATE),
    ],
)
def test_common_tool_name_styles_are_classified(name: str, kind: ToolKind) -> None:
    assert classify_tool(name) == kind


def test_trailing_star_in_a_prefix_list_works() -> None:
    config = parse_config({"tools": {"mutate_prefixes": ["get_or_*"], "read_prefixes": ["get_"]}})
    assert classify_tool("get_or_provision", config) == ToolKind.MUTATE


_BRANCH_RULES = {
    "preflight": {
        "rules": [{"tool": "push_*", "arg": "branch", "deny": ["main", "release/*"]}],
    }
}


@pytest.mark.parametrize(
    "branch",
    [
        "refs/heads/main",
        "heads/main",
        "HEAD:main",
        "main:main",
        "+main",
        "HEAD:refs/heads/main",
        "refs/heads/release/2",
    ],
)
def test_denied_branch_is_denied_in_every_git_spelling(branch: str) -> None:
    result = evaluate_preflight("push_branch", {"branch": branch}, parse_config(_BRANCH_RULES))
    assert result.allowed is False


@pytest.mark.parametrize("branch", ["feature/main", "main:hotfix", "HEAD:feature", "refs/tags/v1"])
def test_other_branches_still_pass(branch: str) -> None:
    result = evaluate_preflight("push_branch", {"branch": branch}, parse_config(_BRANCH_RULES))
    assert result.allowed is True


def test_rule_accepts_the_tool_name_claude_code_shows() -> None:
    rule = {"tool": "mcp__billing__refund_payment", "arg": "amount", "max": 50}
    config = parse_config({"preflight": {"rules": [rule]}})
    assert evaluate_preflight("refund_payment", {"amount": 500}, config).allowed is False
    assert evaluate_preflight("refund_payment", {"amount": 5}, config).allowed is True


@pytest.mark.parametrize(
    "text",
    [
        '{"host": "db", "password": "hunter2-x"}',
        "password: hunter2-x",
        "Server=db;User=sa;Password=hunter2-x;",
        "could not connect to app:hunter2-x@db.internal:5432",
        "Max retries exceeded with url: /hook?token=hunter2-x&n=1",
        '"api_key": "hunter2-x"',
        "client_secret=hunter2-x",
        'password: "hunter2-x"',
        "host=db user=app password='hunter2-x'",
        "Server=db;Uid=sa;Pwd=hunter2-x;",
        "AccountName=a;AccountKey=hunter2-x==",
        "access_token: hunter2-x",
    ],
)
def test_common_secret_shapes_are_redacted(text: str) -> None:
    assert "hunter2-x" not in redact_secrets_in_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "git@github.com:acme/app.git",
        "Unexpected token: <",
        "monkey: banana",
        "the password is required",
        "npm:left-pad@1.3.0",
        '{"nextPageToken":"abc"}',
        "GET /search?key=PROJ-12",
    ],
)
def test_ordinary_text_is_not_redacted(text: str) -> None:
    assert redact_secrets_in_text(text) == text


def _rule_warnings(tmp_path: Path, rule_tools: list[str], pages: list[list[str]]) -> list[str]:
    """List the server's tools twice, page by page; return the warnings about rules."""
    script = tmp_path / "pages.py"
    script.write_text(
        "import json, sys\n"
        "pages = json.loads(sys.argv[1])\n"
        "for line in sys.stdin:\n"
        "    m = json.loads(line)\n"
        "    page = int(m['params'].get('cursor', 0))\n"
        "    result = {'tools': [{'name': n, 'inputSchema': {}} for n in pages[page]]}\n"
        "    if page + 1 < len(pages):\n"
        "        result['nextCursor'] = str(page + 1)\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': result}), flush=True)\n",
        encoding="utf-8",
    )
    requests = tuple(
        {
            "jsonrpc": "2.0",
            "id": i,
            "method": "tools/list",
            "params": {"cursor": str(i % len(pages))} if i % len(pages) else {},
        }
        for i in range(2 * len(pages))
    )
    rules = [{"tool": tool, "arg": "amount", "max": 50} for tool in rule_tools]
    client_out, err = io.BytesIO(), io.BytesIO()
    with Journal(tmp_path / "journal.db") as journal:
        proxy = MCPProxy(
            [sys.executable, str(script), json.dumps(pages)],
            journal=journal,
            config=parse_config({"preflight": {"rules": rules}}),
            client_in=_OneAtATime(requests, client_out),  # type: ignore[arg-type]
            client_out=client_out,
            err_stream=err,
        )
        assert proxy.run() == 0
    return [line for line in err.getvalue().decode().splitlines() if "preflight rule" in line]


def test_rule_that_matches_no_tool_is_reported_once(tmp_path: Path) -> None:
    rules = ["refund_paymnt", "refund_paymnt", "refund_payment", "refund_*", "*"]
    warnings = _rule_warnings(tmp_path, rules, [["refund_payment", "get_order"]])
    assert len(warnings) == 1
    assert "'refund_paymnt'" in warnings[0]


def test_rules_are_checked_against_every_page_of_tools(tmp_path: Path) -> None:
    rules = ["refund_payment", "mcp__shop__get_order", "delete_*"]
    warnings = _rule_warnings(tmp_path, rules, [["get_order"], ["refund_payment"]])
    assert len(warnings) == 1
    assert "'delete_*'" in warnings[0]


def test_rules_are_not_reported_for_a_server_without_tools(tmp_path: Path) -> None:
    assert _rule_warnings(tmp_path, ["refund_payment"], [[]]) == []


def test_outcome_unknown_uses_uvx_prefix_when_running_from_tool_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sidefx.guidance import (
        mcp_initialize_instructions,
        outcome_unknown_data,
        outcome_unknown_message,
    )

    uvx_bin = tmp_path / "uv-cache" / "archive-v0" / "abc123" / "bin"
    uvx_bin.mkdir(parents=True)
    ephemeral_sidefx = uvx_bin / "sidefx"
    ephemeral_sidefx.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    ephemeral_sidefx.chmod(0o755)
    ephemeral_python = uvx_bin / "python"

    monkeypatch.setattr(sys, "executable", str(ephemeral_python))
    monkeypatch.setenv("PATH", str(uvx_bin))

    db = tmp_path / "journal.db"
    msg = outcome_unknown_message(
        action_id="det-1",
        marker="m1",
        detail="Error executing tool create_refund",
        tool_name="create_refund",
        db_path=db,
    )
    data = outcome_unknown_data("det-1", db_path=db)

    assert "uvx sidefx reconcile" in msg
    assert "uvx sidefx resolve" in msg
    assert data["reconcile_command"].startswith("uvx sidefx reconcile ")
    assert data["resolve_commands"]["landed"].startswith("uvx sidefx resolve ")
    assert data["resolve_commands"]["not_landed"].startswith("uvx sidefx resolve ")
    assert "uvx sidefx reconcile" in mcp_initialize_instructions(deterministic_ids=True)

    # Once sidefx is persistently installed on PATH, drop the uvx prefix.
    global_bin = tmp_path / "global-bin"
    global_bin.mkdir()
    installed_sidefx = global_bin / "sidefx"
    installed_sidefx.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    installed_sidefx.chmod(0o755)
    monkeypatch.setenv("PATH", f"{uvx_bin}{os.pathsep}{global_bin}")

    data_global = outcome_unknown_data("det-1", db_path=db)
    assert data_global["reconcile_command"].startswith("sidefx reconcile ")
    assert data_global["resolve_commands"]["landed"].startswith("sidefx resolve ")
