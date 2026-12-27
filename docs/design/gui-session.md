# Self-healing graphical sessions on friday / rusty + keeping Spotlight off

> Takes over dev-harness `gui-selfheal` (retired 12-31). When one of the two unattended Macs drops to the login window, auto-login only applies at boot and it never logs back in:
> friday's dedicated browser, dispatch and local models all stop (outages over 12 hours happened). The only password-free recovery = reboot and let auto-login take over.
> Spotlight re-enabled by system updates eats disk and memory (an index reached 47G on rusty); the same chain turns it off again.
> Code: criteria `src/gideon/hostguard/guisession.py` · graph `guisession_flow.py` · target script `node/gui_session.py` · numbers `config/gui_session.toml`.
> Root entry evaluation, not acting at the same time as dev-harness / handover, and drill steps: `gui-session-root.md`.

## How it runs

The controller is on **server** (cron every 12 minutes, the interval must be below `LOST_GAP_S`; `gui-session` in `config/services.toml`): when a target loses its session
its own LaunchAgents are gone too, it cannot repair itself.
It runs the target script over SSH; a reboot does not interrupt the controller.

| Command (`bin/gideon-python services/gui_session/run.py …`) | What it does |
| --- | --- |
| `tick` (default; only on the `controller` machine) | one beat: both hosts once |
| `status` | read-only: current state, who is in charge, what would block if it dropped now |
| `rehearse [--machine]` | only has the target's root entry run `--dry-run` (no reboot), verifying the call chain and the grant |

## Graph `gui-watch` (per beat, per host)

<!-- flowgraph:gui-watch -->
```mermaid
graph TD
    START --> probe
    probe -.-> session
    probe -.-> spotlight
    session --> END
    spotlight --> session
```

