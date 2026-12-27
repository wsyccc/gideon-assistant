-- Unified message table of the inbox secretary (doc: docs/design/inbox.md): source plugins (Gmail / Hotmail / WeChat iPad / Elsa chat / Klasso …),
-- one row per message, deduplicated idempotently on `source + ext_id` (first received copy is kept, ⛔ overwrite). body = copy masked by the source's redaction rules; the original is not here,
-- ref points back to it (IMAP uid / saved mail file / deals_raw row / convo_turn row / session spool).
-- People are identified by account only: owner_actor = account owner (config/actors.toml [[account]]); sender_actor = person recognised from the sending account (NULL if unknown),
-- the signature / display name goes in sender for reference only. direction = out ⇔ sender_actor = owner_actor.
-- Retention: rows older than the source's retain_days get archived_at (excluded from default queries), ⛔ delete rows (gideon_rw has no DELETE anyway).
CREATE TABLE gideon.inbox_msg (
    id            bigserial PRIMARY KEY,
    source        text NOT NULL CHECK (btrim(source) <> ''),
    account       text NOT NULL DEFAULT '',
    ext_id        text NOT NULL CHECK (btrim(ext_id) <> ''),
    thread        text NOT NULL DEFAULT '',
    direction     text NOT NULL CHECK (direction IN ('in', 'out')),
    sender        text NOT NULL DEFAULT '',
    sender_actor  text,
    owner_actor   text,
    participants  text[] NOT NULL DEFAULT '{}',
    subject       text NOT NULL DEFAULT '',
    body          text NOT NULL DEFAULT '',
    attachments   jsonb NOT NULL DEFAULT '[]'::jsonb,
    ref           jsonb NOT NULL DEFAULT '{}'::jsonb,
    sent_at       timestamptz NOT NULL,
    fetched_at    timestamptz NOT NULL DEFAULT now(),
    archived_at   timestamptz,
    UNIQUE (source, ext_id)
);
CREATE INDEX inbox_msg_sent_idx ON gideon.inbox_msg (sent_at);
CREATE INDEX inbox_msg_thread_idx ON gideon.inbox_msg (source, thread, sent_at);

-- Read / write, no delete (same as deals_raw); also registered in grants.sql (restored when roles are rebuilt).
DO $g$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gideon_rw') THEN
        GRANT SELECT, INSERT, UPDATE ON gideon.inbox_msg TO gideon_rw;
        GRANT USAGE ON SEQUENCE gideon.inbox_msg_id_seq TO gideon_rw;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gideon_ro') THEN
        GRANT SELECT ON gideon.inbox_msg TO gideon_ro;
    END IF;
END
$g$;
