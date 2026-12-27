+++
id = "source-priority"
title = "Domain information source priority (school answers)"
summary = "Teacher messages and portal > school calendar > family calendar; code fetches high sources first, detects calendar conflicts, and a reply gate requires cited sources and forbids inferring 'no school' without evidence."
expert = "gideon-calendar"
paths = ["src/gideon/gateway/srcprio.py", "config/source_priority.toml"]
design = ["docs/design/source-priority.md"]
tests = ["tests/test_srcprio.py", "services/feishu_bot/test_source_priority_bot.py"]
+++
- Wiring: `turnprompt.gather_evidence` builds the evidence block and reads today's calendar for school-schedule questions; `agent.handle(source_guard=…)` is the reply gate.
- The priority table / topic words live only in `config/source_priority.toml`; never hard-code them into prompts.
- Extracurricular classes (`course_find.is_course_question`) are not school questions and must not be forced to query Klasso / EXS (`course-find.md`).
