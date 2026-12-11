+++
id = "capability.usage-card"
title = "Every enabled capability needs a bot-facing runtime usage card"
trigger = "path"
paths = ["config/capabilities.toml", "docs/usage/**", "src/gideon/usagecards.py"]
enforcement = "machine"
enforced_by = ["src/gideon/usagecards.py", "tests/test_usage_cards.py"]
summary = "Before a capability goes enabled, add a usage card section to docs/usage/<expert>.md (Summary / Purpose / Asks / Params / Returns / Pitfalls / Related, <= CARD_MAX chars); a missing, oversized or malformed card, or one that skips a parameter, turns the tests red and blocks the push."
+++
Rationale: Elsa and the system bot must know every capability and exhaust the options before answering "I don't know";
the bots learn what exists from an index, and the code forces them to read a capability's card before using it.

- Cards are written for the runtime model: when to use it, how to fill params (with JSON examples), how to read the result fields, known pitfalls; describe only behaviour the code really has.
- The Summary goes into the catalog injected on every call; it must be a real description, not a restatement of the id.
- Checks and numbers live only in `src/gideon/usagecards.py`; verify with `bin/gideon-dev usage check` (also checks related knowledge cards exist). Design: `docs/design/usage-cards.md`.
