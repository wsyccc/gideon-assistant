+++
id = "dev-harness-cut"
title = "Switch for working without the neighbouring dev-harness system"
summary = "One place decides whether dev-harness still counts as running (date, switch, marker file); software-scan handoff and the entries that used to call it ask here before doing so."
expert = "gideon-dev"
paths = ["src/gideon/devharnesscut.py"]
design = ["docs/design/swscan-dormant.md"]
tests = ["tests/test_dev_harness_cut.py"]
+++
- `retired` = the date in `config/swscan.toml` `[handoff] retire_after` has passed, or the simulation switch is on; a malformed date never counts as retired.
- `real=True` ignores the simulation switch: every path that really upgrades something must use it, so a test run never releases a real upgrade.
- Child processes get an environment without pool keys that point into the dev-harness directory.
