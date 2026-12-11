-- Expert capability catalog: every expert's full set of officially supported capabilities, not only those Gideon wires up.
-- One row = one capability / integration / package; a collector re-run replaces its id prefix (DELETE + INSERT in one
-- transaction), and checked_at is the "last verified" time.
-- search_text is a GENERATED concatenation for substring search; Chinese queries are first alias-expanded in Python
-- (gideon.dev.catalog_aliases), then matched with ILIKE (the table is small, sequential scan is fine). ⛔ No pg_trgm:
-- that contrib extension is not installed on every PG runtime (e.g. a source-built user-space PG with only the core
-- installed), and a hard dependency on it would break tests there. A tsvector index (built-in) is kept for
-- word-form search.
CREATE TABLE gideon.catalog_item (
    id          text PRIMARY KEY CHECK (btrim(id) <> ''),
    expert      text NOT NULL CHECK (btrim(expert) <> ''),
    item        text NOT NULL CHECK (btrim(item) <> ''),
    summary     text NOT NULL DEFAULT '',
    category    text NOT NULL DEFAULT '',
    source_url  text NOT NULL DEFAULT '',
    status      text NOT NULL CHECK (status IN ('enabled', 'configured', 'available', 'unsupported')),
    requires    text NOT NULL DEFAULT '',
    extra       jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(extra) = 'object'),
    checked_at  timestamptz NOT NULL DEFAULT now(),
    search_text text GENERATED ALWAYS AS (
        coalesce(item, '') || ' ' || coalesce(summary, '') || ' ' || coalesce(category, '') || ' ' ||
        coalesce(requires, '')
    ) STORED
);

CREATE INDEX catalog_item_expert_idx ON gideon.catalog_item (expert);
CREATE INDEX catalog_item_status_idx ON gideon.catalog_item (status);
CREATE INDEX catalog_item_search_tsv_idx ON gideon.catalog_item USING gin (to_tsvector('simple', search_text));
