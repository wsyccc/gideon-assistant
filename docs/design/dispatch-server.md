# The dispatch queue lives on the server (dispatch, continued)

> Main page `docs/design/dispatch.md`; source of truth `src/gideon/dev/dispatch.py` (tick / preflight / managed accounts), `src/gideon/dev/dblock.py` (cross-host lock),
> `src/gideon/agents/claude.py::SessionAuth` (managed accounts), `src/gideon/dev/relay.py` (rate-limit account switching / waiting).

## Why

Design decision: the queue must not depend on a laptop. It used to be a background `dispatch start --queue` process on the MacBook,
which stopped when the lid closed, so overnight work never happened. The server is always on, so the queue lives there; laptops can still `dispatch run <id>` by hand.

## Usage

> The dispatcher is now friday (`dispatch-friday.md`); read "server" below as the dispatch machine. The dispatch commands (`tick` / `run` etc.) **run only on the dispatch machine** (`dispatch.server_gate`); elsewhere rc 2. The main session only enqueues (`backlog add --auto` / `backlog auto <id>`), orders with `backlog prioritize <id> --text P0`, and checks `dispatch status`.

```bash
bin/gideon-dev dispatch tick --max 5               # for the scheduler (server cron): start the queue in the background if due
bin/gideon-dev dispatch drain [--off] [--note ...] # drain: queue stops after the current item, tick doesn't restart it
bin/gideon-dev dispatch run <id> --auth managed    # dispatch by name with managed accounts (the server default)
```

## Six pieces

| Piece | How | Criterion |
| --- | --- | --- |
| Scheduled start | `dispatch-queue` in `config/services.toml` (server, cron every 10 min) runs `bin/gideon-dev dispatch tick --max 5` | `dispatch.tick` |
| Cross-host single flight | besides the local flock, a session-level advisory lock in the NAS gideon DB (key `dblock.KEY`) | `dblock.DbLock` |
| Managed accounts | server sessions use the Claude token from a pool flow ticket (credential files are delivered by friday) | `SessionAuth`, `MANAGED_AUTH_HOSTS` |
| Memory guard | before each item, MemAvailable in `/proc/meminfo` < `MIN_FREE_MB` (800) -> postpone | `dispatch.Dispatcher._preflight` |
| Handover / maintenance | `dispatch drain`: stop after the current item, tick doesn't restart; `--off` lifts it | `dispatch.drained` |
| Reload after pull | autosync sees this pull touched dispatch deps -> drain only; after the current item, the next tick lifts it and resumes | `dispatch.request_reload` / `deploy.reload_stale` |

### tick decision order

Auto-lift a "reload drain" (below) -> drained -> running locally (flock) -> no auto + open items -> low memory -> all accounts cooling down ->
cross-host lock held (try and release immediately; the real holder is the queue process it starts). Any hit logs one line (stdout to `tick.log`; postponements also to
`dispatch/events.jsonl`) and exits rc 0; if all pass -> start `dispatch queue --max N` in the background (new process group, output to `dispatch/dispatch.log`).
DB unreachable / cross-host lock can't be set up -> rc 1, so `service-health-server` sees it.

### Reload after pulling new code

The queue is a long-running Python process; when `src/gideon/` changes on disk its memory still holds the old code (it never re-reads). Incident: a queue kept running old code that didn't know `kind=ops`
and judged a finished item unverified, until someone ran `dispatch drain` manually.

- `autosync` (`deploy.autosync` -> a fresh process `deploy apply --since <pre-pull sha>`, already on new code) computes which files the
  pull changed and calls `deploy.reload_stale(host, changed)`:
  - a pm2 service's (`bark-server` / `ai-usage-exporter`) script or same-dir deps changed -> `deploy._restart_pm2` restarts that one via
    `pm2 delete` + `pm2 start --only` (never a global `pm2 restart`), reading back jlist to confirm `online` with a new pid.
  - dispatch queue deps (all of `src/gideon/`, `bin/gideon-dev`, `bin/gideon-python`, see `deploy.DISPATCH_DEPS`) changed
    -> `dispatch.request_reload()`.
