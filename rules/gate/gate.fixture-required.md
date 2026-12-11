+++
id = "gate.fixture-required"
title = "Every machine rule needs a deliberate-violation fixture; the missing list may only shrink"
trigger = "path"
paths = ["rules/**", "src/gideon/dev/fixtures.py", "docs/features/rule-fixtures-missing.txt"]
enforcement = "machine"
enforced_by = ["src/gideon/dev/fixtures.py", "src/gideon/dev/ratchet.py", "tests/test_fixtures.py",
              "tests/test_ratchet.py"]
summary = "enforcement=machine rules either carry @pytest.mark.rule_fixture demonstrating 'deliberately violated, the check really goes red', or are listed in docs/features/rule-fixtures-missing.txt with a check_hash; that list may only shrink relative to merge-base."
+++
Mirrors the known-violation + `missing.tsv` + `check_hash` pattern (part of gate self-hardening). `check_hash` = sha256 of the
concatenated contents of the rule's `enforced_by` files -- when those files change, the hash stops matching and forces
re-verification (no permanently dormant entries). Criteria: module docstring of `src/gideon/dev/fixtures.py`.
