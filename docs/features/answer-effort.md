+++
id = "answer-effort"
title = "Exhaust sources before answering (Elsa may not say \"not sure\" early)"
summary = "A reply saying \"not sure / ask the school\" while required sources are unchecked is bounced to call more tools; still unsure -> escalate to Codex -> Claude (running read-only capabilities and checking the original wording); the system prompt carries code-computed today / tomorrow."
expert = "gideon-dev"
paths = ["src/gideon/gateway/exhaust.py", "config/answer_sources.toml"]
design = ["docs/design/answer-effort.md", "docs/design/answer-effort-mail.md", "docs/design/answer-effort-domains.md"]
tests = ["tests/test_exhaust.py", "services/feishu_bot/test_deepmail.py", "services/feishu_bot/test_mailfacts.py", "services/feishu_bot/test_answer_domains.py", "services/feishu_bot/test_deep_domains.py"]
+++
- Wiring: `agent.handle(exhaust={question, school, pre})` bounces at the exit (at most 2 times) -> `Reply.unsure`; `turnanswer.deep_escalate` then calls `feishu_bot/deepanswer.escalate`.
- Which sources must be checked lives only in `config/answer_sources.toml` (per domain; school is just one). New source / domain = one line + a test. The escalation tier runs all read-only capabilities minus `deepanswer.DENY`; for notification threads all notify_ctx fields enter the prompt and tools are preselected by category: `answer-effort-domains.md`.
- Asking for materials (`ASK_RE`) / saying "nothing stored" (`NOINFO_RE`) also counts as unsure; shared with the system bot.
- Gmail notification threads re-read the original email on follow-ups: `answer-effort-mail.md`; factual questions read it even when the model is confident, and a reversed payment method is corrected at the exit.
