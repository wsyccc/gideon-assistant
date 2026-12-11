# Deals Q&A general rules: source table -> route by question type -> "most workable method right now"

> Feature card `docs/features/deals-kb.md`; source table `config/deals_sources.toml` (code `src/gideon/deals/sources.py`);
> answer format / model-output checks / exit gate `services/deals_kb/answer.py`; background job `services/deals_kb/live.py`;
> tests `tests/test_deals_answer.py`. Live-search triggering / dedup / claiming: `deals-live.md`; the KB itself: `deals-kb.md`.

Motivation: a live-search DM for a card-benefit question fell short in four ways - not every deals source was searched;
it listed links to click instead of summarising the most workable method now; the answer was truncated; and the fix had to
be a general rule for every deals question.

## Rules (all decided in code)

1. **Read the source table first and query it entry by entry**: each source in `config/deals_sources.toml` states how it is
   queried, what it fits, how fresh it is and whether it is connected. The `deals.search` result carries `sources` (a summary
   Elsa reads first); the background job walks `Table.plan`: connected sources run their `SEARCHERS` lookup, pending ones are
   recorded as pending. **Every source** appears in the answer: checked ones say what was checked; pending / failed ones are
   listed after the "not checked" marker with a reason.
2. **Route by question type** (`sources.qtype`): "is there a method / how do I do it / how to get reimbursed / DP" = method ->
   live sources first (latest forum posts and replies, community groups, chats, social, web); the KB only adds background.
   A method question starts a live search even when the KB has a matching valid entry (`live.wanted`). Validity / offer-list
   questions -> KB first, live search only if unanswered. "How to apply for O12" is drill-down, not method.
3. **Answer format** (DM body, `answer.render`; the three plain-language sections + detail lines, never truncated; overflow
   beyond one card continues in the thread):
   - Conclusion: most workable now: <one or two sentences> [n]
   - What happened: <points>; sources checked: ...; not checked: ... (reason). Below: forum / group claims, unverified.
   - What you need to do: steps (1) ... [n] (2) ...; uncertain: ...
   - Detail: success DPs: who, which day (filled by code from the cited post), path (what to buy / amount / time to post /
     clawed back?) + verbatim quote [n]
   - Detail: failure / risk DPs: same
   - Detail: sources: [n] [title](link) (source, post date, replies read up to which day)
4. **The model only reads the posts and judges what is most workable now** (`answer.synthesize(..., agent)`, same injection
   pattern as `digest.py`): the prompt gives each lead's first post + latest replies (forum `/t/<slug>/<id>.rss`) / group
   post text / web summary, numbered [n], and asks for one JSON. Code checks (`answer.check`): every sentence cites a valid
   [n]; DP quotes appear verbatim in that post author's own words; amounts appear in the source; no links; length. Failing
   checks = downgrade.
5. **Exit gate** (`answer.problem`, before pushing): plain-language checks; every source named (`sources.unnamed`); a summary
   missing any of "most workable now / numbered steps / success DPs / failure DPs / sources", a sentence without [n], or an
   [n] whose source line lacks a link or date -> rejected (the downgraded version is checked again). The downgraded version
   must say in its conclusion that no summary was produced - never pose as summarised - and still lists coverage and each
   source's date + link.

## Status

- **Live**: table + routing + coverage naming (Elsa's immediate reply and the DM) + searchable local copy of community posts
  (`deals/<source id>.topics.json`, mode 0600, written each watcher run; "N days stale" noted if older than a day) + summary
  format / checks / exit gate + downgrade; no truncation. Long threads keep the latest replies (`cap_thread`); amounts are
  checked per cited [n]; group-post DPs never name people (a post may be a question plus someone else's answer); a DM that
  fails the exit check is still sent but recorded as failed (searchable again after 10 minutes).
- Hardening: the "not checked" marker is matched with its colon; naming a source as unchecked and then as checked is
  rejected; Elsa's tool result carries only plain reasons; dedup is per question type; questions sent to the model are
  scrubbed of emails / links / long numbers / family names / ID, card and phone numbers (`deals-scrub.md`); RSS summaries of
  unread threads are not quotes; missing local group posts or the fallback table = incomplete search.
- **Model wired** (`live.make_agent`, registered as `deals-answer`): the runner tries Codex (codex.review) -> Claude
  (claude.review), not Qwen; each tier's output passes `answer.check` first, rejection reasons are fed back for a retry on the
  same tier (`MODEL_TIER_TRIES`), then it drops a tier. Deadline: start + `RUNNING_MAX_S` - `MODEL_MARGIN_S`; each tier
  leaves `MODEL_LATER_S` for the next; no call if under `MODEL_TRY_MIN_S` remains. tools=none and Codex runs offline: code
  supplies numbered material, so anything the model finds itself cannot be cited. Three failure reasons (`answer.WHY_*`).
  Observed rejections were all check rules the prompt didn't state -> the prompt states them all (locked by tests). For
  unread first posts, only text outside RSS quote blocks (`live._quoted`) counts as the author's words. Group text is
  scrubbed (`PRIVATE_RES`); leads total at most `MATERIAL_MAX` chars (the Claude prompt is one `-p` argument, 128 KB cap).
  Ops: `live.py peek --query ... --model` previews the summary without pushing.
- Method KB / deals mailbox / chat groups / RFD are connected (chats have no links: coverage only, not DM leads); one social
  source is pending. Buy planning shares this table and these lookups (`deals-buy.md`).

## Build vs. buy

- Candidates: (1) hand retrieved posts to Elsa's model to answer freely (what the exit gate originally blocked);
  (2) Perplexity / "deep research" services; (3) open-source RAG (LlamaIndex / LangChain); (4) custom: table-driven queries +
  the existing runner + code checks.
- Maintenance / licence: (3) is MIT / Apache and active, but every source needs a custom adapter (tag-only RSS, signed group
  API, chat backups), so it only saves glue; (2) is paid.
- Security: (2) sends the owner's questions and paid-community content to a third party; (1)/(3) can't be checked sentence
  by sentence against sources.
- Decision: custom. The core is code-checked rules - every source named, every sentence cites [n], DP quotes verified
  verbatim, amounts verified - which no off-the-shelf option provides. Model calls reuse the runner.

## Source of truth / derived facts

- Truth = original posts / group messages / official terms; the DM is a summary whose sentences point via [n] to a source
  line (link + date), marked unverified. Connecting / losing a source edits the table (committed).
- Post / reply dates are computed in the household time zone; a DP's "who / which day" comes from the cited post in code,
  never from the model; "replies read up to" = the latest reply read.

## Agent fallback

- The model only summarises; all tiers failing / checks failing / not wired -> downgraded DM (coverage + leads + explicit
  "not summarised"); never invent a method.
- All sources down -> "search failed"; one source down -> listed under "not checked" with a reason, the rest proceed.

## Change / failure handling

- New source: pending -> connected + add a `SEARCHERS` lookup (a test checks every searcher is implemented).
- Model keeps failing checks -> read "model summary failed" in `deals/live.log` (per-tier reasons), then adjust the prompt or
  relax that check (red test first).
- Group search unreachable -> fall back to local posts and note incomplete search; nothing local -> not checked
  (`deals-live-search.md`).
