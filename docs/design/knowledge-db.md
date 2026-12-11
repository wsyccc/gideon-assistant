# Knowledge cards in the NAS gideon database

> Who reads this: anyone changing `src/gideon/dev/knowledge.py` / `knowledgedb.py`, using `bin/gideon-dev knowledge`
> on a new machine, or debugging knowledge read/write errors. The rules live in code (module docstrings of
> `knowledge.py` / `knowledgedb.py`); this page covers the why, the structure, rollout steps and known limits. It
> mirrors `docs/design/backlog-db.md` almost one to one and only describes the differences.

## Why

Knowledge must live on the NAS like the backlog, not only in git. Previously each card was a
`knowledge/<expert>/<slug>.md` file travelling with git: a card written on the server was invisible on the laptop
until a `git pull`, and cards created by dispatched sessions in their own worktree were invisible to the main tree
until merged. With the DB as the source of truth, any host's write is visible to every other host's next `recall`.

## Structure (differences from backlog-db)

| Thing | Where |
| --- | --- |
| Source of truth | Same NAS PG 17 database `gideon`, schema `gideon`: tables `knowledge` (one row per card + `rev`) and `knowledge_ops` (applied op uids) |
| Tables | Same migration chain, `src/gideon/dev/backlog_sql/0008_knowledge.sql` (via `bin/gideon-dev backlog db migrate`; no separate `knowledge db migrate` — `schema_migrations` is shared by the whole schema, as catalog's 0004 already does) |
| Connection | Reuses `config/backlog.toml` (same `[db]`/`[transport]`, `backlogdb.load_conf`/`pg_for`) |
| Local cache | Per-worktree `knowledge/<expert>/<slug>.md` (gitignored), rewritten from the DB on every online read; `.synced_at` records the last sync |
| Outbox | Host state dir `~/.local/state/gideon/knowledge/outbox/` (separate from `backlog/outbox/`) |
| State machine | Exactly one: `knowledge.apply_op(current card, op)`; two verbs: `add` (create) and `update` (change fields) |

**id**: `<expert>/<slug>` (maps one to one to the file path). Expert + slug is already unique, so it doubles as
the primary key instead of a random id.

**Key differences from the backlog**

- **Only add / update, no lifecycle**: a card has no doing / blocked / done. `update` changes only the fields
  given (`None` = leave alone). `verified` is reset to today on `add` and `update` — changed content must be
  re-marked as verified.
- **Expert-filtered reads don't refresh the full cache** (`Store.items(expert=...)`): read-only expert sessions
  usually want only their own domain, so `Db.rows(expert)` filters in SQL. Such reads skip `_write_cache` — a
  partial result would make other experts' cache files look "missing" and delete them. Only unfiltered
  `load(root)` refreshes the cache (the path used by `gen.py` / `expertgate.py`).
- **Writes record a claim** (`Store._claim`/`_claim_path`): the expert knowledge-sync gate
  (`commitgate.knowledge_sync_problems`) used to look for `knowledge/<expert>/*.md` in the git index; with
  `knowledge/` out of git it checks `claims.claimed_paths_under(root, f"knowledge/{e}/")`. Any claim under that
  expert dir within 24h counts as synced. An offline write (`_park`) claims immediately, ⛔ not after the flush.
  After `sync()` flushes, the claim timestamp is refreshed only if the claim is still alive; a claim already
  consumed by a commit is never re-issued (`Store._refresh_claim_if_still_pending`).
- **A claim is consumed once**: when a claim satisfies an expert's requirement, `(path, claimed_at)` is returned
  as the third item of `knowledge_sync_problems`. The commit isn't written yet, so ⛔ no immediate `release()`:
  `claims.queue_release()` overwrites (never appends; also on MERGE_HEAD) a pending snapshot under `git_dir`; after
  the commit lands, `post-commit` (`claims.post_commit`) does a CAS `release_if_unchanged()` (delete if timestamp
  `<=` snapshot, since several sessions may hold older claims on one path). `claim`/`release`/
  `release_if_unchanged`/`refresh_if_present` share one per-session `fcntl` lock (`claims._update_locked`).

## Rollout (done; repeat for a new or rebuilt DB)

1. `bin/gideon-dev backlog db migrate --execute` (`0008_knowledge.sql` runs with the whole schema).
2. `bin/gideon-dev knowledge db import` to see the plan → `--execute` → "post-import comparison: identical".
3. In the same commit: `git rm --cached -r knowledge` and add `knowledge/` to `.gitignore`. Other hosts lose the old
   files on `git pull`; the next knowledge command rebuilds the cache from the DB.

## Known limits

- `recall`/`list` read the DB each time (unless filtered); one `gen` issues N queries (N = experts). Cheap —
  accepted (same trade-off as backlog `items()`).
- No `delete` verb; a wrong card is fixed with `update` (the backlog only `drop`s, to keep evidence).
- Claim consumption is not perfectly atomic (tiny `sync()` refresh window); queued `update`s fix their fields at
  queue time; `_write_cache` overwrites not-yet-imported local cards of the same name — accepted. Stale-file
  cleanup also checks `_git_tracked`: files still tracked by git (a card `git add`-ed the old way) are ⛔ never
  deleted, only warned about.
- Worktrees on one host share one outbox: consumer `sync()` and producer `_commit_or_queue` share an outbox-level
  `fcntl` lock (`_outbox_lock`), with `db.applied(uid)` re-checks, per-card queue order, and rejection of later ops
  for a card whose earlier op really failed. `_park` persists before claiming (⛔ the reverse can orphan a claim)
  and records `claimed_root` so revoke / refresh go to the right worktree. `backlog.py` lacks some of these.
  Residual: after a failed add, a fresh `update` hits whatever card now holds that slug — inherent, accepted.
- Everything else (three error classes, CAS retries, outbox archive, `store = "db"` detection) matches
  `backlog-db.md`.
