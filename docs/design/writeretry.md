# Retrying failures before the write: temporary ones are queued per a registry and redone after 1/5/10/15/20 minutes

> Extends the write graph of `executor-writeflow.md` (`requeue_wait / requeue_park` in `core/writeflow.py`). Code `core/writeretry.py` (registry), `core/executor.py` (`RetryableBeforeEffectError`), `connectors/_remote.py` / `calendar_write.py` / `node/caldav.py` / `node/ha_api.py` (which failures count as temporary); tests `tests/test_writeretry.py`.

## Why and approach

> A request to add an appointment once ended at "I'll create it once the data source recovers" after a single calendar read timeout: no write was attempted and nothing in the system would ever make good on it.
> Requirement: calendar writes that time out keep being retried until written, for every calendar write operation, on the same 1/5/10 minute style schedule, 5 times.

- **What counts as "failed before writing"**: the handler raises `RetryableBeforeEffectError(kind)` (`core/executor.py`, subclass of `BeforeEffectError`) = certainly nothing was written, redoing the whole thing later may work.
  Sources: `connectors/_remote.run_node_script` (ssh timeout / unreachable / script replying timeout / 5xx for read-only calls; for calls with side effects only when "certainly not connected" or the script replies `not_sent`
  〔`node/caldav.py`: DNS failure / refused / TLS handshake not completed〕), `calendar_write._prepare` (`TimeoutError` / `ConnectionError`),
  `calendar_write.reject_write` (iCloud answered 5xx and did not accept). **⛔ Unknown results don't count**: timeout waiting for a write response, or a drop after connecting = the request may have reached iCloud,
  still recorded unknown, read back first, ⛔ no blind rewrite (`test_write_timeout_is_unknown_and_never_retried`).
- **Registry** (`core/writeretry.TABLE`, "capability → retryable failure kinds"; kinds in `KINDS`): the graph only queues what the table registers as "this capability + this kind"; a handler merely saying "retryable" doesn't count;
  unregistered = plain failed. Covers every calendar write capability (create_event / create_recurring / update_event / delete_event / delete_series / cancel_occurrence /
  move_occurrence / update_series / fix_timezone / to_utc / school_day_sync / school_day_pause / school_follow); `write_5xx` (iCloud 5xx) is for creation only
  (create_event / create_recurring: fixed UID + If-None-Match, a redo hitting 412 → read back, never two events); 5 consecutive 5xx record **unknown** (5xx does not mean rejected: a gateway may return 502 / 504 after the upstream committed), not reported as "not written".
  The rest (update_event 〔following is a two-step write〕 / reconcile / pause / school_follow / delete / cancel one / change one / split series) only retry read failures and connections never established. Failures after the first step of a multi-step write (`_put_new_series`) always become RuntimeError = unknown, ⛔ no queueing. Locked by `writeretry.uncovered` + `tests/test_writeretry.py`: a new unregistered calendar write capability = red.
