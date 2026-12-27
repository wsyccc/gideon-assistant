# MyCity community course watcher: two flow graphs

> Main page `docs/design/mycity.md`; calendar reconciliation criteria in `docs/design/mycity-calendar.md`. Code `services/mycity/flow.py` (one run),
> `cal_flow.py` (calendar reconciliation), `theirs.py` (adopted courses handed to the course-change subgraph), `readback.py` (verifying uncertain entries by reading the calendar). Only via `adapters/flowgraph`.

## One run: graph `mycity-watch`

<!-- flowgraph:mycity-watch -->
```mermaid
graph TD
    START --> spots
    accept --> reconcile
    deliver -.->|next| pick_msg
    deliver -.->|retry| requeue
    fetch -.->|failed| login_failed
    fetch -.->|ok| parse
    fetch -.->|password| stop_login
    finish --> END
    format_changed --> queue
    gate -.->|login| reserve
    gate -.->|resume| reconcile
    gate -.->|skip| queue
    hold_empty --> queue
    login_failed --> queue
    parse -.->|empty| hold_empty
    parse -.->|ok| accept
    parse -.->|unreadable| format_changed
    pick_msg -.->|again| pick_msg
    pick_msg -.->|done| finish
    pick_msg -.->|send| deliver
    queue --> pick_msg
    reconcile --> theirs
    report --> queue
    requeue --> pick_msg
    reserve --> fetch
    spots --> gate
    stop_login --> queue
    theirs --> report
```

- `gate` exits: `login` time to log in; `resume` no login due but last run's fetched schedule (`inbox`) isn't finished → continue reconciling, no new verification code; `skip` go straight to sending.
- `parse`: unrecognized → `format_changed` (an agent reads it for a human, ⛔ no calendar writes); all unfinished classes vanishing at once → `hold_empty` (believed only if still empty next time).
- `accept`: `ok_at` is recorded and "recovered" sent only when the **schedule is recognized** (login OK but unrecognized only clears the backoff); the schedule is persisted to `inbox` before reconciling.
  An interrupted `inbox` is resumed at most 3 times, then dropped and Alex told.
- `deliver`'s retry edge: push clearly failed and under 3 tries → `requeue` (next round as `-rN`).

## Calendar reconciliation: graph `mycity-calendar`

<!-- flowgraph:mycity-calendar -->
```mermaid
graph TD
    START --> pick
    adopt --> follow
    claim -.->|unbuildable| record
    claim -.->|write| create
    clash -.->|blocked| record
    clash -.->|clear| claim
    clean --> record
    create -.->|failed| record
    create -.->|made| adopt
    decide -.-> plan
    decide -.->|done| record
    follow -.-> clean
    follow -.->|done| record
    pick -.->|course| recall
    pick -.->|gone| pick_gone
    pick_gone -.-> retire
    pick_gone -.->|end| prune
    plan -.-> follow
    plan -.->|done| record
    plan -.->|new| clash
    prune --> END
    recall -.-> decide
    recall -.-> plan
    recall -.->|done| record
    record --> pick
    retire --> pick_gone
```

- `recall`: an unknown result of deleting a series / cancelling an occurrence, and the sessions Alex added by hand, are verified by reading the calendar first (`readback.py`).
- `claim` → `create` → `adopt`: the possible UID is recorded and saved **before** writing the series (claim → write → result); an unknown result is kept and verified when the next generation is built, then deleted together.
- `follow`: only when all follow-up steps of the new series are confirmed written does `clean` delete the old series.
- `record` / `retire`: state saved after each course; messages and results are kept in `inbox` (continued after interruption).

## Uncertain entries (`readback.py`; calendar unreadable = leave as is, ⛔ no guessing)

