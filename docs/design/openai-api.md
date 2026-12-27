# openai_api tier: call the OpenAI API directly on the credit that comes with the subscription

Use the granted API credit first. Per OpenAI (help.openai.com/en/articles/20001626) it pays only API-platform usage
(Responses / Chat Completions etc.), **not Codex used via an API key**, so the Codex tier can't spend it: a separate tier.

Code `src/gideon/agents/openai_api.py`, switch and price estimates `config/openai_api.toml`.

## Where it sits

When `runner.active_chain` / `run_agent` order the chain, `openai_api` is put at the front of **the whole chain** (the four
levels daily / cloud takeover / review / correction, including an order the owner changed online):
`openai_api → qwen → codex → …`. If any condition fails it is left out and the chain is as before:

1. this host is friday (the pool machine);
2. `enabled = true`;
3. the pool's `credit_list` has an OpenAI key (`codex-api:*`) with a **granted**, usable, reliably estimated, unexpired
   balance that, after local direct spend, is still above the pool's safety margin.

Not added for single-tier calls such as `chain=("claude",)`, chain slices, or the code-review chain (fixed order, needs
the repo). Not used for the `level=high` drafting step (the review step uses it; both would be reviewing itself); when
local is unavailable, the draft comes from codex and the review tier is the same model, review skips direct calls too and
codex moves to the end of the review chain.

## Which calls fit

One code criterion: `AgentTask.tools == "none"` (no tools, all material in the prompt; images allowed). The others are
recorded `skipped` and follow the original chain. The web switch `web` is ignored (direct calls give no built-in tools).

| | Call sites (`config/agent_uses.toml`) |
| --- | --- |
| Fit (summarize / judge / converse / extract / draft) | say-route intake-split calendar-fallback session-distill klasso-watch klasso-image-text exs-watch gmail-watch gmail-caldiff invest-extract capability-gap-plan school-know-extract school-follow-judge convo-cal convo-replace course-change course-clash-reply elsa-* (draft / deep answer / cause lookup / fallback) deals-* (the whole-chain ones) sysbot-plain mycity-watch site-login-intent photo-backup high-review (review step) mistakebook-audit doctor |
| Don't fit (read repo / write code / operate devices) | dev-review coord-analyze netsec-triage moments-posted-check(`read`) alex-agent fix-session(`device`) sysbot-agent(`inspect`) |
| Not through the whole chain, not used yet | runner-consult agents-ladder muse-popup, mistakebook-ner (local model only, for names) |

**Only what runs on friday actually benefits now** (plain-language rewrite of dispatch notices, dev CLI etc.). Most
services in the table run on server, where this tier is never added; that needs the pool to make the call and Gideon to
switch to it (queued).

## Key and spend

- The key never leaves friday: pool `pick_family family=codex` with `avoid` = all subscription accounts, so it lands on the
  paid slot, accepted only if the reply's `remote.pool_host` is true; the key stays in process memory and the request
  header, never written or logged. The pool decides which key, but it must be one of those with granted money to spend;
  given another one, avoid it and ask again until it offers nothing new. HTTP redirects are not followed (that would carry
  the key elsewhere). Requests fix `service_tier: default` (standard price, matching the estimate).
- No request when: less than 5 s are left for this job after picking; the grant expires within the request's maximum
  duration; an entry with an unreadable expiry date is not counted.
- Model and effort = tier table `codex.<tier>`. Requests carry `store: false` and no built-in tools.
- Images are fixed at `detail: high` (at most 2500 patches per image); if the configured `image_tokens` is below 6250 the
  whole tier is off. The per-patch multiplier of gpt-6.2 is unknown; assumed ≤2.5.
