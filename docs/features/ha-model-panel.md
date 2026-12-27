+++
id = "ha-model-panel"
title = "HA \"Gideon models\" panel"
summary = "HA sidebar panel (admins only): view / change engine order and each vendor's model and effort per level; feature order list; account quota and on/off."
expert = "gideon-ha"
paths = ["services/ha_model_panel/**"]
design = ["docs/design/ha-model-panel.md"]
tests = ["tests/test_ha_model_panel.py"]
+++
- A change's `user_id` comes only from the HA login connection; ⛔ don't replace with `rest_command` / script (any user could call it and forge it).
- Criteria in `core.py`, `panel.js` only draws and forwards; ⛔ no hard-coded model names.
- Unreadable / `live: false` shows no model values; re-read after a change, ⛔ never show the new value first; unclear results aren't resent.
- Install / change needs an HA core restart; steps and backup in the doc.
