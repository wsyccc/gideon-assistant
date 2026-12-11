+++
id = "design-eval"
title = "Build-vs-buy evaluation gate"
summary = "commit-msg: new docs/design/*.md, newly registered services and new connectors need a build-vs-buy section in the design (one of three conclusions, with reasons) plus the four expert-principles sections; old docs are not retrofitted."
expert = "gideon-dev"
paths = ["src/gideon/dev/designeval.py"]
design = ["docs/design/gate-hardening.md"]
tests = ["tests/test_designeval.py"]
+++
- Wiring: `commitgate.design_eval_problems`; rule `workflow.reuse-before-build` (machine).
- Escape hatch `Design-Eval: n/a — <reason>` (>= 6 chars, logged as a waiver) for pure gate / tooling designs with no technology choice.
- Criteria and triggers: module docstring of `designeval.py`.
