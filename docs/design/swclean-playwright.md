# Judging old Playwright browsers (the `playwright-browsers` group of swclean)

> Split out of `swclean.md` (single-page limit). How it runs, which hosts clean which groups, failure-once reporting and options evaluated are on that page.

## Criteria

Playwright browsers (`<browser>-<revision>` under `~/Library/Caches/ms-playwright` and `~/.cache/ms-playwright`, judged per browser name):

- Who wants them: each file in `.links/*` under the root records a package directory whose `browsers.json` lists the wanted revisions (per-platform overrides count too).
  Package directory gone = dead link, doesn't count; a path on an unmounted disk (`/Volumes`, `/mnt`, `/media`) doesn't count as deleted, the whole group is left this time;
  package present but unreadable → whole group left and recorded as failed.
- Version pins: every playwright version pinned in a project's `package-lock.json` / `yarn.lock` / `pnpm-lock.yaml` / `uv.lock` / `poetry.lock` / `requirements*.txt` (`==`)
  needs its `browsers.json` readable on this machine (a package in `.links`, or the project's own `node_modules` / `.venv`,
  whose wants also count); any one unreadable → its wants are unknown, keep the whole group (listed under "skipped", not pushed). Ranges (`^` / `>=`) are not pins.
  Unreadable lock file / directory → keep the whole group. `~/Desktop` / `Documents` / `Downloads` blocked by macOS privacy (`EPERM` over SSH,
  or a listing that hangs, detected by a timeout probe) also keep everything, only recorded under "skipped" rather than pushed as a fault — so this group is never deleted on the MacBook until that SSH gets permission to read them.
- Keep: what live packages want, anything newer than the in-use version (highest installed one some package wants), the previous one (highest below it with `INSTALLATION_COMPLETE`),
  held by a process, installed less than `min_age_days` ago; a browser name no live package declares → keep everything under it.
- `playwright install` or an npm / pnpm / yarn / pip / uv install or upgrade running, or a `__dirlock` under the root → whole group left. Aliased installs are recognized by the real package name.
- Deleting each item takes the installer's own lock (`<cache root>/__dirlock`, with heartbeat); the group is re-judged and deleted inside the lock; can't get it → keep, ⛔ never steal someone's lock.
  A leftover lock with no heartbeat for 10 minutes is pushed once as a failure: run `playwright install` once (it reclaims it) or delete it after confirming nothing is installing.
- Read-back: not one version directory other than those to delete may be missing. `.links` and unrecognized entries are not touched; a custom `PLAYWRIGHT_BROWSERS_PATH` is not cleaned.

## Privacy directories that hang when listed (all groups)

Sometimes listing `~/Desktop` / `Documents` / `Downloads` neither errors nor returns, stalling the whole host into a timeout. Observed on friday: another program's macOS
permission prompt sat unclicked for hours and already-authorized processes queued behind it (clicking it fixes it; inferred from the system log timeline). Before entering, try listing in a subprocess; no answer within 15 s → don't enter (files reached through symlinks, scan roots and symlinked directories are blocked too;
a symlinked directory pointing in = can't tell who is still referenced, delete nothing on that host). Treated as unreadable: node versions and the yarn cache are undecidable as a group (pushed once),
the browser group and `node-gyp` are recorded "skipped" (an immediate `EPERM` too), other groups are cleaned as usual. Each directory is probed once per round and again next round — clicking the prompt / granting access releases it.

## What may change / what to do on errors

- Playwright renames directories or changes `browsers.json` → unrecognized entries are untouched, unreadable ones leave the group (recorded failed); add the layout in the script.
- A browser wrongly deleted: `playwright install` in that project to download again.
- While a local project pins a version that isn't installed this group stays fully kept; installing that dependency (or changing the lock file) releases it next round.
