+++
id = "expert-ask"
title = "Elsa asks an expert (read-only)"
summary = "Questions beyond Elsa's own tools go to a registered domain expert, read-only: the expert picks read capabilities → code collects evidence via the executor → the expert answers; expert-name aliases are normalised."
expert = "gideon-dev"
paths = ["src/gideon/gateway/expertask.py"]
design = ["docs/design/expert-ask.md"]
tests = ["tests/test_expertask.py"]
+++
- Only for people with can_invoke; experts limited to mode=specialist (gideon-dev / gideon rejected); an answer claiming a write is judged failed.
- The expert session has no executor access; code collects evidence via `bot.run_read`; writes still go through ConfirmGate.
- Expert-name aliases via `Registry.resolve_expert` (shared with backlog.add).
