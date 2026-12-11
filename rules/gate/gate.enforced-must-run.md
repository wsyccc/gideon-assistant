+++
id = "gate.enforced-must-run"
title = "The enforced_by tests of machine rules really ran this time, not skipped"
trigger = "path"
paths = ["src/gideon/dev/enforcedrun.py"]
enforcement = "machine"
enforced_by = ["src/gideon/dev/enforcedrun.py", "src/gideon/dev/pushgate.py", "tests/test_enforcedrun.py",
              "tests/test_pushgate.py"]
summary = "After the full suite finishes (even with rc=0), check that each enforcement=machine rule's enforced_by test file had at least one test actually pass (not skipped, not missed by collection) -- pytest skips don't turn a run red, so rc alone can't show that nobody really verified the rule this time."
+++
Mirrors the verify-ran idea of a CI enforced-checks script (part of gate self-hardening). Reads the `<testcase>` nodes of
`--junitxml`; a `<skipped>` child means that test didn't pass; `enforced_by` entries pointing at code files
(not test files) are not checked for having run. Details in the module docstring of `src/gideon/dev/enforcedrun.py`.
