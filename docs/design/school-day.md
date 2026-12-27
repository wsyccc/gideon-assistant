# School-day time blocks: EXS + After school, shown only on school days

Goal: the shared "family travel" calendar keeps only clear time blocks, so notifications on it are worth enabling. The
old 10-minute reminder series imported from Google (leave for school, drive to school, pick-up, arrive at after-school /
art class) are replaced by a few recurring blocks defined in `config/school_day.toml`: the EXS school day (separate
Mon–Thu and Friday hours, plus different hours on school Family Days), an after-school block and a weekly art class.
Hours and weekdays live only in that config.

None of these blocks appear on days EXS has no classes (breaks / Pro-D / closures). Other activities and one-off events
written by Gideon are untouched.

## How (`src/gideon/connectors/school_day.py`, capability `calendar.school_day_sync`)
- Each block = one iCloud recurring series, UID `gideon-schoolday-<key>-<school-year start year>`; within the school year
  `FREQ=WEEKLY;BYDAY=…;UNTIL=<06-30>`. The first school year starts at `start_from`, later ones on 09-01. Bounded + a
  single UTC offset -> everything is written in UTC (`W._utc_safe` / `to_utc_text`, avoiding iCloud's old tz database
  being an hour late in winter, same as create_recurring); no VALARM.
- Non-school day = a series EXDATE, judged by `school.closure_basis` (the same function as `school.day_status`: campus by
  that day's grade, unknown campus prefixes don't count).
- School Family Day = RECURRENCE-ID overrides on the two EXS blocks with the Family Day hours; sources = school-calendar
  titles matching `school_family_day.KEYWORD` ∪ the all-day Family Day events written by `school-family-day` (from
  Klasso / email / announcements). This feature never writes Family Day events itself, so nothing is duplicated.
- **Reconciliation**: desired state = config + calendar snapshot (`school.calendar_snapshot`) + today; compared with the
  existing iCloud resources by semantic state (`State`: title / location / notes / weekdays / hours / range / exceptions
  / overrides; TZID and UTC spellings read the same). Equal -> no write, so shared-calendar members don't get daily
  change notices. Changed -> full rebuild PUT (create with `If-None-Match`, update with `If-Match` on the old ETag, 412 =
  failed). Readback compares each block's semantic state + no VALARM.
- Exceptions / overrides before today are kept (a past break leaving the window is not a cancellation).
- Trusted coverage boundary, the newsletter as second source, two-day confirmation for revocations, merged closures: see
  `school-day-coverage.md`.
- Newly created / recreated-after-loss series start today (not at the school-year start: past breaks have no exceptions to
  reuse). Coverage shrinking to before today -> the series ends yesterday.
- Readback also compares RRULE FREQ / INTERVAL and RDATE (a manual bi-weekly edit is reverted).
- Blocks removed from config (found by UID prefix): not started -> deleted; started -> UNTIL = yesterday.
- Notifications are compressed per block: a routine change (weekdays / hours / title) or a removed block = one line; only
  exception differences are listed per day. The notification request_id includes the body + which real writes it came
  from, so A->B->A->B notifies the second time too.
- Empty snapshot -> failed, calendar untouched.
- Error before the first block is written = failed; after one block = unknown (never rerun the same request_id; the next
  run re-reads and reconciles).

## Per-block end date / pause

`until` / `pause` on a block (config) + the runtime write capability `calendar.school_day_pause` (override file + immediate reconcile; ⛔ a manual delete gets recreated): see **`school-day-pause.md`**. Attached activities: `school-follow.md`.

## Automatic maintenance and notification (`services/school_watch/watch.py::school_days`)
After Family Days are written, school-calendar-watch (server, daily 07:15):
1. Dry-runs a plan (new request_id each time, no write; with `observe`, see `school-day-coverage.md`). `changes` = a
   per-day diff (only existing blocks; first creation is not a change), one line per day, e.g. "school day hours ->
   no school, not shown (EC: K-5 Pro-D Day (No School))" (the actual lines are Chinese, family-facing).
2. Blocks to write -> **first** persist the per-day changes as pending in `calendar/school_day.json` (a crash after
   writing but before persisting still notifies next round), then write. Real request_id =
   `schoolday-sync-<hash of plan + current ETags>`: rerunning the same situation = replay; last failed (nothing written)
   -> `-r2` / `-r3`; unknown is never rerun with a new id (a changed situation changes ETags and naturally yields a new
   id; readback reconciles). The write carries `expect=<plan sig>`: if the calendar changed between the two reads ->
   failed, no write (what is pushed must be what was written). Unconfirmed pending from last round is first verified
   against receipts: never executed / failed -> silent; succeeded -> confirmed.
3. succeeded -> push; unknown (maybe partially written) -> push with a "may have changed, not confirmed by readback"
   suffix; failed -> drop this pending, silent.
4. Push with `category=school` (to the EXS group); a failed push retries with `-t<n>` next round.
Dev / dispatch sessions (`GIDEON_DISPATCH_SESSION`) only compute and print the plan: no write, no pending, no push.
Inside the capability, any error after one block was written = unknown, not failed.

## Deleting old series (`calendar.delete_series`)
One-off operation: `calendar.delete_event` refuses recurring series, so Google-imported series cannot be removed with it.
The new capability has a uid + exact-title double lock, the resource must contain only that UID, and uses If-Match; the
receipt keeps the full pre-delete ICS in `deleted_ics` (manual restore possible). Readback = resource gone.

## Off-the-shelf options
- Option 1: HA automation + `calendar.create_event` per day. Apache; duplicates day_status criteria; HA iCloud is read-only.
- Option 2: `icalendar` / `caldav` libs. BSD / GPL, local; the repo already has `ics.py` + `node/caldav.py`.
- Option 3: reuse the in-repo CalDAV path + `school.closure_basis` with a thin reconciliation layer. Same security.
Decision: option 3 — the criterion must be identical to school.day_status; the write path, idempotency, readback and UTC
handling already exist; no new dependency.

## Sources of truth and monitoring
- School or not: the official EXS calendar (HA `calendar.exs_xue_xiao_xiao_li`, `school-watch.md`) ∪ EC newsletter Key
  Dates (`school-day-coverage.md`); Family Days also from the all-day events of `school-family-day`.
- Calendar truth: the iCloud family travel calendar + executor receipt store; reconciled daily at 07:15; service-health
  checks exit 0 (non-zero on failure).

## Facts that change
- School year = `school.school_year_start` (September boundary); UIDs carry the year, so a new series starts on 09-01
  automatically; campus by that day's grade (switches automatically on moving to MC).
- Hours / weekdays are not inferred: set in `config/school_day.toml` (confirmed in the summer reminder).

## Agent fallback
No new model calls. Unrecognized closure wording / campus labels already go through school-calendar-watch to
`calendar_fallback.judge`; here the code keeps the day (showing one extra day is better than missing a pick-up).

## What will change / when it goes wrong
- **The school calendar only reaches about a month ahead**: days beyond the boundary are not scheduled (prefer missing to
  wrong); once published, daily reconciliation adds them and posts in the EXS group.
- Early dismissal / late start without times in the calendar cannot be judged by code -> hours unchanged (the
  school-calendar-watch agent fallback reminds instead).
- Routine changes on grade promotion / a new extracurricular: edit `config/school_day.toml`; the next run rebuilds the
  block and posts one line in the EXS group; removed blocks are ended / deleted for this school year.
- Wrong write: fix the config or the calendar; the next run reverts; immediate run:
  `bin/gideon run calendar.school_day_sync --request-id <new id>`.
