# Backlog source of truth in the NAS gideon DB

> Who reads this: anyone changing `src/gideon/dev/backlog.py` / `backlogdb.py`, using `bin/gideon-dev backlog` on a new host,
> or debugging backlog read/write errors. The rules live in code (`backlogdb.py` header); this doc covers why, structure,
> rollout and known limits.

## Why

Previously each item was a `planning/backlog/<id>.toml` tracked in git: every status change needed a commit and push;
dispatched sessions edited it in separate worktrees, invisible until verified and fast-forwarded; unpushed items could not
be dispatched. Design decision: the source of truth moves to the NAS, DB `gideon` (separate from dev-harness).

## Structure

| Piece | Where |
| --- | --- |
| Source of truth | NAS PG 17 (10.0.1.5:5433), DB `gideon`, schema `gideon`: `backlog` (one row per item + `rev`), `backlog_ops` (applied op uids), `schema_migrations` |
| Schema | `src/gideon/dev/backlog_sql/NNNN_*.sql` (sha256-checked; edited applied files are refused) + `grants.sql` (re-run every migrate, idempotent) |
| Connection | `config/backlog.toml` (host / DB / user / per-host transport); passwords only in each host's `~/.pgpass` |
| Local cache | each worktree's `planning/backlog/*.toml` (gitignored), rewritten from the DB on every online read; `.synced_at` records last sync |
| Outbox | host state dir `~/.local/state/gideon/backlog/outbox/` (shared by worktrees on a host); unreplayable ops move to `outbox-failed/` |
| State machine | exactly one: `backlog.apply_op(item, op)`, used by file mode, online writes, replay and the offline overlay |

**Connection**: one psql subprocess per call, SQL via stdin, every value dollar-quoted with a random tag (`lit`). server
(`/usr/bin/psql`) and rusty (`/opt/homebrew/bin/psql`) connect directly; the MacBook cannot reach PG (pg_hba) ->
`ssh -o BatchMode=yes server-remote psql ...` using server's `~/.pgpass`. Unregistered hosts error out; never guess.
Why not psycopg: not installed on any host, Gideon's core has zero third-party deps, and write volume is tiny.
Connections set `PGAPPNAME` (`pg_for(appname=...)`, default `gideon-backlog`); dispatch's cross-host single-flight lock
reuses the same transport and reports its holder as `gideon-dispatch@<host>` (`docs/design/dispatch-server.md`).

**Three error classes** (`Pg.run`): `Unreachable` = definitely not connected (ssh 255, psql connect error, psql missing) ->
nothing written; `UnknownOutcome` = connected but no result (timeout, dropped, result marker missing) -> may have written;
`SqlError` = the DB explicitly refused.

**Write** (`Backlog._commit`): read the current row (with rev) -> recompute via `apply_op` ->
`SELECT gideon.backlog_apply(uid, rev, new_row, ...)`. In one transaction: uid already applied -> `dup`; rev mismatch ->
`conflict`, nothing written; otherwise write the row, `rev + 1`, record the uid. On conflict, re-read and recompute (up to
`MAX_CAS_TRIES = 3`), so two concurrent ops both survive; if the state machine now forbids the op (e.g. dropped elsewhere),
error out. `Unreachable` / `UnknownOutcome` -> the op (not the row) goes to the outbox and the command prints "queued in
outbox"; `SqlError` -> error, no outbox.

**Replay** (`Backlog.sync`, runs before every read, or `backlog sync`): take outbox ops in order; first check whether the
uid is in `backlog_ops` (an unknown outcome that actually landed -> discard), else write as above with rev. Forbidden by the
state machine / refused by the DB -> move to `outbox-failed/` and warn "N ops could not be replayed" on every read.
Unreachable -> stop, retry next time.

