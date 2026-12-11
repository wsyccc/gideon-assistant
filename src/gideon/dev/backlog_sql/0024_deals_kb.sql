-- Deals KB · offer store (design docs/design/deals-kb.md; code src/gideon/deals/kb.py).
-- One row per offer (merged / deduped by key; multiple sources for one offer → multiple deals_source rows); when a later source
-- overwrites a field, the old value goes to deals_history.
-- field_src / field_at: per field (steps as steps.<key>) the source link and that source's time, compared field by field.
-- Status active / unverified (no end date) / expired / stale (no corroborating source for long) / superseded (replaced by a newer offer)
-- is derived by code (kb.derive) and persisted by the daily job deals-kb-sweep; reads re-derive against today, so a missed job never
-- shows an expired offer as active. Rows are never deleted.
CREATE TABLE gideon.deals_offer (
    id            bigserial PRIMARY KEY,
    key           text NOT NULL UNIQUE CHECK (btrim(key) <> ''),
    node          text NOT NULL CHECK (node ~ '^[a-z0-9-]+/[a-z0-9-]+$'),
    merchant      text NOT NULL DEFAULT '',
    title         text NOT NULL CHECK (btrim(title) <> ''),
    content       text NOT NULL DEFAULT '',
    conditions    text NOT NULL DEFAULT '',
    steps         jsonb NOT NULL DEFAULT '{}'::jsonb,
    reward        text NOT NULL DEFAULT '',
    reward_cad    numeric(12, 2),
    regions       text[] NOT NULL DEFAULT '{}' CHECK (regions <@ ARRAY['CA', 'US']::text[]),
    start_day     date,
    end_day       date,
    status        text NOT NULL CHECK (status IN ('active', 'unverified', 'expired', 'stale', 'superseded')),
    status_reason text NOT NULL DEFAULT '',
    status_at     timestamptz NOT NULL DEFAULT now(),
    superseded_by bigint REFERENCES gideon.deals_offer (id),
    credibility   smallint NOT NULL DEFAULT 2 CHECK (credibility BETWEEN 1 AND 5),
    flags         text[] NOT NULL DEFAULT '{}',
    field_src     jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen    timestamptz NOT NULL DEFAULT now(),
    last_seen     timestamptz NOT NULL DEFAULT now(),
    field_at      jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at    timestamptz NOT NULL DEFAULT now(),
    version       integer NOT NULL DEFAULT 1 CHECK (version >= 1)
);
CREATE INDEX deals_offer_node_idx ON gideon.deals_offer (node, status);

-- Corroborating sources: source link (sources without public links, e.g. WeChat / Zsxq, use <kind>:<group or channel>:<message id>),
-- fetch time, credibility, whether the post says the offer has ended.
CREATE TABLE gideon.deals_source (
    id          bigserial PRIMARY KEY,
    offer_id    bigint NOT NULL REFERENCES gideon.deals_offer (id),
    url         text NOT NULL CHECK (btrim(url) <> ''),
    kind        text NOT NULL DEFAULT 'web',
    title       text NOT NULL DEFAULT '',
    excerpt     text NOT NULL DEFAULT '',
    posted_at   timestamptz,
    fetched_at  timestamptz NOT NULL DEFAULT now(),
    credibility smallint NOT NULL DEFAULT 2 CHECK (credibility BETWEEN 1 AND 5),
    says_ended  boolean NOT NULL DEFAULT false,
    UNIQUE (offer_id, url)
);

-- Change history: created / field overwritten / status changed; before / after record only changed fields.
CREATE TABLE gideon.deals_history (
    id        bigserial PRIMARY KEY,
    offer_id  bigint NOT NULL REFERENCES gideon.deals_offer (id),
    at        timestamptz NOT NULL DEFAULT now(),
    version   integer NOT NULL,
    event     text NOT NULL CHECK (event IN ('created', 'updated', 'status')),
    before    jsonb NOT NULL DEFAULT '{}'::jsonb,
    after     jsonb NOT NULL DEFAULT '{}'::jsonb,
    reason    text NOT NULL DEFAULT ''
);
CREATE INDEX deals_history_offer_idx ON gideon.deals_history (offer_id, version);

-- Catalog node summaries (category/subject in config/deals_kb.toml): rewritten whenever entries change; Elsa reads this before
-- drilling into entries.
CREATE TABLE gideon.deals_node (
    node         text PRIMARY KEY CHECK (node ~ '^[a-z0-9-]+/[a-z0-9-]+$'),
    summary      text NOT NULL DEFAULT '',
    active_n     integer NOT NULL DEFAULT 0,
    unverified_n integer NOT NULL DEFAULT 0,
    inactive_n   integer NOT NULL DEFAULT 0,
    items_hash   text NOT NULL DEFAULT '',
    updated_at   timestamptz NOT NULL DEFAULT now()
);
