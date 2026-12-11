+++
id = "code.node-scripts"
title = "Remote node scripts: standard library, Python 3.8 compatible, registered actions only"
trigger = "path"
paths = ["src/gideon/node/**"]
enforcement = "judgment"
summary = "node/ scripts run over SSH on the target's own python3 (Synology 3.8, Rusty 3.9): standard library only, no 3.9+ syntax, allowlisted inputs, no secrets in output, the last line prints JSON."
+++
- The header states which machine it runs on, what it reads, and ⛔ what it never does.
- Inputs (base64 JSON) are validated before acting; no arbitrary commands / URLs / paths.
- Failures also print one `{"error": ...}` line; the caller (`connectors/_remote.py`) uses it to decide failed / unknown.
