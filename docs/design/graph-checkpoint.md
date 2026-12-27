# LangGraph checkpoints in the NAS PostgreSQL

> With only InMemorySaver, a pm2 restart / code swap lost resume-after-interruption and `interrupt` (waiting for the owner).
> Main page `langgraph-flows.md`; code `src/gideon/adapters/flowgraph.py` (`pg_checkpointer` / `run_thread` / `prune_done`),
> `adapters/graphpg.py` (connection, thread_id format, secret check, thread registry), `dev/graphops.py`
> (`bin/gideon-dev graph …`); migration `dev/backlog_sql/0032_graph_checkpoint.sql`; tests `tests/test_flowgraph_pg.py`;
> continued in `graph-checkpoint-notes.md` (secret criteria, side effects, self-test, migrating existing flows).

## Usage

```python
from gideon.adapters import flowgraph as FG

with FG.pg_checkpointer("idle-publish") as cp:                 # NAS PG, own schema gideon_graph
    app = FG.build(State, nodes, entry=..., edges=..., checkpointer=cp)
    r = FG.run_thread(app, "idle-publish", item_id, {"item": item_id})   # start a new thread / continue an unfinished one
    if r.status == "interrupted":
        ...  # r.interrupts = payload of interrupt(...) → send an ownerdecide card
# After the owner taps (possibly another process / after a pm2 restart):
with FG.pg_checkpointer("idle-publish") as cp:
    FG.run_thread(build_app(cp), "idle-publish", item_id, resume="do")
```

- **Every graph with interrupt / resume uses `pg_checkpointer()`**; `memory_checkpointer()` is for tests only (a test scans
  non-test code in src/ services/ and fails on use).
- **thread_id = `<flow>:<business id>`**, defined only in `graphpg.thread_id` (the migration CHECK uses the same regex, checked
  by a test). Flow name: starts with a lowercase letter; lowercase, digits and `-`. Business id: letters, digits and `._@-`.
- **`run_thread` cases** (one process per thread at a time: a two-argument session-level advisory lock on a separate connection
  outside the pool, a second caller gets FlowError; the lock is checked after the run, and if its connection dropped midway →
  FlowError for a human to verify):

| Thread state | This call | `ran` |
| --- | --- | --- |
| new | starts from the given state (none → FlowError) | True |
| half done (has next, no interrupt: node raised / process killed) | continues from the last checkpoint, state ignored; only the unfinished node re-enters; `update=` adds outside facts inside the lock first | True |
| waiting (interrupt) / done / pruned (tombstone) | ⛔ not run, returns the current state (repeat triggers start nothing and replay no side effects; the registry is corrected from the snapshot, ⛔ checkpoint_id unchanged) | False |
| `resume=…` (optionally `interrupt_id`) | continues the waiting interrupt; a repeated resume (no longer waiting / id mismatch / lock held elsewhere) returns as is; no such thread, or several waiting and no id → FlowError | True / False |

- After a run, status and latest checkpoint_id go to `gideon_graph.thread` (same as `Run.checkpoint_id`); not registered if no
  checkpoint was written; a bookkeeping failure ⛔ never hides the invoke exception. SIGKILL during the first run =
  checkpoints but no registry row: `open_threads` lists these too; the caller's resume / as-is return registers them.
- **Graph version**: if the resume point (waiting / unfinished node) is not in the current graph → FlowError, ⛔ not done.

## Where it is stored

- NAS database `gideon` (connection = [db] in `config/backlog.toml`, same DB as the backlog), schema `gideon_graph`.
- All tables come from migration 0032 (recorded in `gideon.schema_migrations`, replayable): `thread` (our registry) and
  langgraph's `checkpoints` (JSONB) / `checkpoint_blobs` / `checkpoint_writes` / `checkpoint_migrations` (copied from
  `PostgresSaver.MIGRATIONS` 0..9; a test compares columns / keys / indexes / version with the official `setup()`). Connection
  `options=-c search_path=gideon_graph`; ⛔ no `setup()` at run time (gideon_rw cannot create tables), only check that the max
  `checkpoint_migrations` version ≥ what the installed library needs, else FlowError "write a new migration after upgrading".
- `psycopg` pool (1–4 connections, autocommit, prepare_threshold=0, dict_row, as langgraph requires); the password is only in
  `~/.pgpass` (read by libpq, ⛔ never in arguments / logs). Only machines whose `[transport]` is `local:` connect directly:
  server / rusty / friday; mac goes over ssh → FlowError. Cannot connect → FlowError (⛔ no silent fallback to memory).
- Permissions: schema and tables belong to `gideon_admin`, which runs migrate; `grants.sql` (rerun on every migrate) gives
  `gideon_rw` row read/write and `gideon_ro` read-only (if the role exists).

## ⛔ No secrets / tokens in state

Before writing, the saver runs `graphpg.secret_problem` (key names + value shapes); a hit → FlowError, nothing written, the
message carries no value (details in the continued page).

## Side-effect nodes and checkpoints

Checkpoints only track how far the flow got; side-effect idempotency still relies on each node's request_id + readback.

## Retention and cleanup

- `bin/gideon-dev graph prune [--days N] [--execute]`: deletes only threads done for N days (rules in the continued page).
- Scheduled wrapper: `graph-prune-server` in `config/services.toml` (daily `--execute` on server).
- `bin/gideon-dev graph status`: thread counts per status + threads with checkpoints.
- Self-test `bin/gideon-dev graph selftest` and how flows migrate: continued page.

## Existing options evaluated

- Candidates: (1) `langgraph-checkpoint-postgres` (official PostgresSaver, MIT); (2) own Saver over state files / the backlog
  DB; (3) `langgraph-checkpoint-sqlite` in local files; (4) Redis / MongoDB saver (available on Ubuntu4).
- Maintenance: (1) same repo and releases as langgraph; (2) must track langgraph's internal format; (3) one machine only;
  (4) community package, not Gideon's source-of-truth DB. Licenses: (1)(3) MIT; psycopg LGPL-3.0 (linked as a library only).
- Security: pure library, no port; connects to the home NAS PG; nothing goes to third parties; code checks for secrets first.
- Conclusion: **use (1) directly**, plus a thin layer for thread_id, registry / cleanup and the secret check. psycopg uses
  `[binary]` (bundled libpq; friday's brew libpq is keg-only and the pure Python build cannot find it).

## Source of truth, derivation, fallback

- Connection / schema / retention: `config/backlog.toml` ([db] / [transport] / [graph]); thread_id: `graphpg.thread_id`;
  versions: `requirements-runtime.txt`. Table structure: the `checkpoint_migrations` version in the DB.
- Upgrading langgraph: read the checkpoint-postgres CHANGELOG; new `MIGRATIONS` entries → the comparison test fails and runtime
  refuses; copy them into a new 00xx migration.
- Check `graph status` regularly: piling running = half-done runs nobody retriggers; piling interrupted = cards nobody tapped.
- No model is asked: everything is decided by code; model calls in nodes go through the runner as usual.

## What may change / what to do on errors

- NAS PG unreachable → `pg_checkpointer` FlowError; callers use their own fallback (push the owner / retry later), ⛔ no memory.
- `prunable` depends on the `checkpoints.checkpoint_id` column; a table change turns tests red first.
- A field that must be stored is misjudged as a secret → rename it (store a secret's name / path), or add a suffix to
  `SECRET_KEY_OK` with a test, ⛔ never disable the check.
