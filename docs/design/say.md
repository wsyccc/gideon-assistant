# Assistant one-sentence routing (`bin/gideon say`)

Requirement: Qwen is the main entry — a sentence → call an expert to do it; if no expert fits, still reply semantically; relies on the capability catalog.
`gideon ask` (`gateway/agent.py`) only invokes `enabled` capabilities; this path is the other half: "give a sensible plain answer even without an existing capability".

## One round

```
bin/gideon say "家里网络有没有异常"
  │
  ├─ identity (identity.actor_for_principal, ⛔ never trust self-claims in the text)
  │
  ├─ candidate_experts(): catalog_aliases.expand(text) ∪ whole-sentence Chinese n-grams → CatalogDb.search()
  │   → dedupe by score/status into expert candidates (⛔ code computes the set; the model cannot add one)
  │
  ├─ candidates non-empty → run_agent(say-route, Qwen→Codex→Claude): the model picks one candidate or says none
  │   · answers are accepted only within "candidate ids ∪ {none}"; anything else (incl. invented ids) = none (code check)
  │
  ├─ expert picked → onboard_pool(hits): candidates "found in the catalog but not yet a capability"
  │   1 → `onboard.request()` decides who should act; needs_human pushes Bark once via the executor, `narrate()` is the reply,
  │   no expert session; several → ask Alex which one, executor untouched; 0 → live_snapshots(): read-only capabilities among hits that are
  │   enabled with no required params are queried once by code via the executor and inserted into the task text (⛔ no Bash for experts) →
  │   ASK.ask(expert, task, tools="Read,Grep,Glob") (same as `bin/gideon-dev ask`: starts a read-only `claude -p
  │   --agent <expert>` session) → read back the expert's answer
  │
  └─ no candidates / catalog error / model cannot pick / routing unavailable → run_agent(say-fallback): answer in plain Chinese from common knowledge,
      ending with a suggestion like "open a gideon-dev backlog item / add an expert?"
```

Onboarding rules and copy: the `onboard` card / `docs/design/onboard.md`.

## Why add n-grams, and why weight 0 (`say.py::_ngrams` / `search_terms`)

