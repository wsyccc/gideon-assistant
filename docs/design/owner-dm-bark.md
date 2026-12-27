# Feishu can't send → Bark fallback

> Split out of `owner-dm.md` (8KB page limit). Send entry, categories and dedup key: `owner-dm.md`; flow chart: `notify-flow.md`.

Design decision: when Feishu can't send, use Bark.

All five `shared.*` categories set `bark_fallback = true` (`notifycat` allows it for verbatim categories, still ⛔ also_bark):
- **Nothing at all sent via Feishu** (App Secret unreadable / NAS DB unreachable / token exchange failed / Feishu clearly rejected the verbatim card) → fall back to the self-hosted Bark on server, result `ok=true`,
  `channel="bark-fallback"`, `feishu_error=…`, `message_id=""` (exit code still 0; the pool receiver answers 200 + `channel`). An unreadable secret exchanges the token in `notifydeliver.prepare`
  first, so it is "failed before sending", not "outcome unknown" (⛔ don't move it back to failing at the first send).
- **Feishu outcome unknown and nothing confirmed delivered** (timeout / 5xx / disconnect) → better duplicate than lose: also push a Bark (starting with "Feishu outcome unknown, may have been delivered"),
  but the result stays unknown / exit code 3 (⛔ callers don't retry). First message delivered but a continuation failed → no Bark. Feishu success → no Bark (⛔ never both).
- Bark body (`notifyflow.bark_view`): a first line explaining why it came via Bark; fragments after `#` in URLs and `#k=` keys (phone re-authorisation page) become `#<略>` (omitted; Bark goes through Apple push, scheme case-insensitive);
  over 1400 chars, or title + body over 3500 bytes as JSON (APNs payload limit 4096; Chinese is 3 bytes, quote / backslash escapes grow) → truncated, pointing to server's receipt
  (`bin/gideon receipts` has the full text). Bark reads only server's local `~/.config/gideon/bark.env` (600 cache), ⛔ no dependency on the NAS.
- Covers only "Feishu unavailable": pre-send content / routing rejections (`NotifyRejected`: over-long command line, wrong route for Elsa-DM-only categories) ⛔ don't go to Bark; an error in the Bark script before the request (not configured) = surely not sent (failed → pool 502 retry),
  only a transport break is unknown. Without a title the first body line is used, keys masked before stripping hashes (`title_from`).
- When the caller named someone else with `to` (without alex) ⛔ no fallback (Bark only reaches Alex's phone). Exceptions the connector didn't expect, such as Feishu returning non-JSON 200: at token exchange = failed before send (fallback);
  after sending = outcome unknown, the delivered list preserved (`notifydeliver.run` turns it into NotifyUnknown). A dedup-hit reply carries `channel=bark-fallback` (from the original receipt's `dedup_channel`).
- Only once: a successful fallback receipt is succeeded; the same category + title + body within 24h = dedup, not resent after the NAS recovers; same request_id replays the original result.
- Bark also fails: `send` reports failed (Bark clearly rejected) / unknown (no response); `error` in `sent.jsonl` (keys masked) + one stderr line (pm2 log): surely not accepted says both Feishu and Bark failed to deliver,
  no response says the Bark fallback got no response (may have been accepted, ⛔ don't report as surely undelivered), ⛔ never silently dropped; bodies echoed by dev-session dry-runs aren't recorded.
- Drill: run `bin/gideon-owner-dm send … --real` on server with `PGHOSTADDR=192.0.2.1` (black-hole address) so the NAS DB is unreachable, a true "NAS down".

## Existing-solution review

Candidates: (1) each caller pushes Bark itself on Feishu failure (dev-harness barkpush): every caller duplicates the logic and gets no receipt / dedup; (2) a new Bark channel:
violates "notifications only exit via `notify.owner_push`"; (3) reuse the existing `bark_fallback` edge of `notify.owner_push` (PushFlow `fallback`) + the self-hosted Bark
(maintenance: this repo; license: own code + self-hosted bark-server; security: Bark key only in the 600 cache on server, keys masked in bodies).
Conclusion: build it (small change) — reuse the existing fallback edge, just allow
`bark_fallback` on verbatim categories; no new library or channel.

## Source of truth and periodic review

Truth of the fallback switch = `bark_fallback` of `shared.*` in `config/notify.toml`; truth of delivery = executor receipts (`channel=bark-fallback`) and
`sent.jsonl` (`channel` / `error`). Watch the count of `channel=bark-fallback` in `sent.jsonl`: any means Feishu or the NAS had trouble.

## How changing facts are derived

Adding / removing categories only changes `notify.toml` (`notifycat.load` applies the verbatim checks); the APNs 4096-byte limit and Bark truncation thresholds are constants
(`notifyflow.FALLBACK_*`); the server address / Bark key are in the secret `bark.env`, not in the repo.

## Future changes / failure handling

- Neither Feishu nor Bark delivered: check server's `sent.jsonl` and the pm2 `pool-notify` log for the line saying both failed, then `bin/gideon receipts` for the request_id.
- A pool retry of the same alert gets the same request_id and replays the failed receipt (known leftover); to resend by hand change `--request-id`.
- Only tighten, never loosen: verbatim categories ⛔ don't also send Bark, ⛔ no fallback for rejected content or requests naming someone else.
