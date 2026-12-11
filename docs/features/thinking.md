+++
id = "thinking"
title = "Local-model thinking-effort policy"
summary = "Code picks the thinking effort: instant read-only short questions off, interactive work WORK=medium, background BATCH=high, follow-ups / dissatisfaction xhigh; levels the server doesn't support step down per caps with a warning."
expert = "gideon-dev"
paths = ["src/gideon/gateway/thinking.py"]
design = ["docs/design/gateway.md"]
tests = ["tests/test_thinking.py"]
+++
- The level is decided only in `decide()` (the model never picks): instant read-only off; drafting / diagnosis / multi-step / unsure medium; repeated follow-up / dissatisfaction / level=high xhigh. Every decision logs level + reason.
- Levels minimal / low / medium / high / xhigh (`VALID`); `fit` steps down to the highest level the server caps support and warns, never up (Inkling supports all five; the old Qwen had no high -> medium). Unknown level names raise ValueError.
- `WORK` (someone waiting: Elsa default / drafting, runner interactive jobs, Pi tool loop) = medium; `BATCH` (runner background tool-less default, `runner.think_for`) = high. Measurements in `docs/design/local-model-eval.md`.
- Call sites: `services/feishu_bot/bot.py` (via `escalate.EffortLLM`) and `llm.thinking_for`.
- Drafting / editing / translating / replying (`is_writing`, task type judged in code) -> WORK, and repeated follow-ups don't raise it to xhigh; only pushback / level=high do.
- Thinking tokens count toward max_tokens: `llm.THINK_TOKENS[level]` is added to the answer budget and shrunk to fit the remaining window (`LocalLLM.max_tokens_for`, gateway card).
