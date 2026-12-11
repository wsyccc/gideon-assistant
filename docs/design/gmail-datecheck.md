# Gmail summary date-check gate

> Part of feature card gmail-watch; main design `docs/design/gmail-watch.md`.

Motivation: a mail said "November 30, 2026" and the summary card said "before November 30 next year" — a deadline 25
days away became a year away. The prompt already said "do not invent" → moved the check into code.
- `services/gmail_watch/datecheck.py`: source dates = English month names / ISO / M/D (both orders) / Chinese
  "M月D日" (month/day) in subject + body. Relative words in the source (today / tomorrow / weekday names, English or Chinese) expand
  from the send date (a weekday only matches the one within the next 7 days; English "next X" is ambiguous, so both
  weeks match; Chinese next-week / week-after-next / last-week weekdays (下周X / 下下周X / 上周X) count as calendar weeks and match only that
  day; same for "day N of the month after next"). Source "next year M/D" / "next month day N" are computed from the send date. The send date itself does not
  count (otherwise an invented same-day event would pass).
- Each date in the summary (title / summary / key / todo / deadline / calendar date·title·notes) is checked: if the
  month-day is found → year from the source (the only year in the source, or the year closest to today if none);
  next year / this year / this month / next month (Chinese) are rewritten as an absolute "YYYY年M月D日". Not found, or several source years conflict → problem.
- The summary side also checks "D Month YYYY" and Chinese tomorrow / day after tomorrow (resolved against today); calendar date / deadline must
  be YYYY-MM-DD, else downgraded to a suggestion / cleared; summary D/M/YYYY (first part > 12) is read day-first; a
  source without a year where that day does not exist nearby (Feb 29) → problem, no crash.
- `watch.date_gate`: problems → re-ask once with the check notes, use the new answer if it has fewer problems; still
  failing → block: clear the deadline, downgrade the calendar to a suggestion (⛔ no auto write), mark the date with
  a "not in the source" warning, and append a "date check failed (trust the original)" footer to the push.
- Deadline ≤ `SOON_DAYS` (30) days: the deadline line says "N days left", the first to-do says "finish before
  YYYY-MM-DD", and if there is no calendar suggestion one is added (not auto-written: non-child mail never goes to
  the family calendar).
- Tests: `services/gmail_watch/test_datecheck.py` (replays an excerpt of the original mail).

## Off-the-shelf evaluation
- dateparser (BSD-3): local only, but a new dependency, parsing only — no "summary vs source" check; weak on Chinese
  relative phrases.
- python-dateutil parser: parses a single string; cannot find every date in long text.
- stdlib re + datetime thin layer: no dependency, no network.
Decision: build it — what is needed is a set check "summary dates ⊆ source dates" plus year correction; libraries
only parse, miss Chinese relative phrases, and add a dependency.

## Source of truth / periodic checks
- Truth: the mail itself (subject + body); code `services/gmail_watch/datecheck.py`. No lists / config to maintain.
- Watch gmail-watch logs for "date corrected / date check failed" lines; frequent failures mean a new date format is
  not covered.

## Facts that change
- "Today" is computed by code (America/Vancouver); source relative phrases expand from the send date (Date header),
  summary relative phrases from today; the year comes only from the source, or the year closest to today.

## Agent fallback
- Check fails → re-ask the model once with notes; still failing → code blocks it (clear deadline, calendar as
  suggestion, annotate). ⛔ An unverified date is never pushed as fact, and the mail is never dropped.

## What may change / failure handling
- New date formats (e.g. "12th of Dec" variants, other languages) missed on the source side = false block (the push
  carries "check failed", trust the original); add a regex + test.
- If false blocks grow, read the problem text in the logs first; do not relax to "pass when not found".
