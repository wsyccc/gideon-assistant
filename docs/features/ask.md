+++
id = "ask"
title = "Delegate to an expert session (bin/gideon-dev ask)"
summary = "Synchronously runs claude -p --agent <expert> at the repo root; the result is saved to <state dir>/ask/<id>.md and printed. Operations blocked by the domain coordination gate are delegated this way."
expert = "gideon-dev"
paths = ["src/gideon/dev/ask.py", "src/gideon/dev/knowledgereceipt.py"]
design = ["docs/design/ask.md"]
tests = ["tests/test_ask.py", "tests/test_knowledgereceipt.py"]
+++
- `ask(expert, task, ...)`: checks `expert` is registered in `config/experts.toml`; runs `claude -p --agent <expert>`
  (bypasses `gideon.agents.runner` -- this is an expert **session**, like `dispatch.py`; listed in `ALLOW` of `tests/test_agent_gate.py`).
- Account switching: same source of truth / cooldowns as runner tier 3 (`agents.claude.ClaudeBackend`:
  `account_order` / `Creds` / `Cooldowns`), with its own Claude config dir (`claude-home/ask/<account>`), never
  dispatch's `claude-home/dispatch`. Single synchronous Q&A; no relay idle-nudge loop.
- Result: success saves `<state dir>/ask/<id>.md` (expert / time / task / verbatim answer) and returns `AskResult.path`;
  failure (unregistered expert / no claude / no usable account / all accounts tried) returns only `detail`, nothing saved.
- CLI: `bin/gideon-dev ask <expert> --task-file F [--timeout SEC] [--claude-bin NAME]` prints the answer to stdout and
  the saved path to stderr; on failure prints `detail` to stderr and exits 1.
