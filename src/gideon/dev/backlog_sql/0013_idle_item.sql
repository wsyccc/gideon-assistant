-- Idle-item registry: items registered via Elsa chat + pricing research + listing draft + status. Item id = idle-<8 hex chars>.
-- The state flow lives in code (gideon.idle.store.FLOW); the DB only guards enums and non-negative amounts. Rows are never deleted (withdrawn = taken down).
CREATE TABLE gideon.idle_item (
    id            text PRIMARY KEY CHECK (id ~ '^idle-[0-9a-f]{8}$'),
    name          text NOT NULL CHECK (btrim(name) <> ''),
    folder        text NOT NULL DEFAULT '',
    status        text NOT NULL DEFAULT 'registered'
                  CHECK (status IN ('registered', 'researched', 'drafted', 'approved', 'revising', 'listed', 'sold', 'withdrawn')),
    orig_price    numeric(12, 2) CHECK (orig_price IS NULL OR orig_price >= 0),
    orig_currency text CHECK (orig_currency IS NULL OR orig_currency IN ('CAD', 'RMB')),
    fx            jsonb NOT NULL DEFAULT '{}'::jsonb,
    orig_cad      numeric(12, 2),
    condition     text NOT NULL DEFAULT '',
    floor_cad     numeric(12, 2) CHECK (floor_cad IS NULL OR floor_cad >= 0),
    notes         text NOT NULL DEFAULT '',
    research      jsonb NOT NULL DEFAULT '{}'::jsonb,
    draft         jsonb NOT NULL DEFAULT '{}'::jsonb,
    created       timestamptz NOT NULL DEFAULT now(),
    updated       timestamptz NOT NULL DEFAULT now(),
    rev           integer NOT NULL DEFAULT 1
);
CREATE INDEX idle_item_status_idx ON gideon.idle_item (status);
