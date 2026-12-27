+++
id = "deals-extract"
title = "Deals KB · extraction pipeline (raw text from each source → model extracts offers → KB.put)"
summary = "gideon-deals: US-card heat threads (deals-watch inbox) + RFD posts matching keywords + WeChat group blocks + mail; raw text stored on the NAS in deals_raw; Codex → agy → Claude extract offers (detailed steps / end date), every field cites a material number and code verifies the citation; one graph per message: pre-read forwarded WeChat-article / US-card-101 posts → extract → search per source → judge same deal and fill → check conflicting claims; missing fields \"not found\"."
expert = "gideon-deals"
paths = ["src/gideon/deals/ex*.py", "src/gideon/deals/raw.py", "services/deals_kb/ingest.py", "config/deals_extsearch.toml", "tests/fixtures/deals_extsearch/*", "src/gideon/dev/backlog_sql/0025_deals_raw.sql"]
design = ["docs/design/deals-extract.md", "docs/design/deals-extract-search.md"]
tests = ["tests/test_deals_extract.py", "tests/test_deals_extractflow.py", "tests/test_deals_extsearch.py"]
+++
- Chain `runner.REVIEW_CHAIN` (Codex → agy → Claude, ⛔ no Qwen first), tools=none; registered as `deals-extract` in `agent_uses.toml`.
- One graph per message, `extractflow` (`deals-extract-search.md`): pre-read forwarded articles (⛔ no link search after masking: it truncates WeChat-article parameters) → extract → search per source (registry `deals_extsearch.toml`, code checks the query carries the merchant name) → the model judges "same deal" passage by passage (⛔ no citing unrelated ones), fills and flags conflicting claims → wrap-up (an unverifiable conflict clears the field and records the point). Group images are marked "not read". Replay `ingest.py replay <raw id>`, display only.
- Code check `extract.check`: node is in the catalog, `same_as` is in the list of existing entries, every filled field cites an existing material number, amounts with units / dates appear in **the cited passages**; lookups are filtered by code (`good_lookups`); `conflicts` quotes occur in the materials.
- Fill-in `check_fills`: only missing fields, only citing new `same` materials; reads public https only (`safe_link`).
- Storage `to_put`: source = link of the first cited passage, missing fields "not found"; `same_as` → `KB.put(offer_id=)`; written to `deals_raw` before the KB; `UnknownWrite` ⛔ never rerun.
- Inbox `raw.inbox_*`: renamed to `.taking` before processing; RFD reads only Atom `<content>` (⛔ `media:content`); `collect_mail` stores mail directly.
- WeChat group blocks `chat_materials`: one message per passage, a quoted older message gets its own, forwards tagged fwd; `meta.chat` uses the real group nickname.
- Jargon: prompts include matched glossary entries (pick the sense from context, flag doubtful ones); `jargon_resolver` resolves a batch at the end (card `deals-glossary`).
- `RawStore.recent` (read-only): last 45 days by source prefix, only `meta.chat` / `meta.entry` (⛔ body).
