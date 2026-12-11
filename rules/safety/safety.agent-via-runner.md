+++
id = "safety.agent-via-runner"
title = "All LLM / agent use goes through the runner: Qwen -> Codex -> Claude"
trigger = "global"
enforcement = "machine"
enforced_by = ["src/gideon/agents/runner.py", "tests/test_agent_gate.py"]
summary = "Model or agent use only via gideon.agents.runner.run_agent (or bin/gideon agent run), which owns order, account rotation and auth; ⛔ never start claude / codex at a call site."
+++
- Order in `runner.CHAIN`: Qwen (skipped if absent) -> Codex (Synology access_token only, ⛔ no refresh tokens) -> `claude -p` (rotates on rate limits). Exceptions need owner sign-off in `chain_exceptions.toml`.
- Gideon's own account layer: ⛔ no `codex_auto` / `account-failover` / dev-harness `~/.<account>/`; credentials only via `gideon.agents.creds`.
- Tasks declare `expect` (json keys or `marker`); invalid output drops a tier; read-only by default; `ok = False` needs a caller fallback, ⛔ never swallowed (`docs/design/agents.md`).
