<!-- Generated: run bin/gideon-dev gen after editing config/gates.toml. Do not edit by hand. -->

# Gate table (generated from config/gates.toml)

Now 17 gates, 47 checks (15 of them queued to be merged / moved: bl-0c8716ed, bl-2dd5bce3, bl-2e03afc8, bl-dc144eb5, bl-e6d37591, bl-ea5f26a6, bl-eba47ab3, bl-ef55d893). 15 gates once all are done. 🔴 = safety red line, ⛔ never trimmed. See line counts with `bin/gideon-dev gate list` (⛔ not written into generated files: any gate code change would need a new gen); doc `docs/design/gates.md`.

| Gate | Trigger | Blocks | Release | Card |
| --- | --- | --- | --- | --- |
| Rules write gate | write / command | Writing repo files before the whole read pack is read | Read the pack with `bin/gideon-dev context --files <files…>`, then write | `rules-gate` |
| Write ownership gate | write / command | Main session editing code, a domain expert editing others' code | Main session: `backlog intake` + `dispatch`; domain session: split off with `backlog add --expert <owner> --auto` | `dispatch` |
| Expert call gate | command | Calling capabilities / ssh past the owning expert; expert read pack not read | Hand it to the owner with `bin/gideon-dev ask <expert>`; read the pack with `bin/gideon-dev expert context --expert <id>` | `expert-gate` |
| 🔴 Shell discipline gate | command | --no-verify, force-push main, stash, hook bypass, pipes eating exit codes | Rewrite the command as the block message says; ⛔ no rephrasing around it | `shell-gate` |
| Non-dev-host write gate | write / command / commit | Writes / commits in the main worktree on a non-dev host | Edit on a dev host or in a dispatch worktree; read-only investigation unaffected | `rules-gate` |
| Background work gate | subagent / command / turn end | Headless starting a background Agent, ending before it is collected | Wait synchronously with `run_in_background: false`; end only after background tasks finish | `headless-gate` |
| ego wrap-up gate | turn end | Ending with an unfinished ego space | finish this session's space as the message says | `headless-gate` |
| Pool estimate read gate | command | Estimating before reading the calibration summary | Read the calibration summary first, as the message says | `agents-runner` |
| Config validation | registry edit / push | config invalid, generated files drifted | Fix config, then `bin/gideon-dev gen` | `registry` |
| Commit gate | commit | Missing tests / docs / registration, credentials in code, others' changes swept in | Add tests / docs / registration / use a graph; if truly unneeded write `Tests:` / `Docs-Sync:` / `Design-Eval:` / `Knowledge:` / `Flowgraph:` `n/a — <reason>`; others' changes: `git restore --staged` | `commit-gate` |
| 🔴 pre-push | push | Full suite red, push-hold, unregistered env | Fix the red; for a hold push only the part before it, as the message says; rc 75 = wait timed out, push later; ⛔ --no-verify | `push-gate` |
| Gate self-hardening | push | More exemptions, weakened rules, missing violation fixtures | If really needed write `Exemption:` / `Rule-Downgrade:` in the commit message (say who approved); add the rule_fixture sample | `gate-hardening` |
| Dispatch closing gate | close-out / turn end | done without live-test / knowledge / graph receipt, dispatch not closed via relay | Add live test / knowledge / 「用图:」 or 「不用图:」 to the evidence; relay done / block as the dispatch prompt says | `dispatch` |
| 🔴 Executor | runtime | Not in runs_on, not enabled, identity / params, replay | Fix per the refusal reason; unclear outcome = unknown, ⛔ no rerun | `executor` |
| 🔴 Test network seal | test | Tests reaching the network or running ssh / curl / claude | Fake ctx.run for remotes; on-device verification goes into progress.md | `test-seal` |
| Unified agent calls | test / commit | Starting claude / codex directly, bypassing the runner | Call `gideon.agents.runner.run_agent` instead | `agents-runner` |
| Interpreter | runtime | Anything but the in-repo .venv Python 3.15 | Always enter via `bin/gideon-python`; new machine: `bin/gideon-venv ensure` | `runtime` |

## Rules write gate(`rules-write`)

- `unread` read pack has files unread / changed after reading(`src/gideon/dev/rules.py::unread`)
- `shell-write` write targets of shell commands pass the write gate too; blocked when an in-repo target can't be recognized(`src/gideon/dev/hooks.py::bash_pre_write`)

## Write ownership gate(`coord`)

- `main-code` main session (and Codex / Qwen without a dev credential) writing code directories(`src/gideon/dev/hooks.py::coord_gate`)
- `domain-foreign` domain dev session writing another expert's code / registry entries(`src/gideon/dev/devmode.py::foreign_files`)
- `role-forge` writing session role records (roles under .rules-gate)(`src/gideon/dev/hooks.py::role_path_hit`)
- `role-forge-shell` shell text naming role records / git clean -x deleting the gate dir too(`src/gideon/dev/hooks.py::forges_role`)
- `token-forge` a non-main session touching main-session tokens / ledger(`src/gideon/dev/mainsession.py::forges_token`)

## Expert call gate(`expert-call`)

- `domain-coord` calling another expert's capability / ssh writes to its machine(`src/gideon/dev/domaingate.py::violation`) -- to be merged: bl-2e03afc8
- `expert-reading` domain operation before the expert read pack is read(`src/gideon/dev/expertgate.py::violation`) -- to be merged: bl-2e03afc8

