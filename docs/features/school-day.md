+++
id = "school-day"
title = "School-day time blocks (only on school days)"
summary = "EXS / After school / art class are school-year recurring series on the family calendar; non-school days removed per the EXS calendar, Family Days change hours. calendar.school_day_sync writes only changed blocks; school-calendar-watch runs it daily and posts changes to the EXS group."
expert = "gideon-calendar"
paths = ["src/gideon/connectors/school_day.py", "src/gideon/connectors/school_keydates.py", "config/school_day.toml"]
design = ["docs/design/school-day.md", "docs/design/school-day-coverage.md", "docs/design/school-day-pause.md", "docs/design/writeretry.md", "docs/design/calendar-reconcile.md"]
tests = ["tests/test_school_day.py", "tests/test_school_keydates.py", "services/school_watch/test_watch.py"]
+++
- Desired state = config + calendar snapshot + today; closures only via `school.closure_basis` (shared with day_status).
- Compare semantic `State`, not text: no change, no write; past exceptions keep old resources.
- Prefer missing to wrong: schedule only to `trusted_until` (HA calendar ∪ newsletter Key Dates); revocations / shrinking need two consistent days (`settle_obs`).
- Empty snapshot -> failed; failure before the first block failed, after it unknown. No VALARM; UTC where possible.
- Family Day events come from `school-family-day`; none written here.
- Watcher: dry-run plan, persist pending, then write with `expect` = plan sig; request_id by sig, failed -> -r2/-r3; unknown pushes "not confirmed"; pending verified via receipts.
- First creation isn't a change; dev sessions plan only. Old series removed via `calendar.delete_series` (uid + title lock).
- Pausing a block: `calendar.school_day_pause` writes the override file and reconciles immediately; the daily reconcile ⛔ doesn't restore it.
