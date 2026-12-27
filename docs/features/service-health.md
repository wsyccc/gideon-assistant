+++
id = "service-health"
title = "Service time-since-last-success watchdog"
summary = "Each services.toml entry declares a success criterion and max silence; cron / launchd jobs auto-run health stamp after each run; each runner's health check pushes one Bark via the executor when overdue."
expert = "gideon-dev"
paths = ["src/gideon/dev/svchealth.py"]
design = ["docs/design/service-health.md"]
tests = ["tests/test_svchealth.py"]
+++
- Criteria live only in `svchealth.py`: `success` = exit0 / pm2_online / none (none only for manual / external, with success_note); `max_silence` ≥ two periods.
- The stamp: for cron, `cronrun.py` records it in the job's own process; for launchd, `launchd_plist` appends it after the command (`; … health stamp <id> $?`); ⛔ services need no changes and their exit code is unaffected.
- One push per silent period (request_id keyed by silence start, deduped by the executor); Bark not accepted → retry next round, unknown → no re-push; cleared on recovery.
- `health check` returns rc 0 even when overdue (it is monitored too); monitoring starts counting at first sight, so deploy day doesn't explode.
- Boot autostart reconciliation (mirrors dev-harness hostboot): `deploy.boot_status(host)` is wired into `check_boot` and runs every `main_check`
  round — pm2 (server): user-level systemd unit `pm2-<user>` must be enabled+active+linger (who resurrects), `~/.pm2/dump.pm2`
  (written by `pm2 save`) must match the registered services (will the current repo code start after reboot); launchd (mac/rusty/later friday):
  `_launchd_loaded` checks "loaded now", this additionally checks "will it load after reboot" — user LaunchAgents only start when someone is
  logged in at the console or auto-login is on. Missing systemctl / defaults / stat (wrong platform) → unjudgeable, ⛔ neither fine nor a problem.
  Bark only on problems (problem-set hash as request_id, pushed once; again only if changed / reappeared; cleared on recovery); unjudgeable is printed only.
  `deploy check` counts it as drift too; see `docs/dev/placement.md`.
- Temperature alert: `main_check` also reads `hosts` from the local exporter's `/status` (`cpu_temp_c` `gpu_temp_c` for rusty / friday / server);
  any sensor > 100°C for ≥ 15 consecutive minutes → one Bark (request_id includes the start), reset when it drops; unreadable (null / exporter down) = unjudgeable, no push, timer untouched.
  health check runs every 10 minutes, so the push lands after about 15–25 minutes. Thresholds `TEMP_LIMIT_C` / `TEMP_SUSTAIN_SEC`.
  The token comes from the `ai-usage.env` secret-table cache (`AI_USAGE_SECRET_ENV`, same as the exporter); the port comes from .env.
