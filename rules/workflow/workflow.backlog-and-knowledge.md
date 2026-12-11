+++
id = "workflow.backlog-and-knowledge"
title = "Backlog and lessons live in Gideon, separate from work"
trigger = "global"
enforcement = "machine"
enforced_by = ["src/gideon/dev/backlog.py", "src/gideon/dev/knowledge.py", "tests/test_planning_tools.py", "tests/test_backlog_db.py"]
summary = "Work via bin/gideon-dev backlog (source of truth: gideon DB on the Synology; planning/backlog/ is a cache); verified lessons as knowledge/ cards; ⛔ never the dev harness's backlog / cards / DB."
+++
- Start: `backlog list`, `knowledge recall <keywords>`. Finish: `done --evidence`; new pitfalls as cards (update similar ones).
