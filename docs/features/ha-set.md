+++
id = "ha-set"
title = "HVAC setpoint / living-room curtain (ha.climate_set / ha.cover_set)"
summary = "Two write capabilities used by in-car Grok through the public MCP endpoint: entities and services hard-coded in the HA-side node script, ranges locked, read back after writing."
expert = "gideon-ha"
paths = ["src/gideon/connectors/haset.py", "src/gideon/node/ha_set.py"]
design = ["docs/design/public-mcp.md"]
tests = ["tests/test_haset.py"]
+++
- Only touches `climate.nest` (integer 18–26 °C; in heat_cool mode sets low / high at target ±1.5, in heat / cool sets temperature; refuses when the HVAC is off, ⛔ never turns it on / changes mode) and `cover.living_room_curtain` (open / close); services are fixed: climate.set_temperature / cover.open_cover / close_cover.
- Readback: poll for ≤20 s after the call; ok only when the setpoint matches / the curtain reaches opening·open / closing·closed. HA rejection = failure before side effect; timeout / disconnect = unknown, no retry.
- Dev sessions default to dry-run; only `real=true` moves devices (≤4 per session). The public MCP tool parameters have no `real`.
