+++
id = "docs.layers"
title = "Layered docs; the entry is readable in one go"
trigger = "global"
enforcement = "machine"
enforced_by = ["tests/test_doc_layers.py"]
summary = "AGENTS.md navigates, REVIEW_GUIDE.md holds iron rules and DoD, one rule per file; details in docs/; sizes locked by tests: move down, never raise limits."
+++
Dev handbook in `docs/dev/`, feature design docs (details, incidents, measurements) in `docs/design/`. Limits in `tests/test_doc_layers.py`; when over, move detail one layer down verbatim and leave a pointer; ⛔ no raised limits or exemptions.
