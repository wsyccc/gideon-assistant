+++
id = "school-cache"
title = "School content cache: Klasso / EXS content in the NAS DB, dual index, cache first"
summary = "School content seen by watchers and searches is stored in the NAS DB (changed content = new version) and retrieved by keyword + local embedding; Elsa checks the cache first and goes live only when stale, missed, or a parent says it's wrong."
expert = "gideon-calendar"
paths = ["src/gideon/connectors/school_cache.py", "config/school_cache.toml", "src/gideon/dev/backlog_sql/0011_school_content.sql", "src/gideon/dev/backlog_sql/0012_school_content_put_base.sql"]
design = ["docs/design/school-cache.md"]
tests = ["tests/test_school_cache.py", "services/feishu_bot/test_school_cache_bot.py"]
+++
- Table `gideon.school_content` (migration 0011): versions per (source, ext_id); unchanged content only refreshes `verified_at`. Sole writer `school_cache.ingest` (**never raises**): two watchers + two searches.
- `Cache.search`: keyword + local embedding (friday, stays at home) scored in the DB; keyword fallback, `backfill` for vectors; source / date / class filters.
- Capability `school.cache_search` (read-only): hit / stale / `scraped_note` + answer hints; freshness vs `config/school_cache.toml [freshness]`.
- Invalidation: only if the thread's last answer came from the cache, local Qwen judges **semantically** (`is_challenge`, not keywords); YES -> `cache_bypass=True` blocks the cache tool, forcing a live lookup that updates the cache.
- Concurrency / live verification / prefetch warnings: see the design doc.
- `[[group]] chat_id -> school`: @Elsa in a bound group runs `prefetch_block`; unbound chat_ids go to `feishu/group_chats.jsonl`.
