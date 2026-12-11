+++
id = "pm2-lock"
title = "pm2 mutation lock shared with dev-harness"
summary = "All pm2 process-table mutations (deploy._restart_pm2) run under flock on $PM2_HOME/dev-harness-mutate.lock; not acquired = skip this tick, treated as busy not failure; lock file unopenable / non-EAGAIN flock error = failure; after waiting, the caller's recheck reruns."
expert = "gideon-dev"
paths = ["src/gideon/dev/pm2lock.py", "tests/test_pm2lock.py"]
design = ["docs/design/pm2-shared-lock.md"]
tests = ["tests/test_pm2lock.py"]
+++
- The protocol comes from dev-harness (file name + flock + who/pid/since/host info); ⛔ never import dev-harness; protocol changes happen on both sides together.
- Gideon mutates pm2 only via `deploy._restart_pm2`; ⛔ new pm2 mutation points must not call `subprocess.run(["pm2", …])` directly.
- Callers treat `deploy.pm2_locked_out` as busy: autosync doesn't push and keeps the pending marker; the dispatch self-heal deploy retries later.
