# Recognise "already in the calendar" before writing

> Card `docs/features/calendar-same.md`; code `src/gideon/calendar_same.py`; tests `tests/test_calendar_same.py`.

## Why

A school-trip email arrived for a day that already had a gmail-watch event ("Mia school visit Maplewood Village Museum", in Chinese)
plus the school-calendar entry; gmail-watch keyed on "title + date", so a new title triggered `create_event`, a
duplicate refusal, and a "please confirm" push. Design decision: already present -> compare field by field; identical
-> silent; different -> newer data updates the existing event (notes say what changed and from which mail); unsure -> leave it, report once.

## Same event? (`match`)

Candidates = calendar.events on the same day, minus school-day time blocks (`gideon-schoolday-*`).

| Evidence | Verdict |
| --- | --- |
| UID is the `gideon-<request_id>` this path would create itself | same |
| Similar titles (after normalising, one contains the other with >= 6 chars, or similarity >= 0.75) / two or more shared distinguishing words | same |
| One distinguishing word + location or start time; location + start time | same |
| School-calendar all-day entry (`gideon-school-activity-*` / `-familyday-*`) | same only if every activity concept in the new item (trip / concert / swim / photo / sports / pajama / conference) is in that entry; generic words like "Christmas" alone do not count |
| Both sides give a location but they differ | same only if titles (location names kept) are similar (same activity at a new venue); otherwise at most unsure |
| Only one word matches, or only the location | unsure -> hold |

- Distinguishing words: English whole words >= 3 letters (concept words recognised before de-pluralising, so christmas
  does not become christma), Chinese two-character slices; drop child / school names, boilerplate, calendar names (STOP)
  and street suffixes / cities (LOC_STOP). Once locations match, words from the location no longer count (different
  activities at the same venue must not reach two words via the venue name); title similarity also strips location names first.
- Concept words `CONCEPTS`: Chinese/English synonyms (e.g. museum, trip); fewer is better.
- Location: the part of the address before the first comma, normalised (< 5 chars ignored), containment either way; or
  two or more shared location words; both have street numbers but they differ = different places.
- Two ordinary entries on the same day equally similar -> hold; a school-calendar entry and an ordinary entry both
  similar -> take the ordinary one (the editable one).

## Compare (`compare`) and outcomes

Compare start / end time (timed events only), location, things to bring / do (negation first: "不用 / 不要 / 别带 /
请勿 / not" (no need / don't / don't bring) must agree, then containment or >= 60% distinguishing words already present;
「分别」 (each) 「免费」 (free) are not negations, 「别忘」 (don't forget) is a reminder to bring).
With `source_text`: times / locations only count if written in the source (models invent times the source lacks).
Time checks respect AM/PM: `9:30` needs 9:30 / 9:30am / 上午 (am) 9:30 in the source; 9:30pm / 下午 (pm) 9:30 do not count. A
location needs its name in the source, or all its words.

| Outcome | Action |
| --- | --- |
| none | not present -> create |
| same | identical -> silent; school-calendar sync entries are always same (never edited on their behalf) |
| update | `update_event` (scope=series + `require_single`) on that entry; notes via `notes_append` add "[updated from <source>] what changed" + new things to bring / do |
| hold | unsure / two candidates / differences on one occurrence of a recurring event -> leave it, one line; callers report once per `Outcome.key` |

## Write path `ensure` / suggest-only path `drop_known`

- Start time changes: pass the end only if verified in the source; else let the capability keep the duration (never a
  model-guessed or stale earlier-read end).
- `update_rid` = this mail + which entry + new values, excluding old values: if the result was unknown and the calendar
  changed since, a rerun hits the same id and the executor rejects it -> hold "won't edit again".
- `notes_append` (new update_event param): appends to the notes as of the PUT, keeps the `安排:` (arrangement) header and footer, skips
  if the same block is already there (idempotent); never overwrites with an earlier-read copy.
- `require_single` (new update_event param): a resource with RRULE / RDATE or single-occurrence overrides (expanded
  instances sometimes lack recurrence_id) is refused before writing; `ensure` treats it as hold. `notes_append` also
  appends to overrides whose notes still match the master; CR line breaks are normalised to LF.
- `ensure`: lookup unreadable -> just create (`create_event` has its own duplicate check). Updates go through the
  executor; changed time / location -> one line, only added bring / do items -> silent; unknown -> one line, never
  re-run. Only none -> `create_event`: a duplicate refusal (`calendar_write.parse_duplicate_refusal`) on that day =
  exists, silent (if that entry's start in home time differs from the verified source time = hold); hit only on other
  days = hold; truncated with no visible date = hold. Other failures: one line stating the reason, never "please confirm
  whether to add". `execute_real(real=False)` dry-runs all write capabilities; failed uses `receipt.error` (a replay only
  says "already executed"), message not truncated.
- `drop_known`: split klasso-watch / exs-watch "can add to calendar" text on ASCII / full-width semicolons and full
  stops, take each sentence's dates (ISO / 12 月 2 日 / Dec 2 / 12/2; a single sentence without a date uses the activity
  / deadline date, then the only date in the summary). If every date in the sentence is "identical" (match outcome same)
  -> drop the sentence and its trailing fragment; matched but time / location differ (update), unsure, unreadable -> keep
  (a changed time must be visible). Times respect AM/PM (unstated ones are checked against the calendar entry), ends are
  compared when given; date ranges (12 月 2 日至 5 日 / Dec 2-5) are not guessed, kept as is. An exs-watch deadline is a
  due date, not an activity date. After one read failure, no more reads this round; after `lookup_real` fails, the
  process treats the calendar as unreadable for 10 minutes.

## Sibling paths

- gmail-watch `cal_apply` / `cal_note`: owned by the gmail-watch card, to be rewired to `ensure` separately.
- klasso-watch / exs-watch suggestions: wired to `drop_known` (`run(cal_lookup=…)`).
- convo-cal (same-day overlap check) and school-activity / school-family-day (`dup_scope`): unchanged.

## Reuse evaluation / source of truth / fallback

- python-caldav / vdirsyncer / khal and iCal dedupe tools only dedupe by UID / identical fields; none recognises "same
  day + location / keyword". Built in-house: standard library (difflib / re) + the executor's existing calendar
  capabilities; no network, no secrets.
- Source of truth: the family calendar, read fresh for that day before every write. Yearless dates take the closest year
  not earlier than 60 days ago; times use home_tz.
- No agent: matching is code; when unsure it holds and shows one line.

## Future changes / failure handling

- New activity type not matching: add words to `CONCEPTS` / `STOP` + test; false "same" -> red test first.
- Calendar unreadable -> create / suggest anyway; update failed / unknown -> one line, never re-run.
- Suggestion sentences compare only times, not locations (free text cannot reveal "venue changed"), so a venue-change
  suggestion is dropped as existing (known gap).
- Same day only: if an activity moves to another day and `create_event`'s duplicate check (+/-1 day, similar title)
  catches it -> hold; otherwise a new entry is created and the old one stays (known gap).
