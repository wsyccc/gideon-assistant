+++
id = "testing.tests-required"
title = "Every feature and code change comes with tests"
trigger = "global"
enforcement = "machine"
enforced_by = ["githooks/commit-msg", "src/gideon/dev/commitgate.py", "tests/test_registry_coverage.py"]
summary = "Code commits need tests (commit-msg gate); every capability / connector / remote script / job / dev tool is covered (repo-wide lock)."
+++
What to test at least, red test first, mutate: REVIEW_GUIDE definition of done; the `Tests: n/a` exemption: `docs/dev/planning.md`.
