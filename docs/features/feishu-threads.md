+++
id = "feishu-threads"
title = "Read recent bot conversations (feishu.recent_threads)"
summary = "Read-only capability: read recent Lark threads and replies by bot / time window / keyword, Alex only, used to diagnose Elsa answering off-topic or losing context."
expert = "gideon-dev"
paths = ["src/gideon/connectors/feishu_threads.py"]
design = ["docs/design/feishu-threads.md"]
tests = ["tests/test_feishu_threads.py"]
+++
- Data source is the Lark API (chat ids resolved from seen.json plus the chat list); nothing is sent out or written to disk.
- ⛔ The connector itself checks actor==alex; red check: remove that check → test_owner_only_and_bad_params fails.
