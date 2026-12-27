# swscan stage 8: clone auto-follows main + scanner self-alerts + brew auto-upgrade

## What it does
- Motivation: a host without autosync kept a stale clone, so every daily run failed (`rc=2 unrecognized arguments: --global`) with only a fleet.log line, and its brew packages were never scanned. Also, a push rid derived only from keys was rejected by notify once the body changed.
- `autopull = true` (rusty): before scanning, run `swscan_fleet.SYNC_SH` over ssh -- `git merge --ff-only origin/main` only on main with a clean tracked tree; `ensure` when dependency files changed or `gideon-venv check` fails. Dirty / not on main / cannot ff / local commits ahead / broken venv are only reported, never reset. Result goes into fleet.json per-host `sync` and the summary's "clone sync" line. A real-config test requires autopull on every non-optional ssh clone host.
- `health_alerts`: a non-optional host failing `FAIL_DAYS` (2) consecutive UTC days (a gap restarts the count) -> one `swscan.risk` push (reset on recovery); an autopull host whose clone is not caught up -> pushed on the first round (once per stuck state). Undelivered pushes are not recorded. State in fleet.json `health`.
- Concurrency: `fleet.lock` (a second concurrent round errors out), remote `global.lock` (a second process only scans, writes nothing); global push rids include the time (a notice that disappears and reappears is pushed again). At-least-once delivery: remote global.json `recent` keeps 7 days of action results (unique rid each), returned every round; fleet dedupes by rid (fleet.json `global_seen` for push, `global_seen_handoff` for handoff; a crashed handoff only re-sends that batch to the handoff, no duplicate push) before pushing / handing off to dev-harness. Health alert rids include the time (a same-day retry after a failure is not a replay).
- `global_apply = true` (rusty): the remote runs `swscan --json --global --global-apply` (acts on minor versions, no pip `--fix`), timeout 3600s; if this round's sync failed (dirty / behind / broken venv) the code is unverified, so it scans without `--global-apply`.
- brew packages (`swscan_brew.py`, config `[brew]`): same major -> auto `brew upgrade` + readback; cross-major asks once; deps that would cross a major / are pinned block the upgrade; `[[brew.busy]]` (docker/colima/lima... with a running VM, tmux with a running process, `pgrep -lx tmux`) are not upgraded, pushed once as "in use", retried next run. The summary lists each host's brew packages (Cellar) and pending items.
- dev-harness dedupe: Gideon acts on server / rusty; after readback `swscan_handoff` also calls `upgrade-handoff notify --source gideon` for global results (global software + brew, incl. deps brew pulled along; brew with `--ecosystem brew`, no `--env`) so dev-harness can close its loop; it never calls brain-backlog resolve.

