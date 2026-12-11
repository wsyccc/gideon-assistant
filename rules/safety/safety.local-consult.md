+++
id = "safety.local-consult"
title = "Local model consults when unsure, ⛔ never outsources the whole job"
trigger = "path"
paths = ["config/agent_uses.toml", "config/chain_exceptions.toml"]   # read by whoever writes / registers model call sites; runner changes go via the agents-runner card
enforcement = "machine"
enforced_by = ["src/gideon/agents/consult.py", "src/gideon/agents/runner.py", "tests/test_agents_consult.py"]
summary = "Runner's Qwen tier gives tool-less jobs a consult tool by default: on unknown jargon (glossary first), confusing material, failed search or low confidence, ask Codex → agy → Claude for one piece and continue; ⛔ outsourcing the whole job; over the cap the whole job escalates."
+++
- Design decision: when the local model cannot resolve jargon, confusing material or facts its web search cannot find, it may ask Codex, agy or Claude to clarify or search. Paired with "use the local model wherever possible".
- All decisions live in code (`consult.py`): four kinds, outsourcing rejected by code, glossary lookup first / learned terms written back, per-job cap, timeouts, scrub before sending; when the local model spins into truncation or dumps unclear items into `unsure`, runner pushes it to consult once.
- Writing a call site: consult is on by default; turning it off (`consults=0`) requires a reason at the call site. Pi tool tiers / search tier do not have it yet. Design doc: `docs/design/agents-consult.md`.
