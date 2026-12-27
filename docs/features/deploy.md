+++
id = "deploy"
title = "Placement, deployment and inventory"
summary = "Installs this host's scheduled jobs (cron / launchd / pm2) from config/services.toml; autosync tracks main; inventory allows no stray services."
expert = "gideon-dev"
paths = ["src/gideon/dev/deploy.py", "src/gideon/dev/inventory.py", "src/gideon/dev/autosync.py", "src/gideon/hostid.py",
         "src/gideon/dev/stagger.py", "src/gideon/dev/cronrun.py"]
design = ["docs/dev/placement.md"]
tests = ["tests/test_deploy.py", "tests/test_inventory.py", "tests/test_autosync.py", "tests/test_stagger.py"]
+++
- Host identity comes only from GIDEON_HOST_ID / `~/.config/gideon/host.toml`; ⛔ unrecognized = error, never a default (`hostid.py`).
- `hostid.DEV_HOSTS` (mac / friday) = machines allowed to edit code directly; `hostid.is_dev_host()` fails closed. Used by `machinegate.py` to block writes / commits in the main worktree on non-dev hosts; see `docs/design/machine-gate.md`.
- Services with `needs_container = true` must have host ubuntu4; validated in `load_services`.
- cron: only the `# >>> gideon` marker block is rewritten; ⛔ never hand-edit crontab / launchd.
- Dirty worktree on a runner → autosync does not pull and reports dirty; after pulling new commits it runs `deploy apply` in a **separate process** (this process still has old code in memory).
- Retired launchd jobs are registered in inventory.toml `[[retired]]`: audit reports leftovers; apply bootouts them and moves the plist to `~/.local/state/launchd-retired/<batch>/`, ⛔ never deletes.
- ⛔ Cron minutes are not hand-written: `stagger.py` spreads them; `cronrun.py` records the stamp in the same process (`cron-stagger.md`).
- cron lines / launchd commands get `health stamp <id> $?` appended (for success = exit0 services); criteria and monitoring in card `service-health`.
- launchd: a correct plist that is not loaded is drift too. If apply must reload the very job this process runs under (decided by process ancestry, ⛔ not `XPC_SERVICE_NAME`, which is 0 in ordinary agents) → hand off to a one-shot launchd job (`com.example.gideon-reload.<id>`) that reloads later and unloads itself; ⛔ never bootout ourselves synchronously (setsid children die too).
- `reload_stale` (`deploy apply --since <sha>`): a pm2 service's deps changed → `_restart_pm2` restarts by exact process name and registered namespace, verifying instance count, online and new PID; dispatch queue deps (all of `src/gideon/`) changed → `dispatch.request_reload()` (drain if busy, nothing if idle); see card `dispatch` and `docs/design/dispatch-server.md`.
- pm2 start strips session environment (incl. `GIDEON_DEV_SESSION`): `service_env`.
- `boot_status` (wired into `svchealth.check_boot`): pm2 needs the user unit `pm2-<user>` enabled+active+linger (hints migration if only a system unit exists) and `dump.pm2` matching the registry; launchd checks for a console login / auto-login. Unreadable = unjudgeable, ⛔ not "fine". Card `service-health`.
