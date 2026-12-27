+++
id = "safety.plain-output"
title = "Output to Alex / Sam must be plain language"
trigger = "path"
paths = ["services/feishu_bot/bot.py", "services/feishu_bot/turn*.py"]
enforcement = "machine"
enforced_by = ["src/gideon/plainout.py", "src/gideon/connectors/notify.py", "services/feishu_bot/bot.py", "tests/test_plainout.py",
               "tests/test_plain_drafts.py", "services/feishu_bot/test_reply_no_template.py"]
summary = "Push bodies pass plainout.gate (three sections); bot chat replies pass answer_gate (⛔ three sections)."
+++
Pushes go through `gideon.plainout.gate`, chat replies through `answer_gate`; only fixed short phrases may use `say(raw=True)`. See `docs/design/answer-card.md`.
