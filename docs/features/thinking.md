+++
id = "thinking"
title = "Qwen thinking-effort policy"
summary = "Code picks the thinking effort: at least medium (⛔ no off / minimal / low); instant read-only short questions and work WORK=medium, background BATCH=high, follow-ups / dissatisfaction xhigh; levels the server doesn't support step down then up per caps with a warning."
expert = "gideon-dev"
paths = ["src/gideon/gateway/thinking.py"]
design = ["docs/design/gateway.md"]
tests = ["tests/test_thinking.py"]
+++
- The level is decided only in `decide()` (⛔ the model never picks): instant read-only / drafting / diagnosis / multi-step / unsure medium (instant queries are no longer off), multiple intents (operation + backlog / rule, `is_multi_intent`) high, repeated follow-up / dissatisfaction / level=high xhigh; every decision logs level + reason.
- Levels medium / high / xhigh (`VALID`); ⛔ off / minimal / low: `normalize` raises ValueError, `AgentTask.think` errors on construction, `LocalLLM.chat` without effort = medium (`thinking_for` never returns None), websearch / Pi loop carry a level too; static check `tests/test_thinking.py::test_no_low_or_minimal_thinking_written_in_source` blocks writing `think="low"` again.
- `fit` first looks downward for the highest level the server caps accept (not below medium), else the nearest upward, and warns; no level ≥ medium accepted = `LookupError` (`thinking_for` turns it into LLMUnavailable, ⛔ never falls back to no thinking).
- `WORK` (someone waiting: Elsa default / drafting, runner interactive jobs, Pi tool loop) = medium; `BATCH` (runner background tool-less default, `runner.think_for`) = high. Measurements in `docs/design/local-model-eval.md`.
- Call sites: `services/feishu_bot/turnprompt.py` (via `escalate.EffortLLM`) and `llm.thinking_for`.
- Drafting / editing / translating / replying (`is_writing`, task type judged in code) → WORK, repeated follow-ups don't raise it to xhigh; only pushback / level=high do.
- Thinking tokens count toward max_tokens: `llm.THINK_TOKENS[level]` is added to the answer budget and shrunk to fit the remaining window (`LocalLLM.max_tokens_for`, gateway card).
