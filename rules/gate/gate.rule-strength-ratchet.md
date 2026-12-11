+++
id = "gate.rule-strength-ratchet"
title = "Rule strength may only go up, never quietly down"
trigger = "path"
paths = ["rules/**", "src/gideon/dev/rulestrength.py"]
enforcement = "machine"
enforced_by = ["src/gideon/dev/rulestrength.py", "src/gideon/dev/ratchet.py", "tests/test_rulestrength.py",
              "tests/test_ratchet.py"]
summary = "If the changes being pushed delete a rule, downgrade a rule's enforcement from machine to judgment, or drop files from enforced_by -> blocked; an owner-approved downgrade needs `Rule-Downgrade: <reason>` in the commit message."
+++
Mirrors a rule-strength ratchet (part of gate self-hardening). This leg only looks at the structured frontmatter of
`rules/**/*.md` (deleted rules / downgraded enforcement / fewer enforced_by files); it can't see finer behavioural weakening
inside a check -- that is covered by `gate.fixture-required` + `gate.enforced-must-run`: deleting a deliberate-violation fixture,
or the fixture test being skipped, shows up at those two gates. Criteria and trailer format: module docstring of
`src/gideon/dev/rulestrength.py`.
