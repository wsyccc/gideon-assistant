+++
id = "code.config-registry"
title = "Registry changes (config/*.toml) follow the lifecycle and regenerate"
trigger = "path"
paths = ["config/**"]
enforcement = "machine"
enforced_by = ["src/gideon/config.py", "tests/test_dev_tools.py"]
summary = "Capabilities go proposed->disabled->enabled; enabled needs verified evidence and runs_on; run bin/gideon-dev gen afterwards (the Claude hook runs it automatically)."
+++
- Expert names are only gideon or gideon-*; machine ids only those registered in machines.toml.
- Generated files (.claude/agents/, docs/generated/, rules/INDEX.md) ⛔ are never hand-edited.
