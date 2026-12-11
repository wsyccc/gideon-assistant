# Deals: integration plans for the four login-gated sources

> Split out of `docs/design/deals.md` (8 KB single-page limit). The public RSS part, filtering and push rules live there.

Design boundaries set by the owner are noted per source.

## Deals mailbox (a secondary Outlook account)

- **Shipped** (`docs/design/deals-hotmail.md`): Outlook.com **read-only IMAP** (`outlook.office365.com:993`) + OAuth2
  XOAUTH2; no Azure app registration - uses Thunderbird's public client id with the device-code flow. The refresh token lives
  only in the server's secret store (`deals-hotmail.refresh`). Parsing reuses `services/gmail_watch/imapfetch.py`; dedup by
  Message-ID, push only new mail, filter by sender / keyword, push only to the owner.
- Alternative: Microsoft Graph `/me/messages` (same grant, read-only `Mail.Read`).
- Address: alex.alt@example.com. Owner action: authorise once within 15 minutes of receiving the link + code from Elsa
  (`hotmail.py auth --notify --real` sends the code).

## Paid community group (zsxq)

- **Shipped** (`docs/design/deals-zsxq.md`): `api.zsxq.com/v2/groups/00000000000000/topics?scope=all&count=20`, cookie
  `zsxq_access_token` (secret store `deals-zsxq.token`) + the web client's signature headers; one page every 2 hours,
  dedup, push only new.
- Credentials have a fixed 30-day life (`X-Expire-In`, not renewed by use) and login is QR / SMS only => no automatic
  re-login: Elsa reminds once (with steps) 2 days before expiry and once after 2 consecutive rejected runs; 2 consecutive
  signature failures -> `deals.ops`.

## Xiaohongshu (dedicated secondary account)

- Decision: a **dedicated secondary account** only (never the main account, no third-party data brokers), searching keywords
  at very low frequency from a real browser on a local machine; credentials / session stay on that machine. Keywords
  (Canadian carrier offers) are maintained in `config/deals.toml`.
- Plan: a dedicated browser profile (read-only via CDP), 2-3 runs a day, one page per keyword; on captcha / HTTP 461 stop for
  the day and alert; never auto-solve captchas.
- Owner action: register the secondary account and log in once on that machine.

## WeChat groups (main account - must never be banned)

- **Primary path is a tablet backup** (`docs/design/deals-wechat-ipad.md`): a tablet signed in to the main account stays
  plugged into a local machine; every 3 hours the server has it take an incremental local backup -> reads WeChat's plaintext
  SQLite from the backup (compressed columns decoded with MsgDict) -> new messages from 3 groups are redacted, chunked and
  stored in `deals_raw`. No jailbreak, WeChat itself untouched. The desktop route below is retired.
- Former decision: desktop client on a local machine, read via the macOS **accessibility tree, read-only**, OCR fallback;
  never send / inject / use protocol accounts (wechaty padlocal etc. have ban reports) / decrypt the local DB (needs SIP off;
  keys unavailable on recent versions). Low frequency (visible messages every 30-60 minutes).
- Groups: three deals-focused community groups.
- Zero-touch fallback considered: WeChat notification previews from the macOS Notification Center DB (unmuted groups only,
  truncated). The read-only helper and its guardrails are in `docs/design/deals-wechat.md`.
