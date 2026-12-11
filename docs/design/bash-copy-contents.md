# Shell write targets: copying "a directory's contents" lands in the target directory itself

> Logic: `src/gideon/dev/bashwrite.py::_into` (called by `_copy_dests`, shared by the rules write gate / main-session coordination gate /
> domain dev gate); card `rules-gate`; tests `tests/test_rules.py::test_bash_copy_dir_contents_targets_whole_dest`,
> `tests/test_devmode.py::test_domain_dev_session_copy_dir_contents_into_gate_dir` (real `hooks._main` pre-bash).
> Parent page: "how write targets are recognized" in `expert-dev-gate-files.md` (cp / mv into an existing dir = "dir/source name").

## Problem

When `_copy_dests` placed things into an existing directory the target was `dir / Path(src).name`, and `Path("src/.")` normalizes to `src`,
so `cp -r src/. bin/` was reported as `bin/src`. cp actually writes src's contents straight into `bin/` (overwriting `bin/gideon-dev`); same
for `config/` (expert registry) and `docs/features/` (hard-gate cards) -> the domain dev gate judged `bin/src` and allowed it.

## cp ground truth (measured with GNU cp 9.4 on server)

- If the source's last segment (trailing / removed) is `.` or `..`, the directory's contents are copied straight into the target: `cp -r a/. d`,
  `a/./`, `a/.//`, `a/sub/..`, and `cp -r . ../d` inside a all write `d/f`, `d/sub/…` (cp treats `..` like `.` here).
- Source ending with /: GNU writes `d/a` (same as without /); **BSD / macOS `cp -R a/ d` copies the contents** (macOS man cp: "ends in a /, the
  contents of the directory are copied rather than the directory itself"). The hook runs with whatever cp the machine has -> err wide and treat it as contents.
- `ln -s a/. d/` and `mv a/. d/` fail (`File exists` / `Device or resource busy`); `mv a/ d`, `ln -s a/ d/` land at `d/a`.

## Rules

- `_into(dir, src, slash_contents)`: take the last segment from the raw string (⛔ not via Path); empty / `.` / `..` -> "any content in dir"
  (`_contents`); with `slash_contents` (cp only) and a trailing / -> `dir/segment` (GNU) **plus** "any content" (BSD); otherwise `dir/segment`
  (names merely starting with a dot like `.cfg`, `..cfg` don't count).
- "Any content in dir" (`_contents`) = the dir itself + `dir/*` + every name **already** in the dir (sorted).
  - `dir/*`: downstream already understands raw wildcards -- the domain dev gate `devmode.probe` judges the dir before the wildcard as a whole
    (gate files / expert registry / others' cards), the main-session gate by the `src/` prefix, the rules write gate by path rules.
  - The dir itself: when it is a parent of the repo, `hooks._above_repo` judges the whole repo (`dir/*` isn't literally recognizable).
  - Existing names one by one, since copying contents overwrites them: dot names (`*` excludes them, like bash; the repo root's `.rules-gate`
    is caught by the role-record gate `hooks.role_path_hit` by path), symlinks pointing elsewhere (cp writes through existing target links;
    `_repo_rel` resolves each, e.g. a link to config/experts.toml), exact-path rules / feature cards.
  - Only regular files / directories (following links) are listed: FIFOs / devices / dangling links can't overwrite protected content and
    would make downstream readers hang; entries that can't be stat'ed are still listed.
  - Incomplete listing (more than `_MAX_NAMES` = 512 entries scanned, skipped ones included; enterable but unlistable / unreadable) -> add
    `dir/.*` and block; missing / not a dir -> only the first two.
- The claims ledger (`write_targets(sure_only=True)`) records only definite targets: not "any content", nor `dir/segment` for trailing-/ sources
  (GNU / BSD differ); with `--strip-trailing-slashes` it records.
- `--strip-trailing-slashes` (unique prefix `--st…`, only before `--`; GNU only) -> trailing / removed, no "any content".
- `-T` / `--no-target-directory` (unique prefix `--no-t…`): `cp -rT a d` writes a's contents straight into d -> "any content"; an existing file d
  -> just d; the ledger records only d. cp only: for mv / ln / install `-T` means "the target is itself" (`ln -sfnT` replaces the link; don't list
  the directory it points to).
- Sources with variables / command substitution: that source -> "any content", others computed individually.
- Multiple sources are computed separately and deduplicated; each dir is scanned once; a target that isn't an existing dir (no trailing /, no
  `-t`) is reported as itself, unchanged.
- rsync is not expanded (reports the dir itself) and `--parents` falls back to the dir itself, unchanged.

Rejected approaches from review: reporting only the dir itself (other gates don't treat it as "any file inside"); reporting only `dir/*` plus
dot names (misses parents, symlinks, exact-path rules); `dir/.*` alone (expands to `.rules-gate`, so every contents copy looks like a forged
role record); recording wildcards in the claims ledger.

## Boundaries

- conftest.py / pytest config **newly carried in** with a directory (by name for in-repo sources, whole for outside sources): `bash-copy-carried.md`.
- Only the **first level** of the target dir is listed: existing symlinks / exact-path files in subdirectories (`cp -r a/. d` merging into an
  existing d/sub/) are not expanded -- likewise `cp -r a d/` (merging into an existing d/a), rsync, tar; tracked as follow-ups.
- Under GNU, `cp -r a/ d` additionally reporting "any content in d" is a false positive (it actually writes `d/a`): if d holds gate files /
  others' cards a domain session is blocked; write `cp -r a d` instead.
- Copying contents into a large dir makes the hook slower (measured on server for docs/design with 195 entries: domain session 1.4 s -> 2.8 s,
  gideon-dev 1.2 s -> 1.9 s).
- The main-session gate doesn't treat a repo parent dir as "containing the code dirs" when copying contents into it (same as `rm -rf <repo>`); follow-up.

## Measured

`bin/gideon-dev hook pre-bash` on server with a fake session marked as a dispatched gideon-ha dev session, compared against the old code on origin/main; results recorded in progress.md.
