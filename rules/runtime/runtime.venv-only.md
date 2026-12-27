+++
id = "runtime.venv-only"
title = "Only the in-repo .venv Python 3.15"
trigger = "global"
enforcement = "machine"
enforced_by = ["bin/gideon-python", "bin/gideon-venv", "tests/test_runtime.py"]
summary = "All entry points use bin/gideon-python (in-repo .venv, pinned by .python-version); no fallback to PATH python3; new machines run bin/bootstrap."
+++
pyenv, exit 3, the node/ exception, upgrading Python: `docs/dev/runtime.md`.
