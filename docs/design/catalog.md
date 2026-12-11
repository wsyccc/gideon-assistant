# Expert capability catalog

Every expert's full set of officially supported capabilities, not only the ones Gideon already wires up. When
Alex asks (usually in Chinese) "who can do X, is it connected, do I need to authorize something?", Qwen answers
from this catalog instead of reading whole expert knowledge cards.

## Why

`docs/generated/capabilities.md` only lists what Gideon itself already does. For a question like "does HA support
Tesla battery level?" the answer is usually outside that small set — what matters is what the vendor supports,
whether it is installed, and whether Alex has to do something (OAuth / buy hardware / pay). The catalog records the
exhaustive, officially documented capability set with four statuses:

- `enabled`: already a Gideon capability (`status = "enabled"` in `config/capabilities.toml`).
- `configured`: set up in the target system but not yet used by Gideon (e.g. an HA integration is installed).
- `available`: officially supported but not configured in the target system.
- `unsupported`: confirmed impossible (no official API, or too risky to connect).

## Storage (`src/gideon/dev/catalog.py`)

Shares the gideon database with the backlog (`[transport]` in `config/backlog.toml`; ⛔ no new connection path):
table `gideon.catalog_item` (migration `src/gideon/dev/backlog_sql/0004_catalog.sql`), one row per
capability / integration / package: `id` (`<expert prefix>:<slug>`, e.g. `ha:tesla_fleet`), `expert`, `item`
(display name), `summary`, `category`, `source_url`, `status`, `requires` (one line on what connecting needs:
OAuth / key / hardware / paid), `extra` (jsonb, raw fields for reference), `checked_at` (defaults to `now()`; the
"last verified" time).

A collector re-run replaces the whole prefix: `CatalogDb.replace(prefix, items)` runs
`DELETE … WHERE id LIKE prefix||'%'` then a bulk `INSERT` in one transaction, so items the collector no longer sees
(e.g. an integration removed upstream) disappear without reconciliation logic. `count(prefix)` / `get(id)` /
`search(terms, expert=…, per_expert=…)` are read-only. With `per_expert` (unlimited by default) results are grouped
per expert, the top N kept per group, then truncated to `limit` — item counts are very uneven (`gideon-ha` has
~5000 rows, other experts a few dozen), so without grouping the largest expert fills the whole `limit`
(`gateway.say.candidate_experts` relies on this).

## Search: Chinese words against an English catalog (`catalog_aliases.py`)

Catalog items are mostly English product names or category slugs (HA integrations, DSM packages…), while questions
are usually Chinese (「特斯拉电量」 "Tesla battery level"). There is no Chinese tokenizer; the query is substring-scanned against two alias
tables (`BRAND_ALIASES` / `CONCEPT_ALIASES`) and each hit adds English / category terms **with a weight**
(`expand() -> [(term, weight), …]`). Brand terms weigh far more than concept terms: otherwise 「电量」 (charge level) expands into
battery/power/energy/soc and unrelated rows matching two of them tie with the real brand row and push it out by
alphabetical order. Brand entries also list same-brand third-party integrations whose names lack the brand
(`teslemetry` / `tessie` don't contain "tesla") — a synonym table, not invented data.
`search()` ORs `ILIKE` over `search_text`, ranks by summed term weight, then status (enabled/configured first),
expert, item name; the inner query before LIMIT uses the same tie-break chain, otherwise ties could drop
higher-priority rows arbitrarily.
⛔ No `pg_trgm` acceleration (the contrib module is not installed on every PG; see the 0004 migration comment).
Sequential scan is fine at ~5000 rows for `gideon-ha`; re-evaluate if it grows. A tsvector index (built-in) is
reserved for future ranking.

## Per-expert collectors (`src/gideon/dev/catalog_collect.py`)

Where each expert's `available` / `configured` come from, how `enabled` is mapped, and why an unreachable source
fails the whole refresh: see `docs/design/catalog-collectors.md`.

## Coverage gate: adding / changing an expert requires a collector

`catalog_collect.coverage_problems`: every `mode = "specialist"` expert must have a collector registered in
`PREFIX`, a non-zero item count in the in-repo snapshot (below), and `checked_at` within `MAX_STALE_DAYS`;
otherwise it yields one problem line. `bin/gideon-dev expert check` and `tests/test_experts.py` call the same
function. Process and commands: the gate table in `docs/dev/add-expert.md`.

## CLI

- `bin/gideon catalog search <terms…> [--expert <id>]`: daily read-only lookup (used by Qwen); renders a
  line-per-item list ≤2KB (`catalog.render_search`; over budget it truncates from the end and says how many remain).
- `bin/gideon catalog show <id>`: one item's details.
- `bin/gideon-dev catalog refresh --expert <id|all>`: runs collectors for real (network / SSH / adb; the phone
  uses the `ADB` env var, same convention as the check-in automation). `bin/gideon-dev catalog status`: item count
  and last-verified time per expert; also writes the coverage snapshot (see the gate above).
- Re-runs are manual for now; a scheduled refresh in `services.toml` plus auto-committed snapshot is future work.

`bin/gideon` (daily CLI) imports `from .dev import catalog` directly: the catalog lives under `gideon.dev` only
because it reuses `backlogdb.py`'s connection plumbing (same database, same `[transport]`); the queries are
read-only, not dev operations.

## Known gaps

- The `available` side for gideon-nas / gideon-ubuntu is a small hand-written table, not an official full source;
  sources are cited and must be refreshed by hand.
- gideon-ha's `requires` is a heuristic by `iot_class`, not a per-integration reading of its docs — read the
  integration's own docs when actually connecting it.
- `gideon-hosts` items only go as far as "is tool X installed"; machine hardware / load belongs to
  `hosts.reachability` / `home.overview`.
