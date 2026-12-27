# Conversation calendar: a newly agreed lesson is first checked against "is this a change to an existing event"

> Layer above: `convo-cal.md` (the whole conversation-calendar flow; step 5 "new" goes through this first). Code
> `services/convo_cal/replace.py`, wired into `watch.process`; tests `services/convo_cal/test_replace.py` (replay of a
> Gmail thread) + `services/course_change/test_conflict.py` (card face / closing).

## Why

A teacher (Jamie) moved a make-up lesson from 14:15 to 14:30; the calendar already had "Mia 补课(Jamie 老师)" (Mia make-up,
teacher Jamie) created from chat by Elsa (not booked by this service, title without "钢琴" (piano)). convo-cal judged it a
new "钢琴补课" course → the conflict check hit the old one and sent a decision card, with an empty "来源:" (source) and a
reply example hard-coded to After school.
Rule: a time change both sides agreed to in the exchange = replace the existing event, edit + read back, ⛔ no notice or
decision card, only a trace in the processing record / receipts; ask only when unsure whether it replaces or adds.

## Subgraph convo-replace

A newly agreed lesson (kind=new, no replaces) that passed the code gate `core.gate` goes through this **before**
`core.plan`'s dedup / conflict check:

<!-- flowgraph:convo-replace -->
```mermaid
graph TD
    START --> find
    find -.-> judge
    find -.->|end| END
    judge -.-> plan
    judge -.->|end| END
    plan --> END
```

- **find** (code): candidates = same day, timed, not `gideon-schoolday-*`, and title / notes contain this contact's
  `keywords` / `names` / `new_title`, or notes mention this exchange (thread id / subject without Re:); **not limited to
  events this service booked** (Elsa chat, gmail-watch, hand-made all count). Latin words match as whole words (Mel ⛔
  doesn't hit Melody), Chinese ones as substrings. Events written by other still-valid items of this exchange this round
  are not candidates (two lessons agreed the same day ⛔ don't move the other one). If one is already at the new time (same
  start, and same end when the source gives it) → `already` (nothing written, no model); no candidate → `new` (dedup +
  conflict check + create as before); more than 6 → ask.
- **judge** (model via runner, call site `convo-replace`): reads the whole exchange + candidates (title / times / notes)
  and answers replace (with number) / new / unsure; code gate `check_answer`: only the three actions, the replace number
  must be a candidate, invalid = unsure → nothing written, ask one question in the notice; no tier answers → `retry`:
  judged again next round (thread not marked, `judge_tries` counted, ⛔ not created as new, ⛔ no question); 3 misses in a
  row → ask.
- **plan** (code): one-off event → `calendar.update_event` (scope=series + `require_single`, `notes_append` records
  "按往来改时间 old → new: quote" (time changed per the exchange)); one occurrence of a series →
  `calendar.move_occurrence`; if the source gives no end ⛔ never write a guess, let the capability keep the current
  duration. request_id `convo-repl-<uid hash>-<new start>[-<new end>]` (with end: a duration-only change ⛔ must not
  collide with the previous id and be replayed).
- Written (`op=replace`): record thread items (slot / uid, later changes matched by `replaces`) + shared processing record
  own_cal + executor receipt + one log line, ⛔ not in the note's "已改" (changed) list (no course-group push). unknown /
  3 failures → ask as before (errors need a person).
- If this item earlier sent a conflict card as a new course (id kept in `clash_ask`; old state recognised from why
  `conflict:<id>:held`) → when the replace is written / found already so, `conflict.close` closes that card automatically
  (⛔ never left: tapping "add anyway" would create a second lesson from its write plan); if closing fails record
  `clash_closed=false` and `retry_closes` retries each round (no model); already processed / not found counts as closed.
  Dry runs don't close.
- Duplicate-question detection uses only the certain parts (candidate title + times); the model's reason is display only
  (wording differs each time, ⛔ re-asking). An exchange subject counts as identity only if ≥16 characters (generic ones are
  too short).

## Two card flaws (fixed with it)

- "来源" (source) is required: `watch.source_label` = contact + exchange (it had been swallowed by a comment into empty);
  without a source `conflict.gate` returns unreadable (⛔ no card without a source).
- The reply example is composed from the two sides of this card (`conflict.reply_example`), ⛔ never hard-coded to After
  school. See "Card face" and "Closing a card" in `course-clash-card.md`.

## Cleaning up old items

- After a criteria change: `watch.py --only <thread> --rejudge [--real]` (rejudges once even if the thread is unchanged;
  what was written stays succeeded / already, not rewritten).
- A conflict card already sent for a matter settled elsewhere: `services/course_change/conflict.py close --ask cx-… --why '…'`
  (runs no option, rewrites the card with the reason).

## Off-the-shelf evaluation

- Candidates: ① calendar clients' "dedupe by title / time" (iCloud / python-caldav only know UID or identical fields);
  ② reuse `calendar_same.match` (same day + location / distinctive words); ③ a subgraph: code finds the same teacher's
  candidates, the model only judges replace / new.
- Maintenance: ① misses "same lesson with new title and time"; ② its criterion is "same activity", ignoring a genuine extra
  lesson with the same teacher that day, and it doesn't read the exchange; ③ criteria live here, reusing flowgraph / runner /
  executor write capabilities.
- License: LangGraph MIT (already a dependency), nothing new.
- Security: writes only via the executor (request_id + read-back); model output passes a code gate and can only pick a candidate.
- Conclusion: build ③ — "is it a time change" needs the meaning of the back-and-forth, and candidate scope and write style
  must fit this repo's calendar conventions.

## Source of truth and periodic checks

The exchange itself + the iCloud family calendar (read live around that day); thread state is only an idempotency record.
Search `convo_cal/watch.log` for "替换已有日程" (replaced an existing event).

## How changing facts are derived

The new time is assembled by code in America/Vancouver (tzdata, ⛔ no hard-coded offset); candidates are compared by the
date of their start converted to the family time zone.

## Agent fallback

The model only answers replace / new / unsure; no tier answers → judge next round, invalid / unsure → don't write, ask one
question. Candidates, already-so and what to write are all code.

## What will change / failure handling

- New teacher: add `names` to the `[[contact]]` in `config/convo_cal.toml` (other entries often create events with the
  teacher's name).
- Wrong replacement: change back with `calendar.update_event` (notes carry "按往来改时间 old → new"); replaying the same
  request_id writes nothing.
- Two lessons with the same teacher that day and the exchange changes one: the model picks the number; if it can't → ask.
