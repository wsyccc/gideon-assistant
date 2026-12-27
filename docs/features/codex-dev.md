+++
id = "codex-dev"
title = "Codex dev sessions (codex engine for dispatch / relay)"
summary = "dispatch picks the engine by the windows in engine_prefs.toml (inside: claude→agy→codex; after: agy→codex; card agy-dev); codex runs with its own CODEX_HOME, a managed account and one-shot credentials to pass the gates, and relay watches the rollout for rate limits."
expert = "gideon-dev"
paths = ["src/gideon/dev/devengine.py", "src/gideon/dev/codexdev.py", "src/gideon/dev/devcred.py", "src/gideon/dev/codexgate.py"]
design = ["docs/design/codex-dev.md"]
tests = ["tests/test_codex_dev.py"]
+++
- Engine choice lives only in `devengine.choose`: auto / ops follow the `order_for` segments of `engine_prefs.toml` (claude first inside the window, agy first after it), `skip` = engines that already hit quota on this item (switching legs); the Claude weekly quota is only recorded as a fact; every choice is logged as `engine_choice` (`agy-dev.md`).
- Pool unreachable (`classify` returns unknown): `_classify` reports a FATAL candidate (`pool_unknown`, `fatal_hint` = local FATAL_RE hit), not straight TRANSIENT, so relay's `UNKNOWN_FATAL_MAX` count applies.
- `codexdev.CodexSession` / `CodexSessionAuth`: cloud reasoning tier capped at `high` (`xhigh`/`max`/`astra` forbidden); account pick / switch via the pool's `pick_family` / `report_outcome` (`agents/poolcodex.py`).
- Identity lives only in `devcred.identity`: env token `GIDEON_DEV_CRED` + a 0600 credential file in the state dir, both must match, worktree = this repo root (linked worktree) and not expired. `hooks.expert_of` / `dev_expert_of` consult it only when there is no `agent_type`. Interactive Codex without a token → still blocked as the main session.
- `codexdev.CodexSession`: CODEX_HOME is stable across resumes; `prepare` / `trust_hooks` write this session's hook trusted_hash and read it back (only approves the main clone's hooks.json, one retry if unreadable, the read-back checks by matcher that codex-pre catches apply_patch / Bash and codex-post; otherwise no start / resume blocks); each round symlinks / removes the pool-delivered auth.json; `--dangerously-bypass-hook-trust` only on the launcher (second line of defence), `thread.started` is stored in `codex.json`, the rollout is classified ENDED / LIMITED / AUTH / FATAL / TRANSIENT / ACTIVE.
- ⛔ Do not change the SessionStart / PreToolUse entries in `.codex/hooks.json` (that invalidates the trusted hash). Newly added PostToolUse / Stop entries are silently skipped by interactive codex on machines where they are not trusted (check with `codex-hooks status`).
- `codexgate.STOP_REASON` wrap-up order: push, read back `landed HEAD`, then `backlog done` (done checks the commit is on main).
- `run_round` killed by SIGILL reports 132 (⛔ not -4: relay's credential sentinel), handled by `Relay.binary_fault` (`codex-binary-guard.md`).
