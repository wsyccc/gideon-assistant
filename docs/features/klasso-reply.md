+++
id = "klasso-reply"
title = "Reply to a teacher on Klasso (school.klasso_reply)"
summary = "Elsa drafts, the owner confirms the full text, then it is typed into the Klasso conversation pinned by the notification (on friday's logged-in browser), sent only if the input box reads back identical, and verified via the API."
expert = "gideon-calendar"
paths = ["src/gideon/connectors/klasso_reply.py"]
design = ["docs/design/klasso-reply.md", "docs/design/klasso-reply-marker.md"]
tests = ["tests/test_klasso_reply.py", "services/feishu_bot/test_klasso_confirm.py", "services/klasso_watch/test_reply_pin.py"]
+++
- Owner only (`ctx.actor`); model entry points need an executor with `holds_writes` (ConfirmGate; `gateway.agent.OWNER_CONFIRM_CAPS`).
- Target conversation only from `notify_ctx.klasso` (recorded by klasso-watch); `klassoreply.fill` overrides args before pre-checks. Not a Klasso conversation notification = Elsa gives copyable text instead.
- One teacher only: one-to-one in place; announcements / group chats go to the existing one-to-one with that teacher. ⛔ Never creates a conversation.
- Inferred recipient must match the notified teacher. A send record is written before Send; same conversation + text gets only one Send per 24h. It is kept even after read-back confirms, and blocks even if the teacher has written again (identical text can't be matched to the earlier click).
- Before Send: 24h duplicate check, recipient check, clear -> insertText per line (⛔ no Enter) -> Send only if read-back = text. Error after Send = unknown.
- After clearing, wait for the localStorage draft to save empty.
- Reads only via intercepted ss2_gql; browser call site in `config/browser_uses.toml` (`klasso-reply`). Debug commands in the design doc.
