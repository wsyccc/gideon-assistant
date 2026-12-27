+++
id = "ask"
title = "Delegate to an expert session (bin/gideon-dev ask)"
summary = "Synchronously runs agy / claude -p --agent <expert> at the repo root (--engine; auto splits by the engine_prefs.toml time window); the result is saved to <state dir>/ask/<id>.md and printed. Operations blocked by the domain coordination gate are delegated this way."
expert = "gideon-dev"
paths = ["src/gideon/dev/ask.py", "src/gideon/dev/knowledgereceipt.py"]
design = ["docs/design/ask.md"]
tests = ["tests/test_ask.py", "tests/test_knowledgereceipt.py"]
+++
- `ask(expert, task, ...)`: checks `expert` is registered in `config/experts.toml`; runs `claude -p --agent <expert>`
  (bypasses `gideon.agents.runner` -- this is an expert **session**, like `dispatch.py`; listed in `ALLOW` of `tests/test_agent_gate.py`).
- Accounts: all from the account pool flow (`AskAuth`: `flow_start` takes a ticket; rate limit / auth failure is reported
  with `flow_report`, the pool cools it and returns a new one; ⛔ no local account order / credentials / cooldowns), with
  its own Claude config dir (`claude-home/ask/<account>`), never dispatch's `claude-home/dispatch`. Single synchronous Q&A;
  no relay idle-nudge loop.
- No session is started if the agy dev-session model (tier `agy.dev`) can't be read; Claude sessions don't pass `--model` yet.
- `engine` auto / agy / claude (Python default claude); auto splits by the `engine_prefs.toml` window (claude first inside
  it, agy first after), falls back to the other only if nothing was done; a failure after running is ⛔ not rerun;
  non-empty `tools` uses claude only. Manual: `agy-dev-ops.md`.
- "The whole output is one rate-limit / auth banner" (stdout with rc=0) is judged by the pool's `classify_text`, asked only
  for single-line output without Chinese (`pool-judge-transcript.md`).
- Result: success saves `<state dir>/ask/<id>.md` (expert / time / task / verbatim answer) and returns `AskResult.path`;
  failure (unregistered expert / no claude / no usable account / all accounts tried) returns only `detail`, nothing saved.
- CLI: `bin/gideon-dev ask <expert> --task-file F [--timeout SEC] [--claude-bin NAME]` prints the answer to stdout and
  the saved path to stderr; on failure prints `detail` to stderr and exits 1.
