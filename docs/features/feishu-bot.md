+++
id = "feishu-bot"
title = "Feishu bot (threaded chat + notification backend)"
summary = "Long-lived Feishu connection on server: identifies the sender, reads threads, runs the assistant chat, confirms writes before executing, and provides a send channel."
expert = "gideon-dev"
paths = ["services/feishu_bot/**", "src/gideon/connectors/feishu.py", "src/gideon/gateway/daybrief.py"]
design = ["docs/design/feishu-bot.md", "docs/design/day-brief.md", "docs/design/capability-gap.md", "docs/design/coordinator.md", "docs/design/feishu-group.md", "docs/design/deals-kb.md"]
tests = ["services/feishu_bot/test_bot.py", "services/feishu_bot/test_gaps.py", "services/feishu_bot/test_sysbot.py", "services/feishu_bot/test_durable.py", "services/feishu_bot/test_idle_floor_route.py", "services/feishu_bot/test_doctor_hook.py"]
+++
- Only open_ids in `config/actors.toml` with `kind="feishu"` and can_invoke are recognized (read-only tier: `familyread.py`); strangers are only logged to `unknown_senders.jsonl` and never reach the model.
- Routing graph: `feishu-turn-flow.md`.
- Alex's messages are credential-masked first, then a reasoning model picks tools. Writes verify the original wording, reply target, latest confirmation and identity.
- App Secret enters memory via secretstore; dev sessions send in dry-run.
- Image+text notifications: `upload_image` + `send_post`.
- Capability gaps: `gaps.py` records gaps / approval by Alex only, `gapwatch.py` drafts proposals (`capability-gap.md`); two apps `sysbot.py` + `listener` (`feishu-bot.md`); system replies use level=high (`notify-feishu.md`).
- Group chat: `feishu-group.md`; batching and parallelism: `msg-queue.md`; pending confirmations disappear only on "做" (do it) / cancel / timeout (`test_pending.py`); crash recovery via `executing.json`; mail replies on Alex's behalf `mailreply.py`.
- Flagging mistakes: `mistakebook.md`; Card 2.0 downgrade: `toolloop-escalate.md`; mail events: `gmail-caldiff-flow.md`.
- System card readback: `lark-format-guide.md`; buttons: `ask-buttons.md`, `owner-decide.md`.
- Follow-up questions: `deals-followup.md` (voided ones not recorded).
- Sending on behalf: `gmail-send.md`.
- Fallback graph: `course-notices.md`.
- Routing action `site_login` (store a login credential, Alex only): `site-login.md`.
