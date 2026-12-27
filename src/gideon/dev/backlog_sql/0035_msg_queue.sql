-- Unified inbound message queue (design doc docs/design/msg-queue.md): chat requests are normalized into envelopes by entry adapters and stored here;
-- the worker pool claims by conversation key (lane): same conversation serial, different ones parallel. Unique (channel, source_msg_id) = redelivery handled once.
CREATE TABLE gideon.msg_queue (
    id             bigserial PRIMARY KEY,
    channel        text NOT NULL CHECK (channel ~ '^[a-z][a-z0-9:_-]{0,47}$'),
    source_msg_id  text NOT NULL CHECK (btrim(source_msg_id) <> ''),
    lane           text NOT NULL CHECK (btrim(lane) <> ''),
    sender         text NOT NULL,
    person         text NOT NULL DEFAULT '',
    private        boolean NOT NULL DEFAULT false,
    priority       smallint NOT NULL DEFAULT 1 CHECK (priority BETWEEN 0 AND 2),
    solo           boolean NOT NULL DEFAULT false,
    frozen         boolean NOT NULL DEFAULT false,
    envelope       jsonb NOT NULL,
    state          text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'done', 'dead')),
    not_before     timestamptz NOT NULL DEFAULT now(),
    batch          bigint,
    owner          text,
    lease_until    timestamptz,
    attempts       integer NOT NULL DEFAULT 0,
    sends          integer NOT NULL DEFAULT 0,
    result         text,
    created_at     timestamptz NOT NULL DEFAULT now(),
    done_at        timestamptz,
    UNIQUE (channel, source_msg_id),
    CHECK ((state = 'running') = (owner IS NOT NULL AND lease_until IS NOT NULL AND batch IS NOT NULL))
);
CREATE INDEX msg_queue_open_idx ON gideon.msg_queue (channel, lane, id) WHERE state IN ('queued', 'running');
-- only one running batch per conversation (unique batch head): a missed mutex in code still can't write it
CREATE UNIQUE INDEX msg_queue_lane_running_idx ON gideon.msg_queue (channel, lane) WHERE state = 'running' AND id = batch;
CREATE INDEX msg_queue_done_idx ON gideon.msg_queue (done_at) WHERE state IN ('done', 'dead');

DO $g$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gideon_rw') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON gideon.msg_queue TO gideon_rw;
        GRANT USAGE ON SEQUENCE gideon.msg_queue_id_seq TO gideon_rw;
    END IF;
END
$g$;
