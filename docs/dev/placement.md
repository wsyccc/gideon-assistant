# Which machine runs what (placement)

There is one codebase (`https://github.com/wsyccc/gideon-assistant`), cloned on each machine at `~/Personal/Gideon`. **Placement lives in code**: capability `runs_on` (`config/capabilities.toml`, hard-enforced by the executor using the local machine identity) and scheduled-job `host` (`config/services.toml`; `bin/gideon-dev deploy apply` installs only the local entries).

## Principles

1. **Default to server**: always on and lightweight; suits scheduled checks and most read-only / small write operations.
2. **Rusty only gets what must run there**: it hosts the owner's daily work pods and PR-QA; personal tasks must not compete with it.
3. **The MacBook is only for development and on-the-go calls**: it stops when the lid closes and must not host anything the house needs running.
4. **Friday**: coding, tests, pre-push, dispatch (`dispatch-friday.md`); **server = gateway** (Feishu / MCP / notifications / small jobs), keeping its development ability so it can switch back.
5. Code is changed only on MacBook / Friday; other clones only `git pull --ff-only` (enforced by `machinegate.py`: writes / commits in the main worktree on non-dev machines are blocked; dispatch's linked worktrees are unaffected; design doc `docs/design/machine-gate.md`).

## Current state

| Machine | Runs | Blocked on |
| --- | --- | --- |
| server | Resident / scheduled services: network security scan, Wandou / Wukong check-ins (gate + connection monitor), baby health records, Bark push service, HA usage exporter; **all capabilities** | — |
| MacBook | Dev sessions, relay watchdog, session archiving (launchd); can run every capability (for debugging) | — |
| Rusty | **No personal services** (check-ins and health records moved to server on 2026-10-17; old launchd jobs retired: bootout, plists moved to `~/.local/state/launchd-retired/`); work pods and PR-QA; keeps only session archiving, code sync and log shipping (the `-rusty` variants of `sessions-sync` / `repo-autosync` / `logship`) | Check-in project sessions exist only on that machine |
| Friday | Dev + dispatch host (launchd); Qwen; dev-harness (leave alone) | — |

SSH from server to each machine: nas ✅, rusty ✅, Ubuntu4 ✅, HA ✅ (authorized with `~/.ssh/id_ed25519_gideon`; HA's key lives in the Advanced SSH add-on config, see knowledge card `gideon-ha/ssh-addon-authorized-keys`).

## Fleet capability snapshot (check before writing code)

mac / rusty / server each have a `~/Personal/Gideon` clone, but whether `.venv` is complete or `psql`/`adb`/`claude`/`codex`
exist used to be from memory -- `bin/gideon-dev fleet probe` really probes (local checks, plus a real connection to the two
machines with `ssh` aliases) and writes the in-repo snapshot `docs/generated/fleet-capabilities.json`; `bin/gideon-dev fleet show`
only prints. The mac has no fixed address, so probes from server/rusty can't reach it; it fills in after one run on the mac
itself (merged per machine, not overwritten). Details, fields and drift tests: `docs/design/fleet.md`.

**PG runtime on server**: no root, so a user-space PG is built from source into `~/.local/opt/postgresql@16` (reinstall after rebuilding the machine / changing disks, or pre-push goes red); how: knowledge card `knowledge/gideon-dev/pg-dev-clone-must-run-not-skip.md`.

## Runtime machines follow main automatically

The clones on server / friday / Rusty follow main and deploy on a schedule via `repo-autosync-*` (`src/gideon/dev/autosync.py`, logic borrowed from the MacBook's git-autoreset). The pre-push full test suite is the only gate before production: pushing to main means live within 5 minutes.

Pulling new commits only replaces files; **resident processes** such as pm2 services and the dispatch queue don't re-read
disk by themselves (once the server dispatch queue ran stale code for hours until manually drained). After autosync pulls,
a fresh `deploy apply --since <sha before pull>` process computes which files changed and swaps code (`deploy.reload_stale`):
a pm2 service whose script or dependencies changed -> restart that service, read back `online` and a new pid; dispatch queue
dependencies changed -> if busy, only drain (it exits after finishing its current item and the next tick continues with
new code), otherwise nothing to do. Details: `docs/design/dispatch-server.md`.

## No orphan services (`bin/gideon-dev deploy audit`)

Every crontab line, user launchd job, pm2 process and systemd user service on every machine must have an owner: Gideon's are registered in `config/services.toml`; non-Gideon ones (dev harness, vendors, third parties) in `config/inventory.toml`. `deploy audit` inventories the local machine: unmatched items are "orphans", items with a clear owner but code in no repo are "not in repo"; either exits 1. Register new services before starting them.

## Time since last success (`bin/gideon-dev health check`)

Each service in services.toml declares `success` (criterion) and `max_silence`; after each cron / launchd run an automatic `health stamp` follows, and each runtime machine's `service-health-<machine>` alerts once via Bark when overdue. Design doc `docs/design/service-health.md`.

## Staggering

⛔ No hand-written cron minutes, no shell syntax in command, follows only with hour fields (minute *); deploy staggers by id hash (computed over all cron jobs registered on the host, replay with `deploy stagger`), see `docs/design/cron-stagger.md`.

## Coming back after reboot (`deploy.boot_status`)

`deploy check`/`deploy plan` drift detection and every `health check` include a boot-autostart reconciliation: on server,
whether pm2's system-level systemd unit `pm2-<user>` is `enabled` + `active` (something runs `pm2 resurrect` after reboot)
and whether `~/.pm2/dump.pm2` matches the registered services (the code brought back is the current repo code); on mac /
rusty, whether someone is logged in at the console or auto-login is on (user LaunchAgents only start in those
cases; `launchctl print` showing "loaded now" doesn't mean it reloads after reboot). Unreadable (wrong platform, e.g. no
systemctl on macOS) = undecidable, not "fine"; problems push Bark via `svchealth.check_boot`. Details: "boot-autostart
reconciliation" in `docs/design/service-health.md`.

## Retired services (`[[retired]]` in `config/inventory.toml`)

Retiring = **bootout + moving the plist out of LaunchAgents**; ⛔ bootout alone is not enough, ⛔ and don't delete. Lesson: old
check-in jobs on Rusty were only booted out with plists left in `~/Library/LaunchAgents`; at the next console login launchd
reloaded all of them and an old usbwatch grabbed the phone and sent disconnect alerts.

- Register: one `[[retired]]` entry per batch: `id` (batch name, also the directory name), `host` (a specific machine), `labels` (exact labels, no wildcards), `retired_on`.
  A retired label may not also be registered as active (services.toml / `[[owned]]`); validation fails.
- Detect: `deploy audit` finding plists with these labels in local LaunchAgents, or still loaded in launchd -> "retired leftover" with a move command, exit 1;
  `deploy check` counts it as drift.
- Handle: `deploy apply` (also run by autosync on runtime machines) runs `launchctl bootout` on each leftover and moves the plist to
  `~/.local/state/launchd-retired/<batch>/` (if the name exists, a timestamp suffix is added and both are kept), then reads back "not in LaunchAgents, not loaded"; a mismatch is reported with a leading ⚠.
- Rollback: remove the label from `[[retired]]`, move the plist back into LaunchAgents and `launchctl bootstrap`. Logic at the end of `src/gideon/dev/inventory.py`.

## Check-ins (moved to server on 2026-10-17)

The phone uses Wi-Fi ADB (port 5555 kept open). The migration also fixed the gate consuming the schedule too early, added device-level mutual exclusion, and judged post times in the local time zone (server is UTC). Details and rollback: `services/android_checkin/README.md`. Rusty's 5 launchd jobs were retired (see "Retired services").

## Home network security scan

Server only: it checks server's own SSH / firewall / listening ports and reads the router connection table with a read-only key on server. Runtime data (baseline, state, reports, keys) lives in `~/services/home-network-monitor/`, not in the repo. To change thresholds: edit `config.json` in the repo -> test -> `cp` it into the runtime dir on server (back up first).

## MacBook hard gate

Design decision: the mac is only a display device and may be carried away or shut down. `deploy.load_services` rejects any `[[service]]` with `host = "mac"` and no `mac_exempt_reason` (>= 6 chars); the dispatch queue is server-only (`dispatch.server_gate`). The only current exemption is `sessions-sync` (archives the mac's own sessions); `service-health-mac` is retired (inventory `[[retired]]`).

### Version-based code swaps
- **Version-based swaps** (`deploy reload`): version stamp `~/.local/state/gideon/deploy/running/<id>.json` (rev + dependency object hash + pid) != the hash of services.toml `deps` in HEAD (default: the script dir) / no stamp / pid mismatch -> stale; a `mark_inflight` marker -> wait for the next round; the stamp is written only after a restart reads back a new pid; failure pushes service.silent. Uncommitted changes / untracked files under a service's dependency paths (`dispatch.dirty_in_deps`, `--untracked-files=all`; autosync's own `-uno` can't see them) -> neither `reload_outdated` nor `reload_stale` restarts (the latter leaves `<id>.pending`, taken over once committed), ⛔ never stamps by HEAD. After waiting for the dev harness's pm2 lock it re-judges once (`_restart_pm2(recheck=…)`, see `docs/design/pm2-shared-lock.md`).

- Inflight markers: JSON with a pid; a dead pid isn't busy (`deploy.busy`). `bin/gideon-dev deploy restart-idle <service id>` restarts only when idle -- use it before any manual pm2 restart/start. It shares the per-service `restart_lock` with `reload_outdated` / `reload_stale`, re-checking jlist inside the lock (fresh or busy -> no restart; busy `reload_stale` leaves `<id>.pending`, later treated as stale). feishu-bot replays leftover messages at startup (`listener.replay_orphans`).

- Main worktree dirty for >= 30 minutes: `autosync.dirty_watch` notifies Alex once (reset when clean); the service_stale message names this root cause.
