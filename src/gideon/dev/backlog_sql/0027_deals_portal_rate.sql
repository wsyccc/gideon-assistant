-- Deals KB · live readings for cashback portal comparison (design docs/design/deals-portals.md; code: Cache in
-- src/gideon/deals/portalread.py). One live read of one portal x one merchant (by domain: walmart.ca and walmart.com are
-- different) = one row, append-only (the rows form the rate history); the next ask uses the latest row within
-- fresh_minutes (config/deals_portals.toml [cache]) and re-reads when stale.
--   portal      portal id from the registry (rakuten-ca / c1s ...)
--   merchant    merchant domain (lowercase)
--   country     merchant country CA / US
--   url         merchant page read (never a redirect / activation link)
--   state       ok (rate read) / none (portal says no reward) / notfound (merchant not on the portal); failed reads are not stored
--   reading     parsed reading (main rate / pre-boost rate / per-category / excluded categories verbatim / new-user only / aggregator relay)
--   fetched_at  time the page was read
-- Rows are never deleted.
CREATE TABLE gideon.deals_portal_rate (
    id          bigserial PRIMARY KEY,
    portal      text NOT NULL CHECK (btrim(portal) <> ''),
    merchant    text NOT NULL CHECK (btrim(merchant) <> ''),
    country     text NOT NULL CHECK (country IN ('CA', 'US')),
    url         text NOT NULL DEFAULT '',
    state       text NOT NULL CHECK (state IN ('ok', 'none', 'notfound')),
    reading     jsonb NOT NULL DEFAULT '{}'::jsonb,
    fetched_at  timestamptz NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX deals_portal_rate_lookup_idx ON gideon.deals_portal_rate (merchant, portal, fetched_at DESC);

-- Grants follow the deals_* policy in grants.sql: read / insert, no delete.
DO $g$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gideon_rw') THEN
        GRANT SELECT, INSERT ON gideon.deals_portal_rate TO gideon_rw;
        GRANT USAGE ON SEQUENCE gideon.deals_portal_rate_id_seq TO gideon_rw;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gideon_ro') THEN
        GRANT SELECT ON gideon.deals_portal_rate TO gideon_ro;
    END IF;
END
$g$;
