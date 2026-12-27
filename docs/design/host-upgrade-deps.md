# hosts.pkg_upgrade, brew side: judging dependencies upgraded along (split from host-upgrade.md)

> Main page `docs/design/host-upgrade.md` (8KB page limit); feature card `docs/features/host-upgrade.md`. Code: `src/gideon/node/brew_upgrade.py`
> (`ride_along` / `dep_active` / `real_keg` / `apply`) + `src/gideon/connectors/hostupgrade.py` (`_dep_problems` / `_dep_in_use`).

## Which dependencies count

`brew upgrade <pkg>` upgrades outdated dependencies and installs dependencies newly added by the formula. plan and apply share `ride_along`
(reads local formulas only, no auto update):

- Upgraded along: dependencies from `brew deps` ∪ `brew deps --installed` (cask: `deps --cask`) that `brew outdated --json=v2 --greedy` lists
  as outdated; entries carry `current_version` (formula version), `installed_versions` (all installed kegs, incl. unlinked), `pinned`, `active`
  (in-use keg, see below).
- Newly installed (`new_deps`): dependencies missing from `brew list --formula -1`.
- **Separate formula / cask tables**: outdated has separate `formulae` / `casks` tables; never merge them into one name-indexed table -- for
  names present in both (e.g. docker) the cask would overwrite the formula's candidate and both severity and apply's recheck would be wrong.
  The target is looked up in its own type's table; dependencies always in the formula table: `brew deps` (incl. `--cask`) lists only formula
  dependencies (verified: a cask's `depends_on cask:` is not listed). If some version does list a cask name: absent from the formula table =
  not upgraded along; absent from `brew list --formula` = counted as new, and the bottle check below errors -> nothing done. A cask target
  depending on a same-named formula that would be touched (outdated / not installed) collides on the key; plan errors and nothing is upgraded.

## Source builds go to a human

`brew deps` excludes build dependencies by default. If any formula to be touched (formula target + upgraded along + new) has no applicable
bottle, `brew upgrade` builds from source and installs / upgrades build dependencies that never passed ownership / in-use / severity checks
(a ripgrep source build first installed 9 packages such as llvm and rust), taking far longer than the unattended budget.
All criteria use Homebrew's own output (`no_bottle`):
- `brew --cache --formula [--build-from-source] <names...>` prints one line per argument with the file to download -- the default run gives a
  bottle `[<sha256>--]<name>--<version>.<tag>.bottle[.N].tar.gz`; without an applicable bottle both runs give the same source tarball (e.g. a
  tap formula gives `omlx-0.8.4.tar.gz` both times). A bottle requires "the two lines differ + the default line has bottle shape" (never trust
  the file name alone: a tap's source URL can look like a bottle). The source run goes first: if `brew update` drops the bottle between the
  two runs, the later default line is the new source tarball.
- `brew --cache` ignores installed kegs while the installer follows the tab: if `installed[]` from `brew info --json=v2 --formula` has
  `used_options` (upgrade keeps options) or `poured_from_bottle` is not true (installed from source / --build-bottle) -> also a source build.
- Line count / order / name mismatch -> source build; command failure -> `source_error` (not a plan failure: a met target must still return
  already). Each call has a `BOTTLE_T` timeout; apply deducts from the remaining budget (keeping `MIN_WAIT`); insufficient = nothing done.
  Only checked when the target is outdated (i.e. we would act).

The connector's `_check_source` runs after ownership / severity / in-use / held checks (so the human handoff doesn't hide blockers that should
be handled first): non-empty `source` -> "needs a human (rusty source build)", no apply; missing `source` / any `source_error` -> cannot confirm,
no upgrade. apply re-reads the same; a new `source` / `source_error` = changed, nothing done; the narrow window where another brew update swaps
formulas between the fresh read and launch is handled like the version case (brew cannot lock formulas).
Not chosen: "include build deps in checks and upgrade anyway": `brew deps --include-build` recursively pulls build deps of dependencies that
already have bottles (over-blocking, more holds); real source builds on rusty are Homebrew Tier 3 (`-s` warns unsupported) and mostly time out
as unknown -- handing to a human is cleaner.

## Do-not-upgrade conditions (decided on the server)

- Dependency owned by dev-harness (node / node@N / pm2, only while dev-harness is awake; see the last section), pinned, in-use version crossing a major, or formula older than installed (would be
  replaced by an older version). `allow_major` only covers the target, never dependencies.
- **Major judged by the in-use keg**, never the max of installed_versions (1.x in use + unlinked 2.0 + formula 2.1 = the in-use version
  crosses a major). In-use keg = what `<prefix>/opt/<dep>` points to (`dep_active`): `os.path.isdir(opt)` must hold (`realpath` alone
  would accept `missing/../2.0`), the last two segments = `<dep>/<version>` of an installed version; no Cellar location assumed.
- Unreadable / inconsistent opt link → `_dep_in_use` requires every installed keg to share the formula's major; never guess the largest.
- "Formula older than installed" compares against the largest installed. Receipt `deps` = [in-use version, formula version].

## Fresh read right before apply

The fresh "target + dependencies upgraded along" and formula versions must equal plan `expect`, newly installed = `expect_new`, dependency
`{active, installed}` = `expect_kegs` from severity time (missing = mismatch); all three must match with no source build required. After the
in-use check and ps scan, right before launching `brew upgrade`, the dependencies' in-use kegs are read once more (links only, no brew run);
a change = changed, nothing done. Any mismatch = nothing done (failed); retry with a new request_id to re-plan.

## Known gaps (backlog)

- The pre-launch recheck uses installed_versions from the fresh read; a 1.x installed and linked in between (unlinked at plan time) is missed.
- `dep_active` does not check the keg is in this brew's Cellar.
- (Unverified) tap formulas appear as short names in `brew deps` but full names in outdated JSON; may not match.
- apply does not check the target's own installed / in-use version.
- A cask target's cask dependencies (`depends_on cask`) are not listed by `brew deps --cask`; what `brew upgrade --cask` installs / upgrades
  along is unchecked.
- Concurrent update dropping a bottle between `--cache` and `info`; a real run falling back from bottle to source build; tab of an unlinked old
  keg over-blocking; same-named cask dependency error preempting already.

## Sources of truth / derivation / agent fallback / future changes

- Sources: on rusty, `brew outdated --json=v2`, `brew deps`, the `<prefix>/opt/<name>` link (shaped like `../Cellar/lame/3.100`),
  `brew --cache --formula` (bottle availability, Homebrew's own judgment).
- If the bottle file name shape changes -> everything counts as a source build (over-blocks, goes to a human); update `no_bottle` from real
  output and add tests.
- Derivation: major = first numeric component (`swscan_brew.bmajor`); version comparison `bkey`. No agent calls.
- If Homebrew changes the opt link shape or outdated JSON fields -> `dep_active` cannot read -> falls back to stricter judgment (over-blocks,
  never under-blocks); see `tests/test_hostupgrade.py`.

## node / pm2 ownership

Same dormancy criterion as swscan (including `retire_after` expiry and the manual switch); the drill switch doesn't count; unreadable = awake.
Judged again on target + dependencies after plan; unless caused by the switch / expiry, rusty must read the dormancy marker itself before starting brew, and does nothing if it can't.
