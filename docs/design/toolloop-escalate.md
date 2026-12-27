# Elsa tool loop: escalating bad calls, and restoring Card 2.0 context

## Problem

A multi-intent follow-up in a DM thread (cancel a class, plus "file a backlog item: update the calendar with thinking on such mail") got a garbled degradation reply listing empty tool names, mangled capability ids and an unrelated knowledge card.

Four root causes:
1. **Card 2.0 history lost**: Lark `GET /im/v1/messages?container_id_type=thread` returns only the title of Card 2.0 bot cards, the body is stripped server-side → the model could not see the previous turn's answer and looped tools to the 10-round limit.
2. **Degradation text used GUARD as the question and fed internal capability names to the output gate**: `agent.handle` passed the whole `prompt_ctx` to `partial_text` → it echoed `GUARD[:30]`; `partial_text` printed `gideon_list_all_capabilities`, `feishu.recent_threads` etc. → `JARGON_RE` in `plainout.answer_template` stripped underscored ids, leaving `「」「feishu.」「calendar.」`; an unrelated card found by `knowledge_search` also landed in `seen[-1]`.
3. **Loop degradation / bad calls did not escalate**: `max_rounds` / `tool_leak` / `deadline` did not set `unsure=True`, and bad calls (empty or truncated names `feishu.` / `calendar.`) were not intercepted, `partial_text` was sent directly.
4. **Multi-intent thinking tier and tool pick**: 「写排期」 (file a backlog item) matched `thinking.is_writing` and stayed `medium`, and history text crowded out `calendar.cancel_occurrence` and `backlog.add`.

## Approach (all criteria in code)

- **Restore Card 2.0 bodies (`feishu_bot/bot.py::_hydrate_bot_replies`)**: `build_context` fills title-only bot cards from `convo_turn` by message id or the previous user message's `<mid>:reply` (merged `rolled` ones skipped too); `owner_turn` routing does the same.
- **Bad-call interception and plain-language fallback (`gateway/toolloop.py` + `gateway/agent.py`)**:
  - `malformed_tool_name` / `has_bad_tool_call` catch empty strings and names starting / ending with dot / underscore (`feishu.` / `calendar.` / `feishu__`): `parse_text_calls` drops them; `agent.handle` neither executes nor records a fake gap, returns `degraded="malformed_tool", unsure=True` at once.
  - `deadline` / `tool_leak` / `max_rounds` also set `unsure=True`; `knowledge_search` doesn't go into `seen`.
  - `partial_text` uses `latest_question` to take only the user's latest sentence (never echoing GUARD / thread context / system footnotes); capability names become plain words via `tool_label`, internal meta tools and bad names skipped.
- **Tiered escalation alongside pending confirmations (`feishu_bot/turnanswer.py`)**:
  - local `malformed_tool` / `tool_leak` / `max_rounds` not already `xhigh` → first raise local thinking to `xhigh` and rerun (`ConfirmGate` only holds, never writes; the two rounds' `held` are merged and deduped by capability + args, not lost on truncation; gaps recorded in the first round are not recorded again).
  - still degraded (including `deadline`) → cloud `deepanswer` (Codex → Claude; deal questions go to the knowledge fallback, lookups still under the deals gate); with `held` present and `LLMUnavailable`/`LLMTruncated` or no cloud result, code states it deterministically (`_held_fallback_text`, no tool-less cloud call).
  - Fixed a card path where `r = fs.reply_card(...)` overwrote `Reply` and crashed the closing `remember`.
- **Multi-intent tier and tool pick (`gateway/thinking.py` + `agent.py` + `turnprompt.py`)**:
  - `thinking.is_multi_intent` (write + backlog / rule) starts at `HIGH`; 「写排期」 is no longer mistaken by `is_writing`.
  - `agent.handle` picks tools from the union of `user_q` and the full text; mentioning 「排期」 (backlog) also adds `backlog.add`.

## Off-the-shelf evaluation

- Candidates: (1) only prompt the model not to emit empty tool names and to fill context itself; (2) rewrite the Feishu loop on an external agent framework (LangGraph / PydanticAI); (3) code criteria and body restore in the existing `toolloop` / `agent` / `bot` / `convomem`.
- Maintenance: (1) relies on the model, uncontrollable; (2) another framework to maintain and rewiring ConfirmGate / cards / mistake book; (3) a few dozen lines of pure functions tested with existing modules.
- License: (2) mostly MIT; (3) in-repo.
- Security: (3) no new egress dependency, writes still go through ConfirmGate and executor, cloud escalation still redacted by runner.
- Conclusion: build it — on top of `convomem`, `ConfirmGate`, `EffortLLM` and `deepanswer`; code criteria, no new dependency.

## Source of truth and periodic checks

Full history bodies: the NAS `convo_turn` table (Card 2.0 readback gives titles only); bad-name / plain-name criteria in `src/gideon/gateway/toolloop.py` (also reads `config/answer_sources.toml` and registry titles); degradation / escalation criteria in `services/feishu_bot/bot.py` (constants) and `turnanswer.py`.

## Deriving changing facts

Dates / sessions from earlier replies are restored to the model from `convo_turn` by `_hydrate_bot_replies`; the model then queries live events with `calendar.events` for the exact `uid` and `occurrence`, not guessing from old cache.

## Agent fallback

On empty / truncated capability names, `tool_leak`, `max_rounds`: raise local thinking to `xhigh` and rerun (ConfirmGate only holds); still degraded or `deadline` → `deepanswer` Codex → Claude; only total failure outputs the plain `partial_text` (latest user sentence and plain capability names only), with confirmation cards still shown if `held`.

## What may change / failure handling

- If Lark later returns Card 2.0 bodies, `len(full) > len(text)` skips the restore automatically.
- A new capability prefix without a plain name: add to `toolloop.PREFIX_LABELS` or `config/answer_sources.toml`.
- A new shape of bad tool name (new separator): add to `toolloop.malformed_tool_name` with a regression test.
