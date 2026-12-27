# level=high = one graph: draft → review → revise

> The level itself (who drafts, who reviews, only `pass` counts, masking, logs): "level=high" in `agents-usage.md`; code `src/gideon/agents/high.py`
> (`HighFlow` / `run_high`); tests `tests/test_agents_high_graph.py` (every edge, whole-graph paths, diagram check, bounds) +
> `tests/test_agents_high.py` (per-step behavior, unchanged by the migration). Adapter: `langgraph-flows.md`; the first sample graph in the repo.

## Flow

`run_high` only prepares the review task (strong review-tier model, ⛔ not inheriting the caller's effort), then runs `HighFlow` (only via `adapters/flowgraph`,
one step per node, routes are named static methods):

<!-- flowgraph:agents-high -->
```mermaid
graph TD
    START --> draft
    draft -.->|drafted| review
    draft -.->|no_plan| finish
    draft -.->|no_rounds| finish
    finish --> END
    review -.->|capped| finish
    review -.->|concerns| revise
    review -.->|down| finish
    review -.->|pass| finish
    revise -.->|failed| finish
    revise -.->|revised| review
```

- `draft`: use the caller's draft if non-blank, record `provided`; else Qwen (xhigh) via `DRAFT_CHAIN`. Neither → `no_plan` (`drafter_unavailable`).
- `review`: `REVIEW_CHAIN` (if codex drafted and the reviewer is the same model: a direct call doesn't review, codex moves last, ⛔ no self-review first), only verdict exactly `pass` counts; all reviewers fail → `down` (`reviewer_unavailable`, ⛔ not a pass); concerns after `max_rounds` → `capped` (`unconverged`, plan + reviewer words handed over honestly).
- `revise`: the review goes back to the drafting chain; failure → `failed` (`revise_failed`, previous plan kept). Revised → back to `review`.
- **Loop bound**: `review` routes to `capped` when `rnd >= max_rounds`; `run_high` also sets `recursion_limit` (2 steps per round + 10) as a hard cap: a routing bug raises `GraphRecursionError`, ⛔ not langgraph's default ten thousand steps (thousands of model calls).
- `finish`: writes the conclusion line to `high.jsonl`; passes that needed revision go to the mistake book (`mistakebook.md`). Every exit goes through it.
- **No checkpoint, no side-effect node**: nodes only call models (via runner) and append to local logs / mistake book; runs take minutes, and the caller (system bot) asks again if it dies.
  Add `pg_checkpointer` + `run_thread` only when "wait for Alex after review" is needed (execution stays gated by the caller's code, ⛔ never executed inside the graph).
- Reprocessing: reads no external source, only called by `runner.run_agent(level=high)` and `sysbot`.

## Differences from before

- Same behavior: the original 55 tests of `test_agents_high.py` pass unchanged; replaying a real `high.jsonl` through old and new code matches field by field.
- One intended change: an **all-blank** draft used to call Qwen and also record `provided`, crashing with `TypeError` if Qwen failed; now blank = not given.

## Off-the-shelf evaluation

- Candidates: ① LangGraph StateGraph (adapter `flowgraph`) without checkpoint; ② plus PG checkpoint; ③ keep the for loop.
- Maintenance: ① same as other graphs, edges tested, diagram checked; ② nothing to interrupt or write, only one more PG dependency; ③ new branches go into the loop, exits scattered in breaks.
- License: LangGraph MIT (in `requirements-runtime.txt`), no new dependency.
- Security: graph state stays in process (plans / review words ⛔ not in PG); `scrub_for_cloud` before the cloud, logs masked per field.
- Decision: ①. `flowgraph` is imported lazily in `build()`: the masking functions of `high.py` are used in dozens of places, ⛔ they shouldn't pay ~0.3s of langgraph import.

## Source of truth and periodic checks

- Truth = `<state dir>/agents/high.jsonl` (one line per draft / review / revision / conclusion); the graph persists nothing.

## Deriving facts that change

The cap is only `high.MAX_ROUNDS` (callers may pass `max_rounds`); routes look only at the node's `verdict` / `rnd`, ⛔ don't copy numbers into docs.

## Agent fallback

Draft / revise use the runner's standard chain (Qwen → Codex → agy → Claude), review uses `REVIEW_CHAIN`; total failure yields `drafter_unavailable` /
`revise_failed` / `reviewer_unavailable`; callers judge "reviewed" by `approved`, ⛔ never pretend it passed.

## Change / failure handling

- A new step = node + named route + this diagram (`doc_problem` test goes red).
- Graph ends without a conclusion (a new edge bypassing `draft`) → `HighFlow.result` raises `RuntimeError`, ⛔ no silent default.
