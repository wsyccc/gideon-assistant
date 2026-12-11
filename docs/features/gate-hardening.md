+++
id = "gate-hardening"
title = "Gate self-hardening kit"
summary = "Exemption ratchet / rule-strength ratchet / deliberate-violation fixture list / enforced_by must actually run: four kinds of decay blocked at pre-push."
expert = "gideon-dev"
paths = ["src/gideon/dev/ratchet.py", "src/gideon/dev/exemptions.py", "src/gideon/dev/rulestrength.py",
        "src/gideon/dev/fixtures.py", "src/gideon/dev/enforcedrun.py", "src/gideon/dev/gatecheck.py",
        "rules/gate/**", "docs/features/rule-fixtures-missing.txt"]
design = ["docs/design/gate-hardening.md"]
tests = ["tests/test_ratchet.py", "tests/test_exemptions.py", "tests/test_rulestrength.py",
        "tests/test_fixtures.py", "tests/test_enforcedrun.py", "tests/test_gatecheck.py",
        "tests/test_pushgate.py"]
+++
- Details of the four legs, trailer conventions and current snapshot: `docs/design/gate-hardening.md`. Legs 1-3 are wired into `gatecheck.py`
  (before taking the lock); leg 4 (`enforcedrun.py`) runs after the full suite is green.
- Manual check: `bin/gideon-dev gate check` (legs 1-3 only).
- Missing-fixture list `docs/features/rule-fixtures-missing.txt`: may only shrink, locked by `tests/test_fixtures.py`.
