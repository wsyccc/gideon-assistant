# External-disk location: friday's main disk holds software only

friday's main disk is for software; test files and temporary files all go to the Thunderbolt 5 external disk. Reason: heavy temporary-file writes grow
fseventsd (the file-change logger) to many GB and push the local model server (omlx-server) out of memory. Code `src/gideon/dev/scratch.py`, tests `tests/test_scratch.py`.

## Location and derivation (configured in one place only, `config/machines.toml`)

`scratch_root = "/Volumes/Models/gideon"` (friday). Unregistered machines (mac / server / rusty) behave as before. Derived from it:

| Use | Place |
| --- | --- |
| new dispatch worktree | `<root>/worktrees/<id>` (`dispatch.worktree_dir`; old worktrees still on the main disk keep being used and disappear at wrap-up, running ones are not interrupted) |
| dispatch session and children | `relay.child_env` injects `TMPDIR=<root>/tmp`, `PIP_CACHE_DIR` / `UV_CACHE_DIR` / `npm_config_cache` / `XDG_CACHE_HOME` (`<root>/cache/*`), `GIDEON_SCRATCH_ROOT` |
| pytest | the repo root `conftest.py` creates `<root>/tmp/gideon-run-<pid>-<time>` per process; `TMPDIR` / `tempfile` / pytest basetemp / one-off PG all live inside, **removed whole at the end (success / failure / interrupt)**; SIGKILLed ones are swept at next start (dirs of dead pids, first stopping database processes inside confirmed to be postgres) |
| mutate / replay artifacts | `<root>/artifacts/<name>` (`scratch.artifact_dir`) |

Other machines also give pytest a dedicated dir (under the system temp dir): test temp dirs not cleaned by the tests themselves go away with the session.

## Gate: no dispatch when the disk is unusable, ⛔ no falling back to the main disk

`scratch.probe`: mount point (`/Volumes/<name>` on a different device from `/Volumes`; a same-named empty dir on the main disk doesn't count) → in a subprocess create a subdir, write + fsync + read back + delete, **with a hard timeout**.
Results `unmounted` / `hung` (timeout: no system permission / volume stalled) / `denied` / `unwritable` / `readback`.
`gate` runs in `Dispatcher._preflight` and `tick` (before pulling the queue): unusable → that round is DEFERRED (not parked, not counted as failure), event `deferred_scratch`,
**each fault kind pushed once** (kind recorded in state `dispatch/scratch-alert.json`, cleared on recovery; a failed push isn't recorded and is retried next tick). On friday with the disk unusable pytest raises `UsageError` and runs nothing (⛔ never writes the main disk).
`bin/gideon-dev scratch status` probes by hand. A stalled volume is why the probe has a timeout: `stat` can succeed while every `open` hangs.

## Why a PG test round wrote nearly 5G (reduced)

`pgdb` does `CREATE DATABASE` per test (template copy): about 8.8MB / 300 files each, several hundred ≈ 5GB, none deleted; default 16MB WAL segments took another 100MB or so.
Change: `pgdb` does `DROP DATABASE … WITH (FORCE)` after each test (steady state ~48MB); `initdb --wal-segsize=1` + `wal_level=minimal` / `max_wal_size=24MB`. pre-push runs in parallel with `-n`, one cluster per worker, each in its own dir.
The number of file events (create + delete per database) is unchanged, just on the external disk; `.fseventsd` is per volume, so if fseventsd still grows there, turn event logging off on a dedicated test volume (`.fseventsd/no_log` is a whole-volume switch, ⛔ not for the whole `/Volumes/Models`).

## Leak check

`Dispatcher._audited` takes a snapshot before and after each item (`scratch.snapshot`): names with Gideon prefixes (`gpg*` / `pytest-of-*` / `gideon-*` / `autockin_test_*`…) in the system temp dir,
and names at the top of `~/.local/state/gideon` and under `worktrees/`; new ones (`scratch.leaks`, known state-dir top names excluded) → event `scratch_leak` (item id + path) + one push; ⛔ verification result unchanged. Only on machines with a registered location.
`bin/gideon-dev scratch audit` shows the current state, `scratch sweep [--apply]` clears historical Gideon temp dirs on the main disk (empty test dirs / `gpg*` with dead database processes / `pytest-of-*` when no pytest is running / `gideon-mutate-*`; in-use temporary databases and others' dirs untouched).

## State directory: what moves

| Directory | Move? | Reason |
| --- | --- | --- |
| `worktrees/` | new items on the external disk, old ones cleared by diskclean after wrap-up | dispatch output |
| `ego-klasso/` | no | resident browser login profile (a launchd service, not temporary); moving = stop service + edit plist, and a dropped disk loses the login; doesn't grow |
| `agents/claude-home` | no | Claude config / session records of dispatch sessions, bound to accounts and hooks; diskclean prunes |
| `dispatch/` `relay/` `state/` `findings/` `logship/` etc. | no | Gideon state (small; the dispatcher must read it to decide to stop when the disk is gone) |
| `pytest-of-*` / `gpg*` / empty test dirs in the system temp dir | delete (`scratch sweep`), not move | purely temporary; an in-use temporary database is left while its process is alive |

dev-harness's own scratch areas belong to dev-harness, ⛔ not touched here.
