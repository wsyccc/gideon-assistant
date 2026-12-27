# HA "Gideon models" panel

> Cloud model choices are clicked in HA, grouped by level: name → engine order → a model + effort dropdown per vendor → which features use it.
> Code `services/ha_model_panel/`; read / write API `model-panel-api.md`, settings `model-panel.md`; locked by `tests/test_ha_model_panel.py`.

## Where and what

HA sidebar 「Gideon 模型」 (`/gideon-models`), administrators only (currently only Alex). Top to bottom:

1. Reload, refresh the model list, list update time, undo the last change.
2. One card per level: order (↑ ↓ ✕, add, restore default), model / effort dropdown per vendor (models have no "restore default", use undo), features using it.
   Levels sharing a model set say so; "cloud takeover" follows "daily", read only. agy's effort is in the model name, so no effort dropdown.
3. Each feature's current full order, folded by purpose; clicking a feature jumps to its level. Orders written in code are marked "exception" and can't be changed here.
4. Account quota and on/off: one card per account (on/off, "X% used" + reset time + "read N minutes ago" per window, models in use for that vendor; balance for paid API slots).
   Same data as the studio card (exporter `/status` `quota`, criteria in the exporter README); accounts without a 5-hour window say so.
   Models are set per family (per-account is a follow-up); on/off is changed in the pool, read only here.

Single column on phones, multi-column on desktop, no horizontal scroll. While open it reloads every 60s (not while a dropdown is being used).

## Data and permissions

- Integration `custom_components/gideon_models`: two **admin only** websocket commands `gideon_models/view`, `gideon_models/change`.
  A change's `user_id` comes from the HA login connection (whatever the page sends is dropped); the API checks again that it is Alex.
  ⛔ Don't switch to `rest:` + `rest_command`: any logged-in user could call the service with a forged `user_id`, i.e. impersonate Alex.
- The page model is all in `core.py` (testable); `panel.js` only draws and returns each control's `{op, data}` unchanged. Dropdown options come only from the API's current list.
- Models and order = API `GET /models`; quota = usage exporter `/status` `quota`, on/off / limits / balance = `model_accounts` / `pool_accounts` (⛔ no extra sensors).
- Unreadable (unreachable or API says `live: false`) shows only the reason, no values. After every change, reload and show the read-back;
  rejections show the backend's words; unclear results are reported as such, ⛔ never resent.
- Changes are sent one at a time within HA: current order / effort is re-read and checked before sending; of two pages clicking at once, the second is refused.
  Known limits: a command-line change of the same item between check and send is still overwritten (the API needs compare-and-set);
  the API is plain HTTP.
- When all engines set on a level are disabled (page shows a temporary default order), only "restore order default" is offered, not move / remove, so the setting isn't overwritten.
- "New": HA records when each model was first seen (`.storage/gideon_models_seen`); the first install is the baseline, later ones are marked for 14 days.

## Install and remove

Prerequisite: server lets HA reach the API port (`model-panel-api.md`); the exporter picks up code with main. From the dev machine, hop through server to HA
(friday has no HA key). A gideon-ha session's write steps are blocked by the coordination gate as a server change; hand them to
`bin/gideon-dev ask gideon-ubuntu` or run from the main session.

```bash
tar -C services -cf - ha_model_panel/custom_components ha_model_panel/install.py ai_usage_exporter/ha_usage_cards.py \
 | ssh server-remote "ssh hassio@10.0.1.252 'rm -rf gideon_stage && mkdir gideon_stage && tar -xf - -C gideon_stage && cp gideon_stage/ai_usage_exporter/ha_usage_cards.py gideon_stage/ha_model_panel/'"
ssh server-remote 'ssh hassio@10.0.1.252 "cd gideon_stage/ha_model_panel && sudo python3 -B install.py files"'
ssh server-remote 'cat ~/.config/gideon/model-panel.token | ssh hassio@10.0.1.252 "cd gideon_stage/ha_model_panel && sudo python3 -B install.py secret"'
```

The install script refuses a symlinked component directory; new files are written as temporaries then swapped in (a failed write leaves the live one); killed halfway → rerun `files`.

Then `ha core check` → restart core (new integrations load only on restart; about 3 minutes without automations), and note it in `/config/AGENT_NOTES.md`.
Changing `panel.js` / `.py` also needs a restart. Remove: delete the `gideon_models:` section of `configuration.yaml` and `custom_components/gideon_models`, restart.
After rotating the key (`bin/gideon-model-api token --rotate`), rerun the `secret` line and restart.

## Off-the-shelf evaluation

- Candidates: ① native `rest` sensors + `rest_command` + template select; ② HACS cards (mushroom-select, auto-entities, flex-table);
  ③ a tiny custom integration + panel (this).
- Maintenance: ①② need an entity per level × vendor × model/effort, YAML changes for each new level, no reorder control. ③ about 500 lines
  using only public HA APIs (websocket_api, panel_custom); check after HA major upgrades.
- License: ①③ no new dependency; ② mostly MIT.
- Security: ① has the impersonation hole above; ② same; ③ admin only, user id from the login connection, key only in `secrets.yaml`.
- Decision: own — ①② can't do dynamic dropdowns / reordering and can't close the impersonation hole.

## Source of truth and periodic checks

Settings = NAS `model_order` / `model_tier` (via the API), features = `agent_uses.toml`, quota / on-off = the account pool. The panel stores no settings.

## Deriving facts that change

Models, features, levels and order are read on every open; new ones need no HA code change. "New" = first seen + 14 days.

## Agent fallback

Not needed: deterministic read, write, draw. Unreadable / unclear results are said as such; check with `models panel` on the command line.

## Change / failure handling

Add controls after per-feature order and per-account models exist. server address change: edit
`configuration.yaml`. If an HA upgrade breaks the panel, removing the integration affects nothing else; `bin/gideon-dev models …` still works.

No LangGraph: a click = one request + read-back, no branching, resume or waiting for a decision.
