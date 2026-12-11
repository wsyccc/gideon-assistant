+++
id = "docs.sync-required"
title = "Behaviour changes update the design doc"
trigger = "global"
enforcement = "machine"
enforced_by = ["src/gideon/dev/commitgate.py", "tests/test_doc_flag_parity.py"]
summary = "New code files / CLI flags / registrations update the matching design doc in the same commit (AGENTS.md alone doesn't count); documented commands and flags are reconciled by tests."
+++
- Design docs: `docs/dev/`, `docs/design/`, `docs/reference/`, `services/*/README.md`; entry layer gets one pointer line.
- Exemption: `Docs-Sync: n/a — <reason>`.
