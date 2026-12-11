+++
id = "doctor"
title = "Correction expert gideon-doctor (Alex unhappy -> fix-now answer + root cause + backlog item + findings)"
summary = "When Alex is unhappy with Elsa or the system bot: the bot process files a case by code criteria; a server cron has local Qwen re-check weak signals -> cloud Codex -> agy -> Claude produce a fix-now answer + root cause -> reply in the original thread with read-back, file a bug backlog item and enqueue it by severity; closing it requires a registered finding."
expert = "gideon-doctor"
paths = ["src/gideon/doctor/**"]
design = ["docs/design/doctor.md"]
tests = ["tests/test_doctor.py"]
+++
- Trigger criteria live only in `trigger.classify` (strong = intervene directly / weak = local Qwen re-check). Hooks `hook.observe` / `turn_done` sit in `feishu_bot.bot._handle`; they only persist, never call a model.
- Scheduled step `run.process`: no intervention without a prior bot reply; wait for the bot to finish replying; dedup by thread + the reply complained about; per-thread / per-day caps; ledger at `<state dir>/doctor/ledger.jsonl`.
- Chain `run.CHAIN` = codex -> agy -> claude, tiers `*.doctor` (`config/models.toml`) + account-pool order `gideon/claude#doctor`; output is validated in code by `run.problems`.
- Filed item notes carry `findings.DOCTOR_TAG` -> on done, `findings.receipt_problem` only accepts a really registered `gf-…`. Case records: `bin/gideon-dev doctor list|show|ledger`.
