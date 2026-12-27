# Unified agent calls (gideon.agents.runner) and Gideon's own model accounts: pool interface (cont.: tool permissions, usage and machine gates)

> Pages: [main page](agents.md). Split out of the main page (each docs/design page is <= 8KB).

## Tool permissions (`AgentTask.tools`, default `none`)

| tools | Used for | codex | claude |
| --- | --- | --- | --- |
| `none` | Analysis where all evidence is in the prompt (parsing spoken notes) | Same as `read` (cwd is an empty dir), plus shell tools off | `--tools ""` |
| `read` | Investigations that read files themselves (patrol alert triage, cwd = evidence dir) | Permission profile `gideon_read`: minimal system read set `:minimal` + cwd read-only + codex's own install dir read-only; temp dirs (except ancestors of cwd) explicitly `deny`; no network | `Read,Grep,Glob` + `--permission-mode dontAsk --permission-prompts none` |
| `write` | Tasks that change things (e.g. a future check-in supervisor) | Built-in `:workspace` (writes only cwd), no network | Bash/Read/Edit/Write/Grep/Glob |
| `device` | Device-operation supervisor (check-in supervisor): runs adb, reads parent docs, writes run-data dirs outside cwd | Built-in `:danger-full-access` (sandbox off: adb to localhost:5037 / LAN, writes `~/services/...`) | write's tool set + `--permission-mode dontAsk --allowedTools Bash,Read,Edit,Write,Grep,Glob` (no human approval: in-set actions auto-allowed) + one `--add-dir` per `task.add_dirs`; never bypassPermissions |
| `inspect` | Read-only investigation (`sysbot-agent.md`) | `gideon_read` + add_dirs read-only + deny_paths + images; no network | Read/Grep/Glob (no Bash) + `--add-dir` + Read denies |

- **device tier**: under `claude -p` the `write` tier has no permission mode, so Read outside cwd and every Bash need approval, and no approver = denied (the root cause of a failed check-in hand-off). device is only for device supervisors; `read_only` is False for device; argv / permission profiles of read / none / write are unchanged (locked by `tests/test_agents.py`).
- **The read tier cannot read outside cwd**: under `-p` Claude needs authorization to read outside the working dir, and `dontAsk` + no responder = always denied. Codex uses a permission profile (`default_permissions` + `[permissions.gideon_read.filesystem]`, available since 0.151); verified with `codex sandbox -P` on mac (seatbelt) and server (bubblewrap): only cwd readable, `~/.ssh` and home unreadable, writes and network denied. ⚠ Platform semantics differ: on Linux an ancestor's `deny` overrides a child's `read`, so ancestors of cwd are never denied, and runner's default cwd sits under the state dir, not /tmp. System files like `/etc` stay readable (`:minimal` is required; without it commands do not start).
- Neither backend **loads account extensions**: claude `--strict-mcp-config --mcp-config '{"mcpServers":{}}' --setting-sources ""`; codex uses a throwaway CODEX_HOME (no MCP / plugins / hooks / AGENTS.md; `auth.json` is only a symlink to the copy the pool delivers), with apps / browser / computer use / plugins / multi-agent / web search / image tools disabled; shell subprocesses inherit only core env vars.
- Claude uses Gideon's own config dir `<state dir>/agents/claude-home/<account>/` (session transcripts / settings only, ⛔ no credentials: the token goes only through
  the child env the pool provides; never `~/.<account>`); `base.py` strips the `CLAUDE_CODE_*` / API keys etc. injected by
  the parent session (kept isolated).

## Usage

```python
from gideon.agents.runner import AgentTask, run_agent

r = run_agent(AgentTask(name="netsec-triage", prompt=prompt, expect="json", required_keys=("verdict", "summary")))
if r.ok:
    use(r.data)          # r.backend = the tier that actually did the work
else:
    fallback()           # a fallback is mandatory; r.summary() looks like "qwen:unavailable → codex:rate_limited → claude:ok"
```

