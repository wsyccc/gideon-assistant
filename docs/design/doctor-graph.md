# Correction doctor: one case = one graph

> Main page `doctor.md` (why, criteria, models, inspection and placement); code `src/gideon/doctor/run.py` (`CaseFlow` / `process` / `tick`);
> tests `tests/test_doctor_graph.py` (every edge, every early exit, resume, replay) + `tests/test_doctor.py` (behaviour of each step). Adapter layer: `langgraph-flows.md`.

## Flow graph

Steps 1–7 of the main page as the LangGraph graph `run.CaseFlow` (only via `adapters/flowgraph`, one step per node, routes are named static methods; `tests/test_doctor_graph.py`
locks every edge, runs the whole graph for every early exit with `missing_edges == []`, and checks the diagram against this page):

<!-- flowgraph:doctor-case -->
```mermaid
graph TD
    START --> read
    cap -.->|capped| finish
    cap -.->|family| fix
    cap -.->|under| consult
    consult -.->|dry| preview
    consult -.->|failed| finish
    consult -.->|real| file
    dedup -.-> judge
    dedup -.-> send
    dedup -.->|capped| finish
    dedup -.->|diagnose| consult
    dedup -.->|dup| finish
    dedup -.->|fresh| cap
    dedup -.->|thread_cap| finish
    file -.->|failed| finish
    file -.->|filed_only| finish
    file -.->|filed| reply
    finish -.-> tell
    finish -.->|done| END
    fix -.-> send
    fix -.->|diagnose| consult
    fix -.->|failed| finish
    judge -.->|not_unhappy| finish
    judge -.->|unhappy| cap
    locate -.->|located| settle
    locate -.->|no_prior| finish
    preview --> END
    read -.->|lost| finish
    read -.->|read_failed| finish
    read -.->|read| locate
    read -.->|resume_dry| preview
    read -.->|resume| file
    read -.->|retell| tell
    read -.->|skipped| finish
    reply --> finish
    send --> consult
    settle -.->|settled| dedup
    settle -.->|waiting| END
    tell --> END
```

- **The case is still the only source of truth; the graph has no checkpoints**: every cron round runs each ACTIVE case from `read` again (reading the thread / locating are read-only and safe to rerun);
  the resume point is what the case already persisted — `judged` (⛔ no re-check), `out` (a valid cloud result: `read` goes `resume` straight to `file`, ⛔ no re-check / no new cloud spend / no lost, dup or other early exits that would end the case; the thread is read again only for notes, left empty if unreadable, not read for cases waiting to land).
  So no PG checkpoint (no interrupt; doctor runs even with PG down).
- Early exits (skipped / read_failed / lost / no_prior / dup / thread_cap / not_unhappy / capped / consult failed / filing failed) all go through `finish`
  to write the final state; `waiting` ends without writing and is looked at next round; dry runs print in `preview`.
- Side-effect nodes: `file` (create / note + enqueue, replay-protected by case id) and `reply` (persist sending, then send); one external side effect per node, ⛔ the no-resend rules above apply.
- Fixed along the way: backlog read-back only accepts the row committed to the DB (`Backlog.read_back`; only in the local outbox / DB unreachable at read-back = `NotLanded`: the case records retry and waits to land (`process` returns landing, `tick` doesn't use a per-round slot), ⛔ no retry counting, ⛔ no "filed" reply; after `LAND_MAX_S` it records `stuck` (counts as intervened, the dedup key is not released since the item may land later, ⛔ no new duplicate case) for a human;
  replay protection recognizing this case's marker in an outbox-overlaid view also has to read it back from the DB); dry runs ⛔ don't touch the backlog DB (the open-items section says so, `existing` isn't checked).
- Duplicate handling: the only sources are still cases filed by the bot processes (`hook.observe`, deduped by mid) + `doctor trigger`, this graph is the sole processor, no second watcher.

## Existing options evaluated

- Candidates: (1) LangGraph StateGraph (the repo's `flowgraph` adapter) without checkpoints; (2) the same + PG checkpoints (`pg_checkpointer`); (3) keep the hand-written `process` function.
- Maintenance: (1) same as the repo's other graphs, every edge tested, diagram checked against the doc; (2) an extra PG dependency with no interrupt to wait for, the case already records progress; (3) branches get stuffed into a big function.
- License: LangGraph MIT (already in `requirements-runtime.txt`), no new dependency.
- Security: graph state stays in process (thread text / model results ⛔ not into PG checkpoints); `run.safe` masks before anything goes to the cloud.
- Decision: (1) (LangGraph via the existing adapter, no checkpoints): same as the whole repo, no new dependency; resume relies on the persisted judged / out.

## Source of truth and periodic checks

- Source of truth = server `<state dir>/doctor/cases.json` (the graph persists nothing); periodic checks as on the main page (`doctor-run` cron, `doctor list|show|ledger`).

## How changing facts are derived

Thresholds (caps / waits / retry counts) are constants in `run.py` only; routing looks only at the verdict nodes give, ⛔ docs don't copy numbers.

## Agent fallback

The graph calls no model itself; the `judge` (local Qwen, unavailable counts as unhappy) and `consult` (three cloud tiers, failures fed back) nodes go through the runner as before, all failing → `finish` records retry / failed.

## What may change / what to do on errors

- Attach `pg_checkpointer` + `run_thread` (thread `doctor-case:<case>`) only when "waiting for Alex's decision" (interrupt) is added.
- Process dies mid-graph: next round reruns from `read`; side-effect nodes don't redo, thanks to the case's sending / out and backlog replay protection.
- Other leftovers (identifying the target by parent_id, reading the whole reply back) go into the `locate` / `reply` / `consult` nodes.

## Corrected answers (family members' cases, `family.AnswerFlow`, run inside the `fix` step)

<!-- flowgraph:doctor-answer -->
```mermaid
graph TD
    START --> prepare
    ask -.->|failed| END
    ask -.->|reads| read
    ask -.->|said| check
    check -.->|done| END
    check -.->|retry| ask
    prepare -.->|ready| ask
    prepare -.->|refused| END
    read --> ask
```
