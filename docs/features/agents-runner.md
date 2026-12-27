+++
id = "agents-runner"
title = "Unified model calls (Qwen → Codex → agy → Claude)"
summary = "All model use goes through gideon.agents.runner.run_agent: order fixed in CHAIN; account pick / switch / credentials all via the pool interface."
expert = "gideon-dev"
paths = ["src/gideon/agents/**", "services/codex_binary_guard/**"]
design = ["docs/design/agents.md", "docs/design/agents-usage.md", "docs/design/model-tiers.md", "docs/design/agents-consult.md", "docs/design/mistakebook.md",
          "docs/design/agy-leg.md", "docs/design/codex-binary-guard.md", "docs/design/dispatch-claude-ticket.md",
          "docs/design/agents-high-graph.md", "docs/design/langgraph-ladder.md", "docs/design/pool-client.md", "docs/design/model-panel.md", "docs/design/openai-api.md"]
tests = ["tests/test_agents.py", "tests/test_agent_gate.py", "tests/test_agents_high.py", "tests/test_agents_high_graph.py", "tests/test_models.py",
         "tests/test_agents_consult.py", "tests/test_model_accounts_pool.py", "tests/test_mistakebook.py", "tests/test_mbquality.py",
         "tests/test_codexbin.py", "tests/test_agy_runner.py", "tests/test_agents_ladder.py", "tests/test_pool_client.py", "tests/test_pool_flow.py", "tests/test_pool_agy.py", "tests/test_pool_boundary.py", "tests/test_model_panel.py", "tests/test_openai_api.py"]
+++
- `poolclient.py` = the only pool MCP client; accounts belong to the pool, ordering to Gideon (`pool-client.md`).
- ⛔ import `model_accounts`. `poolpick.py` pool call-site structure `SITE_TIERS`, models read only from the tier table (`model-panel.md`); unregistered sites DM the owner.
- Every cloud reasoning tier is permanently capped at `high` (no `xhigh`/`max`/`astra`): tier table `model-tiers.md`.
- Chain: `openai_api` (gifted credit, `openai-api.md`) → `runner.QwenBackend` (via `local_llm`, with priority/purpose/budget_s; tools != none uses the Pi loop `qwen_tools.py`; search tier: `web-search` card) → `codex.py` (`poolcodex`) → `agy.py` (tool tiers local only) → `claude.py` (`pool.pick_for`/`finish`, reserve line judged only in the pool); `active_chain` orders it live.
- agy slot picking / switching via the pool flow (`poolagy`), fallback / restore logged in `agy-leg.jsonl`; reordering: `engine_prefs.toml` (`agy-leg.md`).
- `creds.py` only masks; `auth.json` is only symlinked.
- Images: Qwen sends `AgentTask.images` as `image_url`; on fallback copied to a throwaway dir (codex `-i` / agy read_file / claude Read); all failing → caller falls back.
- `test_agent_gate.py` forbids spawning claude/codex directly; `level=high`: `agents-usage.md`; catalog injection: `capability-catalog`; consult chain (`consult` / jargon `glossary.py`): `agents-consult.md`; self-healing subgraph `ladder.py`.
- codex SIGILL is not the account's fault: `codex-binary-guard.md`.
