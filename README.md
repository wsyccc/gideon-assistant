# Gideon

A personal AI butler: one sentence ("is the network OK?", "put Friday's field trip on the family calendar",
"remind me when the car's free charging window ends") turns into a call to a **registered, verifiable capability**
on Home Assistant, a Synology NAS, Ubuntu services, a CalDAV family calendar, an Android phone or the home
machines — and the system itself is built by a **multi-agent development workflow fenced in by hard gates**.

> This is a public portfolio export of a private repository. Names, accounts, addresses, IPs and all real data
> (progress log, backlog, knowledge cards, state, message fixtures) were replaced or removed.

**Language.** Gideon serves a Chinese-speaking family, so the *product* speaks Chinese to its users: chat
replies, push notifications, calendar titles, the keyword/intent parsers that read family messages, and the LLM
prompts that produce those replies are deliberately in Chinese (each such cluster is marked with an English
comment). Everything developer-facing — code, comments, docs, design notes, CLI/log/error messages, tests — is
in English.

Python 3.15, standard library first (no web framework, no ORM); ~650 Python files, ~270 test files,
~120 feature cards, ~220 design docs.

## What it does

| Area | Examples |
| --- | --- |
| Home Assistant | entity state, scenes, room-aware TTS announcements ("say it in the room someone is in") |
| NAS / Ubuntu / hosts | RAID & backup health, container status, reverse proxy, fleet probes, software-upgrade scans with rollback |
| Network security | router device table, threat-feed matching, model-assisted triage of alerts |
| Family calendar | CalDAV writes with read-back, school calendar sync, de-duplication against events other people created |
| School / mail watchers | class-feed, school-portal and Gmail watchers that push only *new* content, extract dates, offer calendar entries |
| Android automation | ADB-driven app flows on a spare phone, screenshot evidence, a supervisor agent for recovery |
| Car / EV | charging-session reminders, Tesla Fleet Telemetry ingestion |
| Deals & marketplace | read-only deal-forum digests, "cheapest actionable path to buy X", marketplace listing assistant |
| Chat front-ends | Lark/Feishu bots, a public MCP gateway with per-client allow-lists and a kill switch |

## Architecture

```mermaid
flowchart LR
  U[Owner / family<br/>Lark bot · CLI · HA/Siri · MCP] --> GW[gateway<br/>intent → candidate experts → tool loop]
  GW --> RUN[agents.runner<br/>Qwen → Codex → Claude]
  GW --> EX[core.executor]
  EX -->|placement · status · identity · params<br/>request_id idempotency · lock| H[connector handler]
  H --> NODE[node scripts over SSH<br/>HA · NAS · Ubuntu · Android · CalDAV]
  H --> V[verify = read back]
  V --> RC[(receipt store)]
  CFG[(config/*.toml<br/>experts · capabilities · machines · actors · services)] --> EX
  CFG --> GEN[dev/gen.py → agent files, docs/generated]
```

**Capability registry.** Every expert, capability, machine, actor and background service is declared once in
`config/*.toml` and validated by `src/gideon/config.py`. A capability moves `proposed → disabled → enabled`; it can
only be `enabled` with recorded live verification (`verified`) and a `runs_on` placement. Agent prompt files
(`.claude/agents/`, `.agents/agents/`) and `docs/generated/` are generated from the registry, never hand-edited.

**Executor** (`src/gideon/core/executor.py`) is the single entry for side effects, in a fixed order:
placement → status → identity → params → idempotency → mutual exclusion → handler → verify (read-back).
- Identity comes only from the authenticated *principal* (Lark open_id, HA user, CLI user, MCP client tier);
  names in the text only decide *who is being talked about*, never who is speaking.
- `request_id` makes writes idempotent: replaying the same id returns the old receipt.
- A failure before the side effect is `failed`; anything after it is `unknown` and is **never** retried automatically.
- Write capabilities must declare a `verify` read-back; receipts are stored in SQLite.

**Model fallback chain** (`src/gideon/agents/runner.py`). Every LLM call goes through `run_agent`: local Qwen first,
then Codex, then Claude (plus a Gemini consult leg), with account pools, cool-downs, time budgets, and a scrubber
that masks secrets before anything reaches a cloud model. `tests/test_agent_gate.py` fails the build if code starts
`claude`/`codex` directly instead of via the runner, and every model use is registered in `config/agent_uses.toml`
with *why it can't be plain code*, its output check and its fallback.

**Development workflow** (`src/gideon/dev/`).
- `backlog` + `dispatch`: a backlog item is dispatched to a fresh git worktree where a headless coding agent for the
  owning domain expert implements it; the dispatcher then verifies the item is done, has a live-test evidence
  section, the tree is clean and the commit is on `origin/main`, before cleaning up.
