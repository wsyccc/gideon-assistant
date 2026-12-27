+++
id = "docs.sync-required"
title = "Behaviour changes update the design doc"
trigger = "global"
enforcement = "machine"
enforced_by = ["src/gideon/dev/commitgate.py", "tests/test_doc_flag_parity.py"]
summary = "New code files / CLI flags / registrations update the matching design doc in the same commit (AGENTS.md alone doesn't count); documented commands and flags are reconciled by tests."
+++
What counts as a design doc, the `Docs-Sync: n/a` exemption: `docs/dev/planning.md`, commit gate section.
