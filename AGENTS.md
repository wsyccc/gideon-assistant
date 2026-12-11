# Gideon -- dev entry point (gideon-dev)

> One entry for every coding agent (Claude Code / Codex / Qwen); **navigation only**, details in `docs/dev/` and `docs/design/`.
> ⛔ Before writing repo files, the rules write gate requires reading this file, `REVIEW_GUIDE.md`, applicable rules and matching feature cards (`docs/features/`).

## What this is

**Gideon**, Alex's personal butler: turns HA, the Synology, Ubuntu services, the family calendar, Android automation, network-security scans and every machine into **one-sentence, verifiable** capabilities. Independent of the dev harness (no imports, never writes its DB or backlog).

You are **gideon-dev**: Alex's idea -> design -> implement -> test -> verify on hardware -> release -> resumable progress.

## Start-up order

1. Read `progress.md`, `bin/gideon-dev backlog list` and `planning/feature_list.json`.
2. Read `REVIEW_GUIDE.md`; run `bin/gideon-dev context --files <paths…> --list` for the rules and cards to read.
3. Readiness: `bin/gideon-venv check`, `bin/gideon-dev status`, `bin/gideon-dev deploy check`.
4. Long tasks: `bin/gideon-dev relay start --nudge-idle-min 20` (`docs/design/relay.md`; not in dispatched sessions).

## Names

gideon (daily butler) · gideon-dev · gideon-ha · gideon-nas · gideon-ubuntu · gideon-calendar · gideon-hosts · gideon-android. Registered only in `config/*.toml`, generated into `.claude/agents/` and `docs/generated/capabilities.md`.

## Hard gates (if blocked: follow the path in the message, ⛔ no workarounds)

| Gate | Blocks | Card |
| --- | --- | --- |
| Rules write gate | Writing repo files (incl. shell) without the read pack | `docs/features/rules-gate.md` |
| Feature cards / budget | Uncovered code, pack over budget, card not read | `docs/features/feature-cards.md` |
| Forbidden commands | `--no-verify`, `commit -n`, force-push main | `docs/features/rules-gate.md` |
| Shell discipline | Hook bypass, pipes eating rc, pkill by name, `jobs -p`, prose backticks | `docs/features/shell-gate.md` |
| Main-session coordination | Main session or other domains editing code (dispatch instead) | `docs/features/dispatch.md` |
| Commit gate | No tests, behaviour change without card / doc, no card receipt | `docs/features/commit-gate.md` |
| pre-push | Any red test; push-held commits; queues local sessions | `docs/features/push-gate.md` |
| Config validation | enabled without verified / runs_on, writes without verify | `docs/features/registry.md` |
| Executor | Wrong runs_on, not enabled, bad identity / params, request_id replay | `docs/features/executor.md` |
| Test network seal | Tests reaching the network or running ssh / curl / claude | `docs/features/test-seal.md` |
| Unified agent calls | Starting claude / codex directly instead of the runner | `docs/features/agents-runner.md` |
| Interpreter | Anything but the in-repo .venv Python 3.15 | `docs/features/runtime.md` |

## Navigation

One card per feature `docs/features/<id>.md`; `bin/gideon-dev features which <file>` shows ownership, `bin/gideon-dev context --files <files…>` builds the read pack (for Qwen).
Workflow `docs/dev/workflow.md`; capabilities `docs/generated/capabilities.md`; dev-harness lessons `docs/reference/dev-harness-lookup.md`; architecture `docs/design/deployment-layout.md`.

## Rules

One rule per file `rules/<domain>/<id>.md` (TOML frontmatter), index `rules/INDEX.md`. Before adding one, ask whether it can be a code check (`workflow.code-over-prose`). Global rules (generated, ⛔ don't hand-edit; `bin/gideon-dev rules gen`):

<!-- rules:global:start -->

- `docs.layers` — Layered docs; the entry is readable in one go → `rules/docs/docs.layers.md`
- `docs.sync-required` — Behaviour changes update the design doc → `rules/docs/docs.sync-required.md`
- `placement.runs-on` — Every feature states where it runs → `rules/placement/placement.runs-on.md`
- `runtime.venv-only` — Only the in-repo .venv Python 3.15 → `rules/runtime/runtime.venv-only.md`
- `safety.agent-via-runner` — All LLM / agent use goes through the runner: Qwen -> Codex -> Claude → `rules/safety/safety.agent-via-runner.md`
- `safety.never-no-verify` — Never skip git hooks → `rules/safety/safety.never-no-verify.md`
- `safety.secrets-stay-on-host` — Secrets never leave their machine → `rules/safety/safety.secrets-stay-on-host.md`
- `safety.write-needs-readback` — Writes are idempotent + read back; unclear outcomes are never rerun → `rules/safety/safety.write-needs-readback.md`
- `testing.tests-required` — Every feature and code change comes with tests → `rules/testing/testing.tests-required.md`
- `workflow.backlog-and-knowledge` — Backlog and lessons live in Gideon, separate from work → `rules/workflow/workflow.backlog-and-knowledge.md`
- `workflow.code-over-prose` — What code can decide is written as code → `rules/workflow/workflow.code-over-prose.md`
- `workflow.progress-first` — Read progress first, update it last → `rules/workflow/workflow.progress-first.md`
- `workflow.report-faithfully` — Report only what you actually read → `rules/workflow/workflow.report-faithfully.md`

<!-- rules:global:end -->
