# Extracurricular course lookup: options / source of truth / fallback / future changes

Approach and wiring: see `course-find.md`.

## Exit-gate material (for the bot)

- `prompt_block(res)`: the "extracurricular class (checked by code, not a school class)" block spliced into model context.
- `check_reply(reply, res)`: matched but asks the family for the weekday (ask_family) / says unsure (unsure) / omits that
  day's time or the start / next date (missed) / contradicts the calendar (contradict: there is a lesson that day but it
  says "no lesson / cancelled", even with a time; no lesson but it starts with "yes"). A lesson that day but not at the
  asked time (time_match=false): must give the actual time; "not at 10:00" is correct, saying the asked time has a lesson
  without negation = contradict. With a lesson, a reply naming dates none of which are the found occurrences = missed.
  No match and no mention of checking the calendar (no_sources). Do not count "not found" as unsure: "no skating this
  Sunday; it starts on Jan 10" is correct. `RETRY` holds the corresponding pushback text.

## Wiring

- Capability `calendar.course_find` (read, server): query (course name or the original question) + date?.
- `school.routine` (`school_know.routine_query`): extracurricular subject -> return course_find's result directly (no
  timetable / school calendar lookup; calendar unreadable -> failed, suggesting calendar__course_find; result carries
  `results: []` so the gateway never treats it as teacher / portal / school-calendar evidence). Subjects missing from
  the school timetable (not registered specialist subjects like library / PE, or shared ones like swimming) are checked
  here before asking the family. Skipped if the question explicitly says EXS / school ("EXS swimming").
- `srcprio.is_school_question`: extracurricular questions are not school-schedule questions (otherwise "what time is
  skating" would be forced to query Klasso / EXS); school words left after removing the course name (dismissal /
  arrival, triggers outside `course_generic`) still count. "school" inside 中文学校 (Chinese school) does not count; a named course
  ("MyCity skating class") is searched only by name.
- Bot exit-gate wiring, toolpick keywords, the search-everything domain and system-prompt rule 7 belong to gideon-dev
  (`services/feishu_bot/bot.py`, `config/toolpick.toml`, `config/answer_sources.toml`, `gateway/agent.py`).

## Reuse evaluation

Options: (1) let the model browse `calendar.events` itself (the path that failed: 7-day default window, days <= 62; the
skating series started five weeks after the asked day, the model looked at one week and said "not sure yet");
(2) open-source calendar search tools / HA calendar search (HA only fetches by time window, no title search across a
series; CalDAV REPORT text-match needs a direct iCloud connection, expanding recurrences and exceptions ourselves, and
iCloud's text-match support is unreliable); (3) a small module reusing the existing HA calendar read (RRULE / exceptions
already expanded) + the proper-noun table + gmail-watch's read-only IMAP.
Maintenance: no new service, pure code + one toml; licence: no new dependencies; security: read-only, Gmail only
EXAMINE + UID SEARCH / FETCH headers, MyCity only reads the local snapshot.
Conclusion: (3). "Find the series by name, decide whether this date has a lesson / when the next one is" must be
deterministic code; the model only phrases answer_hint in plain language.

## Source of truth

The family travel calendar (lessons written by Alex / Sam / Gideon, including community classes auto-written by the
MyCity watcher); the MyCity registration snapshot is corroborating evidence (fills in when the calendar entry is
missing); Gmail is only a lead when neither has it, never a conclusion. Read fresh on every question, no cache; MyCity
refreshes its snapshot on its own schedule and the answer shows the snapshot time. Course-name synonyms grow with new
registrations (`config/course_find.toml`); unregistered courses are still found by extracting the name from "X课" ("X class").

## Inferring changing facts

"This Sunday / next Saturday" = family-zone today + ISO weekday (week starts Monday); windows are relative to the asked
date, no hard-coded dates; series start/end and next occurrence are recomputed from the calendar each time; times come
from the event (iCloud / HA handle time zones); the child's name appears only in the answer template (add to the
template and course groups for another child). A new term (winter -> spring session) = a new series in the calendar,
grouped by uid, so code follows naturally.

## Agent fallback

Code does not guess: calendar unreadable -> capability failed (Elsa says the read failed; escalation tier Codex ->
Claude reruns the read-only capabilities, `answer-effort.md`); no match in all three sources -> answer_hint says "not
sure" and lists the sources, which triggers the bot's search-everything escalation (Codex / Claude with all read-only
capabilities); unregistered course name -> extract the name from "X课" ("X class") and search the calendar, else hand over to the
school timetable (school.routine) and the escalation tier. This module never calls a model.

## Future changes / failure handling

Will change: new courses (add a name group), a course moving venue (calendar location follows), the MyCity snapshot
format (if fields change, `load_mycity` fails -> unreadable, losing only one corroborating source), the child changing
grade / school (update the grade label in `school_words`). Failure modes: wrong course match (synonyms too broad -> other
courses mixed in; too narrow -> series missed) -> adjust the toml + tests; window too short (asking a year out) -> the
window shifts with the asked date, and first/last occurrences at the edge say "there may be more after this"; two series
for one course in the calendar (manual + automatic) -> list both, do not merge, let the family see the duplicate.
