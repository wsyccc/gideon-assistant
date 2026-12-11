+++
id = "safety.never-no-verify"
title = "Never skip git hooks"
trigger = "global"
enforcement = "machine"
enforced_by = ["src/gideon/dev/hooks.py", "src/gideon/dev/shellgate.py", "tests/test_dev_tools.py", "tests/test_shellgate.py"]
summary = "No --no-verify / commit -n / force-push to main; fix a red hook's error, or stop and report to Alex."
+++
The owner's hard rule, no exceptions: slow -> wait, flaky -> fix. All CLIs are intercepted by `bin/gideon-dev hook`; disabling hooks otherwise (`HUSKY=0`, `SKIP_*=1`, `core.hooksPath`) is blocked too (`docs/design/shell-gate.md`).
