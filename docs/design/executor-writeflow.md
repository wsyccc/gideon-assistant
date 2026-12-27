# Executor generic write graph: prepare → effect (once) → three-way read-back → back off and reread

> Why: a write can succeed while its read-back fails; marking it unknown at once helps nobody.
> Code `core/writeflow.py` (graph, tick, recheck, notify), `core/executor.py`, `core/store.py` (receipt phase etc.); tests `tests/test_writeflow.py`. Adapter / checkpoints: `langgraph-flows.md`, `graph-checkpoint.md`.
> Retry after a failure before the write: see `writeretry.md`.

## One graph for all write capabilities

Every `kind = "write"` capability goes through `Executor.execute` on the same graph (`WriteFlow.build`), newly registered ones automatically; reads are single-step without a graph.
Multi-step writes (muse.chat, hosts.pkg_upgrade, school_day_sync…) have their own graphs; this one covers "one handler + read-back".

<!-- flowgraph:executor-write -->
```mermaid
graph TD
    START --> prepare
    effect -.-> requeue_park
    effect -.-> requeue_wait
    effect -.->|before_effect| settle
    effect -.->|effect_error| settle
    effect -.->|returned| readback
    park --> END
    prepare -.->|already| END
    prepare -.->|due| readback
    prepare -.->|fresh| effect
    prepare -.->|no_handler| settle
    prepare -.->|not_due| wait
    prepare -.->|retry_due| effect
    prepare -.->|retry_not_due| requeue_wait
    readback -.->|gave_up| settle
    readback -.->|not_effective| settle
    readback -.->|ok| settle
    readback -.->|retry_park| park
    readback -.->|retry_wait| wait
    readback -.->|undetermined| settle
    requeue_park --> END
    requeue_wait -.->|go| effect
    requeue_wait -.->|stale| END
    settle -.-> tell
    settle -.->|quiet| END
    tell --> END
    wait --> readback
```

- **The effect runs once**: record the receipt as `effect` (execution time, read-back deadline) before calling the handler; the read-back side has no edge back to the effect (locked by a reachability test),
  the only back edge is "retry after failure before write" (`requeue_*`, see `writeretry.md`); re-entering the node (died inside the handler) → closed as unknown, ⛔ never called again.
- **Three-way read-back** (verify's contract, `from gideon.core.executor import NOT_EFFECTIVE, ReadbackError`):

| verify returns | Conclusion | Then |
| --- | --- | --- |
| `(True, evidence)` | succeeded | — |
| `(NOT_EFFECTIVE, evidence)`: read, and it really did not take effect | failed | ⛔ no retry |
| raises (`ReadbackError` or any exception: secret / IMAP / network / timeout / remote not yet persisted) | the read-back itself failed | back off, return to the read-back node |
| `(False, …)` / `(None, …)` (old style): read but can't judge | unknown | ⛔ no retry (as before) |

  Old `False` isn't reclassified as failed: many mean "not confirmed", and "no effect" would invite a resend.
  Domain experts move each verify to `NOT_EFFECTIVE` / `ReadbackError`.
- **Backoff**: intervals 1, 5, 10, 15, 20… minutes, cumulative from execution 1, 6, 16, 31, 51…, capped at the read-back deadline (default 60 minutes, one last read at the deadline),
  still unreadable → unknown. The numbers live only in `writeflow.gap_minutes` / `DEFAULT_WINDOW_MIN`.
- **Window registered per capability**: `readback_window_min` in `capabilities.toml` (0..1440; 0 = read-back error means unknown at once).
  `ha.say_room` / `ha.echo_announce` register 0 (after an announcement the player is soon idle again, so a late read misjudges). ⛔ Don't hard-code in the graph.

## Where it waits

- **The synchronous part doesn't touch PG** (writes don't wait on a slow / down NAS): `prepare → effect → first readback` run without checkpoint and close at once if conclusive.
- A read-back error that must wait → stops at `park` (receipt `phase = wait`, `next_at`), handed to the **PG checkpoint thread** `executor:<request_id>`
  (request_id with `:` / over 128 chars uses `h-<first 40 of sha256>`): `interrupt` halts inside `prepare → wait`.
  The caller gets `unknown` + `pending: true` (contract unchanged: unknown = ⛔ rerun) + "handed off, read-back unavailable for now, next HH:MM, latest HH:MM, ⛔ don't resend".
  During handoff (phase = handover) tick ⛔ doesn't touch it; a thread lock held by tick = it took over; finishing only changes running receipts.
