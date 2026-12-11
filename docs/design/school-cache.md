# School content cache

> Readers: anyone changing `school_cache.py`, the `school_content` table, or the bot's cache logic. Criteria live in
> code header comments and tests; this page explains why and where the boundaries are.

## Why
Everything seen in Klasso / EXS (requested lookups or automatic scans) is cached on the NAS and indexed. Next time the
index is searched first and a hit answers immediately. If a parent later says the answer is wrong, the agent must
recognize **semantically** that the cached content is suspect, look it up live, reply, and update the cache.

## Structure
| Part | Where |
| --- | --- |
| Storage | NAS PG `gideon.school_content` (`0011_school_content.sql`), version rows + single-transaction function `school_content_put()` (advisory lock serializes concurrent writes per id; from 0012 it checks base_hash inside the lock and returns retry on conflict) |
| Write entry | `school_cache.ingest(source, items)`: exs_watch all announcements + PDF attachment text each round; klasso_watch all items each round; live results of `school.exs_search` / `school.klasso_search`. Never raises |
| Dedupe / versions | Content hash (kind/klass/title/body/attachments/captions/url). If a write lacks attachment text / captions and the attachment urls equal the old version's -> reuse the old values (body-only scans don't bump versions); changed / removed attachments are not reused; new exs_watch announcements are ingested after gather, with PDF text |
| Vectors | friday qwen-proxy embeddings (`dev/embed.py`), unit vectors stored as `real[]`, cosine = dot product computed in the DB; unavailable -> text only, `backfill` fills later |
| Retrieval | `Cache.search`: in-DB keyword counts + cosine over 60 candidates, then a 0.5/0.5 normalized blend in Python; pure-semantic hits need cosine ≥ 0.3 (measured: Chinese question vs English announcement ≈ 0.33–0.47 with noisy ranking, so Elsa's tool hint says to query in English and group prefetch has a "last 14 days" fallback); filters by source / date / class; no query = most recent. For "all of a kind" (e.g. EC newsletters) use `Cache.titled(source, words, since=)` (title contains all words, no 60 cap, full body) |
| Freshness | Source's last confirming scan (`max(verified_at)`) older than `[freshness]` hours = stale; for complete-list sources (exs) also per item: not confirmed by the latest scan (>2h behind) = possibly withdrawn / edited = stale (`possibly_withdrawn`). Klasso items naturally scroll out of the feed window, so they are not judged per item |
| Read side | Capability `school.cache_search`; system prompt rule 6 and `datasources.toml` school-cache say "check the cache first for school content" |
| Invalidation | `bot.cache_challenged`: only when the thread's previous answer came from the cache (`Reply.cache_used` / prefetch); the model says YES semantically -> `cache_bypass`, `agent.run_tc` blocks the cache tool; reusing the old answer without calling a tool is not accepted either (nudge once; still no live lookup -> fixed reply "could not verify live", thread record kept); live results are ingested to update the cache and the record is cleared |
| Group binding | `config/school_cache.toml [[group]]`; @Elsa in a school-bound group -> `prefetch_block` (semantic + keyword hits; with no hits, the latest 3 from the last 14 days) added to the context |

## Boundaries / not done
- The cache only holds content **seen by scans / searches**: full Klasso conversations and unopened conversations are
  excluded (same boundary as Klasso search).
- `image_caption` is written only when a watcher pipeline provides one (klasso_watch summaries don't yet).
- Group chat_ids are added to config only after confirmation (never guessed); @Elsa once in a group logs it to
  `group_chats.jsonl`.
- The semantic check costs one Qwen call, only in threads with a cached answer; Qwen unavailable = False (cache rules
  apply, with the freshness threshold as backstop).

## Off-the-shelf options
Candidates: ① pgvector (the NAS PG package lacks the extension; data is < a few thousand rows); ② SQLite FTS5 (another
database, off the NAS); ③ Meilisearch / Qdrant (another resident service); ④ this design: PG arrays + in-DB dot product
+ `position()` keywords, embeddings via the running friday qwen-proxy. Maintenance: ④ adds no component; ①②③ each add
an upgrade and backup surface. License / security: no new dependency or port, content stays at home.

Decision: build on existing PG + the embedding proxy (small data, no new services); revisit pgvector at 10k+ rows.

## Sources of truth and monitoring
Truth = the portal / Klasso; the cache is a copy. exs-watch (daily) and klasso-watch (15 min) ingest every round and
refresh `verified_at`; a stalled watcher makes the cache stale, so lookups go live.

## Facts that change
No hard-coded dates: Klasso notifications without a year use `when_day(ref)` to infer "the latest such month-day not
after the scan day"; freshness thresholds come from `config/school_cache.toml`; "fetched on <date>" is converted from
`fetched_at` in the family time zone.

## Agent fallback
Code does ingest, versioning, retrieval, freshness, cache-tool blocking and prefetch. The only model use is the semantic
check "the cached answer is wrong" (Qwen YES/NO via the direct Qwen tool loop, registered in chain_exceptions as
elsa-bot). Model unavailable / garbled -> False, falling back to cache rules + freshness; prefetch / embedding failures
silently fall back to keywords or recent items and never block a reply.

## What will change / when it goes wrong
- Portal redesign / field changes: parsing lives in exs_watch / klasso_watch; ingest only consumes their parsed items.
  Broken parsing = the watcher alerts; the cache just stops updating (stale).
- Wrong cache content: a parent says so -> live re-query -> new version; or set the row `is_current=false`.
- Table / migration changes go into a new numbered `*.sql` (never edit 0011); changing the embedding model requires
  recomputing the whole table (`embedding=NULL`, then `backfill`).
- On-demand search gives attachment text to the cache only when **all** PDF attachments were read (partial reads never
  overwrite a complete cache); Klasso items not re-confirmed by the latest scan are marked `not_reverified` in results

- Test isolation: `default_cache()` returns None under pytest (`"pytest" in sys.modules`), because watcher tests under
  services/ are outside the tests/conftest seal; to test the DB, pass `cache=` explicitly with the `pgdb` fixture.
- Cross-page wiring: the bot records `cache_threads.json`, the challenge prompt adds "must look up live first",
  `live_checked=False` keeps the record; klasso_watch ingests every round (including baseline).

## Concurrency and verification
- `school_content_put` (0012) checks the caller's `base_hash` (hash of the current version its attachment merge was based
  on) inside the advisory lock; if it changed it returns `retry` and `put_many` re-reads and re-merges (max 3 times).
- Incomplete attachment reads: exs_watch calls `ingest(partial=…)`; if the cache already has attachment text and the
  attachment url is unchanged, the old text is kept, otherwise this partial text is stored.
- Each `school.klasso_search` result carries `live` (key present in this round's refreshed items); `agent.live_ok`
  requires a successful refresh and all hits live (or no hits) — mixed old items don't count as live verification.
- `prefetch_block` adds "may have been updated" to not_reverified / possibly_withdrawn items.

## Images and routine extraction
Klasso rows keep the image address in the `url` column (identity is host+path only, `url_identity`; a re-signed URL is
not a new version); `Cache.set_caption` writes back live transcriptions, and `cache_search` hits on posts with images are
transcribed on the spot; migration 0018 refreshes the url on the same hash. See `docs/design/school-know.md`.
