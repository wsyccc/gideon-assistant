# Schedule-change mail diff: LangGraph graph and confirm-card thread

> Criteria and first case: `gmail-caldiff.md` (this page only covers the flow); code `services/gmail_watch/caldiff_flow.py` (main graph),
> `caldiff_cards.py` (confirm card = generic decision-node thread, `decide-graph.md`), `caldiff.py` (pure functions: prefilter / calendar normalising / prompt / diff / pre-write recheck / rendering).
> Tests `services/gmail_watch/test_caldiff_flow.py` (every edge), `test_caldiff_cards.py` (buttons), `test_caldiff.py` (criteria replay).

## Main graph gmail-caldiff (one run per mail, no checkpoint)

<!-- flowgraph:gmail-caldiff -->
```mermaid
graph TD
    START --> screen
    ask --> END
    course -.->|go| read
    course -.->|retry| END
    diff -.-> ask
    diff -.->|dry| END
    diff -.->|skip| END
    extract -.->|go| widen
    extract -.->|retry| END
    extract -.->|skip| END
    lookup -.->|fresh| course
    lookup -.->|retry| END
    lookup -.->|sent| END
    lookup -.->|unknown| END
    read -.->|go| extract
    read -.->|retry| END
    screen -.->|go| lookup
    screen -.->|skip| END
    widen -.->|go| diff
    widen -.->|retry| END
```

- **screen**: code prefilter `is_schedule_candidate`; not schedule → skip (no model, no calendar).
- **lookup**: confirm-card thread (`caldiff:<proposal id>`) / old file proposal store (read-only, ⛔ no resend in the first round after a criterion change) → already sent = sent,
  card send outcome unknown = unknown (⛔ no resend); store unreadable → retry. Not checked in dry-run.
- **course**: sender / organisation has a name registered in `config/course_change.toml` (`core.courses_for`) → course-change subgraph `course-change`
  (`course-change.md`: certain changes are written directly and reported afterwards with undo; ambiguous ones get its decision card). This source only writes the notice adapter `notice_of`.
  Subgraph extraction / calendar read failed, or decision card not sent / rejected → retry (calendar writes are idempotent by rid, a rerun only replays); course registry unreadable → no subgraph.
- **read / extract / widen**: read calendar → model extracts → widen the read if needed; any step failing → retry (gmail-watch at most 3 times).
- **diff**: `diff_calendar` (deterministic gate) → `drop_handled_days` removes days the chat calendar already handled (known from the entry graph) → then, per subgraph item conclusion
  (only auto / ask; noop kept), remove changes on that item's day that match **its own lesson** (`courses_for(change)`, series uid / keywords);
  a question is removed when all its days fall inside (no keyword check, a known bug). ⛔ Never two cards for one thing, ⛔ never miss a real cancellation. Nothing left → skip; dry-run → proposal only.
- **ask**: start the confirm-card thread (next section). Sent → sent; outcome unknown → unknown; not sent (error before sending / clear rejection) / store unreachable → retry (thread deleted, restarted next round).

## Confirm-card thread caldiff (generic decision node)

<!-- flowgraph:caldiff -->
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

- Elsa DMs the card to Alex (`gmail.private`); the button table `caldiff_cards.CHOICES` is the only one: writable actions → 「确认写入日历 / 忽略」 (write to calendar / ignore), only questions → 「知道了」 (got it).
  Button value = proposal id + thread + round + version (hash of actions / questions / nonce) + choice; feishu-bot (Elsa app) accepts only Alex.
- **recheck**: past `ttl_days` (default 7) → closed, result card 「已过期」 (expired), nothing executed. **execute**: 「忽略 / 知道了」 write nothing; confirm first turns the card into 「⏳ 正在写入」 (writing),
  then per item: executor already has a receipt for this rid → replay by it (⛔ rechecking first would fail a completed one); else pre-write recheck (`_preflight_check`: by today's local date,
  passed / rescheduled / renamed / duration changed / substitute session / added by hand → don't write) then write via the executor and read back. All items ok → done; any unknown → unknown (card says ⛔ don't press again);
  any failure → final state (card lists reasons per item, ⛔ no endless retries). Executor not built (before side effects) → again: back to pending, next round of buttons, press again.
- Claim = `run_thread(resume, interrupt_id)`: a double press / Feishu redelivery gets ran=False, ⛔ no second write. Process died mid-write: at feishu-bot start
  `bot.recover_caldiff` → `caldiff_cards.recover` continues threads with "next, no interrupt, not sending" (re-enters execute, replaying by receipt first); cards nobody pressed stay.
- Card update: immediate retries after 0 / 2 / 5 seconds; only a final result card that still fails goes to the background (a next-round button card that can't update keeps the old round).
  A thread whose process died while sending the card is ⛔ not resumed by start (returns unknown). Calendar writing registers an autosync in-flight marker (no code swap in between).

## Differences from the old version (file state machine)

- File store + flock + nonce + claimed_ts → PG thread; the old file is read-only (to recognise sent ones); old cards without wait answer 「已失效」 (no longer valid).
- A rejected send re-extracts on retry; an unbuilt executor can be pressed again; course-organisation mail goes to the subgraph.

## Duplicate-handling check (`langgraph-flows.md` checklist)

Each mail runs once (done records `alex.cd`); days the chat calendar already handled are removed via known; the course subgraph replays silently by event rid; card notes / own_cal: `caldiff-own-cal.md`.

## Live run

`bin/gideon-python services/gmail_watch/caldiff.py --imap-uid <UID> [--today …] [--course] [--real]`: dry-run by default (reads the real calendar + real model,
starts no thread, sends no card; with `--course` the course subgraph also only judges), prints status / course / proposal / card. Runs only on server (runs_on of calendar.events).

## Existing-solution review

- Candidates: (1) LangGraph + the generic decision node `decidegraph`; (2) keep the file + flock state machine; (3) Feishu approval app. (2) is the source of leftovers; (3) adds a second source of truth.
- Conclusion: use (1) — MIT, already a dependency; buttons accept only Alex, calendar writes go through the executor, checkpoints are checked for secrets, mail text is untrusted data.

## Source of truth, derivation, fallback

- Calendar: iCloud; write results: executor receipts; card progress: PG threads `caldiff:*`; course registry: `config/course_change.toml`.
- In `bin/gideon-dev graph status`, interrupted `caldiff` = cards not pressed (expired after 7 days); running = the process died, restart feishu-bot.
- "Today" is local; card validity = send time + `[schedule_diff].ttl_days`; the calendar is reread when pressed, ⛔ never the send-time snapshot.
- The model is used only in extract (`gmail-caldiff`) and the course subgraph (`course-change`); all failed → retry, ⛔ no keyword guessing.

## Future changes / failure handling

- Synology PG unreachable: before the card → retry (gmail-watch gives up on the mail after 3); on a button press → toast 「读不了,这次没执行」 (unreadable, not executed), press again after recovery.
- The course subgraph's decision / undo card buttons are wired (`course-clash-card.md`, wiring); cards sent before wiring can be pressed too.
- Leftovers: `caldiff-own-cal.md`; open items in the `caldiff.py` criteria are fixed in the pure functions.
