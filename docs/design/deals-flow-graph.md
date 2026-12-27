# Deals Q&A = two LangGraph graphs

> Main page `deals-flow.md` (the order, per-step criteria, fallback chain, sediment); code `services/deals_kb/live.py` (`AskFlow` / `JobFlow`,
> entry points `answer_flow` / `run_job` keep their signatures); tests `tests/test_deals_graph.py` (every edge and path + `missing_edges == []`, flow-chart reconciliation)
> + the existing `test_deals_live / flow / answer / reply_to / owncard`. Adapter: `langgraph-flows.md`.

## Flow charts

Q&A graph `live.AskFlow` (peek uses it directly; node errors are raised as is): kb checks the store → judge checks validity → enough: kb_synth summarises only from the store / not enough: gather searches live →
read reads posts → synth summarises; with no model (peek default) `no_model` goes straight to live search.

<!-- flowgraph:deals-answer -->
```mermaid
graph TD
    START --> kb
    gather --> read
    judge -.->|enough| kb_synth
    judge -.->|short| gather
    kb -.->|empty| gather
    kb -.->|found| judge
    kb -.->|no_model| gather
    kb_synth -.->|made| END
    kb_synth -.->|unmade| gather
    read --> synth
    synth --> END
```

Background job graph `live.JobFlow` (`run_job`; the `answer` node runs the graph above; an unexpected error is DMed as "no source could be searched", ⛔ never left running):

<!-- flowgraph:deals-live-job -->
```mermaid
graph TD
    START --> claim
    answer --> tally
    begin -.->|lost| END
    begin -.->|pushing| push
    claim -.->|claimed| answer
    claim -.->|gone| END
    compose --> begin
    push -.-> sediment
    push -.->|skip| report
    report --> END
    sediment --> report
    tally --> compose
```

- **No checkpoint**: the job record (`deals/live/<job id>.json`) is the only truth, claim → pushing → done / failed are the resume points; if the process dies midway,
  `live.decide` judges from the record (running past timeout can restart, pushing is judged unsure ⛔ no immediate repush). A question finishes in minutes with no interrupt, so it works with PG down.
- One node per external side effect: `push` (`begin` rechecks under lock and records pushing; final state saved right after), `sediment` (writes the method store only on the live-search path when the answer was composed and the DM confirmed delivered,
  ⛔ no rewrite on unknown); `tally` / `compose` are pure computation.
- A "how do I get it" question (qtype = method) not composed for a temporary reason (`RETRYABLE_WHY`: model unavailable / rate limited / timeout, no time left to compose)
  → `compose` records failed, and asking again 10 minutes later recomposes (it used to record done whenever there were leads, reusing the uncomposed copy for 6 hours). No model / not a how-to /
  composed / returned but failed verification (retrying would likely give the same) are done as before.
- Graph definition / routing errors (`FlowError`) aren't swallowed as "search failed": `run_job` compiles the Q&A graph before claiming; routing errors at run time are raised.
- Duplicate handling: sources are still only job records created by Elsa's `deals.search` (`live.start` dedupes by question under a file lock) + ops `live.py run --query`; the two graphs are the only processors.

## Old vs new comparison

Both versions (hand-written old and graph) were loaded in one process on server with the local Qwen only; each question ran the old version for real (all external inputs recorded), replayed those inputs through the graph
with the clock fixed and compared field by field, then ran the graph for real; push and method-store writes were replaced by records (⛔ nothing really pushed / written).

Replay matched on every field (records / pushes / sediment), and real runs answered equally well.

The only log difference was shared state already containing a queued jargon term during replay.

- **Accuracy**: identical (the graph only changes orchestration; criteria / prompts / checks untouched).
- **Time**: differences are model and network variance; the graph itself compiles in about 8ms and replays a whole question in 1.4–3.5s.
- **Code size**: old `answer_flow` + `run_job` 131 lines → two graphs + entry points 290 lines (state declarations, node docstrings, named routes, build),
  in exchange for: one named route per branch, each locked by tests (`missing_edges`), flow charts reconciled with docs.
- **Resume / waiting for a decision**: not needed here (the record is the resume point); to add "wait for Alex before sediment", insert an interrupt node before `sediment` and
  use `pg_checkpointer` + `run_thread` (thread `deals-live-job:<job id>`); the old style needed a hand-written cross-process state machine.
- **Conclusion**: works well, switched (old implementation deleted, ⛔ not both). Migration list and order for the repo's local-Qwen / multi-step flows: `langgraph-inventory.md` (use graphs, each scheduled)
  and `langgraph-inventory-2.md` (single calls not migrated); the remaining deals pieces `buy.run_job`, `ingest` / `mextract`,
  `jargon.resolve`, `deals_watch` follow that list.

## Existing-solution review

- Candidates: (1) LangGraph StateGraph (adapter `flowgraph` exists), no checkpoint; (2) same + PG checkpoint; (3) keep hand-written `answer_flow` / `run_job`.
- Maintenance: (1) same as other graphs, edges tested, charts reconciled with docs; (2) adds a PG dependency with no interrupt to wait for; (3) branches are inserted into big functions.
- License: LangGraph MIT (in `requirements-runtime.txt`), no new dependency.
- Security: graph state stays in process (questions / leads / model results ⛔ never go to PG); models still via runner, masked before going to the cloud.
- Conclusion: use (1) (LangGraph via the existing adapter, no checkpoint): same as the whole repo, no new dependency; resume relies on the job record.

## Source of truth and periodic review

- Truth = job records (`<state dir>/deals/live/`); log `deals/live.log`; ops `live.py peek --query … [--model]` searches without pushing.

## How changing facts are derived

- Time limits / retry intervals only in `gideon.deals.live` (`RUNNING_MAX_S` / `FAILED_RETRY_S` …) and `flow.py` constants; routing looks only at the node's verdict.

## Agent fallback

- The graph calls no model itself; `judge` / `kb_synth` / `synth` nodes still use `flow.chain_agent` (Qwen → Codex → agy → Claude, code check per tier), all failed → degraded DM.

## Future changes / failure handling

- Adding a node / changing an edge: edit `build` + this page's mermaid (`test_flowcharts_match_design_doc` goes red first), and add a path for each new edge in `test_every_path_and_no_missing_edges`.
- Only when an interrupt is needed (waiting for Alex) add `pg_checkpointer` + `run_thread`; side-effect nodes still dedupe by record pushing / request_id.
