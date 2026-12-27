# The resale publish graph: one checkpoint thread per publish

> Main page `idle-publish.md` (sub-step table, resend rules, cards); code `src/gideon/idle/publish.py` (`Round` / `step` / `tick`);
> tests `tests/test_idle_publish_graph.py` (every edge, replay, waiting for Alex) + `tests/test_idle_publish.py` (sub-step behavior).
> Adapter and checkpoints: `langgraph-flows.md`, `graph-checkpoint.md`; tapping the approval sheet is subgraph `idle-approval-graph.md`; a retry after a failed tap always uses `mismatch=skip` (the screen may show another item).

## How it runs

- **The DB stays the only source of truth**: `draft.publish` of `gideon.idle_item` (sub-step, final text, request_id, cards). Graph state has flow fields only
  (`RoundState`: facts read from the DB + round number), ⛔ no copy / replies / cards in checkpoints. **Every node re-reads the DB on entry** and does nothing if the DB has moved on.
- **One publish = one thread** `idle-publish:<key>` (key = item id + rev at approval, same as `draft.publish.key`).
  The scheduled `idle-run` (server, every 15 minutes) calls `step` once per item: parked thread → resume; new or half-run → `run_thread` starts / continues.
  Checkpoints = NAS PG (`Deps.checkpoints` defaults to `flowgraph.pg_checkpointer`, one pool per round); unreachable → publishing doesn't advance this round
  (`tick` returns `checkpoint: error:…`), pending cards are still sent, buyer / keep-alive still run, ⛔ no fallback to no checkpoints.
- **A round stops where it has to wait**: waiting for the next round parks at `park` (interrupt); waiting for Alex (`await_alex` / `unknown`), for a repair item
  (`repair`, see `idle-publish-repair.md`) and unknown sub-steps park at `alex` (interrupt, records the DB rev). Buttons and `_settle` outside the graph only change the DB;
  only a changed rev (he clicked / withdrew / re-approved) resumes to `flush` next round, otherwise no wake-up (⛔ no checkpoint write every round).
  A generic decision node (buttons resume by thread_id) is a follow-up.
- **Thread end** (cleanable by `graph prune`): listed and card sent → `finished`; superseded by a new approval / item left the publish flow → `gone`.
  On superseding, `step` first wakes the old key's thread so it ends; items Alex marked "already on Marketplace" (listed) are woken once next round to close (`closed`);
  at the end of each round `_sweep` wakes every open thread not pushed this round (`open_threads`): withdrawn / sold / back in chat / superseded /
  listed but never reached END (crash after the card) end themselves; finished threads not recorded as done are corrected.
  A node that did nothing (DB moved on: crash resume / superseded) returns to `flush` to re-decide; `tell` ends if the item is gone.

## Flow

<!-- flowgraph:idle-publish -->
```mermaid
graph TD
    START --> flush
    alex --> flush
    await_link --> tell
    crashed --> flush
    flush -.-> alex
    flush -.-> await_link
    flush -.-> crashed
    flush -.-> heal
    flush -.-> in_review
    flush -.-> photos
    flush -.-> ready
    flush -.-> rescue
    flush -.-> review
    flush -.-> stale
    flush -.-> start
    flush -.->|busy| park
    flush -.->|finished| END
    flush -.->|gone| END
    flush -.->|hold| park
    flush -.->|odd| alex
    flush -.->|queued| park
    flush -.->|spent| park
    heal -.->|gave_up| tell
    heal -.->|resend| flush
    heal -.->|skipped| flush
    in_review --> tell
    park --> flush
    photos -.->|moved| flush
    photos -.->|stuck| park
    publish -.->|asked| tell
    publish -.->|skipped| flush
    ready -.->|not_sent| tell
    ready -.->|photos_sent| publish
    ready -.->|skipped| flush
    rescue --> flush
    review -.->|moved| flush
    review -.->|stuck| park
    stale --> flush
    start --> flush
    tell -.->|cannot| flush
    tell -.->|finished| END
    tell -.->|gone| END
    tell -.->|wait| park
```

