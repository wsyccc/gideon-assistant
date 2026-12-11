+++
id = "deals-kb"
title = "Deals knowledge base: offer store, validity, Elsa query and exit gate"
summary = "Offers on the NAS (multi-source merge, history), catalog config/deals_kb.toml; daily expired / stale marking, re-judged on read; Elsa answers only via deals.search, exit checked by code."
expert = "gideon-deals"
paths = ["src/gideon/deals/[!bejmr]*.py", "src/gideon/connectors/deals.py", "services/deals_kb/[!bijm]*.py", "config/deals_[kps]*.toml", "src/gideon/dev/backlog_sql/002[467]_deals_*.sql"]
design = ["docs/design/deals-kb.md", "docs/design/deals-node-page.md", "docs/design/deals-node-page-check.md", "docs/design/deals-kb-gate.md", "docs/design/deals-live.md", "docs/design/deals-live-search.md", "docs/design/deals-answer.md", "docs/design/deals-scrub.md", "docs/design/deals-portals.md"]
tests = ["tests/test_deals_kb.py", "tests/test_deals_nodepage.py", "tests/test_deals_gate.py", "services/feishu_bot/test_deals_bot.py", "tests/test_deals_live.py", "tests/test_deals_portals.py"]
+++
- Only write entry `kb.KB.put` (key merge, optimistic lock, read-back; `UnknownWrite` -> never rerun). Status only from `kb.derive`; read-side `effective` only downgrades.
- Future-start offers are listed as valid but must show the start date and never claim "available now"; start after end after merge -> rejected.
- `deals-kb-sweep`: mark expired / stale, rewrite code summaries; model summaries (`deals-node-page.md`) land only after checks, served only on hash match.
- `deals.search`: catalog -> node summary -> items, drill down offer=O<n>; `answer` built by `gate.render`.
- Exit gate `gate.problem`: one rejection -> code answer; rewrites use the same checks; no escalation / tool-less cloud fallback; scope `catalog.is_deals_question`.
- Amounts checked with units; contract / fee terms against source clauses.
- Unanswered -> background live search (`live.py`, `deals-live-search.md`); format `deals-answer.md`.
- See also `deals-extract`, `deals-portals.md`, `deals-methods`.
