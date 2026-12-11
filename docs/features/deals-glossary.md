+++
id = "deals-glossary"
title = "Deals jargon glossary (seed, per-hit prompt injection, queue-and-resolve unknown terms, Elsa answers jargon questions)"
summary = "gideon-deals: hand-verified seed in config/deals_glossary.toml (≥80 entries with sources) + entries auto-learned via local consults; each analysis prompt injects only terms that appear in its material; unknown terms from the model's unsure list are queued and resolved by the extraction pipeline each round via the web-enabled consult chain; Elsa answers \"what does xx mean\" from the table via deals.search."
expert = "gideon-deals"
paths = ["src/gideon/deals/jargon.py", "services/deals_kb/jargonctl.py", "config/deals_glossary.toml"]
design = ["docs/design/deals-glossary.md", "docs/design/deals-glossary-flow.md", "docs/design/agents-consult.md"]
tests = ["tests/test_deals_glossary.py"]
+++
- The table's read/write interface is `agents/glossary.py` (gideon-dev): deals code always uses `jargon.default()` = `Glossary(seed=config/deals_glossary.toml)`, seed first, then the host's `glossary/learned.json` (status=auto); seed criteria (sources, unique aliases, ≥80 entries) are test-locked. The runner's local consult still defaults to `config/glossary.toml` (absent); pointing it at this file is a gideon-dev follow-up.
- Injection `jargon.block`: digest / live-search summary / offer extraction and fill-in / method extraction prompts each get a block listing only terms present in the material; short abbreviations match by case, lowercase only when adjacent to Chinese characters, single Chinese characters never injected; at most `INJECT_MAX` entries / `BLOCK_MAX` chars. Table unreadable = no block, ⛔ never break the analysis.
- Unknown terms `jargon.note`: word-like items in the model's `unsure` (whole item / quoted / uppercase abbreviation) that appear in the material, are not in the table and were not asked recently → `glossary/pending.json`; ⛔ no network on the spot.
- Resolve `jargon.resolve`: at the end of each `ingest.py run` round, with leftover time (`RESOLVE_MIN_S`–`RESOLVE_MAX_S`), take ≤`RESOLVE_BATCH` terms, one `consult.Session` call per term (Codex → agy → Claude with web, sending only the term + fixed context); written back only when confident + sourced; `asked.json` per term: closed terms not re-asked for 30 days, failures retried after 12 h, abandoned after 3 tries.
- Elsa: `deals.search` first detects jargon questions (`jargon.answer`, the whole sentence asks for a meaning) → answers from the table, no DB query; output gate `gate` recognizes `jargon_q`, `jargon.problem` checks every asked term is covered and terms missing from the table are stated as such.
- Review: `services/deals_kb/jargonctl.py review` lists the host's auto-learned entries + TOML ready to paste into the seed; image reading, once wired in, calls `jargon.block` too.