- `request_reload()`: queue dispatching (`dispatch.running()`) -> only `set_drain(True, dispatch.RELOAD_NOTE)`; never hard-kill a
  running session; after its current item, the `run()` loop sees the drain and exits (existing drain mechanism). Not running -> nothing to do; the next start
  is new code anyway. If busy-ness can't be determined (`running()` raises), treat it as busy.
- `tick()` first calls `dispatch._release_reload_if_idle()`: drain reason carries the `RELOAD_NOTE` marker and the queue has exited
  (`running()` false) -> lift the drain and continue (`tick()` itself runs in a fresh process after the pull, so the
  `dispatch queue` it starts is new code). A manual `dispatch drain` has no such marker and is never auto-lifted.

### Cross-host lock

- Long-lived psql (same connection as the backlog, `backlogdb.pg_for`: direct on server, via ssh from laptops):
  `SELECT pg_try_advisory_lock(KEY)` returning `t` means acquired; the open connection = the held lock; closing stdin -> psql exits -> PG releases.
- If the holder crashes / a laptop lid closes and ssh drops, PG releases on disconnect — no stale lock (`test_db_lock_released_when_holder_process_dies`).
- The connection sets `PGAPPNAME=gideon-dispatch@<host>`; on failure, `pg_locks x pg_stat_activity` reports the holder.
- DB unreachable -> refuse (never fall back to a local-only lock: two hosts would dispatch at once). Before each item, confirm the connection is alive; dropped = lock released -> stop the queue.
- DB mode only (`config/backlog.toml` store = "db"); file mode in tests has no cross-host lock.

### Managed accounts and rate limits

- Fixed config dir `<state dir>/agents/claude-home/dispatch`: session JSONL lives under it, so `--resume` finds the same session after an account switch;
  the token goes only through env `CLAUDE_CODE_OAUTH_TOKEN`, never argv / logs (events record only the account name).
- `SessionAuth` lets the account pool choose; one ticket per session, settled only at wrap-up: see `dispatch-claude-ticket.md`.
- Session hits a rate limit: relay cools down the **current account** until the reset time in the session JSONL; another account available sooner -> switch and resume immediately (not a repeat hit); all cooling -> sleep until the earliest reset (chunks <= 60 s, zero requests).
- Auth failure: only report `flow_report auth_failed` to the pool (the pool cools down and switches; ⛔ no local token re-fetch or self-cooldown); no account works -> block for a human.
- Before starting an item the queue waits until `Wait.until`, and tick postpones launching. `claude_wait_reasons` in `engine_choice` and `wait_reasons` in `accounts_cooling` record the reason per account.
- Other hosts default to `--auth login`: the account logged in under `config_dir`, as before.

## Handover

The old MacBook queue process (no cross-host lock code) understood neither the lock nor drains. Sequence: drain the server first (tick installed but not starting)
-> a one-off babysitter script waits for the old queue to **exit on its own** (no auto items left / limit reached)
-> ssh to server for `dispatch drain --off` + `dispatch tick` -> the server takes over. The babysitter **never kills processes** (stopping a queue on the owner's machine needs the owner's consent).

## Live test

- server: after autosync, `deploy apply` installed cron `*/10 ... dispatch tick --max 5  # gideon:dispatch-queue`; `deploy check` showed no drift;
  while drained, `dispatch tick` reported it was draining and did not start, rc 0.
- Managed-account probe: on the server `SessionAuth().pick()` -> claude_all; `claude -p --agent gideon-dev --permission-mode auto` (fixed config dir, token via env) returned `PROBE-OK`.
- Cross-host lock: while the server was dispatching, `DbLock.acquire()` on the MacBook -> False, holder `gideon-dispatch@server`.
- Real dispatch: server `dispatch start <id>` -> session used claude_all, edited files on the server, full pre-push green, pushed; after 8.5 min dispatch verified **verified** and the worktree was cleaned.
