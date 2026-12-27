+++
id = "school-watch"
title = "School source watching + grade inference"
summary = "Infers the child's grade/campus from the school year (never hard-coded); answers school-day questions from the official EXS calendar by campus, with sources and conflicts; diffs the calendar daily and pushes new closures once; June-August reminds to confirm the new year."
expert = "gideon-calendar"
paths = ["src/gideon/connectors/school.py", "services/school_watch/**"]
design = ["docs/design/school-watch.md", "docs/design/school-watch-flow.md", "docs/design/calendar-agent-fallback.md", "docs/design/writeretry.md"]
tests = ["tests/test_school.py", "services/school_watch/test_watch.py", "services/school_watch/test_flow.py"]
+++
- Grade/campus inference, closures and source conflicts are pure functions (`school.py`); `day_status` makes one HA call (school calendar + optional family calendar + entity state).
- Family Days in the school calendar -> `family_days` writes all-day events, pushing only newly written ones.
- School-day blocks `school_days`: see `school-day`; changes recorded by the pause capability are pushed by it too (`school-day-pause.md`). `day_status` also reads newsletter Key Dates.
- One run and family days are each a graph; receipts are read before pushing, ⛔ nothing sent or in flight is resent.
- Snapshot state lives in its own JSON (`~/.local/state/gideon/calendar/`), not the `notify.owner_push` dedupe gate; losing it costs at most one extra push.
- Campus constants (EC/MC/SC) and closure keywords change; never silently swallow unknown labels.
- `unrecognized_campus_marker` / `possibly_closure_event` go to an agent via `calendar_fallback.judge()` (see `docs/design/calendar-agent-fallback.md`).
