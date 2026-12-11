+++
id = "logship"
title = "Ship logs and records to the Synology"
summary = "gideon-dev logs ship|find|check|readme: monthly service logs and long-lived record files are rsynced to nas:~/logs/gideon/<host>/<program id>/ with checksum verification; spooled locally when the Synology is down; registry in records.toml, unregistered new state files turn tests red."
expert = "gideon-dev"
paths = ["src/gideon/dev/logship.py", "config/records.toml", "tests/test_logship.py"]
design = ["docs/design/logship.md"]
tests = ["tests/test_logship.py"]
+++
- rsync only (no `ssh nas '<sh>'`); a `--checksum` dry run with no differences is required before local stage files older than the current month are cleaned.
- Every long-lived local file is registered as record / cache; an unregistered new state path literal → test_logship red.
- Scheduled jobs logship-server / logship-mac (config/services.toml).
