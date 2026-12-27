# pm2 mutation lock shared with dev-harness

The pm2 daemon on server (`~/.pm2`) is shared by both sides. Design decision: pm2 / node versions are upgraded by dev-harness (`pm2-node-migrate upgrade`); Gideon's swscan only reports (see `swscan-global.md`);
every action that mutates the pm2 process table takes the same lock on both sides. Code `src/gideon/dev/pm2lock.py`, wiring `deploy._restart_pm2`, tests `tests/test_pm2lock.py`.

## Protocol (defined by dev-harness, implemented here from the file convention)
- Lock file `$PM2_HOME/dev-harness-mutate.lock` (default `~/.pm2`; one lock per PM2_HOME). `os.open(O_RDWR|O_CREAT, 0o644)` → `flock(LOCK_EX|LOCK_NB)` polled until timeout; not acquired = skip this tick; the kernel releases on process exit.
- Only flock decides ownership; the file holds `{who, pid, since (epoch s), host}` for information only, cleared before release (same shape as dev-harness).
- Scope: start / restart / startOrReload / delete / save / resurrect / kill / update run under the lock; jlist / ls / describe don't.

## Gideon side
- Swapping the pm2 daemon (following a Node upgrade to the new node) is under this lock too: `pm2swap.run_swap` (graph
  `pm2-swap`, docs in `procguard.md`) uses `mutate_lock(wait_s=lock_wait_s)`; not acquired = no swap this tick (`busy`), lock
  file unopenable = nothing done; an observe-only tick (nothing to swap) ⛔ takes no lock. Gideon acts only after dev-harness is
  dormant (`devharnesscut`); while it is awake Gideon only records "would swap".
- Only one mutation point: `deploy._restart_pm2` (delete / start / save; autosync code swaps, `deploy restart-idle`, dispatch self-heal deploy and `deploy apply` all use it); the whole batch runs under the lock.
- `pm2 jlist` is read before deleting. Same-named processes must all be in the registered `namespace` (default `default`) and run the same script; then same-named instances are deleted with an escaped, anchored regex, or started directly if none exist. Unreadable process table or a same-name conflict → stop and report. If delete reports failure, start continues only after readback confirms every target is gone. So service IDs shaped like `all`, numbers, namespaces or config files are always treated literally.
- After start, namespace, the instance count reported by PM2, and online status + new PID of every instance are verified before saving the process table and writing the version stamp. A code swap leaves a pending-swap marker before restarting and clears it on success, so a process left offline is checked again next round.
- The PM2 registered name is also used for local state files and as the single app name for `start --only`. Loading rejects empty names, whitespace, commas, path separators, NUL and `.` / `..`; the name plus the longest state-file suffix must fit within a single filename length limit.
- Try once first; if not acquired wait up to `pm2lock.WAIT_S`. Once acquired, first rerun the caller's `recheck` (restart-idle / self-heal deploy = guard "is the main tree up to date"; autosync = `_deps_dirty`; non-empty = skip this tick with a ⚠ line carrying "conditions changed while waiting for the pm2 lock" + the reason, recognized by `pm2_rechecked_out`; autosync doesn't push and keeps pending, self-heal reports the guard's reason), then recheck busy (new messages during the wait = skip). recheck doesn't run when there was no wait. Still busy after waiting → each item returns "pm2 is held by dev-harness": `reload_outdated` doesn't push a failure and swaps next round; `reload_stale` keeps `<id>.pending` whenever the restart didn't succeed; `restart-idle` reports it honestly; the dispatch self-heal deploy treats it as "still busy" and retries later.
- Lock file unopenable (permissions / read-only disk) or flock errors other than EWOULDBLOCK / EAGAIN (ENOLCK…) = `LockError`, reported as a restart failure, ⛔ never retried silently as busy.
- Same-thread nesting reuses the lock by depth (flock is per open file; a second fd in the same process would block itself); other threads queue on an in-process RLock first, ⛔ never borrowing.
- Lock order: per-service `restart_lock` first, then the dev-harness lock; dev-harness never takes the former, so no deadlock.

## Existing-solution evaluation
Candidates: (1) import dev-harness's `lib/pm2lock.py`; (2) wrap every pm2 command with its CLI `python3 lib/pm2lock.py run --who … -- <pm2 command>`; (3) implement the protocol ourselves.
Maintenance: dev-harness maintains its implementation, but repo paths / interfaces change at their discretion; the protocol itself (file name + flock) is agreed and rarely changes. License: all repos belong to the owner; no license issue.
Security: all three only touch one lock file under local `~/.pm2`; no network, no secrets.
Conclusion: implement ourselves — Gideon never imports dev-harness code (`workflow.backlog-and-knowledge` / AGENTS "fully independent of dev-harness"), and a CLI wrapper would tie every restart to the other repo's path; the protocol is a few dozen lines.

## Source of truth and periodic checks
The source of truth is the header comment of dev-harness's `lib/pm2lock.py` (protocol) plus this page; on mismatch the other side's header wins and this page is updated. Live check: `python3 ~/acme_auto/lib/pm2lock.py status --json` should return held + who=gideon:… while Gideon holds the lock.

## How changing facts are derived
The lock file location derives from `PM2_HOME` (default `~/.pm2`), never hardcoded; the wait limit `WAIT_S` lives only in code.

## Agent fallback
No LLM; no agent call sites.

## What will change / what to do on errors
dev-harness changes the protocol (file name, semantics) → update `pm2lock.py` and this page. ⛔ New Gideon pm2 mutation points must not call `subprocess.run(["pm2", …])` directly; always go through `_restart_pm2` or `pm2lock.mutate_lock`. Lock held for a long time (dev-harness stuck) → autosync returns "held" each round without pushing; stale services are surfaced by service-health / the dispatch version recheck.
