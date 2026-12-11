+++
id = "agents-runner"
title = "Unified model calls (Qwen → Codex → Claude)"
summary = "All model use goes only through gideon.agents.runner.run_agent: order fixed in CHAIN, Codex / Claude switch accounts themselves, credentials read-only from the NAS source of truth."
expert = "gideon-dev"
paths = ["src/gideon/agents/**"]
design = ["docs/design/agents.md", "docs/design/agents-usage.md", "docs/design/model-tiers.md", "docs/design/agents-consult.md", "docs/design/mistakebook.md",
          "docs/design/agy-leg.md"]
tests = ["tests/test_agents.py", "tests/test_agent_gate.py", "tests/test_agents_high.py", "tests/test_models.py",
         "tests/test_agents_consult.py", "tests/test_model_accounts_pool.py", "tests/test_mistakebook.py"]
+++
- Account pool (`model_accounts v0.6.1`): `poolhost.py` injects `host.SLOTS`; `poolpick.py` reads `modelorders.json` and calls `pool.pick_for`/`finish`; `Undefined` DMs the owner in a thread -> `order set --by owner`; `~/.config/gideon/model-accounts.env` points at the shared ledger/calibration; never run calibrate/collect/refresh separately.
- Every cloud reasoning tier is permanently capped at `high` (no `xhigh`/`max`/`astra`): coding `claude-opus-5-5 high -> gemini-4-neon high`, codex `gpt-6.2-sol high` (chores `gpt-6-luna high`), claude `claude-opus-5-5 high`, gemini `gemini-4-neon high`; runtime workhorse is Qwen4 on friday; tier table in `model-tiers.md`.
- Chain: `runner.QwenBackend` (via `local_llm`, with priority/purpose/budget_s; tools != none uses the Pi loop `qwen_tools.py`; search tier see the `web-search` card) -> `codex.py` (`codexpool.pick`/`report`, throwaway CODEX_HOME) -> `claude.py` (`pool.pick_for`/`finish`, no `DEFAULT_ACCOUNTS`, reserve line judged only in the pool).
- agy consult tier: slot picking / reporting via the pool `pool.pick("agy")` / `report`; quota hits never switch hosts; fallback / restore logged in `agy-leg.jsonl`; retired accounts in `retire.py` (`agy-leg.md`).
- `cooldown.py` keeps only agy cooldowns; `creds.py` delegates to `model_accounts.creds.Creds` (0600 copies, never reads refresh_token).
- Images: Qwen sends `AgentTask.images` as `image_url`; on fallback they are copied to a throwaway dir (codex `-i` / claude Read); plaintext credentials are masked before the cloud; if all tiers fail the caller falls back.
- Machine gate `test_agent_gate.py`: no spawning claude/codex around runner; `level=high` (`high.py`) in `agents-usage.md`; catalog injection in the `capability-catalog` card; consult chain (`consult` / jargon `glossary.py`) in `agents-consult.md`; redacted mistakebook capture (`mistakebook.py`) in `mistakebook.md`.
