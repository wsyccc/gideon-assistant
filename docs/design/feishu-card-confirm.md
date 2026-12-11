# Pending-confirmation card buttons: "✅ 确认执行" / "❌ 取消" (confirm / cancel)

When ConfirmGate holds a write operation, the bot replies with a card (plain-language title of what will be done, key params per capability, two buttons) instead of a text echo; if the card cannot be sent (API rejection) it falls back to the text echo. Replying "做" ("do") in text still works and syncs the original card to the result. Overall flow: `docs/design/feishu-bot.md`.

## Existing options

- Option A: the official `lark-oapi` `register_p2_card_action_trigger` (long-connection callback, same websocket as message events). Maintained by Feishu; MIT; still outbound-only, no public ingress.
- Option B: HTTP card callback (needs a public reverse proxy). One more exposed surface; rejected.
- Decision: use A; card JSON and PATCH updates via thin wrappers in `connectors/feishu.py` (`reply_card` / `update_card`), no new dependency.

## Source of truth

- Pending items remain in `<state dir>/feishu/pending.json` (each item now also has `pid` pending id, `actor` initiator, `rid`, `card_mid`); button `value` = `{act, pid, key, rid}`. Processed records in `cards_done.json` (pid → claimed / cancelled / expired / done / unknown / failed, last 300 kept).
- Identity source of truth stays `config/actors.toml`; whether a write capability is enabled and its params are valid is always decided by the executor at execution time.

## Deriving changing facts

- Expiry = 30 minutes from `ts` (`bot.PENDING_TTL`), judged with the clock at click time, never trusting the card text.
- Check order (`cardconfirm.handle_action`, under lock): registered and can_invoke (else "no permission") → Alex or the initiator → already processed (`cards_done`) → expired → claim (delete the pending item and record done). With repeated clicks only the first claims; execution is further protected by executor `request_id` idempotency; rejected clicks do not consume the pending item.
- Callbacks must answer within 3 seconds: confirm first returns a "⏳ 执行中" (running) card, real execution goes to the same single-thread pool (the Store belongs to that thread), and on completion `update_card` shows "✅ 已完成 / ⚠️ 结果不明(别重复执行)/ ❌ 失败" (done / unknown, don't rerun / failed); cancel → "已取消" (cancelled); expired → "已过期(未执行)" (expired, not run). Result cards have no buttons (card `update_multi`).

## Agent fallback

No model: all decisions are code. A failed card update is only logged and does not change what was executed (the result can still be asked in the thread); an unsendable card falls back to the text echo.

## Other buttons (not pending confirmations)

- `value.idle`: idle-item listing drafts (`docs/design/idle-listing.md`).
- `value.mcpgw = "kill"`: one-click shutdown of the public MCP gateway, Alex only, no TTL, a new request_id per click, via executor `mcpgw.kill`; see `docs/design/public-mcp.md` §monitoring and circuit breaker.

## What may change / failure handling

- After deploy, in the Lark developer console (both apps: Elsa and "Gideon System") under "Events & Callbacks → Callback Configuration", choose **long connection** and subscribe to `card.action.trigger`, then publish a version; without it buttons do nothing, while text "做" still works. The main session can do this via ego lite.
- On an unknown result (⚠️) ⛔ do not click again or resend; read back first.
