+++
id = "connector-ha"
title = "HA / push connector"
summary = "HA entity state, presence, and pushes to Alex's phone (self-hosted Bark); handler skeleton in the connector-base card."
expert = "gideon-ha"
paths = ["src/gideon/connectors/ha.py", "src/gideon/connectors/notify.py", "src/gideon/node/ha_api.py", "src/gideon/node/bark_push.py"]
design = ["docs/design/deployment-hosts.md", "docs/design/notify-dedup.md", "docs/design/notify-dedup-review-log.md", "docs/generated/capabilities.md", "docs/design/writeretry.md"]
tests = ["tests/test_connectors.py"]
+++
- `ha.py` / `node/ha_api.py`: runs `node/ha_api.py` over SSH to call the HA REST API (the token is read only on the HA host).
- `config_entry_domains` / op `config_entries`: `GET /api/config/config_entries/entry` takes only domain names, used only by the expert
  capability-catalog collector to tell whether an integration is configured in HA (see the `catalog` card); ⛔ not a capability.
- `find_entities` / op `find`: fuzzy search by keywords (space-split, all must match entity_id or name) + domain + device_class, returning entities and state, max 50; use it when the model doesn't know the id, ⛔ never guess. `indoor_temperatures` takes only `climate.*` current_temperature (the ~50 temperature sensors are almost all device / CPU / disk / car / outdoor temps, not room temperature); used by the `indoor_temperature` section of `home.overview`.
- `notify.py` / `node/bark_push.py`: pushes **have no read-back** -- 200 = accepted by APNs, the strongest available confirmation, not "the family saw it".
- `owner_push`: two hard gates shared by all callers -- 24h dedupe of identical title+body (checks receipts in `ctx.store`, not a
  local json, so deleting a state file doesn't bypass it), and dev sessions (`GIDEON_DISPATCH_SESSION`) default to dry-run with at most
  1 real push per session; see `docs/design/notify-dedup.md`.
- Protocol / handler signature / node script constraints: `connector-base` card.
- The Bark key is read only from the local cache of the secret table `bark.env`; no fallback.
- `owner_push` is a thin entry; the flow is in `notifyflow.py`.
- No config = failed.
