+++
id = "claude-checks"
title = "Global Claude generic checks on the four machines"
summary = "The generic hooks on ~/.claude and ~/.claude_all of friday / rusty / server / mac (no disabling gates, killing by name, exit codes swallowed by pipes, orphan background jobs, headless wrap-up…) are maintained, installed and watched by this repo; missing or broken ones are reported."
expert = "gideon-dev"
paths = ["src/gideon/node/claude_checks/**", "src/gideon/node/claude_checks_install.py", "src/gideon/hostguard/claudechecks.py", "services/claude_checks/**", "config/claude_checks.toml", "tests/test_claude_checks.py", "tests/test_ha_notes_gate.py"]
design = ["docs/design/claude-checks.md", "docs/design/claude-checks-ha.md"]
tests = ["tests/test_claude_checks.py", "tests/test_ha_notes_gate.py"]
+++
- Changing criteria: edit `lib/` or `checks.py` and add violation samples in the same commit (bad / ok in `registry.py` + tests); after push the watcher rolls it to the four machines within an hour.
- ⛔ Rules may only get stricter; ask Alex before loosening / removing a check. Standard library only, Python 3.8 syntax (runs on each machine's system python3).
- ⛔ Installing the new before removing the old must happen in **the same write**, leaving no gap without checks.
- Samples are only fed to the check scripts for judgement, ⛔ never executed.
