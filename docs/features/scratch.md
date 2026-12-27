+++
id = "scratch"
title = "Scratch on the external disk (main disk is for software only)"
summary = "friday's dispatch worktrees, session TMPDIR, pytest temp dirs, mutate output and caches go to the external disk /Volumes/Models/gideon; disk unavailable = no dispatch and one alert, ⛔ no fallback to the main disk; new temp files on the main disk are checked before and after dispatch."
expert = "gideon-dev"
paths = ["src/gideon/dev/scratch.py", "tests/test_scratch.py"]
design = ["docs/design/scratch.md"]
tests = ["tests/test_scratch.py"]
+++
- The location is configured only in `scratch_root` (friday) of `config/machines.toml`; unregistered machines behave as before; criteria in `scratch.py` (probes have a hard timeout, a hang = `hung`).
- Hooks: `dispatch.worktree_dir` / `_preflight` / `tick` / `_audited`, `relay.child_env`, `mutate.probe`, repo-root `conftest.py` (a temp dir per process, removed at the end), `tests/pgtmp.py` (pgdb drops databases after tests).
- `bin/gideon-dev scratch status|audit|sweep [--apply]`; which state dirs move, and the write analysis of one PG test round, are in the design doc.
