# Moving dispatch to friday — evaluated, not adopted

> **Decision**: friday is only a host for local models (Qwen inference, a dedicated ego browser), **not** a Gideon dev / dispatch host.
> Dispatch, test runs and pre-push stay on the server. Rationale: friday's memory and compute are reserved for local models and the dev harness; no Gideon clone, launchd jobs or PG test DB on top.
> The generic pieces built during the evaluation stay (a single `dispatcher = true` switch in code, `dispatch_host` / `server_gate`, a macOS `vm_stat` memory guard); everything deployed on friday was rolled back.

## Measurements at evaluation time (same commit, full non-slow unit suite, serial pytest)

| | server (4 cores / 3.8G) | friday (M5 Pro 18 cores / 64G) |
| --- | --- | --- |
| Full suite wall clock (no PG tests) | 9 min 09 s | 1 min 05 s (~8.4x; 94 PG tests skipped for lack of PG) |
| Full suite with PG installed | server pre-push 16 min 27 s (contended) | 2 min 44 s (unit) / 2 min 50 s (real pre-push) |
| pytest peak RSS | 137 MB | 130 MB |

With Qwen3.8-27B-8bit and the dev harness running, friday had ~13 GB free, so memory was fine; the speed gap is real, but the trade-off chosen was to keep friday free.

## Rollback checklist (done)

- config: removed `repo-autosync-friday` / `logship-friday`, friday's `dev_clone`, the friday transport in `backlog.toml`, friday in `MANAGED_AUTH_HOSTS`; `dispatcher` remains server-only.
- friday: removed both launchd plists, the repo clone, `~/.config/gideon/host.toml`, the pyenv python-build plugin / 3.15.1 (installed only for this), brew `postgresql@17` and manual symlinks; `me.gideon.ego-klasso` and its state dir are untouched.
- swscan for friday: no clone; read-only ssh pulls the software list and checks it on the server.

## If the migration is ever revisited

The dispatch host = the one machine with `dispatcher = true` in `machines.toml` (exactly one; any other count -> fall back to server). `server_gate` refuses non-dispatch hosts at the CLI entry; the NAS DB cross-host advisory lock (`dblock`) is the second line. To redo: clone + interpreter, `repo-autosync` / `logship` services, `backlog.toml` transport, managed-account host, `dispatch-queue` as launchd, migrate `order.txt` / history.
