# Capability gap flow diagrams (continuation of `capability-gap.md`)

> Home page `capability-gap.md`. Code `services/feishu_bot/gapwatch.py` (main graph `GapFlow`) + `gapdecide.py` (decision thread, `decide-graph.md`);
> tests `services/feishu_bot/test_gapflow.py` (every edge, `missing_edges == []`) and the older `test_gaps.py` / `test_gap_yes_words.py`.

## Two graphs, and why

- **Per-round main graph `capability-gap-tick`** (gap-watch cron, server): each new / scheduled gap starts from the current gaps.json, **no checkpoint**
  (gaps.json is the truth, `plan_first_fail` / `deploy_warned` / `blocked_note` / terminal states are the resume points; re-read each round, stop if unchanged).
- **Decision thread `capability-gap`** (`capability-gap:<gap id>`, NAS PG): cron sends the card, the bot process receives the reply / tap, waiting for Alex across processes with the generic decision node + hooks `GapHooks`.

## Per-round main graph

<!-- flowgraph:capability-gap-tick -->
```mermaid
graph TD
    START --> load
    asker --> settle
    catalog -.-> covered
    catalog -.->|ok| plan
    covered --> END
    have --> END
    load -.->|new| quota
    load -.->|other| END
    load -.->|scheduled| track
    notify -.-> asker
    notify -.-> settle
    notify -.->|dry| END
    plan -.-> covered
    plan -.-> have
    plan -.-> retry
    plan -.-> template
    plan -.->|ok| propose
    propose --> END
    quota -.->|full| END
    quota -.->|ok| catalog
    retry --> END
    settle --> END
    template --> propose
    track -.->|tell| notify
    track -.->|unreadable| END
    track -.->|waiting| END
```

- **load**: re-reads gaps.json on entry, status is the route (new → plan / scheduled → track / proposed waits for the other thread / rest untouched).
- **quota**: today's plans reach `MAX_PROPOSALS_PER_DAY` → stop this round (`daily-cap`, the propose loop stops with it). **catalog**: catalog comparison (`capcatalog.asks_stored_credential`).
- **plan**: one `run_agent` (runner default chain Qwen → Codex → agy → Claude) + `parse_plan` code check → have (already added and its item really done) /
  covered (plan asks for an already stored credential) / ok / retry (within PLAN_WAIT) / template (timed out, short template).
- **propose**: starts the decision thread (`gapdecide.start`) and sends the button card; dry-run only prints. **track → notify → asker → settle**: follows progress, same as the old progress.

## Decision thread

<!-- flowgraph:capability-gap -->
```mermaid
graph TD
    START --> record
    again --> wait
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

- **send** (hook): the system bot sends a 「确认执行 / 取消」 (confirm / cancel) button card (`gapdecide.CHOICES`, button value `capgap` + thread + round + plan version); only once sent record proposed +
  `proposal_mid` + today's plan count and tell the asker's thread the plan was DMed. On an exception → thread ends and is deleted, gaps.json stays new with `sent_plan`, **resent verbatim** next round (Feishu dedups the send key for 1 hour,
  a lost response returns the old card, versions must match); a leftover "rejected" thread is deleted by start first. Card sent but bookkeeping failed → `start` records it from the thread (`settle_sent`). No message_id read back → `unknown` + record the plan
  (⛔ no resend; if the card arrived it still works, the thread id is added when the item is filed).
- **wait**: button taps (`bot.handle_card_action` → `gapdecide.handle_action`, Alex only) and text replies (`gaps.handle_reply` decides yes / no → `gapdecide.reply`)
  resume the **same** interrupt: first one wins, the second gets `ran=False`, ⛔ never one backlog item per path.
- **recheck**: re-read gaps.json: not proposed / unknown → closed (state the real status); plan hash changed → changed (old card void).
- **execute** (hook, after mark = pushing): confirm = `gaps.schedule` (first dedup by the "gap <id>" tag in notes = readback, request_id written in notes) → gaps.json scheduled;
  cancel = dropped (30-day cooldown). Filing raising, or filed but writing back to gaps.json failing → failed → again (back to pending, card gets the next round of buttons; dedup makes retry safe, ⛔ not recorded unknown).
- Plain-text DM plans from before the change (no thread): a text reply first adopts them into a thread (record carries the original message_id, send doesn't resend, result doesn't edit a card), then resumes;
  process gone mid-thread (next is not wait): a text reply first runs to the wait then resumes (same as the button's continue); if a button holds the thread lock → reply "being processed" (⛔ never say nothing was filed).
- One gap failing in the main graph only logs `<gap>:error:<type>`, ⛔ not sinking later gaps; no plan thread id → no thread reply.

## Differences from the old version (behaviour)

- Plans are button cards instead of plain DMs; text replies still match `gaps.PROPOSAL_YES` (incl. 「确认执行」) as a fallback.
- The bot judges "this replies to the plan" only by an explicit reply target (`reply_anchor`): text typed in a thread that also has a pending confirm card / coordination plan / system plan is not taken,
  it says tapping the plan card's button is most precise; the old version took parent (= thread root = the plan) as replying to it and a model picking gap_confirm filed the item.
- A filing failure reply adds "or tap 「确认执行」 to retry"; other result lines (`propose` / `progress` returns, cron log) match the old ones item by item (replay test locks).

## Why planning does not use the escalation subgraph

Planning is a single "one structured answer + code check" call, not "program stuck → model picks an allowlisted action → execute → read back"; `langgraph-ladder.md` (division with runner)
says such calls stay `run_agent(task)` on CHAIN. Forcing it would stuff the plan into `{action, args}` with an empty act, and change "invalid plan = queue a retry this round". All unavailable still sends the template after PLAN_WAIT.

## Off-the-shelf evaluation

- Candidates: (1) two LangGraph graphs (main graph without checkpoint + decision thread on the generic decision node); (2) one PG thread for the whole life (park interrupts for planning / tracking); (3) keep the hand-written three-state table.
- Maintenance: (1) reuses `flowgraph` + `decidegraph`, button / claim / redelivery criteria shared with decision cards; (2) writes a checkpoint per tracked gap every 5 minutes just to "see the wait in the graph"; (3) separate claims for text and button, which is how leftovers arose.
- License: LangGraph / langgraph-checkpoint-postgres MIT, already in `requirements-runtime.txt`, no new dependency.
- Security: buttons and text replies are Alex only; execution only files or drops (⛔ no caller-supplied command); checkpoints go to the home NAS PG, no secrets in state.
- Conclusion: build (1): no new dependency, checkpoint only where the wait really crosses processes, the rest reruns from the truth each round.

## Source of truth and periodic checks

Gap status = server `feishu/gaps.json`; where the decision wait is = PG `gideon_graph` thread `capability-gap:<gap id>`; backlog truth = NAS gideon DB.
Check `bin/gideon-dev graph status` (piling interrupted = plan cards nobody taps), gap-watch log.

## Deriving changing facts

Where a gap stands is read from gaps.json + the thread snapshot, ⛔ not copied into docs; plan version = hash of the plan content (`gapdecide.version_of`), computed.

## Agent fallback

The model only plans in the plan node (registered `capability-gap-plan`); total failure → queued retry within PLAN_WAIT, then the short template. Decision and tracking are all code.

## What may change / failure handling

- NAS PG down: propose records `propose-error` (still new, retried next round); a text reply answers that the decision thread cannot be read; so does the button toast.
- Turning other "reply 「做」 to run" text cards into button cards is not part of this flow, separate item.
