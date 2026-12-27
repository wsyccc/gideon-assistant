+++
id = "runtime"
title = "Python runtime and new-machine setup"
summary = "bin/gideon-python is the only interpreter entry point (in-repo .venv, version pinned in .python-version); bin/gideon-venv builds the venv; bin/bootstrap sets up a machine."
expert = "gideon-dev"
paths = ["bin/gideon-python", "bin/gideon-venv", "bin/bootstrap"]
design = ["docs/dev/runtime.md"]
tests = ["tests/test_runtime.py"]
+++
- ⛔ Never falls back to python3 on PATH; unresolvable or wrong version exits 3 with a fix.
- bootstrap installs the git hooks (without them pre-push is dead). pyenv too old to know a new version: knowledge card pyenv-definitions-outdated.
- `gideon-venv` decides whether dependencies are complete by the content hash of requirements-dev/runtime (stored in `.venv/.deps-hash`); check verifies required packages such as pytest / psutil / local_llm (`model_accounts` is no longer a dependency: Gideon uses the pool only over MCP); ensure doesn't rebuild when the version is right, only reinstalls.
