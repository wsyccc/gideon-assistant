# Domain dev sessions may not change the gates' own files

> Split out of criterion 3a in `docs/design/expert-dev.md` (that page exceeded 8KB). Feature card `docs/features/expert-dev.md`;
> logic in `src/gideon/dev/devmode.py` (`GATE_*` / `is_gate` / `card_gate` / `probe` / `foreign_files`),
> `src/gideon/dev/bashwrite.py` (`git=True`, `_copy_dests`), `src/gideon/dev/hooks.py` (`dev_expert_of`, `bash_pre_write`).

## Problem

The domain dev session's ownership check covered only code dirs (`hooks.CODE_DIRS`) + `config/`, not `.claude/settings.json`, `rules/` or the
`.codex` / `.qwen` hook configs -- writing a `.claude/settings.local.json` (`disableAllHooks`) would disable every hook and bypass the domain write limits.

## Rules

Ownership of the gates' own files is **hard-wired** to gideon-dev, independent of cards. Why not cards: by changing these a domain session could
disable hooks (`disableAllHooks`), delete rules, add its files to exemption lists, make pytest skip gate tests or change gate implementations;
new files not covered by any card would still take effect, and adding an overlapping card of its own could "claim" them -- so it's in code. Two layers:

- (1) Without reading cards (blocked even when cards are broken, `devmode.is_gate`): `GATE_DIRS` (the whole `.claude/` dir incl.
  `settings.local.json`, `.codex/`, `.qwen/`, `rules/`, `githooks/`), `gate_files` (`pyproject.toml` / `setup.cfg` / `tox.ini` / `.python-version`,
  hook entry points `bin/gideon-dev` / `bin/gideon-python`, the feature-card gate's `budget.toml` / `uncovered.txt` / `rule-fixtures-missing.txt`,
  hard-gate card files `docs/features/<GATE_CARDS>.md`), and `GATE_BASENAMES` at any depth (`conftest.py`, and `pytest.toml` / `.pytest.toml` /
  `pytest.ini` / `.pytest.ini` recognized by pytest 9).
- (2) Reading cards (`devmode.card_gate`): paths and tests owned by `GATE_CARDS` (the card of every gate in the gate registry `config/gates.toml` + expert-dev /
  gate-hardening / headless-gate / expert-gate / dev-review / dev-cli / codex-dev / gate-registry), except under config/ (shared registries are judged separately).
  A new card in the registry without updating `GATE_CARDS` -> `test_gate_cards_cover_agents_md_hard_gate_table` is red.
- Unreadable cards (bad format / wrong field types / referenced files missing, any exception) or missing hard-gate cards (deleted / renamed,
  `missing_gate_cards`; landcheck checks the start version too): (1) still blocks, `docs/` passes, everything else is blocked (`CARDS_BROKEN`).
- Unrecognized identity: dispatch marked a code-writing session (`GIDEON_DEV_SESSION` = this session id) but the registry can't tell who it is
  (a broken experts.toml leaves an empty set of expert ids, which used to mean main-session treatment where coord_gate only looks at code dirs)
  -> a top-level agent_type of gideon-dev is unchanged, everything else is `UNKNOWN_EXPERT` and strict: nothing owned is granted -- not the expert
  registry, not owned entries in shared registries -- leaving only config/ tables without per-entry ownership.
- Recognizing write targets: raw wildcards / braces (`rm docs/features/*.txt`) are judged by the directory before the wildcard as a whole
  (`devmode.probe`, block); `cp` / `mv` into an existing dir count as "dir/source name" (`--parents` / `-T` not expanded; contents copies in
  `bash-copy-contents.md`); domain dev sessions additionally recognize files changed by git subcommands by path (`bashwrite.write_targets(git=True)`:
  paths of rm / mv / restore / checkout / reset; apply / am / revert / cherry-pick / stash pop, `reset` to another commit, `--pathspec-from-file`,
  pathspec magic such as `:/` -> the target is the worktree root (determined like git does; `--work-tree` / GIT_WORK_TREE / core.worktree in
  `bash-git-worktree.md`) -> blocked; `apply --check / --stat`, pull / rebase / merge / switch pass; dispatch close-out needs `pull --rebase`).
  The rules write gate and main-session gate still ignore git.