- A whole-request deadline (seconds left for the job): every pool call while picking and the ledger lock get only the
  remainder; the reply is read in chunks and cut off at the deadline (urllib's timeout only bounds single socket ops).
- A `codex_model` / `codex_effort` named by the call site is honoured (the estimate uses the actual model).
- Before leaving the host, only credential codes are masked, like the codex / claude tiers (standalone API key / JWT /
  refresh token + labelled values; long hex such as commit ids is kept); a call site's own `scrub_for_cloud` for cloud
  tiers applies too (the name isn't qwen).
- Refusals (judging and reporting share the time left, with 2 s grace near the end): quota / no money / bad key are judged
  by the pool's `classify_text`, and if so `report_outcome` (the pool cools that key); per-minute limits and 5xx are not reported.
- **Ledger**: the pool can't record direct spend yet. Local `~/.local/state/gideon/agents/openai-api-spend.jsonl` (fixed in
  this user's home, not following `GIDEON_STATE_DIR` / `XDG_STATE_HOME`) first pre-records the worst-case cost (input by
  bytes plus wrapper margin, output at the cap, top unit price; the request is sent only after it is on disk). Balance
  check and pre-record are under one file lock (concurrent processes can't spend the same slice); replaced by the real
  number after the reply; timeout / disconnect / 5xx / redirect keep the worst value (it may have run); 4xx counts 0. Only
  account id, model, task name, tokens and cost are recorded.
  Spendable = pool's estimated balance − local spend since that billing reading (the billing page lags, so 1 hour further
  back). Spend is **deducted whichever key it was**: two keys of one organization may register the same grant, rather
  spend less. A half line left by an interrupted write doesn't swallow the next one. The ledger retires once the pool records spend.
- A model without a price estimate = can't estimate = the whole job skips this tier (add prices when the tier table's
  model changes; `tests/test_openai_api.py` locks the in-repo seeds).

Nothing extra is needed when grants are about to expire: this tier is used first and OpenAI deducts the earliest-expiring first.

## Off-the-shelf evaluation

Candidates: ① the official OpenAI Python SDK — active, Apache-2.0, safe, but not worth a dependency for one non-streaming
POST; ② LangChain model clients — ruled out; ③ the local_llm repo's OpenAI-compatible client — only for the local Qwen
server, Chat Completions, no external keys or costs; ④ Codex CLI with an API key — the granted credit doesn't pay for that.
Conclusion: build it — one stdlib HTTP call plus pool picking and bookkeeping; smallest license, maintenance and security surface.

## Source of truth and periodic checks

Balance, expiry, safety margin, which key: the pool ledger (billing-page readings). A reading older than 7 days is marked
unreliable by the pool → the tier stops by itself. The `openai_api` line of `runner.status()` shows what is spendable and
why it is left out.

## How changing facts are derived

Monthly grants and expiry dates are computed per batch by the pool; only the conclusion is read here. Unit prices are upper
bounds in config; a new model without a price is disabled, not guessed.

## Agent fallback

This tier is just one rung: any doubt (pool unreadable, can't estimate, refused, timeout, unfinished, output invalid) falls
to the original chain Qwen → Codex → agy → Claude.

## What will change / failure handling

- When a batch expires and only the monthly grant is left: stops at the safety margin, resumes once a new batch is read.
- Billing reading stops → the reading expires after 7 days and the tier silently stops; the chain works as usual. Newer
  pool versions require the account to be registered (`api set-page`) and the reader to send `page_org` / `page_login`;
  until then readings stop.
- The local Qwen on friday sees fewer samples (calls that go direct don't ask Qwen first), so the mistake book gets fewer
  positive samples.
- If the account has a card, use beyond the grant costs real money: the defences are the safety margin and local
  bookkeeping; other tools (or other system users) using the same key are invisible between two billing readings (the real
  fix is bookkeeping by the pool).
- Off switch: `enabled = false` in `config/openai_api.toml`.

## Verification

- Verify with real calls on friday against the real pool and API: the chain orders `openai_api → qwen → …`, and when local
  spend exceeds the balance the chain reverts and codex answers without calling OpenAI.
- **Not verified**: the platform bill deduction (project keys have no billing API). Check that a later billing-page reading
  shows the grant reduced.
