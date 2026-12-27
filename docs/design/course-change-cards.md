# Course-change subgraph, continued: decision / undo threads and dedup

> Main page `docs/design/course-change.md`; code `services/course_change/cards.py`; tests `services/course_change/test_cards.py`.

## Two decidegraph threads

Both use the generic decision node (`decide-graph.md`), threads in NAS PG (`course-ask:<ticket>` / `course-undo:<ticket>`), cards DMed to Alex by the "Gideon system" bot,
buttons accept only Alex. The graph is the same as owner-decide's decision part:

<!-- flowgraph:course-undo -->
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

- **Decision** (button key `coursechg`: 「按卡上改日历」 (change the calendar as on the card) / 「不改」 (don't)): ticket = hash of this batch's write-plan dedup keys + result-defining params (date / time / duration; notes / location / title don't count)
  → one card for the same ambiguous change from several sources. Before executing, reread the calendar; what already matches the card or whose day has passed isn't written (all → closed);
  writes use request_id = `<original request_id>:ok:<param fingerprint>` (n-th press adds `:n`; the fingerprint means a lesson written earlier with another time won't be rejected by the executor forever).
- **Undo** (button key `courseundo`: 「撤销」 (undo)): ticket = hash of this batch's request_ids. Reread the calendar before executing and undo only what still looks as we wrote it (`core.in_place`;
  hand-edited ones stay); past `[notify].undo_days` → not executed. A cancellation → recreate a one-off at the same time (`create_event force_new`, stated in notes);
  a time change → move back (`move_occurrence` overriding the same RECURRENCE-ID); a make-up → delete the self-created one (`delete_event`). request_id = `course-undo:<original request_id>`.
- Card not sent (no system bot / recipient, API rejected) → thread deleted, restarted next round with the same ticket; network / timeout → keep waiting (a pressable button = it arrived).
- Button callback entry `cards.handle_action(value, is_owner, message_id, patch, event_id, run)` (like gapdecide); feishu-bot's card callback forwards to it
  (wiring in `services/feishu_bot/bot.py` / `listener.py`, owned by gideon-dev, scheduled in progress).

## Dedup and duplicate handling

- Same change from several sources (mail + reminder + chat): once the first writes, the calendar has changed and later matches say "unaffected"; if the calendar read is still old → same request_id replays in the executor → silent.
  Sources that disagree (same lesson moved to different times) → the executor rejects the same request_id with different params → card, ⛔ no later overwrite.
- The same notice after an undo: the cancelled occurrence is no longer in the series → unaffected; a time change replays the same request_id → silent (respects Alex's undo).
- Afterwards notification request_id = hash of this batch's write request_ids; "not sure" notices = reason + entry hash: a rerun of the same notice is deduped by the executor for 24h.

## Existing-solution review

- Candidates: (1) the generic decision node `decidegraph` (in repo, used by owner-decide / capability gap); (2) an own confirm-card state machine (the old caldiff file + flock); (3) Feishu approval app.
- Maintenance: (1) claim / redelivery / resume already tested; (2) one per flow, the source of leftovers; (3) separate approval definition and callback.
- License: LangGraph / checkpoint-postgres MIT (already a dependency). Security: buttons accept only Alex; the callback only runs calendar capabilities fixed in the hooks.
- Conclusion: use (1) directly — decision and undo only write hooks (card, reread calendar, execute), claim / resume reused.

## Source of truth and periodic review

Progress truth of decision / undo = PG threads (`course-ask:*` / `course-undo:*`); write-result truth = executor receipts. Check periodically with `bin/gideon-dev graph status`.

## How changing facts are derived

Undo deadline = batch.day + `[notify].undo_days`; whether to undo / write is computed by rereading the calendar when the button is pressed (`core.in_place`), ⛔ never from the send-time snapshot.

## Agent fallback

Both parts are pure code (rounds, calendar state, expiry), no model.

## Future changes / failure handling

- Button wiring: the system bot forwards `coursechg` / `courseundo` to `cards.handle_action` (`services/feishu_bot/clashwire.py`); cards sent before wiring can still be pressed (the thread keeps waiting).
- NAS PG unreachable: before the card → starting the thread fails, the main graph records the `undo` / `asked` error and the source comes again next round (same ticket, no extra cards).
- Undoing "cancel one occurrence" currently recreates a one-off; once restore_occurrence ships, restore it as it was.
