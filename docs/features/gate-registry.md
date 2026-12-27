+++
id = "gate-registry"
title = "Gate table and denial replay"
summary = "config/gates.toml is the only registry of dev-side gates (name / trigger / blocks / pass / card / check); it generates the AGENTS.md gate table and docs/generated/gates.md; an unregistered new gate turns tests red; gate replay feeds the denial ledger back to the current rules."
expert = "gideon-dev"
paths = ["src/gideon/dev/gates.py", "config/gates.toml"]
design = ["docs/design/gates.md"]
tests = ["tests/test_gates.py"]
+++
- New gate = first add a row in `config/gates.toml` (or a check on an existing gate), then `bin/gideon-dev gen`; `tests/test_gates.py` reconciles
  hook events (`hookrecovery.EVENTS`), `githooks/`, denial ledger gate ids (`denyledger.GATES`) and denial texts starting 「…闸:」 ("… gate:"); missing registration is red.
- Checks to merge / move get `plan = "<backlog id>"`; `MOVE_OUT` marks a whole gate leaving Gideon. 🔴 `red_line` gates ⛔ are never trimmed (locked by tests).
- AGENTS.md holds only the short table (name / trigger / blocks / card), bounded by the reading budget; pass and check lists are in `docs/generated/gates.md`.
- Generated files ⛔ carry no code line counts (one edit would cause drift); for line counts see `bin/gideon-dev gate list`.
- `gate replay`: a fresh session re-judges; truncated old records are judged by prefix, still blocked = still, undecidable = n/a, ⛔ never passed; state gates (background / ego / machine) = n/a.
