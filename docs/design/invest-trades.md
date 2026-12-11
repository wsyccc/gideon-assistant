# Recurring-buy trade ledger

- Same entry point as gmail-watch, but **before** mute / preference muting: a hit on `config/gmail_watch.toml
  [invest]` (sender domain + trade keyword) → `gideon.invest.extract.ingest` extracts trades and writes the NAS table
  `gideon.invest_trade` (migration 0015, unique key `(message_id, seq)`). Muted confirmations are still recorded;
  whether to push still follows the normal flow.
- The model only extracts fields (registered as `invest-extract`); code backstops: symbols and numbers must actually
  appear in the body, otherwise they are nulled and flagged (`symbol_not_in_text` / `price_not_in_text` …), amounts
  must be self-consistent (`amount_mismatch`), and the source excerpt is cut by code. Incomplete → NULL, ⛔ never
  filled in or computed. `is_trade` without details → an empty shell row (`extract_empty`) + source text.
- Idempotency: if rows for the message_id exist, the model is not called again; INSERT ON CONFLICT DO NOTHING + read
  back by message_id; too few rows → UnknownWrite (no retry). Model / DB down → `retry`: not marked seen, exit 1,
  the same mail is retried next run.
- Backfill: `bin/gideon-python services/gmail_watch/invest_backfill.py [--box "[Gmail]/All Mail"] [--dry-run]` —
  read-only IMAP search by sender domain, message_id dedup, final reconciliation (scanned / candidates /
  recorded_mails / already / not_trade / failed); rerun to fill failures.
- Query: `bin/gideon run invest.trades [month=YYYY-MM] [symbol=XDIV] [group=month|symbol|detail]` (buys / sells /
  net invested per currency). A dashboard and returns (need market data) are separate work.
- The body the model sees and the only body used as evidence = `extract.visible`: first `BODY_CHARS` characters,
  cut back to whitespace; with no whitespace, a trailing digit run is dropped (so $123.45 cannot become $12 evidence).

## Off-the-shelf evaluation
- Ghostfolio (AGPL) / Portfolio Performance (EPL) import CSV; the broker has no personal trade-export API, only manual
  CSV / statements. Neither reads mail or writes the NAS database; trade data contains account info and must stay on
  our own NAS / server, ⛔ no third-party cloud.
- Decision: build it. The entry (read-only Gmail) and storage (NAS gideon DB) already exist; only field extraction
  + one table were missing. Revisit Ghostfolio for dashboards / returns later.

## Source of truth / periodic checks
- Truth = the confirmation mail in Gmail (message_id is the key); the table is a structured copy with a source
  excerpt for lookup.
- Watch `invest_backfill.py` reconciliation; a broker template change shows up as more `*_not_in_text` /
  `extract_empty` flags.

## Facts that change
- Trade time without a time zone → assume local and flag `tz_assumed_local`; currency / fee not stated → NULL,
  ⛔ never guess currency from the symbol or fill in fees. Totals only sum stored amounts; rows without an amount are
  counted in `missing_amount`.

## Agent fallback
- `invest-extract` in `config/agent_uses.toml`: model unavailable / invalid output → nothing recorded, not marked
  seen, retried next run; invented numbers / symbols are blocked by code checks (nulled, flagged).

## What may change / failure handling
- Template change: trade keywords in `config/gmail_watch.toml [invest]` are editable without code; empty shell rows
  can be re-extracted (deleting rows needs admin; avoid duplicate writes).
- DB write succeeds but read-back mismatches → UnknownWrite, ⛔ no retry, inspect `invest_trade` by hand.
