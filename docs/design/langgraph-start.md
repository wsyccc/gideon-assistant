# Judging at start of work: LangGraph or not

> Home page `docs/design/langgraph-flows.md` (rules, adapter, side effects and checkpoints, tests); this page = the step at the start of each item + two machine gates.
> Criteria code `src/gideon/dev/flowcheck.py`; pointers in AGENTS.md "开工顺序" (start-of-work order), REVIEW_GUIDE definition of done, `gen.DEV_SECTION`, step 1 of the dispatch task brief.

## Judge at start (before design, once per item)

1. Flows this item writes / heavily changes: ≥3 steps and one of (1) branching on results (2) fallback tier switching (3) retry / repair loop (4) waiting for Alex's decision (5) resume from breakpoint → **use a graph**.
   Prefer a graph where possible; when unsure, use one (most flows should).
2. Check the inventory first (`langgraph-inventory.md` use a graph / `langgraph-inventory-2.md` don't): follow an existing row; else judge by 1 and add a row.
3. Reuse the common parts first, ⛔ no parallel versions (table below = `flowcheck.KIT`, same in the dispatch brief, reconciled by test).
4. No graph: single call + readback, gates / validators, CLI / rendering / thin shells, plain for-loops without cross-round state — write one sentence of reason and give it at done.

## Common parts index

| Common part | Module | Doc | When |
| --- | --- | --- | --- |
| generic decision node | `decidegraph` | `docs/design/decide-graph.md` | waiting for Alex to tap: card → interrupt → claim → re-check → execute |
| escalation fallback subgraph | `agents/ladder` | `docs/design/langgraph-ladder.md` | the program can't: tier-by-tier model picks an allowlisted action, code reads back, total failure to Alex |
| executor write graph | `core/writeflow` | `docs/design/executor-writeflow.md` | write capability prepare → effect → readback → settle; new write capabilities use it automatically |
| PG checkpointer | `adapters/graphpg` | `docs/design/graph-checkpoint.md` | with interrupt / resume: `pg_checkpointer()` + `run_thread` |
| course change subgraph | `bl-840b083a` | (being built) | class / no class / time change → edit the family calendar; don't write another before it lands |

## Gate 1: commit (commit-msg, `flowcheck.problems`)

A newly added / heavily changed function in the staged diff that is in the "must use" list (`MUST`), or shaped like a flow (criteria and thresholds in the "machine gate" part of the continuation page), yet uses no graph → blocked.
"Uses a graph": the function references flowgraph, or a graph / function built with it in this file, or a name imported from another module that **points to a graph in that module** (a thin shell handing to a graph elsewhere;
that module's constants / unrelated helpers don't count, a shadowing local doesn't count). Validators (ending `_check` / `_problem(s)`, starting `validate_`, or named
check / validate / preflight), `NOT_FLOW` entries judged "don't" in the inventory and the inbox source layer get no shape check; nested functions aren't reported again once the outer hits.
Two waivers: `Flowgraph: n/a — <reason ≥6 chars>` (false positive, counted in the numerator of the false-positive rate); `Flowgraph: 待迁移 bl-xxxxxxxx` (待迁移 = to be migrated; only a small fix to a function **already** in `MUST`,
≤`DEFER_MAX` 120 lines, the item must exist and be open (undecidable DB doesn't count); new functions / new nested flows / shape hits still blocked). Waivers go to `.git/gideon-gate-waivers.log`.
The gate is decided before the commit-for-you writes trailers; it is logged only if all other gates pass (a rejected commit didn't land).
If the gate itself crashes it only warns (a criteria bug must not freeze every session's commits). Ledger `<git-common-dir>/gideon/flowcheck.jsonl`;
`bin/gideon-dev graph flowcheck [--since '7 days ago'] [--rev origin/main]` prints the false-positive rate + replay of recent real commits. Why it blocks: continuation page.

## Gate 2: done receipt (`flowcheck.done_problem`)

`backlog done`, after commit verification (donelanded): if kind is feature / bug and the item changed non-test .py under src/ services/ (commits in evidence
∪ commits on origin/main whose message carries the item id, merges included; undecidable counts as changed) → evidence needs "用图:<graph name>" (uses graph) or "不用图:<reason ≥6 chars>" (no graph),
at the start of a clause (「调用图:」 doesn't count), else rejected ("done rejected"; self-repair belongs to the flow gate). Graph names (computed on origin/main): the name marked in a design doc
`<!-- flowgraph:notify-push -->`, a graph-building module name (≥6 chars, shorter ones as `doctor.run`), a graph class in a module, or `module.name`
(`notifydeliver.run`); bare `run` / `app` don't count.

## Off-the-shelf evaluation

- Candidates: (1) docs only; (2) commit gate + done receipt (this page); (3) external lint (semgrep rules).
- Maintenance: (2) is all in-repo Python + git like other commit gates; (3) needs a rule engine that can't judge cross-file facts such as "imports from a graph module".
- License / security: (2) no new dependency, no egress, only reads git objects.
- Conclusion: build it — the criteria read the inventory / MUST list and module relations; no off-the-shelf lint does, and flowcheck existed already.

## Source of truth and periodic checks

Criteria and thresholds only in `flowcheck.py` (`MUST` / `NOT_FLOW` / `SKIP` / `KIT`); numbers here and on the continuation page are snapshots. Run `graph flowcheck` monthly to watch the false-positive rate.

## Deriving changing facts

False-positive rate = n/a entries in the ledger / total hits (last per session and function); 待迁移 is not a false positive. Replay is computed from real origin/main commits, not stored.

## Agent fallback

All code (AST + git), no model; uncertain cases use the two waivers + ledger; change the criteria when false positives pile up (continuation page).

## What may change / failure handling

- When the course change subgraph lands → change that `KIT` row to module + doc, and this table (test reconciles).
- False-positive rate over 15% → fix the criteria first (`NOT_FLOW` / thresholds), ⛔ no downgrade to hint only; rule strength only goes up.
- A "flow shape" line per feature card (graph / no graph / to migrate) is a separate item, see progress.