**Read** (`Backlog.items`): online -> full table, refresh cache; unreachable -> read cache and state the last sync time;
both overlay pending outbox ops (`_overlay`) with a notice. `SqlError` (e.g. not migrated) -> error; never fall back to
cache. A never-synced cache dir holding files the DB lacks (the pre-migration git copies) -> keep them, ask to import first.
The CLI prints `warning` / `notice` to stderr; session-start injection lists `warning` above the backlog.

**Never two sources of truth**: in DB mode the cache is only rewritten from the DB and never written back; offline changes
live only in the outbox and are recomputed against the current DB state on replay; `planning/backlog/` is gitignored.
Dispatch's queue and verification read the same data in DB mode (`Dispatcher.backlog_at`).

**Mode**: `store = "db"` in `config/backlog.toml` -> DB mode; no such file (temp test repos) or `GIDEON_BACKLOG_STORE=file`
(pinned by conftest for every test) -> file mode, the legacy behavior (one file per item is the truth).

## Feature-card links: the `cards` field

An item may link one or more feature-card ids (`id` of `docs/features/<id>.md`), stored as `Item.cards` (list of str).
`add --card <id>` (repeatable) at creation; `backlog cards <id> --text 'a,b'` replaces the list (comma-separated; empty text
is refused - for setting, not clearing). The CLI rejects ids with no real `docs/features/*.md` (`cli._unknown_cards`);
`validate()` only checks shape (`CARD_ID_RE`) so the state machine stays pure.

When the write gate (`rules.required_for`) matches a card's paths, it also calls `backlog.open_items_for_card(root,
card_id)`: open/doing/blocked items linked to that card add their cache file (`planning/backlog/<id>.toml`) to the required
reading, with receipts like the card. Local files only, no DB connection for the gate; pure glob + parse, malformed files
skipped, every entry maps to a real file (`parse()` checks `p.stem == it.id`). Not counted in the reading budget:
`features.over_budget` filters the `planning/backlog/` prefix, since the open-item count fluctuates.

DB mode (migration 0002): `gideon.backlog` gains `cards jsonb` (default `'[]'`), `backlog_apply` is recreated (same
signature); `backlogdb.COLUMNS` includes `"cards"`, or `Db.apply` would filter it out.

## Accounts

DB and schema belong to `gideon_admin` (not a superuser, no CREATEROLE); `gideon_ro` is read-only. The read/write account
`gideon_rw` must be created by the NAS admin: once it exists and is in each host's `~/.pgpass`, set `user = "gideon_rw"`
in `config/backlog.toml` and run `backlog db migrate --execute` (`grants.sql` grants SELECT / INSERT / UPDATE; no DELETE -
items are dropped, never deleted). Until then use `gideon_admin`.

## Rollout (done; repeat for a new / rebuilt DB)

1. On server: `bin/gideon-dev backlog db migrate` to see the plan -> `--execute` (as gideon_admin).
2. In a worktree with the git-era item files: `bin/gideon-dev backlog db import` -> `--execute` -> per-item comparison passes.
3. In the same commit: `git rm --cached -r planning/backlog` and add `planning/backlog/` to `.gitignore`.

## Tests

`tests/test_backlog_db.py` runs entirely on a throwaway PG (`tests/pgtmp.py`: brew postgresql@17 or
`/usr/lib/postgresql/*/bin`, initdb in a temp dir, unix socket only; else local docker postgres:17-alpine). The network
seal only allows psql to a socket under the system temp dir. No PG runtime: fail on the MacBook (it pushes, no silent
skips), skip with a reason elsewhere.

## Known limits

- Every backlog command on the MacBook costs one ssh (~1 s); offline it waits for the ssh timeout (8 s) before using cache.
- `backlog show` prints the cache format (TOML) without rev; query the DB for rev.
- Unreplayable ops are archived, not auto-handled: read `why` in `outbox-failed/*.json`, rerun the command, delete the file.
- `Backlog.get(full id)` queries that row directly instead of validating the whole table (a new `kind` written to the DB
  once made old processes fail on every read). Prefix lookups still scan the table and can hit bad rows.
