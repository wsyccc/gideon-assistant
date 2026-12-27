# Deals Q&A flow: KB first → check validity → live search if short → summarize "the most workable way now"

> Feature card `docs/features/deals-kb.md`; code `services/deals_kb/flow.py` (fallback chain / KB lookup / validity / writing back), `services/deals_kb/live.py`
> (LangGraph graphs `AskFlow` / `JobFlow`, diagrams in `deals-flow-graph.md`), `src/gideon/deals/live.py` (`groups` association, `expand`), `src/gideon/connectors/deals.py` (method-base lookup by association);
> tests `tests/test_deals_flow.py`, `tests/test_deals_answer.py`. Live search itself: `deals-live.md`; DM format / checks: `deals-answer.md`.

Why: a question about getting an airline fee back with a business card found "not recorded" in the KB, the live search found 8 posts, and then every summarizing model failed, so the DM was only a list of posts.
The required order: look in the deals database first → think whether everything found is still valid → if not, search each source live → then think, summarize, and give the most workable way right now.

## Flow (background job `answer_flow`; Elsa replies at once with only what the KB has + 「在核 / 在搜」 (checking / searching))

1. **KB first** (`flow.kb_leads`): offers valid at lookup time (`kb` in the record, `live.kb_brief` carries the first https source and last-seen date;
   when the question names a concept group only related ones are kept) + the method base (located with the question expanded by `live.expand`, valid ones first, expired / needs-review ones included, up to 6,
   each drilled down for steps and source conversations; includes earlier live-search write-backs). Each gets a number 〔n〕 with its KB status and the latest date someone reported success / expiry / a ban.
2. **Thinking tier judges validity** (`flow.judge`, task `deals-judge`): yes / no / unsure per item + evidence (with the latest data-point date), then whether the yes items alone are enough.
   Code checks (`judge_check`): all numbers present; items the KB code already marks expired / stale / needs review / superseded are ⛔ never yes (offer start / end dates are re-checked against today: past the deadline or not yet started
   are equally ⛔; M numbers are judged once, by the method base); "enough" needs at least one yes. Undecidable = not enough.
3. **Enough** → summarize only the yes items, ⛔ no live search; in the source table live sources are recorded skipped with 「库里的条目够答,这次没实时搜」 (KB entries were enough, no live search; the DM still names them under 「没查:…」 (not checked),
   `flow.kb_results`; if asked again Elsa answers 「刚核过撸毛库」 (just checked the deals KB), ⛔ 「实时搜过」 (searched live)). A yes item without a clickable link = not enough. No summary produced → live search as usual.
4. **Not enough** → live-search all sources in the source table (`gather`, as in `deals-live.md`); KB yes items go first (up to 3), no methods are removed; ⛔ live posts are not deduped by KB links (the post must be read for latest replies).
5. **Thinking-tier summary** (task `deals-answer`, `answer.synthesize`): the most workable way now + steps ①② + success / failure data points + what is uncertain, every sentence citing 〔n〕, source lines with link and date;
   checks / outbound gate / degraded version: `deals-answer.md`.
