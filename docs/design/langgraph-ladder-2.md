# Escalation fallback subgraph (page 2: instances, tests, choice and principles)

> Page 1 (interface, state, graph) `langgraph-ladder.md`; code `src/gideon/agents/ladder.py`, tests `tests/test_agents_ladder.py`.

## First instances (their migration items depend on the subgraph)

Muse popup `musepopup.heal` (first), the deals buy / Q&A tier-switching chains, check-in supervisor,
`dev/ask.py`, deep-answer escalation, capability-gap proposals, resale CANNOT (wired in `idle/publishheal.py`: the subgraph only judges the cause; sending belongs to the caller's graph).
The first item only builds the subgraph + a Muse popup replay case (musepopup parse / list / validate as hooks, fake phone); real wiring into `musechat._ready` is separate.

## Test requirements (`tests/test_agents_ladder.py`)

- One `FG.route` per edge; `missing_edges == []`.
- Stop once tier N fixes it, later tiers called 0 times; on `unknown`, later tiers called 0 times, stop at `ask_alex`; non-whitelisted actions executed 0 times.
- Completes without claude in `active_chain`; replay the Muse popup: one tier picks 「以后再说」 (maybe later) → read-back shows the chat page restored.
- Re-entering `act` with a checkpoint reads back first and doesn't redo; `request_id` differs per run / round / tier; secrets don't enter checkpoints; a hook returning the wrong type = that tier fails without crashing;
  Qwen that never really answered doesn't enter the mistake book.

## Existing-solution review

- Candidates: (1) a LangGraph subgraph (MIT); (2) let CHAIN handle self-heal too; (3) hand-written ladders at each call site (status quo); (4) LangChain fallbacks / Burr.
- Maintenance: (1) no new dependency; (2) adding read-back and whitelists turns runner into a flow; (3) 6 copies each missing something; (4) pulls in langchain model clients (⛔ rule).
- License: (1) MIT; (4) MIT but with API-key clients.
- Security: actions only via the call site's whitelist + executor; `unknown` stops escalation; check for secrets before the scene enters a checkpoint.
- Conclusion: build it — one small subgraph on the LangGraph base already in use, runner unchanged, just merging 6 hand-copied ladders.

## Source of truth and periodic review

Tier order = `runner.CHAIN` + `active_chain`; whitelist = each call site's `allowed`; which tiers ran: checkpoint `tried`.

## How changing facts are derived

Available tiers are computed from `active_chain` at call time (claude leaving at month end, agy breaker reflected automatically), ⛔ don't copy tier names into docs or call sites.

## Agent fallback

The subgraph is the fallback; all failed / `unknown` falls back to the `ask_alex` interrupt to Alex (plain words + scene), ⛔ never swallowed.

## Future changes / failure handling

- A new CHAIN tier (e.g. a second local model): the node table is generated from CHAIN, the mermaid test goes red first; update the doc.
- A tier keeps ending `unknown` after acting: look at its `act` in `tried`, tighten that call site's whitelist, ⛔ don't loosen escalation.
