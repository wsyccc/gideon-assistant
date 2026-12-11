# Deals expert gideon-deals: sources, filtering and push

> Goal: help the owner find deals: scheduled fetches of web / forum deals, a secondary mailbox, WeChat groups, a paid
> community (zsxq), Xiaohongshu search; filter by what he cares about and push. Lifestyle category -> sent only to Alex
> via Elsa. Expert registered in `config/experts.toml` (gideon-deals), sources in `config/deals.toml`, code
> `services/deals_watch/watch.py`, schedule `deals-watch` in `config/services.toml`.
> The shared knowledge base (each offer has a validity period; expired offers are not answered) is `deals-kb.md`.

## Part 1 (live): public RSS / Atom sites

| Source | URL | Filter | Throttle |
| --- | --- | --- | --- |
| US card forum, "玩卡" (card play) category | `https://www.uscardforum.com/c/rewards/12.rss` (incl. sub-categories 信用卡 / 银行账户, credit cards / bank accounts) + threads in these categories from site-wide `hot.rss` / `top.rss?period=daily` | `kind = "discourse_heat"`: **push only heating-up threads** (below); ordinary new posts are not pushed | 60 min |
| RedFlagDeals Hot Deals | `https://forums.redflagdeals.com/feed/forum/9` (Atom) | **Not pushed** (`enabled = false`); silently ingested by the knowledge base (`deals-extract.md`) | — |

How "heating up" is judged, thresholds, once per thread: `docs/design/deals-heat.md`.

Flow (server cron `7,37 * * * *`; within a round each site is throttled by `interval_min`, 3 s between sites):

1. **Read-only fetch**: GET only, no cookies, only the registered host (https; cross-host / http redirects rejected),
   response ≤ 2MB. Pre-scan with expat (encoding from the XML declaration, UTF-16 supported); documents with
   DOCTYPE / ENTITY (usually a Cloudflare challenge page) are not parsed.
2. **Parse**: RSS 2.0 `item` / Atom `entry` -> id (guid / id / link), title, link (Atom `rel=alternate`), category, time.
3. **Dedupe, push only new** (lesson: `knowledge/gideon-dev/dedupe-scheme-switch-needs-baseline.md`): a site's first
   run only builds a baseline; afterwards compare item ids with seen items (1000 kept per site). If every item in this
   fetch is new (no overlap with last time), the push notes "may have missed items".
4. **Filter**: `[filter].keywords` (global) + the source's own `keywords`; English whole-word case-insensitive (Bell
   does not match Barbell), Chinese substring; `exclude` hits are never pushed. Unmatched / excluded new items are
   marked seen immediately (adding words later will not resurface old posts).
5. **Push**: at most `MAX_PER_PUSH` items per site per round, keyword hits first; overflow stays in `pending` with its
   content. Links go to Alex's DM via `notify.owner_push` category `deals`; body format in `deals-push.md`. Before
   pushing, `inflight` items, `tries` and the request ID are synced. On restart the executor's receipt store is
   checked: no receipt -> keep the count, `failed` adds one try, retries use a new ID, give up after three failures.
   `succeeded` -> marked pushed; `running`, `unknown` and legacy ID-only batches are treated as ambiguous and marked
   pushed. On store-identity mismatch or read failure the batch is kept. State is written atomically with mode 0600
   (fsync file before replace, fsync directory after). If state cannot be read, pause and alert `deals.ops`.
6. **Site changed / unreachable**: 3 consecutive rounds with no fetch or zero parsed items -> category `deals.ops`
   (system bot, Alex only), at most once per site per day (alert request_id includes the failure count, so a failed
   alert can be resent next round); one successful round resets the counter.
7. **Dev / dispatched sessions**: without `--real` = dry-run (executor does not really push, returns failed) using a
   draft copy `state.dry-run.json`, never writing the real state; `--real` pushes for real and writes real state (at
   most one real push per session).

Ops: `bin/gideon-python services/deals_watch/watch.py --source <id> --peek` (fetch and show what would be pushed, no
state I/O), `--source <id> --force` (fetch this site now), `--source <id> --forget N` (for acceptance testing: remove
the latest N from seen), `--source <id> --read <post URL>` (read one post, showing the text the summary would get),
`--real` (push for real from a dev session; default dry-run). State `~/.local/state/gideon/deals/state.json`, log
`watch.log` in the same directory.

## Source approaches (four login-only sources)

Read-only access plans for the secondary mailbox (Hotmail), the zsxq paid community, a Xiaohongshu secondary account
and WeChat groups, with their boundaries, are in `docs/reference/deals-sources.md`. Supported in code: zsxq
(`kind = "zsxq"`, `deals-zsxq.md`) and Hotmail (`kind = "hotmail"`, `deals-hotmail.md`); neither is configured in the
public config. Store-only wiring: `deals-watch-wiring.md`.

## Evaluation of existing solutions

- Candidates: RSSHub (MIT, active), feedparser (BSD-2, active), third-party deal bots (closed / need accounts), an
  in-house fetcher. RSSHub needs another container and outbound requests; feedparser adds a dependency; bots require
  handing over accounts (rejected).
- **Decision: build it** — both sites ship standard RSS / Atom; ~100 lines of stdlib `xml.etree` is smaller and more
  controllable. Re-evaluate RSSHub (on ubuntu4) for a site without RSS.

## Source of truth and periodic checks

- Source of truth = each site's own RSS / Atom (the forum post is authoritative; push summaries are paraphrases and
  always link the original).
- Periodic check = cron every 30 minutes, each site throttled by `interval_min`; 3 consecutive rounds without parsed
  items -> alert.
- Watch words / categories follow the owner's instructions, recorded in `config/deals.toml`.

## Deriving facts that change

- New vs. old = compare item ids with seen items, not publish time (posts get edited and bumped; times are unreliable).
- Offer validity (when it expires) belongs to the knowledge base; this part only pushes "there is a new post", not
  whether the offer is still valid.

## Agent fallback

- Filtering is by keywords (code); the body is assembled by code so it already passes the exit gate (`deals-push.md`);
  the exit gate does not call a model.
- Per-thread deep summaries (read first post + replies, model writes, code verifies quotes): `deals-digest.md`;
  without an agent the push lists only titles + links.
- On parse failure / site change, items are **not** guessed from HTML by a model (pushing a fake offer is worse than
  pushing nothing): alert Alex, and a gideon-deals session fixes the parser or URL.

## What may change / failure handling

- Site changes RSS URL / adds Cloudflare: 3-round alert -> `--peek`, update `config/deals.toml`. The forum's JSON is
  already challenged; if RSS is too, evaluate a logged-in approach (needs owner sign-off).
- Too noisy / too quiet: the card forum only pushes heating-up threads; raise or lower `[source.heat]` thresholds
  (source of truth `config/deals.toml`).
- Category path / reply-count format changes: no post counts parsed from the category feed -> 3-round alert; fix the
  parser (`COUNTS_RE`) or URL.
- Missed posts: at RFD peaks 30 minutes may exceed the feed's 15 items -> push notes "may have missed items", logged;
  the interval can be lowered (hard floor 15 minutes).
- Push failure: not marked seen, retried with a new request_id, give up after 3; `unknown` is not retried (better to
  miss one than to send a duplicate).
- Alex only: category `deals` is `feishu_to = "dm"` without `notify_sam`; add a separate category if Sam wants it.
- Account-ban risk exists only for login sources (zsxq / Xiaohongshu / WeChat); each plan states its limits. Public RSS
  needs no login and carries no account risk.
