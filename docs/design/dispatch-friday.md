# Moving the dispatch host to friday (server kept as a switch-back target)

> **Status**: server (4 cores / 3.8G) is too small for dev work, so it moved to friday (18 cores / 64G).
> **Split**: server = gateway (Feishu bot / MCP / notification intake / small scheduled jobs); coding, full tests, pre-push and dispatch sessions = friday.
> server's dev clone, venv and PG test runtime are **kept**, so you can switch back at any time (same command).

## One switch

The dispatch host = the one machine with `dispatcher = true` in `config/machines.toml` (exactly one; any other count -> fall back to server). Everything else follows it:

| Who | How it follows | Code |
| --- | --- | --- |
| `dispatch run/start/queue` | refused on non-dispatch hosts (rc 2, prints the right way) | `dispatch.server_gate` |
| `dispatch tick` (installed on both: server cron `dispatch-queue`, friday launchd `dispatch-queue-friday`) | on a non-dispatch host rc 0 "skipped" (rc 2 would make service health alert daily) | `cli._dispatch` |
| `dispatch status/order/pause/resume` | a non-dispatch host runs the same command on the dispatch host over ssh (with `--forwarded`: a receiver that is not the dispatch host refuses, ⛔ no bouncing); `--local` reads this machine only; `drain` is always a local switch (on a non-dispatch host it says it affects only this machine) | `dispatchhost.forward` |
| Coordinator `queue.* / dispatch.status` (capability runs_on server = gateway) | a non-dispatch host runs `dispatch coord <op>` over ssh (`ops.run_local` there, ⛔ not forwarded again; refuses if it is not the dispatch host); only stdout is parsed; read failure = failed, write failure / unreadable output = unknown (⛔ rerun); connector readback is forwarded too | `coord/ops.py::_forwarded` |
| Managed accounts | `MANAGED_AUTH_HOSTS` holds server / friday | `dispatch.default_auth_mode` |
| Cross-host single flight | NAS DB advisory lock (`dblock.py`), both machines connect | unchanged |

ssh aliases come from the `ssh` field of machines.toml (server→friday uses `friday`, friday→server uses `server-remote`).
The test identity is mac (not the dispatch host); the repo-root `conftest.py` pins `forward_alias` to "do not forward"; tests of forwarding itself (`tests/test_dispatchhost.py`) inject their own.

## friday memory guard

Starting a session needs free memory ≥ `dispatchhost.host_mem_need()`: unlisted machines = `dispatch.MIN_FREE_MB` (server 800 MB);
friday = base 6144 + free dev-harness autodev slots × 3072 (max 2 lanes; `-m autodevdispatch drive <id>` in `ps`, deduplicated by id;
can't tell -> treat all as free). The numbers live only in `HOST_MEM`.
Free memory is read as macOS `vm_stat` free + inactive + speculative + purgeable (`dispatch._darwin_available_mb`).

## Parallel pre-push

`pushgate.parallel_args`: when the caller passes no pytest args, friday uses `-n min(12, cores − 6)` (6 cores left for omlx-server and dev-harness),
other machines run serially, as does one without pytest-xdist (in `requirements-dev.txt`). friday full non-slow `-n 12` takes about 90 s
(server serial about 16 min). Each parallel worker has its own tmp state dir (repo-root conftest) and temporary PG cluster (`pg_cluster` is session-scoped).

## Notification exit

friday is not in the runs_on of `notify.owner_push`: `notifyclient.push` ssh-forwards to server's executor; undelivered reminders are deduplicated and summarized on resend (see `dispatch-selfheal-park.md`).

## Move / switch back: `bin/gideon-dev dispatch move-to <new> --from <old>`

> Dispatch state now lives in the NAS DB (`dispatch-state-db.md`): once there, step 4 copies no files and draining is a shared DB switch, so move-to is just drain → wait for the old host to stop → check the switch → release. Below is the full pre-DB flow.

Precondition: `dispatcher` in `machines.toml` already points at the new host, committed, pushed, and **pulled by both**. If the new host already has tick installed (true when switching back to server),
**first** run `dispatch drain --note 'move-to:派活机迁移中'` on it, then push the switch — otherwise after it pulls the switch and before move-to, its tick dispatches from
its stale order.txt (the DB lock only prevents two hosts dispatching at once, not an old order). On the **new** host:

1. Drain locally first (marker `move-to:派活机迁移中`; tick does not start until done); read-only check that the old host's `dispatch host` names the new one (not pulled -> stop, nothing changed);
2. ssh to the old host: read `dispatch status --local` (if it was manually paused, its words go into the migration marker `〔原暂停:…〕` (= "was paused: …"), recoverable after an interrupted run) → `dispatch drain`;
3. **Read status again** after draining (tick may have started a queue in between) and wait until the old host is idle (`--wait-min`, default 30 min; on timeout stop — the old host stops after its current item; then rerun as is);
   if local progress `move-to.json` says this run completed and the old host carries the marker = already migrated, refuse to copy again (old state must not overwrite new; not judged by the drain file, pause rewrites it); before import re-check this host is still drained and idle;
4. old host `dispatch export-state` → unpack here: `order.txt` / `history.jsonl` / `events.jsonl` / `blocked/` / `heal/`
   (**all** local ones move to `premove-<time>/` as backup, including ones the old host lacks; account home `codex-home`, logs and locks ⛔ not copied);
5. lift the local drain (stays paused if the old host was manually paused); read back that `server_gate` lets it through.

A failure at any step stops in a safe state (both drained); fix and rerun as is (idempotent). The old host's drain marker stays (no longer the dispatch host, tick skips anyway).
Worktrees of parked items on the old host are not moved; re-dispatch rebuilds them from origin/main.

## Migration checklist (main session, on friday)

1. friday: `git pull`; `bin/gideon-venv ensure` (installs pytest-xdist); `brew install postgresql@17` (PG tests must really run on a dev_clone machine, `tests/pgtmp.py`);
   `bin/gideon-dev knowledge sync` (knowledge cache; without it `test_experts` etc. are red); Codex hook trust (`docs/features/codex-hook-trust.md`; fleet probe `codex_hooks=none` = default `~/.codex` does not trust the Gideon project, affects interactive codex only; dispatch writes and reads back trust for its session dirs itself (when choosing an engine, on leg switch, before each first turn; a failed write counts as not passing and the next engine is tried, see `codex_session_hooks`)). For headless sessions without `LC_ALL`, `tests/pgtmp.py` adds `LC_ALL=C` (otherwise the macOS postmaster FATALs).
2. server: `git pull` (autosync does it within 5 min; after that server's tick skips, once its current item finishes).
3. friday: `bin/gideon-dev dispatch move-to friday --from server`, expect "✅ 迁移完成" (= migration done) (move-to before installing tick, so friday never dispatches from an empty order).
4. friday: `bin/gideon-dev deploy apply` (installs launchd `repo-autosync-friday` / `logship-friday` / `dispatch-queue-friday`), `deploy check` shows no drift; server `deploy apply` (only the dispatch-queue title changed).
5. friday: one real pre-push, note the wall clock; watch the first dispatched item until verified.

To switch back: on server `dispatch drain --note 'move-to:派活机迁移中'`, move `dispatcher = true` back to server, push, pull on both, then `dispatch move-to server --from friday` on server.
