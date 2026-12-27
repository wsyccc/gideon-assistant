# Check conflicts before a new lesson enters the calendar: subgraph course-conflict + decision card course-clash

> Why: community classes clashing with After school were written straight to the calendar. A new lesson that overlaps must ask Alex which one gives way.
> Related: per-segment pause of the school-day blocks (last day, resume date open) is in `school-day.md`.
> Code `services/course_change/conflict.py`; tests `services/course_change/test_conflict.py` (+ wiring tests of the three sources).

## Who goes through it

All three calendar-writing paths call `conflict.gate(new, deps, today=…)` before writing a new lesson / new time (one criterion, ⛔ no per-path copies):

| Source | Wired at | Lesson identity (ticket) | Card carries the write plan? |
| --- | --- | --- | --- |
| MyCity new registration / new series generation | `services/mycity/watch.py::_clash` (before creating the series) | `myr:<course no>:<weekday + time hash>` (room / location changes aren't a new question) | No: after Alex decides, the next login slot creates it |
| Course-change subgraph (make-up / reschedule) | the **conflict** node in `flow.py` (decide → conflict → act) | write-plan dedup key + new time (moving to A vs B are two questions) | Yes: original request_id |
| Chat scheduling (agreed make-up lesson) | `services/convo_cal/watch.py::_clash` (before create_event) | write-plan request_id (without retry suffix -r<n>) | Yes: original request_id |

Cancelling an occurrence takes no new time, so no check. Dev / dispatch sessions (dry-run) still judge against the real calendar, just send no card. Per source:

- **MyCity** (after claiming, before creating / regenerating with a new time): clash → not created this round, after the card is delivered say once "decide on the conflict card" (result `clash`); "don't add" → `skip`;
  card not sent or read-back unverified → neither create nor report, check the original thread next slot. Its own generations (`gideon-myr-<course no>-`) and occurrences Alex added (covered) don't count. The decision is stored in state
  (`clash_skip` / `clash_ok`, recognised even after the thread is pruned); regenerations with unchanged time (`_same_hours`) aren't checked (⛔ don't block the regeneration of a lesson that already clashed).
- **Course-change subgraph** conflict node: on a clash don't write, the card carries the action; "don't add" → drop; unreadable / card not sent → the whole notice `status=unreadable`, retry next round
  (⛔ don't fall back to the plain decision card: pressing it would skip the conflict check).
- **Chat calendar** 5b: on a clash don't write, wait for the conflict card (once per conflict); "don't add" → skip; unreadable / card not sent → judge again next round (⛔ don't record as asked).
  Wired in production only; tests / branches with a fake calendar don't use it.

## Check subgraph

<!-- flowgraph:course-conflict -->
```mermaid
graph TD
    START --> read
    ask --> END
    check -.-> decided
    check -.->|clear| END
    decided -.-> ask
    decided -.->|end| END
    read -.-> check
    read -.->|end| END
```

- **read**: read the family calendar from the lesson's first to last occurrence (calendar.events, ≤62 days per chunk); unreadable → `unreadable` (the source doesn't write this round, rechecks next; ⛔ never treated as no clash).
- **check** (pure code `clashes`): each occurrence × each timed entry of **Mia's** in the calendar (series already expanded by calendar.events), overlapping time = clash;
  touching ends don't count. "Mia's" = uid `gideon-schoolday-*` (school-day blocks) / `gideon-myr-*` (community classes), or the title contains a registered course's calendar keyword from `config/course_change.toml`
  / `[conflict].child_words` (default Mia). All-day placeholders and the lesson itself (same uid / title / `own_prefixes`: this MyCity course's
  self-created generations `gideon-myr-<course no>-`) don't count; MyCity occurrences Alex added (covered, to be cancelled on the series) aren't part of the lesson's time slots.
- **decided**: ticket = lesson identity (⛔ not dates / the set of old series: a calendar exception, or fewer clashes after "stop the old one", would send more cards). Read the decision thread:
  decided "add anyway / stop the old" and every old series clashing now was on that card → `clear`; a new old series not on the card → a second card (ticket = lesson identity + those series uids);
  "don't add" → `skip`; outcome unknown → `held` (⛔ no rerun); still waiting → `held`; none / the card never reached Alex (thread stuck in sending / rejected) → **ask**
  (starting the thread resumes or deletes and restarts it). Decision store unreadable → `held` + `unsent`. A decided thread pruned by graph prune after two weeks (`state=pruned`, the choice is unreadable)
  → `held` + `unsent` + `pruned` (⛔ no guessing; MyCity remembers "don't add" in its own `clash_skip`, still neither creating nor asking).
- **ask**: start the decision thread and send the card → `held`; card not sent (error / rejected) → `held` + **`unsent`**: the source ⛔ must not record it as handled / asked, retry next round
  (course-change: whole notice `status=unreadable`; chat calendar: this item complete=False; MyCity: not created, no "decide on the card").
  Each rerun only reads the thread, so one lesson gets one card.

## Decision card course-clash

Three options (stop the old one from a date / keep both / don't add), one-sentence reply parsing, execution and request_id, wiring: see **`course-clash-card.md`**.

## Existing-solution review

- Alternatives: calendar clients warn only on manual creation, not API writes; per-source overlap checks would drift. Conclusion: one LangGraph subgraph with the generic decision node (MIT, no new dependency; writes via the executor, buttons only Alex): "same child" and "how to stop the old one" need this repo's school-day blocks and course registry.
## Source of truth and periodic review

- Conflict truth = the iCloud family calendar (each occurrence expanded by calendar.events); decision progress = PG threads `course-clash:*`; pause truth = `school_day.toml` + override file.
- Check periodically: `course-clash` interrupted threads piling up in `bin/gideon-dev graph status` = cards nobody pressed (the source stays held, the lesson never entered the calendar).

## How changing facts are derived

Read window = lesson's first to last occurrence; the button's default first stopped day = the first clash day; both computed by code, ⛔ no hard-coded dates.

## Agent fallback

The model is used only in the `reply` parsing step; all failed / invalid → don't execute, answer 「没听懂」 (didn't understand), buttons still work. Clash judging, ticket and how to stop are all code.

## Future changes / failure handling

- Open follow-ups: no re-read before execution, chat time changes unchecked, card-written lessons not in own_cal, a third card, plain decision cards without a conflict check, "don't add" keeping the old generation of a time change.
- A second child: `[conflict].child_words` only knows Mia; judging per child needs the child's name on lessons.
- Card sent but not pressed: the source never writes the new lesson (better missing than wrong); if Alex adds it by hand, MyCity's "already in the calendar" claim still works (before the conflict check).
- Wrong choice: restore a pause with `calendar.school_day_pause clear=true` or a resume date; restore cancelled occurrences with the undo card / by hand.
