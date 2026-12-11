+++
id = "workflow.unhappy-to-doctor"
title = "Alex is unhappy -> hand off to gideon-doctor"
trigger = "path"
paths = ["src/gideon/doctor/**"]
enforcement = "machine"
enforced_by = ["src/gideon/doctor/trigger.py", "src/gideon/doctor/hook.py", "tests/test_doctor.py"]
summary = "When Alex swears, says the answer is wrong, questions it, or repeats himself word for word, the bot process only files a case (hook.observe); gideon-doctor produces the fix-now answer, root cause and backlog item on a schedule. Never build a separate correction flow inside the conversation."
+++
Design decision: when the assistant senses the owner is dissatisfied, the exchange is handed to gideon-doctor automatically.

- Criteria live only in `src/gideon/doctor/trigger.py` (prefer false positives over misses; weak signals are re-checked by local Qwen). The hook is in `feishu_bot.bot._handle` and only writes to disk, never calls a model.
- The hook runs before all of the bot's code fast paths (documented at the hook site in `bot.py`): a fast path answering prematurely is exactly the class of error to be corrected.
- When a doctor-filed item is done, a finding must be registered (receipt marker `坑:gf-…`); findings are injected by feature card into later pre-write hooks and context packs.
