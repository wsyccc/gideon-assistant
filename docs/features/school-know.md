+++
id = "school-know"
title = "School questions answered by lookup: image transcription, family facts, weekly routine"
summary = "Elsa answers \"PE today? / library day? / what to bring\" from the school_routine table by weekday + calendar closures with evidence; otherwise searches the cache, transcribes images, extracts the routine; family-stated facts persist across threads; else says where she looked and asks."
expert = "gideon-calendar"
paths = ["src/gideon/connectors/school_know.py", "src/gideon/dev/backlog_sql/0018_school_routine.sql"]
design = ["docs/design/school-know.md"]
tests = ["tests/test_school_know.py", "services/feishu_bot/test_school_learn.py"]
+++
- `school.routine` (read-only, subject + date?): rows by the child's class (`[child]`); with a date -> weekday + `school.day_status` give `has_class` + `answer_hint`; rows carry evidence.
- Missing -> `harvest`: cache search -> `enrich_rows` transcribes images (`Cache.set_caption`) -> validated extraction (`parse_extract`); still nothing -> `found=false` + `searched`.
- Extracurricular classes (skating / ballet / piano) go to `course_find`; unknown non-specialist subjects check the calendar before asking.
- Family confirmations win: `learn_from_message` -> routine (`confirmed_by`) + `convo_fact`; conflicts marked `conflict`.
- Klasso `url` identity = host+path (`url_identity`); re-signing only refreshes url.
