+++
id = "deals-extract"
title = "Deals KB · extraction pipeline (raw source text → model extracts offers → KB.put)"
summary = "gideon-deals: US-card heat threads (deals-watch inbox) + RFD posts whose title matches keywords; raw text stored on the NAS in deals_raw; Codex → Claude extract offers (detailed steps / end date), every field cites a material number and code verifies the citation; gaps filled by reading linked pages / web search, still-missing fields marked \"not found\"; writes only via KB.put, silently (no push)."
expert = "gideon-deals"
paths = ["src/gideon/deals/extract.py", "src/gideon/deals/raw.py", "services/deals_kb/ingest.py", "src/gideon/dev/backlog_sql/0025_deals_raw.sql"]
design = ["docs/design/deals-extract.md"]
tests = ["tests/test_deals_extract.py"]
+++
- Chain `runner.REVIEW_CHAIN` (Codex codex.default → Claude claude.default; Qwen deliberately skipped for deals analysis), tools=none; registered as `deals-extract` in `agent_uses.toml`.
- Code check `extract.check`: node is in the catalog, `same_as` is in the supplied list of existing entries, every filled field cites an existing material number, amounts with units / dates (incl. US MM/DD/YY) appear in **the cited passages**; lookups never cause a rejection, code filters them (`good_lookups`).
- Fill-in `check_fills`: may only fill fields that were missing and only cite new materials; page reads are public https only, each redirect hop passes `safe_link`; search results kept only if they mention the merchant.
- Storage `to_put`: source = link of the first cited passage, missing fields "not found"; `same_as` → `KB.put(offer_id=)` for multi-source dedup; results land in `deals_raw` (extracted) before the KB write, so re-ingest never re-calls the model; `UnknownWrite` → unknown, ⛔ never rerun.
- Inbox `raw.inbox_*`: renamed to `.taking` while processing, unprocessed items put back; RFD reads only Atom `<content>` (⛔ `media:content`).
- Mail entries carry `mail` content: `collect_mail` stores directly (kind email, ⛔ no re-read), `mail_materials`; links already replaced by a placeholder.
- WeChat group blocks `chat_materials`: one message per passage; a quoted older message missing from the block (or trimmed by budget) becomes its own passage (original time); shares / forwards (incl. quoted forwards) are tagged fwd with empty own; budget is worst-case, including tags / sources.
- Jargon: extraction / fill prompts include matched glossary entries (`jargon.block`); optional key `unsure` feeds the lookup queue; `ingest.py run` ends each round with `jargon_resolver` resolving a batch (card `deals-glossary`).
- `RawStore.recent` (read-only): raw text from the last 45 days by source prefix for "want to buy" / live-search term lookup; only scrubbed `meta.chat` / `meta.entry` (⛔ body or member mapping).