`catalog_aliases.expand()` splits on spaces; natural sentences ("家里网络有没有异常", "any home network issues?") have none, so they barely match any catalog row.
`search_terms()` also adds 2/3-grams of contiguous Chinese runs, with weight **0** — they widen recall only, ⛔ never score: common
bigrams in a sentence ("没有", "none") may match boilerplate (the "只能 YAML 配置(没有图形向导)" "YAML only, no UI wizard" text in HA integrations' `requires` field), and if they
scored, such noisy rows would outrank the right one (test `test_ngram_noise_does_not_outrank_a_real_enabled_hit`). Ranking comes from `expand()`'s
high-weight terms, ties broken by status (enabled first).

## Where candidates come from (`candidate_experts`)

Reuses `catalog.CatalogDb.search()` (see the `catalog` card), taking the first `MAX_CANDIDATES` (6) distinct experts, each
with up to `HITS_PER_CANDIDATE` (3) matching entries fed to the routing model. Catalog not configured (`db is None`) → no candidates, ⛔ not
an error, same as "no pick". Query errors (`backlogdb.DbError`) are ⛔ not swallowed here — they propagate to `say()`, which reports them under a reason distinct from "really
found nothing" (`degraded="catalog_unavailable"`), so a database failure is never reported as "no matching expert".

`search()` is called with `per_expert=HITS_PER_CANDIDATE`: entry counts per expert in the catalog are very uneven (real DB: `gideon-ha`
has 5004 entries, the other 6 experts 85 combined), and weight-0 n-grams recall broadly, so without grouping the biggest expert fills
`limit` and small experts never get in (regression test `test_candidate_experts_big_expert_does_not_starve_a_small_one`).

## Two model decisions, two registrations (`say-route` in `config/agent_uses.toml`)

1. **Routing** (`route()`): asked only when candidates exist; the prompt lists candidate ids/titles/hits and asks for
   `{"expert": "<one candidate id, or none>", "reason": "..."}` (`expect=json`). The result is rechecked against the candidate id set
   — anything outside it (incl. invented ids) counts as `none`; a `run_agent` failure also counts as `none`, `degraded=
   "route_unavailable"`.
2. **Semantic reply** (`_fallback_prompt` + a second `run_agent`): no candidates, no pick or routing unavailable all take the same
   path — the model answers from common knowledge (`expect=text`) with a closing suggestion. If this also fails → `ok=False`, honestly telling
   the caller the model is temporarily unavailable, ⛔ no made-up answer.

## Live data is queried by code, ⛔ no Bash for experts (`live_snapshots`)

**Security boundary** (a hard gate, not a prompt): `say` dispatches have no `request_id` and bypass the executor's idempotency/receipts/readback.
A Bash allowlist (`Bash(bin/gideon run:*)`) is not enough: `bin/gideon run` is not read-only — an expert could invent a `--request-id` for a write capability or add `--dev`/`--anywhere`.

Instead: `live_snapshots(reg, hits, ...)` queries **in code** via `core.executor.Executor` — capabilities among candidate hits that are
`enabled`, `kind="read"` and have no required params (catalog ids are `<prefix>cap_<capability id>`, resolved via
`reg.capability`), using the `principal_kind/principal_id` that `say()` actually authenticated (an expert using `bin/gideon run` via Bash would get the
local default identity, so Sam's question would be attributed to Alex), once each; the results go verbatim into
the `_expert_task()` text. Expert sessions have **no Bash at all** (`DISPATCH_TOOLS = "Read,Grep,Glob"`) — live
data comes only from the inserted snapshots; if unavailable, say so honestly, ⛔ no guessing; a capability that fails (wrong host / crash) is skipped
without breaking `say()`.

## Dispatching the expert (`ASK.ask`, ⛔ not reinvented)

Once picked, call `gideon.dev.ask.ask(expert, task, tools="Read,Grep,Glob")` — the same
function as `bin/gideon-dev ask`: starts `claude -p --agent <expert>` at the repo root, with the same account/rotation as the `ask` CLI; `tools` overrides the expert's own
frontmatter to make the session read-only. `task` (`_expert_task()`) carries the speaker identity, the original sentence and the `live_snapshots` data, noting
that this is "a question relayed by the assistant, not a dev task, with no command-running tools". Dispatch failures (unregistered expert / no account /
timeout, or a `TypeError` from a mismatched `ask_fn` signature) → `degraded = "dispatch_failed"`, ⛔ never escaping `say()`. `say`
is currently accepted only for Q&A; dispatching "write" tasks safely requires wiring into the executor's request_id/idempotency first.

## CLI and `SayResult`

Fields: `ok`, `text`, `expert`, `degraded` (enum at the top of `say.py`), `candidates`, `ask_path`, `route_summary`/`reply_summary`.

`bin/gideon say '<sentence>' [--as kind:id] [--json]`: by default prints `text`, with `degraded`/dispatch target on stderr;
`--json` prints the full `SayResult`. Identity defaults to `cli:<local username>` (same as `gideon ask`/`run`).

## Known limits

- Candidate dedup / ordering comes from `catalog.CatalogDb.search()`'s weighting; its pitfalls (brand words vs concept words) also
  affect the candidate list, see the `catalog` card.
- n-grams only cover contiguous Chinese runs; with embedded English product names ("Tesla 电量", Tesla battery) the English part goes through `expand()`'s space splitting.
- `live_snapshots` only queries capabilities without required params (e.g. `ha.entity_state` needs `entity_id`, which cannot be filled safely); for such
  questions the expert can only honestly say it could not check, which does not mean the capability is missing.
- No relay idle watchdog: a single synchronous Q&A round; a timeout reports "state unknown, no automatic retry", not a long session.