- **How it queues** (`requeue_wait` checks the receipt on re-entry: not in effect / retry / rhandover = an old thread 〔e.g. the tick already redid and wrote it without a checkpoint while PG was down〕 → `stale`, end, ⛔ no switching back to retry and writing again; before redoing, the tick first checks the capability is still enabled, runs_on this machine, the initiator identity is still recognized and the arguments still validate under the current registry, else failed and notify; if the handover is slower than the first backoff and the redo already wrote, the receipt after handover wins, ⛔ never recorded as "not written"; an effect re-entry finding an execution result in the receipt goes on to read back, not unknown): `effect → requeue_wait / requeue_park → effect`: the receipt records `retries` / `effect_at` (failure time) / `next_at` = failure time + 1 / 5 / 10 / 15 / 20 minutes
  (`writeretry.GAPS_MIN`, same rhythm as `gap_minutes`), at most 5 retries (6 attempts, about 51 minutes in total); waiting works like read-back (the synchronous part, phase `rhandover`, hands over to a PG thread, which
  `interrupt`s with phase `retry`; the tick resumes to effect when due; the redo holds that capability's mutex). The redo is the **whole thing** (including the duplicate-check read before writing), read back as usual on success; 5 failures → failed,
  nothing written. No tick registered on this machine → failed at once with "cannot retry automatically", ⛔ never pretending it will.
- **To the caller**: the first failure returns `unknown + pending` (same contract as queued read-back: ⛔ don't resend), saying "not written, and nothing was written (reason); queued for automatic retry: first at HH:MM, then 1/5/10/15/20 minutes,
  at most 5 times; success (with the read-back time) or total failure (saying where it is stuck) will be reported in this thread"; replaying the same request_id says the same and does not rerun.
- **Telling Alex**: success → "failed before writing earlier (nothing written), written on retry N and verified by read-back: start time read back…"; failure → "kept failing before writing,
  retried 5 times at 1/5/10/15/20 minutes, none wrote; nothing was written (no half data in the calendar). Stuck on: …", sent to the original thread (Elsa thread → `readback`).
- **School-day reconcile watcher** (`services/school_watch/watch.py`): `calendar.school_day_sync` returning unknown + pending (receipt phase retry / rhandover) = a pre-write failure queued, calendar not yet changed: don't push "may have changed", keep pending and verify by receipt next round (succeeded → confirm and push, failed → say nothing).
- **Elsa side** (`gateway/agent.calendar_read_hint`, code): when a read-only calendar capability fails for a temporary reason (timeout / unreachable / 5xx), the tool result carries a `hint`: if the user wants to create / change / delete,
  call the write capability directly with what they gave (it checks duplicates itself and queues if it can't read), ⛔ don't just answer "I'll do it later"; only for a schedule question say honestly it couldn't be read.
- Outbound gate against empty "I'll do it later" promises: `no-empty-promise.md`.
- **HA reads** (`node/ha_api.get`): `TimeoutError` / a timed-out `URLError` gets 1 extra try (502/503/504 still at most 3), total budget 50 s (the outer ssh kills at 60 s); the per-request limit
  is **not** raised, still 20 s (`Wall` uses SIGALRM to cap the whole request at 20 s wall clock; urlopen's own timeout only limits one blocking call): HA normally takes about 8 s, 20 s is already 2.5×, a stuck request mostly won't answer at 30 s either, so one more try helps more than one longer one.

## Crashes / old receipts

- `recover_stale`: retry / rhandover have no side effects — with a tick: rhandover becomes retry for the tick, retry is left; no tick → failed. A retry that crashed inside the handler (phase=effect) is still unknown, ⛔ not called again.
- `effect` re-entry: receipt has an execution result and is in read-back / wait / handover → continue reading back (not unknown); died inside the handler → unknown.

## Existing options evaluated

- Candidates: (1) reuse the write graph's PG checkpoints + tick (same as read-back backoff); (2) own retry table + another scheduled job; (3) Celery / RQ delayed tasks.
- Maintenance: (1) already in the repo, same mechanism and tick as read-back backoff; (2) another scheduler to maintain; (3) resident service and broker.
- License: (1) LangGraph / checkpoint-postgres MIT; (3) Celery BSD.
- Security: (1) a library only, checkpoints hold flow fields only (arguments / results stay in local receipts, no secrets); (3) another broker port.
- Decision: **(1) directly**, adding only one "back to effect" edge gated by the registry; no resident service.

## Source of truth and periodic checks

- Intervals / counts = `writeretry.GAPS_MIN` / `MAX_RETRIES` (same rhythm as `writeflow.gap_minutes`, locked by tests); what can be retried = `writeretry.TABLE`; interrupted threads piling up in `graph status` = the tick isn't running.

## How changing facts are derived

- iCloud / HA timeout / 5xx wording (`writeretry.classify_read_error`, `node/caldav.never_sent`) changes with the services; update from the samples in tests, anything unrecognized is never temporary (failed).

## Agent fallback

- None. Retry criteria are all code; the hint when Elsa fails to read the calendar (`agent.calendar_read_hint`) is also code-decided wording, not left to the model.

## What may change / what to do on errors

- A new calendar write capability must be registered in `TABLE` (`tests/test_writeretry.py` turns red and names it); before widening write_5xx confirm "redoing the whole thing is necessarily idempotent". Errors: 5 failures → failed, reported to the original thread; capability / identity / arguments no longer valid at retry time → failed and notify.

Writes whose `request_id` starts with `mcp-confirm:` are not queued (`NO_QUEUE_PREFIXES`): a retry runs outside the initiator's graph and would skip its pre-execution re-check (`public-mcp-profiles.md`, the section on important writes).
