# School Family Days written to the family calendar automatically

Goal: when a school Family Day is detected anywhere, add it to the calendar automatically (typical source: a class
newsletter PDF line such as `Family Morning: Nov. 25th`). Only school Family Days are written automatically; other dates
in newsletters (Remembrance, Hero Day, hearing screening, Pro-D, trips) remain suggestions.

## Flow (`src/gideon/school_family_day.py`)
1. **Recognize (code)**: source text = Klasso message body + PDF text / EXS announcement title + body + PDF text / school
   email subject + body; school-calendar entries by title. Keywords `KEYWORD`: Family Day / Family Fun Day / Family
   Morning / Family Wednesday plus Chinese equivalents (家庭日 / 家庭晨会 / 亲子日).
2. **Date (code)**: same line as the keyword only — the first date after it across a colon / dash / a time in parentheses /
   "will be on Thursday,", or one directly before it separated only by punctuation ("Nov 25 – Family Morning"); keyword at
   line end -> look at the next line; "moved to <date>" takes the new date. PDF line breaks like "Nov.\n26th" are joined
   first. Formats: ISO, `Nov. 25th` / `November 25, 2026` (optionally with weekday), `11/25`, `11-25`, `11月25日`. No year
   -> nearest future date (within 60 days before today counts as this year). Only when the source has the keyword but no
   adjacent date, and doesn't say it is cancelled, is a date next to the keyword in the model summary (calendar / summary
   / todo) used.
3. **Filter**: within 400 days from today; the BC statutory Family Day (third Monday of February, no school anyway) is
   skipped; same-line cancellation / postponement without a new date (cancelled / no longer / postponed / 取消) is
   skipped; "postponed to <date>" takes the new date.
4. **Write**: executor `calendar.create_event`, parameters depend only on the date: `title=Mia 学校家庭日(EXS)` (family-facing: Mia's school family day),
   `all_day=true` (`start` is 00:00 and ignored), fixed notes; request_id `school-familyday-exs-<YYYYMMDD>`. Another
   source for the same day = same request_id and params -> executor replay (`replayed`); the UID is derived from the
   request_id (`If-None-Match: *`), so even a lost receipt never creates a second event. Readback (all-day
   DTSTART;VALUE=DATE, title, no VALARM) is in the capability.
   - failed (before side effects, e.g. iCloud rejected) -> the next source switches to `-r2`, `-r3` (from the receipt
     store, `_pick_rid`, public name `next_rid`). A dedupe hit -> recorded as "already on the calendar"; replays within `EXISTS_RECHECK` (20 h)
     don't retry; afterwards the next id lets the capability re-check the calendar: if the original event was deleted /
     moved it is recreated, otherwise "already there" again. Re-checks don't consume the 3 real-failure attempts, capped
     at `MAX_RECHECKS` ids. unknown ⛔ never switches id or reruns.
   - Dedupe scope: params carry `dup_scope=same_day_all_day`; only a same-name / similar-name **all-day** event **on the
     target day** blocks; Family Days on consecutive days or the old date before a reschedule (adjacent day) don't block.
     "Already on the calendar" is recognized only via `SAME_DAY_ALL_DAY_MARK` in the rejection text. Old rejection
     receipts from before this scope existed (blocked by a similar name a day away) count as ordinary failed and retry
     with `-r2`; older succeeded / unknown receipts without `dup_scope` replay with their original params
     (`_params_for_rid`), otherwise the param hash would not match and be rejected.
5. **Report**: the push carries one line "已加日历:…" (added to the calendar: date and title, all-day); the Family
   Day item is removed from the model's "can add to calendar" suggestions (`drop_from_suggestion`), the rest stay "not
   written automatically". A failed write is reported as "家庭日日历:…" with "没写成" (not written) and the reason.

## Dedupe scope (`dup_scope` of `calendar.create_event`)
`dup_scope=same_day_all_day` (used for school Family Days) only blocks same-name / similar-name **all-day** events **on
the target day**; adjacent days and timed events that day don't block; the rejection text carries
`SAME_DAY_ALL_DAY_MARK`. Omitted = the unchanged `nearby` behavior. ⛔ The parameter has no registered default (adding one
would change the param hash of every old receipt and break same-request_id replays). Dedupe results carry `days` (each
matching day in the window: an all-day series spanning several days is judged by the target day; a multi-day all-day
single event covers each day by DTEND (exclusive) / DURATION; each occurrence of a multi-day all-day **recurring
series** covers the same span, so a target day inside an occurrence's later days counts; RRULE COUNT is honored).

## Wiring
| Source | Where | Notes |
| --- | --- | --- |
| klasso-watch | `run(family_cal=…)`, after summarizing, before pushing | write then push; a failed push retries next round = replay |
| exs-watch | `run(family_cal=…)`, `raw_text` includes the PDF | same |
| gmail-watch | `handle_one(family_cal=…)`, only child-category mail posted to the EXS group (group) | the model's timed item on the same day is dropped only if written (`WRITTEN`: includes replay / already there / unknown); for mail already handled by klasso / deferred and then superseded, only "newly written this time" is added (`fam_line` kept in the defer) |
| school-calendar-watch | `family_days`, calendar entries relevant to the campus | one push line only for a new write (see the family-day notice section of `school-watch-flow.md`); unknown says "没读回确认" (not confirmed by read-back), not "added" |

Dev / dispatch sessions (`GIDEON_DISPATCH_SESSION`) don't write by default (dry-run line); `--real` writes (klasso / exs / gmail); cron writes for real.

## Off-the-shelf evaluation
- Candidate 1: dateparser / parsedatetime (PyPI date extraction). Maintenance: active community; license: BSD / Apache; security: local, but a new dependency that only extracts dates, not "which date belongs to the family day", and would pull Hero Day dates too.
- Candidate 2: let the model judge family day + date. Maintenance: existing runner; security: source already goes through the standard chain, but model dates get the year wrong, the criterion is untestable and sources disagree on the same day.
- Candidate 3: a thin stdlib re + datetime parser (date on the keyword's line). Maintenance: in repo; security: local, no new dependency.
Conclusion: build candidate 3 — what is needed is the positional criterion "the date right next to the family-day keyword", which date libraries don't give; the model only assists when the source has no date; no new dependency.

## Source of truth and polling
- Truth: each source's text (Klasso / EXS portal / Gmail / official EXS school calendar); for write results, the iCloud family calendar + executor receipt store (`gideon.db`).
- Checks: each watcher's own cron and service-health; no separate scheduled job for family days.

## Deriving facts that change
- "Today" is computed by each watcher in America/Vancouver; dates without a year take the nearest future from today; BC Family Day is computed as the third Monday of February, not hard-coded.
- The school is fixed to Mia's EXS (`SCHOOL` / `TITLE`); change these two constants for another school (request_id follows).

## Agent fallback
No new model calls. The model summary (the call each watcher already makes) only supplies a date when the source has the keyword but no adjacent date; model unavailable = that notification is not pushed anyway, retried next round.

## Future changes / failure handling
- The school uses new wording (e.g. "Family Afternoon", "Parent Morning"): add to `KEYWORD`, plus a parametrized test.
- A family day actually has a time (Family Morning 8:10–8:25): acceptance requires all-day, so only all-day is written; ask Alex before switching to timed events.
- Wrong date written: `calendar.delete_event` (needs Alex to reply "做" = go ahead); the request_id is in the receipts.
