+++
id = "calendar-same"
title = "Recognise \"already in the calendar\" before writing: compare field by field, update the existing event only on differences"
summary = "Before mail / Klasso / EXS writes or suggests a family-calendar entry, read that day of the family calendar first: same day + matching location / keyword / source = the same event; identical -> silent, different -> update_event the existing one with the newer data, unsure -> leave it and report once."
expert = "gideon-calendar"
paths = ["src/gideon/calendar_same.py"]
design = ["docs/design/calendar-same.md", "docs/design/calendar-same-write.md"]
tests = ["tests/test_calendar_same.py"]
+++
- All criteria are code (`match`): candidates = same day minus school-day time blocks; see the design doc for what counts as the same event / unsure / compared.
- `ensure` (the write path): look up -> same: silent / update: change the existing event (notes record what changed and
  which mail it came from) / hold: report once / none: only then `create_event`. A duplicate-check refusal
  (`calendar_write.parse_duplicate_refusal`) hitting that day = already present, silent; any other failure states the reason, never asks the family "should I add it?".
- `drop_known` (the suggest-only path): drop clauses from klasso-watch / exs-watch "can add to calendar" that the calendar already has; calendar unreadable / unsure -> keep as is.
- Never modify all-day entries maintained by the school-calendar sync (school-activity / familyday), never auto-edit a single occurrence of a recurring event.
- Updating the existing event uses `update_event` with `notes_append` (appended at write time, idempotent) + `require_single` (refuses before writing if it hits a series); times / locations only from what the source text says (AM/PM resolved).
- All writes go through the executor with a request_id (update = `<rid>-upd-<param hash>`, replays are replayed); read-back lives in the capability; dev / dispatch sessions dry-run.
