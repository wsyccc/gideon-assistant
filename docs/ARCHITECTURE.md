# Gideon architecture

A deeper companion to the [README](../README.md). Every section names the module that is the source of truth; the
per-feature design docs in `docs/design/` go further still.

- [1. Two halves](#1-two-halves)
- [2. The registry](#2-the-registry)
- [3. The executor](#3-the-executor)
- [4. The front door: gateway, bots and MCP](#4-the-front-door-gateway-bots-and-mcp)
- [5. Model calls: runner, consult and the account pool](#5-model-calls-runner-consult-and-the-account-pool)
- [6. The development pipeline](#6-the-development-pipeline)
- [7. Gates](#7-gates)
- [8. State and storage](#8-state-and-storage)
- [9. Placement and operations](#9-placement-and-operations)
- [10. Testing](#10-testing)

## 1. Two halves

| Half | What it is | Main packages |
| --- | --- | --- |
| **Runtime** | The assistant: front doors, model runner, executor, connectors, resident services | `gateway/`, `agents/`, `core/`, `connectors/`, `node/`, `mcpgw/`, `services/` |
| **Development harness** | The software factory that builds the runtime with coding agents | `dev/` (105 modules), `githooks/`, `rules/`, `docs/features/`, agent-CLI hook configs |

Both halves read the same registry and obey the same rules; for example the runtime's `run_agent` is also what the
harness uses for adversarial code review.

## 2. The registry

`config/*.toml` (57 files) declares everything once; `src/gideon/config.py` loads and validates it.

| File | Declares |
| --- | --- |
| `experts.toml` | 14 experts (one daily butler, one general developer, domain specialists for HA, NAS, Ubuntu, calendar, hosts, Android, deals, …) |
| `capabilities.toml` | 80 capabilities: `id`, `expert`, `kind` (read / write), `status`, `handler`, `verify`, `verified`, `runs_on`, typed `params` |
| `machines.toml`, `actors.toml` | hosts (and which are dev clones); people, their principals (chat ids, HA users, mail accounts) and permissions |
| `services.toml` | 63 scheduled/resident jobs with host, runner kind (cron / pm2 / launchd / manual), schedule, log, success criteria, max silence |
| `agent_uses.toml` | 60 LLM call sites, each with `code_part`, `agent_part`, `why_not_code`, `output_check`, `fallback` |
| `models.toml` | seed model tiers (tier → backend + model + effort); the live table is in the DB |
| `mcp_gateway.toml` | MCP server bind, limits, token TTLs and one tool allow-list per client profile |
| `env_registry.toml` | every env / out-of-code config key, with purpose, example and consequence if unset |

Capability lifecycle: `proposed` (no implementation, never runs) → `disabled` → `enabled`. Validation refuses
`enabled` without a `verified` note (live evidence) and a `runs_on` placement, and refuses a write capability without a
`verify` read-back.

`dev/gen.py` renders from the registry: Claude Code subagent files (`.claude/agents/<expert>.md`), Antigravity expert
cards (`.agents/agents/<expert>.md`) and `docs/generated/capabilities.md`. `gen --check` and the suite fail on drift.

## 3. The executor

`src/gideon/core/executor.py` is the only path to a side effect. Order of one call (documented in the module and not
to be reordered):

```mermaid
flowchart TD
  A[capability exists & enabled<br/>runs_on includes this host] --> B[principal → actor<br/>actor may issue commands]
  B --> C[params normalized per registry<br/>missing → needs_clarification]
  C --> D{write?}
  D -- yes --> E[request_id required<br/>store.begin: replay → old receipt<br/>same id, other params → rejected]
  E --> F[per-capability flock]
  F --> G[handler]
  D -- no --> G
  G -- BeforeEffectError --> X[failed]
  G -- other exception --> U[unknown — never auto-retried]
  G -- ok --> H{write?}
  H -- yes --> V[verify: read back] --> R[succeeded only if read-back confirms]
  H -- no --> R2[succeeded]
```

- **Identity** (`core/identity.py`): the speaker comes only from the authenticated principal; names in the text only
  decide who is being talked *about*. Mail senders are identified by account, never by display name or signature.
- **Params** (`core/params.py`): typed normalization ("tomorrow" and `2026-10-18` hash the same), enums from the registry.
- **Receipts** (`core/store.py`, SQLite): every call has a receipt with status, params hash, result and verify evidence;
  `recover()` turns receipts left `running` by a crash into `unknown` (writes) or `failed` (reads). Handlers use the store for their own dedupe and rate limits.
- **Handlers** live in `connectors/`; they call remote machines through an injectable `ctx.run`, usually running a small
  script from `node/` over SSH so secrets stay on the target host (`node/ha_api.py` runs on HA with HA's own token).

## 4. The front door: gateway, bots and MCP

**Gateway** (`src/gideon/gateway/`)

- `agent.py`: one assistant turn — model picks tools → executor runs them → results fed back → reply. Bounded by
  `MAX_ROUNDS` and a deadline; beyond that it says honestly that the job wasn't finished. Write `request_id` = source
  message id + capability + normalized-args hash.
- `toolpick.py`: per-question tool picking (top 8 by domain keyword rules in `config/toolpick.toml`), so the local model
  sees a small schema set; `capcatalog.py` injects a short "what Gideon can do" catalog into every local call.
- `srcprio.py`: for school questions, code fetches the high-priority sources (teacher messages / portal cache, school
  calendar, family calendar) and hands the model a priority-annotated context.
- `escalate.py`: repeat / pushback / reply-after-"can't do it" → escalate to a thinking tier, decided by code.
- `expertask.py`: when a question exceeds the butler's tools, a registered specialist investigates **read-only** and the
  result returns to the original thread.

**Bots** (`services/feishu_bot/`): long-connection Lark bots — the family chat assistant, a system bot for alerts and
coordination (`src/gideon/coord/`), interactive confirm cards. All family-facing text goes through `plainout.py`
(conclusion / what happened / what you need to do, line-capped).

**Public MCP gateway** (`src/gideon/mcpgw/`, design `docs/design/public-mcp.md`). A pure-function core
`Gateway.handle(Req) -> Resp` (tested directly) behind a thin `http.server` shell:

```
kill switch → IP rate limit → path allow-list → Origin → body size → routing
/mcp: Bearer → token rate limit → profile → tool allow-list → strict param validation → executor
```

- OAuth authorization code + PKCE, capped dynamic client registration, 1 h access tokens, 30-day refresh tokens rotated
  on use (replay revokes the token family), passphrase lockout after repeated failures.
- One tool = one executor capability; a tool whose capability isn't enabled is invisible. Config validation forbids
  allow-listing spending, vehicle-control, deletion or internal capabilities.
- Unauthorized responses reveal no tool list or version; every rejection is audited; bursts of 401/403 alert the owner.
- Kill switch (`killswitch.py`): a Lark card can only close the gateway; the close is itself an executor write whose
  read-back probes the local gateway for a 403. Reopening requires `bin/gideon-mcp resume` on the server.
- `probe.py` runs a daily public probe; `tokshape.py` explains bad-token 401s using only secret-free shape features.

## 5. Model calls: runner, consult and the account pool

```mermaid
sequenceDiagram
  participant C as caller (registered in agent_uses.toml)
  participant R as runner.run_agent
  participant Q as Qwen (local-llm)
  participant K as consult chain
  participant X as Codex / Claude
  participant P as model-accounts pool
  C->>R: AgentTask(prompt, expect, tools, priority)
  R->>Q: chat (budget_s, effort, catalog injected)
  Q-->>K: consult("what does X mean?") [≤3, scrubbed]
  K-->>Q: answer (Codex → agy → Claude)
  Q-->>R: output / invalid / rate_limited / timeout
  alt local tier failed or output invalid
    R->>P: pick account for codex
    R->>X: codex exec (throwaway CODEX_HOME)
    X-->>R: output or classified failure
    R->>P: finish(outcome) — cooldown / limit / auth
    R->>X: claude -p (if still failing)
  end
  R-->>C: AgentResult(ok, data, backend, attempts[])
  R->>R: mistakebook signal? (redacted append)
```

- **Contract** (`agents/base.py`): `expect = json | marker | text`; for JSON the last parseable object with the required
  keys wins. Invalid output falls through to the next tier rather than being "fixed up".
- **Tool tiers**: `none` / `read` / `write` / `search`. With tools, the Qwen tier delegates to the `local-llm` agent loop
  (allow-list, cwd sandbox, output and wall-clock caps); the search tier never lets cloud tiers swap in their own search.
- **Consult** (`agents/consult.py`): `MAX_CONSULTS = 3` per task, each step gets only the time left; going over moves
  the task up the chain (`consult_limit`).
- **High tier** (`agents/high.py`): Qwen drafts at high thinking, Codex/Claude review, revisions go back; only an
  explicit pass counts.
- **Accounts** (`agents/poolpick.py`, `poolclient.py`, `creds.py`, `acctfault.py`): Gideon injects host
  slots (DB client, notifier, secret fetch) into the shared `model-accounts` package and asks it per task for an
  account; switching, cooldowns, reserve lines and output classification are the pool's job. Model orders per
  call site are derived from the tiers in `poolpick.py::SITE_TIERS`; an undefined order DMs the owner and resumes after the reply.
- **Credentials** are read from one DB source with a `SELECT`-only, read-only transaction, cached as 0600 files and
  refreshed hourly or on auth failure; Codex never reads the refresh-token column.
- **Gates**: `tests/test_agent_gate.py` and `dev/agentuse.py` (no direct agent spawns, every `run_agent` site
  registered), `dev/chainuse.py` (no direct local-model client use outside the runner).

## 6. The development pipeline

```mermaid
flowchart LR
  I[owner request] --> IN[backlog intake<br/>feature + ops items]
  IN --> BL[(backlog DB)]
  BL --> T[dispatch tick<br/>idle · memory · account · lock]
  T --> W[fresh worktree<br/>dispatch/&lt;id&gt;]
  W --> S[headless session<br/>--agent &lt;expert&gt;]
  S -- rate limit --> RL[relay: sleep to resetsAt, --resume]
  RL --> S
  S --> PUSH[commit-msg + pre-push gates]
  PUSH --> V{dispatcher verifies<br/>done · evidence · clean · on origin/main · ownership}
  V -- ok --> CL[clean worktree, notify]
  V -- stuck --> SH[selfheal classify]
  SH -- REVIEW/TRANSIENT/DEPLOY/SESSION --> T
  SH -- HUMAN --> OWN[plain-language card to owner]
  PUSH -.-> RV[dev-review: second model<br/>review debt if missing]
```

- **Intake** (`dev/intake.py`): "add X to HA" becomes a code item for the developer expert and an ops item for the
  domain expert that depends on it, so ops waits until the code has landed.
- **Dispatch** (`dev/dispatch.py`, design `docs/design/dispatch.md`): one item at a time per host, each in its own
  worktree under the state dir (branch cut from `origin/main`), so concurrent sessions never sweep each other's files.
  Starting the session *in* the repo is what makes the expert definitions and hooks load. Blocked marks are shared across
  hosts through a DB table (`dev/dispatchpark.py`).
- **Engines** (`dev/devengine.py`, `dev/codexdev.py`): Claude Code or Codex chosen from the pool's 7-day quota view.
- **Relay** (`dev/relay.py`): transcript-driven sleep until the rate-limit reset, then `--resume`; one relay per session;
  yields if someone resumes the session by hand; terminates on done/block markers, no progress, auth failure or round
  limit; strips parent `CLAUDE_CODE_*` env so the child isn't treated as nested.
- **Self-heal** (`dev/selfheal.py`, design `docs/design/dispatch-selfheal*.md`): code-only classification; convergence
  gate (two rounds with no commits or no decrease in findings → stop and report) and persistence gate (report a
  transient fault once, only after it persists).
- **Review** (`dev/review.py`): a different strong model reviews the diff; verdicts are cached by a digest of
  `{path: mode:blob}`; uncovered code files become review-debt items rather than blocking commits.
- **Landing check** (`dev/landcheck.py`, `dev/pushgate.py landed`): the dispatcher re-judges ownership of everything the
  session landed, outside the session's own hooks.
- **Knowledge** (`dev/knowledge.py`, `dev/findings.py`): verified lessons and pitfalls are stored in the DB, cached
  locally, and injected by the pre-write hook when an agent touches code owned by the matching feature card.
- **Doctor** (`src/gideon/doctor/`): when the owner is unhappy with an answer, code detects it, the doctor answers first,
  then files a root-cause item; when that item closes, a finding must be registered.

## 7. Gates

All agent-side gates share one implementation, `bin/gideon-dev hook <event>` → `src/gideon/dev/hooks.py`, wired into
four CLIs:

| CLI | Config | Events used |
| --- | --- | --- |
| Claude Code | `.claude/settings.json` | SessionStart, PreToolUse (Bash, Write/Edit, Agent/Task), PostToolUse (Read, Edit), Stop |
| Codex | `.codex/hooks.json` | SessionStart, PreToolUse, PostToolUse, Stop |
| Qwen Code | `.qwen/settings.json` | SessionStart, PreToolUse, PostToolUse |
| Antigravity | `.agents/hooks.json` | session start, pre, post, stop (camelCase protocol adapted in `dev/agyhooks.py`) |

| Gate | Module | Blocks |
| --- | --- | --- |
| Rules write gate | `dev/rules.py`, `dev/bashwrite.py` | writing a repo file (incl. via shell) before reading the required pack; receipts are sha256-keyed |
| Feature cards / reading budget | `dev/features.py` | code not covered by a card; a required pack over budget |
| Shell discipline | `dev/shellgate.py` | hook bypass (`HUSKY=0`, `core.hooksPath`, `GIT_CONFIG_*`), exit-code-swallowing pipes, `pkill`/`killall` by name, … |
| Dead commands | `dev/hooks.py` | `--no-verify`, `commit -n`, force-push to main |
| Main-session coordination | `dev/mainsession.py`, `dev/domaingate.py` | the interactive session or a domain expert editing code it doesn't own |
| Expert required reading | `dev/expertgate.py` | running a capability or SSH-ing to a host before reading the expert pack / usage card |
| Background work | `dev/bggate.py` | headless sessions leaving background work unattended |
| Credentials | `dev/credgate.py` | new code reading/writing credential-shaped files directly |
| Non-dev host | `dev/machinegate.py` | edits on hosts that should only `git pull --ff-only` |
| Deny ledger | `dev/denyledger.py` | 3rd block in a session → "stop and report"; 5th → files a backlog gap item |
| Commit (`commit-msg`) | `dev/commitgate.py`, `dev/claims.py` | code without tests; behaviour without docs; committing another session's claimed paths |
| Pre-push | `dev/pushgate.py`, `dev/envreg.py`, `dev/gatecheck.py` | red tests, push-held commits, unregistered env keys, ratchet violations; serialized per host |
| Config validation | `src/gideon/config.py` | enabled without verified / runs_on; write without verify |

Self-hardening (`dev/gatecheck.py`) compares the merge-base with HEAD: rules can't be deleted or weakened from `machine`
to `judgment` (`rulestrength.py`), exemptions can't grow without an `Exemption:` trailer (`exemptions.py`), and
deliberate-violation fixtures can't silently disappear (`fixtures.py`).

## 8. State and storage

| Store | Holds | Access |
| --- | --- | --- |
| NAS PostgreSQL, schema `gideon` | backlog, knowledge, findings, catalog, model tiers, dispatch park, secrets, domain data | `psql` subprocess, SQL on stdin, `rev` optimistic concurrency, op uids for replay safety, offline outbox (`dev/backlogdb.py`); migrations `dev/backlog_sql/` |
| SQLite | executor receipts; deals raw data; idle items | `core/store.py`, `deals/raw.py`, `idle/store.py` |
| State dir (`~/.local/state/gideon`) | dispatch/relay state, cooldowns, caches, ledgers | JSON / JSONL, 0600 where sensitive, atomic writes, `flock` |
| NAS logs | all service logs and long-lived records, monthly files | `dev/logship.py`, driven by `services.toml` and `records.toml` |

DB writes distinguish **unreachable** (nothing written), **unknown outcome** (maybe written; replay with the same op uid
is safe) and **SQL error** (refused) — the same `failed` vs `unknown` discipline as the executor.

## 9. Placement and operations

- Every capability and job names where it runs (`runs_on`, `host`); `rules/placement/placement.runs-on.md`.
- `dev/deploy.py` installs per-host jobs: a single marker block in the crontab (backed up first), one launchd plist per
  job (reloaded only on change), pm2 ecosystems; retired jobs are moved aside, never deleted.
- `dev/inventory.py` lists every cron line, launchd agent, pm2 process and systemd user unit and flags anything without
  an owner; `dev/svchealth.py` alerts on "time since last success".
- `dev/fleet.py` probes each dev host (python, venv, psql, adb, agent CLIs) into `docs/generated/fleet-capabilities.json`.
- `dev/swscan*.py` scans software across hosts, matches OSV/static advisories, and fixes Python packages to the advisory's version with a self-check, rolling back to a snapshot on failure (`swscan_fix.py`).
- `dev/pm2lock.py` shares a pm2 mutation lock with the sibling harness by file protocol (no import).

## 10. Testing

- Paths: `tests/` (296 files) and `services/**/test_*.py` (133 files), ~11,400 test functions.
- **Outbound seal** (`tests/conftest.py`): loopback-only sockets; `ssh scp rsync curl wget claude codex agy psql pm2`
  blocked as subprocesses, except `psql` to a throw-away cluster's temp socket.
- **Throw-away PostgreSQL** (`tests/pgtmp.py`): one cluster per session; on dev hosts a missing PostgreSQL fails rather
  than skips.
- **Environment pinning**: backlog in file mode, `PM2_HOME` under `tmp_path`, git repo-selecting variables cleared
  (they once let a test push junk commits from a worktree).
- **Rule fixtures**: `@pytest.mark.rule_fixture("<rule id>")` tests that show a deliberate violation turning the check
  red; found statically by AST scan.
- **Mutation probe**: `bin/gideon-dev mutate` proves a named test fails when the code is deliberately broken.
- **Test hygiene** (`dev/testhygiene.py`): static scan for new holes in test files.
