# hosts.pkg_upgrade, brew side: how plan / apply run on rusty (split from host-upgrade.md)

> Main page `docs/design/host-upgrade.md`; dependency judgment `host-upgrade-deps.md`; feature card `docs/features/host-upgrade.md`.
> Code: `src/gideon/node/brew_upgrade.py` (`plan` / `apply` / `inventory` / `tree_hang`) + `src/gideon/connectors/hostupgrade.py`.

## plan: `brew update` refreshes metadata only

Order: installed version (formula: the in-use keg behind `opt/<pkg>`) -> is another brew running (`Homebrew/brew.rb` / `sandbox_operation.rb`)?
if so, no update and the connector refuses -> installed inventory -> `brew update --quiet` -> inventory again -> full `brew outdated --json=v2
--greedy` -> dependency / bottle / in-use checks.

The connector treats plan's SSH as **side-effecting** (`side_effect=True`): disconnect, timeout or unexpected script error after connecting, or a
`brew update` timeout (`sh` killed only brew's shell; git / update-report may still run; node returns `error`) = unknown whether update changed
anything -> unknown + whole-host hold. Errors the node itself identifies (before update, or after update with an unchanged inventory) return
`plan_error` (never the `error` key) -> failed. After update the target's installed version is read again; if it differs from the first read
(someone switched opt outside the two inventories) -> `plan_error`. Each `brew list` in the inventory is limited to 60 s.

**Problem**: after refreshing metadata, `brew update`'s update-report touches installed packages -- rename migrations
(`migrate_formula_rename`, cask renames), tap migrations (formula -> cask: `brew unlink` + `brew cleanup` + `brew install --cask`; to another
tap: `brew install --overwrite`), and reinstalling pkgconf after a macOS version change. plan would then report "nothing upgraded" while the
machine had actually changed (verified by reading `cmd/update-report.rb` on rusty).

**Fix**:
- Run `brew update` with `HOMEBREW_DISABLE_LOAD_FORMULA=1` (`UPDATE_ENV`): update-report returns after writing the name tables, before any of the
  above. Skipped rename migrations are not lost: Homebrew migrates when that package is really upgraded / installed (`upgrade.rb` / `install.rb`
  call `Migrator`); formulas moved to casks are no longer auto-installed as casks -- unattended runs shouldn't do that anyway; the owner can
  `brew install --cask` by hand.
- Safety net: `inventory` reads before and after update -- `brew list --formula|--cask --versions` + every link in `<prefix>/opt` and
  `<prefix>/var/homebrew/linked` with its target and the target dir's inode (same-version reinstall = new dir). Any difference (incl. update
  failing halfway, or unreadable afterwards) -> `update_changed`, stop judging; the connector returns `action=update_changed` (`touched` =
  changed package names), verify never counts it as success -> unknown, `next` starts with "needs a human". The handler immediately writes a
  **whole-host rusty hold** (`rusty|@brew-update`; don't wait for verify: a readback error would skip the hold); afterwards any request_id /
  package is blocked until the owner checks and runs `release_held` (`host-upgrade-held.md`; holding only the touched packages would treat
  this change as human-handled and release them). Inventory unreadable before update -> `plan_error`, update not run.

## apply: process scan right before launch

Fresh read of outdated list + deps (must match plan) -> source build needed? -> dependency kegs -> in-use check (pgrep) -> **ps scan for other
brew** -> dependency in-use kegs once more (links only, after ps: catches a brew that started before ps, switched a link and exited) -> remaining
budget -> create temp log -> `Popen`. The ps scan used to run before the in-use check, missing swscan / concurrent requests starting in those
seconds. Now only reading links and creating the log file sit between ps and `Popen`.

The log file's fd goes straight to `Popen` (no `fdopen` wrapper). If `Popen` raises: close the fd, delete the temp log; `OSError` (fork / exec
failed, brew never started) = changed, "nothing done" (failed, hold removed); other exceptions propagate (`run_main` single-line error ->
connector unknown). Errors closing the fd after brew started are ignored (must never count as "nothing done").

## Timeout and hang: only this brew's process tree

No kill on timeout. After a timeout, run `ps -axo pid=,ppid=,etime=,command=` once: `running` = all brew lines on the host (for humans); `hang`
only looks at descendants of the `Popen` pid along the ppid chain (`tree_hang`) for a `sandbox_operation.rb` alive >= `HANG_SECS`. Never match by
process group / session: Homebrew's `SystemCommand` uses `pgroup: true` and the sandbox fork calls `Process.setsid`, so children are not in brew's
group. The receipt carries `pid` and `started` (rusty local time); the hang handoff first checks `ps -o lstart=,command= -p <pid>` (start time ~=
started, command is `brew.rb upgrade ... <pkg>`; pids get reused, don't kill on mismatch), then `killtree <pid>`. Descendants re-parented to
launchd after an intermediate exit are not recognized = not a hang (still unknown, just without "kill and hand off").

## Known gaps (backlog)

- (P1) The whole-host hold is written only after update is sent; if the server exits / the write fails before the reply, there is no record --
  persist inflight before sending plan.
- update killed by a signal (not only rc=124) should also be unclear. ps runs before the inventory, so a brew started during inventory may run
  concurrently.
- apply's in-use check precedes ps, so e.g. tmux starting at that moment slips through. `migrate_caskroom_caskfiles_to_json` runs before the
  switch and the inventory ignores cask install records. Unclear plan receipts lack "needs a human" and release instructions.
- Inventory + update budgets together exceed the SSH limit. `fs_links` treats read errors as comparable state. `swscan-fleet` does not honour the
  `rusty|@brew-update` whole-host hold.

## Existing options considered

Candidates: (1) run `brew update` as-is (migrates); (2) Homebrew's own `HOMEBREW_DISABLE_LOAD_FORMULA`; (3) plan without update, using cached
metadata (the task's target version often isn't cached yet); (4) only compare inventories before/after update (detects but cannot undo).
Hang detection: walking `pgrep -P` level by level (more ps calls, bigger window) or process groups (Homebrew children use their own groups).
Maintenance: official Homebrew switch, BSD-2 license; security: no new dependencies, no network, no extra privileges.
Decision: use Homebrew's HOMEBREW_DISABLE_LOAD_FORMULA to disable migrations during update; inventory comparison and ppid tree walking are a few
lines of stdlib code.

## Sources of truth

update-report behaviour follows `/opt/homebrew/Library/Homebrew/cmd/update-report.rb` on rusty (`return if
Homebrew::EnvConfig.disable_load_formula?` comes after `migrate_caskroom_caskfiles_to_json` and before the reporter and migrations).

## Derived facts

prefix = two levels above the brew path (`/opt/homebrew`, Intel `/usr/local`); missing opt / linked dirs = no such links.

## Agent fallback

No agent calls; the manual check for `update_changed` goes to the owner via verify's `next`.

## What may change / failure handling

- Homebrew moves migrations before the switch -> the before/after inventory comparison catches it (unknown, to a human); update `UPDATE_ENV`
  from the new source and add tests.
- macOS `ps` changes column format -> `tree_hang` can't parse lines = not a hang (more unknowns, never misleads into killing); see
  `tests/test_hostupgrade.py`.
