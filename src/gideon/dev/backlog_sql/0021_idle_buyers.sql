-- Buyer conversations and sales (src/gideon/idle/buyers.py):
-- idle_ask   = decisions Muse asks the owner for via ask_owner / record_sale (counter-offer / meeting time and place / price change / mark sold); the owner decides via Lark card buttons;
--              offers below the floor price are declined directly by code (decided_by = 'floor'); the owner can flip that to accept on the card.
--              Gideon relays the decision to Muse via muse.chat (relay jsonb: state todo / done / failed / unknown + tries + reply).
-- idle_convo = Marketplace buyer conversation summaries Gideon reads by polling Muse; sig = hash of item | buyer | buyer message | Muse reply;
--              only new ones are pushed (empty pushed_mid = not yet pushed to the owner; retried next round). Rows in both tables are never deleted.
CREATE TABLE gideon.idle_ask (
    id          text PRIMARY KEY CHECK (id ~ '^ask-[0-9a-f]{8}$'),
    key         text NOT NULL UNIQUE,
    item_id     text NOT NULL REFERENCES gideon.idle_item (id),
    kind        text NOT NULL CHECK (kind IN ('concession', 'meetup', 'price_change', 'mark_sold', 'other')),
    summary     text NOT NULL CHECK (btrim(summary) <> ''),
    buyer       text NOT NULL DEFAULT '',
    amount_cad  numeric(12, 2) CHECK (amount_cad IS NULL OR amount_cad >= 0),
    pickup      text NOT NULL DEFAULT '',
    status      text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'declined')),
    decided_by  text NOT NULL DEFAULT '',
    relay       jsonb NOT NULL DEFAULT '{}'::jsonb,
    card_mid    text NOT NULL DEFAULT '',
    created     timestamptz NOT NULL DEFAULT now(),
    decided     timestamptz,
    rev         integer NOT NULL DEFAULT 1
);
CREATE INDEX idle_ask_status_idx ON gideon.idle_ask (status);

CREATE TABLE gideon.idle_convo (
    sig          text PRIMARY KEY,
    item_id      text NOT NULL DEFAULT '',
    item_title   text NOT NULL DEFAULT '',
    buyer        text NOT NULL DEFAULT '',
    buyer_said   text NOT NULL DEFAULT '',
    muse_replied text NOT NULL DEFAULT '',
    action       text NOT NULL DEFAULT '',
    request_id   text NOT NULL DEFAULT '',
    pushed_mid   text NOT NULL DEFAULT '',
    seen         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idle_convo_seen_idx ON gideon.idle_convo (seen);
