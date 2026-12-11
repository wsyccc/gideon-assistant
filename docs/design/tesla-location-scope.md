# Tesla location scope (vehicle_location) and navigation destination

> Continued from `docs/design/tesla-telemetry-ops.md` §7. Design decision: add only vehicle_location; ⛔ never vehicle_cmds (no vehicle commands).

- **Re-authorize with the new scope**: `tesla_token.py authorize-url` prints the authorization link. The scope source of truth is
  the script's `SCOPES` (openid / offline_access / vehicle_device_data / vehicle_location); ⛔ control scopes such as `vehicle_cmds`
  are in `FORBIDDEN_SCOPES` and generating the link is refused if one slips in. `prompt_missing_scopes=true` lets an already-authorized
  user tick the new scope. Prerequisite: Vehicle Location is enabled under API & Scopes of the developer.tesla.com app. After the owner
  consents, pass the callback URL from the address bar straight to `tesla_token.py exchange '<URL>'`, then read back with
  `tesla_token.py scopes` (prints scp only).
- **Location fields**: `LOCATION_FIELDS` in `ft_config.py` (DestinationName / DestinationLocation, 60s) are pushed with `post` only
  when the token's scp includes vehicle_location; otherwise they are skipped with a notice (Tesla rejects them without the scope).
  HA side: `sensor.tesla_destination` (destination name), `sensor.tesla_destination_location` (state "lat,lon" + latitude/longitude attributes).
- Acceptance: `tesla_token.py scopes` reads back vehicle_location; while navigating, HA `sensor.tesla_destination` shows the destination.

## Existing options evaluated
- Candidates: the official HA `tesla_fleet` integration (polling, another OAuth flow, may wake the car) / TeslaMate (polls the owner API, self-hosted Postgres+Grafana, MIT) / keep the already-running official open-source fleet-telemetry (Apache-2.0, maintained by Tesla, car pushes).
- License: fleet-telemetry Apache-2.0, TeslaMate MIT, HA integration Apache-2.0 — all usable; maintenance: all active.
- Security: all three need vehicle_location for the destination; only fleet-telemetry needs no control scope and never wakes the car.
Decision: use the running official fleet-telemetry as is — just add the scope and two fields; no new component, no waking the car.

## Source of truth and periodic checks
- Scope source of truth = the access_token's `scp` (`tesla_token.py scopes`); field source = `FIELDS` + `LOCATION_FIELDS` in `ft_config.py`; read the live config back with `ft_config.py get`. The token-refresh cron runs every 6h and does not change scopes.

## Deriving facts that change
- Destination name / coordinates are pushed only while navigating; otherwise the entity keeps the last value or unknown. To tell whether the car is navigating, check whether `MinutesToArrival` has a value, not the destination entity.

## Agent fallback
- No model: authorization, token exchange, config push and entity generation are deterministic. The owner's consent click cannot be automated; block and wait for it.

## What may change / what to do on errors
- Tesla renames a scope or field: `fleet_telemetry_errors` (`ft_config.py errors`) reports it; update `LOCATION_FIELDS` accordingly.
- The owner later revokes access in the Tesla app: refresh fails → run `authorize-url` again. Without the scope `post` skips location fields automatically, so the whole config is not rejected.
