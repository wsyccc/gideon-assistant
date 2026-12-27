+++
id = "school-follow"
title = "Activities that follow school (attached to EXS school days)"
summary = "A series with X-GIDEON-FOLLOWS:exs appears only on days the EXS series appears, cut off at school-year end; maintained by the daily school-day reconcile; create_recurring decides at creation (subgraph school-follow), existing ones migrate via calendar.school_follow."
expert = "gideon-calendar"
paths = ["src/gideon/connectors/school_follow.py"]
design = ["docs/design/school-follow.md"]
tests = ["tests/test_school_follow.py"]
+++
- One rule (code): from today, it appears ⇔ the two EXS blocks also appear that day after reconcile; SKIP records automatic removals, other EXDATEs are single cancellations ⛔ never restored.
- Edits touch only marks / UNTIL / EXDATE / overrides, ⛔ never rebuild; read-back checks semantics (`readback_problem`).
- The model judges only "within school hours, unknown source" (registered `school-follow-judge`); no answer falls back to following by school hours.
