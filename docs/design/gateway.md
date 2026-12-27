# Assistant gateway (gideon ask)

## One conversation turn

```
phone / Siri / HA ─▶ gideon ask "<one sentence>" --as ha_user:<HA user id> --message-id <source message id>
                     │
                     ▼
          system prompt (speaker = authenticated principal; date, time zone, family, rules)
                     │
          Qwen (OpenAI-compatible /v1/chat/completions, tools = enabled capabilities)
                     │ tool_calls
                     ▼
          Executor (arg validation / identity / idempotency / read-back / receipt) ─result─▶ back to Qwen ─▶ spoken Chinese answer
```

- Tool definitions are generated from `config/capabilities.toml` (`src/gideon/gateway/tools.py`), **enabled only**; the `.` in capability ids becomes `__`.
- A write capability's `request_id` = source message id + capability + args hash: if the phone resends the same sentence, the calendar is not changed twice.
- One turn of conversation is a graph; round limit and gates: `gateway-graph.md`.
- Unrecognized identity -> polite refusal, no model call.
- The model cannot bypass the executor: unregistered args are rejected; disabled / proposed capabilities are not tools.

## Setup on Friday (the inference host)

1. Run Qwen's OpenAI-compatible service on Friday (vLLM or Ollama) and confirm tool-calling support.
2. Write `~/.config/gideon/gateway.toml`:

   ```toml
   base_url = "http://10.0.1.9:18080/v1"
   api_key_file = "~/.config/gideon/qwen.key"   # mode 600, otherwise refused. Gideon has its own key, separate from dev-harness
   timeout_sec = 15        # legacy embeddings path only; generation calls use the per-call budget_s
   ```
   Service: Friday's local_llm v0.1.0 (LAN address only). Client: the `local-llm` library (git-tag pinned in requirements-runtime.txt); `LocalLLM` in `gateway/llm.py` is a thin adapter, called only via the `agents.runner` Qwen tier, `gideon ask` and the Feishu bot (see agents.md).
3. Smoke-test with `bin/gideon ask "明天有什么安排"` ("what's on tomorrow"); then use `--as ha_user:<Sam's id>` to verify "I" resolves to Sam.
4. Real Chinese eval set: relative date words, family terms of address, single vs. recurring events, asking for missing info, reporting unknowns honestly.
5. Phone entry (planned): HA passes the authenticated user id and message id to gideon-api on Friday.

Without config, `gideon ask` returns "Qwen gateway not configured".

## Thinking tiers and priority

