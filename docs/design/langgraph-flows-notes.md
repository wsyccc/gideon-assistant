# LangGraph rule, continued: draft text, pilot, machine gate

> Main page `docs/design/langgraph-flows.md` (the three lists, adapter, side effects and checkpoints, tests, reprocessing self-check, off-the-shelf evaluation).
> Because of the global must-read size (`tests/test_features.py::test_largest_pack_leaves_headroom`), the rule file `rules/code/code.langgraph-for-flows.md`
> keeps only the summary + "must use" + one line "one external message goes through one flow only"; the draft rule text is kept below.

## Adapter `gideon.adapters.flowgraph`

- `build(State, nodes, entry=, edges=, branches={src: (route function, {return value: target})}, checkpointer=)` → compiled graph.
  Routes must be named (a lambda raises `FlowError`), exit tables complete; node / route functions over 150 lines are refused (`NODE_MAX_LINES`);
  one node has one exit (one fixed edge or one set of conditional edges, ⛔ no parallel fan-out); a route returning a list / a label outside the table at runtime raises `FlowError` too
  (`_single_exit`, async routes included): nodes walked = transitions. ⛔ No node named START / END / end (confusing in mermaid).
  `trace` records the stopping node on interrupt (from the checkpoint's next; with checkpoints use `durability="sync"`, the default async reads a stale next under load).
- `mermaid(app)`: stable diagram text sorted by edge (independent of langgraph's styling); `doc_problem(app, doc, name)`: the mermaid block right after
  `<!-- flowgraph:<name> -->` in the doc must match the graph; tests assert it is `None`.
- Conditional-edge test tools: `route(app, node, state)` runs the route function; `trace(app, state)` runs once giving (final state, nodes walked `Walk`,
  `.labels` = (source, label) pairs walked); `missing_edges(app, [walks…])` lists untested conditional edges (stopping at `__interrupt__` doesn't count as END;
  several labels to one target are matched one by one via `.labels`, reported as `(source, "target [label]")`).
- `interrupt` / `Command` / `START` / `END` are re-exported; `memory_checkpointer()` is for tests only.
- On import `adapters/__init__.py` forces `LANGSMITH_TRACING` etc. to false and points `LANGSMITH_ENDPOINT` / `LANGCHAIN_ENDPOINT`
  at a loopback discard port (tracing turned on by mistake still can't leave the machine): state holds conversation text, ⛔ it must not leave. It also adds `127.0.0.1,localhost`
  to no_proxy / NO_PROXY (only when an env proxy is set) so loopback requests don't go through the proxy (`bypass_proxy_for_loopback`).
- ⛔ No `import langgraph` / `langchain*` / `langsmith` elsewhere (`tests/test_flowgraph.py` scans the repo); model calls still go through `gideon.agents.runner`.

## Draft rule text

summary: flows with ≥3 steps and branching, fallback escalation, retry / repair loops, resume or waiting for the owner must be a LangGraph StateGraph (via src/gideon/adapters/flowgraph.py): node = small function (≤150 lines), branch = conditional edge, diagram generated into the doc; ⛔ not for single model calls, connectors, command line, rendering, gates / validators, thin timer shells. Model calls still go through runner (⛔ no LangChain model client / API key); side-effect nodes still record state + request_id first and read back, ⛔ no rerun relying on checkpoints.

Pilot and inventory: `docs/design/langgraph-flows.md`.

**Must use (when writing or heavily changing)**: deals Q&A `services/deals_kb/live.answer_flow / run_job`; single-item dispatch `dev/dispatch._drive / _leg_outcome / _heal` (not the outer queue loop); resale publish `idle/publish.step`; doctor `doctor/run.process`; and any new multi-step flow.
**May use (evaluate on big changes)**: resale chat / renewal / buyer relay, the Feishu bot's per-turn routing (extract the route table first), `agents/high.py` draft-review-revise, security triage (caldiff and the deep-answer / system-investigation reading loop are migrated).
**⛔ Don't use**: `agents/runner.py` (the layer nodes call), connectors / executor, `ownerdecide` card clicks, the three gap states, calendar reconcile, upgrade patrol pipeline, the check-in flow DSL, all gates and validators (deals/gate, shellgate, commitgate…), CLI, rendering, scheduled fetch shells.

How:
- State is a TypedDict listing fields; every conditional edge has a named function (tests lock each: change an edge and one goes red).
- Side effects (push / DB write / calendar write): keep claim → pushing → result, request_id and read-back in the node; unknown ⛔ no rerun (checkpoints re-enter at node boundaries).
- Waiting for a person: interrupt + the existing ownerdecide card; checkpoints on the NAS / existing state files, ⛔ no new source of truth.
- Generate the mermaid into the feature's doc (tests compare; a changed graph with an unchanged doc is red).

**One external message goes through one flow only**: for a new feature or fix, first check who else reads this source (Gmail / Klasso / EXS / Feishu / calendar…) and who changes the same data. ⛔ No extra independent watcher handling the same mail / message again; join the source's single entry graph (receive → check processing record → merge the same matter (cross-source fingerprint) → branches → compose one message), reading the record and "changes we made ourselves" before acting and writing back after. The design must answer "can it be processed twice / will our own change be taken as external" and have a replay test.

## Pilot (local Qwen, read only)

Deals Q&A `answer_flow` rewritten in LangGraph (nodes call the real functions), compared with the original on the same questions: same paths and conclusions, timing differences within model variance, graph overhead negligible. Pilot graph shape (illustration, not in code):

```mermaid
graph TD
    START --> check_kb
    check_kb -.-> judge
    check_kb -.-> live_search
    judge -.-> kb_answer
    judge -.-> live_search
    kb_answer -.-> END
    kb_answer -.-> live_search
    live_search --> read_posts
    read_posts --> live_answer
    live_answer --> END
```

The repo `.venv` (Python 3.15.1) installs `langgraph==1.3.3`, pulling langchain-core 1.9.5, langgraph-checkpoint 4.4.0, langsmith 0.16.12.

## Machine gate (first warned, then blocked)

Criteria: a `MUST` function new or changed by ≥30 lines (new-side lines + removed / replaced old lines; renames compared by the old path); other functions (except `SKIP` / `SKIP_NAMES` / `main`,
`UNSKIP` still scanned) new or more than half changed (≥30 lines) and shaped like a flow (≥50 lines, ≥6 step functions, and ≥4 result branches or an escalation / retry loop).
Treating all 4049 repo functions as new, the shape matched 117 (2.9%). Thresholds are constants in `flowcheck.py`. Current exemptions and "a graph was used": `langgraph-start.md`.

**Why it blocks**: the warning ledger was too thin, so `graph flowcheck` replayed 263 real commits of origin/main: the first criteria hit 34 with about 9 false positives (26%: thin shells handing off to another module's graph,
validators, items the inventory marked no-graph, nested functions reported twice, graph branch bodies) → criteria fixed (cross-module graph detection, validator names, `NOT_FLOW`, nested dedup) and replayed: 25 hits,
2 false positives (8%); the other 23 were `MUST` changes or flows the inventory marked for graphs. Low enough → block, rule enforcement set to machine. Small fixes to not-yet-migrated `MUST` functions use `Flowgraph: 待迁移 bl-…` ("to be migrated").
Too many false positives → adjust thresholds, add to `NOT_FLOW` / `SKIP`; misses → add to `MUST` (and update the rule's "must use" line).
