+++
id = "catalog"
title = "Expert capability catalog"
summary = "Every expert's full set of officially supported capabilities (not only the ones Gideon wires up), stored in gideon.catalog_item and searched by term for Qwen."
expert = "gideon-dev"
paths = ["src/gideon/dev/catalog.py", "src/gideon/dev/catalog_collect.py", "src/gideon/dev/catalog_aliases.py"]
design = ["docs/design/catalog.md", "docs/design/catalog-collectors.md"]
tests = ["tests/test_catalog.py", "tests/test_catalog_collect.py"]
+++
- Storage in `catalog.py` (DB / migration `backlog_sql/0004_catalog.sql`, see the `backlog-knowledge` card); search
  first expands Chinese words via `catalog_aliases.expand`, then `ILIKE` — not tsvector (no Chinese dictionary).
- Collectors in `catalog_collect.py`: one `collect_<expert>` per expert, all dependencies injectable; `refresh()`
  wires real defaults (network / SSH / adb) and replaces by prefix (`CatalogDb.replace`). Per-expert
  configured/available sources: table in `docs/design/catalog-collectors.md`.
- `bin/gideon catalog search|show` (daily read-only) / `bin/gideon-dev catalog refresh|status` (runs collectors);
  `gideon.cli` imports `from .dev import catalog` to reuse `backlogdb.py`'s connection plumbing — not a dev op.
- New expert collector: add `collect_<expert>` + one `PREFIX` line + a branch in `refresh()`, tests (fake data), and
  a row in the `catalog-collectors.md` table; full "add an expert" flow in `docs/dev/add-expert.md`.
- Coverage gate: `catalog_collect.coverage_problems` checks every `mode = "specialist"` expert has a collector, a
  non-zero count in the snapshot (`docs/generated/catalog-status.json`, written by `catalog status`) and a
  verified time within `MAX_STALE_DAYS`; `bin/gideon-dev expert check` and `tests/test_experts.py` share it.
- gideon-muse collector: `configured` = connector tools in the gateway's `[profile.muse]`; the rest hand-listed.
- gideon-deals collector: `configured` = enabled sources in `config/deals.toml`, `enabled` = services with
  owner=gideon-deals; the rest hand-listed (no official list).