## brew auto-upgrade details (`swscan_brew.py`)
`run_global` merges `plan_brew` items (`eco=brew`) into the same plan / asked / tried. brew is called by absolute path (no /opt/homebrew/bin on non-interactive ssh) with `HOMEBREW_NO_AUTO_UPDATE` / `HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK` (do not upgrade dependents).
- Levels use all numeric fields (`78.3`->`78.3_1` revisions and `2026-10-20` date versions within the same major = auto); a "new" version not newer than installed (openssl@3 3.6.4 vs 3.5.9) is ignored. Ordering: pre-releases (-rc / alpha / beta / pre) sort before the same final, alpha < beta < pre < rc, then the revision (1.2-rc1_1 < 1.2-rc1_2); letter suffixes are finals (3.5 < 3.5a < 3.5b).
- In-use gate `[[brew.busy]]`: rc=1 = confirmed idle; rc=0 with output = in use; any other rc (127 / timeout) = cannot confirm, treated as in use. In use = not upgraded, not recorded as tried, retried next run. Re-checked right before acting (colima / tmux may have started since planning), together with the package's outdated deps (upgrade would drag them along; already-latest deps are untouched and do not block).
- Dependency gate (iterated to a fixed point): if `brew deps X` (new formula, incl. new deps) union `brew deps --installed X` contains anything not auto-upgradable (cross-major / pinned / never_auto / in use) -> X is report-only.
- `brew update` / `outdated` unreadable = an error item, pushed once per error. `brew outdated` decodes only the first JSON object (stderr Warnings are appended).
- `started` is written to global.json before upgrading; if an outer timeout kills the run, next run reports unknown once and never re-runs (a leftover `started` whose package left the pending list is also reported once for a human readback). `global.lock` file lock: a second process only scans and does not even write the state file.
- Push body <= 1500 chars (where Bark truncates): pending notices are paged by count + length (what does not fit is not marked notified and goes next round); overflowing results say "N more in fleet.log"; every retry push gets a new rid.
- A package tried without success (failed / unknown / started) and the deps that upgrade may have touched: neither they nor their dependents auto-upgrade again (upgrade would retry them by proxy). Possibly-touched deps are persisted to global.json `tainted` (pkg -> installed version) together with `started` and cleared only on success; after a failure / interruption they stay blocked even if the target leaves the plan, until their installed version changes (human action). If that upgrade itself moved a dep's version, the next round re-baselines at that version (not human action, not relying on readback; `taint_by` / `rebase` record which upgrade).
- Software registered in `[[global.tool]]` (gh etc.) is not auto-upgraded via brew; global rules apply. `node` / `node@N` / `pm2` are `handoff` (dev-harness upgrades them; no question to the owner, no command).
- "Notify once" is recorded by fleet after a successful push (see swscan-global); the remote records nothing. The acting step (snapshot -> upgrade -> readback, formula version check) is in `swscan-brew-apply.md`.

## Off-the-shelf evaluation
Candidates: Homebrew `brew autoupdate` (community tap, MIT; a launchd job running `brew upgrade` for everything -- no major/minor split, no readback, no check for majors pulled in via deps), `brew upgrade --greedy` (same, no levels), Renovate / Dependabot (repo dependencies only). Maintenance: Homebrew is actively maintained; licenses BSD-2 / MIT; security: talks only to official Homebrew sources, no open ports, no credentials. Conclusion: build a thin layer over brew's own `outdated --json=v2` / `deps` / `upgrade` / `list --versions`, adding "same major only + dependency gate + in-use gate + readback + ask once + dev-harness handoff"; clone sync shares this repo's `autosync.py` ff criteria (ff only on clean main), no extra launchd job.

## Source of truth
New brew versions = `brew outdated --json=v2` after `brew update`; installed versions = `brew list --versions`; clone caught up = remote `git rev-list --count HEAD..origin/main`. One `swscan-fleet` round daily on the server at 04:17.

## Derived facts
Target versions are not hardcoded (outdated's `current_version`); major = first numeric field; brew path = first existing entry in `[brew] bin`; commits behind computed each round.

## Agent fallback
No LLM here; all decisions are code.

## What may change / failure handling
- New fleet clone host: set `autopull = true` in `[[fleet]]` (enforced by the real-config test); add `global_apply` to let it act.
- brew upgrade failure / readback mismatch: recorded as failed / unknown and pushed once; the same from->to is not auto-retried; a human runs `brew upgrade` after checking.
- A package whose upgrade would interrupt something in use: add it to `[[brew.busy]]` (rc=1 = idle, rc=0 with output / other rc = in use); never auto-upgrade: `never_auto`.
- Stuck clone (dirty / diverged): the push includes `ssh <host> 'cd <repo> && git status'`; after a human fixes it, the next round catches up and resets.

## After dev-harness goes dormant
brew `node` / `node@N` / `pm2` in `plan_brew`: while dev-harness is awake = `handoff`; once dormant (`devharnesscut.is_dormant(cfg, real=True)`, the rehearsal switch does not count) = `report` (reported, not auto-upgraded: a brew node switch touches the node under the pm2 daemon; auto-upgrade only goes through `[[global.tool]]`, see swscan-global.md).
