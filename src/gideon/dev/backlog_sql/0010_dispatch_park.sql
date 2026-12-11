-- dispatch's blocked / unverified marks live in the shared DB (previously per-host state dirs, so host B never saw host A's marks).
-- One row per item; park inserts, unpark deletes; dispatch dependency checks read it (unioned with the local state dir).
CREATE TABLE gideon.dispatch_park (
    item     text PRIMARY KEY CHECK (item ~ '^bl-[0-9a-f]{8}$'),
    host     text NOT NULL DEFAULT '',
    outcome  jsonb NOT NULL DEFAULT '{}'::jsonb,
    at       timestamptz NOT NULL DEFAULT now()
);
