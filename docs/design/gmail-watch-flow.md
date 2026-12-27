# Three flow diagrams of Gmail watching (gmail_flow)

> Main page `gmail-watch.md`; child routing / self-sent / calendar confirmation card in `gmail-child-routing.md`,
> `gmail-self.md`, `gmail-caldiff.md`; pushes go through the family-message entry graph `msg-entry.md`, atomic claim
> `msg-entry-claim.md`. Code `services/gmail_watch/gmail_flow.py` (graphs) + `watch.py` (criteria functions, thin shell).

## Why graphs

`run` / `handle_one` (~210 lines) / `resolve_deferred` were three big functions that grew a branch per fallback, and
teacher mail went a separate way (`handle_contact`). Split into three graphs (nodes ≤150 lines, named routes, each
tested); **every mail to push goes through the entry graph**, and the Klasso fallback claims each message atomically before
pushing. Criteria functions stay in `watch.py`, reached via `watch._Here()`.

## One round (gmail-round)

<!-- flowgraph:gmail-round -->
```mermaid
graph TD
    START --> load
    body -.-> mail
    body -.->|skip| next_uid
    body -.->|stop| finish
    connect -.->|fail| fetch_fail
    connect -.->|login| login_fail
    connect -.->|ok| list_uids
    deferred --> connect
    expect --> deferred
    fetch_fail --> END
    finish --> END
    head -.-> body
    head -.->|skip| next_uid
    head -.->|stop| finish
    list_uids -.->|baseline| END
    list_uids -.->|scan| next_uid
    load --> expect
    login_fail --> END
    mail -.->|next| next_uid
    mail -.->|stop| finish
    next_uid -.->|done| finish
    next_uid -.->|more| head
```

`deferred` = calendar supplement resend + gmail-defer; `connect` alerts on expired login / repeated read failure;
`list_uids` sets the baseline on first run and backfills by date when UIDVALIDITY changes; `head` skips gone / seen and
stops at `max_per_run`; `body` unreadable stops and retries; `mail` = the one-mail graph, retry / partial stops at that mail.

## One mail (gmail-mail)

<!-- flowgraph:gmail-mail -->
```mermaid
graph TD
    START --> invest_gate
    cal_check --> summarize
    cal_decide -.->|create| write_cal
    cal_decide -.->|none| summarize
    cal_decide -.->|suggest| cal_check
    caldiff --> settle
    cd_resume --> END
    classify -.-> route
    classify -.->|end| END
    defer --> END
    entry -.->|claimed| klasso_note
    entry -.->|end| END
    entry -.->|pushed| private
    family_day --> cal_decide
    invest_gate -.-> triage
    invest_gate -.->|end| END
    invest_gate -.->|resume| cd_resume
    klasso_note --> END
    private --> caldiff
    route --> family_day
    settle --> END
    summarize -.-> defer
    summarize -.->|handled| klasso_note
    summarize -.->|push| entry
    triage -.-> classify
    triage -.->|end| END
    write_cal --> summarize
```

| Stage | Node | Does |
| --- | --- | --- |
| Bookkeeping gate | `invest_gate` → `cd_resume` | trade records are booked before muting (not booked = retry); if only the calendar confirmation card was left undelivered last round → send the card only, ⛔ no reclassification |
| Triage | `triage` | self-sent / never-push list / PayPower routine → no model; Klasso notification mail checked against klasso-watch (handled / pending / down, `klasso_verdict` + processing record per `mail_seen`) |
| Classify | `classify` | model summary; muted preferences are quiet, unlisted ads not pushed |
| Routing | `route` → `family_day` | school group / course group / Alex only; **recipients of an unfinished push carry over**; school Family Day written to the calendar |
| Calendar decision | `cal_decide` → `write_cal` / `cal_check` | create writes directly; Klasso wait-first is stored; **creates from registered teachers' mail go to the entry graph prepare**; suggest first checks the family calendar |
| Summary | `summarize` | deadline line, Family Day line, render; already covered by Klasso → `klasso_note` (calendar line to the group + confirm card); wait → `defer` |
| Entry graph | `entry` | `msgentry.flow.run`: recipients persisted first; registered teachers with conversation-calendar branch + prepare; Klasso fallback carries the `klasso.body:` claim key, already pushed → `klasso_note` (consumes the evidence), being pushed / record busy → retry |
| Wrap-up | `private` → `caldiff` → `settle` | personal links DM'd to Alex; calendar diff (registered teachers already ran in the entry graph, rerun on dup); all delivered = pushed, else partial records who got it |

