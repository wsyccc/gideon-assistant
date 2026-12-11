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
4. **Write**: executor `calendar.create_event`, parameters depend only on the date: a fixed family-facing title,
   `all_day=true` (`start` is 00:00 and ignored), fixed notes; request_id `school-familyday-exs-<YYYYMMDD>`. Another
   source for the same day = same request_id and params -> executor replay (`replayed`); the UID is derived from the
   request_id (`If-None-Match: *`), so even a lost receipt never creates a second event. Readback (all-day
   DTSTART;VALUE=DATE, title, no VALARM) is in the capability.
   - failed (before side effects, e.g. iCloud rejected) -> the next source switches to `-r2`, `-r3` (from the receipt
     store, `_pick_rid`). A dedupe hit -> recorded as "already on the calendar"; replays within `EXISTS_RECHECK` (20 h)
     don't retry; afterwards the next id lets the capability re-check the calendar: if the original event was deleted /
     moved it is recreated, otherwise "already there" again. Re-checks don't consume the 3 real-failure attempts, capped
     at `MAX_RECHECKS` ids. unknown never switches id or reruns.
   - Dedupe scope: params carry `dup_scope=same_day_all_day`; only a same-name / similar-name **all-day** event **on the
     target day** blocks; Family Days on consecutive days or the old date before a reschedule (adjacent day) don't block.
     "Already on the calendar" is recognized only via `SAME_DAY_ALL_DAY_MARK` in the rejection text. Old rejection
     receipts from before this scope existed (blocked by a similar name a day away) count as ordinary failed and retry
     with `-r2`; older succeeded / unknown receipts without `dup_scope` replay with their original params
     (`_params_for_rid`), otherwise the param hash would not match.
5. **Report**: the push carries one line saying the event was added to the calendar (family-facing, Chinese); the Family
   Day item is removed from the model's "can add to calendar" suggestions (`drop_from_suggestion`), the rest stay "not
   written automatically". A failed write is reported with its reason.

## Dedupe scope (`dup_scope` of `calendar.create_event`)
`dup_scope=same_day_all_day` (used for school Family Days) only blocks same-name / similar-name **all-day** events **on
the target day**; adjacent days and timed events that day don't block; the rejection text carries
`SAME_DAY_ALL_DAY_MARK`. Omitted = the unchanged `nearby` behavior. The parameter has no registered default (adding one
would change the param hash of every old receipt and break same-request_id replays). Dedupe results carry `days` (each
matching day in the window: an all-day series spanning several days is judged by the target day; a multi-day all-day
single event covers each day by DTEND (exclusive) / DURATION; each occurrence of a multi-day all-day **recurring
series** covers the same span, so a target day inside an occurrence's later days counts; RRULE COUNT is honored).

## Wiring
| Source | Where | Notes |
| --- | --- | --- |
| klasso-watch | `run(family_cal=…)`, after summarizing, before pushing | write first, then push; a failed push retries next round = replay |
| exs-watch | `run(family_cal=…)`, `raw_text` includes PDF | same |
| gmail-watch | `handle_one(family_cal=…)`, only child-category mail sent to the EXS group | only a write (`WRITTEN`: incl. replay / exists / unknown) suppresses the model's timed entry for that day; mail already handled via Klasso / deferred and superseded only adds "newly written" lines (`fam_line` stored in the defer) |
| school-calendar-watch | `family_days`, campus-relevant calendar entries | pushes one line only for newly written ones (request_id not in the receipt store before writing); pending is recorded in `calendar/school_familyday.json` before writing (a crash after writing still pushes); a failed push retries with a new request_id; unknown pushes "not confirmed by readback" instead of "added" |

Dev / dispatch sessions (`GIDEON_DISPATCH_SESSION`) don't write by default (dry-run lines); `--real` writes
(klasso / exs / gmail); cron writes automatically.

## Off-the-shelf options
- Option 1: dateparser / parsedatetime (PyPI date extraction). Active, BSD / Apache, local; but a new dependency that only
  extracts dates, not "which date belongs to the Family Day", and would also pick up the Hero Day date.
- Option 2: let a model decide Family Day + date. Existing runner; but models get the year wrong, the criterion is
  untestable, and multiple sources for one day disagree.
- Option 3: stdlib re + datetime thin parser (date on the keyword's line). In-repo, local, no new dependency.
Decision: option 3 — the requirement is a positional rule ("the date right next to the Family Day keyword") that date
libraries can't provide; the model only helps when the source has no date.

## Sources of truth and monitoring
- Truth: each source's text (Klasso / EXS portal / Gmail / the official EXS calendar); for writes, the iCloud family
  travel calendar + executor receipt store (`gideon.db`).
- Monitoring: each watcher's cron and service-health; Family Days have no job of their own.

## Facts that change
- "Today" is computed by each watcher in America/Vancouver; dates without a year resolve to the nearest future; BC Family
  Day is computed as "third Monday of February", never hard-coded.
- The school is fixed as EXS (`SCHOOL` / `TITLE`); change both constants on a school change (request_ids change too).

## Agent fallback
No new model calls. The model summary (the call each watcher already makes) only supplies a date when the source has the
keyword but no adjacent date; model unavailable = that notification isn't pushed anyway and is retried next round.

## What will change / when it goes wrong
- The school uses a new name (e.g. "Family Afternoon", "Parent Morning"): add it to `KEYWORD` with a parametrized test.
- Family Days with a time (e.g. a short morning session): the requirement is all-day; switching to timed events needs an
  explicit decision first.
- Wrong date written: `calendar.delete_event` (requires explicit confirmation); the request_id is in the receipts.
