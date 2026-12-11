# swscan brew apply: snapshot -> verify -> upgrade -> read back

Planning, the dependency gate and the in-use gate are in `swscan-brew.md`; this page covers only the acting step
(`swscan_brew.apply_brew`; rusty acts via fleet `global_apply`).

## Pre-checks (failing one = nothing done, `before_effect`: not recorded as tried, retried next run; dependents are not upgraded this round)
- Snapshot `brew list --versions` (with several versions installed the output is unsorted; take the highest). Installed == target already = pulled up by an earlier package, fixed; installed != scanned = failed, untouched.
- `brew upgrade` cannot pin a version; it installs whatever the local formula says **at run time**, so re-read under `HOMEBREW_NO_AUTO_UPDATE`:
  - `brew deps X` must not list deps absent at plan time (a formula can change deps without a version bump) -> extra = skipped; unreadable = failed.
  - `brew info --json=v2`: target + outdated deps upgrade would drag along (`dep_to`, planned versions passed by `run_global`) == planned `to`; stable plus `_revision` matches outdated's current_version form (e.g. ffmpeg 9.0.2_1).
  - Installed deps that were already latest at plan time: their formula must not be newer than installed (upgrade would pull them up unreviewed).
  - Changed (planned 5.8.4, formula now 6.0) = skipped, nothing done, not pushed; next run re-classifies against the new formula (asks if cross-major). info unreadable = failed (pushed).

## Upgrade and readback
- `brew upgrade X` -> read back X == target = fixed; rc!=0 and version unchanged = failed; rc=0 with a mismatch = unknown (never re-run).
- Between the check and the upgrade another process may still update a formula (brew cannot lock versions): any installed package read back at an unplanned version (incl. concurrently added deps) = unknown, whether or not the target upgraded; newly installed deps do not count.
- Packages that changed along the way go into `also` (reported with the handoff).
- brew has no rollback; failures are only reported. The same tool at the same installed version is not auto-tried again after a failure (not even for a newer upstream target) until a human changes the version; unclear results are also held by package name in `held` (see `swscan-global.md`); `brew deps` unreadable at plan time = error (pushed).
