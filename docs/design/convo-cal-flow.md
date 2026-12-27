# The two graphs of the conversation calendar + who is responsible for notifying

> Home page `convo-cal.md` (business rules). Code `services/convo_cal/flow.py` (graphs), `watch.py` (reading, production dependencies, scheduled round and entry branches);
> tests `services/convo_cal/test_flow.py` (every conditional edge + regression locks for past bugs).

## Why

`watch.py::process` was one big loop mixing seven or eight branches per item, narrow / wide calendar reads and failure retries; changing one path easily missed another. As a graph, branches are named conditional edges,
locked one by one by tests. It also gathers "who says the result handed to the entry graph" into one place.

## Graph convo-cal: walk the changes in one thread item by item

<!-- flowgraph:convo-cal -->
```mermaid
graph TD
    START --> judge
    already --> pick
    ask --> pick
    clash -.-> write
    clash -.->|held| pick
    clash -.->|wait| pick
    done_ok --> pick
    doubt --> pick
    failed -.-> give_up
    failed -.->|retry| pick
    gate -.->|pass| read_near
    gate -.->|reject| ask
    gate -.->|skip| pick
    give_up --> pick
    hold --> pick
    judge -.->|fail| END
    judge -.->|ok| pick
    make_plan -.-> already
    make_plan -.-> ask
    make_plan -.-> clash
    make_plan -.-> write
    match_old -.-> already
    match_old -.-> ask
    match_old -.-> write
    match_old -.->|plan| make_plan
    match_old -.->|retry| pick
    past --> pick
    pick -.->|done| record
    pick -.->|item| sort
    read_far -.->|ok| make_plan
    read_far -.->|unread| pick
    read_near -.->|match| match_old
    read_near -.->|plan| make_plan
    read_near -.->|unread| pick
    read_near -.->|wide| read_far
    record --> END
    sort -.-> doubt
    sort -.-> past
    sort -.->|open| gate
    sort -.->|pending| hold
    sort -.->|settled| pick
    unknown --> pick
    write -.-> failed
    write -.-> unknown
    write -.->|dry| pick
    write -.->|succeeded| done_ok
```

- **judge**: read by the runner; no model answer or `items` not an array → fail (the thread records no signature, re-judged next round).
- **sort**: past ones recorded silently; pending only recorded; withdrawn / unsure asked once; written / unknown result / failed to the limit left alone.
- **gate**: `core.not_ours` silent; `core.gate` failing → ask.
- **read_near → read_far**: cancel / move read [today - `PAST_DAYS`, today + `window_days`] (an instance moved to the past or far ahead keeps its original date as recurrence_id).
  Cancel: found nowhere and not cancelled by this service → ask; the found one now in the past → ask. Move: another candidate the same day not at the new time → ask.
- **match_old** = subgraph convo-replace; **clash** = subgraph course-conflict; **write** goes through the executor (request_id + readback),
  failures take conditional edges by `tries`: below the limit retry next round with `-rN`, at the limit ask a person. A non-clear-failure status such as `running` = unknown, ⛔ no new request_id rewrite;
  unknown / limit-reached items are ⛔ not overwritten even if later judged pending. An unfinished thread has its signature cleared and is re-judged next round.

## Graph convo-thread: one thread, one round (shared by the scheduled round and the entry graph's convo node)

<!-- flowgraph:convo-thread -->
```mermaid
graph TD
    START --> admit
    admit -.-> judge
    admit -.->|same| collect
    admit -.->|wait| END
    collect -.-> hand
    collect -.-> notify
    collect -.->|quiet| END
    give_back --> END
    hand --> END
    judge -.->|ok| sign
    judge -.->|partial| collect
    judge -.->|retry| give_back
    notify --> END
    sign --> collect
```

- Scheduled round: wait for the watcher (wait) → changed? → judge (convo-cal subgraph) → record signature → notify (composed into the outbox via the entry graph).
- Entry branches (`mail_branch` / `klasso_branch`, subgraph of the family message entry graph's convo node): the same graph takes hand and returns the result; unfinished takes give_back.
- Thread signature = message id + body hash + sender (`v2:`); a pre-deploy length-based signature that matches is replaced in place, ⛔ not re-judging everything.

## Notification responsibility lives in one place (state.json)

When a branch result is handed out, it moves from the thread `note` into `handed` (id, source, time, content), persisted before being put in the processing record as a draft. The id travels with the composed body,
and `convo.handoff:<id>` is recorded only after a successful push (re-pushing an old draft records only what it carried).
- Recorded → cleared next round; a branch re-entering removes it first, ⛔ not saying it twice.
- Not recorded after the waiting time of that watcher (push keeps failing, mail deleted, conversation gone) → the scheduled round pushes it itself and drops that branch draft. The composed draft stays for verbatim re-push
  (a changed body with the same request_id is refused), so if that path later succeeds it may repeat once: better push twice than miss.
- A new result in the same thread before delivery → changed / to-ask items merge into the same entry; for days still waiting / handled, the re-judged round wins. `--only` handles only that thread's handoff.
- Crash at any step: `handed` remains and a rerun of the branch gets it back.

Known narrow gaps: if the scheduled round hits its time limit in the seconds between the entry graph reading a draft and recording delivery, two pushes; when old signatures (length only) are replaced,
a same-length edit made just before deployment is not noticed (in exchange old threads are not all re-judged).

## Side effects and recovery

Neither graph has a checkpoint (`FG.invoke_detached`, not inherited when nested in the entry graph): cross-round truth is `state.json` and executor receipts, each item persisted as it is written;
a dead process is re-read and recomputed wholly next round, ⛔ never continuing an old plan from mid-graph.

## Not done: hooking in the course-change subgraph

The backlog note asks certain class / no-class changes to go through `course-change` (notice after, with undo). Hooking it now would lose behaviour: no `replaces`, a move request_id without the new time,
self-created one-off classes not editable, only the previous / next week read, unregistered counterparts pushing "unrecognized", notices not merged with the mail summary. Separate item; this migration keeps behaviour unchanged.

## Off-the-shelf evaluation

- Candidates: (1) two graphs on the repo's `adapters/flowgraph` (LangGraph); (2) stuff the whole thread into the course-change subgraph; (3) keep functions, only fix the four leftover bugs.
- Maintenance: (1) branches testable one by one, same as the entry graph / calendar reconciliation; (2) needs the gaps above filled first; (3) branches keep piling into one loop.
- License: LangGraph MIT (already a dependency). Security: (1) purely local, no egress or secrets, writes still only via the executor.
- Conclusion: use as-is (1): adapter and test tools exist, no new dependency.

## Source of truth and periodic checks

Truth = the messages themselves + the iCloud family calendar; `handed` staying non-empty = that watcher keeps failing to push (log says the conversation calendar pushed it itself).

## Deriving changing facts

Days read back and the retry limit are `flow.py` constants; waiting time for a watcher comes from config `gmail_wait_min` / `klasso_wait_min` (code constants by default).

## Agent fallback

Only judge (`convo-cal`) and match_old (`convo-replace`) ask a model, failure handling above; the rest is code.

## What may change / failure handling

Adding a branch = node + exit table + test; `test_flow` reconciles the diagram. A stuck thread: check the judgement lines in the log, re-judge with `watch.py --only <thread> --rejudge`.