`spotlight`: if any of the three fixed volumes (`/`, Data, Preboot) is on → root entry `spotlight-off` → **read `mdutil -sa` again itself** (⛔ the return code is not trusted); turning it off posts one message to the ops thread,
failing to turns into one DM that day. Other volumes being on only alerts (the root entry can't turn them off). It also checks the root entry still works (say so at once if revoked, not when it is needed).

## Graph `gui-selfheal` (one loss = one durable thread)

Checkpoints live in the NAS PG (`adapters/graphpg`), thread_id = `gui-selfheal:<host>-<start time>`; the `watch` node interrupts to await the next beat's observation.

<!-- flowgraph:gui-selfheal -->
```mermaid
graph TD
    START --> judge
    alert -.-> close
    alert -.->|wait| watch
    close --> END
    confirm -.-> reboot
    confirm -.->|wait| watch
    heal --> watch
    judge -.-> alert
    judge -.-> close
    judge -.-> confirm
    judge -.-> verify
    judge -.->|wait| watch
    reboot -.-> alert
    reboot -.->|wait| watch
    report -.-> close
    report -.->|wait| watch
    verify -.-> alert
    verify -.-> close
    verify -.-> heal
    verify -.-> report
    verify -.->|wait| watch
    watch --> judge
```

- **Judging "lost"**: all three pieces of evidence say none — `/dev/console` owned by root, `launchctl print gui/<uid>` says no such domain (rc 112 / 125), no loginwindow for that user.
  Any one saying yes = present; unreadable = can't tell (⛔ no action; said once a day after a full hour of not being able to tell). Proceeds only after `lost_min_s` (10 min) continuously
  (two "lost" observations more than `LOST_GAP_S`, 15 min, apart are not continuous, count restarts); back in the meantime → close quietly.
- **⛔ Cases without action** (`guisession.blocker`, in order): dev-harness's state file unreadable / it is still running · switch off (`armed` / the off-switch file) · boot time unreadable ·
  screen sharing connected · can't read whether someone is using it · keyboard / mouse or ssh terminal activity within `in_use_idle_s` (15 min) · auto-login not enabled · root entry unusable. Those needing Alex get one DM.
- **Busy**: `git push` / full test run / `brew upgrade` running → wait; proceed after `busy_wait_max_s` (1 h) **continuously** busy (reset when idle in between / blocked by something else); can't tell = no action.
- **Re-check** (`confirm` + the target `reboot` op + the root script, three layers): re-read live before acting (the most volatile things on the target read last, then call immediately); someone connected / session back / dev-harness running again / newly busy → don't.
  Remaining gap: during the root script's own 20 s debounce only session presence is re-checked, so someone connecting then but not yet logged in would still be cut off.
  A re-check older than 60 s (process paused midway) is void; the next beat judges from scratch.
- **Reboot**: persist a claim (fsync) before calling; if the process dies midway the continuation only reads back, ⛔ never sends twice. Connection cut by shutdown = outcome unknown = treat as requested; only a certain failure to connect counts as not sent.
  Root refusing by cooldown / count limit → give up this episode; temporary refusal (just booted, not down long enough) → retry next beat, ask a human after `transient_alert_after` in a row.
- **Read-back**: a reboot is judged by **the target's boot time changing** (never subtracting the two machines' clocks) → session present → friday's dedicated browser (CDP 9333) answers and the pm2 processes last seen online before the loss are back;
  missing ones are started once (`launchctl kickstart` this user's login item, no root, no `-k`; record before starting, undo only if certainly nothing was done, max 3 tries) → report to the ops thread.
  Switch off / dev-harness took over again → this step only looks. The pm2 list is read passively from `~/.pm2/pids` (⛔ no pm2 commands: right after the daemon exits they start a new one).
  Still at the login window after `boot_wait_s` (20 min), or boot time unchanged after `no_reboot_s` → DM and give up this episode, ⛔ no further reboot (an unsent DM is retried next beat).
  Unreachable / boot time unreadable / session undeterminable only alerts and keeps waiting: once fine it reads back as usual.

## Existing options evaluated

- Candidates: (1) built into macOS (auto-login + `pmset autorestart`): covers boot / power loss only, never logs in again from the login window; (2) a `monit`-like watcher: a resident agent with root config on both hosts,
  can't judge graphical sessions or "someone is using it"; (3) automating the login box (VNC script): needs the stored login password, ⛔; (4) dev-harness `gui-selfheal`: retired 12-31, and Gideon ⛔ may not depend on its repo at runtime; (5) our own.
- Maintenance: none of (1)(2)(3) covers "judge lost → re-check → reboot → read back". License / cost: (1)(4) own / bundled, (2) GPL, free.
- Security: (5) adds no grant (reuses the installed narrow entry), stores no password, makes no outbound calls (only the existing notification exit).
- Decision: our own — criteria borrow facts observed by dev-harness, the flow is rewritten on Gideon's graphs / durable threads (⛔ its script structure is not copied).

## Source of truth and periodic checks

- Session / Spotlight / who is using it: read live on the target each beat; numbers only in `config/gui_session.toml` (floors in `guisession.FLOORS`) and the installed root script.
- Local ledger `~/.local/state/gideon/health/guiheal/`: `state.json` (open matters, claim, reminders sent), `history.jsonl`; threads in `bin/gideon-dev graph status`.
- Periodic look: an automatic reboot in the ops thread = that host dropped once, worth checking WindowServer crash reports.

## How changing facts are derived

- The "gui domain does not exist" codes 112 / 125 are observed values; a macOS major upgrade changing them → read as "can't tell" → no reboot (safe failure), visible in `status`.
- Whether dev-harness is running is derived from file times, ⛔ never the hard-coded 12-31 date. User name / uid / HOME are read on the target.

## Agent fallback

No model: the three pieces of evidence, idle time and return codes are deterministic. Anything undeterminable → no action and a DM (can't read usage, checkpoint DB unreachable, unrecognized root reply).

## What may change / what to do on errors

- Checkpoint DB (NAS PG) unreachable: the graph can't advance, one DM that day, the scheduled job records failure. Server down entirely: nobody watches; server's service monitoring finds that separately.
- Target unreachable / state unreadable for a full hour: one DM that day, job records failure. A "indexing turned off" notice not delivered: kept in `outbox`, sent next beat.
- Target doesn't come back after reboot (network / hardware): DM after 20 minutes.
- To pause: commit and push `armed = false`; or `touch ~/.config/devharness/gui-selfheal.off` on that host (the root entry honors it too; reboot, index-off and process starts all stop).
- Changing host / browser instance: edit `config/gui_session.toml`; the root entry is rendered per machine, a new machine needs Alex to install the grant (see the continuation page).
- Not done: preventing WindowServer from being starved (memory overcommit); with FileVault on, auto-login stops working and this feature can only alert.
