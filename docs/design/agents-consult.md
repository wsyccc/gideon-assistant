# Local model consults when unsure — `consult` tool on runner's Qwen tier, chain Codex → agy → Claude, jargon glossary

## Why

Design decision: when the local model hits unknown jargon, material it cannot make sense of, or facts its own web search cannot find,
it may ask Codex, agy or Claude to clarify or search. Combined with "use the local model wherever possible": **local first + consult
when unsure**, not handing the whole job to the cloud at the first difficulty. A consult fills in one piece of knowledge; the local
model still finishes the job.

## Flow (code: `src/gideon/agents/consult.py`, `runner.QwenBackend._run_consult`, `agy.py`, `glossary.py`)

1. On runner's Qwen tier, tool-less jobs (`tools=none`) give the local model exactly **one** tool, `consult` (`consult.SPEC`); the system
   section is the capability catalog + `consult.guide` (when to consult, rules, other catalog tools unavailable this time).
   `AgentTask.consults` = per-job cap on real consults (None = `MAX_CONSULTS`, 0 = no tool, plain single call). The Pi tier with file
   tools and the search tier have no consult (Pi takes no Python tools).
2. The local model calls consult (structured tool_calls; an inline `<tool_call>…` is also accepted, consult only) → `Session.handle`
   decides → result goes back as a tool message → it continues until it answers. `max_steps = cap + 2`; total time = the tier's
   `budget_s` (90 s interactive).
3. When to consult (code + guide), four `KINDS`: jargon — unknown term / abbreviation (term required; several terms joined by 、 in one
   ask, ≤`JARGON_BATCH`, split by `split_terms`, numeric slashes like 5/24 are one term; missing question filled in by code); confusing —
   contradictory material; search — a web fact it cannot find / trust; judgment — a call it is unsure of.
   Spin retry: the local model tends to keep guessing in its thinking ("NLL might mean …? Hmm") until truncated without consulting → on
   `LLMTruncated` with zero consults, runner retries once with `TRUNCATED_RETRY` ("don't guess, consult") and thinking lowered to WORK;
   truncation again, or after a consult, fails as-is.
4. Glossary first: each jargon term goes through `Glossary.lookup` (curated seed `config/glossary.toml` → host-learned
   `<state dir>/glossary/learned.json`; terms and aliases normalized by `norm`). All hit → answer from the glossary, ⛔ no cloud call,
   not counted; partial hit → ask only the missing terms (one consult).
5. ⛔ Outsourcing the job: `outsourcing_problem` — question > 400 chars / excerpt > 1500 chars, task-completion phrasing ("per the task
   requirements / output the final JSON / do it for me"), or ≥2 of this job's JSON keys or its completion marker → rejected (error back to
   the local model, nothing sent).
6. Cap: consulting after `max_consults` real consults → `over_limit`; runner records `consult_limit` on the Qwen tier, stops, and the
   whole job escalates along `CHAIN`. Consult before writing `unsure` (`consult.unsure_nudge`; the local model prefers dumping unclear
   items into `unsure`): non-empty `unsure`, zero consults, quota and time left → runner nudges once; if the nudge errors / times out /
   is invalid → submit the first version (⛔ never worse than no nudge).
7. Timing: each consult gets `min(CONSULT_TIMEOUT_S, remaining − ANSWER_RESERVE_S)`; under `CONSULT_MIN_S` → "no time left to consult".
   The three backends are tried in turn sharing that budget (none called below `TIER_MIN_S`).
8. To the cloud: all text through `scrub_for_cloud`. Web via `web_for`: `consult_web` default = only jargon goes online, sending only the
   term + task name (privacy); True = full web with excerpt; False = offline (Gmail). Online = Codex web_search=live, Claude with only
   WebSearch/WebFetch; agy skipped when offline (the consult task carries `no_search`).
