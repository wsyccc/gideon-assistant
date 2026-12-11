-- Verbatim archive of Gideon <-> Muse conversations (capability muse.chat): one muse.chat call = one request_id, one gideon row + one Muse reply row.
-- status: gideon row = sent; muse row = done / timeout / approval (Muse is waiting for tool permission; Gideon never taps it for the owner). Rows are never deleted.
CREATE TABLE gideon.muse_turn (
    id          bigserial PRIMARY KEY,
    request_id  text NOT NULL CHECK (btrim(request_id) <> ''),
    role        text NOT NULL CHECK (role IN ('gideon', 'muse')),
    body        text NOT NULL DEFAULT '',
    status      text NOT NULL DEFAULT '',
    meta        jsonb NOT NULL DEFAULT '{}'::jsonb,
    created     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (request_id, role)
);
CREATE INDEX muse_turn_created_idx ON gideon.muse_turn (created);
