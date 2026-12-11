+++
id = "codex-hook-trust"
title = "Codex hook trust status detection"
summary = "Asks the codex app-server's hooks/list for currentHash / trustStatus instead of recomputing hashes; when hooks are untrusted, codex exec silently skips them (no error, no block)."
expert = "gideon-dev"
paths = ["src/gideon/dev/codexhooks.py"]
design = ["docs/design/agent-gate-parity.md", "docs/design/codex-hook-trust-mechanism.md",
          "docs/design/codex-hook-trust-evidence.md"]
tests = ["tests/test_codexhooks.py"]
+++
- `bin/gideon-dev codex-hooks status|oneline [--cwd]`: thin wrapper; all logic lives in `codexhooks.py`.
- `query()` starts one `codex app-server --stdio`, sends JSON-RPC `initialize` → `initialized` → `hooks/list`, and reads back
  the hook list with `currentHash` / `trustStatus`. Any failure (codex not installed, timeout, unparsable) → `ok=False`;
  ⛔ callers must not treat that as "fine".
- `problems()` / `remedy_toml()`: for every untrusted hook (`untrusted` / `modified`, not `trusted` / `managed`), emits a
  `[hooks.state."<key>"]` snippet (with the real `currentHash`) ready to paste into `~/.codex/config.toml`.
- ⛔ This module **only detects; it never writes** `~/.codex/config.toml`. Writing a trust hash is itself blocked by Claude
  Code's own tool-call guardrail as a "security weakening" (unrelated to Gideon's gates; see the design doc for evidence),
  so the write is left to the owner or to a process outside that guardrail.
