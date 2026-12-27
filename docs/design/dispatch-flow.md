# Three graphs for processing one dispatched item

> Feature card `dispatch`; code `src/gideon/dev/dispatchflow.py` (nodes and routes), `dispatch.py`'s `_dispatch / _drive / _leg_outcome / _heal`
> are thin shells into the graphs; tests `tests/test_dispatch_replay.py` (bench `tests/dispatchreplay.py`). The flow itself is still described in `dispatch.md` /
> `dispatch-repair.md` / `dispatch-selfheal.md`; this page covers structure only.

## What is in the graphs

In: one item from session start to close. Not in: the queue loop, local and cross-machine locks, engine pick and claim / release (`_session`'s try/finally,
resource boundary), starting the first-run process (`_first_run*`), relay watching (under the `watch` node), account fault judging (`_account_fault`),
rebase recovery (`_heal_rebase`).

## One item (`dispatch-item`)

<!-- flowgraph:dispatch-item -->
```mermaid
graph TD
    START --> session
    account_fault -.->|again| session
    account_fault -.->|done| END
    account_fault -.->|park| park_item
    heal -.->|done| END
    heal -.->|reopen| reopen_item
    heal -.->|resume| resume_rebase
    park_item -.-> heal
    park_item -.->|done| END
    reopen_item -.->|again| session
    reopen_item -.->|done| END
    resume_rebase -.->|again| session
    resume_rebase -.->|done| END
    session -.-> settle
    session -.->|switch| switch_engine
    settle -.->|account| account_fault
    settle -.->|done| END
    settle -.->|park| park_item
    switch_engine --> session
```

`session` = start a session round (runs the next graph inside). `switch_engine` = quota hit, next vendor; `account_fault` = broken account, switch account / engine;
`park_item` → `heal` → `reopen_item` / `resume_rebase` = self-heal and redispatch after getting stuck. The graph adds no step limit (convergence via ledger / round counts).

## One session round (`dispatch-session`)

<!-- flowgraph:dispatch-session -->
```mermaid
graph TD
    START --> first_run
    attach -.-> watch
    attach -.->|lost| no_session
    broken_binary --> END
    check -.-> conclude
    check -.-> repair
    conclude --> END
    first_run -.-> attach
    first_run -.-> no_slot
    first_run -.->|broken| broken_binary
    leg_status --> END
    leg_verify -.->|done| END
    leg_verify -.->|status| leg_status
    no_session -.->|done| END
    no_session -.->|leg| leg_verify
    no_slot --> leg_verify
    repair --> watch
    watch -.-> check
    watch -.->|leg| leg_verify
```

`attach` finds no session record → `no_session` (⛔ no relay). `check` → `repair` → `watch` is the repair loop after failed verification.
Switching legs (`leg_verify` → `leg_status`) verifies first, then checks item status; `Dispatcher._leg_outcome` calls the same two steps alone (graph `dispatch-leg`).

## Self-heal when stuck (`dispatch-heal`)

<!-- flowgraph:dispatch-heal -->
```mermaid
graph TD
    START --> enter
    await_live --> END
    classify -.-> await_live
    classify -.-> deploy
    classify -.-> handoff
    classify -.-> redispatch
    classify -.-> retry_later
    classify -.->|fix| fix_session
    classify -.->|foreign| hold_foreign
    classify -.->|human| tell_human
    classify -.->|quiet| END
    deploy -.-> retry_later
    deploy -.->|done| END
    deploy -.->|human| tell_human
    enter -.-> classify
    enter -.-> rebase
    fix_session -.-> handoff
    fix_session -.->|done| END
    fix_session -.->|human| tell_human
    handoff --> END
    hold_foreign --> END
    rebase --> END
    redispatch --> END
    retry_later -.->|done| END
    retry_later -.->|human| tell_human
    tell_human --> END
```

Classification is only in `selfheal.decide`; the graph takes one path per its `action`; if deploy / repair session / backoff fail it is re-judged and goes through the same exit table once more.

## No checkpoint

Graph state is live objects in this process (item snapshot, relay). If the process dies, the next tick redispatches by item status and reuses the worktree — as before.
⛔ Resuming mid-graph: first run / resume are development sessions with side effects; re-entering a node would redo them. No `interrupt` waiting for a decision (after pushing Alex the item closes).

## When changing this flow

- New branch = a node / exit + a replay script; `test_replay_walks_every_edge` lists unvisited edges.
- Re-record when behaviour is meant to change: `bin/gideon-python tests/dispatchreplay.py --record`, and say in the commit message what changed and why.
- Nodes take `dispatch.py` constants and module functions via `D.<name>` (tests stub there); the queue process loads this module at the start of `run()`.
