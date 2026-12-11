# Shell write targets: gate file names carried in with whole directories

> Logic: `src/gideon/dev/bashwrite.py` (`_copy_dests` places, `_carries`, `_carried`, `_scan`; `write_targets(new_trees=…)`),
> `src/gideon/dev/hooks.py` (`bash_pre_write` wiring, `coord_gate(new_trees=…)`), `src/gideon/dev/devmode.py` (`NEW_TREE` message).
> Applies only to the domain dev gate (strict tier); the rules write gate / main-session gate / claims ledger are unchanged. Cards `expert-dev` / `rules-gate`.
> Tests `tests/test_rules.py::test_bash_carried_gate_names_strict`, `::test_bash_carried_ungated_matches_repo_rel`,
> `tests/test_devmode.py::test_domain_dev_session_dir_carrying_conftest` (real `hooks._main` pre-bash). Parent page `expert-dev-gate-files.md`.

## Problem

For directory targets the domain dev gate only scanned **existing** conftest.py / pytest config (`devmode._has_gate_basename`).
`cp -r /tmp/evil services/x/`, `mv /tmp/evil services/x/new`, `cp -r /tmp/evil/. services/x/` report targets as `services/x/evil` /
`services/x/new` / `services/x/*`, so a `conftest.py` **newly carried in** with the directory (a collection hook can make the pre-push full
suite skip everything) went unseen and was allowed. Same for `cp -r` of an in-repo directory containing conftest.py (the cp source isn't a write target).

## Ground truth (measured on server: GNU cp 9.4, rsync 3.2.8, pytest from the in-repo .venv)

- Non-recursive cp skips directories ("omitting directory"); install / hard links only place regular files -> only names matter (downstream already judges by target file name).
- `cp -r symlink d/` copies a symlink (pointing to the original, content may change anytime); `rsync -a src newd` (newd absent) writes `newd/src/…`; `rsync -a src/ d` copies contents.
- **pytest follows symlinks to outside directories during collection and loads conftest.py there** -> `ln -s /tmp/evil services/x/l` has the same problem and is covered.

## Rules (`_carried`, computed per source × per possible directory)

- Forms that can place directories / links (`_carries`): mv; ln (incl. hard links: GNU defaults to -P, hard-linking the symlink itself) / link;
  cp with `r R a d P s` / `--recursive` / `--archive` / `--no-dereference` / `--symbolic-link` (unique prefixes); rsync with `r a l d` /
  `--recursive` / `--archive` / `--links` / `--dirs` (rsync long options only by full name). Err wide: over-recognizing only means an extra scan.
- Target places (`_copy_dests`): into an existing dir = `dir/srcname`; copying contents (`x/.`, cp `-T`, BSD `x/`) / variable source names = the dir
  itself; rename = the target itself; rsync "source ending with / = contents" (names derived from the source's place; `--files-from` unknown
  names -> reported whole; its `-t` is --times, not a target dir; values of options like `--exclude x` / `-e ssh` aren't sources; a single source
  to a non-existing target = rename and also `target/srcname`; pulling from remote (`host:path`) / `--read-batch` -> reported whole);
  `--parents` = `dir/full source path`; rsync pushing to a remote target doesn't count; `--target-directory` by unique prefix, value separate or
  attached (`-tDIR`); everything after `--` is an operand; `ln -s src` with one operand = cwd/srcname. A target counts as in-repo if either the
  entry itself or its link-followed location is in the repo.
- **Controlled in-repo sources** (resolved inside this repo and not under the ungated `.venv` / `.rules-gate` / `.git`, = the prefixes
  `hooks._repo_rel` strips, reconciled by tests): directories are scanned incrementally (cap `_MAX_SCAN` = 2048 entries) and gate file names
  (`devmode.GATE_BASENAMES`) are reported at their target place (`place/sub/conftest.py`) for downstream `is_gate` to block; regular files are
  ignored. In-repo content can only change through gated writes, so the scan is trustworthy.
- **Reported whole** (the place goes into `new_trees`; `coord_gate` records `NEW_TREE` and blocks, parent = whole repo): outside directories
  (content may change anytime -- unpacked / cloned in the same command, background processes -- so never scanned); variable source names;
  sources not yet existing (possibly created earlier in the same command); sources that are symlinks or in-repo dirs containing symlinks;
  existing subdirectories under the target that are symlinks; incomplete scans (over the cap / unreadable); `ln -s` / `cp -s` to outside regular
  files (could become a directory later); outside regular files touched by an earlier write in the same command (itself / a parent / a child,
  including `a/../b` and link-equivalent forms, or after an unrecognized write).
- Wildcard sources (expanded even if the literal exists, as bash doesn't care): controlled prefix dir -> expand the last segment (`scandir`, same
  cap; over / unreadable -> whole) and judge each as above, reporting gate names; uncontrolled -> forms that can place directories are reported
  whole, file-only forms only if the last segment could match a gate name (`*.py` -> whole; `*.md` -> allowed). Braces are judged as `*`,
  including names starting with `.` (`{.pytest.ini,a.py}`).
- Exceptions during computation -> the place is reported whole (⛔ bubbling out would fail open and allow the whole command).
- Downstream (`devmode.foreign_files`): last segments that are gate names are blocked; literal `[` / `*` in parent dir names are not folded as wildcards.

## Deliberate false positives

- Domain sessions can't copy / move whole outside directories into the repo (including a bundle generated in `/tmp` or a `git clone`): write
  literal file paths one by one (`cp /tmp/x/a.py /tmp/x/b.py services/x/pkg/`), as the block message says; gideon-dev sessions are unaffected.
- Generating then moving in the same command (`cat > /tmp/a.py … && mv /tmp/a.py services/x/`): the source doesn't exist yet -> blocked whole; two separate commands are allowed.
- A single regular file rsynced into a directory created in the same command is not treated as a mere rename (that was a bypass: `mkdir d && rsync conftest.py d`).

## Not covered

- Only gate file names (conftest.py / pytest config); deeper new files carried in with a directory still get **card ownership** from the target directory itself (`dir_owners` when the target exists).
- Unrecognized write forms have no targets at all: `tar -x` / `unzip` / `git clone` / `curl -o` / `wget -O` writing into the repo.
- git fetching a directory from another commit (`git checkout <commit> -- dir/`, `restore --source`) bringing back a conftest.py not currently present: directories are still scanned only as they are.
- An outside regular file swapped for a directory by a background process between the hook and the command: allowed if it was a regular file at hook time (dispatch's `landcheck` backstops the landed diff).
- Known gaps tracked separately: combined `-Rt<dir>`, full-path `cp --parents` places, POSIX character classes / dotglob, links under outside targets pointing into the repo, in-repo gate files that are links to the outside, outside parent links swapped first.
- Gate file names are compared case-sensitively (pytest on Linux only recognizes lowercase); case-insensitive disks follow `devmode.is_gate`.
