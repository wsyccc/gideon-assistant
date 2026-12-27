# Deals: read-only zsxq (paid community) source

> Main doc `deals.md` (same dedupe / push / alert path). Code `services/deals_watch/zsxq.py` (client, parsing,
> credential lifetime, reminder text) + `watch.py` (`_zsxq_items` / `_zsxq_failed`); source kind `kind = "zsxq"` in
> `config/deals.toml` (supported, but no group is configured in the public config); tests `test_zsxq.py`.

Requirement: read-only access to a paid zsxq group, one page every 2 hours, dedupe and push only new; the login
credential lives only in the server's secret store. Keep it alive and record its real lifetime; if automatic re-login
is possible, use it as a fallback; otherwise remind the owner once via Elsa with steps, only when it is really invalid,
and never hammer the login endpoint.

## Measured on the server

| Item | Result |
| --- | --- |
| Read posts | `GET https://api.zsxq.com/v2/groups/<group id>/topics?scope=all&count=20`, cookie `zsxq_access_token` + the web client's UA / Origin / Referer -> 200 `resp_data.topics`. Without a signature the first 4 calls succeed and the 5th returns 1059 ⇒ **signatures are spot-checked**, so every request carries one like the web client (`zsxq.sign_headers`: SHA1(url timestamp request-id), no secret key) |
| One page | 20 topics ≈ 5 days of posts |
| Credential lifetime | Response header `X-Expire-In` = seconds remaining (a fresh login showed ≈ 29.3 days ⇒ **fixed 30 days** from login); no Set-Cookie returned |
| Renewal | Web client code: when `x-expire-in` < 600 s it prompts "this login will expire in …" and asks the user to log in again ⇒ use does **not** renew it; keep-alive cannot extend it |
| Re-login | Login page offers only WeChat QR scan or phone + SMS code (with slider); password login is dev-mode only ⇒ **no automatable re-login** |
| Failure codes | HTTP 200 + `{"succeeded": false, "code": N}` (from the web client's error table, excerpted in `zsxq.AUTH` / `MEMBER` / `SIGN`) |
| Topic URL | web route `group/:group_id/topic/:id` ⇒ `https://wx.zsxq.com/group/<group>/topic/<topic>` |

The real lifetime is recorded per credential in state `tokens` (first 16 hex of sha256 -> first / latest successful
read, expiry derived from `X-Expire-In`, first rejection time); `--peek` and each round's log print "N days left
(expires around M/D)".

## Reading and pushing

- Read-only: `zsxq.Client` only GETs the topics / in-group search (`deals-live-search.md`) URLs (https, api.zsxq.com,
  no port / userinfo, never follows redirects), ≤ 2MB. The credential is loaded from secret `deals-zsxq.token` into
  memory and never written to logs / state / exception strings. Every 2 hours (`interval_min = 110`, cron 7,37).
- Parsing: rich text `<e type=… title="%xx"/>` in topic bodies (talk / Q&A / task) becomes text; title = first line of
  the body (≤ 60 chars), summary = the next few sentences (links -> 〔链接〕 "link", image count noted). Topics from
  other groups and non-numeric ids are dropped; lone surrogates / control characters removed. Topics present but none
  recognizable = redesign (3 rounds -> deals.ops); an empty list = the group has no posts yet (valid, baseline built).
- Dedupe / push: same path as RSS sources (baseline first, push only new by topic id, failed retried 3 times, unknown
  not retried, `deals.md`). A paid curated group pushes everything by default (`match = "all"`); watch words are
  searched in the full text (which never enters the pending queue). One line per topic "[title](topic URL)(author):
  first few sentences"; the body passes the plain-language gate by itself.
- Deep summaries are not wired yet (needs a topic+comments -> thread adapter). Each page is also stored locally (a
  fallback when live search cannot connect; empty pages do not refresh the timestamp).

## Rejected / about to expire

- Action only after the same kind of rejection with the same credential on 2 consecutive rounds (≈ 4 hours), so
  transient blips do not disturb anyone (unreadable + rejected, or old + new credential, never combine into 2 rounds;
  `refused`):
  - **Login expired** (401) -> remind Alex via Elsa (category `deals`) **once per credential**, with steps to replace it
    (open ego on friday, scan-login in the browser and say so; the system fetches the credential, stores it and test-reads
    it, `site-login.md`; ⛔ no more copying the cookie from devtools). Once the reminder is
    delivered the credential is considered dead: not used for 24 hours, then rechecked once (no further reminder if
    still rejected); a new credential in the secret store (sha changed) is picked up next round. A failed reminder does
    not mark it dead; the next round reads again and re-reminds if still rejected (new request_id each time).
  - **Membership / trial expired, not a member** (1005 / 1027 / 1039 / 14210) -> remind once via Elsa "your call
    whether to renew"; never ask for a new credential (useless); keep checking, and reading resumes the round after
    renewal.
  - **Signature failure** (1059) -> `deals.ops` once a day (three-part plain text): gideon-deals must re-derive the
    signature algorithm (a code issue; the owner need not act).
  - Reminders are persisted with content to `remind_inflight` before push: if the process exits before recording the
    result, the next round re-pushes the same request_id and content (the executor replays if it already received it,
    otherwise sends). request_id has a random segment (dry-run copies cannot collide). Once the credential reads again,
    "reminded" is cleared. Rejected rounds reset the "consecutive unreadable" counter.
- **About to expire**: expiry derived from `X-Expire-In` (> 400 days treated as unknown); with fewer than
  `remind_days` (2) days left, remind once in advance via Elsa (once per credential; 0 = off; the title rounds the days
  left to the nearest integer; to check whether it was sent, search the whole log for `提醒「` (reminder title) and the receipts). The expiry date is
  known, so an early reminder keeps pushes uninterrupted; a real invalidation still triggers its own reminder.
- **Rolling renewal**: if an accepted response sets a new valid credential via Set-Cookie, re-read the secret store
  (file lock shared with live search) and `secretstore.put` only if it still holds the value used (verified by
  read-back; a fresh manual replacement is never overwritten). Rejected responses and cookie deletions are never
  written. dry-run / `--peek` write too (not writing could lose the login).
- Credential missing from the secret store = unreadable (3 rounds -> deals.ops "cannot load login credential").

## Evaluation of existing solutions

- Candidates: open-source zsxq spiders (mostly unmaintained, full crawls risk bans), RSSHub route (extra resident
  container) / third-party monitors (closed; credential leaves the server — ⛔ `safety.secrets-stay-on-host`), or stdlib
  reading one topics page. Decision: build it — one read-only endpoint, ~100 lines of stdlib, credential only in
  memory; dedup / push / alerts reuse deals-watch.

## Source of truth / derivation / fallback

- Source of truth = the original topic (pushes excerpt it with the topic URL); credential = secret `deals-zsxq.token` (Alex logs in and says so, the system
  fetches and stores it, `site-login.md`).
  One page every 2 hours, compared by id (not post time, which edits / pinning change).
- Expiry = time `X-Expire-In` was read + its value, recomputed each round, never a hard-coded 30 days; dates use the
  family time zone.
- No model here: on parse failure / API change, 3 rounds -> deals.ops and a gideon-deals session fixes the parser;
  never ask a model to guess topics from JSON.

## What may change / failure handling

- Re-login every 30 days (QR scan): reminders 2 days before and on invalidation; topics older than one page (~5 days)
  may be missed -> "may have missed items".
- Signature algorithm changed (repeated 1059) -> deals.ops; re-derive from the web client.
- Membership expired -> one Elsa reminder; the owner decides.
- Anti-abuse: 12 one-page requests a day; on 403 / frequent failures raise `interval_min`, never rotate IPs / accounts.
- Cross-source duplicates (e.g. WeChat groups) are deduped by knowledge-base extraction.
