# Generic decision node

> The node shared by every graph that waits for Alex's decision: code `src/gideon/decidegraph.py` (only via `adapters/flowgraph`); first user is the decision card
> `notify.owner_decide` (`src/gideon/ownerdecide.py`, usage `owner-decide.md`). The public MCP confirm card `mcp-confirm` uses it too. Tests `tests/test_ownerdecide_graph.py`,
> run_thread idempotency `tests/test_flowgraph_resume.py`. Inventory row `langgraph-inventory.md`. Topic card `topic-ask`: `ask-buttons.md`.

## The node

A business graph merges `Decide(hooks).nodes()` / `edges(end)` / `branches(end)` into its own `FG.build`, entry `record`; the business only supplies hooks (`decidegraph.Hooks`):
how the card looks (`card` / `result_card`), send / patch (`send` / `patch`), re-reading the object on click (`recheck` → ok / changed / closed / unreadable),
and what to execute (`execute`, via the executor only). The button table `choices` (key + label) is the **only copy**: buttons, hints, result card and toast come from it, and button values accept only its keys.

- **record**: persist `sending` (the checkpoint is the record). **send**: send the card; explicit rejection (`SendRejected`) → thread ends; network / timeout → still enter wait (the card may have arrived; a clickable button = it did); on re-entry with a message_id, don't resend (Feishu send key `<flow>:<id>` dedups for 1 hour).
  Before sending, check `WIRED_BUTTONS` (button keys feishu-bot has wired → which app receives, locked to bot routing by `services/feishu_bot/test_cardwire.py`):
  `button_key` not listed → send the body without buttons, add `UNWIRED_NOTE` (⛔ no buttons before wiring); same check when again patches for a new round (`Decide._card`). Wire a new flow in the bot and table first.
- **wait**: `interrupt({ask, wait, version})`. Button payload = `{<button_key>: id, thread: thread_id, wait: round, ver: object version, choice}`.
- **Claim** = `run_thread(resume={choice, event, message_id}, interrupt_id=…)`: thread lock + consume this one interrupt (pending → claimed under the lock);
  double clicks / Feishu redelivery get `ran=False` (lock held = in progress; interrupt consumed / round mismatch = done), ⛔ no second execution. The synchronous `judge_click` only reads the snapshot for the toast (within 3s),
  the real claim is in a background job. ⛔ No "reclaim after timeout": a dead process releases the lock and the next click continues from the last checkpoint (`continue`).
  Extra data (e.g. the clash card records who decided in `by`; with several deciders only they can resume) → `resume(extra=…)` merged into the resume value.
