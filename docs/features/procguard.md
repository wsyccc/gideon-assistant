+++
id = "procguard"
title = "Shared process cleanup: pm2 daemon on new Node, orphan / test-leaked / duplicate processes"
summary = "bin/gideon-procguard hourly: if the pm2 daemon's node differs from the symlinked node, save -> time-limited swap under lock -> read back each -> restore on failure (graph pm2-swap); orphan claude / codex, test leaks, one-off pm2 daemons and duplicate pm2 processes are judged per pid; report only until observed two days and dev-harness has stopped; results go in the daily report."
expert = "gideon-dev"
paths = ["src/gideon/dev/pm2swap.py", "src/gideon/dev/procjudge.py", "src/gideon/dev/procguard.py", "bin/gideon-procguard", "services/procguard/run.py", "config/procguard.toml"]
design = ["docs/design/procguard.md", "docs/design/procguard-reap.md", "docs/design/pm2-shared-lock.md"]
tests = ["tests/test_pm2swap.py", "tests/test_procjudge.py", "tests/test_procguard.py"]
+++
- All rules in `procjudge.py` (pure functions): act by pid only, ⛔ `pkill` / `killall` / process groups; every failure direction is "leave it"; re-judge fully before acting (cwd / env / CPU / dispatch read live; duplicates from live jlist + ps by script position / `-m` + args, detached ones also by pm2 env, with a control process); agents need two CPU samples confirming idle; interactive (has a terminal) / running dispatch / company / other users' / the real `~/.pm2` daemon are never touched.
- Daemon swap lives in `pm2swap.py`'s graph, **all inside the pm2 mutate lock**; ⛔ no `pm2 kill` / `delete` / `stop`; no `jlist` while the daemon is absent (it would start an empty one); unreadable jlist / failed save = nothing done; on restore, unreadable jlist means hands off, stopped instances restart by `pm_id`, services matched by namespace/name + count.
- Gates: all four in `config/procguard.toml [mode]` (master switch / date / observation days / dev-harness stopped), else only "would handle" is recorded; check `events.jsonl` for misjudgements before widening scope.
- Changing config / thresholds: update `docs/design/procguard.md`; new machine = `[pm2swap.host.<id>]` + `services.toml`.
