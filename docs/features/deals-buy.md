+++
id = "deals-buy"
title = "Deals · I want X -> cheapest path actionable now + scheduled tracking"
summary = "gideon-deals: deals.search recognises \"buying X soon\" and asks for missing conditions; a background job queries every source, the model (local first) only proposes stacking plans citing [n], code verifies sources and computes the final price before the DM; deals.track / untrack / tracks subscriptions push only when cheaper or a new tactic appears."
expert = "gideon-deals"
paths = ["src/gideon/deals/buy*.py", "src/gideon/connectors/deals_buy.py", "services/deals_kb/buy.py", "config/deals_buy.toml"]
design = ["docs/design/deals-buy.md", "docs/design/deals-buy-plan.md", "docs/design/deals-buy-track.md"]
tests = ["tests/test_deals_buy.py", "tests/test_deals_buyplan.py", "tests/test_deals_buytrack.py"]
+++
- `buy.wanted` / `parse` / `missing`: country always asked, spec asked for spec'd products, budget / channel asked once; `followup` merges conditions given in the thread; `canonical` gives the exit gate the full query.
- deals.search branch order: slang -> portal comparison -> buy -> method KB -> offer KB; `buy.start` only for questions the owner asks directly, 6-hour dedup per key.
- Background `services/deals_kb/buy.py`: source table + comparison + Best Buy prices + registry; `buyplan.check` verifies number sources and combinations, `compute` prices;
  monthly-payment / refurbished prices are never treated as new-device list prices; layers needing confirmation (card offers / sign-ups) only go into "extra savings".
- Exit: `buyplan.problem` (before push) and `gate` (Elsa, qtype = buy; tracking intents checked against receipts).
- Tracking `buytrack`: edit under lock, read back after write; first run always pushes, then by threshold / new tactic; pending recorded before push, a push that wasn't recorded is never re-pushed.
- Write-back: only web material used as a stacking tactic goes into deals_raw (buy-web).
