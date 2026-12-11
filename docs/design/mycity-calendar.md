# MyCity community classes: calendar reconciliation / change alerts / open spots / login cadence

Continues `docs/design/mycity.md` (login, verification code, data shape). Code: `services/mycity/courses.py` (planning), `watch.py` (execution, ledger, pushes).

## Reuse / source of truth / inference

- Calendar half: MyCity has no ICS export and a home-grown CalDAV client would bypass the executor, so we reuse Gideon's
  calendar write capabilities (`calendar.create_recurring` etc.: iCloud pitfalls, request_id, read-back, duplicate check
  built in); this module only plans steps and keeps the ledger.
- Truth: courses = the MyCity API (once per login slot); write success = executor receipt; lost state -> read that day's
  calendar (`calendar_same.lookup_real`). Weekday, start, cancelled weeks, changed sessions are recomputed every round; "today" in home_tz.

## What a course looks like in the calendar

- Multiple sessions = one weekly series (`calendar.create_recurring`): BYDAY = the regular weekday (regular time,
  occurring more than once; a single make-up Wednesday does not count), DTSTART = the first session on the regular
  weekday (never a make-up first session: the capability rejects it by BYDAY), UNTIL = the last session. A single-session course = a one-off event.
- Follow-up steps (after the series exists, `follow_ops`): notes (course number / room / session count / course page,
  `update_event` series); weeks missing from the API -> `cancel_occurrence`; a session with a different time / venue ->
  `update_event` scope=occurrence (time + location in one step); make-ups off the regular weekday, a second session the
  same day, or a session cancelled then restored -> created individually (`create_event`); if its end / venue changes ->
  `update_event` (require_single); if withdrawn -> `delete_event`. Edits / deletes of individual sessions carry the
  original start (past ones remain findable); if the new session was not created, the old one that day is not deleted.

## Calendar ledger (`cal` in state.json, one entry per course) and request_id

- The ledger records: signature sig (hash of title / weekday / time / range / location / room / kind / series start),
  generation gen, series rid and the uid **actually** created (a `-r1` retry's uid is what later steps target), notes
  hash, cancelled dates, changed sessions, individually created {dateTtime: uid}, covered, per-step success count k, old series pending deletion.
- Each round diffs "how the course should look now" against the ledger and plans only missing steps.
- Series rid = `myr-<course no>-<signature>-v<gen>`: a new signature -> next-generation series (force_new); its
  follow-ups are written first, and only once each is confirmed is the old series (uid + title) and its individual
  sessions deleted (failed deletes retried; not "in sync" meanwhile). Generations are counted per course number outside
  the ledger (gens), so B-then-back-to-A is a new generation and never replays A's deleted series receipt.
- Follow-up rid = series rid + identity (n / x<date> / o<date> / e<date><time> / d<date><time>) + success count for
  that identity + param hash: retries replay the same id; flip-flops (17 -> 18 -> 17) get a new count.
- failed (incl. rejected / needs_clarification) -> `-rN` next round, at most 3, reported once on giving up; unknown /
  running never re-run, reported once. Raw capability text only goes to logs.
- Only today onward is touched, except a new series backfills past sessions (mid-term registration).
- State lost: an entry matching `gideon-myr-<course no>-<signature>-v<gen>` + title is reclaimed (generation restored);
  k restarts at 0 and identical params replay the original receipts, so nothing is written twice.

## Already in the calendar (calendar-same criteria, rechecked every login)

For new (and previously claimed / unsure) courses, read the date of the first session not yet held: Alex added the
whole course (identical series reaching the last session, or identical one-off) -> claim it, never edit; he added only
that session (identical, timed, not all-day) -> create the series but skip it (covered = "dateTtime"); similar but not
identical -> leave it, report once per signature; his later edits are followed next round. Calendar unreadable: keep
claimed / unsure state; new courses are created (the capability's duplicate check is the backstop).

## Withdrawn / cancelled / finished

Disappeared from the API: self-created and not yet started -> delete the whole entry and individual sessions; started
(judged by the current instant, not the date: withdrawing on the evening of the first session keeps that day's session)
-> cancel only sessions from now on and future individual ones; claimed / unsure ones are untouched. Once the main entry
is deleted, record it (main_gone): afterwards delete only remaining individual sessions; if the course returns -> a new
generation, never deleting the already-deleted main entry again. If all unfinished courses vanish at once, treat it as an
API glitch; believe it only if another slot within 24 hours is still empty. Finished courses disappearing: do nothing.

## Change alerts

Old vs new snapshot per course number (only sessions from today on; overall time / location also computed from those;
multiple sessions on one day compared as a group): new registration / cancelled / time changed / location changed /
room changed / one session's time changed / one session's venue changed / session cancelled / session added.
A round's changes + calendar outcomes become one three-part message via Elsa (category `mycity`, Alex only); "in sync"
only when the calendar really matches. Login / format problems go via the system bot (`mycity.ops`), raw errors only in
the "details" line. Push rids include the enqueue time; failures resend with a new rid, at most 3 times; a stale "open
spot" resend is dropped, and the text includes when it was seen (the push capability dedupes identical text for 24 hours).

## Open-spot alerts (`spots.py`)

Source of truth = the course JSON embedded in the public PerfectMind course page `…/CoursesLandingPage?courseId=<EventId>`:
no login, no verification code, checked every 15 minutes. EventId must match; marked full counts as full (spots = 0);
spots / full / registration-closed flags / deadline present but unrecognised = not read this time (never treated as
open). A subscription is recorded only after one successful page read; full -> open spot alerts once, full again re-arms
(already open when subscribing: say so immediately, not again next round; page unreadable this round: hold pending
resends); registration deadline / course end -> auto-unsubscribe with a notice; 3 consecutive read failures reported once.
Command `watch.py spots add|remove|list <link / EventId / registered course no>` (watcher holding the lock -> exit 75,
nothing done); subscribing / unsubscribing from an Elsa conversation is tracked separately.

## Login cadence and state

cron every 15 minutes; courses are read with one login per slot at 08 / 13 / 19 local; failures back off 15 / 30 / 60 /
120 / 240 minutes, reported after 2 consecutive failures, recovery announced. After login bookkeeping and calendar
reconciliation, before pushing: move pending messages into the outbox, then save state (neither ledger nor messages are
lost). Dev / dispatch sessions default to dry-run (no calendar / push writes; login still happens and used code mails are
still deleted, as required; rejected passwords / used mails are still recorded and reported next round); `--real` acts
for real; `--force` ignores slots.
State `~/.local/state/gideon/mycity/state.json` (0600; unreadable -> skip this round, never treated as an empty ledger):
snapshot, calendar ledger, subscriptions, login bookkeeping, used-mail hashes; no secrets.

## Agent fallback

None here: agent-read courses (unrecognised API) only produce a push to Alex, never calendar writes (see `mycity.md`).