- **tick wakes it, ⛔ no resident sleep**: `bin/gideon readback tick` (`readback-tick-server` in `services.toml`, every 2 minutes) takes due receipts of this machine
  (wait with `next_at ≤ now`, or stuck in readback over 10 minutes = crashed in read-back): thread waiting → `run_thread(resume=…)`; no thread / unfinished →
  `run_thread` continues; PG unreachable → one read without checkpoint this round (park again on error). File lock for single flight; one error moves on to the next.
- **Restarts / code updates / machine changes** resume: progress is in the local receipt (phase / attempts / next_at / deadline / result) + PG checkpoint; graph state holds flow fields only,
  params / results / evidence only in the receipt (no secrets in checkpoints; verify runs only on the runs_on machine, handled by its tick).
- **Say it at once when nobody will reread**: no registered tick (e.g. mac) / PG handoff failed → unknown + "⛔ don't resend; later `bin/gideon readback recheck <request_id>`".

## Telling Alex the final state

- Only results closed in tick are notified (the caller only got "checking"): `notify_owner` via `notify.owner_push`, `reply_to` = the source thread at execution (receipt `origin_json`);
  Elsa thread → `readback`, system bot / no thread → `readback.ops`; no notice for thread-less successes or pushes' own read-backs; no duplicates; a failed notification ⛔ doesn't change the verdict.
- Wording (actual pushes are Chinese): 「confirmed by read-back」 / 「not confirmed by HH:MM, ⛔ don't resend, check: <check_hint>」 /
  「did not take effect: evidence」, ⛔ never urge resending; `done_phrase` / `check_hint` are in the capability table.

## Crashes / old receipts

- `recover_stale` by phase: prepare → failed; effect / old rows → unknown; on machines with tick readback / handover → wait, wait untouched
  (past the deadline tick runs the graph to close and notify, ⛔ no silent close); without tick → unknown.
- **Recheck later** `bin/gideon readback recheck <request_id>`: reads back once for an unknown receipt with an execution result (⛔ no rerun, ⛔ no waiting): effective → succeeded,
  not effective → failed, still unreadable → stays unknown. Inspect one: `bin/gideon readback show <request_id>`.
- A handler with several writes partly done (calendar split with two PUTs, school_day writing N blocks) must check step by step: multi-write graphs are a separate item.

## Existing-solution review

- Candidates: (1) LangGraph + PostgresSaver (adapter exists); (2) own retries over receipts; (3) Celery / RQ; (4) Temporal. (2) is hand-written; (3)(4) need resident services and ports.
- Licenses MIT / BSD. Conclusion: **use (1)** (owner's choice); cron tick wakes waits, the local SQLite receipt stays the truth.

## Source of truth, derivation, fallback

- Backoff: `writeflow.gap_minutes` / `DEFAULT_WINDOW_MIN`; window / wording: `capabilities.toml`; which machine waits: `writeflow.tick_hosts`.
- Interrupted threads piling up in `graph status` = tick not running; log `~/.local/state/gideon/readback/tick.log`.
- Next read-back and deadline are computed from receipt times, ⛔ no clock times in docs. All code, no model.
## Future changes / failure handling

- To report "no effect" return `NOT_EFFECTIVE`; if remote lag / a secret failure blocks reading, raise `ReadbackError`.
- tick stopped → receipts stay running, service-health warns; after recovery, past-deadline ones are read once, closed unknown and reported.
- PG down: new waits end unknown at once + recheck hint; tick still reads existing ones without checkpoint.
- For mac to wait: add a mac tick + direct PG.
