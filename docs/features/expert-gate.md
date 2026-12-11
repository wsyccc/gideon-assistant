+++
id = "expert-gate"
title = "Expert required-reading hard gate"
summary = "An expert session (mode=specialist) running bin/gideon run / ssh to managed hosts is blocked until it has read its own index pack (.claude/agents/<id>.md) and the usage docs (feature cards) of the capabilities it will use."
expert = "gideon-dev"
paths = ["src/gideon/dev/expertgate.py"]
design = ["docs/design/expert-gate.md"]
tests = ["tests/test_expertgate.py"]
+++
- Command-shape recognition reuses `domaingate.statements`/`capability_id`/`ssh_target`/`MACHINE_EXPERT` instead of re-parsing the shell.
- "Read" = `rules.Receipts` (the same receipt file as the pre-code rules / feature cards); Claude reading the index pack /
  feature card with the Read tool counts (for agy, `.agents/agents/<id>.md` is equivalent to the index pack); Codex / Qwen / manual checks use `bin/gideon-dev expert context --expert <id> [--capability <cap>]`.
- Index pack / usage doc missing on disk (never generated / no card coverage) -> "nothing to read", allowed; not a gate failure.
- Capability implementations are located by Python package and file-type precedence, sharing the locator with `gen` and the registry ownership checks.
- Size caps are hard-coded (`INDEX_MAX_BYTES`/`KNOWLEDGE_CARD_MAX_BYTES`/`CAPABILITY_DOC_MAX_BYTES`/
  `COMBINED_MAX_BYTES`), may only be split down, never raised; `bin/gideon-dev expert check` checks the 7 `mode=specialist`
  experts.
- Wired into `hooks.bash_violation` (after domaingate, shared by the three CLIs); the block message prefix is `Gideon 专家必读闸:`
  (`denyledger.GATES` recognizes it as the separate `expert-reading` gate).
- Specialist status is checked via `load_experts` first; the full registry is read only for run / ssh segments, and unreadable means block (`docs/design/hook-gate-errors.md`).
