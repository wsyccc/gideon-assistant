+++
id = "school-activity-day"
title = "School activity days as all-day calendar events"
summary = "The child's school activity days (Field Trip / Concert / Grandparents Day ...) from the school calendar + newsletter Key Dates become one all-day family-calendar event per day; edits follow, deleted only once withdrawn."
expert = "gideon-calendar"
paths = ["src/gideon/school_activity.py"]
design = ["docs/design/school-activity-day.md"]
tests = ["tests/test_school_activity.py"]
+++
- Criteria are code (`is_activity`): campus by that day's grade, grade-tagged items must include the child's grade, `ACTIVITY` allowlist + `EXCLUDE`, no closures, no Family Days (`school-family-day`).
- Identity = date: same-day items merge into one title; state `calendar/school_activity.json`; skip if someone already created the same all-day event.
- Create: request_id `school-activity-exs-<YYYYMMDD>-<hash>` (rerun = replay; after our delete -> `-r2`); `dup_scope=same_day_all_day` hit = already there; never touch others' events.
- Update via `update_event`; delete only after two runs on different dates miss it; newsletter unreadable / incomplete -> create only.
- Window protection per item (`items`, `carried`): an item that only slid out of an old newsletter's window is kept.
- failed -> -r2/-r3; unknown never retried. Wired into school-calendar-watch `activity_days`; dev sessions dry-run; no push.
