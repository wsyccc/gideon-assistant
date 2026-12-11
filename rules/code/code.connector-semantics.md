+++
id = "code.connector-semantics"
title = "Connector failures must distinguish \"not done\" from \"don't know whether it was done\""
trigger = "path"
paths = ["src/gideon/connectors/**"]
enforcement = "machine"
enforced_by = ["src/gideon/connectors/_remote.py", "tests/test_review_fixes.py"]
summary = "Any exception before the side effect becomes BeforeEffectError; transport failure of a side-effecting remote call is unknown; a failed read capability is failed."
+++
- Write capabilities: preparation steps (lookup, parsing, editing ICS) are wrapped in `_prepare`; never swallow exceptions after the real PUT.
- One unreadable part must not fail the rest (see `_try` in overview.py).
