# Deals: read-only Hotmail mailbox source

> Main doc `deals.md` (same dedupe / push / alert path). Code `services/deals_watch/hotmail.py` (authorization, token
> refresh, read-only IMAP, parsing, reminder text) + `watch.py` (`_hotmail_items` / `_hotmail_failed`); source kind
> `kind = "hotmail"` in `config/deals.toml` (supported, but no mailbox is configured in the public config); tests
> `test_hotmail.py`.

Requirement: read a secondary Hotmail mailbox that only receives promotions, filter by sender / keyword, push only to
the owner via Elsa. The refresh token lives only in the server's secret store; authorization is automated up to the
step the owner must click, for which he gets a link + code.

## What gets pushed

Mail is never forwarded as-is. Store-only mode (`notify = false`, `deals-watch-wiring.md`) was the first step; with
`judge = true` each new mail is read by a model, only worthwhile ones are pushed and offers go to the knowledge base
(`deals-mail-judge.md`).

## Measured on the server

| Item | Result |
| --- | --- |
| Auth | `outlook.office365.com:993` advertises `AUTH=XOAUTH2 … LOGINDISABLED`: OAuth2 only; scope `https://outlook.office.com/IMAP.AccessAsUser.All offline_access`, endpoint `login.microsoftonline.com/consumers` |
| App identity | Thunderbird's public client id `9e5f94bc-…` (public client, no secret): devicecode returns 200 (8-char code, `https://www.microsoft.com/link`, 900 s, 5 s interval), token endpoint returns `authorization_pending` ⇒ no Azure app registration needed |

## Authorization (once)

`bin/gideon-python services/deals_watch/hotmail.py auth --notify --real` (run from the main session; without
`--notify` it only prints to the terminal): request a code -> send Alex via Elsa (category `deals`) "within 15 minutes
open the link, enter the code, sign in with this mailbox, click accept" (the consent page shows Thunderbird; stop if
the message cannot be sent) -> poll (`slow_down` adds 5 s; stop on denial / expiry; give up after 5 consecutive
connection failures) -> **log into IMAP once with the new access token and open the inbox read-only** (a different
mailbox or IMAP disabled fails here, and nothing is stored) -> take `watch.lock` (so a round's write-back cannot
interleave) and write `deals-hotmail.refresh`; success only if the returned sha256 equals the local one -> Elsa
confirms. Exit codes: 0 ok / 1 failed / 3 denied or expired / 4 secret-store write ambiguous (check the next round's
log first; do not rerun immediately). The secret store is read and written only on the server (`RUNS_ON`; `--peek`
elsewhere reports "server only"; never pull the token over ssh). IMAP always uses `ssl.create_default_context()`
(imaplib does not verify certificates by default, so an impostor server would receive the access token).

## Each round

- cron 7,37, `interval_min = 30`. No refresh token in the secret store yet = **not authorized: skip and log only, not
  a failure / alert**.
- Refresh access token -> XOAUTH2 -> EXAMINE inbox -> `UID SEARCH SINCE <30 days ago>` -> drop anything below the
  **baseline floor** (recorded when building the baseline as `floor = {UIDVALIDITY, max UID at the time}`: if a few new
  mails are deleted, older mails sliding into the window are not treated as new) -> headers of the latest `LATEST` (30)
  -> dedupe by Message-ID (newest copy kept); missing / malformed IDs use "UIDVALIDITY:UID". imapfetch raises on
  non-ASCII Message-IDs, so headers are parsed locally as a fallback. UIDVALIDITY changed = the server renumbered UIDs:
  rebuild the floor, no push this round.
- **Only unseen mails not already pending are read in full**: chunked `BODY.PEEK[]<0.2000001>` (mails without a
  reported size cannot over-read), over 2MB not parsed; never descend into mails forwarded as attachments; the
  baseline round reads no bodies. If the window still has older mails and everything seen is new -> note possible gaps.
- Read-only is a code gate: `hotmail.ReadOnly` exposes only EXAMINE, UID SEARCH, UID FETCH (only `BODY.PEEK` /
  `RFC822.SIZE`; `BODY[]` / `RFC822` / `BINARY[]`, which mark mail read, are rejected), with no STORE / COPY / MOVE /
  EXPUNGE / APPEND.
- Item: title = subject, 【】 = sender name, link = the http(s) "View in browser / 在浏览器中查看 / 网页版" (same, in Chinese) link in the
  mail (host part may only be hostname + port; no userinfo / markdown markers; no link if the hostname contains
  gate-blocked words; otherwise "no web version, see the original in the Hotmail inbox"), followed by the send time
  (family time zone) and the first 90 chars of the body (only the first 4000 chars are scanned; zero-width fillers,
  link annotations and the web-version line removed). Full subject + sender + first 100k chars of body are used only
  for keyword / exclude filtering and never enter the pending queue / state. Then as in `deals.md` (baseline first,
  push only new, failed retried with content 3 times, unknown not retried, persist before push). Mail pushes set
  `force`: already deduped by Message-ID, so identical title + body means two real mails, which must not be swallowed
  by the push service's 24-hour same-content dedupe.
- Filtering (only with `notify = true`): default `match = "all"`; with `match = "keywords"`, **a sender hit
  (`senders`: full address, or "domain / @domain" including subdomains) or a keyword hit** is pushed, ⭐ marks the hit;
  `exclude` still blocks.
- Write-back: Microsoft returns a new refresh token on refresh (the old one stays valid); write back at most every 12
  hours. Re-read before writing and do not overwrite if it is no longer the one used; on write failure / read-back
  mismatch keep the old one; dry-run / `--peek` never write back. State `rt` only stores the first 16 hex of sha256
  and the time. A manual `secret put` does not take the lock, leaving a millisecond race with write-back (until the
  secret store supports conditional writes).

## Failure handling

| Case | Trigger | Action |
| --- | --- | --- |
| Grant rejected (`invalid_grant` etc.: password changed, consent revoked, unused too long) | same grant, 2 rounds in a row | Remind Alex once via Elsa "ask the main session to resend the Hotmail authorization code" (once per grant; failed -> remind next round; persisted before push, a crash replays the same request_id, skipped if the secret store already has a new grant); cleared once reading works again |
| IMAP login refused (IMAP disabled?) / app not recognized (`invalid_client`) | 3 rounds in a row | `deals.ops` "login refused", once a day |
| Unreachable / 5xx / search failed / secret store unreachable | 3 rounds in a row | `deals.ops`, once a day |

Refresh tokens / access tokens / XOAUTH2 strings / device codes never appear in logs, pushes, state or exception
strings (Microsoft errors keep only the error code and AADSTS number); locked by tests.

## Source of truth / derivation / fallback

Source of truth = the original mail (pushes are excerpts with a web link or a pointer to the inbox); checked every 30
minutes. New vs. old by Message-ID / baseline UID floor, never by date (promo dates are batch times); refresh-token
lifetime is not hard-coded. Reading, dedupe and links are code; per-mail judgement is in `deals-mail-judge.md`.

## What may change / failure handling

- Thunderbird's client id blocked (`invalid_client` -> `deals.ops`): register a public-client app for personal
  Microsoft accounts, set the source's `client_id`, re-authorize. IMAP disabled / scope changed: switch to Graph.
- Too many pushes: `--peek` for senders; judging caps in `deals-mail-judge.md`. Over 30 mails between rounds: "may have
  missed items"; lower the interval (floor 15 minutes).
- Alex only: category `deals` (Elsa DM). Authorization uses the secondary mailbox, never the primary one.
