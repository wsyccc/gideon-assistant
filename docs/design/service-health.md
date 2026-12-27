# Service "time since last success" watchdog

> Motivation: the photo backup (photo-backup) once failed every run for a month; cron kept running, logs kept growing, nobody noticed.
> "Running" is not "succeeding": the watchdog only counts successes.

## Declaration (`config/services.toml`, required for every entry)

| Field | Meaning |
| --- | --- |
| `success` | success criterion: `exit0` (cron / launchd, exit code 0) · `pm2_online` (resident pm2, online and running the repo script) · `none` (not monitored; only manual / external, and `success_note` is required) |
| `max_silence` | longest allowed gap without success: `30m` / `3h` / `2d`; at least two schedule periods (a single failure must not false-alarm) |

Validated in `svchealth.validate`, aggregated by `deploy.load_services` (`bin/gideon-dev gen` / config validation / tests all go red).

## How success is recorded

- **cron**: `bin/gideon-dev deploy apply` generates
  `sleep S; cd <repo> && bin/gideon-python src/gideon/dev/cronrun.py <id> -- <command> >> <log> 2>&1`: `cronrun` runs the command in the same Python process
  (runpy; `bash …` wrapper scripts stay subprocesses), writes the stamp, then exits with the same code — one stamp process fewer per run, failed runs recorded too.
  Exit codes follow the interpreter: `sys.exit(None)` → 0, int → low 8 bits, string / uncaught exception → 1; forked children of a task don't record; a run killed by a signal isn't recorded
  (judged by "time since last success", so the overdue alert still works). Minute / second staggering: `docs/dev/placement.md` 「错峰」 (staggering).
- **launchd**: the command is followed by `; <repo>/bin/gideon-dev health stamp <id> $?` (`;` not `&&`).
  State goes to `~/.local/state/gideon/health/<id>.json` (`last_run` / `last_rc` / `last_ok` / `fails_since_ok`).
- `only_dispatcher` cron entries (dispatch tick) are neither installed nor watched when this machine isn't the dispatcher (`deploy.installed_here`).
- **pm2**: `health check` judges live with `deploy.pm2_status` every round and records a success when online.
- Runners run `deploy apply` automatically when autosync pulls new commits, updating cron lines / plists; the MacBook doesn't autosync and needs a manual `deploy apply`.

## How alerts are sent

One watchdog per runner that has services: `service-health-server` (cron, every 10 minutes); Rusty is retired; the mac runs no resident jobs
and has no watchdog. `bin/gideon-dev health check`:

1. For each local service, silence = now − (last success or first-monitored time, whichever is later). Monitoring starts counting at first sight, so deploy day never treats history as overdue.
2. Over `max_silence` → executor `notify.owner_push` (level active) pushes "Gideon service silent: <id> (<host>)",
   with time since last success, failures since and latest rc. rusty / mac run bark_push via `ssh server-remote` (hence they're in runs_on).
3. **Push once**: request_id = `svc-silence-<host>-<id>-<silence start>`; the executor dedupes by request_id and `_alerts.json` records it.
   Bark didn't accept (failed / rejected) → not recorded, retried next round; unknown → recorded as pushed, ⛔ never re-pushed.
4. Recovery → record cleared; a later silence is a new period and is pushed once more.
5. rc 0 even when overdue: the watchdog is itself monitored as `exit0`, and rc 1 would cascade "service silent" into "watchdog silent".

Manual look: `bin/gideon-dev health check --dry-run` (looks only; no push, nothing recorded).

## Boot autostart reconciliation (mirrors dev-harness hostboot)

"Running" also isn't "will still run after a reboot": correct plists / crontabs / pm2 processes now don't guarantee they come back after a reboot.
Besides the silence watchdog, every `health check` round also runs `deploy.boot_status(host)`:

- **pm2 (server)**: the user-level unit `pm2-<user>` (`systemctl --user`, with XDG_RUNTIME_DIR filled in under cron) must be `enabled` (started at boot)
  and `active` (running now), with linger on; only a legacy system-level unit → migration hint. `~/.pm2/dump.pm2` (written by `pm2 save`, read by `pm2 resurrect` after reboot) must contain
  every registered service with `pm_exec_path` matching the repo script — otherwise pm2 brings back nothing or the wrong code.
- **launchd (mac / rusty / later friday)**: `deploy.plan`'s `_launchd_loaded` (`launchctl print
  gui/<uid>/<label>`) checks "loaded now", a different question: user LaunchAgents are only started by launchd when **someone is logged in at the console
  or auto-login is on**. `stat -f %Su /dev/console` reads the owner; `root` = nobody logged in; then
  `defaults read .../loginwindow autoLoginUser` checks for an auto-login user. Neither →
  after a reboot no user LaunchAgent on that machine (autosync included) starts, however correct the plist.
- **Unreadable = unjudgeable, ⛔ not fine**: if `systemctl` / `defaults` / `stat -f %Su` are missing (wrong platform)
  → unjudgeable, counted as neither problem nor fine, printed separately.
- `deploy check` merges `boot_problems` into `drift`; `svchealth.check_boot` is wired into `main_check`: Bark only on problems
  (hash of the problem set as request_id; unchanged content pushes once, changed or disappeared-then-reappeared pushes again; cleared on recovery;
  stored separately from silence alerts in `_boot_alerts.json`); unjudgeable items are printed, not pushed.

## Known gaps

- If the watchdog itself stops (cron deleted, machine down) nobody is told — its stamp is only visible to itself on the same machine. Cross-machine watching is future work.
- `exit0` trusts exit codes: a service that swallows errors and exits 0 is invisible (the check-in gate.sh rc is that of its last command). Fix that service's exit code when needed; no special cases here.
