# Claude pool tickets for dispatch

> Split out of "managed accounts and rate limits" in `dispatch-server.md` (one-page limit). **The account pool lives only on friday; Gideon uses it through its API**: Gideon holds no account credentials and doesn't install / upgrade the pool. **Tickets are taken through the pool MCP's flow** (`agents/poolflow.py`; "ledger / in-flight" below
> means the ledger on the pool host; Gideon no longer touches local `taskcost` / `claudepool`): `flow_start` to get an account, `flow_report` on rate limit / auth failure (the pool cools it down and switches), `flow_report ok|failed` to finish.
> Criteria source `src/gideon/agents/claude.py::SessionAuth`,
> `src/gideon/dev/dispatch.py`(`_auth_available` / `_release_auth`)、`src/gideon/dev/relay.py`(`wait_for_account`)。
> tests `tests/test_dispatch_server.py`.

## One ticket per session

The pool (model_accounts `taskcost`) sums the segments of one task id over time and closes them as "one complete task" at the `ok` segment, to estimate whole-item quota;
opening a ticket also marks in-flight tickets on the same account as concurrent (`overlap`; such samples don't enter rate calibration). So:

- **Preflight**: preflight inside the dispatch process (`_preflight`, engine pick `_pick_engine` / switch) uses `check(keep=True)`, keeping the ticket for the session that follows;
  ⛔ don't open one for preflight and another at start (the second marks the first concurrent, and returning it doesn't undo that). After `tick()` another process starts, so preflight returns it at once.
- **First run and resumes**: `pick()` reuses a ticket in hand; `finish_round()` accumulates each round's token usage and the actual cost of paid tickets (`total_cost_usd`).
- **Settlement**: session closed (done / blocked marker in the session dir) with this round rc 0, `is_error: false`, model / reasoning tier matching the ticket → `ok`
  with accumulated usage; otherwise `_session` / `run` finish with `release()` as `failed` (never ran = 0 cost, ran = actual cost read).
  Switching to codex / no session started (early return) also returns it. A tier mismatching the ticket ⛔ isn't used for calibration.
- **Account fault**: rate limit `limited(until)` and auth failure `auth_failed()` **are only reported to the pool** (with actual cost read); the pool cools that account, avoids it, and returns a new ticket (switch to it)
  or "all full" + recovery time (`next_free_at` = it; ⛔ no local cooldowns, no own rotation, no guessed times taken as fact); pool unreachable = no account for now, `next_free_at` = 5 minutes later, reports queued.
- **Settlements that can't close**: pool unreachable → `poolclient` pending queue (disk, survives process exit; the next `pick()` runs `flush_spool` first); explicit pool error → stays pending, at most 3 more tries then dropped (pool TTL is the backstop);
  ⛔ must not block the next pick (resumes spinning), ⛔ must not be reused by the next item as its own.
- **A ticket this machine can't use** (other machines can't get key slots / the agy shell, non-Claude account, paid ticket with `allow_paid=False`): returned as failed with 0 cost, picked again with `avoid`, at most 3 times.
- **Environment**: the pool host (friday) reads the delivered `env_file` in full; other machines (server) read `remote.env` + the local files named in `remote.env_from_files` (sent by fleet-push). The session runtime dir stays the fixed `claude-home/dispatch`
  (no credentials inside; the pool's `CLAUDE_CONFIG_DIR` is the owner's interactive dir on friday, unused; tokens only via env), so switching accounts moves no transcripts. Auth failure is only reported (`flow_report auth_failed`), ⛔ no forced token refetch here. `machine` = `hostid.host_id()` (friday / server / mac …, names from `fleet.machines`).

## Session model unreadable

The model is read only from the tier table (`model-panel.md`): a dev engine whose model can't be read moves to the next; none readable → record `deferred`, start no session (⛔ no CLI default model).
Leftover: when the Claude tier is unreadable the preflight sleeps holding the lock; such deferrals also count as consecutive failures.

## Per-account wait reasons

When the pool returns `Wait`, `SessionAuth.wait_reasons` keeps each account's reason (redacted) into `engine_choice.claude_wait_reasons` and
`accounts_cooling.wait_reasons`; a `Wait(until=None)` without reset time is closed honestly (⛔ never as "account available"), and when the reason contains 「刚被别的任务挑走」 (just taken by another task,
ticket race) relay waits `POLL_SEC` and checks again once.

## Retrospective: main account told to wait

The pool returned Wait overnight for the main account (no 5h window): the pool's plan criterion went to accounts-dev; this repo only fixed
logging and the in-flight ticket leak (the old code opened a ticket on every "is there an account" and never closed it, occupying quota for 24 hours). Story: `knowledge/gideon-dev/dispatch-pool-wait-and-tickets.md`.

## Reclaiming orphan tickets of dead processes (flow version: see the note below)

> Flow tickets: opened tickets are registered in `agents/pool-flow-open.json` (owner pid / boot id / session id, `poolflow.record_open`); before opening a new one `pick()` runs `poolflow.reap_orphans`,
> reporting them failed to the pool (same rules as below: no child holding the shared lock, no child ever started = 0 cost); the `pool reap` CLI only handles the old local ledger (pool TTL is the last backstop). The rest is the original local-ledger text.

- Tickets left open by killed dispatch processes each held a share of the 5h window until the 24-hour TTL.
- server's `poolpick.pick_task` encodes host, PID, Linux boot id and process start time into the pool's temporary task id when opening, written in the same write. Before handing to the caller, the owner moves to `gideon_owner` and the original task id is restored, which settlement keeps using. A ticket kept from preflight gets the session id at session start. If registration fails, try returning the ticket at zero cost and answer this round with a Wait with a short retry time.
- `dispatch tick` and the preflight reclaim automatically before the next pick. `bin/gideon-dev pool reap --dry-run` previews reclaimable tickets on this machine; without `--dry-run` it closes and reads back. Ledger read / write failure exits 1; a busy lock is left for the next pick.
- Only unexpired tickets whose opening process is confirmed gone are reclaimed, including ones still with the temporary id. Linux recognises zombies, reboots and PID reuse. First-run and resume model children inherit a shared file lock of the ticket; reclaiming tries the exclusive lock. The ledger closes with `failed`, writes no usage sample, updates no cooldown. A paid ticket that had begun starting is conservatively settled at the reservation in `settled`; one that hadn't is returned at zero cost.
- Manual `pool pick`, cross-machine or undeterminable tickets keep the original settlement and TTL. The `gideon-opening-v1:` prefix in manual `--task-id` is reserved for the opening flow.

- Codex first-run switch: `materialize` raising OSError (pool credentials not delivered here) = local delivery problem: `_first_run_codex` wraps only `materialize`, records `dispatch_cred_unavailable`, `mark_unusable()` avoids that account and takes the next, ⛔ never judges failure from the previous account's output left in `run-000.json`, ⛔ never reports to the pool.
