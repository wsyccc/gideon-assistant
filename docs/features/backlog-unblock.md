+++
id = "backlog-unblock"
title = "Stuck backlog items unblock themselves"
summary = "bin/gideon-dev backlog unblock (daily on server): dependency done after the block → reopen to queue, dropped → push Alex once; awaiting live proof checks receipts / read-back by 〔判据〕 (criterion), met → auto done (done gates) or push can-close; undecidable 7 days → one reminder."
expert = "gideon-dev"
paths = ["src/gideon/dev/unblock.py", "tests/test_unblock.py"]
design = ["docs/design/backlog-unblock.md"]
tests = ["tests/test_unblock.py"]
+++
- Criterion syntax: `backlog block|note <id> --until 'cap=<capability> [actor=…] [principal=feishu]'` or `run="<read-only capability> k=v" expect=<substring>`; validated by code, normalised to `〔判据 …〕` after the reason / note.
- Only the latest block and notes after it count; markers `〔已提醒〕〔已通知〕〔已推可关〕` (reminded / notified / can-close pushed) prevent repushes; push request_id is per "item + action + block time", a new `~n` only on failed.
- Auto done and `backlog done` share `unblock.done_gates` (finding receipt → commit in main → graph receipt); if a gate refuses, push "met, can close".
- Only three kinds of block (dependency / awaiting live proof / with a criterion); others such as 「主会话:…」 (main session) are untouched.
