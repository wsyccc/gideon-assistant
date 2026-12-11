+++
id = "usage-cards"
title = "Runtime capability usage cards (bot-facing, force-injected by code before use)"
summary = "One usage card per enabled capability (docs/usage/<expert>.md, 7 fixed fields, length caps); the catalog lists every capability + its Summary; cards + linked knowledge are injected when preselected / before first call; escalation tiers carry cards; missing card = red test."
expert = "gideon-dev"
paths = ["src/gideon/usagecards.py", "docs/usage/**"]
design = ["docs/design/usage-cards.md"]
tests = ["tests/test_usage_cards.py"]
+++
- Checks / numbers only in `usagecards.py` (`FIELDS` / `CARD_MAX` / `ONELINE_MAX`); rule `capability.usage-card`; verify with `bin/gideon-dev usage check` (also checks related knowledge cards in the DB).
- Runtime wiring: catalog `capcatalog.index_lines`; `agent.handle` up-front `UC.block(preselected)` + the `run_tc` read-card-first gate (writes return `read_card_first` and don't run, reads get the card attached);
  `deepanswer.caps_text` / `sysagent.caps_text` carry all cards; Elsa knowledge search `readtools.know_tools`.
- New capability: write the card, then enable; after card changes run `bin/gideon-dev gen` (the generated catalog includes Summaries; drift is caught by `test_generated_catalog_matches_config_no_drift`).
