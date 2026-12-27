# Recognising the same thing: the write and suggest paths (continued)

> Main page `calendar-same.md` (recognising / comparison rules); feature card `docs/features/calendar-same.md`.

## The writing path `ensure` / the suggest-only path `drop_known`

- When changing the start time: an end verified in the source is passed as is (**even if unchanged**, ⛔ don't drag it along
  by the old duration); unverified ones aren't passed, and the duration at write time is kept (⛔ never write a model-guessed
  end, nor an old end read earlier).
- Changes carry `expect_start` = the start read: if the resource's start differs before PUT (just moved by someone) → the
  capability refuses before writing and `ensure` holds.
- The change request_id `update_rid` = this mail + which event + **all** target values this mail wants (`wanted`; for
  things-to-bring / to-do, which are model wording, only whether present), not which currently differ, no old values: if after
  an unknown result the user restored only one item, a replay hits the same id, is refused by the executor → hold "don't
  change again".
- `notes_append` (new update_event param): appends to the notes as they are at PUT time, keeps the "安排:" header and footer,
  doesn't add a section already contained (idempotent); ⛔ never overwrite with the whole notes read earlier.
- `require_single` (new update_event param): a resource with RRULE / RDATE or single-occurrence overrides (expanded instances
  sometimes lack recurrence_id) → refused before writing, `ensure` holds. `notes_append` also appends to overrides whose notes
  still match the master; CR line endings are normalised to LF (a stray CR would cut the property line).
- `ensure` runs the calendar reconcile subgraph (`calendar-reconcile.md`). lookup unreadable → create directly
  (`create_event` has its own dedup). update via the executor; time / location changes get one line, things-to-bring / to-do
  only are silent; unknown gets one line "⛔ 不重跑" (not rerun). Only none leads to `create_event`: dedup refusal
  (`calendar_write.parse_duplicate_refusal`) hitting that day = exists, silent (that event's start in family time differing
  from the verified source = hold), hitting only other days = hold, truncated so the date can't be seen = hold; if that day
  was read this round with nothing matching, a same-day dedup refusal (possibly a replayed old receipt) ⛔ doesn't count as
  existing, report "not created" once; other failures one line with the reason, ⛔ don't ask to "confirm adding".
  `execute_real(real=False)` makes write capabilities dry-run; failed takes `receipt.error` (replays only say "already
  executed"), message not truncated.
- `drop_known`: klasso-watch / exs-watch "can add to calendar" lines are split at semicolons and full stops, dates taken from
  each sentence (ISO / 12 月 2 日 / Dec 2 / 12/2; a sentence without a date: the activity / deadline date first, then the only
  date in the summary), and when every date in a sentence is judged "identical" (match = same) → the sentence and its tail are
  removed; matched but time / place differ (update), unsure, unreadable → kept (a new message changing the time must be seen).
  Times respect am/pm (unmarked is checked against the calendar entry), a given end is compared too; date ranges
  (12 月 2 日至 5 日 / Dec 2-5) aren't guessed, kept; the exs-watch deadline is not used as the activity date. After one read
  failure no more reads this round; after `lookup_real` fails, this process treats it as unreadable for 10 minutes.

## Same-kind paths checked

| Path | Conclusion |
| --- | --- |
| gmail-watch `cal_apply` / `cal_note` / suggest branch | owned by gideon-dev (gmail-watch card), wiring split out: call `ensure`, don't push when line is empty |
| klasso-watch / exs-watch suggestion lines | wired to `drop_known` (`run(cal_lookup=…)`) |
| convo-cal new lessons | already "same day, same contact, overlapping time = exists", unchanged |
| school-activity / school-family-day | read that day's calendar before creating + `dup_scope`, unchanged |
