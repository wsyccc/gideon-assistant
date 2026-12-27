+++
id = "safety.never-no-verify"
title = "Never skip git hooks"
trigger = "global"
enforcement = "machine"
enforced_by = ["src/gideon/dev/hooks.py", "src/gideon/dev/shellgate.py", "tests/test_dev_tools.py", "tests/test_shellgate.py"]
summary = "No --no-verify / commit -n / force-push to main; fix a red hook's error, or stop and report to Alex."
+++
The owner's hard rule, no exceptions. pre-push runs the full suite: slow -> wait, flaky -> fix until green.
How the three CLIs are intercepted, and that other ways to disable hooks (`HUSKY=0`, changing hooksPath…) are blocked too: `docs/design/shell-gate.md`.
