+++
id = "calendar-write"
title = "Family calendar read/write"
summary = "calendar.events reads via HA; create / delete / update / cancel / move write straight to iCloud CalDAV (via HA), each with a read-back."
expert = "gideon-calendar"
paths = ["src/gideon/connectors/calendar.py", "src/gideon/connectors/calendar_write.py", "src/gideon/connectors/ics.py", "src/gideon/connectors/vtimezone.py", "src/gideon/node/caldav.py", "services/calendar_tz_audit/audit.py", "services/calendar_tz_audit/test_audit.py"]
design = ["docs/design/calendar-write.md", "docs/design/calendar-vtimezone.md", "docs/design/writeretry.md"]
tests = ["tests/test_calendar_write.py", "tests/test_calendar_tz.py", "services/calendar_tz_audit/test_audit.py"]
+++
- Dedupe: new UID = `gideon-<request_id>` + `If-None-Match: *`; editing an existing series uses `If-Match: <ETag>`; 412 -> failed, never overwrite.
- ICS read/write are pure functions (`ics.py`) covering only add / cancel one occurrence / change one occurrence / split a series; do not grow it into a general calendar library.
- Write capabilities need a live acceptance test before being enabled; rehearsals only read back, never write.
- Writes notify a family member (Sam): verify with Alex present or in a way that does not disturb the family.
- `update_series` is a two-step write (add UNTIL to the old series + create a new series) and is not atomic: if step two
  fails it must NOT raise `BeforeEffectError` (step one already had an effect); record `unknown`. See `docs/design/calendar-write.md`.
- `fix_timezone` (replace an embedded stale VTIMEZONE) **failed** live acceptance: iCloud does not keep the new block a
  client sends, so it stays disabled. `audit_timezone` (read-only audit) is enabled; `calendar-tz-audit` runs daily on
  server at 08:20 and sends one Bark on mismatch. See `docs/design/calendar-vtimezone.md`.
- `to_utc`: converts every time property of a recurring series to UTC, leaves other fields alone; refuses history /
  cross-day BYDAY / floating times. Enabled live; see the vtimezone doc.
- Pre-write duplicate check, `delete_event`, `update_event` (three scopes): see the design page.
- Password source of truth = secrets table `icloud-caldav.pw`, injected via stdin.
- Read-only access: `family-readonly.md`.
