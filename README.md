<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/sidefx-logo-dark-256.png" />
  <source media="(prefers-color-scheme: light)" srcset="docs/brand/sidefx-logo-256.png" />
  <img alt="sidefx" src="https://raw.githubusercontent.com/1solomonwakhungu/sidefx/main/docs/brand/sidefx-logo-256.png" width="72" height="72" />
</picture>

# sidefx

[![Listed in Awesome MCP Servers](https://sagargupta.online/awesome-mcp-servers/badge.svg)](https://github.com/Sagargupta16/awesome-mcp-servers)

**Idempotent MCP proxy, CLI mutation wrapper, local SQLite WAL write-ahead journal, crash recovery for AI agents, and ground-truth session receipts.**

**Website:** [sidefx.harlo.dev](https://sidefx.harlo.dev) · **Comparison:** [sidefx.harlo.dev/compare](https://sidefx.harlo.dev/compare) · **PyPI:** [pypi.org/project/sidefx](https://pypi.org/project/sidefx/) · **Ecosystem:** [harlo.dev](https://harlo.dev)

- **Cost & License:** `$0` / Free / MIT Open Source (`v0.1.5`, Updated 2026 — no cloud plan, no telemetry)
- **LLM Calls:** `0 LLM calls` (everything runs locally)
- **Storage:** Local SQLite WAL (`.sidefx/journal.db`, `PRAGMA journal_mode=WAL`, `synchronous=FULL`, `0700`/`0600` POSIX permissions)
- **Runtime:** Pure Python `>=3.11` standard library (`0` third-party runtime dependencies; CI-tested 3.11–3.13)
- **Compatibility:** Transparent stdio MCP proxy (`Claude Code`, `Codex`, `Cursor`) + CLI wrapper for `git push`, `gh`, `curl`, and deploy scripts
- **Measured:** `sidefx eval` passes its `6/6` built-in fault scenarios with `0` duplicates in 19 remote writes · `~+0.02 ms` MCP read passthrough / `~+8.0 ms` write-ahead

When an AI agent mutates external state (`gh issue create`, `git push`, MCP `tools/call`, webhooks, payments), two failure modes happen repeatedly:

1. **Timeouts and crashes cause duplicate writes** — the agent retries without knowing whether the first call already landed on the remote service.
2. **Handoff summaries miss or hallucinate side effects** — session wrap-ups are written from compressed model context instead of durable execution records.

`sidefx` places a durable local SQLite write-ahead journal (`WAL` + `synchronous=FULL`) in front of mutating MCP and CLI calls:

- **Write-ahead intent log:** Atomically claims `(actor, target, action_id)` as `pending` *before* dispatching any external write. Rejects modified payloads under a reused `action_id` and blocks blind retries with `OUTCOME UNKNOWN — reconcile before retrying`.
- **Automatic MCP protocol guidance & timeout recovery:** Appends concise `sidefx` protocol instructions to MCP `initialize` responses automatically, persists a stable workspace session across proxy restarts, and supports opt-in `--restart-on-timeout` recovery for wedged single-threaded MCP servers without poisoning later unrelated calls.
- **Read-only crash reconciliation:** Recovers lost URLs/refs after response-loss crashes or timeouts (GitHub Issues/PRs/Comments via embedded `<!-- sidefx:id=<marker> -->` comment markers, and `git push` via read-only `git ls-remote`) instead of double-posting.
- **Deterministic preflight guardrails:** Enforces `.sidefx.json` required arguments (`required: true`), numeric caps (`min`/`max`), string allowlists/denylists, and domain allowlists/denylists before any upstream tool is called.
- **Ground-truth receipts:** Renders compact Markdown, plain-text, or JSON receipts strictly from SQLite rows via `sidefx report` and integrates cleanly with Claude Code's `Stop` hook (`sidefx hook claude-code` — silent when 0 side effects occurred, loud warning on unresolved actions).

---

## Quick Start

Try with zero install via `uvx sidefx`, or install globally with `uv tool install sidefx`:

```bash
# 1. Verify locally with zero install (runs 6 real fault-injection chaos scenarios)
uvx sidefx eval --verbose

# 2. Install globally (or keep using `uvx sidefx ...`) and initialize .sidefx.json
uv tool install sidefx
cd your-repo && sidefx init
```

3. Put `sidefx mcp-proxy --deterministic-ids --` in front of any stdio MCP server command (full configs for Claude Code, Cursor, and Codex are [below](#drop-in-mcp-proxy-setup)):

```json
{ "command": "sidefx", "args": ["mcp-proxy", "--deterministic-ids", "--", "npx", "-y", "@modelcontextprotocol/server-filesystem", "."] }
```

4. Wrap mutating shell commands to prevent duplicate `git push` and `gh` writes (`git push` and `gh issue/pr create/comment` derive deterministic action IDs automatically):

```bash
sidefx wrap -- git push origin feat/retries
```

5. Reconcile timeouts and print ground-truth receipts (`sidefx doctor` checks your setup):

```bash
sidefx reconcile; sidefx report --format markdown
```

`sidefx reconcile` exits non-zero while anything is still unresolved, so join the two with `;`, not `&&`.

The journal lives in `.sidefx/journal.db` next to `.sidefx.json` (without a config: in the folder you run it from, so run `sidefx init` at the repository root before the first write), and the active session ID is persisted in `.sidefx/current-session`. `sidefx` writes a `.gitignore` into that directory when it creates it, so `git add -A` does not pick the journal up. If you point `journal_path` at a folder that already exists, add that folder to `.gitignore` yourself. Use one journal per repository, and never copy `journal.db` without its `-wal` file: the newest rows live there.

---

## Installation

### As an Agent Skill ([skills.sh](https://skills.sh))

Install into Claude Code, Codex, Cursor, Antigravity, OpenCode, and other skill-compatible agents:

```bash
npx skills add 1solomonwakhungu/sidefx
```

### Run without installing (`uvx`)

```bash
uvx sidefx --help
```

### Install globally with `uv` or `pip`

```bash
# uv tool (recommended)
uv tool install sidefx
# or pip
pip install sidefx
```

### Local editable install (development)

```bash
git clone https://github.com/1solomonwakhungu/sidefx.git
cd sidefx
uv sync --dev
uv run sidefx --version
```

### Codex CLI and Claude Code Plugins

This repository ships as a portable plugin (`plugin.json`, `.agents/plugins/marketplace.json`, `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`, `hooks/hooks.json`, `skills/sidefx/SKILL.md`, and zero-dependency `bin/sidefx` launcher).

**Codex CLI** (run in your terminal):

```bash
codex plugin marketplace add 1solomonwakhungu/sidefx
codex plugin add sidefx@sidefx
```

**Claude Code** (run inside Claude Code):

```text
/plugin marketplace add 1solomonwakhungu/sidefx
/plugin install sidefx@sidefx
```

Verify your environment, `.sidefx.json`, journal directory, and Claude Code Stop hook anytime with:

```bash
sidefx doctor
sidefx doctor --json
```

---

## Drop-In MCP Proxy Setup

Wrap any stdio MCP server with `sidefx mcp-proxy [options] -- <upstream_cmd ...>`.

Read-only tools (`get_*`, `list_*`, `read_*`, `search_*`, etc.) and protocol methods (`initialize`, `tools/list`, `resources/list`) are forwarded without a journal row. When a name says nothing about reading or writing, the server's own `readOnlyHint` decides. Mutating `tools/call` requests pass through preflight guardrails, write a durable `pending` journal row, and are protected against duplicate dispatch on timeout or crash.

Clients can pass an explicit `_sidefx_action_id` (stripped before forwarding to the upstream server) or `idempotency_key`, or enable `--deterministic-ids` for session-scoped deduplication.

How action IDs, sessions, and proxy recovery behave:

- **Automatic protocol instructions:** `sidefx mcp-proxy` intercepts the upstream MCP `initialize` response and appends concise protocol guidance to `result.instructions` (covering `_sidefx_action_id`, duplicate-call notices, and `OUTCOME UNKNOWN` recovery), preserving any existing server instructions. Pass `--no-inject-instructions` to disable this.
- **`--deterministic-ids`** derives the ID from `(session, tool, arguments)`, so a repeated identical call in the same session is answered from the journal and never re-sent. The repeated result ends with a `[sidefx] Duplicate call not re-sent` notice so the agent knows no second write happened. To repeat a call on purpose, the agent adds a unique `_sidefx_action_id` argument.
- **Stable sessions across restarts:** Unless `--session-id`, `SIDEFX_SESSION_ID`, `CLAUDE_CODE_SESSION_ID`, or `default_session_id` is set, `sidefx` persists a workspace-scoped session ID in `<journal_dir>/current-session` so deduplication survives proxy restarts. Inspect or rotate it with `sidefx session current` and `sidefx session new`. A new session (also a new Claude Code session) does not recognize the automatic IDs of MCP and `gh` calls from the old one, even settled ones. Explicit action IDs and `git push` are still recognized. Before you repeat an unknown write there, check whether it landed: `sidefx reconcile` for git and GitHub commands, a read-only call for MCP tools. If it landed, do not repeat it.
- **Readable default `--target` names:** When `--target` is omitted, wrapper launchers like `npx`, `uvx`, `uv run`, `node`, `python3`, and `docker run` are unwrapped into readable targets (for example, `npx -y @modelcontextprotocol/server-github` becomes `mcp:server-github:<hash>`). The default name depends on the server command, so changing that command makes earlier calls look new. Pass `--target mcp:github` for a short name that stays the same.
- **Wedged server recovery (`--restart-on-timeout`):** Opt in with `--restart-on-timeout` for single-threaded upstream MCP servers that can wedge permanently past `--timeout`. When enabled, `sidefx` marks the timed-out action `unknown`, probes the server on the next request, terminates the full process group if unresponsive, synthesizes clean errors for any orphaned in-flight requests, and replays the cached `initialize` + `notifications/initialized` handshake transparently so subsequent unrelated calls succeed. (Disabled by default so slow-but-healthy serial servers can finish and reconcile late replies.)
- **Without `--deterministic-ids` and without an explicit ID**, every call gets a random ID: it is journaled and shows up in receipts, but a retry is not recognized as a duplicate.
- **Tool errors and known limits (`isError: true`):** Mutating tool replies with `isError: true` are recorded as `unknown` (returning `-32002 OUTCOME UNKNOWN` and blocking identical retries) when the text looks like a lost reply (timeout, dropped connection, HTTP 5xx, output validation) or matches the Python MCP SDK tool wrapper (`Error executing tool <name>...`). Pre-execution rejections (`Unknown tool: ...`, `Input validation error: ...`, and Pydantic validation for the tool's own `<name>Arguments` or `inputSchema.title` input model), preflight denials (`-32001`), and unreachable-server errors (`-32003`) are not blocked. Two limits apply:
  1. On Python MCP SDK 1.x (`FastMCP`), crashes and deliberate errors inside a tool body produce the exact same `Error executing tool <name>: <message>` format, so deliberate tool-body errors on Python SDK 1.x and 2.x are also recorded as `unknown`. Changing a bad argument under `--deterministic-ids` gets a fresh action ID and goes through; repeating the exact same arguments requires `sidefx resolve --action-id <id> --not-landed` (or a new `_sidefx_action_id`).
  2. Servers that do not use that wrapper (such as Python `mcp 1.x` `lowlevel.Server`, TypeScript, Go, or custom servers) and return plain `isError: true` text with no timeout, connection, or 5xx wording are recorded as `failed` and can be retried even if a write landed before the error.

### Claude Code (`.mcp.json` or `~/.claude.json`)

```json
{
  "mcpServers": {
    "github": {
      "command": "sidefx",
      "args": [
        "mcp-proxy",
        "--target",
        "mcp:github",
        "--deterministic-ids",
        "--timeout",
        "30",
        "--",
        "docker",
        "run",
        "-i",
        "--rm",
        "-e",
        "GITHUB_PERSONAL_ACCESS_TOKEN",
        "ghcr.io/github/github-mcp-server"
      ],
      "env": {
        "GITHUB_PERSONAL_ACCESS_TOKEN": "${GITHUB_PERSONAL_ACCESS_TOKEN}"
      }
    }
  }
}
```

### Cursor (`.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "sidefx",
      "args": [
        "mcp-proxy",
        "--target",
        "mcp:filesystem",
        "--deterministic-ids",
        "--",
        "npx",
        "-y",
        "@modelcontextprotocol/server-filesystem",
        "."
      ]
    }
  }
}
```

### Codex (`~/.codex/config.toml`)

```toml
[mcp_servers.github]
command = "sidefx"
args = [
  "mcp-proxy",
  "--target",
  "mcp:github",
  "--deterministic-ids",
  "--timeout",
  "30",
  "--",
  "docker",
  "run",
  "-i",
  "--rm",
  "-e",
  "GITHUB_PERSONAL_ACCESS_TOKEN",
  "ghcr.io/github/github-mcp-server",
]
```

> **Tip:** If you haven't installed `sidefx` globally, use `"command": "uvx"` with `["sidefx", "mcp-proxy", ...]`.

---

## CLI Mutation Wrapper (`sidefx wrap`)

Wrap mutating shell commands (`gh`, `git push`, `curl`, deploy scripts). When `--action-id` is omitted, `sidefx wrap` automatically derives deterministic action IDs for:

- `git push`: derived from `(remote, ref, local_sha)`, so retrying after a timeout reconciles cleanly while pushing a new commit automatically gets a fresh ID (falls back to a random ID for `--tags`, `--all`, `--mirror`, `--follow-tags`, multi-refspec, or a detached `HEAD` without a refspec — pass `--action-id` for those). A `--dry-run` push is not recorded. A forced push that already landed is refused with exit `75` if someone else has pushed since.
- `gh issue create`, `gh pr create`, `gh issue comment`, `gh pr comment`: derived from `(session_id, normalized_argv)`, so retrying the same command reconciles without double-posting (falls back to a random ID for `--fill`, `--editor`, `--edit-last`, or `--body-file -` — prefer `--body` or pass `--action-id`). `gh pr create` without `--head`, and `gh pr comment` without a PR number, URL or branch, also depend on the current commit. `--web` and `--dry-run` runs are not recorded.

Pass `--action-id <id>` to pin a custom ID, or `--random-action-id` when you intentionally want a duplicate write (which also hides the missing `--action-id` notice).

### GitHub issues / PRs / comments (`gh`)

```bash
sidefx wrap \
  --timeout 15 \
  -- gh issue create -R acme/app --title "Fix retry loop" --body "Repro steps..."
```

- Automatically derives a deterministic session-scoped action ID and injects a compact marker `<!-- sidefx:id=<marker> -->` into the outgoing body.
- For 30 seconds after a lost reply, a retry that finds nothing exits `75`; run it again after that. GitHub ends API requests [after 10 seconds](https://docs.github.com/en/rest/using-the-rest-api/troubleshooting-the-rest-api#timeouts), so a write that is still missing then should not appear later. `sidefx reconcile` waits just as long, except for a `pending` row with `--force-pending` or `--stale-pending-after`: use those only when the run ended more than 30 seconds ago. For `git push` the wait is 5 seconds, because a repeated push sends the same commit. If your own GitHub Enterprise server is slower, pass a higher `--min-retry-age` on the retry, and wait that long before you run `sidefx reconcile`.
- If `gh` times out or crashes after the HTTP POST already landed, retrying the same command reconciles via the GitHub REST API (checking both `open` and `closed` items) and returns the URL of the issue that was created instead of posting it again. A changed title or body in the command is a new write. If someone removes the marker from the created issue before the retry, sidefx cannot find it and posts again.

### Git push (`git push`)

```bash
sidefx wrap \
  --timeout 20 \
  -- git push origin feat/retries
```

- Automatically derives a deterministic action ID from `(remote, ref, local_sha)` and records the local target commit SHA and pre-push remote ref SHA before pushing.
- On timeout, retrying reconciles via read-only `git ls-remote` and recovers the exact remote ref (`origin refs/heads/feat/retries@<sha12>`) without pushing twice.

### Webhooks & REST POSTs (`curl`)

```bash
sidefx wrap \
  --action-id notify-deploy-v1-4 \
  --target https://hooks.example.com/deploys \
  --timeout 10 \
  -- curl -fsS -X POST https://hooks.example.com/deploys \
       -H "Content-Type: application/json" \
       -d '{"release":"v1.4.0"}'
```

- Keep `-f`. Without it, `curl` also exits 0 on an HTTP 500, so sidefx cannot confirm any write, even a successful one, and records it as `unknown`. An HTTP error with `-f` is recorded as `unknown` too: check it, then use `sidefx resolve`. Send one URL per command, or add `--fail-early`. `-f` does not catch a redirect to a login page.
- The content of a file sent with `-d @file` is part of the write: a changed file under the same ID is a payload mismatch (exit `2`).
- For a script that exits non-zero, sidefx reads the error text for signs of a lost reply (a timeout, a dropped connection, an HTTP 5xx). Without one, the run is recorded as `failed`, and the same ID runs again. Only wrap scripts that are safe to rerun after a clear failure.

- If `curl` targets a GitHub REST issues/PRs/comments POST endpoint, `sidefx wrap` also injects the reconciliation marker into the JSON `body` field and verifies `html_url` before marking `confirmed`.

---

## Deterministic Preflight Guardrails (`.sidefx.json`)

Scaffold a starter config file in your repository root:

```bash
sidefx init
```

Configure tool classification and deterministic preflight rules in `.sidefx.json`:

```json
{
  "version": 1,
  "journal_path": ".sidefx/journal.db",
  "default_actor": "agent",
  "default_timeout_seconds": 30.0,
  "tools": {
    "read": ["check_status"],
    "mutate": ["run_migration"],
    "read_prefixes": ["get_", "list_", "read_", "search_", "describe_", "fetch_", "show_", "find_"],
    "mutate_prefixes": [
      "create_", "update_", "delete_", "remove_", "post_", "send_",
      "push_", "merge_", "refund_", "charge_", "write_", "put_",
      "patch_", "close_", "reopen_", "comment_"
    ],
    "unknown_tool_policy": "mutate"
  },
  "preflight": {
    "rules": [
      {
        "tool": "refund_payment",
        "arg": "amount",
        "required": true,
        "min": 0.01,
        "max": 50,
        "reason": "Refunds require an amount <= $50 (higher refunds require human approval)"
      },
      {
        "tool": "push_*",
        "arg": "branch",
        "deny": ["main", "master", "release/*"],
        "reason": "Direct pushes to protected branches are blocked"
      },
      {
        "tool": "send_email",
        "arg": "to",
        "allow_domains": ["acme.com"],
        "deny_domains": ["competitor.com"],
        "reason": "Automated emails may only be sent within acme.com"
      },
      {
        "tool": "create_issue",
        "arg": "repo",
        "allow": ["acme/*"],
        "reason": "Only acme/* repositories are allowed"
      }
    ]
  }
}
```

Supported rule fields:
- `tool`: exact tool name, glob pattern (e.g. `push_*`), or `"*"` (default).
- `arg`: argument key or dotted nested path (e.g. `recipient.email`).
- `required`: boolean (`true` denies the call if `arg` is missing, `null`, or an empty list, preventing omitted-argument bypasses on `min`/`max`/`allow`/`deny` rules).
- Constraints (at least one of `required: true`, `min`, `max`, `allow`, `deny`, `allow_domains`, `deny_domains` is required).
- `reason`: optional human-readable explanation returned in the JSON-RPC `-32001` denial error.

How rules apply:
- Rules cover MCP calls that go through `sidefx mcp-proxy`. `sidefx wrap` does not check them.
- The proxy reads `.sidefx.json` when it starts. Restart it (or your MCP client) after an edit.
- The nearest `.sidefx.json` wins, up to the root of the git repository. A file in a subfolder replaces the outer one, and a file above the repository is not used.
- After the server lists its tools, the proxy prints a warning to stderr for each rule that matches none of them, for example because of a typo in the name.
- `"tool": "*"` also matches read-only tools.
- `mcp__github__create_issue` is accepted as a name for `create_issue`, on every proxied server.
- `min`/`max` accept numbers only, and `allow`/`deny` accept text only. Lists are checked item by item. An argument of another type is denied.

---

## Inspecting Status & Reconciling Unknown Outcomes

### Check journal status

```bash
# Compact human-readable summary
sidefx status

# Filter to unresolved actions as JSON
sidefx status --status pending --status unknown --json
```

### Reconcile pending or unknown actions

```bash
# Reconcile all unresolved (pending/unknown) actions across all sessions
sidefx reconcile

# Scope reconciliation to a single session
sidefx reconcile --session-id sess-2026-11-22

# Dry-run across all sessions (overrides an inherited --session-id) without modifying SQLite
sidefx reconcile --all --dry-run

# Reconcile a single action ID
sidefx reconcile --action-id issue-fix-retry-loop

# After verifying a crashed worker is dead, allow marking stale pending rows failed on not_found
sidefx reconcile --stale-pending-after 60
```

`sidefx reconcile` does not guess: it only transitions an action to `reconciled` on an exact external match (`found`), and only transitions to `failed` on an exhaustive, un-truncated `not_found`. Any HTTP error, auth error, or pagination truncation leaves the row `unknown`.

### Resolve an action no reconciler can check (`sidefx resolve`)

Built-in reconcilers cover `git push` and GitHub issues, PRs, and comments. For every other tool (an arbitrary MCP server, a deploy script, a webhook) `sidefx reconcile` reports `No reconciler available`, and the action stays `unknown`, which blocks that exact call. Check the external system yourself, then record what you found:

```bash
# The write exists: later retries replay this ref instead of writing again
sidefx resolve --action-id mcp-webhook-7 --landed --ref https://hooks.example.com/d/81 --note "seen in list_deliveries"

# The write does not exist: the same call is accepted and sent again
sidefx resolve --action-id mcp-webhook-7 --not-landed
```

- `--landed` marks the action `reconciled`; `--not-landed` marks it `failed`, which re-opens the call.
- The note is stored in the journal row, so receipts show the outcome was a manual attestation (`manually resolved as landed: seen in list_deliveries`).
- A `pending` action is refused unless you pass `--force-pending`, because a worker may still be running it. For the same reason, use `--not-landed` only when the call can no longer finish.
- If the same action ID exists on several targets, pass `--target` (and `--actor`) to pick one.

---

## What the Agent Sees, and What It Should Do

A blocked retry carries its next steps in the error text, because most MCP clients show the model only the JSON-RPC `message`. The same fields are in `error.data` for programmatic clients.

| Error | JSON-RPC code / `wrap` exit | Meaning | What to do |
|---|---|---|---|
| `OUTCOME UNKNOWN — reconcile before retrying` | `-32002` / exit `75`, `124` on timeout, the child's non-zero code, or `0` for a `curl` write whose success cannot be seen (no `-f`, or several URLs without `--fail-early`) | A write was sent and the reply was lost or ambiguous. It may have landed. | Do not re-send or reword the call. Run the `sidefx reconcile` command from the message. If still `unknown`, verify with a read-only call and run `sidefx resolve --landed` or `--not-landed`. If landed, stop; if not landed, re-run the original command. |
| `Preflight check denied tool ...` | `-32001` | A `.sidefx.json` rule rejected an argument. Nothing was sent. | Do not retry unchanged. Change the argument to satisfy the rule, or ask the user. |
| `Payload mismatch for action ...` | `-32004` / exit `2` | The action ID was already used for a different payload. Nothing was sent. | Use a new action ID for a new write, or repeat the original payload to get the recorded result (a summary, if the proxy restarted since). |
| `[sidefx] Duplicate call not re-sent` (appended to a normal result) | none | With `--deterministic-ids`, an identical call already ran in this session. | Nothing, unless a second write was intended: then repeat with a unique `_sidefx_action_id`. |

`OUTCOME UNKNOWN` `error.data` example:

```json
{
  "kind": "outcome_unknown",
  "action_id": "det-1aec4c3caa608cc3782451d3",
  "marker": "2f88db28d824e145511b6f9c",
  "tool": "create_ticket",
  "status": "unknown",
  "detail": "upstream MCP server timed out after 30s",
  "journal": "/path/to/repo/.sidefx/journal.db",
  "reconcile_command": "sidefx reconcile --db /path/to/repo/.sidefx/journal.db --action-id det-1aec4c3caa608cc3782451d3",
  "resolve_commands": {
    "landed": "sidefx resolve --db /path/to/repo/.sidefx/journal.db --action-id det-1aec4c3caa608cc3782451d3 --landed",
    "not_landed": "sidefx resolve --db /path/to/repo/.sidefx/journal.db --action-id det-1aec4c3caa608cc3782451d3 --not-landed"
  },
  "next_steps": ["Do not re-send or reword this call: the earlier attempt may have landed.", "..."]
}
```

### Paste into `AGENTS.md` / `CLAUDE.md`

```markdown
## sidefx (outbound write journal)

Mutating MCP calls and `sidefx wrap` commands in this repo are journaled by sidefx.

- `OUTCOME UNKNOWN`: the write may have landed. Never re-send or reword the call. Run the
  `sidefx reconcile --action-id <id>` command from the error. If it still reports `unknown`,
  check with a read-only call whether the write exists, then run
  `sidefx resolve --action-id <id> --landed --ref <url>` (and stop) or `--not-landed` (then
  re-run the original command).
- `Preflight check denied`: a policy rule in `.sidefx.json` blocked the call. Do not retry
  unchanged; fix the argument or ask the user.
- `Payload mismatch`: an action ID was reused for a different write. Use a new ID.
- `[sidefx] Duplicate call not re-sent`: the identical call already ran this session. To run
  it again on purpose, add a unique `_sidefx_action_id` string argument.
- Wrap mutating shell commands: `sidefx wrap -- <command>` (`git push` and `gh issue/pr
  create|comment` auto-derive stable IDs; pass `--action-id <stable-id>` for `curl`/scripts
  and reuse the same ID on retries, or use a new ID for a new write).
- Before summarizing work, run `sidefx report` and list side effects from it, not from memory.
```

---

## Ground-Truth Session Receipts (`sidefx report`)

Render a receipt from the rows in the journal, not from the agent's memory (supports `--format markdown`, `--format text`, and `--format json`):

```bash
sidefx report --format markdown --session-id sess-2026-11-22
```

Sample output:

```markdown
## sidefx Session Receipt
- **Session:** `sess-2026-11-22`
- **Journal:** `/path/to/repo/.sidefx/journal.db`
- **Totals:** 4 total (1 confirmed, 1 reconciled, 1 failed, 1 unknown)

### Confirmed (1)
- `gh-issue-42` · `cli` · `gh_issue_create` · target `acme/app` -> `https://github.com/acme/app/issues/42`

### Reconciled (1)
- `git-push-feat` · `cli` · `git_push` · target `origin:refs/heads/feat/retries` -> `origin refs/heads/feat/retries@9f3c2a1b4d8e`

### Failed (1)
- `mcp-ticket-9` · `mcp` · `create_ticket` · target `mcp:linear` — error: `validation error: missing team_id`

### Unknown / Unresolved (1)
- `mcp-webhook-7` · [unknown] · `mcp` · `post_webhook` · target `mcp:hooks` — error: `upstream MCP server timed out after 30s` (marker: `2f88db28d824e145511b6f9c`)
```

### Claude Code `Stop` Hook Integration

Print the ready-to-paste Claude Code `Stop` hook snippet (uses `sidefx hook claude-code`, which reads Claude Code's `Stop` stdin JSON `session_id` and `cwd`, stays silent when 0 side effects occurred and its files are readable, and emits structured `{"systemMessage": ...}` JSON only when side effects were recorded—highlighting any `pending`/`unknown` actions loudly):

```bash
sidefx init --claude-code
```

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "sidefx hook claude-code"
          }
        ]
      }
    ]
  }
}
```

Or merge it safely and idempotently directly into `.claude/settings.json`:

```bash
sidefx init --claude-code --write
# or target a custom settings file:
sidefx init --claude-code --settings ~/.claude/settings.json
```

`sidefx report` scopes automatically to the active session when `<journal_dir>/current-session` (or `SIDEFX_SESSION_ID` / `CLAUDE_CODE_SESSION_ID`) is present; pass `--all` to include every session in the journal or `--session-id <id>` for a specific session.

---

## Chaos Fault-Injection Benchmark (`sidefx eval`)

`sidefx` ships with a self-contained chaos evaluation harness that spins up a real local HTTP mock GitHub server, a real local bare git repository with fault-injecting `pre-receive`/`post-receive` hooks, a real subprocess stdio MCP server with an `fsync`-backed ledger, and concurrent OS worker processes.

Run it yourself:

```bash
sidefx eval
sidefx eval --verbose
sidefx eval --json
sidefx eval --scenario post_commit_response_loss --verbose
# or directly from the repository:
uv run python evals/chaos_suite.py
```

Latest benchmark results (`uv run sidefx eval`):

| Scenario | What It Injects | Status | Duplicate Writes | Remote Writes | Receipt Accuracy |
|---|---|---|---:|---:|---:|
| `pre_commit_crash_and_timeout` | Pre-write timeout & crash across GitHub CLI, `git push` (`pre-receive`), and MCP proxy; plus HTTP 503 uncertain reconcile | PASS | **0** | 3/3 | — |
| `post_commit_response_loss` | Post-write timeout & crash before reply across GitHub CLI, `git push` (slow `post-receive`), and MCP proxy | PASS | **0** | 5/5 | — |
| `concurrent_duplicate_dispatch` | 4 concurrent OS worker processes racing on `sidefx wrap` with the same `action_id` | PASS | **0** | 1/1 | — |
| `payload_mutation_reused_id` | Modified arguments/command under an existing `action_id` across CLI `wrap` and `mcp-proxy` | PASS | **0** | 3/3 | — |
| `preflight_policy_enforcement` | Numeric cap (`amount > 50`), protected branch denylist (`main`), and email domain allow/deny rules through `mcp-proxy` | PASS | **0** | 2/2 | — |
| `session_receipt_ground_truth` | Mixed CLI + MCP session (`confirmed`, `reconciled`, `failed`, `unknown`) verified against remote server state (JSON & Markdown) | PASS | **0** | 5/5 | **100.0%** |

**Totals:** `6/6 passed` · `0 duplicate remote writes` · `100.0% receipt accuracy` · `13.1s total runtime`. These numbers cover the six scenarios above, not every server or command.

---

## Performance & Overhead

Representative single-run measurements from a git clone via `uv run python evals/benchmark.py` on macOS (`Darwin arm64`, Python 3.13.14, SQLite 3.53.1) with full durability enabled (`PRAGMA journal_mode=WAL`, `PRAGMA synchronous=FULL`, `PRAGMA fullfsync=ON`); exact timings vary by disk and OS:

| Operation | N | Median | p95 | Notes |
|---|---:|---:|---:|---|
| Journal `get_action` lookup | 300 | **~0.005 ms** | ~0.006 ms | Indexed SQLite read |
| Journal `begin_action` replay hit | 300 | **~0.011 ms** | ~0.012 ms | Hash check + cached status hit |
| Journal `begin_action` + `mark_confirmed` | 100 | **~8.0 ms** | ~8.2 ms | Two durable `fullfsync` WAL commits |
| MCP direct stdio baseline (`get_item`) | 80 | **~0.014 ms** | ~0.032 ms | Unwrapped local Python MCP server |
| MCP proxy read-only passthrough | 80 | **~0.033 ms** | ~0.058 ms | **~+0.02 ms** median overhead (no SQLite write) |
| MCP proxy mutating write-ahead (`create_item`) | 80 | **~8.0 ms** | ~9.9 ms | **~+8.0 ms** median overhead (preflight + 2 durable commits) |
| MCP proxy duplicate replay (`--deterministic-ids`) | 80 | **~0.044 ms** | ~0.18 ms | Answered from journal; zero upstream calls |
| CLI bare `/usr/bin/true` baseline | 20 | **~2.1 ms** | ~2.4 ms | Baseline process spawn |
| CLI `sidefx wrap` (new action) | 20 | **~69 ms** | ~78 ms | **~+67 ms** median overhead in this run, 70 to 90 ms in later ones (Python startup + WAL commits) |
| CLI `sidefx wrap` (replayed hit) | 20 | **~55 ms** | ~59 ms | Replayed from journal without spawning child |

Reproduce from a git clone on your own machine:

```bash
git clone https://github.com/1solomonwakhungu/sidefx.git && cd sidefx
uv run python evals/benchmark.py
uv run python evals/benchmark.py --json
```

---

## Architecture & Guarantees

- **Zero runtime dependencies:** Requires only Python `>=3.11` (`sqlite3`, `json`, `urllib`, `subprocess`, `hashlib`, `uuid`, `argparse`, `threading`, `http.server`). Fast startup, no native compilation, CI-tested on Python 3.11, 3.12, and 3.13.
- **Durable SQLite WAL journal (`src/sidefx/journal.py`):** Opens with `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=FULL` (plus `PRAGMA fullfsync=ON` on macOS), `UNIQUE (actor, target, action_id)`, attempt-fenced `BEGIN IMMEDIATE` state transitions, and owner-only POSIX permissions (`0700` directory, `0600` database, `-wal`/`-shm` sidecars, and `current-session`).
- **Read-only queries never mutate state:** `sidefx status`, `sidefx report`, and `sidefx reconcile --dry-run` open SQLite in strict read-only URI mode (`mode=ro`, `PRAGMA query_only=ON`).
- **Sanitized receipts & redacted errors:** ANSI escape sequences, BiDi/control characters, and Markdown link/heading injection payloads are stripped and code-fenced before rendering; inline URL credentials, query strings, token-like webhook path segments, `Bearer`/`Basic` tokens, and common `password`/`secret`/`api_key` pairs are redacted before persisting reply summaries or stderr error details. A target taken from a URL is redacted the same way, but a name you pass with `--target` is mostly stored as typed, so never put a secret in it. Pattern matching cannot catch every secret, so treat the journal as private.

---

## Comparison vs. Alternatives (2026)

Full interactive guide: [sidefx.harlo.dev/compare](https://sidefx.harlo.dev/compare)

| Tool / Approach | Cost & License | Runtime Footprint | Zero-LLM | Write-Ahead Idempotency & Preflight | Crash Reconciliation & Receipts | Best Fit |
|---|---|---|---|---|---|---|
| **sidefx (`v0.1.5`)** | **$0 / Free (MIT Open Source)** | Single local SQLite WAL file; Python `>=3.11` stdlib (`0` deps) | **Yes — 0 LLM calls** | Write-ahead SQLite claim before dispatch + `.sidefx.json` preflight (`-32001`) + payload-mismatch guard (`-32004`) | Read-only `git ls-remote` & GitHub REST reconcilers + `sidefx resolve` + read-only SQLite session receipts | Coding agents (`Claude Code`, `Codex`, `Cursor`) making external MCP/CLI writes that must not run twice |
| **Raw Claude Code / Codex hooks** | `$0` (built into harness) | Shell scripts per hook event; no durable state store | Yes (unless hook calls an LLM) | DIY — hooks do not maintain an atomic write-ahead journal or cross-process race lock | None built-in; cannot prove whether a timed-out remote write landed without external reconciliation | Formatting, linting, static blocklists, or wiring `sidefx hook claude-code` into `Stop` |
| **Temporal / durable execution frameworks** | OSS server (self-hosted ops) or paid Temporal Cloud | Server cluster + worker fleet + persistence DB + SDK workflow code | Yes (deterministic replay) | Strong durable activity execution across distributed workers, requires authoring SDK workflows | Workflow history replay for SDK activities; does not proxy arbitrary stdio MCP servers or ad-hoc `git`/`gh` CLI calls | Long-running backend microservices, multi-host sagas, and distributed workflow orchestration |
| **LangSmith / Langfuse observability** | Freemium / paid SaaS or self-hosted server stack | Cloud ingestion or Postgres/ClickHouse backend + tracing SDKs | N/A (traces LLM calls; evals may use LLM judges) | None — passive tracing records calls after the fact; does not block duplicate writes or enforce preflight caps | No crash reconciliation or remote state recovery; focused on prompt/token traces and eval dashboards | Prompt debugging, LLM latency/cost analytics, and model evaluation |
| **Manual `--dry-run` flags & retry scripts** | `$0` | Ad-hoc shell flags or custom wrapper scripts | Yes | Fragile — many tools lack `--dry-run` or idempotency keys; retry loops re-send after response-loss timeouts | Manual inspection only; no unified journal, payload-hash check, or session receipt | One-off human-supervised commands reviewed before execution |

### When NOT to use `sidefx`

- **Distributed multi-host workflows & sagas:** `sidefx` writes to a single local SQLite WAL file per workspace. Use **Temporal** (or a server-backed workflow engine) for cross-host workers and multi-day sagas.
- **Prompt tracing, token costs, or LLM evals:** `sidefx` makes `0` LLM calls and does not record prompts or completions. It stores a hash of each call's arguments, plus the first 1,000 characters of an MCP reply or the last error line. Pair it with **LangSmith** or **Langfuse** for model observability.
- **Local-only or read-only developer commands:** Do not wrap `git commit`, `pytest`, builds, or read-only queries (`sidefx wrap` adds roughly 70 to 90 ms per command).
- **Hands-free reconciliation for arbitrary SaaS APIs:** Built-in read-only reconcilers currently cover `git push` and GitHub issues, PRs, and comments. For Stripe, Linear, Slack, or custom webhooks, `sidefx` still blocks blind retries with `OUTCOME UNKNOWN` (`-32002`), but requires running `sidefx resolve --landed|--not-landed` after checking the remote API.

---

## Related Deterministic Agent Tools (`harlo.dev`)

`sidefx` is part of the [harlo.dev](https://harlo.dev) suite of zero-LLM, local-first safety and verification tools for AI coding agents:

- **[sidefx](https://sidefx.harlo.dev)** — Local SQLite WAL outbound effects journal, transparent stdio MCP proxy, CLI mutation wrapper, crash reconciler, and ground-truth session receipts.
- **[compact-ledger](https://compact-ledger.harlo.dev)** — Zero-LLM compaction memory that pins verbatim user rules, corrections, failing-test trajectories, and edit-thrash warnings across context compaction.
- **[handoff-verify](https://handoff-verify.harlo.dev)** — Deterministic, zero-LLM claim and scope verifier that checks AI agent transcripts and subagent handoffs against actual tool-call evidence.

<!-- mcp-name: io.github.1solomonwakhungu/sidefx -->
