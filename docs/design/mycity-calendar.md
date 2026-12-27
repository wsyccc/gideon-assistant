# MyCity community classes: calendar reconciliation / change alerts / open spots / login cadence

Continues `docs/design/mycity.md` (login, verification code, data shape). Code: `services/mycity/courses.py` (planning), `watch.py` (execution, ledger, pushes).
## Reuse / source of truth / inference

- Candidates: A subscribe to a MyCity ICS export (there is none); B write our own CalDAV client; C reuse Gideon's calendar write capabilities.
  C's iCloud pitfalls (time zones, EXDATE, near-name duplicate check) are already solved, B would hit them again; C goes through the executor (request_id, read-back, duplicate check before write), B bypasses it.
  Decision: C (`calendar.create_recurring` etc.); this module only plans steps and keeps the ledger.
- Truth: courses = the MyCity API (once per login slot); write success = executor receipt; claiming / lost state -> read the family calendar
  (`calendar_same.lookup_real`). Weekday, series start, cancelled weeks, changed sessions are recomputed every round; "today" in home_tz.

## What a course looks like in the calendar

- Multiple sessions = one weekly series (`calendar.create_recurring`): BYDAY = the regular weekday (regular time,
  occurring more than once; a single make-up Wednesday does not count), DTSTART = the first session on the regular
  weekday (never a make-up first session: the capability rejects it by BYDAY), UNTIL = the last session. A single-session course = a one-off event.
- Follow-up steps (after the series exists, `follow_ops`): notes (course number / room / session count / course page,
  `update_event` series); weeks missing from the API -> `cancel_occurrence`; a session with a different time / venue ->
  `update_event` scope=occurrence (time + location in one step); make-ups off the regular weekday, a second session the
  same day, or a session cancelled then restored -> created individually (`create_event`); if its end / venue changes ->
  `update_event` (require_single); if withdrawn -> `delete_event`. Edits / deletes of individual sessions carry the
  original start (past ones remain findable); if the new session was not created, the old one that day is ⛔ not deleted.

## Conflict check before creating

See the sources section of `course-conflict.md`.

## Calendar ledger (`cal` in state.json, one entry per course) and request_id

- The ledger records: signature sig (hash of title / weekday / time / range / location / room / one-off or series / series start),
  generation gen, series rid and the uid **actually** created (a `-r1` retry's uid is what later steps target), notes
  hash, cancelled dates, changed sessions, individually created {dateTtime: uid}, covered, per-step success count k, old series pending deletion (possibly several generations).
- Each round diffs "how the course should look now" against the ledger and plans only missing steps.
- Series rid = `myr-<course no>-<signature>-v<gen>`: a new signature -> next-generation series (force_new); its
  follow-ups are written first, and only once each is confirmed is the old series (uid + title) and its individual
  sessions deleted (failed deletes retried; not "in sync" meanwhile). Generations are counted per course number outside
  the ledger (gens), so B-then-back-to-A is a new generation and ⛔ never reuses A's deleted series id (the executor would replay the old receipt with nothing in the calendar).
- Follow-up rid = series rid + identity (n / x<date> / o<date> / e<date><time> / d<date><time>) + success count for
  that identity + param hash: retries replay the same id; flip-flops (17 -> 18 -> 17) get a new count.
- failed (incl. rejected / needs_clarification) -> `-rN` next round, at most 3, reported once on giving up (retry counts are kept even while the course is temporarily gone); unknown /
  running ⛔ never re-run, reported once for Alex to check. Raw capability text only goes to logs.
- Only today onward is touched, except a new series backfills past sessions (mid-term registration); an unfinished backfill continues next round.
- State lost: for a first-seen course, read that day's calendar; an entry matching UID `gideon-myr-<course no>-<signature>-v<gen>` + title is reclaimed (generation, cancelled dates and
  individual sessions included); k restarts at 0 and identical params replay the original receipts.
- Unknown results (creating the main entry / cancelling one session / deleting the main entry) are not rewritten; verify by reading the calendar: uncertain ledger entries in `mycity-flow.md`.

## Already in the calendar (calendar-same criteria, rechecked every login)

