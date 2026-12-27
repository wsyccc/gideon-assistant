-- LangGraph checkpoints in the NAS PG (spec docs/design/graph-checkpoint.md): separate schema gideon_graph.
-- Schema name matches config/backlog.toml [graph].schema (renaming needs a new migration). Owner = gideon_admin, which runs migrate.
CREATE SCHEMA IF NOT EXISTS gideon_graph;

-- ① Copy of PostgresSaver.MIGRATIONS 0..9 from langgraph-checkpoint-postgres 3.3.0 (same tables / columns / keys / indexes;
--    CONCURRENTLY dropped: migrations run in a transaction on empty tables). Runtime must not run setup() (gideon_rw cannot create tables), it only checks
--    the version in checkpoint_migrations (flowgraph.open_pg); if a langgraph upgrade adds migrations, write a new 00xx migration.
--    tests/test_flowgraph_pg.py::test_migration_schema_equals_langgraph_setup checks this matches what setup() builds.
CREATE TABLE gideon_graph.checkpoint_migrations (
    v INTEGER PRIMARY KEY
);
CREATE TABLE gideon_graph.checkpoints (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    type TEXT,
    checkpoint JSONB NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}',
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);
CREATE TABLE gideon_graph.checkpoint_blobs (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL,
    version TEXT NOT NULL,
    type TEXT NOT NULL,
    blob BYTEA,
    PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);
CREATE TABLE gideon_graph.checkpoint_writes (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    channel TEXT NOT NULL,
    type TEXT,
    blob BYTEA NOT NULL,
    task_path TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);
CREATE INDEX checkpoints_thread_id_idx ON gideon_graph.checkpoints (thread_id);
CREATE INDEX checkpoint_blobs_thread_id_idx ON gideon_graph.checkpoint_blobs (thread_id);
CREATE INDEX checkpoint_writes_thread_id_idx ON gideon_graph.checkpoint_writes (thread_id);
INSERT INTO gideon_graph.checkpoint_migrations (v) SELECT generate_series(0, 9);

-- ② Thread registry: thread_id = <flow name>:<business id> (one business id is always one thread; spec graphpg.thread_id, same regex below).
-- status is written by flowgraph.run_thread: running / interrupted (waiting for Alex's decision) / done; graph prune only deletes checkpoints of threads done for N days
-- with no checkpoint newer than last_checkpoint_id, and keeps the registry row as a pruned tombstone (same business id never reruns from scratch).
CREATE TABLE gideon_graph.thread (
    thread_id           text PRIMARY KEY CHECK (thread_id ~ '^[a-z][a-z0-9-]{0,47}:[A-Za-z0-9][A-Za-z0-9._@-]{0,127}$'),
    flow                text NOT NULL,
    biz_id              text NOT NULL,
    status              text NOT NULL CHECK (status IN ('running', 'interrupted', 'done', 'pruned')),
    last_checkpoint_id  text,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    done_at             timestamptz,
    CHECK (thread_id = flow || ':' || biz_id),
    CHECK ((status IN ('done', 'pruned')) = (done_at IS NOT NULL))
);
CREATE INDEX thread_done_idx ON gideon_graph.thread (done_at) WHERE status = 'done';
