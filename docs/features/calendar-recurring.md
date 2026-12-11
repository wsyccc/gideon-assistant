+++
id = "calendar-recurring"
title = "Create recurring calendar events"
summary = "RRULE validation / expansion / school-holiday postponement for calendar.create_recurring (pure code); writing and read-back live in calendar_write.py."
expert = "gideon-calendar"
paths = ["src/gideon/connectors/calendar_recur.py"]
design = ["docs/design/calendar-recurring.md"]
tests = ["tests/test_calendar_recur.py"]
+++
- RRULE accepts only FREQ / INTERVAL / BYDAY / BYMONTHDAY / COUNT / UNTIL, and our own expansion must match iCloud; do not casually allow BYSETPOS etc.
- Postponement is computed by code from `school.day_status` open days, never guessed by a model; only 180 days from the start and <= 40 occurrences.
- Writes go through `calendar_write.create_recurring` (bounded single-offset series written in UTC, otherwise TZID kept; no VALARM, pre-write duplicate check, 3 read-backs).
