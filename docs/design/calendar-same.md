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
- Nothing on the day looks alike → also check 6 days either side (⛔ not 7: exactly a week apart is usually separately booked weekly lessons) (`moved_from`): a UID this path created, or title **and** location both match (occurrences of a recurring event /
  school-calendar entries / school days don't count) → hold, report once "looks like the same thing moved to another date", ⛔ no new event, ⛔ no automatic move. An unreadable day is skipped; nothing found → create.
  Cost: a separately booked lesson with the same name and place within a week is held once (not silent; add it by hand).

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

## Write path

`ensure` / `drop_known`, what an update carries, request_id, how duplicate refusals count, sibling-path check: continued in `calendar-same-write.md`.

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
- Date changed and title changed too (or no location), or moved a full week or more: not recognised; unless
  `create_event`'s duplicate check catches it, a new entry is created and the old one stays (known gap).
