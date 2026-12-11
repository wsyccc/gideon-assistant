# Domain dev gate: git paths resolve against the worktree git actually uses

> Logic: `src/gideon/dev/bashwrite.py::_git_targets` / `_work_trees` / `_cfg_worktrees` / `_config_targets` / `_touches_git_dir` (only in the
> strict tier `write_targets(git=True)`, i.e. the domain dev gate); card `rules-gate`; tests
> `tests/test_rules.py::test_bash_git_work_tree_resolves_paths_in_that_tree` / `_review_round1`, `test_bash_git_config_read_never_blocks`,
> `tests/test_devmode.py::test_domain_dev_session_git_work_tree_from_outside`. Parent page `bash-unknown-base.md`.
> Whole-worktree handling under `--icase-pathspecs` / GIT_ICASE_PATHSPECS: `bash-git-icase.md`.

## Problem

When the strict tier recognized paths changed by git subcommands (rm / mv / restore / checkout / reset), relative paths were always resolved
against the current dir (after `-C`), and whole-tree changes (apply / am / revert / cherry-pick / stash pop) searched upward for `.git`. With
the session shell outside the repo, `git --work-tree=<repo> --git-dir=<repo>/.git checkout HEAD -- .claude/settings.json` was computed as
`<outside>/.claude/settings.json` -> the domain dev gate allowed it and a gate file changed. Same with `GIT_WORK_TREE=<repo>` or
`core.worktree = <repo>` in an outside fake repo's config.

## git ground truth (measured with git 2.43 on server)

- Worktree precedence: `--work-tree` > `GIT_WORK_TREE` > `core.worktree` in the git dir config > with an explicit git dir (`--git-dir` /
  `GIT_DIR`) the current dir / otherwise the directory containing the `.git` found upward.
- Relative paths: if the current dir is inside the worktree -> relative to it (keeping the subdirectory prefix); otherwise -> worktree root.
- Relative `--work-tree` / `--git-dir` / env values resolve against the directory after **all** `-C`s (`git --work-tree=r -C out` uses `out/r`).
- `core.worktree` is read only from `<git dir>/config` (for linked worktrees, the commondir one); relative values resolve against the git dir;
  `-c core.worktree=…` and includes **don't apply**.

## Rules

- `_work_trees` computes worktrees by that precedence (possibly several -> targets computed for each; unknown = `None`, relative targets become
  `UNKNOWN`). Only `--work-tree` and prefix assignments that **definitely apply** (`GIT_WORK_TREE=x git …`) yield exactly one tree; values
  exported earlier in the command, inherited from the hook process, or followed by `sudo` / `env -u|-i|-` (may be cleared; a separately passed
  `env -u NAME` isn't taken as the program) are only "possible" and merged with the rest. **Worktrees derived from config are always merged with
  the "no config" tree** (explicit git dir = current dir / the dir of the `.git` found upward): whether linked worktrees use the shared config and
  when `config.worktree` applies varies by version, and `config --unset` earlier in the command falls back -- prefer more over guessing.
- Configs read (`_cfg_worktrees`): `config` and `config.worktree` under the git dir, commondir and `GIT_COMMON_DIR`; `gitdir:` pointer files for
  `--git-dir` / GIT_DIR / `.git` are followed (`_gitfile`); parsed character by character like git (`_cfg_core_worktrees`: leading BOM, quotes /
  escapes, `\` + newline continuation, backslashes in comments **don't** continue); `[core "x"]` subsections don't count.
- `.git` is searched for both the literal and the real path (git uses the real getcwd path; parents differ when entering via symlinks).
- Whole-tree changes target the worktree root; `unknown_at` also records worktrees not containing the current dir, and unrecognized targets are judged by it for being in the repo.
- Incomplete reads = unknown (`_read_small` returns `_UNREAD`: not a regular file / over 4 MB / read error): non-blocking open (a FIFO must not
  hang the hook until CLI timeout = allow), ⛔ not treated as "no core.worktree" (the truncated tail might be what applies). Any exception in
  `_cfg_worktrees` / `_work_trees` -> unknown (block), ⛔ never bubbling out (fail-open would allow the whole command).
- Changed earlier in the same command (config not yet written when the hook runs): `git config [set] … core.worktree <value>` itself counts as
  writing that tree (absolute = whole tree; relative = undecidable -> `UNKNOWN` + unknown dir -> block); `--edit` / `--rename-section` -> unknown;
  `--file X` / `-fX` counts as writing X (values of options like `--type` aren't keys / values); earlier recognized write targets (including
  outside `bash -c`) on / inside / above the git dir in use, or with a `.git` segment in the current dir or a parent (`cp x <git dir>/config`,
  `echo >> .git/config`, `cp -r …/.git dir/`, `git config -f <git dir>/config …`; commondir too, comparing literal and real paths) -> an extra unknown worktree.
- Unquoted `$(…)` / backticks as values of `--work-tree` / `--git-dir` / `-c`: after splitting the subcommand is invisible (a `-C <repo>` may
  follow) -> `UNKNOWN` + unknown dir.
- On the domain dev gate side (`hooks.bash_pre_write`): strict-tier targets that are **parents of the repo** (`--work-tree=<parent> apply`, a whole
  parent deleted / overwritten) -> judged as the whole repo (`hooks._above_repo`; previously dropped as outside paths).
- Also: git global options taking separate values now include `--config-env` / `--attr-source` / `--super-prefix` (previously the value was taken
  as the subcommand); `git_clean_starts` shares the table.
- The default tier (rules write gate / main-session coordination gate) still ignores git.

## Limits

Best effort: changing an outside fake repo's config with an unrecognized form first (inline scripts with variable paths, running script files),
`git clone -c core.worktree=…`, or `git init --separate-git-dir` then running git is still judged by what the hook reads at that moment; the
forbidden-command gate's own git option table (`hooks._git_sub`) lacks `--config-env`. The backstop is dispatch verification of ownership on
the landed diff (`expert-dev-landcheck.md`).

## Measured

See progress.md.
