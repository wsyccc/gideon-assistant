+++
id = "idle-chat-sell"
title = "One-message selling (finalized in the Elsa DM)"
summary = "Receives photos in the Elsa DM, drafts and revises the listing; hands it to Muse only after explicit approval of a read-back version."
expert = "gideon-dev"
paths = ["src/gideon/idle/sell*.py", "src/gideon/dev/backlog_sql/0023_idle_chatting.sql"]
design = ["docs/design/idle-chat-sell.md"]
tests = ["tests/test_idle_sell.py", "services/feishu_bot/test_idle_sell_bot.py", "tests/test_idle_graphs.py", "services/feishu_bot/test_sell_handover.py"]
+++
- Approval binds to the latest version Elsa sent and its content fingerprint. The owner's intended price keeps the original words, with research reference prices listed separately. Titles and descriptions omit missing info. Pickup is read from `config/idle.toml`. Design decision: exceptions explicitly requested in a revision are verified per field against the owner's words, recorded and flagged.
- The model chooses photo deletion, hold, edit and publish. Explicit photo deletion and approval must bind to a read-back new version. Replays or a hold require reconfirmation.
- Selling with photos via the system bot is handed to `sellhandover.py`.