- **recheck**: re-read the business object before executing (version changed → void; closed → don't run; unreadable → back to pending). **mark**: record `pushing`.
  If the process dies later, the re-entered node is **execute**, which reads back the executor receipt for the same request_id (same rid replays, ⛔ no rerun), ⛔ without re-reading the object first.
- **execute**: request_id = `<flow>:<id>:<choice>:<nth>`. Success / skip → **finish** (done, result card); failure before side effects → **again**
  (back to pending, card patched with next-round buttons + reason; patch failed — hook raised or returned False, or no patch function — keep the round, old buttons still work); unknown → finish (unknown, card says ⛔ don't click again).
- Sending process died inside send (no message_id, no interrupt): a click = the card did arrive; `run_thread(update={message_id})` records it and continues without resending; this click doesn't execute, the toast asks to click again.

## Flow (decision card owner-decide = business check + generic node)

<!-- flowgraph:owner-decide -->
```mermaid
graph TD
    START --> check
    again --> wait
    check -.->|ok| record
    check -.->|refused| END
    execute -.->|done| finish
    execute -.->|retry| again
    execute -.->|unknown| finish
    finish --> END
    mark --> execute
    recheck -.->|changed| finish
    recheck -.->|closed| finish
    recheck -.->|go| mark
    recheck -.->|unreadable| again
    record --> send
    send -.-> wait
    send -.->|rejected| END
    wait --> recheck
```

check (this flow's own validation: arguments / item exists and open|blocked / not risky / dev-session dry-run; item version = hash of title / kind / expert / acceptance / notes)
refused, or card rejected → the thread is deleted (the same request_id can restart once fixed), the caller gets BeforeEffectError.

**`drop_thread(cp, flow, id, checkpoint_id=None)` re-checks under the thread lock**: callers delete after run_thread releases the lock,
and another round may meanwhile have deleted the old thread and sent a new card → delete and return True only if the latest checkpoint is still unsent (`state` ∈ `DROPPABLE` = rejected / refused, no message_id)
and equals the checkpoint_id the caller saw (`Run.checkpoint_id`, compared if given); lock held elsewhere / not that rejection / a finished tombstone → leave it, return False.
**Changed graph** (waiting node renamed / removed, `flowgraph.compat_problem`): `judge_click` returns `error` (toast "can't read… not executed" + error log),
claiming `run_thread` raises FlowError, ⛔ never silently "already handled" (see "graph versions" in `graph-checkpoint.md`).

## Differences from the old hand-written file state machine

- State moved from `<state dir>/feishu/owner_decide.json` + flock to NAS PG checkpoints (`owner-decide:<id>`); the old file is unused, and cards sent before (no round in the button) reply that they are stale, please resend.
- `RECLAIM_S` reclaim, claim tokens and the old-job guard are replaced by the thread lock (held = in progress; released when the process dies).
- A click before the send call returned: the old version claimed and ran; now the sender still holds the lock, this click doesn't run (toast says it will continue), click again after sending.
- Also fixed: re-entry reads the receipt first; queue.add `only_open` rechecks open under the lock; a version change voids the old card; repeated resume gives ran=False and resumes by interrupt id;
  button labels have one source here (capability-gap card reply criteria: `capability-gap.md`).

## Off-the-shelf evaluation

- Candidates: ① LangGraph interrupt / resume + PG checkpoints (repo has `flowgraph.pg_checkpointer` / `run_thread`); ② keep the JSON file + flock state machine; ③ a Feishu Approval app.
- Maintenance: ① same as other graphs, every edge tested, diagram checked, reused by caldiff / capability gap / pool ordering; ② each flow writes its own claim / reclaim / tokens (the source of leftover bugs); ③ needs approval definitions, callbacks, and a second source of truth.
- License: LangGraph MIT, langgraph-checkpoint-postgres MIT (in `requirements-runtime.txt`), no new dependency.
- Security: buttons accept Alex only (bot checks identity); callbacks only run capabilities hard-coded in hooks (⛔ no caller-supplied command); checkpoints in the home NAS PG, state checked for secrets before persisting (`graphpg.secret_problem`).
- Decision: ①: no new dependency; thread lock + interrupt id are exactly "claim under one lock, only this card".

## Source of truth and periodic checks

- Flow state = PG `gideon_graph` checkpoints; execution result = executor receipt (request_id); button labels = each flow's `choices`; item version fields = `ownerdecide.VERSION_FIELDS`.
- Check `bin/gideon-dev graph status`: piling interrupted = nobody clicked; piling running = processing died and nobody clicked again (a click continues).

## Deriving facts that change

Decision state is read live: `bin/gideon-owner-dm status --ask od-…` (server, reads the thread snapshot); ⛔ don't copy state into docs.

## Agent fallback

All code (round, version, state), no model.

## Change / failure handling

- NAS PG unreachable: before sending → BeforeEffectError (not sent); on click → toast that the record can't be read and nothing ran; click again after recovery.
- A new deciding flow: inherit `DecideState`, write hooks, merge the nodes, ⛔ no separate claim / confirm logic; mail schedule confirm card caldiff is wired (`gmail-caldiff-flow.md`), capability gap and pool ordering are wired in their own migrations.
