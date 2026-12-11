# Create a recurring series: calendar.create_recurring

- Parameters: title / date (the first occurrence; must fall on the rule) / start / end|duration_min / rrule / until / location / arrangement / notes / holiday_shift / force_new. Default write is `DTSTART;TZID=America/Vancouver` (`ics.new_series`), but bounded single-offset series are written in UTC (see below). No VALARM (reminders come from HA reading the `安排：` (arrangement) line).
- RRULE validation and expansion live in `calendar_recur.py`: only FREQ (DAILY/WEEKLY/MONTHLY/YEARLY), INTERVAL, BYDAY, BYMONTHDAY, COUNT, UNTIL are accepted; anything else is rejected (our expansion would not match iCloud). The `until` parameter becomes a UTC UNTIL.
- Duplicate check: a recurring series with the same / similar name within 90 days of the start date -> failed + suggest update_event / cancel / move; `force_new` overrides; a replay with the same request_id does not count as a duplicate of itself.
- `holiday_shift`: for 180 days from the start, at most 40 occurrences, ask `school.day_status` `open` for each one. A weekday occurrence on a school holiday moves to the **first school day later that same week**; if the whole week is off, it is just cancelled. Weekend occurrences are never shifted. Implementation: EXDATE/RECURRENCE-ID overrides inside the same ICS (exception on the original date + the moved occurrence) in one atomic PUT, which avoids the partial failure of creating a separate event. Holidays beyond 180 days are not handled; recreate or edit manually.
- Read-back: GET 3 times, identical content, and RRULE / DTSTART+TZID / no VALARM / override set / EXDATE all match.
- Live check on server: an overnight weekly test series; a school holiday on one date moved automatically to two days later, 3 identical read-backs, cleaned up with DELETE.

### Reuse evaluation (workflow.reuse-before-build)

`python-dateutil`'s `rrule` can expand any RRULE, but it is not installed in the repo .venv, and adding a dependency for weekly / monthly / weekday rules is not worth it; we also whitelist rule parts so our expansion matches iCloud. Hence a home-grown `calendar_recur.expand` (~60 lines). ICS read/write reuses `ics.py` (`new_series` / `add_override` / `add_exdate`), CalDAV reuses `caldav()`, school-day checks reuse `school.day_status`.

## New series written directly in UTC

iCloud rewrites TZID using an old tz database, so in winter HA reads events back one hour late. `calendar_write._utc_safe`: bounded (COUNT/UNTIL), all occurrences after 2026-03-08, a single UTC offset, no UTC day crossing -> the new series is written in UTC via `to_utc_text` (DTSTART/DTEND/EXDATE/RECURRENCE-ID all Z); otherwise TZID is kept with `result.utc=false` + `utc_note`. Read-back of a UTC series requires DTSTART without TZID, and the first and last occurrences converted to the family time zone must match the requested clock time.
