-- Atomic claim of family messages (design: docs/design/msg-entry-claim.md): when the Gmail fallback round and the
-- klasso-watch round overlap, both find no processing record and each pushes. Before pushing, claim here by event_key
-- (unique, INSERT … ON CONFLICT DO NOTHING); expired pushing rows are taken over via FOR UPDATE SKIP LOCKED; a push
-- records done (the other path then skips), a failed one deletes its pushing row. One table for all three machines
-- (⛔ file locks / in-process checks). event_key prefix = processing-record key prefix + klasso.body: (conv + body hash).
CREATE TABLE gideon.msgentry_claim (
    event_key   text PRIMARY KEY CHECK (event_key ~ '^(gmail\.msg|gmail\.thread|klasso\.conv|klasso\.msg|klasso\.item|klasso\.body):\S'),
    owner       text NOT NULL CHECK (btrim(owner) <> ''),
    rid         text NOT NULL DEFAULT '',
    state       text NOT NULL CHECK (state IN ('pushing', 'done')),
    claimed_at  timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL,
    done_at     timestamptz
);
CREATE INDEX msgentry_claim_claimed_idx ON gideon.msgentry_claim (claimed_at);

-- The runtime role reads/writes/deletes (release drops pushing rows, >60 days are purged); also in grants.sql (re-granted on role rebuild).
DO $g$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gideon_rw') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON gideon.msgentry_claim TO gideon_rw;
    END IF;
END
$g$;
