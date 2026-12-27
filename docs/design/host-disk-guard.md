# friday external drive: auto-remount and alert

friday's `/Volumes/Models` (Thunderbolt 5 external drive, identified by volume UUID) holds the local models (omlx / strata) and dispatch worktrees and test temp files
(`scratch.md`). When it drops, local models can't start and dispatch stops.
Code `services/disk_guard/guard.py`, tests `services/disk_guard/test_guard.py`; neighbour: `src/gideon/dev/scratch.py` (dispatch gate).

## Flow (LangGraph `DiskGuard`, launchd every 2 minutes)

1. `load` reads `~/.local/state/gideon/hostdisk/state.json` (consecutive failed ticks / fault kind / start / alerted kinds / pending notice).
2. `observe` asks `diskutil info -plist <UUID>` **by volume UUID** (⛔ not by name): `mounted` (at the registered mount point and writable) / `unmounted` / `readonly` /
   `elsewhere` (mounted on another path, often `Models 1`) / `wrong_disk` (ours not mounted and another volume sits on the mount point: `stat` shows a different device than `/Volumes`; an empty directory left on the main disk doesn't count) / `absent` (not seen by the system) /
   `unknown` (diskutil timeout / unreadable output).
3. `mount` (the only write node): only `unmounted` gets **one** `diskutil mount <UUID>`, no retry; after ≥5 consecutive failed ticks, try only every 5th (don't keep poking a possibly stuck diskarbitrationd); it still mounts once the drive is plugged back.
4. `verify` re-identifies the drive and does a `scratch.probe` read/write read-back (mount point, mkdir, write + fsync + read back + delete, hard timeout). Result `ok` or `mount_failed / hung / denied / unwritable / readback / …`.
5. `settle`: good → reset (if an alert was confirmed delivered, or pushed with unknown result, prepare a "recovered" notice; an already prepared one is kept, not rebuilt each tick); bad → count, and after `alert_after` (2) ticks with no alert for this fault → prepare an alert (body has the start time so a second identical fault isn't swallowed by the 24h content dedup); **persist pending before pushing**.
6. `notify` (the only push node) pushes through the executor `notify.owner_push` (category `host.overheat`, the existing machine-level DM category, to Alex): record `tried`, then push; `request_id = hostdisk-<kind>-<start>-<attempt>`. Success (including unknown) clears pending and records alerted; a **failed** push (the executor records that id as failed, the same id only returns the old receipt) → attempt + 1, new id next tick; a raised exception = unknown: ⛔ no new id (it may have arrived), same id next tick, `tried` stays (a "recovered" is still sent later since Alex may have got the alert).
   Bookkeeping is per outage: good → bad starts a new one (clears old alert records and unsent recovery notices); one outage alerts each fault kind once (flapping between two doesn't spam).

<!-- flowgraph:host-disk-guard -->
```mermaid
graph TD
    START --> load
    load --> observe
    mount --> verify
    notify --> END
    observe -.->|blocked| settle
    observe -.->|present| verify
    observe -.->|remount| mount
    settle -.->|quiet| END
    settle -.->|send| notify
    verify --> settle
```

No checkpoint: a tick takes seconds and cross-tick state is only `state.json`; a process dying at any node is re-judged from `load` next tick (`mount` is idempotent; the notice keeps its request_id).

## Red lines and limits

- ⛔ **Only `diskutil info` and `diskutil mount <configured UUID>`**: `check_argv` hard-blocks format / erase / repair / verifyVolume / unmount / eject / other volumes / non-diskutil, for both the real and injected fake runner; tests lock each verb.
- Wrong disk / mounted elsewhere / read-only / unplugged / diskutil stuck: **don't touch the disk**, only alert (text says what you need to do); ⛔ no eject drills on the real drive (tests use fake diskutil plists).
- diskutil can hang (diskarbitrationd in uninterruptible state): every call has a hard timeout (info 15s / mount 40s), no waiting on an unkillable one, launchd starts the next tick as usual; hung = `unknown`.
- One flock per tick (`tick_lock`): a manual run overlapping launchd skips (`busy`); in-process mount-point `stat` and `scratch.probe` run under `call_with_timeout` (metadata queries on a stalled volume hang too), timeout = `unknown` / `hung`; an unkillable diskutil has its pid recorded (`diskutil-hung.pid`, `ps` confirms it is still diskutil against pid reuse) and no new one is stacked; `--dry-run` doesn't write it.
- Accepted: `verify` identifies by UUID then reads/writes by path; only if the drive drops in between (milliseconds) and another takes the mount point would it probe the wrong volume and report ok; the next tick sees `wrong_disk`. Not worth a lock.
- Alert ≠ guard failure: with a bad drive the process exits 0 (`success = exit0`) so service health doesn't report it twice; service-health only speaks if the guard itself stops running for `max_silence`.

## Relation to dispatch and the dev harness

- **Dispatch stops while the drive is gone, same criterion**: the guard's read-back is the `scratch.probe` used by dispatch gate `scratch.gate` (locked by `test_dispatch_gate_and_guard_use_the_same_probe`). The gate judges `unmounted` itself, stops dispatching and resumes on the next good tick; the guard doesn't touch the dispatcher. The gate's own "dispatch stopped" alert (once per fault) is separate from "auto-remount failed".
- Dev harness: its coldstore is off for this drive on friday, and its remount retry covers only its own image, not `/Volumes/Models`. So **nobody else mounts this drive**; this guard takes over "remount friday's drive + alert".
- Configuration in one place: volume UUID / thresholds in `services/disk_guard/config.json`; mount point derived from friday `scratch_root` in `config/machines.toml` (`/Volumes/Models/gideon`).

## Off-the-shelf evaluation

Candidates: macOS boot-time automount (mounts a present drive at boot; no remount after a runtime drop, no alert), `autofs` / `/etc/fstab` (APFS external needs vifs + system file edits, larger risk, no alert), the dev harness `lib/coldstore.py` (complete criteria but harness-owned, off on friday, uses its config and DM channel), launchd `StartOnMount` (fires only on mount, misses drops).
Maintenance: macOS built-ins are stable but don't cover "drop → remount → alert". License: own / system only. Security: two whitelisted diskutil actions, no sudo, no egress (notices go through the executor).
Decision: own — a tiny LangGraph graph with coldstore's state split (identify by UUID; can't mount / read-only / wrong disk said separately), read-back reuses `scratch.probe` so dispatch agrees.

## Source of truth and periodic checks

Truth = `diskutil info -plist <UUID>` and the live `scratch.probe` read/write each tick; the volume UUID is only in `config.json` (new drive = change it and friday `scratch_root`). Monthly glance at `hostdisk/guard.log`; repeated remounts → check cable / power.

## Deriving facts that change

No stored "drive is fine": identified and probed each tick. Mount point = `/Volumes/<name>` of friday `scratch_root`; thresholds in `config.json`.

## Agent fallback

No model. Can't judge (timeout / unreadable output) = `unknown`, counted and alerted as "diskutil can't tell", ⛔ no guessing; if the guard can't read the registry / identify the host → exit code 2, service-health reminds.

## Change / failure handling

Changes: new / renamed drive (UUID in `config.json`, `scratch_root`), macOS changing `diskutil` plist keys (`parse_info` treats missing keys as read-only / unmounted, unknown output → `unknown`), removable-volume permission reset (shows as `hung` / `denied`, the text says how to grant it).
Failure: won't mount → the DM has the UUID and the `diskutil info` command for friday; cable / power / reboot is Alex's call; the guard never formats / repairs / ejects and doesn't touch `~/.cache/devharness-scratchvol`. On recovery it says so and dispatch resumes.
