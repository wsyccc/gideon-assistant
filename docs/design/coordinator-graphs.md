# The coordinator's two graphs

Intent table, analysis and retry rules: `coordinator.md`.

Which path a message takes = graph `coord-turn` (`coordflow.py`, no checkpoint); confirming one version of a plan and
creating its items = graph `coord-plan` (`coordplanflow.py`, NAS PG checkpoint, thread
`coord-plan:<thread hash>-<version>-<plan hash>`). `coordbot.py` keeps only the public entry, criteria regexes and `coord.json`.

<!-- flowgraph:coord-turn -->
```mermaid
graph TD
    START --> classify
    add --> END
    after --> END
    already --> END
    analysis_error --> END
    analysis_none --> END
    analyze -.->|error| analysis_error
    analyze -.->|none| analysis_none
    analyze -.->|ok| propose
    cancel --> END
    classify -.-> add
    classify -.-> after
    classify -.-> already
    classify -.-> analyze
    classify -.-> cancel
    classify -.-> confirm
    classify -.-> front
    classify -.-> list
    classify -.-> pause
    classify -.-> resume
    classify -.-> status
    classify -.-> tip
    classify -.->|pass| END
    confirm --> END
    front --> END
    list --> END
    pause --> END
    propose --> END
    resume --> END
    status --> END
    tip --> END
```

<!-- flowgraph:coord-plan -->
```mermaid
graph TD
    START --> record
    advance --> create
    begin -.->|fresh| create
    begin -.->|nothing| receipt
    begin -.->|retry| advance
    begin -.->|stale| END
    close --> END
    create --> readback
    enqueue -.->|done| receipt
    enqueue -.->|next| enqueue
    readback -.-> enqueue
    readback -.->|next| create
    readback -.->|none| receipt
    receipt -.->|confirmed| END
    receipt -.->|retry| wait
    record --> wait
    wait -.->|cancel| close
    wait -.->|dispatch| begin
    wait -.->|revise| close
```

- **Version**: a new / voided plan increments `version` in `coord.json`, clears old delivery records and "items created",
  and the old thread runs to an end (revised `superseded` / voided `cancelled`; one stuck mid-creation is deleted); state
  holds only version, plan hash and position, plan text and original words stay in `coord.json`. On confirm, if the thread no
  longer shows this version → nothing runs; plan and version are read together and checked again in the graph (`begin`, else
  the `stale` edge); clearing the plan compares versions under the write lock (a version changed mid-run, even with the same
  text, ⛔ leaves the new plan untouched); retry bookkeeping is merged back (⛔ never overwrite another version's). The card
  button matches "text + version", so re-issuing the same text voids the old card.
- **Waiting for confirmation**: after proposing, stop at the `wait` interrupt; both the card button (`topic-ask`) and typed
  confirmation resume it via `coordbot.confirm`. A failed step → `receipt` takes the `retry` edge back to `wait`; the next
  **different** confirmation message goes `begin → advance` with a new number.
- **Recovery**: process died in a node → the next confirmation resumes from the checkpoint (re-entering that node, same
  request id = only executor receipts replay, created items are recognised by their mark); checkpoint DB unreachable → say
  honestly it can't be confirmed, plan kept; if a thread can't be opened when proposing, still give the plan and open it at
  confirmation.
- **Delivery evidence**: after sending the plan, read back the **rendered text** by message id (`Feishu.content_readback`);
  missing lines / cells or replaced text = not delivered: no buttons, typed "派吧 / 做" (dispatch / do it) doesn't execute
  (same for system plans). The read-back format of real table cards hasn't been seen, so all strings in table nodes are
  accepted; the worst case is judging it undelivered (asking for a resend), ⛔ never letting through. When buttons and text are
  on the same card, read once and check only the card body (title and button labels ⛔ don't stand in for text); missing text
  → that card is permanently void (re-issue the same version under a new id), resent copies checked too.

## Retry and idempotency
Request ids for create / enqueue are derived from "thread + plan hash + step" (not this message id), so when a plan wasn't
closed cleanly, confirming again replays the same requests: successful ones return the last result without rerunning, unknown
ones aren't rerun either, only what didn't happen is done; creation is also deduped by the note mark
`协调方案 <thread>#<plan hash>#n` (coordination plan). A new plan is deduped first (`backlog-dedup.md`). Enqueue takes a
cross-process lock (the single `dispatch.order_lock()`, also used by `set_order`, so concurrent updates aren't lost); a
mismatched read-back after enqueue is recorded unknown (not turned into "not done").

Verify for create / note / withdraw / reopen accepts only a source-of-truth read-back (`Backlog.read_back`: in DB mode query
by id, ⛔ no sync, no outbox overlay, no cache fallback): operations only in the local outbox during a DB outage make verify
raise ReadbackError, and the write graph backs off and reads again (succeeded once resubmitted); it also checks "this time"
reached the DB by the operation uid (`Backlog.op_landed`) + this log entry, an old note in the DB can't stand in; ⛔ don't use
`get()` as read-back — during an outage it gives the optimistic "cache + outbox" view.

Also: coordination capability handlers check `ctx.actor == alex` themselves (the gateway exposes enabled capabilities to
other registered users); pause / resume / jump-the-queue accept only imperative sentences, questions with "吗 / 是不是 /
有没有" only get status; request ids count per **plan identity + step** (`tries` in `coord.json`, key `<plan hash>#<step>`):
the executor replays failed receipts for the same id too, so only a failed step (didn't happen before the side effect) gets a
new number +1, deferred to the **next different** confirmation message (first record `retry_due` step → message id;
redelivery of the same keeps the number, ⛔ no automatic retry for Alex); unknown / running keep the old number and only
replay; rejected / needs_clarification leave no receipt and don't increment (rejected may be same id with different params);
counting starts at 0, ⛔ not borrowing the old thread-wide `attempt`; a failed plan revision = the old plan is void;
authorization criteria also look at the original words / evidence in the note.

## Off-the-shelf evaluation
- Candidates: ① keep hand-written branches; ② LangGraph (the repo's only entry `adapters/flowgraph.py`); ③ another workflow
  engine (Temporal and the like).
- Maintenance / license: ① branches scattered in long functions, version changes tracked by memory; ② dependency already
  pinned (MIT), checkpoint tables via existing migrations; ③ another service.
- Security: no port, no new secrets; checkpoints hold only version, hash and progress, receipts pass credential masking;
  writes all via the executor.
- Conclusion: use as-is: LangGraph — the rule `code.langgraph-for-flows` names it, dependency and tables exist.

## Source of truth and periodic checks
Backlog = NAS DB; queue = `dispatch_queue`; pending plans, delivery records, versions, retry counts = `coord.json`;
checkpoints only say "where it got to" and are cleaned generically. Replay tests `services/feishu_bot/test_coordflow.py`,
`test_coordbot.py` run with the full suite.

## How changing facts are derived
Backlog status, queue order and pause switch are read live; which items were created is looked up by note mark in the
backlog DB, never trusting old memory in checkpoints.

## Agent fallback
Only the `analyze` node uses a model; failure takes the `analysis_error` / `analysis_none` edge and says so. Routing and
creation are all code.

## What will change / failure handling
A new phrasing = change the `coordbot` regex and add a replay; a new step = a node and named edge (the graph is checked
against this page, else tests go red). Renaming a node leaves stopped old threads unable to resume (`run_thread` errors, ⛔
not treated as done); confirmation says so; void and re-propose.
