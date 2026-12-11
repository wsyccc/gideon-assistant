+++
id = "knowledge-db"
title = "Knowledge cards in the DB"
summary = "Source of truth for knowledge cards = gideon.knowledge in the NAS gideon DB (same as the backlog DB, reusing backlogdb's connection / outbox / CAS); knowledge/<expert>/<slug>.md is only a local cache."
expert = "gideon-dev"
paths = ["src/gideon/dev/knowledge.py", "src/gideon/dev/knowledgedb.py"]
design = ["docs/design/knowledge-db.md"]
tests = ["tests/test_knowledge_db.py", "tests/test_planning_tools.py"]
+++
- `knowledge add` (create) / `knowledge update` (change fields of an existing card, `None` = leave alone) /
  `knowledge recall`/`list` (read) / `knowledge sync` (flush this host's outbox) / `knowledge db
  status|import|compare` (one-off migration; tables via `backlog db migrate`, same `schema_migrations`). Verbs are
  only `add`/`update`; no state machine.
- In db mode `knowledge/<expert>/<slug>.md` is a cache (`.gitignore`), ⛔ don't hand-edit — the next knowledge
  command silently rewrites it from the DB. Without `config/backlog.toml` (store=db) or with
  `GIDEON_BACKLOG_STORE=file` → file mode, the files on disk are the truth (legacy; tests use this).
- The expert knowledge-sync gate (`commitgate.knowledge_sync_problems`, see the `commit-gate` card) no longer relies
  on `knowledge/<expert>/` in the git index: `Store.add`/`update` record a claim (`claims.claim`) and the gate checks
  `claims.claimed_under(root, "knowledge/<expert>/")` (any session's claim within 24h counts), independent of git.
- Expert-filtered reads (`Store.items(expert=...)`) query the DB without refreshing the full local cache; only
  unfiltered `load(root)` (used by `gen.py` / `expertgate.py`) rewrites the cache dir.
- A knowledge claim is consumed once (`_outbox_lock`/`claimed_root`/CAS; details in the design doc). The CLI
  (`recall`/`list`/`add`/`update`/`sync`/`db`) reuses one `Store` throughout so the "DB unreachable" warning gets
  printed (⛔ don't spin up a throwaway Store via module-level `K.load`/`K.recall`).
- Bodies are normalised by `_resolve_body()` before storing (`.strip()`; empty → template skeleton) to match
  `parse()`. `render()` must escape literal newlines in title/summary. Offline `add()` still checks whether the card
  exists; a `_park` optimistic claim is revoked by timestamp once replay proves the op failed.
- All local cache writes go through `_atomic_write` (tmp + rename), ⛔ never `write_text()` directly — concurrent
  knowledge commands could read half-written frontmatter.
