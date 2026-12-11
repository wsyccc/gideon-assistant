+++
id = "tesla-telemetry"
title = "Self-hosted Tesla telemetry push (fleet-telemetry → MQTT → HA)"
summary = "The server runs Tesla's official open-source fleet-telemetry container for vehicle pushes, forwarded via MQTT into HA; Gideon only reads tesla.status (HA cache, ⛔ no wake-up / command path)."
expert = "gideon-ha"
paths = ["src/gideon/connectors/tesla.py", "services/tesla_fleet_telemetry/**"]
design = ["docs/design/tesla-telemetry.md", "docs/design/tesla-telemetry-ops.md", "docs/design/tesla-location-scope.md", "docs/design/tesla-telemetry-state.md", "docs/design/tesla-telemetry-tpms.md"]
tests = ["tests/test_connectors.py"]
+++
- Architecture / signals / cost / public-exposure review / certificates and `fleet_telemetry_config` push: see the design docs.
- `tesla.py` reuses `ha.py`'s `call()` with only the read-only `state`/`states` ops of `node/ha_api.py`, which has no branch able to
  issue an HA service call. ⛔ That, not discipline in `tesla.py`, guarantees "never wakes the car, never sends commands".
- The fleet-telemetry container is not part of the executor: an independent passive receiver; `services/tesla_fleet_telemetry/` holds
  deploy scripts + config templates only. Secrets (mTLS key, Partner Token) stay out of the repo; runtime dir is `~/services/` on the server.
- `tesla-fleet-telemetry` in `config/services.toml` is `kind = "manual"`: `deploy apply` leaves it alone until account / certs / DNS exist.
- Runtime pieces (`tesla_token.py` token refresh, `ft_config.py` config read / push via the local signing proxy, `ops.py`
  `sync-certs`/`diff`) run from server crons `tesla-token-refresh` / `tesla-cert-sync`; compose and `config.base.json` follow the
  repo, `ops.py diff` reconciles against 1.4.
- The scripts run from cron without PYTHONPATH and add the repo `src` to `sys.path` themselves (`test_scripts_import_gideon_without_pythonpath`).
