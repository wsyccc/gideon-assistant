+++
id = "safety.plain-output"
title = "Output to Alex / Sam must be plain language"
trigger = "path"
paths = ["services/feishu_bot/bot.py"]
enforcement = "machine"
enforced_by = ["src/gideon/plainout.py", "src/gideon/connectors/notify.py", "services/feishu_bot/bot.py", "tests/test_plainout.py",
               "tests/test_plain_drafts.py"]
summary = "Push bodies and bot replies must pass plainout.gate (three plain-language sections)."
+++
Every new output path goes through `gideon.plainout.gate`; only fixed short phrases may use `say(raw=True)`. See `docs/design/plain-reply.md`.
