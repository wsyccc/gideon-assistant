+++
id = "say"
title = "Assistant one-sentence routing (bin/gideon say)"
summary = "Candidate experts come from a capability-catalog search; run_agent picks one of them and dispatches a real session (same as bin/gideon-dev ask); if none fits, reply semantically and give a suggestion."
expert = "gideon"
paths = ["src/gideon/gateway/say.py"]
design = ["docs/design/say.md", "docs/design/say-graph.md"]
tests = ["tests/test_say.py"]
+++
- Candidate experts (`candidate_experts`) come from `catalog.CatalogDb.search()`; search terms = `catalog_aliases.expand` plus
  whole-sentence Chinese n-grams (`search_terms`: natural sentences have no spaces, and `expand` alone cannot cut out literal
  words like 「网络」「打卡」 (network, check-in); n-gram weight must be 0 — they widen recall but never score, otherwise noisy bigrams crowd out
  real candidates). `search()` passes `per_expert=HITS_PER_CANDIDATE`: catalog entry counts per expert are very uneven,
  and without grouping the largest expert fills the limit. Query errors (`backlogdb.DbError`) are ⛔ not swallowed here;
  they propagate so `say()` reports them under a distinct reason (`catalog_unavailable`).
- Routing (`route`) and semantic replies both go through `gideon.agents.runner.run_agent` (⛔ never start claude/codex
  directly); the model's answer is accepted only within the candidate id set computed by code — anything outside it or a
  failure counts as "no pick" and takes the semantic-reply path.
- Live data via `live_snapshots`: among candidate hits, read-only capabilities that are `enabled` and need no required
  params are queried once by code through `core.executor.Executor` (with the principal `say()` actually authenticated);
  ⛔ the expert session gets no command-running tools — `bin/gideon run` is not a read-only boundary (an expert could
  invent a request_id and run a write capability).
- Dispatch uses `gideon.dev.ask.ask` (same account / rotation / persistence rules as `bin/gideon-dev ask`), ⛔ not
  reinvented; `tools="Read,Grep,Glob"` pins the session read-only (no request_id / idempotency protection, so ⛔ no Bash).
- If hits include "found in the catalog but not yet a capability" (`onboard_pool`), route to `gideon.dev.onboard`
  (see the `onboard` card): only exactly one such hit decides who does the next step; if ambiguous (several in the pool),
  ask Alex directly rather than guess and push to Bark; no read-only expert session is dispatched (it cannot help here).
- The agent call site is registered as `say-route` in `config/agent_uses.toml` (see the `agent-use-registry` card).
- Not the same as `gideon ask` (`gateway.md`): that one only invokes `enabled` capabilities; this one dispatches expert sessions.
