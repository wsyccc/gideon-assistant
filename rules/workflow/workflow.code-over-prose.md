+++
id = "workflow.code-over-prose"
title = "What code can decide is written as code"
trigger = "global"
enforcement = "machine"
enforced_by = ["tests/test_agent_uses.py"]
summary = "Routing, defaults, authorization, retries and completion criteria live in src/gideon/; docs explain why; no prompt-only agent constraints; call sites are registered (unregistered = red)."
+++
The owner's first principle: agent drift is prevented by code, not prose.

- Before adding a "remember to…" rule, ask whether it can be a test / validation / hook -> `enforcement = "machine"` with `enforced_by`.
- One source of truth per number (code); `run_agent` calls are registered in `config/agent_uses.toml` (`docs/design/agent-use-registry.md`).
