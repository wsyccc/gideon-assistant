+++
id = "runtime.venv-only"
title = "Only the in-repo .venv Python 3.15"
trigger = "global"
enforcement = "machine"
enforced_by = ["bin/gideon-python", "bin/gideon-venv", "tests/test_runtime.py"]
summary = "All entry points use bin/gideon-python (in-repo .venv, pinned by .python-version); no fallback to PATH python3; new machines run bin/bootstrap."
+++
- pyenv installs the pinned version; `bin/gideon-venv ensure` builds `.venv`; cron / launchd / pre-push / bin/* call `bin/gideon-python` (wrong version exits 3 with a fix).
- Exception: `src/gideon/node/` remote scripts use the target's python3.