- `relay`: babysits a long agent session, sleeps through rate limits and resumes it.
- `selfheal`: classifies stuck items (retry, back off, redeploy-and-read-back, or escalate to the owner), with
  convergence and circuit-breaker gates.
- `review`: adversarial review of a diff by another model; unreviewed code becomes "review debt" in the backlog.
- `mutate`: mutation probe — break the code on purpose and prove the tests turn red.

## Hard gates

| Gate | What it blocks | Where |
| --- | --- | --- |
| Rules write gate | Writing any repo file before reading AGENTS.md, REVIEW_GUIDE.md, the applicable rules and the feature card that owns the path (read receipts store sha256). One entry point for Claude Code, Codex, Qwen and agy hooks. | `dev/rules.py`, `dev/hooks.py`, `dev/bashwrite.py` |
| Main-session coordination gate | The interactive "main" session editing code — code changes are dispatched to a dev session of the owning expert. | `dev/mainsession.py`, `dev/domaingate.py` |
| Shell discipline gate | Bypassing git hooks, pipes that swallow exit codes, `pkill` by name, … | `dev/shellgate.py` |
| Commit gate (`commit-msg`) | Code change without tests; behaviour change without updating the feature card / design doc; missing card read receipts; committing paths claimed by another session. | `dev/commitgate.py`, `dev/claims.py` |
| pre-push | Any red test in the full suite; commits on push-hold; new env keys not registered in `config/env_registry.toml`; ratchets on rule strength, exemptions and rule fixtures; serialised so parallel sessions don't run the suite concurrently. | `dev/pushgate.py`, `dev/envreg.py`, `dev/gatecheck.py` |
| Test outbound seal | Tests opening non-loopback sockets or spawning `ssh`/`curl`/`claude`/`codex`/`pm2`/… (a leaky test could really change the family calendar). | `tests/conftest.py` |
| Never `--no-verify` | Any attempt to skip git hooks. | `rules/safety/safety.never-no-verify.md` |
| Interpreter | Anything but the in-repo `.venv` Python 3.15. | `bin/gideon-python` |

Rules live one per file in `rules/<area>/<id>.md` with TOML front-matter. `enforcement = "machine"` rules must point
at the code that enforces them and at a test that demonstrates a deliberate violation being caught
(`@pytest.mark.rule_fixture`). The guiding rule is *code over prose*: if it can be checked by code, it is.

## Testing approach

- Every feature has a card (`docs/features/<id>.md`) listing the paths it owns, its design docs and its tests;
  `bin/gideon-dev features which <file>` answers "who owns this file".
- Tests are hermetic: fake `ctx.run` for remote calls, a throw-away PostgreSQL in a temp dir for DB tests,
  `PM2_HOME` pinned to `tmp_path`, git repo-selecting env vars cleared.
- Regression tests replay real (here: sanitised) incidents; test comments state the "red condition" — which bug
  makes the test fail — and that is checked with `bin/gideon-dev mutate`.
- Live verification on the real host is not a unit test: it is recorded as evidence before a capability is enabled.

## Repository layout

```
bin/            entry points (gideon, gideon-dev, gideon-python, bootstrap)
config/         the registry: experts, capabilities, machines, actors, services, notify, ...
src/gideon/
  core/         executor, identity, params, receipt store
  connectors/   capability handlers (HA, NAS, hosts, calendar, school, mail, android, ...)
  node/         small scripts executed on target machines over SSH
  agents/       model runner and provider backends, account pools, consult, mistake book
  gateway/      natural-language front door: routing, tool loop, source priority
  dev/          the development harness: hooks, gates, backlog, dispatch, relay, review, deploy, fleet
services/       long-running watchers and bots (Lark bot, mail/school watchers, telemetry, ...)
rules/          one rule per file
docs/           features/ (cards), design/ (design docs), dev/ (developer workflow), generated/
tests/          unit / regression tests (services/* carry their own tests too)
githooks/       pre-commit, commit-msg, pre-push (installed by bin/bootstrap)
```

## Running it

```bash
bin/bootstrap                 # Python 3.15 .venv + git hooks
bin/gideon-venv check
bin/gideon caps               # registered capabilities
bin/gideon-dev status         # repo / generated files / watchers overview
.venv/bin/python -m pytest -q # full suite (hermetic; PostgreSQL-backed tests need a local postgres binary)
```

Real capabilities need the private side that is not in this export: SSH access to the home machines, secrets in
the owner's secret store, Lark apps, HA tokens, etc. The code paths, gates and tests run without them.

## Notes on naming

- `dev-harness`, mentioned throughout the docs, is the author's separate work-focused agent harness (published
  separately as *agent-dev-harness*). Gideon borrows its designs but never imports it at runtime.
- `bl-xxxxxxxx` references point to items in the private backlog database.
- Names of people, schools, places and merchants are fictional placeholders (Alex / Sam / Mia, Example School,
  Example City, Klasso, ...).
