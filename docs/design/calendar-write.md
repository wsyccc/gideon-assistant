# Family calendar writes (gideon-calendar)

## Pipeline

`bin/gideon run calendar.*` -> executor (identity / params / request_id idempotency / mutual exclusion) -> `connectors/calendar_write.py` (edits ICS locally with `connectors/ics.py`) -> SSH to HA running `node/caldav.py` -> iCloud CalDAV.
The Apple app-specific password lives in secrets table `icloud-caldav.pw` and is injected into `node/caldav.py` via stdin; see `secret-store.md`.

| Capability | What it does | Dedupe / no-overwrite | Read-back |
| --- | --- | --- | --- |
| `calendar.create_event` | Create a one-off event; `arrangement` goes into the description `安排：…` (arrangement) line that existing HA reminders use; `all_day` for all-day | UID = `gideon-<request_id>`, PUT `If-None-Match: *` | GET, check title, start time, no VALARM |
| `calendar.cancel_occurrence` | Cancel one occurrence of a series (EXDATE, written in the series' TZID) | PUT `If-Match: <ETag>`, 412 -> failed, no overwrite | GET, check EXDATE |
| `calendar.move_occurrence` | Move one occurrence of a series (RECURRENCE-ID override, duration kept by default) | same | GET, check the override's start |
| `calendar.delete_event` | Delete a one-off event (series refused; use cancel_occurrence for one occurrence) | DELETE `If-Match`, 412 -> failed | GET confirms the resource is gone |
| `calendar.update_event` | Field-level edit: title / location / notes / start / end (`notes_append` / `require_single` see calendar-same.md); `scope` = `occurrence` (one occurrence, override) / `series` (master; also for one-off events) / `following` (split from an occurrence, two-step write like update_series) | `If-Match`; following step two `If-None-Match: *`, failure recorded as unknown | GET, check fields / override / new series |
| `calendar.update_series` | Split a series: end the old series with UNTIL + create a new series from the new start | step one `If-Match`; step two (create) `If-None-Match: *` | GET old and new resources, check old UNTIL, new DTSTART / no VALARM |

`uid` and `occurrence` come from `calendar.events` results (`uid`, `start`).

### `calendar.update_series`: two-step write; a step-two failure is unknown, not failed

Targets series whose RRULE iCloud returns with absolute UTC instants baked in under old time-zone rules, giving wrong
clock times after some date. Only a split fixes it; the RRULE cannot be edited in place (the baked offset is already in past occurrences).

- Old series: `until` (last kept occurrence) goes into RRULE `UNTIL` (RFC 5545: with a TZID `DTSTART`, `UNTIL` must be UTC; see `ics.until_value`).
- New series: fresh UID (`gideon-<request_id>`), `DTSTART`/`DTEND` as **local clock time + TZID** (no VTIMEZONE block,
  not baked into UTC, so iCloud / HA compute instants with their own current tzdata; this is the core of the fix, see
  `ics.new_series`). `RRULE` copies the old pattern by default; if the old RRULE already had `UNTIL`/`COUNT` (e.g. end of
  school year) it refuses to guess and requires an explicit `rrule`: carrying the old end over is a human decision.
- The two steps are not atomic: **step one (old series PUT) succeeded, step two (new series PUT) failed** is a partial
  state with side effects. `verify` reports failure, but the handler must NOT raise `BeforeEffectError` for step two
  (that would be recorded as `failed`, suggesting nothing happened and inviting a rerun with the same request_id, while
  the old series was in fact changed). The exception propagates and the executor records `unknown` by the write-capability
  default; a human reads both back and completes it (usually a new request_id that creates only the new series).
- Not handled (known narrow coverage, none of the real series affected): RECURRENCE-ID overrides after `until` are not moved to the new series.

## Pre-write duplicate check, delete / field updates

- `create_event` checks duplicates in code before writing (`find_duplicates`): one-off events, edited single
  occurrences, and occurrences of series on those days (only DAILY / WEEKLY expanded; EXDATE-cancelled ones ignored) with
  the same / similar name (`similar_title`) within +/-1 day -> no create, return failed + a suggestion
  (move_occurrence / update_event; for duplicates Gideon created itself, suggest delete_event, still requiring Alex to
  reply "do it", never asking him to delete manually in the app). Only an explicit "create another one" passes
  `force_new=true`. A replay of the same request_id is not blocked by its own entry. `dup_scope`: see school-family-day.md.
- `delete_event` deletes only one-off events. `update_event` with series scope changing time edits only clock time and
  duration; UTC series starting before the 2026-03 offset change are refused (would be one hour off; use following).
  following is refused when the old series has UNTIL/COUNT or a later edited occurrence (needs a human).
- Review fixes: following start/end are converted to the family time zone before writing; series-scope edits of title /
  location / notes also update overrides whose fields still match the master; series time edits with EXDATE / overrides
  are refused (use following); following read-back checks the new series' start/end.
- All go through the executor + ConfirmGate (write capabilities always echo first and wait for "do it"). Live on server:
  create / edit / delete a one-off test event, and cancel / occurrence / series / following once each on a test weekly
  series; read-backs ok, cleaned up afterwards.

## Verified

Offline: an in-memory fake CalDAV covers idempotency, lost-receipt retry, ETag conflict, clock mismatch, no VALARM,
UTF-8 folding, remote-script href / host / ETag checks, and update_series split semantics. Live read-only rehearsal: no PUT.

## Enablement

The family travel calendar is shared by Alex and Sam, **always** (design decision): writes push a "shared calendar
changed" notice to Sam, which is expected. Do not ask whether Sam should see it or suggest another calendar (knowledge
card `knowledge/gideon-calendar/family-calendar-always-shared.md`).
- **enabled**: create_event (live: two Example City registration reminders), move_occurrence (live: moved a ballet lesson by one hour and back, both read-backs consistent).
- cancel_occurrence / delete_event / update_event: enabled after live testing; update_series stays disabled.

Creating recurring series: see calendar-recurring.md.

## Acceptance steps (Alex present, ~5 minutes)

```bash
cd ~/Personal/Gideon
# 1. Create a test event for tomorrow
bin/gideon run calendar.create_event --dev --request-id accept-1 title='Gideon 测试' date=tomorrow start=23:00 duration_min=15
#    It shows up in the phone calendar; running the same command again -> replayed, still only one entry
# 2. Pick one occurrence of a recurring event, move it and check
bin/gideon run calendar.events days=7          # note a uid and start
bin/gideon run calendar.move_occurrence --dev --request-id accept-2 uid=<uid> occurrence=<start> new_start=<new time>
# 3. Afterwards: delete the test event on the phone and revert the move (capabilities already enabled, see above)
```

Stale embedded VTIMEZONE / `calendar.fix_timezone` / audit: `docs/design/calendar-vtimezone.md`. Agent fallback for
`calendar.events` failures and time drift: `docs/design/calendar-agent-fallback.md`.

## Day windows

The `calendar.events` `start` + `days` window starts at 00:00 local day in the family time zone (America/Vancouver
IANA, DST-aware), never machine time / UTC day boundaries (server is UTC; events after 17:00 local would be missed).
"Today" is always the family-zone date.

## Wide internal reads
`calendar.read_range(ctx, start, end, cal)`: reads a range via HA (expanded), no drift detection / agent diagnosis; `events` uses it too.
For wide internal windows (`course_find` ~300 days); days<=62 only limits model-facing input.
