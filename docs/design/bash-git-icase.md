# Domain dev gate: case-insensitive git pathspecs count as the whole worktree

> Logic: `src/gideon/dev/bashwrite.py::_icase_pathspecs` / `_icase_value` / `_git_true` (inside `_git_targets`, only in the strict tier
> `write_targets(git=True)`, i.e. the domain dev gate); card `rules-gate`; tests `tests/test_rules.py::test_bash_git_icase_pathspecs_whole_tree`,
> `tests/test_devmode.py::test_domain_dev_session_git_icase_pathspecs`. Parent page `bash-git-worktree.md` (how the worktree is determined).

## Problem

`_git_targets` skipped `--icase-pathspecs` as an ordinary global option and ignored GIT_ICASE_PATHSPECS, so the target of
`git --icase-pathspecs checkout -- .CLAUDE/SETTINGS.JSON` was computed literally as a different file; git actually matches case-insensitively
and changes `.claude/settings.json` -> the domain dev gate allowed it.

## git ground truth (measured with git 2.43 on server)

- `--icase-pathspecs` just sets GIT_ICASE_PATHSPECS=1; with it, checkout / restore / rm match paths **in the index / commit** case-insensitively
  (only the part after the current subdirectory); **`git mv` stays literal** (`bad source`).
- **`core.ignorecase` does not affect pathspecs**: with `-c core.ignorecase=true` or in config, checkout / restore / rm / rm --cached / mv /
  reset all stay literal (`did not match`) -> not part of the rule.
- Booleans follow `git_config_bool`: empty / false / no / off (case-insensitive) and numeric 0 (incl. `00` / `0k` / `0x0` / `-0`) are false; anything else is true.

## Rules

- Enabled (`_icase_pathspecs`) = global option `--icase-pathspecs`, or GIT_ICASE_PATHSPECS true. A prefix assignment always applies, so only it
  counts; otherwise any of: a true value assigned earlier in this command (`export …=1 || export …=0` may not reach the second part, and the parser
  keeps only the last assignment -> sticky marker `_ICASE_SEEN`), after a wrapper (`sudo` / `env -u` may clear it), or inherited from the hook
  process environment.
- Values referencing a variable / command substitution (`…=$V`) count as enabled (`_icase_value`; in `V=1; false && V=0` V is actually 1).
  `export A=1 B` mixed with names without values: the assignments inside are still recorded.
- Prefix assignments carried into `bash -c`: true -> sticky inside the subshell; false -> definitely false inside, the hook process environment is
  no longer merged in (`_ICASE_SURE`) and outer sticky markers aren't carried in; a true assignment inside the subshell is sticky again.
- When enabled -> the targets of rm / restore / checkout / reset = **the whole worktree** (like apply and other whole-tree changes); mv stays literal.
- `rm` / `mv` with `-n` / `--dry-run` still count as writes (recognizing dry runs precisely had bypasses such as a later `--no-dry-run`, or
  `-n` as the value of `--pathspec-from-file`; err on blocking).
- Also: non-options before `--` for rm / mv / restore are paths too (`git rm --cached <gate file> -- x` used to see only x); for checkout /
  reset what precedes `--` is a commit, not a path.

## Why the whole tree rather than scanning disk for case variants

Scanning disk level by level for case-variant names misses what git matches (index / commit paths): a gate file no longer on disk while a
case-variant directory exists, a gate file that is a link to outside the repo (`_repo_rel` resolves it outside and drops it), a directory
occupied by a same-named file; `restore --source HEAD` treating HEAD as a path. Cost: with icase enabled a domain session is blocked even for
its own files (the option isn't used in practice; dispatch gideon-dev if needed).

## Known limits (tracked)

- A `readonly` GIT_ICASE_PATHSPECS ignores a prefix `=0` (bash errors but still runs git with the old value); the rule still trusts the prefix assignment.
- Environment tracking doesn't recognize `command export` / `builtin export` or `NAME+=value`.
- A separately passed restore `-s` / `--source` commit name is counted as a write target (false positive only on name clashes).

## Measured

See progress.md.
