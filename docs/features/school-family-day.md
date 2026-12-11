+++
id = "school-family-day"
title = "School Family Days written to the family calendar"
summary = "Code detects school Family Days (Family Day / Family Morning / 「家庭日」 ...) and dates in Klasso / EXS / school Gmail / the calendar and writes one all-day event via calendar.create_event; request_id per school + date."
expert = "gideon-calendar"
paths = ["src/gideon/school_family_day.py"]
design = ["docs/design/school-family-day.md"]
tests = ["tests/test_school_family_day.py"]
+++
- Criteria are code (`KEYWORD` + a date next to it on the same line); a model-summary date only when the source has the keyword but no date.
- BC statutory Family Day excluded; only the next 400 days.
- Params depend only on the date; request_id `school-familyday-exs-<YYYYMMDD>`: other sources replay.
- failed -> `-r2`/`-r3`; dedupe `dup_scope=same_day_all_day` (re-checked after 20 h); unknown never retried.
- Wired into klasso-watch / exs-watch (`family_cal`), gmail-watch, school-calendar-watch (`family_days`).
