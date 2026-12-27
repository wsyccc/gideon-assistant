# Gideon

**An AI-agent platform for a household, and the guardrailed software factory that builds it.**

Gideon turns a sentence ("is the network OK?", "put Friday's field trip on the family calendar", "remind me when the
car's free charging window ends") into a call to a **registered, verifiable capability** on Home Assistant, a Synology
NAS, Ubuntu services, a CalDAV family calendar, an Android phone or the home machines. Every model call goes through one
runner with a fixed **local-first fallback chain** (local Qwen → Codex → Claude, with a Gemini/agy consult leg) backed by
a **shared account pool**; every side effect goes through one **executor** with idempotent request ids and mandatory
read-back. The system itself is developed mostly by headless coding agents (Claude Code, Codex, Qwen Code, Antigravity)
dispatched from a backlog into fresh worktrees and fenced in by **code-enforced gates** — 16 hook events shared by four
agent CLIs, four git hooks, a hermetic test seal and self-hardening ratchets.

Measured in this repo: **~1,060 Python files / ~385k lines**, **~11,400 test functions in 429 test files**,
80 registered capabilities, 14 domain experts, 60 registered LLM call sites, 63 scheduled/resident jobs,
36 services, 152 feature cards, 355 design docs, 30 rules (25 machine-enforced).

> Names, accounts, addresses, IPs and all real data (progress log, backlog, knowledge cards, state, message
> fixtures) are placeholders: the owner is "Alex", family members "Sam" / "Mia", "Example School", `*.example` hosts.

**Language.** Gideon serves a Chinese-speaking family, so the *product* speaks Chinese to its users: chat replies, push
notifications, calendar titles, the keyword/intent parsers that read family messages, and the LLM prompts that produce
those replies are deliberately in Chinese (each such cluster is marked with an English comment). Everything
developer-facing — code, comments, docs, design notes, CLI/log/error messages, tests — is in English.

Deeper walk-through: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## At a glance

| | |
| --- | --- |
| Languages | Python 3.15 (~1,060 files, ~385k lines: `src/` ~143k, `services/` ~106k, `tests/` ~136k) · TOML config (57 files, ~10k lines) · SQL migrations (37 files, ~1.5k lines) · POSIX shell (12 files) · Node.js (one small APNs push server, ~0.7k lines) · one Home Assistant panel in plain JavaScript |
| Tests | ~11,400 `def test_` functions in 429 files (`tests/` 296, `services/**` 133); pytest + pytest-timeout; outbound-sealed |
| Core runtime deps | **none** for the executor, connectors and CLI — `pyproject.toml` has `dependencies = []`; standard library only (`tomllib`, `sqlite3`, `urllib`, `http.server`, `fcntl`, `subprocess`, `imaplib`, …) |
| Service deps | `langgraph` + its PostgreSQL checkpointer (multi-step flows), `pydantic` (checked model output), `model-accounts` (shared account pool), `local-llm` (local inference client), `lark-oapi`, `psutil`, `pypdf`, `pillow`; face recognition in a separate venv (`onnxruntime`, `insightface`) |
| State | PostgreSQL on the NAS (backlog, knowledge, findings, model tiers, message queue, flow checkpoints, secrets; numbered migrations), SQLite (executor receipts), JSON state dirs |
| Platforms | macOS (launchd), Ubuntu (cron, pm2, systemd), Synology DSM, Home Assistant OS, Android via ADB |
| Agent CLIs governed | Claude Code, Codex, Qwen Code, Antigravity (agy) — one hook implementation for all four |

## What it does

| Area | Examples |
| --- | --- |
| Home Assistant | entity state, scenes, room-aware TTS announcements ("say it in the room someone is in") |
| NAS / Ubuntu / hosts | RAID & backup health, container status, reverse proxy, fleet probes, software-upgrade scans with rollback |
| Network security | router device table, threat-feed matching, model-assisted triage of alerts |
| Family calendar | CalDAV writes with read-back, recurring series, school calendar sync, de-duplication against events other people created |
| School / mail watchers | class-feed, school-portal and Gmail watchers that push only *new* content, extract dates, offer calendar entries |
| Android automation | ADB / uiautomator-driven app flows on a spare phone, screenshot evidence, a supervisor agent for recovery |
| Car / EV | charging-session reminders, Tesla Fleet Telemetry ingestion (hardened Docker container + MQTT) |
| Deals & marketplace | read-only deal-forum digests, "cheapest actionable path to buy X", marketplace listing assistant |
| Chat front-ends | Lark/Feishu bots, a public MCP gateway with per-client allow-lists and a kill switch |

## Architecture

```mermaid
flowchart LR
  subgraph Front doors
    LB[Lark/Feishu bots<br/>services/feishu_bot]
    CLI[bin/gideon CLI]
    MCP[Public MCP gateway<br/>gideon.mcpgw]
  end
  LB --> GW[gateway.agent<br/>principal → toolpick → tool loop]
  CLI --> EX
  MCP -->|per-client allow-list| EX
  GW --> RUN[agents.runner.run_agent]
  GW --> EX[core.executor]
  RUN --> Q[Qwen tier<br/>local-llm client]
  RUN --> CX[Codex tier]
  RUN --> CL[Claude tier]
  Q -. consult when unsure .-> CS[consult chain<br/>Codex → agy/Gemini → Claude]
  CX --> POOL[(model-accounts pool<br/>accounts · quotas · reserve lines)]
  CL --> POOL
  EX -->|placement · status · identity · params<br/>request_id · mutex| H[connectors.*]
  H --> NODE[node/* scripts over SSH<br/>HA · NAS · CalDAV · Android]
  H --> V[verify = read back]
  V --> RC[(receipts · SQLite)]
  CFG[(config/*.toml registry)] --> EX
  CFG --> GEN[dev/gen.py → agent files + docs/generated]
```

**Lifecycle of a request** ("add Mia's field trip on Friday to the family calendar", sent in Lark):

1. `services/feishu_bot` receives the event. The speaker is the **authenticated principal** (Lark open_id → actor in
   `config/actors.toml`), never a name written in the text (`src/gideon/core/identity.py`).
2. `gateway/toolpick.py` narrows tool schemas to the top 8 capabilities for the question using code rules; the
   capability catalog is injected into every local-model call (`gateway/capcatalog.py`).
3. `gateway/agent.py` runs a bounded tool loop through `agents/runner.py` (local Qwen first). The model proposes
   `calendar.create_event`; the write's `request_id` = source message id + capability + normalized-args hash, so a phone
   resending the same message never writes twice.
4. `core/executor.py` checks placement → status → identity → params (missing → `needs_clarification`, never guessed) →
   idempotency → per-capability lock → handler → **verify** (`calendar_write.verify_create` fetches the event back over
   CalDAV and compares title and start).
5. The receipt lands in SQLite; the reply passes the "plain language" output gate (`plainout.py`) before it is sent.

## Tech stack

| Technology | How / why it is used here |
| --- | --- |
| **LangGraph** | Multi-step flows (mail triage, listing publication, dispatch, alerts, …) are graphs behind one adapter (`adapters/flowgraph.py`): bounded retries, checkpoints in PostgreSQL, and a flow chart in the design doc that a test compares with the code. |
| **Python 3.15, stdlib-first** | The core has zero third-party deps; `bin/gideon-python` refuses any interpreter but the repo `.venv` (no silent `python3` fallback — PATH versions differ per host). |
| **TOML registries** | `config/*.toml` (57 files) is the single source of truth for experts, capabilities, machines, actors, services, agent uses, model tiers, env keys; validated by `src/gideon/config.py`. |
| **PostgreSQL** (on the NAS) | Backlog, knowledge cards, findings, dispatch park marks, model tiers, secrets. A `psql` subprocess with SQL on stdin and dollar-quoted values (`dev/backlogdb.py`); optimistic `rev` concurrency, op-uid replay safety, an offline outbox, and three error classes (unreachable / unknown outcome / SQL error). Migrations in `src/gideon/dev/backlog_sql/`. |
| **SQLite** | Executor receipt store (`core/store.py`), deals raw store, idle-item store. |
| **pytest + pytest-timeout** | ~11.4k tests; a throw-away PostgreSQL cluster per session (`tests/pgtmp.py`); a `rule_fixture` marker ties tests to rules. |
| **git hooks** | `githooks/pre-commit`, `commit-msg`, `pre-push`, `post-commit`, installed by `bin/bootstrap`. |
| **Agent-CLI hooks** | `.claude/settings.json`, `.codex/hooks.json`, `.qwen/settings.json`, `.agents/hooks.json` all call `bin/gideon-dev hook <event>`. |
| **Claude Code / Codex / Antigravity CLIs** | Headless backends of the runner (`agents/claude.py`, `codex.py`, `agy.py`) and engines for dispatched dev sessions (`dev/devengine.py`, `dev/codexdev.py`). |
| **Local Qwen via `local-llm`** | OpenAI-compatible local inference on a GPU box; tool loops, sandbox and web search are delegated to the library (`agents/qwen_tools.py`, `gateway/llm.py`). |
| **`model-accounts` pool** | Account picking, quota board, reserve lines, cooldowns and output classification for Claude / Codex / agy (`agents/poolpick.py`, `poolclient.py`, `creds.py`). |
| **MCP over HTTP, OAuth 2 + PKCE** | `src/gideon/mcpgw/` — a stdlib `http.server` gateway exposing executor capabilities to external agents. |
| **Lark / Feishu** (`lark-oapi`) | Long-connection bots: chat front end, interactive confirm cards, one-tap kill switch, owner alerts. |
| **Home Assistant REST API** | Called *on* HA over SSH (`node/ha_api.py`) so the HA token never leaves HA. |
| **CalDAV / iCalendar** | `node/caldav.py`, `connectors/ics.py`, `vtimezone.py`, `calendar_recur.py`: writes, recurring series, VTIMEZONE fixes, read-back. |
| **IMAP** | Mail watchers (`connectors/gmail.py`, `services/gmail_watch`, `services/deals_watch`). |
| **ADB / uiautomator** | Android app automation and evidence screenshots (`services/android_checkin`, `connectors/muse*.py`). |
| **cron / launchd / pm2 / systemd** | `dev/deploy.py` installs `config/services.toml` jobs per host (39 cron, 16 launchd, 7 pm2, 1 manual) and detects drift; `dev/inventory.py` flags services without an owner. |
| **Docker Compose + MQTT** | Tesla Fleet Telemetry container with read-only FS, `cap_drop: ALL`, `no-new-privileges`, memory/CPU/pid limits, Mosquitto broker. |
| **Node.js** | A tiny self-hosted Bark push server speaking APNs over HTTP/2 with an ES256 JWT (`services/bark_server`). |
| **InsightFace / ONNX Runtime** | Local family-face recognition in an isolated venv (no 3.15 wheels → an approved exception to the venv rule). |
| **OSV advisories** | `dev/swscan*.py` scans Python envs / brew / apt across the fleet and matches advisories; a failing source is reported, never read as "no vulnerabilities". |

## Highlights

### 1. Shared AI tooling platform

- **One runner for every model call.** `src/gideon/agents/runner.py::run_agent` walks the chain `qwen → codex → agy →
  claude`. Each tier returns `ok / unavailable / failed / rate_limited / timeout / invalid_output` into
  `AgentResult.attempts`, and output is validated against a declared contract (`json` with required keys, `marker`,
  `text`). Call sites never pick a backend.
- **Local first, consult when unsure.** The local Qwen tier gets a `consult` tool (`agents/consult.py`,
  `CONSULT_CHAIN = ("codex", "agy", "claude")`): instead of handing the whole job to the cloud, the local model asks a
  cloud model to clarify jargon or search, under a consult cap and a wall-clock budget. Learned terms are written back to
  a glossary (`agents/glossary.py`), and everything sent out is scrubbed first.
- **Registered call sites.** All 60 LLM uses are declared in `config/agent_uses.toml` with `why_not_code`,
  `output_check` and `fallback`. `dev/agentuse.py` (AST scan) and `tests/test_agent_gate.py` fail the build if code
  spawns `claude`/`codex` directly or calls `run_agent` from an unregistered site; `dev/chainuse.py` blocks reaching the
  Qwen client while skipping the runner.
- **Shared account pool instead of per-tool logic.** Account selection, cooldowns, transcript/output classification and
  the quota board come from the shared `model-accounts` package (`agents/poolpick.py`, `poolclient.py`, `dev/quota.py`).
  Credentials are read-only from one source of truth (`agents/creds.py`: `SELECT`-only, `BEGIN READ ONLY`, never the
  refresh-token column — tests lock all three).
- **Model tiers as data.** `agents/modeltiers.py` resolves tier → backend + model + effort from a DB table on every call
  (edits apply without restart), with a cache and in-repo seed fallback that warn loudly.
- **Generated agent definitions.** `dev/gen.py` renders `.claude/agents/*.md` and `.agents/agents/*.md` for the 14
  experts, plus `docs/generated/capabilities.md`, from the registry; drift is a red test.

### 2. Developer productivity via AI automation

- **Backlog → dispatch → verified landing.** `bin/gideon-dev backlog intake '<request>'` splits a one-liner into a code
  item and a dependent ops item (`dev/intake.py`). `dev/dispatch.py` starts a fresh headless session *inside a dedicated
  worktree* for the owning expert (so its hooks and expert definitions actually load). `dispatch tick` starts work only
  when the host is idle, memory is available, an account is free and a cross-host lock is free; `drain` lets a host
  finish the current item and stop.
- **Verification by code, not by the agent's word.** After a session the dispatcher checks that the item is done, has a
  live-test evidence section, the tree is clean and the commit is on `origin/main` (`dev/pushgate.py` landing check);
  `dev/landcheck.py` re-judges file ownership of what landed from outside the session.
- **Rate-limit relay.** `dev/relay.py` reads `resetsAt` from the session transcript, sleeps in wall-clock chunks with
  zero probes until the reset, then `--resume`s the session. One relay per session (`flock`); it always terminates
  (done/block marker, no progress, auth failure, round limit). Works for Claude Code and Codex sessions.
- **Self-healing.** `dev/selfheal.py` classifies stuck items by code into REVIEW / TRANSIENT / DEPLOY / SESSION /
  AWAIT_LIVE / HUMAN, with a convergence gate (2 rounds without progress → stop) and a persistence gate before alerting
  a human.
- **Adversarial review.** `dev/review.py` reviews a diff with a different strong model (`REVIEW_CHAIN`: codex → agy →
  claude), caches verdicts by blob digest, and turns unreviewed code into "review debt" backlog items instead of
  blocking unattended sessions.
- **Engine choice from quota.** `dev/devengine.py` picks Claude or Codex for a dispatch from the pool's quota board;
  `reserved` comes from the pool (Gideon never hard-codes a threshold) and an unreadable `used_pct` is never treated as 0.
- **Coordinator bot.** `src/gideon/coord/` lets the system bot inspect the backlog and manage the dispatch queue from
  chat, like the main session does.

### 3. Guardrails & governance (enforced in code)

- **Executor invariants** (`core/executor.py`): writes require a `request_id`; replay returns the old receipt; the same
  id with different params is rejected; a failure before the side effect is `failed`, anything after is `unknown` and is
  **never retried automatically**; success only when `verify` reads the effect back. 42 of 44 write capabilities declare
  `verify` — the other two are `proposed` and cannot run. Config validation refuses `enabled` without recorded
  `verified` evidence and a `runs_on` placement.
- **Public MCP gateway** (`mcpgw/server.py`): fixed layer order — kill switch → IP rate limit → path allow-list → Origin
  → size → Bearer → token rate limit → profile → **per-client tool allow-list** → strict schema validation → executor.
  OAuth with PKCE, capped dynamic client registration, refresh-token rotation where replay revokes the whole token
  family; spending / vehicle-control / deletion capabilities can never be allow-listed; LAN-only bind; every rejection is
  audited. `mcpgw/killswitch.py`: a Lark button can only *close* the gateway (read back by probing for a 403); reopening
  needs the CLI on the server. `mcpgw/tokshape.py` diagnoses malformed tokens without ever logging any slice or hash.
- **Hook gates for four agent CLIs** (`dev/hooks.py`, 16 events): rules write gate (the session must have read
  `AGENTS.md`, `REVIEW_GUIDE.md`, the applicable rules and the owning feature card — read receipts store sha256), shell
  gate (`dev/shellgate.py`: hook bypass via `HUSKY=0` / `core.hooksPath`, exit-code-swallowing pipes, `pkill` by name…),
  main-session coordination gate (the interactive session may not edit code, it dispatches), domain gates, a background
  work gate for headless sessions (`dev/bggate.py`), a credential gate (`dev/credgate.py`), a non-dev-host write gate
  (`dev/machinegate.py`), and a deny ledger that turns repeated blocks into a backlog gap item (`dev/denyledger.py`).
  Every block message names the path that passes.
- **Git hooks.** `commit-msg` (`dev/commitgate.py`): code without tests or behaviour change without docs is rejected;
  paths claimed by another session can't be swept into a commit (`dev/claims.py`). `pre-push` (`dev/pushgate.py`): the
  full suite must be green, push-holds are respected, new env keys must be registered in `config/env_registry.toml`
  (`dev/envreg.py`), and runs are serialized per machine. `--no-verify`, `commit -n` and force-pushing main are blocked by the `pre-bash` hook (`dev/hooks.py`).
- **Hermetic test seal** (`tests/conftest.py`): sockets may only connect to loopback; `ssh/scp/rsync/curl/wget/claude/
  codex/agy/psql/pm2` subprocesses raise — except `psql` to a throw-away cluster's temp socket. A leaky test in a
  household system could really change the family calendar.
- **Secrets stay on their host.** HA calls run on HA; Gideon's own secrets live in a DB table with 0600 local caches and
  sha256 read-back (`secretstore.py`); text going to cloud models is scrubbed (`agents/creds.py::scrub`).
- **Self-hardening ratchets** (`dev/gatecheck.py`): rules can only get stricter (`rulestrength.py`), exemptions can only
  shrink unless a commit carries an `Exemption:` trailer (`exemptions.py`), and every machine rule keeps a
  deliberate-violation fixture (`fixtures.py`).

### 4. Data-informed / measurable

- **Receipts everywhere.** Executor receipts (SQLite), dispatch results, relay `events.jsonl`, deny ledgers, the MCP
  audit log, `llm_usage.jsonl` for local-model calls and `AgentResult.attempts` for every chain walk.
- **Quota & usage telemetry.** `services/ai_usage_exporter` serves host metrics and per-account 5-hour / 7-day quota
  usage (from the shared quota board) to Home Assistant sensors and the Claude Code statusline.
- **Cost governance.** Cloud reasoning effort is capped at `high` (`agents/poolpick.py`); automated work stops at the
  pool's reserve line; which accounts are open for
  automated work is the pool's answer, never a constant here.
- **Mutation probe.** `bin/gideon-dev mutate --file … --find … --replace … --test …` (`dev/mutate.py`) copies tracked
  files to a temp dir, applies one edit and proves the named test turns red ("has teeth").
- **Mistake book for distillation.** `agents/mistakebook.py` collects redacted examples from 6 automatic error signals
  (code exit gate rejected the local answer but a cloud tier passed, owner pushback, revised high-tier drafts, edited
  write drafts, degraded background tasks, stalled tool loops), ~18 % positive samples against forgetting, and a weekly
  cloud blind audit — training data for a later LoRA distillation of the local model.
- **Service health.** `dev/svchealth.py` alerts on "time since last success" per job (cron/launchd lines stamp
  automatically); logs and records ship to the NAS (`dev/logship.py`).

### 5. LLMs in production

- **Failure taxonomy.** Rate limit vs auth vs transient vs invalid output is classified by the pool
  (`agents/claude.py::classify_failure`); a Cloudflare 403 page is transient and never cools an account
  (`dev/quota.py`); account-level faults are separated from task faults (`agents/acctfault.py`) so one broken account
  does not park every backlog item.
- **5h / 7d windows.** The relay sleeps to the exact reset time from the transcript; dispatch reads each account's 7-day
  window before choosing an engine.
- **Budgets.** Interactive local calls are capped at 90 s and each consult step only gets the time left; truncation is
  not success; a truncated reasoning loop is retried once with "consult, don't guess".
- **Draft → review loop.** `agents/high.py`: Qwen drafts at high thinking, Codex/Claude review, comments go back, and
  only an explicit pass counts as reviewed.
- **Decisions in code around the model.** `gateway/escalate.py` escalates to a thinking tier on repeats/pushback;
  `gateway/srcprio.py` fetches high-priority sources *before* the model answers school questions; `doctor/` steps in
  when the owner is unhappy — answers first, then files a root-cause item.

### 6. Standards & practices

- **Rules as code.** One rule per file (`rules/<area>/<id>.md`, TOML front-matter); `enforcement = "machine"` rules must
  name their enforcing code and a `@pytest.mark.rule_fixture` test that catches a deliberate violation.
- **Feature cards.** 152 cards (`docs/features/<id>.md`) own code paths, design docs and tests;
  `bin/gideon-dev features which <file>` answers ownership; a reading budget keeps the required-reading pack small.
- **Design docs and generated docs.** 355 design docs in `docs/design/`; `docs/generated/` is rendered from config.
- **Knowledge & findings.** Verified lessons (`dev/knowledge.py`) and pitfall findings indexed by feature card are
  injected before an agent edits that code (`dev/findings.py`).
- **Review guide and entry docs.** `AGENTS.md` (navigation only), `REVIEW_GUIDE.md`, `docs/dev/workflow.md`.

### 7. Polyglot / versatility

Mostly Python (stdlib), plus SQL migrations, TOML registries, POSIX shell (hooks, Android automation scripts), Node.js
(APNs HTTP/2 server), Docker Compose, launchd/systemd/pm2 configs — integrating HA, CalDAV, IMAP, ADB, MQTT, OAuth, MCP
and four agent CLIs.

## Engineering practices

- **Testing.** ~11.4k tests; fake `ctx.run` for remote calls, a throw-away PostgreSQL per session, `PM2_HOME` pinned to
  `tmp_path`, git repo-selecting env vars cleared. On dev hosts a missing PostgreSQL *fails* instead of skipping (a
  skipped DB suite once let a broken migration through). Regression tests replay sanitised incidents and state their
  "red condition", checked with `mutate`.
- **Live verification is evidence, not a unit test.** A capability becomes `enabled` only with a recorded `verified`
  note from the real host.
- **Docs as code.** The commit gate requires doc/card updates for behaviour changes; generated files and doc sizes are
  checked in the suite.

## Repository layout

```
bin/            entry points (gideon, gideon-dev, gideon-mcp, gideon-python, gideon-venv, bootstrap)
config/         the registry: experts, capabilities, machines, actors, services, agent uses, model tiers, MCP, env keys…
src/gideon/
  core/         executor, identity, params, receipt store
  connectors/   capability handlers (HA, NAS, hosts, calendar, school, mail, android, tesla, deals…)
  node/         small scripts executed on target machines over SSH
  agents/       model runner, backends, account-pool glue, consult, high tier, mistake book
  gateway/      natural-language front door: tool picking, tool loop, source priority, escalation
  mcpgw/        public MCP gateway, kill switch, probes
  dev/          the development harness: hooks, gates, backlog, dispatch, relay, self-heal, review, deploy, fleet
  deals/ idle/ face/ doctor/ coord/ sessions/ invest/   domain modules
services/       36 resident watchers / bots / exporters (Lark bot, mail & school watchers, telemetry…)
rules/          one rule per file
docs/           features/ (cards), design/ (design docs), dev/ (workflow), generated/, ARCHITECTURE.md
tests/          unit / regression tests (services/* carry their own tests too)
githooks/       pre-commit, commit-msg, pre-push, post-commit
```

## Getting started

You need macOS or Linux, `git` and [pyenv](https://github.com/pyenv/pyenv). No Home Assistant, no accounts, no other machine.

```bash
git clone https://github.com/wsyccc/gideon-assistant && cd gideon-assistant
bin/bootstrap --standalone    # Python 3.15 .venv in this directory, nothing else
bin/gideon demo               # real capability calls against a pretend Home Assistant on 127.0.0.1
```

Then connect your own Home Assistant and, if you like, any OpenAI-compatible model server:

```bash
bin/gideon setup --name Jo --ha-url http://homeassistant.local:8123 --ha-token-file ~/.config/gideon/ha.token
bin/gideon setup --model-url http://127.0.0.1:11434/v1 --model qwen3:8b
bin/gideon ask "how warm is the bedroom?"
```

Step by step, and what does and does not work outside the author's house: [docs/dev/quickstart.md](docs/dev/quickstart.md).

To work on the code:

```bash
bin/gideon caps               # registered capabilities
bin/gideon-dev status         # repo / generated files / watchers overview
.venv/bin/python -m pytest -q # test suite, sealed: no network, no other machine
```

Tests that use PostgreSQL need local PostgreSQL binaries. The sibling packages `model-accounts` and `local-llm` are installed from
their public repositories, pinned in `requirements-runtime.txt`.

## Design decisions & trade-offs

1. **Unknown is a first-class outcome.** Once a side effect may have happened, Gideon reports `unknown` and never
   auto-retries; idempotent request ids make a *deliberate* retry safe. Costs some manual follow-up, prevents double
   writes to a family calendar.
2. **Local first, cloud as consultant.** The local model keeps the task and asks the cloud only for what it lacks —
   cheaper and more private than escalating at the first difficulty, at the price of time budgets and more orchestration.
3. **Code over prose.** If a rule can be checked by code it becomes a hook, gate or test; prose rules must justify
   themselves. Gates always print the passing path, and repeated blocks become backlog items instead of retries.
4. **Agents never verify themselves.** Done-ness, landing on `origin/main`, file ownership and review are judged by the
   dispatcher and by other models, from outside the session.
5. **Registry as the single source of truth.** Agent prompts, docs and placement come from `config/*.toml`; nothing
   generated is hand-edited, so the agents' picture of the system can't drift from the code.
6. **Stdlib-only core, one flow engine.** Multi-step flows use LangGraph through a single adapter; the executor, the
   connectors and the CLI use no framework and no ORM, which keeps a long-lived household system easy to run on four kinds of host; the
   trade-off is more hand-written plumbing (HTTP server, psql subprocess, OAuth).

## Related repos

- [gideon-assistant](https://github.com/wsyccc/gideon-assistant) — this repo.
- [model-accounts](https://github.com/wsyccc/model-accounts) — the shared account pool (accounts, quotas, reserve lines,
  failure classification) Gideon consumes for every cloud model call.
- [local-llm](https://github.com/wsyccc/local-llm) — the local inference service and client behind the Qwen tier (tool
  loop, sandbox, web search).
- [agent-dev-harness](https://github.com/wsyccc/agent-dev-harness) — the generic extraction of the agent dev pipeline;
  its ideas (gates, dispatch, relay, ratchets) also run Gideon's own dispatch. Docs here call it `dev-harness`; Gideon
  never imports it at runtime.

`bl-xxxxxxxx` references in the docs point to backlog items that are not included.
