-- Deals methods / techniques KB (design docs/design/deals-methods.md; code src/gideon/deals/methods.py, mextract.py).
-- Second knowledge base: reusable plays (gift cards for cashback, MS (manufactured spending), retention, point transfers…), not
-- time-limited offers (those are in deals_offer).
-- One row per method (merged by key; multiple source conversations → multiple deals_method_source rows); when a later source
-- overwrites a field, the old value goes to deals_method_history.
-- Status active / risky (ban / blacklist reported, lower credibility) / review (no mentions for long, pending review) / dead (latest
-- effectiveness feedback says dead / cut) / superseded is derived by code from source conversations (methods.derive); the scheduled
-- review (deals-kb-sweep) persists it with evidence; reads re-derive against today. Rows are never deleted.
CREATE TABLE gideon.deals_method (
    id            bigserial PRIMARY KEY,
    key           text NOT NULL UNIQUE CHECK (btrim(key) <> ''),
    node          text NOT NULL CHECK (node ~ '^[a-z0-9-]+/[a-z0-9-]+$'),
    title         text NOT NULL CHECK (btrim(title) <> ''),
    what          text NOT NULL DEFAULT '',
    conditions    text NOT NULL DEFAULT '',
    steps         jsonb NOT NULL DEFAULT '[]'::jsonb,
    risks         text NOT NULL DEFAULT '',
    gain          text NOT NULL DEFAULT '',
    regions       text[] NOT NULL DEFAULT '{}' CHECK (regions <@ ARRAY['CA', 'US']::text[]),
    status        text NOT NULL CHECK (status IN ('active', 'risky', 'review', 'dead', 'superseded')),
    status_reason text NOT NULL DEFAULT '',
    status_at     timestamptz NOT NULL DEFAULT now(),
    superseded_by bigint REFERENCES gideon.deals_method (id),
    field_src     jsonb NOT NULL DEFAULT '{}'::jsonb,
    field_at      jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen    timestamptz NOT NULL DEFAULT now(),
    last_seen     timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    version       integer NOT NULL DEFAULT 1 CHECK (version >= 1)
);
CREATE INDEX deals_method_node_idx ON gideon.deals_method (node, status);

-- Source conversations: link to that post / message (sources without public links, e.g. WeChat / Zsxq, use
-- <kind>:<group or channel>:<message id>), conversation time, this conversation's verdict on the method (mention = just mentioned;
-- works; dead; cut = nerfed; ban = account banned / closed; blacklist) and verbatim evidence (verified by code against the raw text at
-- extraction). Raw text lives only in deals_raw (NAS); only a short evidence snippet is kept here.
CREATE TABLE gideon.deals_method_source (
    id          bigserial PRIMARY KEY,
    method_id   bigint NOT NULL REFERENCES gideon.deals_method (id),
    url         text NOT NULL CHECK (btrim(url) <> ''),
    kind        text NOT NULL DEFAULT 'forum',
    title       text NOT NULL DEFAULT '',
    said_at     timestamptz,
    fetched_at  timestamptz NOT NULL DEFAULT now(),
    verdict     text NOT NULL DEFAULT 'mention' CHECK (verdict IN ('mention', 'works', 'dead', 'cut', 'ban', 'blacklist')),
    evidence    text NOT NULL DEFAULT '',
    raw_id      bigint,
    UNIQUE (method_id, url)
);

-- Change history: created / field overwritten / status changed (review); before / after record only changed fields; status-change
-- reasons carry evidence (date, quote, link).
CREATE TABLE gideon.deals_method_history (
    id         bigserial PRIMARY KEY,
    method_id  bigint NOT NULL REFERENCES gideon.deals_method (id),
    at         timestamptz NOT NULL DEFAULT now(),
    version    integer NOT NULL,
    event      text NOT NULL CHECK (event IN ('created', 'updated', 'status')),
    before     jsonb NOT NULL DEFAULT '{}'::jsonb,
    after      jsonb NOT NULL DEFAULT '{}'::jsonb,
    reason     text NOT NULL DEFAULT ''
);
CREATE INDEX deals_method_history_idx ON gideon.deals_method_history (method_id, version);

-- Method-extraction progress per raw message (deals_raw, the same raw text offer extraction uses): new → extracted (result saved) →
-- done / skipped; failed extraction → failed (tries counted, gave_up at the cap); unclear write outcome → unknown (never rerun).
CREATE TABLE gideon.deals_method_raw (
    raw_id      bigint PRIMARY KEY REFERENCES gideon.deals_raw (id),
    status      text NOT NULL DEFAULT 'new'
                CHECK (status IN ('new', 'extracted', 'done', 'skipped', 'failed', 'gave_up', 'unknown')),
    tries       integer NOT NULL DEFAULT 0 CHECK (tries >= 0),
    result      jsonb NOT NULL DEFAULT '{}'::jsonb,
    refs        text[] NOT NULL DEFAULT '{}',
    note        text NOT NULL DEFAULT '',
    updated_at  timestamptz NOT NULL DEFAULT now(),
    version     integer NOT NULL DEFAULT 1 CHECK (version >= 1)
);

-- Grants follow 0025's policy (grants.sql is owned by gideon-dev): read/write, no delete.
DO $g$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gideon_rw') THEN
        GRANT SELECT, INSERT, UPDATE ON gideon.deals_method, gideon.deals_method_source, gideon.deals_method_history,
            gideon.deals_method_raw TO gideon_rw;
        GRANT USAGE ON SEQUENCE gideon.deals_method_id_seq, gideon.deals_method_source_id_seq,
            gideon.deals_method_history_id_seq TO gideon_rw;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gideon_ro') THEN
        GRANT SELECT ON gideon.deals_method, gideon.deals_method_source, gideon.deals_method_history,
            gideon.deals_method_raw TO gideon_ro;
    END IF;
END
$g$;
