+++
id = "deals-methods"
title = "Deals methods / techniques KB (second knowledge base: play catalog, source conversations and feedback, scheduled review, Elsa read-only queries)"
summary = "Reusable plays (gift cards / MS / retention / point transfers) stored on the NAS in deals_method, catalog config/deals_methods.toml; Codex → agy → Claude distill them from source conversations (code verifies citations and verbatim quotes), status derived by code from feedback, reviewed daily; Elsa answers via deals.search with the same output gate as the offer KB."
expert = "gideon-deals"
paths = ["src/gideon/deals/m*.py", "services/deals_kb/methodctl.py", "config/deals_methods.toml", "src/gideon/dev/backlog_sql/0028_deals_*.sql"]
design = ["docs/design/deals-methods.md", "docs/design/deals-methods-flow.md"]
tests = ["tests/test_deals_methods.py", "tests/test_deals_mextract.py"]
+++
- Catalog `methods.load`: topic → channel, every topic has `other`; ids must not collide with offer KB categories; how broad `is_question` is: see the design doc (a lone 礼卡 "gift card" does not count).
- The only write entry is `MethodKB.put` (merge by key / method_id, sources deduped by link, optimistic lock, read-back; unclear `UnknownWrite` ⛔ never rerun).
- Status comes only from `methods.derive` over source conversations: latest effectiveness feedback says dead / cut → dead; not mentioned for over `review_days` → review; someone reported a ban / blacklist → risky (lower credibility); re-derived at read time, scheduled `sweep` persists it with evidence in history.
- Extraction `mextract`: `REVIEW_CHAIN` (Codex → agy → Claude; Qwen deliberately skipped), registered as `deals-methods` in `agent_uses`; code verifies citation numbers, amounts / dates in the cited passages, feedback quotes verbatim in that post.
- Queries go through `deals.search` (method question / node in the method catalog / `method=M<id>`), answer via `manswer.render`; output gate `gate.problem` recognizes 〔M<id>〕 references, per-line status rule `manswer.status_problem` (dead ones said plainly, active ones carry the conversation date).
