# Graphical session self-healing: root entry evaluation, handover with dev-harness, drill (continuation)

> Main page `gui-session.md`.

## Decision: keep using `/usr/local/sbin/devharness-gui`, install nothing, change no grant

Read on both hosts: friday and rusty have it, `sudo -n -l` shows a line `(root) NOPASSWD: /usr/local/sbin/devharness-gui` on each,
and `reboot-if-no-gui --dry-run` returns `REFUSE gui-present` (rc 3), so the call chain works.

| | Keep the existing one | Replace with Gideon's own |
| --- | --- | --- |
| What Alex has to do | nothing | run sudo once on each host |
| Root-side protection | in place: re-collects the three pieces of evidence itself, auto-login / FileVault, uptime ≥30 min, at the login window ≥5 min, 6 h cooldown, ≤2 per 24 h, lock, 20 s debounce; Spotlight fixed three volumes, no arguments | must be rewritten and re-reviewed |
| During handover | cooldown / count ledger shared, no double reboot | two ledgers unaware of each other |
| Cost | the script is rendered by dev-harness and can't be re-rendered after retirement; name and off-switch path still say devharness; contains subcommands Gideon doesn't use | none |

At runtime only the installed root file is needed, not the dev-harness repo. Switch to Gideon's own entry **when anything on the root side must change** (numbers, subcommands, new machines):
Gideon prints the install commands for Alex, who installs them; ⛔ never expands its own privileges.

## Not acting at the same time as dev-harness

The dev-harness one rewrites its state file `state/gui-selfheal-state.json` every beat. Touched within `takeover_after_s` (30 min) = still running, and this side **only watches**:
no reboot, no index-off, no process start, no alert (a broken root entry or unreachable host still alerts).
Only this live fact counts: the drill switch `GIDEON_SIM_DEV_HARNESS_GONE` is **not honored** here (the actions are real). Once it stops (removed from brain-sync / dormant / directory gone) this side takes over, nobody flips a switch.
Both use the same root entry with the same cooldown and count ledger, so no double reboot even in the handover gap.

## Handover to dev-harness (the main session notifies after launch read-back, before 12-28)

Stop:
1. `bin/gui-selfheal tick` in each brain-sync beat (friday, rusty).
2. Spotlight bounce-back in disk-tier (`coldstore.spotlight_selfheal`, friday, rusty).

**Keep** (⛔ don't delete, Gideon needs them): `/usr/local/sbin/devharness-gui`, `/etc/sudoers.d/devharness-gui`, `/var/db/devharness-gui/` on both hosts.
⛔ Don't use `~/.config/devharness/gui-selfheal.off` to stop theirs: the root entry honors it too, and creating it would stop Gideon from rebooting.
The "installed == rendered" cell in `deploy-check gui-session` needs no change before retirement.

No switch needed on the Gideon side: it takes over once their state file is 30 minutes idle. Check: `run.py status` on server says 「Gideon 接管」 (Gideon in charge) for both hosts.

## Live drill (⛔ agree a time with Alex first; don't write "verified" before it is done)

It breaks the graphical session: open windows, the dedicated browser and running dispatch on that host stop. Pick a time when he is home and can use screen sharing as a backstop, confirm no dispatch is running and tell dev-harness.

Prerequisites: `status` says 「Gideon 接管」 (theirs stopped); the host has been up 30 minutes and had no automatic reboot in 6 hours.

1. Alex on friday: Apple menu → Log Out (via screen sharing is fine), then **disconnect screen sharing** and touch nothing.
2. Within about 15–25 minutes (10 minutes lost + 15 minutes unused, checked every 12) the server re-checks and reboots; leave it alone.
3. Pass: the ops thread gets 「friday:图形会话已自动恢复」 (graphical session recovered automatically); `run.py status` on server shows session present and dedicated browser True;
   `history.jsonl` has `lost` → `reboot requested` → `closed rebooted`.
4. Still at the login window after 40 minutes: log in once via screen sharing, read the reason in the DM and `history.jsonl`.
5. Same steps on rusty, at another time.
