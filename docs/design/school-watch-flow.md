# The two graphs of the school calendar watcher

Business criteria: `school-watch.md` / `school-family-day.md` / `school-activity-day.md`; this page covers only flow, retries and what verified the graph migration.

## Flow (graph `school-watch`)

Code `services/school_watch/school_flow.py` (graph), `family_flow.py` (graph of the family-day hook), `watch.py` (criteria helpers and calendar-writing hooks; `run` / `family_days` are thin shells).

<!-- flowgraph:school-watch -->
```mermaid
graph TD
    START --> fetch
    activity --> school_day
    advance -.-> remind
    advance -.->|done| END
    baseline -.-> remind
    baseline -.->|done| END
    compare -.->|first| baseline
    compare -.->|moved| rescan
    compare -.->|same| screen
    family --> activity
    fetch -.->|failed| END
    fetch -.->|ok| family
    hold -.-> remind
    hold -.->|done| END
    judge -.-> push
    judge -.->|quiet| advance
    push -.->|failed| hold
    push -.->|sent| advance
    remind --> END
    rescan --> screen
    school_day --> compare
    screen -.-> judge
    screen -.-> push
    screen -.->|quiet| advance
```

- `fetch` pulls the school calendar (failure ends at once, exit code 1); `family` / `activity` / `school_day` run the calendar-writing hooks in turn (errors record the exit code and don't block the comparison).
  The family-day hook is its own graph `school-familyday` (record before write / notification claim), see "Family day notices" below.
- `compare` → first time only builds the baseline (`baseline`); a campus change rescans everything first (`rescan`); `screen` finds unrecognized closures and only then `judge` (agent).
- `push` → `succeeded` / `unknown` go to `advance` (move the baseline); anything else to `hold` (keep the old baseline, recompute and retry next round).
- **Receipt read-back before pushing** (`_send`, `main` passes `store.get`): no receipt for this request_id → send; receipt `failed` (certainly not sent) → switch to
  `-t<n>` and look again; `succeeded` / `unknown` / `running` → ⛔ no resend, use its status. Re-pushing with one fixed id would only get the executor replaying failed,
  or a refusal because the body changed (agent wording differs each time), so the notice would never go out; a rerun after dying between sending and persisting the snapshot also relies on this step not to send twice.
- **No checkpoint, no interrupt**: one round a day from the start, cross-round state is the snapshot JSON (format unchanged); push
  claim → result lives in executor receipts, ⛔ never redo side effects by resuming the graph. A mid-way crash starts over next round, request_id replay and each hook's pending prevent redoing.
- **The course-change subgraph is not hooked in** (`course-change.md`): school closures' changes to the family calendar belong to `school_days` (`gideon-schoolday-*`, which the subgraph is told not to touch), and the subgraph knows only
  registered extracurriculars, so closures have no target there; forcing it would add an "unrecognized course" line per closure. Hook it when a course that follows school closures is registered.

## Family day notices (graph `school-familyday`, `watch.family_days`)

One step per node = graph `school-familyday` (`services/school_watch/family_flow.py`; `watch.family_days` is a thin shell). No checkpoint:
cross-round state is the pending file, calendar writes / pushes rely on executor receipt replay.

<!-- flowgraph:school-familyday -->
```mermaid
graph TD
    START --> load
    clear --> END
    compose --> send
    intend --> write
    load --> intend
    renumber --> END
    send -.->|dropped| renumber
    send -.->|running| END
    send -.->|sent| clear
    settle -.->|claimed| send
    settle -.->|due| compose
    settle -.->|nothing| END
    write --> settle
```

- "Newly written" = before writing, the receipt store had no request_id **that this round will use** (`next_rid`): the `-r2` used after a first failed, and the
  `-rN` of a re-create after an expired "already exists" both count. Rechecking with a new id and still "already exists" → say nothing (the first id finding "already exists" still says it once).
- Record it in the pending of `calendar/school_familyday.json` (changed ids in `rids`) before writing, so it is still pushed if it dies after writing; a failed push changes to `-t<n>` next round.
- A pre-write failure queued for retry (receipt running, phase retry / rhandover) = the calendar isn't changed yet: keep writing, say it next round by the receipt.
- Before sending, record the whole notice (id / body / dates) as `claim`; a crash mid-send replays it verbatim next round (already sent ones only replay), newly ready ones next round;
  failed / rejected drops the claim, recomposed with a new id next round, running is kept.
- Notice id `school-familyday-note-<dates…>`; dates whose write id changed carry `-rN` (deleted and re-created the same day is a new sentence, ⛔ never reuse the first notice's id).
- The write uses the recorded id (`write(rids=…)`). Crash before writing and the next snapshot no longer has the day: decided by that id's receipt — succeeded / unknown are reported, no receipt / failed cleared;
  still running (queued retry etc.) or no receipt store → kept for next round, ⛔ not blocking other days.

## Activity days: an item withdrawn by the school calendar is not restored from an old newsletter

When a newsletter item and a school-calendar item are the same thing (names may differ, word-set criterion of `merge_names`), the state records `cal` (the school calendar's original name; matched only by that name,
⛔ not passed to other activities through the newsletter's merged title). If one recorded name can no longer be said in full by today's school calendar (gone / half of a merged title removed), it is not restored: the school withdrew it,
the newsletter item sliding out of `LOOKBACK_DAYS` doesn't restore it either, and the day is not protected by the sliding window (still "delete only after not seen for two days").
Known leftover: when only one part of a merged newsletter title is withdrawn, the newsletter-only other part is not restored either.

## What verified the migration

- Old and graph versions run on the same real reads (school calendar, a copy of the production snapshot, `calendar.school_day_sync` dry-run) with pushes printed only and hooks `real=False`:
  no change / first baseline / removed closures plus an unrecognized wording / campus change (rescan) / June reminder — push titles, bodies, ids, persisted snapshot, exit codes and output identical.
- Time is dominated by `calendar.school_day_sync`, the same in old and new; the rest takes under a second. LangGraph import adds a few seconds once a day.
- Replay: old and new `run` on thousands of random inputs (empty receipt store) agree on pushes, persistence, exit codes and output; the family-day step likewise over several rounds.
