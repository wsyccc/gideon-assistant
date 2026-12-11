+++
id = "gate.exemption-ratchet"
title = "Gate exemptions (inline relaxations / skip markers / exemption lists) may only shrink"
trigger = "path"
paths = ["src/gideon/dev/exemptions.py"]
enforcement = "machine"
enforced_by = ["src/gideon/dev/exemptions.py", "src/gideon/dev/ratchet.py", "tests/test_exemptions.py",
              "tests/test_ratchet.py"]
summary = "If the changes being pushed add, relative to merge-base, '# noqa' / 'type:ignore' / pytest skip markers / entries in exemption lists such as docs/features/uncovered.txt -> blocked; if truly needed, add `Exemption: <reason>` to the commit message."
+++
Mirrors a shrink-only exemptions ratchet (part of gate self-hardening).
Each exemption's identity is "file + kind + the line's text" -- removing one and adding another elsewhere don't cancel out; specific text
is compared, not totals. Criteria and trailer format: module docstring of `src/gideon/dev/exemptions.py`.
