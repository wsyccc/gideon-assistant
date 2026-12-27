# Deals · live search when the knowledge base has no answer

> Feature card `docs/features/deals-kb.md`; code `src/gideon/deals/live.py` (lookup side: whether to search / dedup /
> start job / claim), `services/deals_kb/live.py` (background job: search / filter / rank / DM / record), `gate.render` /
> `gate.problem` (reply states progress), `connectors/deals.py`; tests `tests/test_deals_live.py`. KB itself: `deals-kb.md`;
> exit gate: `deals-kb-gate.md`.

Motivation: a "how do I get this card's StubHub credit" question hit an empty KB and Elsa just said nothing was recorded.
Design decision: the KB is not the only answer - when it has nothing, search live sources, and feed useful finds back into the KB.

## Flow

1. After `deals.search` queries the KB -> `live.wanted`: "how to do it now / any method" questions (`sources.qtype` =
   method) always search; otherwise search when there is no valid entry (empty / all expired / catalog didn't match), or no
   valid entry mentions the question's specific words (category words count: asking about a carrier's iPhone deal when the
   KB only has BYOD is not answered). Drill-downs and node-only calls without a question don't search.
2. Owner only, and only from entry points where someone is asking directly (`PRINCIPAL_KINDS`: Elsa chat on Feishu, local
   cli); public MCP / HA / system bots querying the KB never start one (a side effect of a read capability = DMing leads to
   the asker). Outbound words (web search / forum tags, and the question sent to cloud models `model_question`) are scrubbed
   of emails / links of any scheme / long numbers (incl. grouped ID, card and phone numbers) / family names (`actors.toml`)
   and cut at a safe boundary (`live.cut`, also used by the connector); rules and pitfalls in `deals-scrub.md`.
   `terms` (forum tags / filtering): English words minus generic and category words, merchant names last; pure-Chinese
   questions only use matched Chinese catalog words, never the whole sentence. `ask_words` (dedup) keeps category words.
3. Dedup (`deals/live/<job id>.json`, decided under a file lock): same question = one `ask_words` set contains the other
   (mere overlap isn't: two different credits on the same card are two questions). A running search isn't restarted; a
   search whose DM was confirmed delivered is reused for 6 hours; an unconfirmed DM (unknown / pushed but not recorded) answers
   "not confirmed sent" (unknown: 30 minutes; pushed but not recorded: 60 minutes from the claim); an incomplete search with no results can rerun after 10 minutes (same when a "how do I do it" question got no summary because the model was briefly down); a failed DM (dev
   dry-run) doesn't count as searched.
4. Start: `setsid -f bin/gideon-python services/deals_kb/live.py run --job <job id>` returns immediately (detached from the
   Feishu bot process). The job claims itself under the lock (`claim`, one process only); unclaimed after 90 s = interpreter
   didn't start, restart on the next ask; re-checked under the lock before pushing (`begin_push`: still our claim, not over 30
   minutes - otherwise a replacement may exist, so never push). Failure to start -> `error`, reported honestly; a broken
   state dir / lock error only warns and never fails the KB lookup.
5. Reply (`gate.render`, copied by Elsa / used by the exit gate as fallback): empty KB -> "nothing recorded... searching live
   (per the deals source table ...); not checked: ..."; expired / not matching / method question -> list entries and add
   "searching" to the action section. On re-ask: still running / DM sent / nothing found / search failed / DM not confirmed.
   Wording never says "valid / doable / go do it / free". Exit gate `problem` (`LIVE_SAY`): the reply must state this
   state's progress and never a different one (e.g. "DM sent" right after starting); every source must be named
   (`live.coverage` + `sources.unnamed`); `RULES` item 8 tells the model to copy the answer.
6. The background job walks the source table (`gather`; order / lookups / stored group posts in `deals-answer.md`): forum tag
   RSS (one `/tag/<word>.rss` per specific word; merchant tags only if fewer than 2 specific words; 3 s apart), stored group
   posts, one web search (`web_query`), KB (the lookup's result). One failing source is just not checked. Filter: title + first
   400 chars mention specific words; forum posts within 400 days; one per link (lowercase host, path / query kept); off-site /
   non-https posts and malformed links (only that one) dropped. Rank: merchant official site (domain = merchant.com / .ca, max
   2) -> group posts -> forum posts (more specific words in title -> in opening -> newer) -> other pages; at most 8; an item
   failing the plain-language gate is retried without its summary, else dropped. Connected sources failing / partly unread =
   incomplete (skipped doesn't count); unexpected errors -> DM as "search failed" (never stuck in running). The whole job is a LangGraph graph, see `deals-flow-graph.md`.
7. DM (`notify.owner_push`, category deals, request_id = `deals-live-<job id>`): format, model summary and exit gate in
   `deals-answer.md`; passes the plain-language gate (links delivered verbatim, `deals-push.md`), no truncation, overflow
   continues in the thread; the body carries the search time (so the same result hours later isn't swallowed by the 24-hour
   same-content push dedup); "nothing found" / "failed" are DMed too. A push exception = unknown, never re-pushed.
   A recorded `reply_to` (the thread the question was asked in) means reply in that thread instead of DM, see `reply-to-thread.md`.

Source probing notes: `knowledge/gideon-deals/deals-live-search-sources-and-detach.md`.

## Not done yet

- **Write-back**: finished summaries go into the method KB (`deals-flow.md`); the offer-KB half is still open.
- Source notes (the "searched / not checked" part of Elsa's reply) must not say 「有效 / 能用」 ("valid / works"): without an id the exit gate rejects it as urging action (the method KB writes "N matching plays").
- Done: Zsxq in-site search / forum full-text search (`deals-live-search.md`); method KB / mailbox / chat groups / RFD connected.

## Build vs. buy

- Candidates: (1) let Elsa's model web.search and answer directly (what the exit gate blocked); (2) RSSHub Discourse / search
  routes; (3) existing deal aggregators (Doctor of Credit etc.) as live sources; (4) custom: forum tag RSS + existing web
  search, with code filtering, ranking and composing the DM.
- Maintenance: (1) model claims can't be checked and get presented as verified; (2) still hits the Cloudflare-blocked JSON
  and needs another container; (3) US cards only, no Chinese-community DPs.
- Licence: RSSHub MIT; (4) adds no dependency (reuses deals-watch's read-only fetch / safe parsing and web.search's backend).
- Security: (4) read-only GETs, no cookies, registered hosts only; outbound terms scrubbed; DMs to the owner only.
- Decision: custom - "search results are only leads, with link and date, never presented as verified" and "don't nag twice
  about the same question" are code-checked rules nothing off the shelf has.

## Source of truth / derived facts

- Truth = original posts and official terms; DMs carry leads with link, source and post date, marked unverified. Search
  only on demand; the same question within 6 hours reuses the last result.
- "Searched X minutes ago" from the record time; post dates / search time in the household time zone (tzdata), current-year
  dates without the year. Forum posts older than 400 days are dropped.

## Agent fallback

- This part calls no model: whether to search, what, filtering / ranking and the DM body are all code. The two model steps are in
  `deals-flow.md`; all failing falls back to the leads DM.

## Change / failure handling

- Forum tag RSS challenged / changed: that source is failed and the DM says the forum wasn't read; web search still runs; all
  down -> "search failed", retry allowed after 10 minutes.
- Web search rate limit (6/min, 60/hour): one search per job, no retries. Terms too broad / narrow: tune `live.GENERIC_EN` /
  `STOP_EN`; inspect ranking with `services/deals_kb/live.py peek --query ...` (search only, no push). Log:
  `~/.local/state/gideon/deals/live.log`.
