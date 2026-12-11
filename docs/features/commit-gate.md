+++
id = "commit-gate"
title = "Commit gate and mutation probe"
summary = "commit-msg: code changes need tests, behaviour changes need design-doc sync (matched via feature cards), matching cards need receipts, no sweeping in paths changed by other sessions; mutate proves tests have teeth."
expert = "gideon-dev"
paths = ["src/gideon/dev/commitgate.py", "src/gideon/dev/claims.py", "src/gideon/dev/mutate.py", "githooks/**"]
design = ["docs/dev/planning.md", "docs/design/machine-gate.md", "docs/design/expert-gate.md"]
tests = ["tests/test_planning_tools.py", "tests/test_features.py", "tests/test_commit_hygiene.py"]
+++
- Escape hatches `Tests: n/a — reason` / `Docs-Sync: n/a — reason` (>= 6 chars) are logged to waivers.log; card receipts have no escape hatch, just read the card.
- The receipt session is GIDEON_SESSION / the Claude / agy session id (`agyproc`); with none, any session's receipt counts.
- pre-push runs the full suite (hold gate and local serial lock: `push-gate` card; first unset `git rev-parse --local-env-vars`: when pushing from a worktree git exports GIT_DIR, which would make temp repos in tests operate on this repo); ⛔ never --no-verify.
- Commit hygiene: hook-allowed writes and backlog commands record claims (`.rules-gate/claims/<session>.json`); if the latest claim on a staged path belongs to another session -> blocked, correct path `git restore --staged`; post-commit clears claims; commits by a human in a terminal aren't checked.
- `githooks/pre-commit` (`machinegate.precommit_check`): the main worktree (not dispatch's linked worktrees) on non-dev machines may not commit locally -- channel-independent, it catches manual `git commit` that bypasses the three CLIs' hooks; worktree commits are unaffected.
- Review debt (`dev-review` card / `review.py`): after the commit is allowed (ordered after the earlier gates) it checks whether staged code files are covered by an adversarial-review record saved by `bin/gideon-dev review`; if not, it creates / extends a review-debt backlog item; ⛔ never blocks the commit; the whole step is wrapped in `except Exception`, any surprise only prints a warning.
- Owning-expert gate (`expert_ownership_problems`): touching capability / feature-card / service registrations checks that
  `expert`/`owner` are ids registered in `config/experts.toml` (the three are independent); otherwise blocked (register new experts first:
  `docs/dev/add-expert.md`).
- Agent gate (`agent-use-registry` card): new calls carry `Agent-Use: <id>`; new direct Qwen calls / degraded orders must be registered in `chain_exceptions.toml`; ⛔ no escape hatch.
- Knowledge sync gate (`knowledge_sync_problems`): see the `expert-gate` card; also honours `claims` (cache writes record claims), details in the
  `knowledge-db` card.
- Committing on behalf: see the main-session design.
- Credential gate: `credgate.py` (see the `secret-store` card), ⛔ no escape hatch.