6. **Write back** (`flow.sediment`, final state saved first): only if the live-search path produced a summary, the DM was confirmed delivered (dry-run failed / unknown don't write) and there is at least one success data point
   → `MethodKB.put`. Node = method directory located by the associated question (a named channel uses it; with only a topic recognized, that topic's "other");
   key = `live:<node>|<hash of the question's groups>` (includes merchant and unrecorded fragments: baggage fee and seat fee are two entries; the same question searched again updates the same entry);
   sources = https leads with post times that were cited: success data points cited by the conclusion / steps → works (the floor link `/t/<slug>/<id>/<floor>`; floors only show month and day, the year is inferred from the first post in floor order),
   uncited → mention; failures mentioning account ban / closure / clawback → ban,
   blacklisting → blacklist, others → mention (⛔ never dead: the failure may be about another route, and marking it dead would wrong the currently best one); the KB's own entries are not written back.
   A failed / unknown write only goes to the log and the record's `sediment`, ⛔ no rewrite.

## Model fallback chain of each thinking step (`flow.chain_agent`)

`ANSWER_CHAIN` = local Qwen (`qwen.default`, thinking high) → Codex (`codex.review`, gpt-6.2-sol high) → agy (`agy.review`, falling back to
`agy.default` gemini-4-neon-high) → Claude (`claude.review`, opus 5.6 high), the same program-wide order. Each tier is called separately through the runner,
and its reply passes code checks first: on failure the same tier revises with the reason (up to 2 times); a tier with no result (unavailable / SIGILL / rate limit / quota / timeout) moves straight on (⛔ no same-tier retry when Codex is down;
only Claude records "reply is not JSON" as failed too and retries once with the format requirement). Time limits: each tier's timeout = time left − what is reserved for later tiers
(180 s for summary / 90 s for judging), capped at 300 / 240 s; the whole validity step takes at most `JUDGE_MAX_S` (10 min). A push must happen within `RUNNING_MAX_S` = 30 min of claiming
(two steps with four tiers each; 15 min is not enough for the last two). The Qwen tier has `consults=0` (⛔ no cloud consult); only the agy tier has `web=True` (its built-in search can't be disabled, and not enabling it skips the whole tier; the prompt is redacted and replies may only cite 〔n〕).

## Recall: association (`live.groups` / `expand`, word table `[[imply]]` in `config/deals_search.toml`)

When the question contains a class of names (`cat`, e.g. airlines) together with a card name from `with` (business / platinum / Platinum / CSR…) and the key point `add` isn't recognized yet → one `add` group is added
(wording taken from that topic in the word table, such as airline fee reimbursement / airline fee credit, marked `implied`). Added groups enter the forum / community / web search terms; `expand` = question + added Chinese wording,
used to locate the method directory (both Elsa's `deals.search` method branch and the background method lookup; the offer DB / question type / live search keep the original question).
The method directory gained a "card reimbursement" topic (`card-credit`: airline incidentals / hotels / other) where written-back conclusions go.

## Elsa's immediate reply

Matching KB entries are listed as is (method drill-down / validity as usual), and 「要你做什么」 (what you need to do) adds checking / searching; the wording is "I'll first check whether the KB entries are still valid, search live per the source table if not…
then DM you the most workable way with the original links" (⛔ no 「几分钟」 ("a few minutes") placeholder promise). Saying 「挨个查了一遍 / 都没有这类」 ("checked everything / nothing like that") right after starting misstates progress; the outbound gate rejects it
(`gate.LIVE_SAY`).

## Not done yet (split out)

- DM in the Q&A card format (`# title` + summary + `## sections`): the push exit must support it. The card title is already a content summary.

## Existing options evaluated

- Candidates: (1) let Elsa's model query the KB and the web and answer freely; (2) a "retrieve → judge → search more → summarize" agent orchestration in LangGraph / LlamaIndex; (3) our own: code fixes the flow,
  the model only judges and summarizes, each step checked by code.
- Maintenance / license: (2) MIT and active, but source adapters, outbound checks and KB writes would still be ours; (3) no new dependency.
- Safety: (1) cannot verify sources sentence by sentence, expired deals get answered as valid; (3) material is fetched by code and numbered for the model, outbound queries stay redacted.
- Decision: our own — code criteria like "expired in the KB is ⛔ never judged workable", "undecidable counts as not enough", "every sentence cites 〔n〕" don't exist in any framework.

## Source of truth and periodic checks

- The source of truth remains the original posts / official terms; a written-back conclusion is a tidied copy, labelled 「实时搜整理,X月X日,还没核实」 (compiled by live search on that date, not yet verified), its status derived from the source conversations by `methods.derive`,
  re-checked daily by `deals-kb-sweep` (nobody mentioning it for over 90 days → needs review).

## How changing facts are derived

- Latest data point = the newest segment in the method's source conversations (home time zone); reply-floor years: see "Write back" above.

## Agent fallback

- No validity verdict from any of the four tiers → treat the KB as not enough and search live; no summary from any → degraded DM (says no method was compiled + lead links).

## What may change / what to do on errors

- A missed association: add `[[imply]]` in `config/deals_search.toml` (with a test case in the same commit); a wrong one: narrow `with`.
- KB judged enough but the answer is off: see `kb_judge` in the job record (yes numbers and reasons) and the 「判有效期」 (validity) line in `deals/live.log`; change `JUDGE_PROMPT` or add a code criterion (write a red test first).
- A wrong written-back entry: `methodctl.py show M<n>` for sources and history; retire it via `supersede`.
