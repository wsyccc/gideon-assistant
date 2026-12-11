# Which directory unrecognized shell write targets are judged against

> Logic: `src/gideon/dev/bashwrite.py::write_targets` (`unknown_at`) + `src/gideon/dev/hooks.py::_unknown_in_repo`;
> card `rules-gate`; tests `tests/test_rules.py::test_bash_unknown_*`,
> `tests/test_devmode.py::test_domain_dev_session_unknown_target_after_entering_repo_from_outside`.

## Problem

When `bashwrite` recognizes "definitely writing, but can't tell where" (inline scripts without literal paths, `sed -i "$F"`, `patch`,
`git checkout -- "$F"`) it returns `UNKNOWN`, and `hooks.bash_pre_write` decides whether that counts as an in-repo write. It used to look only at
the **tool's starting directory** (the hook input `cwd`): with the session shell first doing `cd /tmp`, then `git -C <repo> checkout -- "$F"`,
`cd <repo> && python - <<EOF …` or `pushd <repo> && patch -p1 < x` were all judged as /tmp -> allowed. Domain dev sessions could thereby change
gate files / others' code; the rules write gate and main-session gate had the same problem.

## Rules

- `write_targets(…, unknown_at=list)`: for every `UNKNOWN`, append every directory the command **may be in at that point** -- the start, dirs
  visited by earlier `cd` / `pushd` / `popd`, dirs switched to by `git -C` (unknown = `None`, strict tier only). **All** visited dirs are kept,
  not just the current one: cd may fail, and cds in subshells `( cd x … )`, pipes, `&`, `cd x || …` may not affect what follows; cds inside
  `bash -c '…'` count only inside (a child process).
- `_unknown_in_repo`: if any is in the repo or unknown (`None`) -> counts as an in-repo write: the rules write gate requires global rules, the
  main-session gate blocks (with `UNKNOWN_HINT`), the domain dev gate blocks as "unknown target, ownership undecidable". The start is always
  included, so starting from inside the repo behaves as before -- only more blocking, never less.
- **Strict tier** (`git=True`, domain dev gate only) uses the **union** of possible locations, ⛔ never guessing subshells / pipes by position
  (undoing cds by position misses cases: `&` backgrounding a whole `&&` chain, `(` inside quotes, `||`, lastpipe, subshell variables):
  - Each `cd` / `pushd` / `popd` only **adds** candidate dirs without dropping old ones; relative dirs are derived from every candidate (also
    covering a failed previous cd); candidates are capped at `_MAX_DIRS` (16, strict only), beyond which one "unknown" is added and nothing
    more (no exponential growth from chained relative cds); `pushd -n` doesn't change dir and derives nothing.
  - Targets from relative forms (relative words of redirects / tee / cp / rm …, relative literals in inline scripts, only within the same
    simple command) are computed once per candidate; absolute paths aren't mapped; a relative `sed -i` file counts if it exists under any
    candidate. git runs once per candidate (worktree root / relative pathspecs computed from it).
  - Going somewhere unknown (`$(…)`, undefined variables, `cd -`, `+N` / `-N` stack rotation, `popd +N`, popd after `pushd -n <relative>`) -> the
    candidates include `None` and relative targets become `UNKNOWN`; `sed -i` / inline scripts then also add an `UNKNOWN` (sed's script argument isn't a file).
  - `git -C $X` counts as unknown only for mutating subcommands (`git -C $X status` isn't a write); an unquoted `git -C $(…) restore x` is split
    and the subcommand is invisible -> `UNKNOWN`.
  - The directory stack follows bash semantics (`bashwrite._chdir`): `pushd -n` only pushes, `popd -n` only removes the first entry, `pushd`
    without a dir swaps with the first entry, `dirs -c` clears; `cd` without a dir / `~` uses a `HOME` assigned in this command first (incl.
    `HOME=/x cd`, `HOME=/x bash -c …`; empty `HOME=` = no move).
  - Cost: `cd subdir && echo > conftest.py` is also computed from the start (a same-named gate file at the repo root) -> blocked; use Write / Edit with a literal path.
- **Default tier** (rules write gate / main-session gate): still follows only `cd dir` (not pushd / popd / bare cd; going somewhere unknown stays
  in the old dir) -- a main-session `cd "$(mktemp -d)" && echo > a` must not be blocked; dirs visited by pushd / popd are only added to
  `unknown_at` (the stack is still tracked, `pushd -n <repo> && popd` records the repo; no cap, no "unknown" added).

## Limits

Best effort: changing dirs with `env -C` and running script files are still unrecognized (`--work-tree` / `GIT_WORK_TREE` / `core.worktree` are
resolved like git does, `bash-git-worktree.md`); for domain dev sessions the backstop is dispatch verification of ownership on the landed diff
(`expert-dev-landcheck.md`).

## Measured

Via the real entry `bin/gideon-dev hook pre-bash` with the working dir outside the repo: the old code allowed all 7 cases, the new code blocks
all 7 while 3 control cases are still allowed (same with the union version). Details in progress.md.