## Shell discipline gate(`shell`)

- `dead-command` --no-verify / commit -n / force-push main(`src/gideon/dev/hooks.py::_bash_violation`) -- to be merged: bl-e6d37591
- `stash` creating a stash (sessions share the stash stack)(`src/gideon/dev/hooks.py::_stash_creates`) -- to be merged: bl-e6d37591
- `discipline` hook bypass / pipes eating exit codes / pkill / jobs -p / prose backticks(`src/gideon/dev/shellgate.py::violation`)

## Non-dev-host write gate(`machine`)

- `write` before a write(`src/gideon/dev/machinegate.py::blocked`)
- `commit-leg` git commit in pre-bash(`src/gideon/dev/hooks.py::_commit_target_root`) -- to be merged: bl-eba47ab3
- `precommit` githooks/pre-commit backstop(`src/gideon/dev/machinegate.py::precommit_check`)

## Background work gate(`headless`)

- `bg-agent` background Agent in headless (background Bash only warns)(`src/gideon/dev/bggate.py::decide_pre`)
- `bg-stop` ending the turn with background tasks running(`src/gideon/dev/bggate.py::decide_stop`)

## ego wrap-up gate(`ego-stop`)

- `ego-stop` unfinished ego space (belongs to the work project, not Gideon)(`src/gideon/dev/egogate.py::decide_stop`) -- to be merged: bl-0c8716ed

## Pool estimate read gate(`calib`)

- `calib-gate` pool estimate read gate (the pool project's own)(`src/gideon/agents/poolpick.py::calib_gate_run`) -- to be merged: bl-0c8716ed

## Config validation(`config`)

- `load` config.load validation + regenerating / drift(`src/gideon/dev/gen.py::generate`)

## Commit gate(`commit`)

- `tests` code change without tests(`src/gideon/dev/commitgate.py::judge`)
- `docs-surface` behaviour surface changed without docs(`src/gideon/dev/commitgate.py::judge`) -- to be merged: bl-ea5f26a6
- `docs-card` card-owned code changed without card / docs(`src/gideon/dev/commitgate.py::cards_without_docs`) -- to be merged: bl-ea5f26a6
- `owner` new capability / card / service without an owning expert(`src/gideon/dev/commitgate.py::expert_ownership_problems`) -- to be merged: bl-ef55d893
- `agent-use` new agent call site unregistered / without Agent-Use(`src/gideon/dev/commitgate.py::agent_use_problems`)
- `chain` model order exception unregistered (incl. the registry itself, removals)(`src/gideon/dev/commitgate.py::chain_problems`)
- `cred` 🔴 added lines read / write credentials directly / log them(`src/gideon/dev/credgate.py::problems`)
- `design-eval` new design lacks a build-vs-buy evaluation(`src/gideon/dev/commitgate.py::design_eval_problems`)
- `knowledge` expert code changed without knowledge / feature card(`src/gideon/dev/commitgate.py::knowledge_sync_problems`)
- `claims` staged paths changed by another session(`src/gideon/dev/claims.py::foreign`)
- `langgraph` new / largely changed multi-step flow not using flowgraph(`src/gideon/dev/flowcheck.py::verdict`)

## pre-push(`push`)

- `env` new env key / out-of-code config unregistered(`src/gideon/dev/envreg.py::check`)
- `hold` push-held commits would be carried to origin(`src/gideon/dev/pushgate.py::gate`)
- `lock` per-machine serial lock (rc 75 on timeout)(`src/gideon/dev/pushgate.py::prepush_lock`)
- `suite` full suite (incl. card coverage / read budget / generated drift / doc size / this table's reconcile)(`src/gideon/dev/pushgate.py::prepush`)

## Gate self-hardening(`self-hardening`)

- `exemptions` exemptions may only shrink(`src/gideon/dev/exemptions.py::check`) -- to be merged: bl-dc144eb5
- `rule-strength` rule strength may only rise(`src/gideon/dev/rulestrength.py::check`) -- to be merged: bl-dc144eb5
- `fixtures` machine rules need a deliberate violation fixture(`src/gideon/dev/fixtures.py::check`) -- to be merged: bl-dc144eb5
- `enforced-run` enforced_by tests really ran(`src/gideon/dev/enforcedrun.py::check`) -- to be merged: bl-dc144eb5

## Dispatch closing gate(`done`)

- `live-test` done evidence needs valid live-test / knowledge sections(`src/gideon/dev/backlog.py::live_test_problem`)
- `flow-receipt` feature / bug touching flow code lacks the 「用图 / 不用图」 receipt(`src/gideon/dev/flowcheck.py::done_problem`)
- `relay-stop` Codex dispatch session stopping without relay done / block(`src/gideon/dev/codexgate.py::stop`)
- `review-debt` review debt (runs after commit-msg passes; records only)(`src/gideon/dev/review.py::staged_debt`) -- to be merged: bl-2dd5bce3

## Executor(`executor`)

- `execute` runs_on / status / identity / params / replay / read-back(`src/gideon/core/executor.py::Executor.execute`)

## Test network seal(`test-seal`)

- `seal` loopback sockets only, subprocess denylist(`conftest.py`)

## Unified agent calls(`agent-runner`)

- `runner-only` repo-wide scan for direct claude / codex call sites(`tests/test_agent_gate.py`)

## Interpreter(`runtime`)

- `venv` exit 3 when unresolved / wrong version(`bin/gideon-python`)