| Recorded | When | Calendar read next round |
| --- | --- | --- |
| `maybe` (UIDs possibly written) | before creating the series (a withdrawn course counts that generation as used) | when the next generation is built: present → delete as old series; absent → strike out. Course withdrawn: delete those not started, only tell Alex about started ones (incl. failed deletions that dragged past the start) |
| `doubt` (cancelling an occurrence unclear) | cancellation result unknown | that day gone and other days of the series (incl. past) visible → record in `cancelled` (built separately if the class resumes); still there → strike out |
| `main_unsure` (series deletion unclear) | series deletion result unknown | read by **the schedule it was built from**: present → keep using; absent → `main_gone` (a new generation when the course returns); unreadable → leave it this round |
| `covered` (the session Alex added) | on adoption | he deleted it → build separately and restore; edited but not matching → say so once, add nothing |

When recognizing a series after lost state, days that can't be read → record `recover`, continued next round. A course built before (in `gens`) being rebuilt → with `force_new` (past sessions of the old series remain and the similar-name duplicate check would block); replays of the same request_id keep the original value.

## No checkpoints

A new process every 15 minutes; cross-run state is all in state JSON (login tier, `inbox`, calendar ledger, `pending`). Calendar writes / pushes only go through the executor with `request_id`;
a rerun only replays, ⛔ never redoing side effects through graph resumption. No interrupts in the graph: conflict / decision / undo card threads live in `services/course_change/`.

## Adopted courses: hooked to the course-change subgraph

A series Alex added by hand (`adopted` in the ledger; same-named single events built for the same session recorded in `also`) is outside the calendar ledger. `theirs.py`:

- **Before reconciling**, compare with the previous schedule and record differences in `theirs_todo` (adopted UID + that schedule); while recorded, "does it match" is not re-judged this round.
- To apply changes, the difference is computed against the **latest** schedule and passed as a structured notice (`trusted`, the course temporarily registered as `myr-<course no>`) to `course_change.flow.run`:
  cancel / change only on the adopted UID (⛔ not another same-named series), edit only on a unique match and raise an undo card. Class resumed / no longer adopted → drop.
- What the subgraph can't write (end time, location / room), mismatches, clash cards pending and unknown results are all told to Alex; "also updated accordingly" only when everything was changed.
- If a decision / conflict card was raised and the schedule then changed → remind him not to click that one (subgraph cards can't be recalled).
- The subgraph's own after-the-fact notice is not sent; results are merged into this service's message. Calendar unreadable → the todo stays for the next reconciliation.

A course entirely gone from the API: theirs stays untouched (`theirs`). Subgraph criteria in `docs/design/course-change.md`.

## Existing options evaluated

- Candidates: (1) LangGraph (the repo's `adapters/flowgraph`) + course-change subgraph; (2) keep the big functions and only fix the four leftover items; (3) move the self-built series to the course-change subgraph too.
- Maintenance: (1) one node per step, every edge tested; (2) more branches stuffed into the 200+ line `run` / `_course`, which is how the leftovers arose; (3) the subgraph finds targets by calendar keywords,
  while self-built series have UIDs and a ledger, so moving them would lose idempotency and generations.
- License: LangGraph MIT (already in requirements-runtime.txt), no new dependency.
- Security: writes still only via the executor (request_id + read-back); no new model calls (structured notices skip extraction); buttons accept only Alex.
- Decision: (1) — self-built series stay in the calendar ledger, only adopted ones go to the subgraph.

## Source of truth and periodic checks

Course source of truth = the MyCity API; whether a calendar write succeeded = executor receipts; when unsure, read the family calendar. Periodically read the per-step status lines in `watch.log`.

## How changing facts are derived

Login tier, usual weekday, series start and cancelled dates are derived from the API and state each run, ⛔ no concrete dates copied into docs.

## Agent fallback

Only on an API redesign does the `format_changed` node have an agent read it through the runner for a human (registered as `mycity-watch` in `config/agent_uses.toml`); everything else is code.

## What may change / what to do on errors

After changing a graph run `services/mycity/test_flow.py` (diagram check + every edge). Interrupted reconciliation: see `inbox.tries`; a course stuck at "calendar not written yet this round": check
`maybe` / `doubt` / `main_unsure` / `old` in the ledger — all mean the calendar was unreadable or a result unknown; verify the family calendar and clear by hand.