- A whole directory as target (`rm -r docs`, the repo root) containing gate files at any depth is blocked; files carried in by cp -r / mv are in
  `bash-copy-carried.md`. gideon-dev is unaffected.

## Registries

Problem: config/ had only the fallback `registry` card, which doesn't count for ownership, so a domain session could change its own `mode` in
`config/experts.toml` or edit other experts' entries in capabilities / services / notify.

- **The expert registry is hard-wired to gideon-dev** (`devmode.IDENTITY_FILES` / `is_identity`, no cards): `config/experts.toml` is the source
  of truth for session identity (`hooks._expert_ids`, `is_specialist`) and dispatch (`agent_for_item`); unreadable cards, unknown experts, an
  overlapping card of one's own, or all of `config/` as target (`mv config x`, `rm config/*.toml`) are all blocked. A domain expert wanting to change
  its own entry splits the work off to gideon-dev.
- **Identity reads only the expert registry** (`C.load_experts`), not the whole registry (which imports handlers; a capability with a missing
  handler would otherwise make the session an "unknown expert").
- **Shared registries are checked per entry** (`regowner.check`, after `_card_hits` finds the card is its own or only the fallback card remains, so
  overlapping cards don't help): tables whose top-level array-of-tables entries carry `expert` / `owner` with an expert id (swscan's owner =
  "Gideon" doesn't count); the known capabilities / notify / services / records are also hard-coded in `regowner.OWNED_FILES` (judged even if
  broken / deleted, reconciled with the real repo). Before and after are compared as multisets of whole entries (normalized JSON, true ≠ 1 ≠ 1.0):
  every deleted / added / changed entry's ownership fields must all be the session itself; other top-level keys belong to gideon-dev; comments,
  blank lines and moving one's own entries don't count. Reordering others' entries counts (order decides tool-pick ties); `LOCKED_FIELDS`
  entries (services `replaces`) belong to gideon-dev; `FROZEN_FIELDS` (notify `evidence_paths`) may only take values registered before; ids
  clashing with others' are blocked.
- agent_uses / chain_exceptions entries are owned by their file's card: `agent-use-owner.md`.
- **The result after the change**: Write gives the full text; Edit / MultiEdit apply old_string to the current file (`regowner.after_text`; not
  found / not unique = undecidable -> blocked, ⛔ never guessing how the tool would match); shell / Codex patch writes whose content can't be seen
  -> blocked with a pointer to Edit / Write; a result that isn't valid TOML, or a current file that can't be read, is blocked too. Qwen has no
  agent_type, so even when dispatched it's an unknown expert and owned entries aren't its own anyway.
- Hard links: writing an outside hard link to `config/experts.toml` would bypass path checks -> domain dev sessions may not write any regular file
  with multiple links (`devmode.hardlinked`); creating a link and writing in the same command makes the link source a write target too
  (`bashwrite._hardlink_sources`: `ln`, `cp -l / -s`, `rsync --link-dest`, `link`); a target with the same inode as the identity file actually read
  is blocked (`devmode.same_as_identity`). Symlinks are resolved by `_repo_rel`.
- Tightening only: files whose card belongs to someone else (`records.toml` to logship, `env_registry.toml` to push-gate) are still blocked by card.

## Known unrecognized cases (backstopped elsewhere)

pre-bash recognizes write targets on a best-effort basis: writes by script files (`python x.py`) and `git -C $var` aren't recognized -- the backstop
is dispatch verification of ownership on the landed diff (`expert-dev-landcheck.md`). Forging role records under `.rules-gate` is blocked
(`agent-hook-inputs.md`); a sub-agent editing them via a script is a known gap.

## Measured

See progress.md: real `hook pre-write|pre-bash` on server fed with Claude-shaped payloads.
