# Runtime capability usage cards

> Requirement: when Elsa and the system bot work on a task they must know every capability and exhaust the options
> before answering "I don't know". They learn what exists from an index, and the code forces them to read the card of
> any capability they are about to use; cards have length limits.

## Root cause (why the bots used to not know)

1. The capability catalog (`capcatalog.render`, injected on every Qwen call) was capped at ~2000 chars, leaving only
   id + a 2-character short name per capability; `gideon_catalog_detail` gave just a title + params, with no
   "when to use / what it returns / pitfalls / examples".
2. There was no bot-facing capability documentation at runtime: `docs/features/` is for dev sessions; knowledge cards
   were only searched if the system bot thought of `run_readonly knowledge_recall`, and Elsa had no such tool.
3. "Read before use" gates existed only on the dev side (rules gate / feature-card read budget / commit gate); at
   runtime the bots relied on toolpick keyword selection of 8 tools plus model discipline.
4. `docs/dev/workflow.md` and registry validation required title / params / verify / verified, never bot-facing usage docs.

## Card shape (source of truth: `docs/usage/<expert>.md`)

One section per enabled capability, in the file of its owning expert (`expert` in `capabilities.toml`):

```
## calendar.events
- Summary: Family / school calendar events (with uid)
- Purpose: when to use it, how it divides work with similar capabilities
- Asks: 「明天有什么安排」「下周三几点接」… (real Chinese user phrasings, e.g. "what's on tomorrow", "pickup time next Wednesday")
- Params: name every registered parameter; "No params." if none; 1-2 JSON examples
- Returns: meaning of key fields, what an empty result means
- Pitfalls: known traps, ⛔ what not to do
- Related: gideon-calendar/events-day-window-local-tz, … (or None)
```

All checks live in `src/gideon/usagecards.py` (numbers only there): all 7 fields present and in order, no stray lines;
a section <= `CARD_MAX` chars; `Summary` single line <= `ONELINE_MAX` chars; `Params` names every parameter; `Related`
uses `<expert>/<slug>`; card in the right expert file; the capability must exist. The limits were calibrated for
Chinese and raised once for English (fewer tokens per char; see the comment in `usagecards.py`).

## Validation (missing card = red)

- `tests/test_usage_cards.py::test_real_repo_cards_pass`: `usagecards.problems(registry())` on the real repo must be
  empty -> the full pre-push suite goes red and the push is blocked.
- `bin/gideon-dev usage check`: same check, plus verifies the related knowledge cards exist in the knowledge DB (needs
  the DB, so not a unit test).
- New capability: write the card before enabling (`docs/dev/workflow.md`, rule `capability.usage-card`).

## Runtime (injected by code, ⛔ not by prompt)

- **Index**: the capability section of `capcatalog.render` = every enabled capability + its card Summary, grouped by
  prefix (`prefix: a=summary; b=summary`), sent on every Qwen call (`LocalLLM.chat` / runner Qwen tier /
  `agent.handle`). `gideon_catalog_detail(item=<capability id>)` returns the whole card.
- **Preselected = injected**: capabilities `agent.handle` picks for the question (toolpick + extra_tools) have their
  card + linked knowledge summaries merged into the system prompt up front (`usagecards.block`).
- **Read before call**: when the model calls a capability whose card is not yet in context (e.g. tools added after
  list-all or by a "check everything" retry), the code hands over the card first: write capabilities are **not
  executed** and return `status=read_card_first` + the card so the model re-calls per the card (not counted as
  looping); read capabilities run and get a `usage_card` key in the result JSON. A card given this round only counts as
  read next round (parallel same-name writes in one round are all held). If the card can't be read (runtime file
  error) a fallback card is built from registry info (`fallback_text`); writes still get it first and don't run.
  Preselected capabilities count as read only if a card was actually injected.
- **Escalation tiers**: Elsa's Codex / Claude fallback researcher (`deepanswer`) and the system bot's investigation
  agent (`sysagent`) carry the full card of every capability they may run.
- **Knowledge**: linked knowledge cards contribute only "title -- summary" (from the local cache
  `knowledge/<expert>/<slug>.md`, never the DB on the call path); full text via the knowledge tool. Elsa's
  `knowledge_search` (`readtools.knowledge_search`) reads the local cache in-process and returns the top 3 by keyword
  with bodies; ⛔ not via CLI / Store (that path flushes the outbox and rewrites the cache). **Owner only**: it exposes
  every expert's knowledge body, same privilege as evidence files; when Sam asks, the tool is absent (`turnprompt.build_prompt`
  decides by actor; `test_gaps.py::test_sam_gets_no_knowledge_search_alex_does`).

## Build vs. buy

- Candidates: MCP tool descriptions / OpenAI function `description` (room for a sentence or two, not pitfalls and
  examples); LangChain / LlamaIndex tool retrievers (vector tool selection; doesn't solve "picked it but doesn't know
  how to use it"); Anthropic Agent Skills' load-SKILL.md-on-demand pattern (the shape of this design).
- Maintenance: the first two are active but framework-level and would replace the existing `agent.handle` tool loop;
  Skills is a format convention with no dependency. Licenses: MIT / none. Security: nothing leaves the host; cards are
  read-only repo markdown; knowledge summaries come from the local cache.
- Decision: build it, reusing the Skills idea (resident index + load on selection) in a few dozen lines wired into the
  existing toolpick / agent loop, without a new framework dependency.

## Source of truth and drift

- Cards live in `docs/usage/<expert>.md` (in the repo, reviewed); capabilities themselves are defined in
  `config/capabilities.toml`. Consistency (param names, expert ownership, full enabled coverage) is checked by tests on
  every pre-push, not by periodic human review.
- Cards never contain facts that go stale (current battery, which item is for sale); they say which capability /
  field to read. Thresholds point to knowledge cards or code constants.

## Fallbacks and change

- A missing card (normally caught by tests) doesn't block calls at runtime: the catalog falls back to the first clause
  of the title and the call proceeds without the card. Missing knowledge cache -> slug + search hint only.
- As capabilities grow, `ONELINE_MAX` and the catalog `LIMIT` are pinned by tests; if exceeded, shorten summaries first,
  then fold by domain (⛔ never drop capabilities).
- Wrong card content: the owner corrects it in the thread -> fix the card + test; param names not matching the registry
  are rejected by `card_problems`.
