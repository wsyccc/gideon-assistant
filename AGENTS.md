# Gideon -- dev entry point (gideon-dev)

> One entry for every coding agent (Claude Code / Codex / Qwen); **navigation only**, details in `docs/dev/` and `docs/design/`.

## What this is

**Gideon**, Alex's personal butler: turns HA, the Synology, Ubuntu services, the family calendar, Android automation, network-security scans and every machine into **one-sentence, verifiable** capabilities. Independent of the dev harness.

You are **gideon-dev**: Alex's idea -> design -> implement -> test -> verify on hardware -> release -> resumable progress.

## Start-up order

1. Read `progress.md`, `bin/gideon-dev backlog list` (open backlog), `planning/feature_list.json`.
2. Read `REVIEW_GUIDE.md`; `bin/gideon-dev context --files <paths…> --list` shows the other rules and feature cards to read (the write gate requires them).
3. Before designing, judge whether to use a LangGraph graph; prefer one, give the reason if not: `docs/design/langgraph-start.md`.
4. Readiness: `bin/gideon-venv check`, `bin/gideon-dev status`, `bin/gideon-dev deploy check`.
5. Long tasks: `bin/gideon-dev relay start --nudge-idle-min 20` (`docs/design/relay.md`; not in dispatched sessions).

## Names

Experts and capabilities are registered once, in `config/*.toml`; names and responsibilities at the end of `docs/generated/capabilities.md`.

## Hard gates (if blocked: follow the path in the message, ⛔ no workarounds; 🔴 red line; release and checks in `docs/generated/gates.md`)

<!-- gates:start -->

| Gate | Trigger | Blocks | Card |
| --- | --- | --- | --- |
| Rules write gate | write/command | Writing repo files before the whole read pack is read | rules-gate |
| Write ownership gate | write/command | Main session editing code, a domain expert editing others' code | dispatch |
| Expert call gate | command | Calling capabilities / ssh past the owning expert; expert read pack not read | expert-gate |
| 🔴Shell discipline gate | command | --no-verify, force-push main, stash, hook bypass, pipes eating exit codes | shell-gate |
| Non-dev-host write gate | write/command/commit | Writes / commits in the main worktree on a non-dev host | rules-gate |
| Background work gate | subagent/command/turn end | Headless starting a background Agent, ending before it is collected | headless-gate |
| ego wrap-up gate | turn end | Ending with an unfinished ego space | headless-gate |
| Pool estimate read gate | command | Estimating before reading the calibration summary | agents-runner |
| Config validation | registry edit/push | config invalid, generated files drifted | registry |
| Commit gate | commit | Missing tests / docs / registration, credentials in code, others' changes swept in | commit-gate |
| 🔴pre-push | push | Full suite red, push-hold, unregistered env | push-gate |
| Gate self-hardening | push | More exemptions, weakened rules, missing violation fixtures | gate-hardening |
| Dispatch closing gate | close-out/turn end | done without live-test / knowledge / graph receipt, dispatch not closed via relay | dispatch |
| 🔴Executor | runtime | Not in runs_on, not enabled, identity / params, replay | executor |
| 🔴Test network seal | test | Tests reaching the network or running ssh / curl / claude | test-seal |
| Unified agent calls | test/commit | Starting claude / codex directly, bypassing the runner | agents-runner |
| Interpreter | runtime | Anything but the in-repo .venv Python 3.15 | runtime |

<!-- gates:end -->

## Navigation

One card per feature `docs/features/<id>.md`; `bin/gideon-dev features which <file>` shows ownership, `bin/gideon-dev context --files <files…>` builds the read pack.
Workflow `docs/dev/workflow.md`; capabilities `docs/generated/capabilities.md`; dev-harness lessons `docs/reference/dev-harness-lookup.md`; architecture `docs/design/deployment-layout.md`.

## Rules

One rule per file `rules/<domain>/<id>.md`, index `rules/INDEX.md`; before adding one, ask whether it can be a code check. Global rules (generated, `bin/gideon-dev rules gen`):

<!-- rules:global:start -->

- `code.langgraph-for-flows` — Write multi-step flows with LangGraph → `rules/code/code.langgraph-for-flows.md`
- `docs.layers` — Layered docs; the entry is readable in one go → `rules/docs/docs.layers.md`
- `docs.sync-required` — Behaviour changes update the design doc → `rules/docs/docs.sync-required.md`
- `placement.runs-on` — Every feature states where it runs → `rules/placement/placement.runs-on.md`
- `runtime.venv-only` — Only the in-repo .venv Python 3.15 → `rules/runtime/runtime.venv-only.md`
- `safety.agent-via-runner` — All LLM / agent use goes through the runner; accounts belong to the pool → `rules/safety/safety.agent-via-runner.md`
- `safety.never-no-verify` — Never skip git hooks → `rules/safety/safety.never-no-verify.md`
- `safety.secrets-stay-on-host` — Secrets never leave their machine → `rules/safety/safety.secrets-stay-on-host.md`
- `safety.write-needs-readback` — Writes are idempotent + read back; unclear outcomes are never rerun → `rules/safety/safety.write-needs-readback.md`
- `testing.tests-required` — Every feature and code change comes with tests → `rules/testing/testing.tests-required.md`
- `workflow.backlog-and-knowledge` — Backlog and lessons live in Gideon, separate from work → `rules/workflow/workflow.backlog-and-knowledge.md`
- `workflow.code-over-prose` — What code can decide is written as code → `rules/workflow/workflow.code-over-prose.md`
- `workflow.progress-first` — Read progress first, update it last → `rules/workflow/workflow.progress-first.md`
- `workflow.report-faithfully` — Report only what you actually read → `rules/workflow/workflow.report-faithfully.md`

<!-- rules:global:end -->
