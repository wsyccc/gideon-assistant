# hosts.pkg_upgrade: holding unclear results

> Main page `docs/design/host-upgrade.md`; code `_check_held` / `_arm` / `_finished` / `_settle` / `release_held` in
> `src/gideon/connectors/hostupgrade.py`; tests: the "unclear-result hold" section of `tests/test_hostupgrade.py`.

## Why

The executor only prevents replay per request_id. "Never rerun an unclear result" used to live only in verify's `next`, so a new request_id
could rerun a half-finished upgrade (version still below target, or version reached but cleanup failed) without anyone checking. It is now a
code gate, with the same rule as swscan's `held` (`docs/design/swscan-global.md`).

## Rules

- Record: `$GIDEON_STATE_DIR/hostupgrade/held.json` on the server (default `~/.local/state/gideon/`), key `host|pkg`, value
  `{baseline, to, request_id, at, via, inflight}` (all strings, `HELD_FIELDS`; wrong types = unreadable). Read-modify-write happens under the
  `held.lock` flock (`_held_txn`); writes = temp file + fsync + atomic replace + fsync of the directory.
- **Persist before acting** (`_arm`, empty baseline, `inflight=y`, `to` = target version): before rusty `apply` / server `sudo apt-get`; on rusty,
  dependencies upgraded / installed along are held too (`via` = target package). If the write fails, nothing is done (failed). If it is then
  confirmed nothing was done (ssh never connected, the node's fresh read changed the plan, sudo refused outright, dpkg lock unavailable with
  nothing changed) = removed, still failed. For apt, "sudo refused outright" requires empty stdout (apt-get prints `Reading package lists...`
  immediately; with output, a sudo message on stderr may come from an already-running maintainer script -> leave it held for readback).
- **Command finished** (`_finished`): brew apply did not time out / apt rc != 124 -> drop `inflight` (later version changes are not from it).
- **verify settles** (`_settle`, only for action = upgraded / timeout): readback confirmed -> remove (target + deps); not confirmed (timeout,
  readback short, rc != 0, crossed an unapproved major, apt touched other packages) -> target baseline = this readback; everything else
  (dependencies, new deps, unplanned apt `extra`) is held with an empty baseline (not read); brew timeout / apt killed by `run_cmd` timeout
  (124: sudo was killed, apt may still be running) record `inflight=y`. If the handler raises after acting, the process is killed, or verify's
  readback raises -> the record stays as is.
- **Check on the next call** (`_check_held`, before plan / dpkg, since rusty's plan runs `brew update`): read the installed version (outside the
  lock), then decide under the lock: empty baseline -> adopt it as baseline (never treat the change caused by that upgrade as human-handled);
  = baseline -> block; != baseline but `inflight` -> **attributed to that upgrade** (it finished in the background or apt installed a candidate
  refreshed after simulation, so the version may be neither baseline nor `to`): record the new baseline, drop `inflight`, still block;
  != baseline and not running = a human handled it, release and proceed (usually already). Block = failed "needs a human (last result
  unclear)" with that request_id, time and check commands.
- **Dependencies**: after rusty's plan and before acting, if a dependency to be upgraded / installed along is held -> failed "needs a human"
  (`_check_deps_held`); a dependency is released only by its own call under the rules above.
- When in doubt, don't act: held record unreadable / malformed, installed version unreadable (ssh down), update write fails -> failed (never
  slip through as unknown).
- "Already at target" is blocked too: after rc != 0 / timeout the version may have been written; already would report a half-done upgrade as
  complete and the session would send the handoff receipt.
- Per package: a held rusty gh does not affect other rusty packages (unless they'd pull it along), nor the server's gh.
- Not covered: swscan's auto-upgrade on rusty does not read this record (it lives on the server); tracked in the backlog.

- **Whole-host rusty hold** (`_hold_brew_update`): if plan's `brew update` changed installed packages (`update_changed`) or the plan disconnected
  / timed out / errored after connecting (unknown what update touched) -> the handler writes `rusty|@brew-update`; every rusty package is then
  refused by `_check_held` ("needs a human"); there is no "version changed -> auto release"; only the owner releases it with
  `release_held("rusty", "@brew-update")` after checking.

## How a human releases it

- Normally: the owner checks and fixes it (manual upgrade / rollback); once the version changes, the next call releases automatically. If the
  upgrade may still be running in the background (`inflight`), the first observed change is attributed to it and it takes another change to
  release.
- Checked and still want to upgrade with the version unchanged (e.g. rc != 0 was just a cleanup warning): the owner runs on the server (same
  lock; never hand-edit held.json):
  `bin/gideon-python -c 'from gideon.connectors.hostupgrade import release_held as r; print(r("rusty", "gh"))'`
  Sessions must never run this themselves -- that would bypass "never rerun an unclear result".
