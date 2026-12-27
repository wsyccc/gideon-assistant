# Delegating to an expert session: `bin/gideon-dev ask`

> When the domain coordination gate (`docs/design/domain-gate.md`) stops the main session or another expert
> session from running write capabilities / SSH to managed hosts itself, its message points here.
> Logic: `src/gideon/dev/ask.py`.

## Why not `gideon.agents.runner`

`runner.run_agent` means "use a model for one task and get a structured result" (`expect=json/marker/text`, no
tools by default, falling back Qwen → Codex → Claude). `ask` is different: it starts a Claude Code session with an
**expert identity** -- loading `.claude/agents/<expert>.md` (owns / not_owns / knowledge / discipline), the
rules-gate hooks and the expert's own Bash/Read permissions -- so it works like a real specialist rather than a
bare model fed text. That is the same kind of operation as `dispatch.py` starting `gideon-dev` sessions and
`relay.py` resuming them, so it also bypasses `runner` and is listed in `ALLOW` of `tests/test_agent_gate.py`
(reason: "expert session, not a model task").

`auto` order can be changed online (`model-panel.md`).

## How it runs (`ask.ask(expert, task, ...)`)

1. Check that `expert` is registered in `config/experts.toml`; otherwise fail without spawning (saves an account).
2. Locate the `claude` executable (`which(claude_bin, "CLAUDE_BIN")`, as in `agents.claude`).
3. The account layer uses the same pool flow as `runner` tier 3: `AskAuth` (a `SessionAuth` subclass, site `gideon/dispatch`, category `claude`)
   gets a ticket with `flow_start` (account / env / model picked by the pool) and on rate limit / auth failure reports `flow_report` so the pool switches accounts; ⛔ no local account order / credentials / cooldowns. Config dir
   `<state dir>/agents/claude-home/ask/<account>` (separate from `ClaudeBackend`'s
   `claude-home/<account>` and dispatch's `claude-home/dispatch`).
4. Run `claude -p --agent <expert> --permission-mode auto <task>` in `cwd` (default repo root `C.REPO_ROOT`).
   No `ISOLATION` (that is for runner's bare-model tasks; its `--setting-sources ""` stops `--agent` from
   resolving, see below) -- tool permissions default to the frontmatter of `.claude/agents/<expert>.md`.
   With `ask(..., tools=..., allowed_tools=...)` the argv becomes `--tools <v> --strict-mcp-config --mcp-config
   '{"mcpServers":{}}' [--allowedTools <v>] --permission-mode dontAsk --permission-prompts none`, overriding the
   frontmatter -- callers without request_id / idempotency protection use this to pin the session read-only.
   `--tools` only covers built-in tools and cannot disable MCP tools from account / project config (knowledge
   card `claude-tools-empty-keeps-mcp`), so the override branch always clears MCP explicitly; it never adds
   `--setting-sources` (that would drop the expert definition too). `gateway.say` (see the `say` card) passes
   only `tools="Read,Grep,Glob"` (no Bash at all; live data goes through code calling the executor, not a
   command pattern as the read-only boundary). `allowed_tools` stays available for precisely allowing a command
   class later; pitfalls in knowledge card `claude-tools-plus-allowedtools-scopes-bash`.
5. Rate limit (`gideon.dev.quota.BANNER_RE`) → cool the account until reset and try the next one. Auth failure →
   force one re-read of the source of truth (the token may have just rotated); unchanged → cool that fingerprint
   for 6 hours. Failures unrelated to the account (empty output / other) → report without switching. A crashed
   child (timeout, executable vanished) is recorded as a failure and never raises out of `ask()`.
   At most `max_attempts` (default 4) tries per task.
6. Success: the stdout of `claude -p` (the expert's final answer, verbatim) is saved to `<state dir>/ask/<id>.md`
   (expert / time / task / answer); `AskResult.path` returns the path. Failure: `AskResult.ok=False`, `detail`
   lists how far each account got (`"claude_all: rate limited; claude: auth failed | account=claude ..."`),
   nothing is saved.

`ask` is a single synchronous Q&A, not a long watched session -- no relay idle-nudge loop. The caller (CLI /
another expert session) decides whether to retry or wait after rate limits / all accounts exhausted.

## CLI

    gideon-dev ask <expert> --task-file F [--timeout SEC] [--claude-bin NAME]

The whole `--task-file` content is passed verbatim (not a summary -- the expert has no other context). Success
prints the answer to stdout and the saved path to stderr; failure prints `detail` to stderr and exits 1.

## Limits

- Synchronous and blocking: the caller (usually another Claude Code session) waits for the expert session to
  finish. Unlike dispatch ("fire and forget, relay watches"), `ask` has no background mode; `--timeout` caps it.
- No post-run verification: `ask` only relays the task and the answer. If the task is a write / SSH operation,
  the expert session does its own live verification and read-back per `safety.write-needs-readback`.
- **Success vs. banner is heuristic** (`_looks_like_bare_banner`): a real rate-limit / auth banner is the *only*
  output of that `claude -p` round and starts at the first character. The rule is "the regex matches at the very
  start", not length -- a banner with a full timezone name reaches 70+ chars, longer than many short answers.
  Residual risk: an answer that opens with "Failed to authenticate ..." (rare -- real answers have a lead-in)
  would be treated as an account problem and rerun on another account.
- **Account-switch safety**: a child **timeout** (it may already be acting remotely; outcome unknown) → report
  failure, never rerun the task on another account. A child that **never started** (executable vanished; nothing
  happened) → switching is safe.

## Tests

`tests/test_ask.py`, fake subprocesses / fake store only: unregistered expert does not spawn; missing `claude`;
no setup-token never falls back to login; rate limit switches and cools; auth failure cools by fingerprint;
exhausted accounts report detail; timeout reports without switching; a failed spawn does not escape `ask()`;
short real answers / long banners with timezone names / answers mentioning similar wording with context are all
classified correctly; result file / dir are 0600 / 0700; success saves the verbatim answer; CLI output / exit
codes; `argv_for` `tools` / `allowed_tools` combinations (no override by default; `tools` adds
`--permission-mode dontAsk`; `allowed_tools` is passed verbatim to `--allowedTools`).

## Knowledge receipt

Build-vs-buy: a pure in-repo rule, nothing external fits; written in-house (`knowledgereceipt.py`, a few dozen
lines). Writable sessions (empty `tools`) get an automatic suffix: "`knowledge recall` first, write a card at the
end, put a receipt on the last line" (`knowledgereceipt.task_suffix`). After the answer, `receipt_problem` looks
for `知识:knowledge/<expert>/<slug>.md` (the card must exist in that expert's dir) or
`知识: 无新知识 — <reason ≥6 chars>` (protocol markers 知识 = knowledge, 无新知识 = no new knowledge; kept verbatim). Missing → `AskResult.knowledge_problem`
is set, `complete=False`, CLI exits 3 ("incomplete"). Read-only sessions (`tools=…`, e.g. `gateway.say`) cannot
write cards and are not checked. dispatch verification uses the same rule (`NO_KNOWLEDGE`, repairable by resume),
see `docs/design/dispatch-repair.md`. Locked by `tests/test_knowledgereceipt.py`.

## Engines

`--engine auto|agy|claude` (CLI default auto; Python `ask()` default claude): auto follows the time windows in `engine_prefs.toml` (claude first inside the window, agy first outside it). Criteria: `agy-dev-ops.md`.
