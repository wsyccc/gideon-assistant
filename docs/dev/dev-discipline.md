# Development discipline (shared by gideon-dev and every domain expert)

> Design decision: when an expert's domain needs new or changed functionality, that domain expert changes the code;
> gideon-dev only handles general work. The required reading for a domain expert writing code is exactly the same as for
> gideon-dev, with nothing dropped.
> This file is the **single** development discipline: for every expert that can write code (`mode=development|specialist`),
> `bin/gideon-dev gen` generates the same pointer section to it in `.claude/agents/<id>.md` (`gen.DEV_SECTION`, identical
> text; the index pack has a 6KB cap, so only a pointer); the dispatch prompt (`dispatch.PROMPT` step 1) requires reading
> this file first. ⛔ Don't copy it into individual expert entries. Division of work and criteria: `docs/design/expert-dev.md`.

## Required reading

- `AGENTS.md` (dev entry, hard-gate table) and `REVIEW_GUIDE.md` (iron rules, definition of done)
- `rules/INDEX.md` global rules; for the files you will change run `bin/gideon-dev context --files <paths…>` to build the read pack (matching feature cards in `docs/features/`, path rules, open backlog items on those cards)
- The design docs referenced by the card's `design` (`docs/design/`) and `docs/dev/workflow.md` (an idea from chat to production)
- Graph check at the start, `docs/design/langgraph-start.md`: before designing, judge whether to use a LangGraph graph; prefer one, reuse the common parts first (done needs a 「用图:」/「不用图:」 receipt)
- `progress.md` (where things stand, what needs Alex) and `bin/gideon-dev backlog list` (open backlog)
- Knowledge cards: `bin/gideon-dev knowledge recall <keywords> --expert <yourself>` (also recall gideon-dev's general pitfalls)
- Dev handbook `docs/dev/runtime.md`, `docs/dev/placement.md`, `docs/dev/agents.md`, `docs/design/agents.md`, `docs/reference/dev-harness-lookup.md`

## Closing discipline

- Closure means verified live, not green unit tests: run whatever you changed where it really runs (「改什么就在它真运行的位置跑一遍」, the checked rule phrase): feed a hook a real payload, run a CLI on real data, watch a scheduled job actually run on its runs_on machine, really dispatch one item.
- Before exercising real paths that send things out (Bark / HA notifications / calendar writes), make sure the family won't be disturbed; writes go through the executor with a request_id and read-back.
- New or changed regression locks need both a red and a green record (「红 / 绿两条记录」): (1) put the bug back (bin/gideon-dev mutate or a manual edit) -> red; (2) fixed -> green. (2) without (1) doesn't count.
- The evidence for backlog done must contain a 「实测:<where it ran, what was seen>」 section; if live testing truly is impossible write 「实测: n/a — 理由」 (理由 = reason, >= 6 chars); otherwise it is rejected and dispatch verification records the missing live test.
- Always capture knowledge when closing: evidence states 「知识:knowledge/<yourself>/<slug>.md」 (write / update a card), or 「知识: 无新知识 — 理由」 (no new knowledge — reason) if there truly is none.
- New capabilities / scheduled jobs / feature cards first get an owning expert; if none fits, add an expert (experts.toml entry + survey of the official docs' full capabilities + a collector in catalog_collect.py (PREFIX + collect_<id> + refresh branch, one real catalog refresh/status run to persist a snapshot) + the gen-generated .claude/agents/<id>.md + knowledge/<id>/ + at least one feature card + clear owns/not_owns); the five steps are in docs/dev/add-expert.md.
- Models in code: local first; when the local model doesn't understand something (jargon / confusing material / can't find it / unsure), the runner's consult tool asks Codex -> agy -> Claude for that piece and the local model continues (`docs/design/agents-consult.md`); ⛔ never have the cloud do the whole task just for convenience; a call site disabling consults (`consults=0`) must state why.
- Solve with code first, use an agent only where code can't; agent call sites must register code_part/agent_part/why_not_code/output_check/fallback (config/agent_uses.toml); unregistered sites turn tests red and commits adding one need Agent-Use: <id>, see docs/design/agent-use-registry.md.
- Change only code in your own domain (changed path -> feature card -> the card's expert is you); other experts' / gideon-dev's code (dispatcher, gates, runner, shared libraries) is blocked by the write gate; split it off with `bin/gideon-dev backlog add --expert <owner> --auto`.

## Machine gates (same for everyone, ⛔ no workarounds)

The rules write gate / feature-card read budget / commit gate / dev-review / pre-push / forbidden-command gate / shell
discipline gate never look at which expert you are: for the same change set, the files the write gate requires when
dispatched to a domain expert = those required when dispatched to gideon-dev (locked by `tests/test_devmode.py`).
The dispatched-session steps (start with `backlog start`, split large work first, at most 3 dev-review rounds,
`backlog done` with live test / knowledge, relay done / block) live in `dispatch.PROMPT`, identical for gideon-dev and
domain experts except the domain section (`dispatch.DOMAIN_STEP`).
Failing process gates (round counting / defer / done gate / push / pre-push) are ⛔ not Alex's problem: follow the correct
path in the block message; when blocked, the dispatcher treats it as a process gate and automatically re-dispatches with
the original text, reporting only after 3 consecutive blocks (`docs/design/dispatch-selfheal.md` PROCESS row; round
limits in `docs/design/dev-review-rounds.md`).