9. Write-back: each `entries` item of a jargon answer (one term may use top-level term / meaning) goes to `Glossary.learn` when confident
   (item's flag, else top-level), the answered term or alias normalizes to an asked term (⛔ never unasked terms), meaning 2–300 chars,
   sources http(s) only. Stored as `status=auto` (pending review) with learned_by / learned_for / first_seen; skipped if already present
   in any source; locked atomic write.
10. Ledger: every consult (incl. hits / rejects / over-limit / no-time) appends to `<state dir>/agents/consult.jsonl`: task, kind, terms,
    question, outcome, who, seconds, learned terms. A summary lands in the Qwen tier's `Attempt.detail`, visible in caller logs.

## agy backend (`agy.AgyBackend`; consults use the none tier)

- Identity = the agy already logged in on that host (Google login stays there, ⛔ no credential copying); if remote, run over ssh with the
  prompt on stdin; one-shot empty dir, `--mode plan --sandbox --output-format json --print-timeout` + `--settings` (see `agy-leg.md`), ⛔ `--dangerously-skip-permissions`.
  Tier `agy.default` (seed gemini-4-neon-high).
- Slot picking / switching tier on quota / host / fallback ledger: `agy-leg.md` (pool `pool.pick("agy")`, ⛔ switching hosts on quota).
  The prompt is still expanded into `-p` remotely (stream-json not yet verified).
- Consult chain = `runner.CLOUD_CHAIN`.

## Build vs reuse

- Options: ① local_llm's `agent.toolloop` (Python function-tool loop, same maintainer); ② Pi tool loop + extension; ③ a ~15-line loop in
  runner on top of `LocalLLM.chat`. Maintenance: ①② local_llm, ③ Gideon. Licenses: all in-house; agy is an installed CLI within
  subscription quota, no new cost.
- Safety: one concrete question + a sentence or two of excerpt, scrubbed; cloud is read-only with no file tools; agy credentials stay on
  their host; the test seal covers agy.
- Decision: ③ — ① uses the raw client and would bypass `LocalLLM.chat`'s capability-catalog injection, thinking budget, queue retry and
  truncation detection, and all fake LLMs in the repo have the `chat(messages, tools)` shape; ② Pi takes no Python tools.

## Sources of truth

- Chain and cap: `consult.CONSULT_CHAIN` (within the configured window `consult_chain()` puts claude before agy, restored after the window in `engine_prefs.toml`) and `MAX_CONSULTS`; tiers from NAS `gideon.model_tier`.
- Glossary: curated seed `config/glossary.toml` (versioned, with sources); auto-learned per-host `glossary/learned.json` (pending review,
  periodically merged into the seed).
- Ledger: `<state dir>/agents/consult.jsonl`; agy pool view / fallback ledger: `bin/gideon agent status`.

## Facts that change

- agy quota: the pool's live `/usage` read is authoritative; the success `status` value was not observed on 1.5.18 → accept only "not a
  failure status + has an answer".
- Local answer time varies by model (100–250 s measured): `ANSWER_RESERVE_S` sized for it; re-evaluate on model change.

## Agent fallback

- All three fail / time out → the tool result says "consult failed, answer from what you have and mark what is uncertain"; the local
  model still finishes, runner validates per expect, invalid output escalates. Over the cap → whole job escalates. Call site registered
  as `runner-consult` in `config/agent_uses.toml`.

## What will change / when things break

- Pi tiers (read / write / device) and the search tier lack consult: needs local_llm Pi to accept caller tools (planned).
- agy in the main chain, tools, images; web for other Codex / Claude call sites via the same `AgentTask.web` (planned).
- Glossary in the NAS DB / Elsa answering jargon → the `Glossary(seed=…)` hook.
- Consults too slow → check `seconds` in consult.jsonl, tune `CONSULT_TIMEOUT_S` / `ANSWER_RESERVE_S`, or `consults=0` at the call site;
  wrongly learned term → delete it from learned.json.