## Waiting for klasso-watch (gmail-defer)

<!-- flowgraph:gmail-defer -->
```mermaid
graph TD
    START --> next_rec
    fb_cal --> fb_push
    fb_caldiff --> fb_settle
    fb_private --> fb_caldiff
    fb_push -.->|busy| next_rec
    fb_push -.->|claimed| handled
    fb_push -.->|pushed| fb_private
    fb_settle --> next_rec
    handled --> next_rec
    next_rec -.->|done| END
    next_rec -.->|more| verdict
    verdict -.-> handled
    verdict -.->|down| fb_cal
    verdict -.->|pending| next_rec
```

Per record: `verdict` covered (time-window evidence / recognised in the processing record) → `handled` (write the stored
calendar entry, add a line to the group, claim evidence, rerun the confirm card, drop); within grace → next; grace expired →
`fb_cal` writes the calendar (not if the date passed) → `fb_push` via the entry graph (claim per message; pushed by another
source → `handled`; being pushed / record busy → next round) → `fb_private` → `fb_caldiff` → `fb_settle` (dropped only when
all delivered, else next round sends only the rest).

## Checkpoints and side effects

One cron run = one graph run, ⛔ no checkpointer: cross-round state is only `gmail/seen.json` (written after each mail, same
timing as before). Side effects carry stable request_ids through the executor (calendar `gmail-cal-<key>`, push
`gmail-<hash>`; rerun after a crash replays receipts); recipients are persisted before pushing (`state.route`, claim →
pushing), the processing record only after the entry graph succeeds; the Klasso fallback claims in NAS PG before pushing
(pushed = done / not pushed = release / half = stays pushing for own completion). At most one external side effect per node:
calendar writes only in `write_cal` / `fb_cal` / entry prepare, pushes only in `entry` / `fb_push` (DM and calendar-line
have their own nodes).

## Fixed along the way

- Atomic claim (`msg-entry-claim.md`) wired on the Gmail side; the klasso-watch side belongs to gideon-calendar.
- item.x in mail is recognised by `klasso.item:item:<id>` recorded when klasso-watch pushes feed posts (`mail_seen`, ±36 h,
  only what it recorded).
- Per-message segmentation (`mail_segments`: preview + full text + conversation link, ⛔ not split by quotes); a segment
  counts only if it is wholly within messages pushed in that conversation; too long / unrecognised → fallback.
- `state.route` persisted before pushing and reused on rerun; cleared when delivered (capped by `ROUTE_CAP`).
- Auto-created calendar entries from registered teachers are decided in the entry graph prepare by the conversation-calendar
  branch result; days that branch handled aren't created.
- Regression locks in `test_flow.py` (one each, all red if the root cause is put back); every edge covered by
  `test_*_graph_paths_cover_every_edge`.

## Off-the-shelf evaluation

- Candidates: ① LangGraph (the repo's only multi-step flow framework); ② keep hand-writing big functions; ③ Temporal / Prefect.
- Maintenance: LangGraph is pinned with one adapter layer for the repo; ③ needs resident services.
- License: LangGraph MIT; ③ costly to self-host.
- Security: pure local library, no ports or credentials; the adapter forces tracing off on import.
- Conclusion: use as-is: LangGraph (via `adapters/flowgraph.py`) — evaluated in `langgraph-flows.md`; migrate per the rule, no new
  state machine.

## Source of truth and periodic checks

Flow structure = `MailFlow.build` / `DeferFlow.build` / `RoundFlow.build`; this page's mermaid is checked by
`test_flow.py::test_flowcharts_in_design_doc`, every edge by `test_every_conditional_edge_routed` + three traversal tests.
Criteria and limit constants remain in `watch.py`.

## How changing facts are derived

No new hard-coded changing facts; `ROUTE_CAP` (300) = far above one round's `max_per_run` × rounds that can back up, only
against unbounded growth.

## Agent fallback

Classification still goes through the runner (Qwen → Codex → agy → Claude); whole chain down → `classify` returns retry and
the mail is redone next round (⛔ never push the original).

## What will change / failure handling

- A new step / fallback: add a node + named edge + a path in `test_flow.py`, update this page; ⛔ don't stuff branches into
  nodes and recreate the big function.
- A round misbehaves: watch.log lines match the pre-split ones; find the node from the log; `GR.trace` replays the edges taken.
- When the klasso-watch side claim is wired (queued for gideon-calendar), update "Fixed along the way" to both sides.
