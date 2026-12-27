# Wandou / Wukong automatic check-in (gideon-android)

Weekly: Wukong opens Tuesday 03:00, Wandou Wednesday 20:00 local time; after a random delay the app's poster is posted
to WeChat Moments (phase 1), and when due a screenshot is uploaded back to earn points (phase 2). Supervised by an
agent session (`alex_agent.py`); the MI 6 phone is reached over Wi-Fi ADB (port 5555, persistently enabled on the
phone and restored on reboot).

**Before changing code read** `AGENT.md` (workspace index), `auto_checkin/AGENT.md` (pitfalls + known coordinates) and
`REVIEW_GUIDE.md` (coding rules). Inside supervisor sessions the read gate in `auto_checkin/.claude/hooks/` enforces this.

## Where it runs (moved from Rusty to server)

| Item | Location |
| --- | --- |
| Code | server `~/Personal/Gideon/services/android_checkin/auto_checkin` (read-only; coordinate fixes by the supervisor show up in the git worktree and are taken in by gideon-dev) |
| Runtime data | server `~/services/android-checkin/`: `state/` (schedules, last_share, locks, logs), `shots/`, `run.log`, `alex/claude_env.sh` (token / Bark, mode 600, ⛔ never committed), `state/lock_pin.txt` |
| Scheduling | `config/services.toml`: `android-checkin-gate` (cron every 10 min: phase-1 window + phase-2 schedule), `android-checkin-usbwatch` (every 5 min: connection / power) |
| adb | server `~/opt/platform-tools/adb`; auth key `~/.android/adbkey` (migrated from Rusty, already trusted by the phone) |
| Supervisor model | the flow runs deterministically first; only on failure is the supervisor called through `gideon.agents.runner` (Qwen -> Codex -> Claude, Gideon handles account failover). This is the registered "runtime depends on dev harness" exception |

## Differences from the old version

- Post times no longer rely on launchd weekday / hour (server runs in UTC): cron runs `autocheckin phase1-tick` every
  10 minutes, which checks `phase1_start` in `apps/*.json` in the local timezone and starts each window only once.
- gate confirms the phone is online before claiming an upload schedule (offline keeps the schedule for the next tick);
  once alex has started it never auto-retries (avoids double upload); the exit code is recorded in
  `state/<app>_phase2_last_rc`.
- Device-level mutex: phase 1 / phase 2 both take `state/device.lock` first (flock, wait up to 2 hours).
- The Bark address and key come only from the runtime env; nothing is built into the code.
- Phone actions pass the code gate and the incoming-call gate (the second SIM receives only, never sends): if a command is not on the allowlist, or the foreground is unreadable / the phone or SMS screen / the notification shade, the step raises and does not tap. See `docs/design/phone-guard.md`.

## Rolling back to Rusty

1. server: before `bin/gideon-dev deploy apply`, move the host of the two cron entries in `config/services.toml` away
   (or delete the two lines in the gideon crontab block), and confirm no alex process is running.
2. Copy the newer `*_last_share.txt` and `*_phase2_due.txt` from server `~/services/android-checkin/state/` back to the
   old host's `auto_checkin/state/`.
3. In the repo, first remove these 5 labels from the `[[retired]]` migration entry in `config/inventory.toml`
   (otherwise the old host's `deploy apply` retires them again) and register ownership in `config/services.toml`;
   then on the old host move the plists from the retired-launchd directory back to `~/Library/LaunchAgents/` and
   `launchctl bootstrap gui/501 ~/Library/LaunchAgents/<label>.plist` (the adb server label first, then the 4
   check-in labels).
4. Only one side may run at any time.

Tests: `cd auto_checkin && ../../../bin/gideon-python -m unittest discover -s tests` (the full Gideon test run includes them).
