# School questions: Elsa finds the answer herself

> Readers: anyone changing `school_know.py`, the `school_routine` table, or Elsa's school-related prompts.

## Why
The goal is not answering one question once, but answering this class of questions intelligently from then on. Failure
that motivated it: asked "which day is library day", Elsa found the relevant announcement but stopped at its
untranscribed image and told the parent to check Klasso themselves; a family member had already confirmed the day in
another thread, but that fact never reached cross-thread memory.

## Five pieces (mapped to code)
| Need | How |
| --- | --- |
| ① Transcribe image posts on the spot | Klasso rows store the image address in `url`; a `cache_search` hit with empty `image_caption` -> `enrich_rows` fetches via `klasso_watch.download_attachments` -> `imgtext.transcribe` (Qwen→Codex→Claude) -> `Cache.set_caption` (new version). Unfetchable (expired signature) is recorded honestly in `images.failed`, never raises |
| ② Family-confirmed facts across threads | `bot.remember` -> `learn_from_message`: code gate (weekday / subject words) -> extraction -> routine (`confirmed_by`) + `convo_fact` (the family member's words + who confirmed on which date); `build_block` already retrieves key facts across threads |
| ③ Weekly routine inference | Table `school_routine` (migration 0018); `school.routine` computes `has_class` from the date's ISO weekday + `school.day_status` (calendar closures / weekends); class from `[child].klass`, announcements are split per class |
| ④ Not found | `harvest` (cache + image transcription + extraction) still empty -> `found=false` + `searched` listing where it looked + an instruction to ask the family directly; the answer flows into ② |
| ⑤ Evidence | `evidence`: announcement (source / title / publish date) or `confirmed_by` + original words |

## Boundaries
- Image URLs carry expiring signatures: refreshed every scan (same hash only refreshes url); past expiry the fetch fails
  until the next watcher round. Old cached posts with an empty url need one more scan to get an address.
- Only two model uses: image transcription and text -> routine extraction (registered as `school-know-extract`, output
  validated by code; total failure = 0 rows extracted, reported as such); announcements / family messages are untrusted
  material.
- Family confirmation vs announcement conflict: the family's version wins and is marked `conflict`, never silently
  picking one.
- Subject aliases live in `config/school_cache.toml [subject_alias]`; a new specialist class is one config line, no code.

## Off-the-shelf evaluation
Candidates: ① an off-the-shelf RAG / vector QA (retrieval-only answers; can't read text in images, infer weekdays or
closures); ② let the model read all announcements each time (slow, expensive, not reviewable); ③ open-source
calendar / timetable apps (manual entry by parents, don't consume announcements).
This design: a small in-repo module reusing the school_content cache + imgtext + day_status + convo_fact, plus one
routine table; the model only extracts and transcribes, everything else is code. Maintenance: no new service; license:
no new dependency; security: content stays at home (extraction prefers the runner's local Qwen). Conclusion: build it —
weekday + calendar inference and "family confirmation wins" must be deterministic code.

## Source of truth and monitoring
Truth = Klasso / EXS announcements and the family's own words; the routine table is a copy with evidence pointing back.
klasso-watch rescans every 15 minutes, refreshing url / content; routine rows don't expire, but new family confirmations
win, and after an announcement revision (new hash, new caption) harvest re-extracts from the new source and marks
conflicts for verification.

## Facts that change
No hard-coded weekdays / dates: today / tomorrow from the family time zone, weekday as ISO weekday, closures from
`school.day_status` (EXS calendar + weekend rule); class from `config/school_cache.toml [child]`; aliases from
`[subject_alias]`. A new school year / class only changes config.

## Agent fallback
Code first: cache search, image fetch, write-back, weekday inference, closure check, insert + readback, conflict
detection. Only two model uses: image transcription (imgtext, Qwen→Codex→Claude) and text -> routine extraction
(`school-know-extract`, each item validated by `parse_extract`). All models failing = 0 rows; `searched` is returned
honestly so Elsa asks the family, and the answer is recorded by `learn_from_message` — never invented.

## What will change / when it goes wrong
Expired signed URL -> `images.failed` reported honestly, wait for the next watcher refresh; wrongly extracted routine
rows are voided with `Routines.void`, and family corrections write higher-priority confirmed rows; portal / Klasso
redesign -> the watcher alerts and the routine just stops updating. Table / migration changes go into a new numbered
`*.sql` (never edit 0018). `school_content` versioning: see school-cache.md.

## Extracurricular classes don't use the school routine
Extracurricular classes such as skating / ballet / piano / community classes (`course_find.is_course_subject`) never
query the class routine or school calendar: `routine_query` returns `course_find` results directly (family-calendar
series 120+ days around today + the city recreation registration snapshot + Gmail) with `results: []` (the gateway treats
results as high-priority school evidence; family-calendar classes are not that). Calendar unreadable -> the capability
fails and points to calendar__course_find. When the routine has no row and the fallback calendar lookup cannot reach HA
(incl. BeforeEffectError; scope = `CALENDAR_ERRORS`: RuntimeError / OSError / LookupError / ValueError — code bugs still
raise), it is only recorded in searched and the family is asked as usual; the fallback passes resolved dates (raw words
like "yesterday" that course_find doesn't understand are no longer forwarded).
Subjects not found in the routine (not in `[subject_alias]`, or ones EXS also offers, like swimming) check the family
calendar once **before** asking the family which weekday; a hit answers from the calendar (`note` = `COURSE_NOTE`).
Registered specialist classes such as library / PE skip this (a calendar line like "bring library book" is not a
class); explicit EXS / school mentions ("EXS swimming") skip it too — an extracurricular swim class must never stand in
for a school class. Motivating failure: a question about skating class was answered "no school on weekends, ask the
family". See `course-find.md`.
Read-only family-member tier (`family-readonly.md`): `school.routine` only reads the existing routine table, ⛔ no on-the-spot extraction or writes.