CLI: `bin/gideon agent status` (whether each tier / account is usable: available / disabled / cooling as the pool says, first 8 chars of the fingerprint;
never shows token values; no model calls; `gideon agent sync` was removed, credentials don't live in Gideon), `bin/gideon agent run --name … --prompt-file … --keys a,b --tools read --cwd <dir>`.

## What each host needs

The account pool runs only on friday (self-installing and self-upgrading); every machine goes through the pool MCP
(`10.0.1.9:8766`, address from the account table, key from a 0600 file, see `pool-client.md`), and credential files are
delivered to each machine by friday's fleet-push (account table `fleet.machines.<machine>.push`).

- **server / rusty / MacBook**: `codex` / `claude` executables present and the pool reachable is enough; ⛔ no more
  `dev_harness_token` in `~/.pgpass` (credentials don't go through the NAS DB). MacBook away from home can't reach the
  pool = temporarily no account (back off and retry, ⛔ never guess an account locally).
- New host: executables + pool key file + a `push` line for it in the account table.

## Migration and rollback

The old paths (dev-harness's `codex_auto`, `account-failover`, `~/.<account>/.oauth-token`, Gideon's `Creds` reading tokens from the NAS DB) are **not kept as a
fallback**: pool unreachable = "temporarily no account", and callers have their own fallback. Problems get fixed in the
interface layer (`poolclient` / `poolcodex` / `poolflow`).

## Why not an MCP server

Moved to `sysbot-agent.md` (how the read-only investigation agent gets Gideon capability data).

## Machine gate

`tests/test_agent_gate.py` scans `src/ services/ bin/ githooks/` (test files and .md excluded):
- spawning claude / codex as an executable, calling them directly in shell, or hitting inference APIs directly -> red (exceptions only in ALLOW, with a reason and backlog id);
- **calls or paths to `codex_auto` / `account-failover` / `acme_auto` (dev-harness repo paths) / `claude-token-pull` / `account-token` in runtime code -> red** (Python: names and non-docstring strings in the AST, comments and docstrings excluded; other scripts skip comment lines). Current exceptions: the check-in supervisor `alex_agent.py` and the retired shared-housing group monitor `util/llm.py`.

## Current users

- Photo backup (`services/photo_backup`): `tools="none"`.
- Network patrol alert triage (`services/home_network_monitor/triage.py`): `tools="read"`, `cwd=` an isolated evidence dir prepared by the program (only allowlisted log copies; no private keys / env).

## Qwen tool loop

- Default 16 steps (`AgentTask.max_steps`), default 60s wait per bash call (`cmd_timeout_sec`), overall limit `timeout_sec`; all configurable per task.
- A bash timeout **does not kill the command**: it keeps running, a job id is returned and the model keeps waiting with `job_wait` (a killed check-in flow would post twice).
- `Attempt.detail`: logs may be truncated (tail kept), but the failure reason (step cap / overall limit) is always complete at the end; alex_agent logs each tier's failure reason.
- Phone supervisor `SUPERVISOR_CHAIN=qwen→codex→claude`: calls runner tier by tier; before phase 1 reruns on a new tier it first checks on the phone whether the post already went out (`moments_check.py`).

### Evaluation: replace the home-grown run_loop with the local_llm tool loop / Pi?

- **Since replaced**: once the v0.5.0 Pi tier landed, `run_loop` was deleted. Earlier reasoning for waiting:
- `local_llm.agent.toolloop.run` (v0.2.0) has configurable `max_steps` and `budget_s`, enough for read/write; but tools ran **synchronously** in the caller's process with no "don't kill on timeout, hand back job_wait" semantics, so the device tier (multi-minute check-in flows) would have lost the "never kill the flow" protection.

## Level high

`AgentTask.level`: `normal` = chain unchanged; `high` = `high.py::run_high`: Qwen (`think=xhigh`, background budget) drafts -> only Codex->Claude review (opinions only, tools=none) -> the review text goes back to Qwen to revise -> review again.
Passes only when verdict is exactly `pass`; at most `MAX_ROUNDS` rounds (only wrong conclusions / destructive actions / hard-rule violations block, everything else is just counted); non-convergence is reported honestly as `unconverged`; all reviews failing or Qwen unavailable never count as a pass. `scrub_for_cloud` runs before anything goes to the cloud; family / child content also goes through review (`sensitive` / `local_only` were removed).
Graph version: `agents-high-graph.md`. Log `<state dir>/agents/high.jsonl`. User: the Feishu system bot (last section of `notify-feishu.md`).
