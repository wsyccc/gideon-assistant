# Multi-step flows are written in LangGraph (rule code.langgraph-for-flows)

> Rule text `rules/code/code.langgraph-for-flows.md`, feature card `flowgraph`.
> Adapter `src/gideon/adapters/flowgraph.py` (the only place importing langgraph), commit gate `src/gideon/dev/flowcheck.py`; judging at start of work: `langgraph-start.md`; continuation page `docs/design/langgraph-flows-notes.md`.

## Why

A multi-step state machine (check → judge → branch → switch tier → retry → wait for a decision) written as one big function grows fallbacks by inserting branches (a 900-line handler missed escalation on its degradation branch).
As a graph: each step a small function, each branch a named route, the structure in the design doc and tested edge by edge, resume / decisions via checkpoint and interrupt.

Pilot measurements (graph and original take the same path, negligible overhead), original draft and machine-gate criteria: see the continuation page.

## Three lists

Criterion (most flows should use a graph): ≥3 steps and one of (1) branching on results (2) fallback tier switching (3) retry / repair loop (4) waiting for Alex's decision
(5) resume from breakpoint (cross-round state machine / claim→pushing / cursor) → use a graph. Step counts, open items, difficulty, wave and schedule per flow:
**inventory** `langgraph-inventory.md` (use a graph) / `langgraph-inventory-2.md` (don't / may / re-evaluated old list).

- **Must use** (when newly written or heavily changed; flowcheck blocks by `MUST`, matched by qualified name, methods as `Class.method`): the main entry of each large item in inventory waves W0–W2 plus the earliest doctor (the rule line cannot list all, given the required-reading size limit; the rest are caught by shape). The list lives only in `flowcheck.MUST` and the rule's "Required for" line
  (`tests/test_flowcheck.py` reconciles both ways); any new multi-step flow follows the same criterion. Files in SKIP dirs judged "use a graph" go into `flowcheck.UNSKIP` and still get the shape hint.
- **May use**: `telegram_hezu` multi-turn chat (low frequency, no open items), `poolpick` pool order questions (merged into the generic decision node).
- **Migrated**: inventory rows whose verdict says migrated (e.g. `gmail-caldiff-flow.md`, `read-loop-flow.md`, formerly "may use"); after migrating, remove it from this section and update the verdict.
- **⛔ Don't use**: the runner and the single-tier layer under `agents/` (the tier nodes of the escalation subgraph call it, `langgraph-ladder.md`); single call + readback connectors / `node/` /
  executor handlers; gates and validators; CLI, rendering, thin shells; plain for-loops with no cross-round state (inbox sync, swscan_fleet…);
  the relay event loop (under the dispatch graph's watch node). Executor, ownerdecide, gaps, school_day reconciliation, swscan_global, hostupgrade and
  the check-in supervisor from the old list were re-evaluated as "use a graph" (reasons on inventory page 2).
- **Generic parts** (W0, others depend on them): generic decision node, escalation subgraph (interface `langgraph-ladder.md`), executor write graph.

## Adapter

`gideon.adapters.flowgraph`: `build` / `mermaid` / `doc_problem` / `route` / `trace` / `missing_edges` / `interrupt`; API notes on the continuation page. ⛔ No `import langgraph` / `langchain*` elsewhere.

## Side-effect nodes and checkpoints

- A checkpoint re-enters at a **node boundary**: if the process dies mid-node, the whole node reruns. So nodes that push / write the DB / write the calendar / send messages:
  1. record state `claim → pushing` (with request_id) before the side effect, record the result after;
  2. on re-entry, `pushing` without a result → read back by request_id; if not readable record unknown, ⛔ never redo;
  3. writes go only through the executor (`bin/gideon run` / `Executor`), whose replay protection still backstops.
- At most one external side effect per node; separate reads and writes into two nodes, reads may rerun freely.
- Waiting for Alex's decision: `interrupt(...)` in the node, cards still use `ownerdecide`; after the tap, continue with `Command(resume=…)`.
- Checkpoints always use `pg_checkpointer()` + `run_thread` (NAS PG): `docs/design/graph-checkpoint.md`.

## How to test

- Nodes are ordinary functions; unit tests feed them a state dict.
- One test per conditional edge: `assert FG.route(app, "judge", {...}) == "live_search"`; changing an edge turns one red.
- Run the whole graph: `final, path = FG.trace(app, state)` (`atrace` / `aroute` for async graphs), assert the nodes visited; pass the paths of several cases to `missing_edges` and assert `== []`.
- Put the diagram in the design doc: `assert FG.doc_problem(app, Path("docs/design/<feature>.md"), "<name>") is None` (red if the graph changed and the doc did not).
- Inject fakes for external dependencies (model / network / executor) as usual; tests ⛔ never import langgraph directly.

## Duplicate-processing self-check (one external message goes through one flow only)

Several independent watchers processing the same mail send it several times. For any change touching an external message source, answer in the design:

1. Who else reads this source now (Gmail / Klasso / EXS / Feishu / calendar…)? Who changes the same data? (`grep` the source connector's call sites + `config/services.toml`)
2. Is the new logic plugged into the source's unified entry (receive → check processing records → merge the same matter → branch → compose one message), or yet another independent watcher? The latter ⛔.
3. Where are processing records and what is the key; which fingerprint merges the same matter across sources (mail about an event + Klasso announcement).
4. Will our own changes (calendar writes, mail replies) be processed again next round as external changes? How are they recognized.
5. Replay test: the same message fed twice / once per source yields one result.

The definition of done in `REVIEW_GUIDE.md` requires: changes touching external message sources state whether duplicate processing can happen.

## Machine gate

Commit gate `flowcheck`: a new / heavily changed multi-step flow without a graph → blocked (upgraded to blocking after an 8% false-positive rate on replayed real commits, rule = machine); bypass syntax and the "use a graph" receipt on done: `langgraph-start.md`; criteria and the upgrade decision: continuation page.

## Off-the-shelf evaluation

- Candidates: (1) LangGraph (MIT); (2) our own state machine; (3) Temporal / Prefect (resident service); (4) pydantic-graph / Burr.
- Maintenance: LangGraph 1.x is stable, releases often, largest community; (4) has few users; (3) needs extra deployment.
- License: LangGraph MIT; Temporal MIT but costly to self-host; Prefect cloud is paid.
- Security: local library, no ports, no credentials; the only egress, LangSmith tracing, is forced off at import; ⛔ langchain model clients (API keys).
- Conclusion: use as-is — LangGraph, only through the adapter — free, local, negligible overhead in the pilot, and checkpoint / interrupt fit resume and waiting for decisions.

## Source of truth and periodic checks

- Truth for the lists = the rule file; `flowcheck.MUST` is the code version of the "must use" list, change both together (`tests/test_flowcheck.py` reconciles both ways);
  `MUST` / `UNSKIP` files must be on inventory page 1, and SKIP-dir files judged "use a graph" must be in `MUST` / `UNSKIP` (same test).
- Version truth = `requirements-runtime.txt` (pins 1.3.3); read the langgraph CHANGELOG before upgrading, `bin/gideon-venv ensure` reinstalls on each host.

## Deriving changing facts

Thresholds (50 lines / 6 steps / 4 branches / 30 changed lines) are constants in `flowcheck.py`, tuned by the ledger's false-positive rate; ⛔ do not copy numbers into docs as truth.

## Agent fallback

The hint criteria are all code (AST), no model; uncertain cases are covered by the false-positive escape + ledger. Flow nodes call models through the runner as usual (Qwen → Codex → agy → Claude); when the program can't and self-repair is needed, use the escalation subgraph (`langgraph-ladder.md`, total failure interrupts to Alex), ⛔ no hand-written escalation branches per flow.

## What may change / failure handling

- A langgraph major upgrade changing internals such as `builder.branches` → `mermaid` / `route` tests go red first; fix the adapter.
- Each flow documents "recovery" in its design doc when adding checkpoints: the readback list of re-entered nodes.
- Each migration is its own backlog item (inventory wave / schedule column), ⛔ not all at once; on migration add a `<!-- flowgraph:… -->` block to the doc with a reconciliation test and mark the row migrated.
- Migrated entries go into `MUST` (new large changes still get the hint); if a flow proves more convoluted as a graph, move it to "don't" on inventory page 2 and drop it from `MUST` / `UNSKIP` (test reconciles).
- Changed dependencies: autosync runs `gideon-venv ensure` on each host (`autosync.VENV_INPUTS`); tuning false positives / misses: continuation page.
