+++
id = "safety.agent-via-runner"
title = "All LLM / agent use goes through the runner; accounts belong to the pool"
trigger = "global"
enforcement = "machine"
enforced_by = ["src/gideon/agents/runner.py", "tests/test_agent_gate.py", "tests/test_pool_boundary.py"]
summary = "Models only via runner.run_agent; vendor and order are Gideon config, accounts belong to the pool; ⛔ never start claude / codex at a call site, rotate accounts or record cooldowns."
+++
- Vendor / model / order belong to Gideon, only in the runner and config: Qwen → Codex → agy → Claude (`runner.CHAIN`), review chain `engine_prefs.toml [dev_review]`; exceptions need Alex's sign-off, registered as cloud_first (`chain_exceptions.toml`).
- Accounts belong to the pool: picking, rate-limit cooldown, quota and credential delivery are its job; Gideon only asks `poolclient` for an account and reports the outcome. ⛔ No local cooldown / rotation / rate-limit word lists, no reading account credential files, no `codex_auto` / `account-failover`, no reading dev-harness `~/.<account>/`, no separate account for a feature.
- Tasks declare `expect` (`expect=json` with required keys, or `marker`); invalid output drops a tier; read-only by default.
- All tiers failing = `ok = False`: the caller needs a fallback, ⛔ never swallowed. Exceptions go into ALLOW in `tests/test_agent_gate.py`.
