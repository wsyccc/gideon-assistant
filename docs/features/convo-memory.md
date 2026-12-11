+++
id = "convo-memory"
title = "Elsa / system bot conversation memory (NAS archive + rolling summary)"
summary = "Each Lark thread turn / tool result is archived to the NAS convo_* tables; older turns are compressed by a local model into a rolling summary + key facts; the prompt carries only the summary + recent turns + old snippets / cross-thread facts retrieved for the question; corrections void facts."
expert = "gideon-dev"
paths = ["src/gideon/gateway/convomem.py", "src/gideon/dev/backlog_sql/0017_convo_memory.sql"]
design = ["docs/design/convo-memory.md"]
tests = ["tests/test_convomem.py"]
+++
- All criteria live in `convomem.py` and its tests; the bot side has only three hooks (`bot.memory_for` / `remember` / `build_context`, see the `feishu-bot` card); if the DB / local model is unavailable, fall back to `slim.compress_history` and never block the reply.
- Family content uses only local Qwen (`llm.chat`) and local embeddings, never sent out; rows are never deleted, corrections only set `convo_fact.voided`.
- Total prompt length <= `PROMPT_BUDGET` (6000 chars): over budget, drop old snippets first, then facts; the summary and recent turns are kept last.
- Large tool results keep only a summary + archive id `tr-N`, full text via `Memory.tool_result`; `Reply.calls[*].result` from `agent.handle` feeds the archive.
- `Memory.add_fact`: school facts a family member confirms directly in conversation are stored immediately as cross-thread facts (no waiting for consolidation), read back after writing; usage in the `school-know` card.
