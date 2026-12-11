+++
id = "feature-cards"
title = "Feature cards and read budget"
summary = "One <= 3KB card per feature (docs/features/), whose paths cover all code; the matching card must be read before changing code; total required reading per file <= budget."
expert = "gideon-dev"
paths = ["src/gideon/dev/features.py", "docs/features/budget.toml", "docs/features/uncovered.txt"]
design = ["docs/dev/features.md"]
tests = ["tests/test_features.py"]
+++
- All checks live in `features.py`: card format, coverage, budget; merged into the write gate via `rules.required_for` and into the commit gate via `commitgate.py`.
- Open backlog items attached to matching cards (the `cards` field in `backlog.py`) also join the required list, but `over_budget` excludes them (their number changes all the time, so they don't count against the static budget).
- Budget in `budget.toml`, initially 24000 bytes; raising it requires `ceiling_reason`. Slim down first (split cards, move detail into design docs).
- The uncovered list `uncovered.txt` may only shrink; new code files either join an existing card's paths or get a new card.
- `bin/gideon-dev context --files …` builds the read pack (Qwen reads it in one go) and records receipts; `features check|which` for self-checks.
- `render_pack` appends the feature's historical pitfalls (`findings.note_for`, outside the budget).
