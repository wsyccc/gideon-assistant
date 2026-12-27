# Calendar reconciliation subgraph

> Feature card `docs/features/calendar-reconcile.md`; code `src/gideon/calendar_reconcile.py`; tests `tests/test_calendar_reconcile.py`.
> Business rules of the three users are in their own docs: `school-day.md`, `school-activity-day.md`, `calendar-same.md`.

## Why

Three reconciliations (school-day time blocks, school activity days, recognize-the-same-event before writing) are all "read current → compute plan → write segment by segment → read back / observe twice before revoking", each was one big function
with branches mixed together (missing source, dry-run, revocation observation, partial writes). They share one graph; each writes only a `Job` (what each step does), the graph decides which step.

## Flow

<!-- flowgraph:calendar-reconcile -->
```mermaid
graph TD
    START --> read_source
    freeze --> read_current
    make_plan -.->|dry| preview
    make_plan -.->|idle| persist
    make_plan -.->|write| write_step
    observe_revoke --> make_plan
    persist --> END
    preview --> persist
    read_current --> observe_revoke
    read_source -.->|absent| END
    read_source -.->|full| read_current
    read_source -.->|partial| freeze
    readback --> persist
    write_step -.->|done| readback
    write_step -.->|more| write_step
```

| Node | Does | `school_day` | `school_activity` | `calendar_same.ensure` |
| --- | --- | --- | --- | --- |
| read_source | source full / missing or partial / none | school calendar ∪ newsletters; empty school calendar = none (whole run failed) | is the newsletter complete | can that day's calendar be read |
| freeze | missing / partial: ⛔ no revoke, ⛔ no changes to existing | no revocation observation | create only, no change / delete | create path only |
| read_current | read existing segments | each iCloud series, family days | state file | recognize same event (none that day: look 6 days around) |
| observe_revoke | revoke only after two in a row | `settle_obs` | record `missing` on the vanished day | — |
| make_plan | plan: same (not planned) / hold / create / update / delete | changed segments (`expect` signature checked here) | day by day | one step or none |
| preview | dry-run says, doesn't write | returns the plan | "to create / change / delete" lines | — (dry is inside execute) |
| write_step | **one segment per node** | CalDAV PUT / DELETE (If-Match) | one write capability + persist state | one write capability |
| readback | close with readback | 412 conflict reports the whole run (per-segment content readback in `verify_sync`) | — | (status, message) turned into the sentence to say |
| persist | persist / produce result | return value | state file + report lines | — |

## Recovery and side effects

- **No checkpoint** (`FG.invoke_detached`, not inherited inside the executor write graph). Cross-round truth is the state files (`school_day_obs.json`,
  `school_activity.json`) and executor receipts; a process dying mid-way is re-read and recomputed wholly next round. ⛔ Never continue a half-old plan from mid-graph (ETags / situation have changed).
- A write node makes at most one external write; request_id is content-determined (not recomputed across rounds from "what is still missing"):
  activity day = date / uid + content hash; recognize-same change = this mail + uid + all target values the mail wants; school day one id per whole run (the watcher sets it from the plan signature).
- Exceptions in nodes propagate to the caller as is: before the first write `BeforeEffectError` (keeps the retryable class), after it = unknown.

## Fixed during the migration (recognize-same, details in `calendar-same.md`)

Replay with a new id after partial recovery; old dedupe rejections counted as already there; overwrite by old date after a move;
an unchanged end no longer gets postponed; a changed date creating a second entry.

## Off-the-shelf evaluation

- Candidates: (1) the repo's `adapters/flowgraph` (LangGraph, MIT); (2) one graph each; (3) keep functions. CalDAV sync libraries (vdirsyncer etc.) only mirror two ends
  and don't know "school closed → series exception" or "same event" rules.
- Maintenance: LangGraph already a dependency; license: MIT; security: local, no egress, no secrets.
- Conclusion: use as-is (1) — the three have the same steps; one graph + three Jobs, branches and per-segment writes tested in one place.

## Source of truth and periodic checks

Graph structure truth = `calendar_reconcile.build` (the diagram here is reconciled by test); calendar truth = the iCloud family calendar, read live each round.

## Deriving changing facts

The graph holds no dates / thresholds; closures, campus, school year, observation days are derived in the pure functions each `Job` calls.

## Agent fallback

No model. Uncertain cases take hold (one line, no write), not handed to an agent to guess.

## What may change / failure handling

- A fourth calendar reconciliation: write a `Job` subclass, ⛔ no new graph.
- A step raising = the round stops at that segment, exception reported as is; written segments have their state / receipts and are reconciled next round.

## Verification

See the matching section of `progress.md`.
