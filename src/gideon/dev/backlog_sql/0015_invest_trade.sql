-- Recurring-buy trade ledger: structured trades extracted from broker confirmation mail. Unique key (message_id, seq)
-- keeps writes idempotent; fields that cannot be extracted stay NULL (⛔ never guessed); raw_excerpt keeps a source
-- excerpt; ⛔ rows are never deleted.
CREATE TABLE gideon.invest_trade (
    message_id   text NOT NULL CHECK (btrim(message_id) <> ''),
    seq          integer NOT NULL DEFAULT 0 CHECK (seq >= 0),
    executed_at  timestamptz,
    email_date   timestamptz,
    account_type text CHECK (account_type IS NULL OR account_type IN ('RRSP', 'TFSA', 'NONREG', 'OTHER')),
    account_note text NOT NULL DEFAULT '',
    symbol       text CHECK (symbol IS NULL OR symbol ~ '^[A-Z0-9.-]{1,12}$'),
    side         text CHECK (side IS NULL OR side IN ('buy', 'sell')),
    quantity     numeric(18, 6) CHECK (quantity IS NULL OR quantity >= 0),
    price        numeric(18, 6) CHECK (price IS NULL OR price >= 0),
    amount       numeric(18, 4) CHECK (amount IS NULL OR amount >= 0),
    currency     text CHECK (currency IS NULL OR currency IN ('CAD', 'USD')),
    fee          numeric(18, 4) CHECK (fee IS NULL OR fee >= 0),
    flags        text NOT NULL DEFAULT '',
    raw_excerpt  text NOT NULL DEFAULT '',
    created      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (message_id, seq)
);
CREATE INDEX invest_trade_exec_idx ON gideon.invest_trade (executed_at);
