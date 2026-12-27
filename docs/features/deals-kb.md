+++
id = "deals-kb"
title = "Deals knowledge base: offer store, validity, Elsa query and exit gate"
summary = "Offers on the NAS (multi-source merge), catalog config/deals_kb.toml; daily expired marking, re-judged on read; Elsa answers only via deals.search, exit checked by code."
expert = "gideon-deals"
paths = ["src/gideon/deals/[!bejmr]*.py", "src/gideon/connectors/deals.py", "services/deals_kb/[!bijm]*.py", "config/deals_[kps]*.toml", "src/gideon/dev/backlog_sql/002[467]_deals_*.sql"]
design = ["docs/design/deals-kb.md", "docs/design/deals-node-page.md", "docs/design/deals-node-page-check.md", "docs/design/deals-kb-gate.md", "docs/design/deals-kb-gate-echo.md", "docs/design/deals-live.md", "docs/design/deals-live-search.md", "docs/design/deals-answer.md", "docs/design/deals-scrub.md", "docs/design/deals-portals.md", "docs/design/deals-owncard.md"]
tests = ["tests/test_deals_kb.py", "tests/test_deals_nodepage.py", "tests/test_deals_gate.py", "services/feishu_bot/test_deals_bot.py", "tests/test_deals_live.py", "tests/test_deals_portals.py", "tests/test_deals_flow.py", "tests/test_deals_owncard.py"]
+++
- Only write entry `kb.KB.put` (merge, optimistic lock, read-back; `UnknownWrite` -> never rerun). Status only from `kb.derive`; the read side only downgrades.
- Future-start offers are listed as valid but must show the start date and never claim "available now"; start after end after merge -> rejected.
- `deals-kb-sweep`: mark expired / stale + code summaries; model summaries (`nodepage.py`) land only after checks, served only on hash match.
- `deals.search`: catalog -> node summary -> items, drill down offer=O<n>; asking about an already carded item answers only that card; `answer` built by `gate.render`.
- Exit gate `gate.problem`: rejected twice -> `direct_fallback` (⛔ no whole card); no escalation / tool-less cloud fallback; scope `catalog.is_deals_question`.
- Amounts checked with units; contract / fee terms against source clauses. Detail lines too. "Valid" counts only active.
- Background: judge validity → live search (`deals-flow.md`).
- See also `deals-extract`; price comparison `portals.py`; `deals-methods`.
