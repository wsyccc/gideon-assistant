+++
id = "agent-use-registry"
title = "Agent call-site registry (code first, agent as fallback)"
summary = "Every call to gideon.agents.runner.run_agent must be registered in config/agent_uses.toml with code_part/agent_part/why_not_code/output_check/fallback; unregistered or too-short fields turn tests red, and commits adding a call site must carry Agent-Use: <id>."
expert = "gideon-dev"
paths = ["src/gideon/dev/agentuse.py", "config/agent_uses.toml",
         "src/gideon/dev/chainuse.py", "config/chain_exceptions.toml"]
design = ["docs/design/agent-use-registry.md", "docs/design/agent-use-owner.md"]
tests = ["tests/test_agent_uses.py", "tests/test_commit_hygiene.py", "tests/test_chainuse.py"]
+++
- `agentuse.call_sites()`: AST scan of `src/` and `services/` for `Call`s whose name contains `run_agent` (covering aliases /
  module prefixes), unioned with `DIRECT_BYPASS_FILES` (legacy files like `alex_agent.py` that were justified in
  `tests/test_agent_gate.py::ALLOW` for bypassing the runner but still hand a whole flow to an agent -- the two gates cover different problems, both must pass).
- Any field shorter than 10 chars after trimming counts as boilerplate; an entry pointing at a missing file, or whose call
  site the scanner can no longer find (stale entry), is a red condition in `tests/test_agent_uses.py::problems()`.
- Commit gate `commitgate.agent_use_problems`: when a staged `.py` file gains its first call site (comparing `git show :path`
  with `git show HEAD:path`) the commit message must carry `Agent-Use: <id>`, with a registered id and valid fields; ⛔ no `n/a`
  escape hatch (unlike Tests:/Docs-Sync: -- the question is "should this step use an agent", not "no time to add it").
- Who may edit: entries resolve `file` -> feature card -> expert (`regowner.FILE_OWNED`); domain sessions register their own
  call sites / cloud_first; qwen_first belongs to gideon-dev; `approved` is checked by code for Alex + date + 「quote」; `KNOWN_DEV` hard-codes only gideon-dev's call sites.
- The `dev-review` prompt also checks whether new agent calls could be code (a soft judgment; the two machine gates above do the real blocking).
- Pitfall: the scanner only sees call sites whose variable name contains the `run_agent` substring; renaming it to something
  without that substring hides it and the registry drifts from the code -- double-check with `git grep agents.runner`.
