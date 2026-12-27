# Gideon code rules and definition of done

> Read once per session before writing code. One line + a pointer each; size locked by `tests/test_doc_layers.py`.

## Iron rules

1. **What code can decide is written as code**, not prompt constraints on agents; agent call sites are registered (unregistered = red). -> `rules/workflow/workflow.code-over-prose.md`
2. **Reuse first**: existing connectors in `src/gideon/`, `node/` scripts, executor capabilities; evaluate free open source first. -> `rules/workflow/workflow.reuse-before-build.md`
3. **Decide the owning expert first, add one if none** (`docs/dev/add-expert.md`); the commit gate blocks missing ownership.
4. **Writes = idempotent + read back**; failure before the effect = failed, uncertainty after = unknown, ⛔ never rerun. -> `rules/safety/safety.write-needs-readback.md`
5. **Secrets never leave their machine.** -> `rules/safety/safety.secrets-stay-on-host.md`
6. **Every feature states where it runs** (capability `runs_on`, jobs in `config/services.toml`); default server, Rusty only when required. -> `rules/placement/placement.runs-on.md`
7. **Only the in-repo .venv Python 3.15**, entered via `bin/gideon-python`. -> `rules/runtime/runtime.venv-only.md`
8. **LLMs / agents only via `gideon.agents.runner`**; accounts belong to the pool; ⛔ never start claude / codex directly; always have a fallback. -> `rules/safety/safety.agent-via-runner.md`
9. **⛔ Never --no-verify**; a red hook means fix the error. -> `rules/safety/safety.never-no-verify.md`
10. **Before touching a production service, read its field notes and back up**: HA `/config/AGENT_NOTES.md`; check-ins `services/android_checkin/AGENT.md`; network scan `services/home_network_monitor/README.md`.
11. **Reusable lessons go into the repo** (design docs / rules / code comments), not an agent's private memory -- the next agent may be Codex or Qwen.

## Test hygiene

- Each test comment says which change turns it red; assert behaviour, not implementation; clocks / executor / LLM / remotes are injected fakes (seal in the root `conftest.py`).
- Fix bugs red-first; never edit assertions just to pass or skip tests.

## Definition of done (DoD)

1. Tests (normal / missing params / remote failure / replay / read-back mismatch); full suite green (`bin/gideon-python -m pytest -q`).
2. Changed `config/*.toml` -> `bin/gideon-dev gen`; changed `rules/` -> `bin/gideon-dev rules gen`.
3. New capability: enabled only after on-device verification with evidence in `verified`; writes read back; models via the runner with a fallback.
4. New job / placement: registered in `config/services.toml`, `deploy apply` run on the target, `deploy check` without drift.
5. Behaviour changed -> design doc (`docs/design/` or `docs/dev/`) updated; the entry layer gets one pointer line at most. Changes to an external message source state whether it could be processed twice.
6. `progress.md` records work / evidence / what needs Alex; `backlog done --evidence` has 「实测:<where it ran, what was seen>」 (live test; if impossible 「实测: n/a — 理由」, with the reason); new pitfalls in `knowledge/`.
7. Committed and pushed (pre-push green); other machines `git pull` if needed.
8. Graph use judged before design (`docs/design/langgraph-start.md`); done states 「用图:」/「不用图:」 (graph used / not used).

## Closing discipline (live verification wins)

- **Run what you changed where it really runs** (改什么就在它真运行的位置跑一遍); green unit tests are not closure. New regression locks need 红 / 绿两条记录 (a red and a green record; `bin/gideon-dev mutate` or a manual edit).
