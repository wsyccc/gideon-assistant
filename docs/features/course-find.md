+++
id = "course-find"
title = "Extracurricular / community course lookup: search the family calendar series first, never the school path"
summary = "For skating / ballet / piano / community classes / MyCity registrations: code searches the family calendar 120+ days around the date by course name (incl. synonyms, 「滑冰」 = Learn to Skate) and answers whether the asked day has a lesson, the series start/end and the next one; then merges the MyCity registration snapshot, and only then searches Gmail; on no match it names the sources checked."
expert = "gideon-calendar"
paths = ["src/gideon/connectors/course_find.py", "config/course_find.toml"]
design = ["docs/design/course-find.md", "docs/design/course-find-ops.md"]
tests = ["tests/test_course_find.py"]
+++
- Capability `calendar.course_find` (read-only, query + date?); `school.routine` forwards extracurricular subjects to it
  directly and also checks it before asking the family about subjects absent from the school timetable;
  `srcprio.is_school_question` excludes extracurricular classes (the model is not forced to query Klasso / EXS).
- Course names / synonyms / windows / school words live only in `config/course_find.toml`; English originals in the proper-noun table (`config/proper_nouns.toml`) whose Chinese rendering contains one of these Chinese names are merged in automatically.
- Calendar unreadable = the read capability failed; an unreadable MyCity snapshot / mailbox is only noted in sources and does not fail the whole lookup. No model calls.
- For the bot exit gate: `prompt_block` (spliced into context), `check_reply` (matched but replied "not sure" / asked the family for the weekday / missed a key date), `answer_hint` (code-built answer).
