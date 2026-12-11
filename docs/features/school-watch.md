+++
id = "school-watch"
title = "School source watching + grade inference"
summary = "Infers the child's grade/campus from the school year (never hard-coded); answers school-day questions from the official EXS calendar by campus, with sources and conflicts; diffs the calendar daily and pushes new closures once; June-August reminds to confirm the new year."
expert = "gideon-calendar"
paths = ["src/gideon/connectors/school.py", "services/school_watch/**"]
design = ["docs/design/school-watch.md", "docs/design/calendar-agent-fallback.md"]
tests = ["tests/test_school.py", "services/school_watch/test_watch.py"]
+++
- Grade/campus inference, closures and source conflicts are pure functions (`school.py`); `day_status` makes one HA call (school calendar + optional family calendar + entity state).
- Campus Family Days -> `family_days` writes all-day events, pushing only newly written ones; pending persisted to `school_familyday.json` first (`school-family-day` card).
- School-day blocks `school_days`: see `school-day`. `day_status` also reads newsletter Key Dates.
- Snapshot state lives in its own JSON (`~/.local/state/gideon/calendar/`), not the `notify.owner_push` dedupe gate; losing it costs at most one extra push.
- Campus constants (EC/MC/SC) and closure keywords change; never silently swallow unknown labels.
- `unrecognized_campus_marker` / `possibly_closure_event` go to an agent via `calendar_fallback.judge()` (see `docs/design/calendar-agent-fallback.md`).
