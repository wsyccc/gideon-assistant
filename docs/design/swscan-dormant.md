# swscan part 10: wrap-up once the dev harness is dormant

> Split from swscan.md (page limit). Code `devharnesscut.dormant_reason`, `swscan_company.py`, `swscan_handoff.py`, `swscan_global.py`; locked by `tests/test_swscan_dormant.py`; node / pm2 steps: swscan-global.md.

- **Dormant** (any): rehearsal switch / `[handoff] retire_after` passed / `swscan.toml [devharness] dormant = true` / the harness's own `deploy/dormancy.json` with `dormant: true` (paths in `[devharness] marker_files`, pulled to each machine by brain-sync; unreadable = awake). ⛔ Not judged by "the handoff entry file is missing" (mac / friday never had it). Tests pin `GIDEON_DEV_HARNESS_DORMANT=on|off`.
- **Handoff**: dormant = the whole section is skipped: no `upgrade-handoff`, no "entry broken" push, no `handoff.json` (a dormant peer only answers `verdict: dormant` rc 0); the summary says "skipped (reason)".
- **node / pm2**: after dormancy no `handoff`; normal rules (same major automatic, major pushed to Alex), steps in `[[global.tool]]`, see the after-dormancy section of swscan-global.md.
- Reversible: results skipped at handoff aren't marked handed over (`global_seen_handoff` unchanged), so they can still be delivered when the harness wakes (remote `recent` keeps 7 days; older ones are lost, known). While dormant, if a machine's scan fails, company high-severity entries in the reused old result are dropped too (not written back).
- **Company repos and services** (not monitored): after dormancy, Python environments and software owned by `dev-harness` / the team repo aren't scanned or reported (`swscan.drop_company`, at both `scan()` and the server summary); shared software (system / personal / Gideon) and host security patrol continue. The harness entries in `config/inventory.toml` are only classification, with no "stopped / down" alerts; remove them once it has fully stopped.
- Rehearsal switch `GIDEON_SIM_DEV_HARNESS_GONE` doesn't unlock upgrades (`real=True`); hardening of the pm2 upgrade script (XDG_RUNTIME_DIR / jlist failure / first probe before_effect) is done, a few review leftovers are filed.

## Off-the-shelf evaluation
Candidates: the harness's dormancy marker `deploy/dormancy.json` (committed, synced by brain-sync), nvm's upgrade, `npm install -g`, systemd / `pm2 update`. Maintenance: all maintained. License: nvm / npm / pm2 open source (MIT / Artistic-2.0 / AGPL-3.0, only run as external commands); the marker is our own. Security: the marker is read only; upgrade commands come from official sources, steps fixed in `swscan.toml`, no user input.
Decision: use them — the existing marker as criterion, each tool's own command for upgrades, only a thin layer (switches, lock, rollback) here.

## Agent fallback
No LLM (criterion + fixed upgrade steps).

## Deriving facts that change
Dormancy is read from the marker / `[devharness] dormant`, no hard-coded date; target versions are queried each round (`npm view`).

## Change / failure handling
Marker path changes: edit `swscan.toml [devharness] marker_files` (unreadable = awake, so node / pm2 aren't taken by mistake). node / pm2 upgrade fails: read-back mismatch rolls back first, failed rollback = unknown and pushed to Alex, ⛔ no rerun. Company owner list changes: edit `swscan_company.COMPANY_OWNERS`.

## Source of truth and periodic checks
Dormancy truth = `deploy/dormancy.json` committed in the harness repo (paths in `swscan.toml [devharness] marker_files`); latest node / pm2 = `npm view`. The "dev-harness handoff: skipped (reason)" line of the daily fleet summary shows which rule applies now.