- `heal`: judge the cause; if the DB is no longer `heal` → no action, back to `flush`.
- `flush`: read DB + resend unsent cards + compute facts (text Muse can't take, phone busy, another item sending); route `pick` looks only at facts, in the old `step` order:
  superseded / left → card unsent (hold) → listed → waiting for Alex → can't hand over (rescue) → phone busy → another sending (queued) → by sub-step.
- Push images / review / send images without a sub-step change (failure counted / phone taken) → stop this round (`park`), ⛔ never burn all retries in one round.
- At most `LAPS` DB reads per round (`spent`).

## Never resend what was sent

Checkpoints re-enter at node boundaries: a process dying mid-node reruns the whole node. So:
- `publish` only accepts images sent **this round** (`photos_round` = round number) with the DB at `photos_sent`; a new process re-entering after a crash does nothing → `flush`:
  DB `photos_sent` = old images (`stale`, resend under a new id), `sent` = called but result not recorded (`crashed` → unknown, ⛔ no second call).
- Store `sent` before calling publish and `photos_rid` before sending images; after an interrupted send, read the executor's old receipt for that id first: none / failed / succeeded → resend under a new id,
  unknown / running / unreadable → hand to Alex. A lost checkpoint starts a new thread from the DB state, same behavior (locked by tests).

## Also fixed

- Publish replies check rejection first: `STATUS: REJECTED` with the original ad link isn't recorded as listed.
- Status asked during review without a complete reply (unfinished / unsure / awaiting approval) → record `status_text`, peek that message first next round (no interval wait);
  still replying / not found after `MAX_TRIES` → clear and ask anew at the interval.

## Off-the-shelf evaluation

- Candidates: ① LangGraph StateGraph + PostgresSaver (repo adapter `flowgraph`); ② keep the hand-written `for`-loop state machine; ③ Temporal or another workflow service.
- Maintenance: ① same as every other graph (`langgraph-flows.md`), each edge tested, diagram checked against the doc; ② new branches go into a big function (why this was done); ③ needs a resident service.
- License: LangGraph / checkpoint-postgres MIT (already in `requirements-runtime.txt`), no new dependency.
- Security: checkpoints in the home NAS PG, state holds flow fields only (`graphpg.secret_problem`), ⛔ no copy / replies.
- Decision: ①; the DB remains the truth, the graph only tracks position and waiting.

## Source of truth and periodic checks

- Truth = `gideon.idle_item.draft.publish` on the NAS; checkpoints (`gideon_graph`, thread `idle-publish:<key>`) only record position and can be rebuilt from the DB.
- Check: interrupted in `bin/gideon-dev graph status` = publishes waiting for the next round / Alex (one per active item); done threads are removed by `graph-prune-server` after the retention days.
- Checkpoint count: an unchanged DB while waiting for Alex causes no wake-up; waiting for link / review / phone busy / another sending wakes every round (about 4–5 each), all capped (`WAIT_MAX` /
  `REVIEW_MAX` turn into unknown at alex; another-sending is bounded by the other item's cap); listed threads end and get pruned.

## Deriving facts that change

`LAPS` and link / review pacing are constants in `publish.py` only; ⛔ don't copy numbers into docs.

## Agent fallback

All routing is code on the DB sub-step. Only `heal` asks a model (`idle-publish-cannot.md`): publish replies CANNOT →
after `tell`, `flush` enters `heal` → escalation subgraph judges the cause → fixable: `flush` → `ready` (resend images → `publish`) / not: wait for repair.
The subgraph runs in an empty context, not on the publish thread's checkpoint (⛔ no copy / replies in checkpoints). Judging is read-only; a mid-node crash re-judges next round;
an item in `heal` still occupies Muse, other items don't send images.

## Change / failure handling

- Checkpoint DB unreachable → publishing doesn't advance, log `发布 checkpoint: error:…`, retried next round; ⛔ no fallback to no checkpoints.
- Thread stuck running (crash in a node) → re-entered from that node next round; it re-reads the DB and side-effect nodes don't resend per the rules above.
- When a generic decision node is wired here, `alex` uses it and buttons resume by thread_id.
