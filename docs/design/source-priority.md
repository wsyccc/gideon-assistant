# Domain information source priority

**Motivation**: the assistant once inferred "no school today" from a family-calendar entry plus a school-calendar event
name (Parent-Teacher Conferences), while the day actually had an 8:10 Family Morning and a 15:50 conference; the
conference time it had written into the calendar (15:30) also disagreed with the portal. Root causes: (1) content already
pushed or discussed was not stored as searchable memory (school content cache); (2) no source priority; (3) the model
didn't know the portal was readable (capability catalog); (4) no code-level rule "on conflict check the higher source
first, and cite the source in every conclusion" (this feature).

## Priority table (`config/source_priority.toml`, code `gateway/srcprio.py`)
School: 1 teacher messages and portal (Klasso / EXS portal pages and announcements) > 2 school calendar
(school.day_status) > 3 family travel calendar (derived; may have been written by a person or by Elsa).

## What the code does (not left to the model)
1. Trigger: `is_school_question` (config keywords) -> before calling the model, the bot runs `school_cache.lookup` for
   high-priority content plus `calendar.events` for today, and builds a priority-annotated context (`evidence_block`).
2. Conflict: `detect_conflicts` extracts times near topic words (`[[topic]]`) in high sources and compares them with
   same-topic calendar event starts; a mismatch -> hint "high priority wins; ask whether to fix the calendar". Fixing
   the calendar is still a write and needs confirmation.
3. Forced live read: the parent explicitly says "check the portal / don't use the calendar" (`wants_portal`) ->
   `cache_bypass` blocks the cache and requires a live school.exs_search.
4. Reply gate: `agent.handle(source_guard=…)` runs `check_reply`: a time / attendance conclusion without a cited source
   -> one retry; a "no class" conclusion with no high-priority evidence this turn -> retry; still failing -> replaced by
   the fixed `UNSURE` reply ("unsure, checking") (`degraded=source_unsupported`).

## Boundaries
- Conflict detection only knows registered topics (Family Morning / parent-teacher conference); add new ones as
  `[[topic]]`. A time without am/pm and hour < 7 is treated as afternoon.
- Failure to fetch evidence or read the calendar never blocks a reply (empty evidence -> the model must query live).
  The reply gate is a keyword heuristic; it prefers one extra retry over letting a claim through.
- Evidence and conflict detection only use content published in the last 14 days; empty results are not evidence;
  undated items never take part in conflict detection.
- When the parent asks for the portal, only a real EXS read (exs_search) counts as live; a Klasso refresh does not.
- The "unsure, checking" reply is not the end: in Elsa topics it escalates to stronger models (see `answer-effort.md`).
- Extracurricular classes are not school questions: `is_school_question` matches triggers, then excludes
  `course_find.is_course_question` (skating / ballet / piano / community classes, unless the question names school /
  EXS / K2). Otherwise "what time is skating on Sunday" would be pushed to Klasso / EXS and answered "no school on
  weekends" (see `course-find.md`). A class question that also asks about school still counts: after removing the class
  name, any trigger outside `[school] course_generic` (generic words like what time / class / pickup; a subset of
  triggers, validated on load) makes it a school question.

## Off-the-shelf options considered
Candidates: a generic RAG citation library / built-in LLM citations / custom rules. Decision: custom (a few dozen lines
of pure functions). Generic tools decide *which passage* to cite; they can't express a family-domain priority like
"teacher message > family calendar" or the action "the calendar is wrong, offer to fix it". No new dependency.

## Sources of truth and periodic review
The priority table and topic words live only in `config/source_priority.toml`; the sources themselves are Klasso and
the EXS portal (the `school_content` cache is a copy; freshness per school-cache). Add a tier when a new school source
appears; review triggers / topics quarterly for new event types.

## Facts that change
"Today" and "what time" are not computed by the model: the bot injects the current time, the calendar is read for
today's window via `calendar.events`, and times are normalized by `times_near`.

## Agent fallback
What code cannot decide (vague wording, unregistered topics) is left to the model, which queries school__* tools live.
The gate only checks "has a source / has evidence"; a blocked reply is always the fixed "unsure, checking" text.

## What will change / failure modes
Will change: school platforms, event topics, school-calendar conventions. Missed conflict (unregistered topic) -> add
`[[topic]]`; over-eager retries (keywords too broad) -> tune `source_words` / `triggers`; cache / calendar failure ->
empty evidence, the model queries live, the reply is not blocked.
