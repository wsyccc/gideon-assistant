-- Deals KB · raw messages for the extraction pipeline (design docs/design/deals-extract.md; code src/gideon/deals/raw.py).
-- One row per source message (US-card heat thread = OP + latest replies; RFD = OP from the feed; WeChat groups / Zsxq use the same
-- table): raw text is stored only here (NAS), together with the extraction result (each offer + material numbers cited per field) and
-- fill sources (official pages followed from links / web search hits, with link and fetch time).
-- Status: new → extracted (result saved, not yet fully written to the KB) → done / skipped (not a catalog offer); extraction failed →
-- failed (tries counted, gave_up at the cap); KB write outcome unclear → unknown (never rerun). KB writes always go through
-- kb.KB.put (this table never writes offers). Rows are never deleted.
CREATE TABLE gideon.deals_raw (
    id          bigserial PRIMARY KEY,
    source_id   text NOT NULL CHECK (btrim(source_id) <> ''),
    kind        text NOT NULL CHECK (btrim(kind) <> ''),
    item_key    text NOT NULL CHECK (btrim(item_key) <> ''),
    url         text NOT NULL CHECK (btrim(url) <> ''),
    title       text NOT NULL DEFAULT '',
    body        text NOT NULL DEFAULT '',
    meta        jsonb NOT NULL DEFAULT '{}'::jsonb,
    posted_at   timestamptz,
    fetched_at  timestamptz NOT NULL DEFAULT now(),
    status      text NOT NULL DEFAULT 'new'
                CHECK (status IN ('new', 'extracted', 'done', 'skipped', 'failed', 'gave_up', 'unknown')),
    tries       integer NOT NULL DEFAULT 0 CHECK (tries >= 0),
    result      jsonb NOT NULL DEFAULT '{}'::jsonb,
    enrich      jsonb NOT NULL DEFAULT '[]'::jsonb,
    offer_refs  text[] NOT NULL DEFAULT '{}',
    note        text NOT NULL DEFAULT '',
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    version     integer NOT NULL DEFAULT 1 CHECK (version >= 1),
    UNIQUE (source_id, item_key)
);
CREATE INDEX deals_raw_status_idx ON gideon.deals_raw (status, id);

-- Grants follow grants.sql's deals_* policy (grants.sql is owned by gideon-dev): read/write, no delete.
DO $g$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gideon_rw') THEN
        GRANT SELECT, INSERT, UPDATE ON gideon.deals_raw TO gideon_rw;
        GRANT USAGE ON SEQUENCE gideon.deals_raw_id_seq TO gideon_rw;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gideon_ro') THEN
        GRANT SELECT ON gideon.deals_raw TO gideon_ro;
    END IF;
END
$g$;
