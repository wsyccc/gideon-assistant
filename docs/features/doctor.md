+++
id = "doctor"
title = "Correction expert gideon-doctor (unhappy user -> fix-now answer + root cause + backlog item + findings)"
summary = "When Alex / Sam / grandma is unhappy: code files a case, a server cron re-checks locally -> cloud fix-now answer + root cause -> reply in the original thread with read-back, file and enqueue an item; done requires a registered finding."
expert = "gideon-doctor"
paths = ["src/gideon/doctor/**"]
design = ["docs/design/doctor.md", "docs/design/doctor-graph.md", "docs/design/doctor-reality.md", "docs/design/doctor-family.md", "docs/design/doctor-facts.md"]
tests = ["tests/test_doctor.py", "tests/test_doctor_graph.py", "tests/test_doctor_reality.py", "tests/test_doctor_family.py", "tests/test_doctor_facts.py"]
+++
- Trigger criteria live only in `trigger.classify` (strong = intervene directly / weak = local Qwen re-check). Hooks `hook.observe` / `turn_done` sit in `turnintake.observe` / `turndeliver.finish`; they only persist, never call a model.
- Sam / grandma: only corrected answers are accepted, details go to Alex only (`doctor-family.md`).
- Scheduled step `run.process` = graph `run.CaseFlow`: no intervention without a prior bot reply; wait for the bot to finish replying; dedup by thread + the reply complained about; per-thread / per-day caps; ledger at `<state dir>/doctor/ledger.jsonl`.
- Chain `run.active_chain` (Claude priority window: `engine_prefs.toml`), tiers `*.doctor` + `gideon/claude#doctor`; output is validated by `run.problems`.
- Check against the live state before answering, drop restatements, reopen if wrong after rollout: `doctor-reality.md`; send/receive facts and corrections: `doctor-facts.md`.
- Filed item notes carry `findings.DOCTOR_TAG` -> on done, `findings.receipt_problem` only accepts a really registered `gf-…`. Case records: `doctor list|show|ledger`.
