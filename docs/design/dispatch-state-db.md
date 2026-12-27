# Dispatch state in the database

> Feature card `dispatch`; tables and functions `src/gideon/dev/backlog_sql/0031_dispatch_state.sql`, code
> `src/gideon/dev/dispatchdb.py`, continued in `dispatch-state-db-notes.md`; wiring in `dispatch.py` (`state_store` / `_claim` /
> `_release` / `ensure_state_imported` / `alert_state_down`), tests `tests/test_dispatchdb.py`.

## Why

Dispatcher state used to be files in the dispatcher's state dir (`order.txt` / `drain` / `current.json` / `history.jsonl` /
`events.jsonl`) while the backlog lived in the NAS gideon DB, each writing on its own: items done while code never reached main;
moving to another machine needed file copies; other machines needed ssh to see state; parked items were invisible across
machines. One DB with strong transactions fixes this at the root.

## How it runs

| State | Table | Writes |
| --- | --- | --- |
| human order | `dispatch_queue(item, pos)` | `dispatch_set_order(ids, base)`: replaces the table; if read inside `order_lock()`, compared against that copy, changed elsewhere → `OrderConflict` (not written) |
| drain / pause | `dispatch_flag(name='drain')` | row present = drain; **shared by all machines** |
| current item | `dispatch_current` (one row, slot=main) | only via `dispatch_claim` / `dispatch_release` |
| history / events | `dispatch_history` / `dispatch_event` | history written in the release transaction; events best effort (DB down → stdout only) |
| cutover | `dispatch_mode` (one row) | written in the one-time import transaction |

**Claim** `dispatch_claim` (one call = one transaction): current row `FOR UPDATE SKIP LOCKED` (someone claiming → `busy`) →
another item there and the caller lacks the cross-machine lock → `busy:<item>` (holding the dblock = leftover from a dead
process, take over, record `took_over`) → new item while draining → `drained` → backlog row `FOR UPDATE SKIP LOCKED`
(`taken`) → status differs from what the caller saw → `conflict:<status>` → open items move to doing via `backlog_apply` (rev
mismatch → `conflict:…`) → write current + `claim` event. Any exception rolls back. `Dispatcher._claim` runs after engine
choice, before the session starts; on `taken` / `conflict` it rereads, up to 3 times; no claim = `DEFERRED` and `_halt` (no next
item), no session. The session's own `backlog start` is then doing → doing (a log line). A follow-up fix round reclaiming the
same item on the same machine passes. Status no longer open / doing at claim time (blocked / done / dropped outside): no
session (⛔ never override a human decision), not a consecutive failure, no circuit breaker, the queue moves on. Drain only
stops items **newly picked** by the queue (`_fresh`): self-heal / account-switch rounds of the same item (reopened) still run.
If anything after the claim (account, relay, snapshot, close) raises, `_session`'s finally releases it.

**Release** `dispatch_release`: cleared only if this item and this session (a taken-over one is left alone → `not_current`);
history in the same transaction. A crashed session also releases, with no history.

codex-home cleanup judges "in use" from `dispatch.current_record()` (DB or current.json; unreadable = keep).

**Mode** `dispatch.state_store()`: file mode (tests) → None; DB mode with a `dispatch_mode` row → Store (cached for the process);
no row (not imported / no table) → None, keep using files — during transition old and new code both read files, no split.

**One-time import** `ensure_state_imported` (start of the dispatcher tick): DB mode, not imported, local `dispatch.lock`
acquired (queue idle) → `Store.import_files`: one transaction writes `dispatch_mode` + order + drain + history / events (bad
lines kept as `raw`) and checks counts (mismatch → RAISE, rollback); after commit read back, and only on match rename the old
files to `<name>.imported-<batch>`, read-only; mismatch → push the owner, old files untouched. Already imported → `already`
(leftover files on other machines do not count). 0031 not migrated → no import; import rejected by the DB (rolled back) →
stay in file mode and push. Duplicate ids in `order.txt` are deduped. Other long processes cache "not imported" for up to
30 s: reads may switch late, but writes (`set_order` / `set_drain`) and reads inside locks always recheck, ⛔ never writing
into retired files; `order_lock()` read pre-import files but writing after it → `OrderConflict`. Import holds the local
`dispatch.lock` and the queue lock. The coordinator writes the queue before setting auto. `current.json` is not imported.
`blocked/` (which also has a shared table `dispatch_park`) and the `heal/` ledger are not in the DB yet.

**DB unreachable / rejecting** (permissions, broken function): `DS.StateDown`. tick → rc 1 + `alert_state_down` (at most one push
per 3 h per machine via `state-down.at`; ⛔ not cleared on recovery); queue `run()` → `DEFERRED`, no session; failed `_release` /
history writes go to stdout (`lost_history`, in dispatch.log) and stop the queue; a leftover current row is taken over at the
next claim holding the cross-machine lock. ⛔ No fallback to per-machine files. CLI `status/order/pause/resume/drain` exit 1.

**Non-dispatcher machines**: after import, `dispatch status|order|pause|resume` and coordinator `queue.* / dispatch.status`
read and write the DB directly, ⛔ no ssh forwarding; `status` "running" = local lock or a holder of the cross-machine lock in
the DB (`holder`). `move-to` skips copying files: "drain → wait for the old machine → check both switches → release"
(`dispatchhost.move_to`); drain is one shared row, so the old machine's previous pause (read before the change) is preserved.

## Existing options evaluated

- (1) files + ssh forwarding (the problem itself); (2) a separate queue service (Redis / RabbitMQ / Celery): one more service,
  still two sources of truth, no shared transaction; (3) PostgreSQL's `SELECT … FOR UPDATE SKIP LOCKED` queue pattern (same
  as the message entry): the backlog is already there, nothing new.
- License: PostgreSQL License (NAS package, in use). Security: no new port or credential (`~/.pgpass`, `config/backlog.toml`).
- Conclusion: use it — PG row locks + plpgsql functions.

## Truth, derivation, fallback

- State lives with the backlog in the NAS gideon DB, schema `gideon`; the state dir keeps only locks, logs, `blocked/` /
  `heal/` and import copies. Nothing is derived: "running" is measured from the local lock and the DB advisory lock holder.
- No model calls. Stalls are handled by dispatcher self-heal (`dispatch-selfheal.md`) via `claim_refused` / `state_down`.

## What may change / what to do on errors

- Follow-up items and measurements: `dispatch-state-db-notes.md`.
- Import readback mismatch: old files untouched → push the owner; check `bin/gideon-dev dispatch status` and
  `gideon.dispatch_*`, fix, delete the `dispatch_mode` row and reimport.
- Notify dev-harness before restarting the NAS / PG (shared port 5433).
