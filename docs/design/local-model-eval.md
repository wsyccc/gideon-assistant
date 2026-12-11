# Re-evaluating call sites after switching the local model to Inkling 2 Mini

Design decision: use the local model wherever it is good enough, and re-evaluate every Gideon call site after the model change. The
local model on friday changed from Qwen3.8 27B to Inkling 2 Mini SQ-20 (Strata engine; MoE 26.4B total / 3.4B active). This page = per
call site: current state, original rationale, recommendation and measured evidence. Numbers in code are authoritative
(`thinking.py` / `llm.py` / `runner.py`); this page only explains why.

## Pre-flight check (server → friday proxy `/v1/capabilities`)

`model_id = inkling-2-mini-sq20`, `context_window = 65536`, `vision = true`, `engine_profile = strata-metal`, thinking levels
`minimal / low / medium / high / xhigh`, priorities `interactive / background / batch` (single-concurrency FIFO, queue limits 10 / 15 / 30 s).
Server-side caveats: when reading images it may drop one digit from a run of repeated digits or repeat the whole string (digits / amounts
from screenshots need code or another model to verify); computed numbers are not rounded; the same text tokenizes 17–29% larger than Qwen.

## Method (shadow comparison on real historical inputs, always via `runner.run_agent(chain=("qwen",))`)

Task names prefixed `eval-` (usage logs kept apart from production); local tier at background priority; only deals extraction went to the
cloud (its raw text already goes to Codex, cloud_safe-scrubbed).

| Class | Input (real) | Baseline | Checked |
| --- | --- | --- | --- |
| Gmail | 26 messages fetched read-only (school / activities / billing / claims / tickets / ads) | Qwen27B verdict on the same message (watch.log) | kind agreement, date check, latency |
| EXS notices | 8 longest from NAS `school_content` | medium vs high | valid JSON, date present in source (`datecheck`), amount present in source |
| Klasso messages | 8 longest from the same table | medium vs high | same |
| Image reading | 2 real Klasso images + 2 synthetic notices (amounts / dates / phone / repeated digits) | ground truth | per-item hits, extra digits |
| Deals extraction | 7 `deals_raw` rows (1 judged "not an offer" by Codex) | Codex's extraction in the DB | passes `extract.check`, offer count / nodes / amount / deadline |
| Elsa multi-turn | 6 real `convo_turn` dialogues (drafting constraints, follow-ups, "you're wrong") | production reply at the time | real `agent.handle` + real executor (read-only capabilities, no Feishu send) |

## Key measurements

| Class | Local medium | Local high | Current / baseline |
| --- | --- | --- | --- |
| Gmail (26) | valid 26/26 (rerun on new code, 18 msgs: 1 call each, 0 tool-call leaks), p50 27 s; ad verdict matches Qwen27B 23/26 (stricter: school fundraiser, 2 StubHub auto-replies flagged as ads) | 6/7 (1 tool-call leak in body), p50 86 s, same verdicts | Qwen27B p50 65 s per message |
| EXS notices (8) | valid 7/8, p50 36 s; 2 dates not in source (1 genuinely invented deadline) | 7/8, p50 50 s, max 147 s; 0 dates | both levels had 1 tool-call leak (fixed) |
| Klasso messages (8) | 8/8, p50 23 s; 1 date | 8/8, p50 49 s, max 236 s (8061 tokens); 1 date | — |
| Image reading (4 images, 38 items) | 38/38, 11–53 s | 38/38, 16–60 s | repeated digits 227.11 / 2277110 / 604-555-1155 all correct |
| Deals extraction (7) | — | passes `extract.check` 4/7, 35–647 s each, 6k–18k tokens | Codex 7/7; the 4 passing match Codex |
| Elsa multi-turn (6) | 1 factual error (wrong teacher name), 2 weaker than original, 3 on par; 21–231 s | teacher name fixed, rest same; 44–326 s, 1 engine truncation at 2446 tokens | original production reply (Qwen27B era) |

- Thinking tokens: gmail medium p50≈700 (occasionally 3700), high p50≈2200; one Klasso high 8061; deals high ~6000 — the old flat 4000
  would truncate and discard.
- Conclusion: classification / field extraction / image reading pass locally; dates are still invented sometimes (even at high), so code
  verifies them; Chinese multi-turn and complex format constraints (deals: cite an id per field) are weak spots.
- Follow-ups split out: code-side date check for EXS / Klasso (calendar); photo-backup to the background tier (health); local retest of
  moments verification (android); deals local retest after prerequisites (deals); whether Elsa uses high / drafts in the cloud (pending
  owner decision).

## What changed (shared gideon-dev code)

1. **Five thinking levels + downgrade only** (`thinking.VALID / fit`): all five Inkling levels accepted; if the server rejects one, fall to
   the highest it accepts and warn, ⛔ never upgrade. The old `high → xhigh` was a patch for Qwen lacking high.
2. **Two work levels**: someone is waiting (Elsa default / drafting, runner interactive jobs, Pi tool loop) = `thinking.WORK` = medium;
   background tool-less jobs default to `thinking.BATCH` = high (`runner.think_for`; an explicit `think` at the call site wins). Rationale:
   high is 1.5–5× slower, so trade speed for accuracy only where nobody waits.
3. **Separate thinking budget** (`llm.THINK_TOKENS`, `LocalLLM.max_tokens_for`): thinking tokens count against max_tokens, previously a
   flat 4000; now answer 4000 + thinking minimal 1000 / low 2000 / medium 4000 / high 8000 / xhigh 16000, shrunk to the remaining window,
   never below 4000.
4. **Tell tool-less calls "no tools this time"** (`capcatalog.NO_TOOLS`, `inject(tools=False)`): the catalog says "call
   gideon_catalog_detail", and Inkling followed it by emitting `<tool_call>` in the body of summary jobs, failing validation and wasting a
   cloud escalation; with one added sentence the same input passes locally on the first try.
5. **Pi tool loop honors `task.think`** (`qwen_tools.run_tools`, previously hard-coded medium).
6. **Gmail**: body 6000 → 12000 chars (`imapfetch.BODY_CHARS`, same value in watch), 6 → 12 messages per run, thinking explicitly medium;
   glossary entry added mapping the Chinese terms for a makeup class → makeup lesson.

## All call sites

Per call site (chain · thinking · timeout · limits · original rationale · recommendation · evidence):
[local-model-eval-sites.md](local-model-eval-sites.md).

## Hard-coded constants left unchanged

- `runner.INTERACTIVE_BUDGET_S = 90`: interactive jobs stay medium; Inkling medium takes 20–35 s, so 90 s fits with queue headroom; moving
  interactive jobs to high must widen this too.
- `listener.LLM_BUDGET_S = 600` (Elsa's cap on waiting for the local model), `agent_loop.toml` 540 s: caps, not durations; Inkling is
  faster, no change.
- `qwen_tools.SEARCH_MAX_TOKENS = 2048`: the search tier only answers without thinking (library `websearch.run` defaults thinking off); no
  production call site uses `tools="search"`.
- `llm.DEFAULT_MAX_TOKENS = 4000`: now only the answer cap; thinking is extra.
- 64K window without DFlash (local_llm's call); large prompts (Feishu up to ≈53k, patrol ≈65k tokens) are covered by `max_tokens_for`
  shrinking the thinking budget.
