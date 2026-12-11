+++
id = "coordinator"
title = "System-bot coordinator (backlog / dispatch queue / root-cause analysis)"
summary = "The Gideon system bot acts like the main session: shows the backlog, dispatches by index, pauses/resumes auto-dispatch, and answers \"why\" with a strong-model analysis; it files and enqueues an item only after confirmation and reports back in the original thread."
expert = "gideon-dev"
paths = ["src/gideon/coord/**", "src/gideon/connectors/coord.py"]
design = ["docs/design/coordinator.md"]
tests = ["tests/test_coord.py", "services/feishu_bot/test_coordbot.py"]
+++
- Intents are recognized by `coordbot` regexes; the model only does the "why" analysis (Codex -> Claude). ⛔ Nothing is filed or enqueued without confirmation.
- Queue source of truth = `dispatch.order_ids()` + drain, implemented only in `coord.ops`; authorization-type items are filed but never enqueued.
- Tests under services/ bring their own `GIDEON_STATE_DIR` isolation fixture. ⛔ Never write real dispatch state.
- The `expert` argument of backlog.add is first normalized through `resolve_expert` (alias resolution).
