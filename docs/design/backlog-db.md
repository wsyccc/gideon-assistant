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
| Local cache | each worktree's `planning/backlog/*.toml` (gitignored), rewritten from the DB on every online read; `.synced_at` records the last sync |
| outbox | local state dir `~/.local/state/gideon/backlog/outbox/` (shared by the host's worktrees); ops that cannot be replayed move to `outbox-failed/` |
| State machine | only one: `backlog.apply_op(current backlog, op)`; file mode, online write, replay and offline overlay all call it |

**Connection**: one psql subprocess per call, SQL on stdin, all values dollar-quoted with a random tag (`lit`). server (`/usr/bin/psql`) and rusty
(`/opt/homebrew/bin/psql`) connect directly; the MacBook cannot reach PG (pg_hba) → `ssh -o BatchMode=yes server-remote psql …`, using server's
`~/.pgpass`. Unlisted hosts (e.g. friday) get an error, ⛔ no guessing. Why not psycopg: none of the three has it, the Gideon core has zero third-party deps, write volume is tiny.
Connections carry `PGAPPNAME` (`pg_for(appname=…)`, default `gideon-backlog`); dispatch's cross-host single-flight lock reuses the same connection and reports the holder as `gideon-dispatch@<host>` (`docs/design/dispatch-server.md`).

**Three error classes** (`Pg.run`): `Unreachable` = definitely not connected (ssh 255, psql connect-phase error, psql not found) → nothing written;
`UnknownOutcome` = connected but no result (timeout, dropped, result marker missing) → may have written; `SqlError` = the DB explicitly refused.

**Write** (`Backlog._commit`): read the current row (with rev) → recompute with `apply_op` → `SELECT gideon.backlog_apply(uid, rev, new row, …)`.
The DB function runs in one transaction: uid already applied → `dup`; rev mismatch → `conflict`, nothing written; else write the row, `rev + 1`, record uid.
If beaten, re-read and recompute (at most `MAX_CAS_TRIES = 3`), so two concurrent ops both survive; if the state machine no longer allows it (say dropped elsewhere), error out.
`Unreachable` / `UnknownOutcome` → the op (not the whole row) goes to the outbox, the command returns normally and says the op is queued in the host outbox; `SqlError` → error, not queued.

**Replay** (`Backlog.sync`, runs before every read, or `backlog sync`): take outbox ops in order, first check whether the uid is in `backlog_ops`
(an unknown result that actually wrote → just clear it), then write with rev as above. Disallowed by the state machine / refused by the DB → move to `outbox-failed/`,
and every later read warns "outbox has N unreplayable ops". Stop when unreachable, retry next time.

**Read** (`Backlog.items`): online → full read from the DB, refresh the cache; unreachable → read the cache and state the last sync time; both overlay ops still in the outbox
(`_overlay`) and say so. `SqlError` (e.g. not migrated) → error, ⛔ not treated as offline. If the cache dir was never synced yet holds files the DB lacks
(the pre-migration git ones) → not deleted, prompts to import first. The CLI prints `warning` / `notice` to stderr; the session-start injection lists `warning` before the backlog.

**Never two sources of truth**: in DB mode the cache is only rewritten from the DB and ⛔ never read back into it; offline changes live only in the outbox and are recomputed against the DB state on replay;
`planning/backlog/` is out of git (`.gitignore`). dispatch's queue and verification read the same in DB mode (`Dispatcher.backlog_at`).

**Mode**: `store = "db"` in the repo's `config/backlog.toml` → DB mode; no such file (temporary repo root in tests) or `GIDEON_BACKLOG_STORE=file`
(conftest pins it for every test) → file mode, the old behaviour (one file per item is the truth, commands write files to record claims).

## Linking feature cards: the `cards` field (require-backlog-read)

An item can link one or more feature card ids (`id` in `docs/features/<id>.md`), stored in `Item.cards` (list of strings). `add --card <id>`
(repeatable) links at creation; `backlog cards <id> --text 'a,b'` replaces the whole list later (comma separated; empty text refused — it is for linking / changing, not clearing). The CLI
rejects mistyped ids against the real `docs/features/*.md` (`cli._unknown_cards`); `validate()` only checks the shape (`CARD_ID_RE`),
no disk lookup, so the state machine stays pure.

~~Write-gate required reading~~ (removed when the gates were slimmed): the write gate used to add open/doing/blocked backlog cache files of a hit card
to the required reading; one card had 31 items, so editing one rule file meant reading 48 files, 57KB (budget 24KB). Now the required pack holds only rules and cards;
`rules.open_backlog_hint` uses `backlog.open_items_for_card(root, card_id)` (local cache only, pure glob + parse, malformed files
skipped) to append a per-card count with the first ids at the end of the `context` pack; no receipt, no blocking.

DB mode (migration 0002): `gideon.backlog` gains a `cards jsonb` column (default `'[]'`), and `backlog_apply` is rebuilt with `CREATE OR REPLACE`
(same signature) to read and write it; `backlogdb.COLUMNS` includes `"cards"`, otherwise `Db.apply` filters it out by `COLUMNS`.

## Accounts

DB and schema belong to `gideon_admin` (not superuser, no CREATEROLE); `gideon_ro` is read-only. The read-write account `gideon_rw` required by acceptance must be created by the NAS admin
(`gideon_admin` cannot create roles): once it exists and each host's `~/.pgpass` has it, set `user` in `config/backlog.toml` to `gideon_rw` and run
`backlog db migrate --execute` once (`grants.sql` adds its SELECT / INSERT / UPDATE; no DELETE, items are dropped, never deleted).
Until then reads and writes use `gideon_admin`.

## Rollout steps (done; follow them for a new DB / rebuild)

1. On server: `bin/gideon-dev backlog db migrate` to see the plan → `--execute` (as gideon_admin).
2. In a worktree holding the git-tracked backlog files: `bin/gideon-dev backlog db import` to see the plan → `--execute` → output "post-import per-item comparison: identical".
3. In the same commit `git rm --cached -r planning/backlog` and add `planning/backlog/` to `.gitignore`. Other hosts lose the old files on `git pull`;
   the next backlog command rebuilds the cache from the DB.

## Tests

`tests/test_backlog_db.py` runs entirely on a throwaway PG (`tests/pgtmp.py`: brew postgresql@17 / `/usr/lib/postgresql/*/bin`
initdb in a temp dir, unix socket only; else the local docker postgres:17-alpine). The egress seal only allows "psql to a socket under the system temp dir".
Without a PG runtime: the MacBook goes red (dev and dispatch push from it, no silent skip), other hosts skip with the reason.

## Known limits

- On the MacBook each backlog command takes one ssh (about 1 s); offline, each waits for the ssh timeout (ConnectTimeout 8 s) before reading the cache.
- Session-start injection also reads the DB; if it is down, a few more seconds, then the cache.
- `backlog show` prints the cache format (TOML) without rev; query the DB for rev.
- Failed replays are only kept, not handled: read `why` in `outbox-failed/*.json`, rerun the command as needed and delete the file.
- `Backlog.get(full id)` fetches that row directly instead of reading and validating the whole table (a new kind written to the DB once made every backlog read fail in old processes). Prefix lookups still scan the table and can be hit by a bad row.
