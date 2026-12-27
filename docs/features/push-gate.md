+++
id = "push-gate"
title = "Push kit: landed closure check, pre-push serial lock, push-hold"
summary = "Closure counts only \"the commit is on origin/main\" (landed; rc 2 = undecidable); pre-push full runs from multiple local sessions queue instead of running in parallel; commits Alex said not to push yet are blocked by pre-push."
expert = "gideon-dev"
paths = ["src/gideon/dev/pushgate.py", "src/gideon/dev/donelanded.py", "src/gideon/dev/envreg.py", "config/env_registry.toml"]
design = ["docs/design/push-gate.md", "docs/design/done-landed.md", "docs/design/machine-gate.md"]
tests = ["tests/test_pushgate.py", "tests/test_donelanded.py", "tests/test_dispatch.py"]
+++
- All criteria live in `pushgate.py`; `githooks/pre-push` only reads the ref list, clears repo-level git variables and hands off to `bin/gideon-dev prepush`.
- landed: unknown beats not-landed; ⛔ undecidable must never be treated as not pushed and pushed again; dispatch verification uses the same check (`check_landed`).
- `backlog done` checks commits (`donelanded.py`): the commit id in evidence is in origin/main; in the item's own linked worktree (not ops) HEAD must also be pushed and tracked files unchanged; after a rebase it matches by subject + author time + line counts / patch-id and swaps the id; with no commit id, write "no code commit"; can't tell → rejected (`done-landed.md`).
- Lock: if the wait limit is reached it doesn't run, rc 75; ⛔ never degrades to parallel, no switch to disable the lock; the wait limit is derived from one full run, don't hard-code a small constant.
- hold: the ledger lives in git-common-dir (shared by all worktrees) and decides by range + patch-id whether this push would newly send a held commit; undecidable always blocks; no --force.
- Env registry gate (`envreg.py`, runs before the hold gate): scans new code lines being pushed for new env keys; keys not registered in `config/env_registry.toml` (name, purpose, example, consequence if unset, manual steps) block the push (rc 4) and print an entry skeleton; the escape hatch `GIDEON_ENV_REGISTRY_ALLOW` leaves a trail.
- Gate self-hardening kit (`gate-hardening` card): right after the env registry gate and before the hold gate, runs the three ratchets (exemptions / rule strength / fixture list, `gatecheck.py`); after the full suite is green it re-checks that enforced_by really ran (`enforcedrun.py`).
- Full suite red: first report which tree it ran in (path / branch / HEAD / dirty); a dirty worktree -> a clean copy of HEAD is created (sibling dir) and re-run for diagnosis, ⛔ diagnosis never changes the verdict, errors fail open.