- Thinking tier is not hard-coded: the desired tier goes through `thinking.fit` against the server caps (supported -> sent; unsupported -> step down, then up, with a warning; none supported = off; not passed = medium; ⛔ there is
  no off / minimal / low; the runner's tool-less tiers take xhigh→high→medium→low→minimal, then up, floor medium). `think_for`, the Pi loop and `THINK_TOKENS`: `local-model-eval.md`.
- Every call carries `priority`: Feishu / `gideon ask` = interactive; batch jobs (summaries etc., `AgentTask(priority="background")`) = background. The library changes the seed itself on retries of the same request.
- Measured on 3 multi-step arithmetic questions: thinking off 0.7–0.8s, 2 of 3 wrong; medium 2.0–4.6s, all correct (the basis for "at least medium").
- Truncation: output hits the limit with no tool call -> `LLMTruncated` (an `LLMUnavailable`); the runner's consult loop retries once with "don't guess, ask" (`agents-consult.md`).
- Tool loops and fallback: same tool + same normalized args (`agent.call_key`: JSON keys sorted, strings lowercased and whitespace-collapsed) in two consecutive rounds -> the second is not executed (returns `repeat`); the next round drops tools and demands a plain answer. If the tool-less final round still emits call text, `parse_text_calls` (Qwen XML / JSON) parses and executes it once (bad names dropped) before concluding; fall back only if unparseable. Fallback text `partial_text` only echoes the user's latest sentence + "checked X" + the capability's plain name (`max_rounds` / `tool_leak` / `deadline` / `malformed_tool`); bad calls / degradation escalate a tier first (`toolloop-escalate.md`); `LEAK_FALLBACK` is only the `bot.say` backstop.

## Capability catalog injection

Each `LocalLLM.chat` and `agent.handle` call merges in a code-built "what Gideon can do" catalog (`capcatalog.py`, ≤`LIMIT`). The capability section lists all capabilities + a one-line usage card; preselected capabilities get the full usage card up front; write capabilities without a card first return the card instead of executing; read results gain a `usage_card` key. Elsa's `knowledge_search` reads only the local knowledge cache (see `usage-cards.md`); the Elsa loop also has the read-only tool `gideon_catalog_detail`. Gap reports are checked against the catalog first (requests needing stored credentials are always rejected; a matching data source with untried tools -> look first). See the `capability-catalog` card and `capability-gap.md`.

For read-only evidence tools (`read_tools`), `agent.handle` `calls` also records `has_content` (read-back content non-empty); the system-thread evidence check `sysagent.has_evidence` uses it (`sysbot-agent.md`).

- `agent.handle(cache_bypass=)`: when true, code blocks `school.cache_search` (returns bypassed + an instruction to query live); `Reply.cache_used` flags whether this turn read the school content cache; prompt rule 6 says to check the cache first for school questions. See `docs/design/school-cache.md`.
- With `cache_bypass`, answering without calling tools is not allowed: nudge once with `BYPASS_FORCE`; if school live search still hasn't run -> fixed `BYPASS_NO_LIVE` reply (`degraded=bypass_no_live`).
- `live_ok`: after the cache is challenged, only a truly live result counts (klasso_search needs `refreshed=true`).

## Per-question tool picking

`agent.handle` no longer hands every capability schema to the model: `gateway/toolpick.py` picks ≤8 by domain keywords in `config/toolpick.toml` (rules, no model call), plus the fallback `gideon_list_all_capabilities` and the catalog detail tool. Nothing picked = fallback only; once the model calls the fallback, the next round gets the full set. The capability catalog is still always injected (capcatalog).
- Prompt: a missing write capability -> propose the gap, never tell the user to do it by hand.

Step limits: `agent.handle` round / wall-clock limits come from `config/agent_loop.toml` (`max_rounds`=10, `deadline_s`=540); on timeout -> `degraded=deadline`, and `partial_text` honestly says what was and wasn't found.

Conversation memory: `Reply.calls[*].result` carries executor results for `convomem` archiving (`convo-memory.md`).

School routine: prompt rule 7 has Elsa use `school__routine` first (weekday + school calendar, with its basis; ask family if not found); see `docs/design/school-know.md`.

Review before executing: for capabilities in `agent.OWNER_CONFIRM_CAPS` (`gmail.send_reply`, `gmail.send`, `school.klasso_reply`), if the model picks one and the executor lacks `holds_writes` (only the Feishu `ConfirmGate` has it) -> the tool result is rejected, not executed; so `gideon ask` cannot send email. See `docs/design/gmail-reply.md`, `docs/design/klasso-reply.md`.

Exhaust before answering: `handle(exhaust=…)` says unsure without checking all sources -> bounced to call more tools; still unsure -> `Reply.unsure`. The system prompt carries a date table; see `docs/design/answer-effort.md`. In an original-email thread, a question about amount / card / time answered without reading the email is bounced even when confident; if still unread after retries -> `Reply.mail_unread` (`answer-effort-mail.md`).

- `readtools.NETSEC_READ` adds network-audit data (state / reports / cache / latest) to the system thread's global read-only roots (never the audit directory itself, which holds router private keys); `agent.handle(extra_tools=…)` = capabilities always provided regardless of toolpick (system threads always get web.search).

Deal questions: `handle(deals_question=<original question>)` routes the reply through `deals.gate`; when to conclude and how the opportunistic KB lookup feeds later gates: `deals-kb-gate.md`.
Context-overflow retry: `course-notices.md`. Read-only `persona` tier.
