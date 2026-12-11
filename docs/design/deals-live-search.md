# Deals live search · truly live: group full-text search / forum full-text search / name-aware terms / topic filtering

> Feature card `docs/features/deals-kb.md` (group client lives in `deals-watch`); triggering / dedup / DM in `deals-live.md`,
> answer format in `deals-answer.md`. Code: term extraction `src/gideon/deals/live.py` (`groups` / `star_words` /
> `forum_query` / `relevant`), term table `config/deals_search.toml`; background lookups `services/deals_kb/live.py`
> (`star_live` / `real_star_search` / `forum_full` / `pick`); group search URL and parsing `services/deals_watch/zsxq.py`
> (`search_url` / `parse(search=True)`); tests `tests/test_deals_live.py`, `services/deals_watch/test_zsxq.py`.

Motivation: a question about routing a card's airline credit to a specific airline found nothing in the KB; live search then
only scanned a small local copy of group posts, searched the forum by a generic card tag, the web search failed, and the DM
carried irrelevant posts - while a plain in-group search for the airline name returned many guides. Design decision: search
the community live, and extract the question's specific names as search terms.

## Flow

1. **Term groups** (at lookup time, `live.groups`, offline): the question is scrubbed first (emails / links / long numbers /
   family names, as `_scrub`), then concepts are recognised layer by layer (a group = one concept's Chinese and English
   spellings; matched text is blanked before the next layer; within a layer each concept matches the same text, so one
   phrase can yield an airline group and an "airline credit" group; a match fully inside a longer spelling of another group
   doesn't count): term-table names (name: e.g. 西南 / Southwest) and topics (topic: e.g. airline fee credit) -> English words
   in the question (expanded via the slang table: csr -> Chase Sapphire Reserve) -> Chinese slang (商白 -> Business Platinum)
   -> Chinese catalog words -> unknown Chinese fragments (2-6 chars after removing source names / question phrasing /
   function words, max 2) -> merchant names (catalog node aliases like amex, ranked last). Multi-word English slang expansions
   form one group. Records also store `groups`; search / dedup words add each group's first spelling (previously every Amex
   question collapsed to "amex"); Chinese questions add English spellings for web search. Unknown Chinese fragments never
   leave the host (could be passwords / private matters) and are only used for local filtering. `wanted` (did the KB answer?)
   also judges by concept groups and does not let specific names pass loosely (`strict`).
2. **Group full-text search** (`star_live`): `star_words` takes the first spelling of the first 3 groups (Chinese first) + the
   first name's English (<= 4 terms, never the whole sentence); one `GET api.zsxq.com/v2/search/groups/<group>/topics?
   keyword=<term>&count=30` per term (`zsxq.Client` allow-listed paths, same cookie + signature headers, credentials only in
   memory; a refreshed credential returned by the API is written back first under the same file lock the watcher uses, then
   parsed), 3 s apart, covering all history. Rejections that won't change with another term (expired credential / membership /
   signature / secret store) -> stop (never keep hitting it); no term succeeded -> fall back to stored posts, noted "live search
   unreachable", counted as incomplete; some terms failing is also incomplete.
3. **Forum**: tag RSS first (English of specific names as tags first), then one Discourse full-text search
   `/search.json?q=<first two groups>` (last: it often returns a Cloudflare challenge, which could taint the tag reads).
   Full-text snippets are from the matching reply (the prompt states which reply), never the author's own words; age uses the
   matching reply's date; dedup by topic id. A non-search response (error object) = failed. Full-text blocked but tags read ->
   counted as checked with "full-text blocked" on the source line; no tag read -> not checked.
4. **Filter by the question's subject** (`relevant`, only with groups; old records use search words): a specific name match
   suffices; otherwise with 2+ recognised concepts (excluding fragments / merchants) 2 must be mentioned, with 1 that one;
   no concepts -> a fragment; merchants only -> the merchant. Per post keep the higher-scoring copy (tag RSS first post / full-
   text reply); when a full thread is read and the matched reply isn't among the latest ones, the snippet still goes to the
   model as evidence (not a quote). Lone surrogates are stripped from titles / snippets. Posts matching only the card brand,
   only a sign-up bonus, or only a timeline never reach the DM. Group posts are judged on full text (guides often put the key
   point late); others on title + first 400 chars.
5. **Rank**: score = concepts mentioned in the full text + specific-name mention + title mentions (counted again) + last 90
   days; ties newest first. At most 5 group posts (`MAX_ZSXQ`). Nothing relevant -> say so honestly, naming every source
   (pending / failed ones with reasons).

## Verification

- The group search API was probed manually (dozens of posts per term); search results lack the group field, so
  `parse(search=True)` fills it from the searched group.
- `live.py peek --query <original question>`: all 4 group terms succeeded; forum tags + full-text search succeeded; all 8 leads
  were on topic; after ranking tweaks the most relevant guide moved into the top 3.

## Build vs. buy

- Candidates: (1) open-source zsxq full crawlers with a local full-text index; (2) self-hosted RSSHub group routes; (3)
  third-party search engines with `site:`; (4) custom: call the group web client's own search API + Discourse's built-in
  search.json, with terms extracted in code.
- Maintenance / licence: (1) mostly abandoned, and full crawls of paid groups trigger risk controls; (2) MIT but needs a
  resident container and only returns latest posts; (3) the group is behind a login wall; (4) no new dependency.
- Security: (1)(2) hand over credentials or crawl at high frequency; (4) credentials only in server memory, read-only GETs on
  allow-listed paths, <= 4 group requests per question, private words stripped.
- Decision: custom - the web client already has full-history search, and calling it rarely is less risky than any full
  crawl; the forum reuses Discourse's built-in API.

## Source of truth / derived facts

- Truth = original group / forum posts; DM items carry link and post date, marked unverified. The term table is a registry
  (adding a name comes with a test in the same commit).
- "Last 90 days" from the job start time; post dates in the household time zone. Group credential expiry: `deals-zsxq.md`
  (30 days, X-Expire-In).

## Agent fallback

- No model here: extraction, search, filtering and ranking are code; model summary as before (`deals-answer.md`).
  Unrecognised names are added to the term table - the model never guesses search terms.

## Change / failure handling

- Group search API / signature changed -> source line "live search unreachable" + fall back to stored posts; see the group
  search lines in `deals/live.log`.
- Name in the question not recognised (new airline / merchant) -> add to `config/deals_search.toml`; the Chinese-fragment
  fallback takes at most 2.
- Forum full-text always blocked -> tags only, stated on the source line; never spoof the UA or bypass the challenge.
- Not done: drilling into group-post comments + reading screenshots (some DP steps are only in images); converting DPs to the
  owner's own cards.
