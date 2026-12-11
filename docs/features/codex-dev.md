+++
id = "codex-dev"
title = "Codex dev sessions (codex engine for dispatch / relay)"
summary = "dispatch picks the engine by Claude weekly quota or explicit choice; a codex session runs codex exec with its own CODEX_HOME and a managed account, one-shot credentials (env + file) let the hooks recognize it as a dev session, PostToolUse records read receipts, Stop wraps up, relay reads the rollout to watch for rate limits."
expert = "gideon-dev"
paths = ["src/gideon/dev/devengine.py", "src/gideon/dev/codexdev.py", "src/gideon/dev/devcred.py", "src/gideon/dev/codexgate.py"]
design = ["docs/design/codex-dev.md"]
tests = ["tests/test_codex_dev.py"]
+++
- Engine choice lives only in `devengine.choose`: auto reads the account-pool board `quotaboard.load` first (trusts only the pool's `reserved` / exhausted flags; `used_pct=None` is not 0; ⛔ no local comparison against 90). All reserved/exhausted or all cooling down → codex; ops tasks go to claude only; every choice is logged as `engine_choice`.
- `codexdev.CodexSession` / `CodexSessionAuth`: cloud reasoning tier capped at `high` (`xhigh`/`max`/`astra` forbidden); account switching is delegated to `model_accounts.codexpool.pick`/`report`.
- Identity lives only in `devcred.identity`: env token `GIDEON_DEV_CRED` + a 0600 credential file in the state dir, both must match, worktree = this repo root (linked worktree) and not expired. `hooks.expert_of` / `dev_expert_of` consult it only when there is no `agent_type`. Interactive Codex without a token → still blocked as the main session.
- `codexdev.CodexSession`: CODEX_HOME is stable across resumes, managed auth.json is written / removed each round, `--dangerously-bypass-hook-trust` is passed only by the launcher, `thread.started` is stored in `codex.json`, the rollout is classified ENDED / LIMITED / AUTH / FATAL / TRANSIENT / ACTIVE.
- ⛔ Do not change the SessionStart / PreToolUse entries in `.codex/hooks.json` (that invalidates the trusted hash). Newly added PostToolUse / Stop entries are silently skipped by interactive codex on machines where they are not trusted (check with `codex-hooks status`).
