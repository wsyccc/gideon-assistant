+++
id = "gateway"
title = "Everyday assistant gateway (Qwen)"
summary = "gideon ask: the LLM only picks tools and fills arguments; execution always goes through the executor; only enabled capabilities are exposed."
expert = "gideon"
paths = ["src/gideon/gateway/agent.py", "src/gideon/gateway/tools.py", "src/gideon/gateway/llm.py",
         "src/gideon/gateway/__init__.py", "src/gideon/gateway/readtools.py", "src/gideon/gateway/escalate.py", "src/gideon/gateway/slim.py"]
design = ["docs/design/gateway.md", "docs/design/deals-kb-gate.md"]
tests = ["tests/test_gateway.py"]
+++
- `tools.py` turns the registry into OpenAI-compatible tools; `agent.py` runs one conversation turn; `llm.py` is a thin adapter over the `local_llm` library Client (pinned tag v0.1.0): every call carries priority/purpose/budget, thinking tiers come from caps, usage goes to llm_usage.jsonl. Config: `~/.config/gideon/gateway.toml`.
- Decisions live in code: unknown tool / missing arguments -> the assistant asks; it never guesses.
- `gideon ask` only calls `enabled` capabilities. `say.py` in the same directory (`bin/gideon say`) is a separate card:
  it dispatches expert sessions, not capabilities (see the `say` card); change their rules separately.
- Only when `gap_reporter` is passed does the `report_capability_gap` tool appear (`feishu-bot` card); a reply containing "这个我还不会" (can't do this yet) without a reported gap is recorded by code.
- Look before concluding: `readtools.py` gives system threads read-only tools (allowlisted evidence files via `read_evidence_file`, allowlisted read-only commands via `run_readonly`; no writes). Reporting a gap / saying "can't do it yet" without trying any tool -> bounced once so it looks first. `escalate.py`: repeated question / pushback / follow-up after "can't do it yet" -> escalate to Qwen xhigh (shared by system threads and Elsa). Evidence files are registered per category in `notify.toml` `evidence_paths` and recorded in `notify_ctx`.
- System-thread context: `notify_ctx` stores the notification body (after `scrub_for_cloud`, truncated to 1500 chars) and feeds the thread prompt; every non-conversational `notify.toml` category registers `evidence_paths` (netsec.* -> latest.json / cache / reports, ...), enforced by `test_every_system_category_registers_evidence_paths`. Read-only tool `probe_upstream` (HEAD only, public https, no redirects, no credentials; reads Last-Modified to detect a late upstream release).
- Output gate: a reply body with `<tool_call>` / `<function=` / `"tool_calls":` traces (`agent.leaks_tool_call`) is not sent; it is retried, and a second leak degrades to `LEAK_FALLBACK`; `bot.say` is the backstop. Prompt rule 6: for school events, query the school tools first. Looping turns (>=5 rounds or timeout) and clean positive samples are logged to the scrubbed mistake book (`mistakebook.md`).
- Missing-link bounce: see `answer-card.md`.