For new (and previously claimed / unsure) courses, read the date of the first session not yet held: Alex added the
whole course (identical series with **every** later session at the same time, or identical one-off) -> claim it, never edit; he added only
that session (identical) -> create the series but skip it (covered = "dateTtime"; other sessions that day are still created); his entry must be timed and be that session (an all-day placeholder ⛔ does not count); similar but not
identical -> leave it, report once per signature; if he deletes / edits it, the next round follows (covered is re-evaluated: deleted -> created individually; edited so it no longer matches -> say so once).
A claimed course with a session cancelled / retimed / added -> the course-change subgraph edits his entry (`mycity-flow.md`). Calendar unreadable: keep
claimed / unsure state; first-seen courses are created (the capability's duplicate check is the backstop).

## Withdrawn / cancelled / finished

Disappeared from the API: self-created and not yet started -> delete the whole entry and individual sessions; started
(judged by the current instant, not the date: withdrawing on the evening of the first session keeps that day's session)
-> cancel only sessions from now on and future individual ones; claimed / unsure ones are untouched. Once the main entry
is deleted, record it (main_gone): afterwards delete only remaining individual sessions; if the course returns -> a new
generation, ⛔ never deleting the already-deleted main entry again. If all unfinished courses vanish at once, wait for confirmation in the next day's slot;
past that slot, record afresh from the new empty read. Finished courses disappearing: do nothing.

## Change alerts

Old vs new snapshot per course number (only sessions from today on; overall time / location also computed from those;
multiple sessions on one day compared as a group): new registration / cancelled / time changed / location changed /
room changed / one session's time changed / one session's venue changed / session cancelled / session added.
A round's changes + calendar outcomes are sent via Elsa `mycity`; "in sync" only when the calendar really matches. Recipients of course changes and open spots are set by that category:
`mycity` posts in the 「Mia课程通知」 (course notices) group and reads back from the group, no DM, no Bark fallback (the agent-read notice uses the same category); pending history records route by the category they were sent with.
Login / format problems are DMed to Alex by the system bot (`mycity.ops`), raw errors only in the final "details" line. Push rids include the enqueue time (the same words another day are a new message);
failures resend with a new rid, at most 3 times; an "open spot" resend is dropped if the class filled again / was unsubscribed, and the text includes when it was seen (the push capability dedupes identical text for 24 hours).

## Open-spot alerts (`spots.py`)

Source of truth = the course JSON embedded in the public PerfectMind course page `…/CoursesLandingPage?courseId=<EventId>`:
⛔ no login, ⛔ no verification code, checked every 15 minutes. EventId must match; marked full counts as full (spots = 0);
spots / full / registration-closed flags / deadline present but unrecognised = not read this time (⛔ never treated as
open). A subscription is recorded only after one successful page read; full -> open spot alerts once, full again re-arms
(already open when subscribing: say so immediately, ⛔ not again next round; page unreadable this round: hold pending
resends); registration deadline / course end -> auto-unsubscribe with a notice; 3 consecutive read failures reported once.
Command `watch.py spots add|remove|list <link / EventId / registered course no>` (watcher holding the lock -> exit 75,
nothing done); subscribing / unsubscribing from an Elsa conversation is tracked separately.

## Login cadence and state

Login slots and backoff: see `docs/design/mycity.md`. Before pushing, pending messages are queued first, then state is saved.
Dev / dispatch sessions only save real login bookkeeping; used mails still go to the trash. `--real` enables calendar and push writes.
`--force` skips slots and ordinary backoff, still honours the stop after a rejected password, and reschedules the next slot from now.
State `~/.local/state/gideon/mycity/state.json` (0600; unreadable -> skip this round, ⛔ never treated as an empty ledger):
snapshot, calendar ledger, subscriptions, login bookkeeping, used-mail hashes; ⛔ no secrets.

## Agent fallback

None for the calendar half: when the API is not recognised, agent-read courses only produce an explanatory push to Alex, ⛔ no calendar writes (see `docs/design/mycity.md`).

## Future changes / failure handling

- When the calendar has not caught up, the push ⛔ never says "in sync".
