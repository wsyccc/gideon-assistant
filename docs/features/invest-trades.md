+++
id = "invest-trades"
title = "Recurring-buy ledger: broker confirmation mail → agent field extraction → NAS invest_trade + backfill + invest.trades query"
summary = "Before muting, gmail-watch sends matching trade-confirmation mail to the model to extract structured fields (time, account type, symbol, side, shares, price, amount, currency, fee); code verifies numbers / symbols appear in the body and writes NAS gideon.invest_trade (message_id idempotent + read-back); read-only history backfill; invest.trades summarizes by month / symbol."
expert = "gideon-dev"
paths = ["src/gideon/invest/**", "src/gideon/connectors/invest.py", "src/gideon/dev/backlog_sql/0015_invest_trade.sql"]
design = ["docs/design/invest-trades.md"]
tests = ["tests/test_invest.py"]
+++
- The model only extracts fields (`invest-extract`); a symbol / number not in the body the model saw (`visible`: first BODY_CHARS chars, a half number at the cut does not count) → nulled + flagged; incomplete stays NULL, ⛔ never filled in; unique key `(message_id, seq)`, read back after write, too few rows → UnknownWrite, no retry.
- Model / DB down → gmail-watch does not mark seen, retries next run; backfill `services/gmail_watch/invest_backfill.py` is read-only IMAP, message_id dedup, final reconciliation.
- Query `invest.trades` (read-only, server); dashboard / returns (need market data) are separate work.
