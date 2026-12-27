+++
id = "coordinator"
title = "System-bot coordinator (backlog / dispatch queue / root-cause analysis)"
summary = "The Gideon system bot acts like the main session: shows the backlog, dispatches by index, pauses/resumes auto-dispatch, and answers \"why\" with a strong-model analysis; it files and enqueues an item only after confirmation and reports back in the original thread."
expert = "gideon-dev"
paths = ["src/gideon/coord/**", "src/gideon/connectors/coord.py", "src/gideon/dev/backlogdedup.py"]
design = ["docs/design/coordinator.md", "docs/design/coordinator-graphs.md", "docs/design/backlog-dedup.md"]
tests = ["tests/test_coord.py", "services/feishu_bot/test_coordbot.py", "tests/test_backlog_dedup.py", "tests/test_backlog_single_entry.py"]
+++
- Intents are recognized by `coordbot` regexes; the model only does the "why" analysis (Codex -> Claude). ⛔ Nothing is filed or enqueued without confirmation.
- Queue source of truth = `dispatch.order_ids()` + drain (in the gideon DB, read directly from any machine, no forwarding to the dispatcher), implemented only in `coord.ops`; authorization-type items are filed but never enqueued.
- Tests under services/ bring their own `GIDEON_STATE_DIR` isolation fixture. ⛔ Never write real dispatch state.
- The `expert` argument of backlog.add is first normalized through `resolve_expert` (alias resolution).
- Items are filed only through `filing.file` (dedup first; ⛔ no direct `Backlog.add` elsewhere), see `backlog-dedup.md`.
- `queue.add` takes optional `only_open` (used by the decision card's "do"): status is read inside the queue lock and non-open items are recorded as skipped, not enqueued.
