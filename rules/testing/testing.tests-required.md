+++
id = "testing.tests-required"
title = "Every feature and code change comes with tests"
trigger = "global"
enforcement = "machine"
enforced_by = ["githooks/commit-msg", "src/gideon/dev/commitgate.py", "tests/test_registry_coverage.py"]
summary = "Code commits need tests (commit-msg gate); every capability / connector / remote script / job / dev tool is covered (repo-wide lock)."
+++
- Cover normal, missing params, remote failure, and for writes replay + read-back mismatch; bugs red-first; `bin/gideon-dev mutate` for key defences.
- Exemption only when truly unneeded: `Tests: n/a — <reason>` (logged). Details: `docs/dev/planning.md`.
