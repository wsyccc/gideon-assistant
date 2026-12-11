# Tesla fleet-telemetry

Design doc: `docs/design/tesla-telemetry.md` (pipeline, security assessment, signal list and cost estimate, certificate delivery, entity naming).

This directory is deployment scaffolding only: a compose file for the official `teslamotors/fleet-telemetry` image + server-side config templates +
pre-start checks. **Official code is unmodified**; only config is written. Secrets (mTLS private key, Fleet API Partner Token, MQTT password)
all live in the run directory `~/services/tesla-fleet-telemetry/` (on the host, ⛔ never in the repo), same convention as the `.env` of `ai_usage_exporter` /
`bark_server`.

## Run directory (Ubuntu4 `~/services/tesla-fleet-telemetry/`, created by hand; the app private key / user token stay on server)

```
~/services/tesla-fleet-telemetry/
├── config.json           # copied from config.base.json and edited (real ports / MQTT address / field list)
├── certs/
│   ├── server.crt        # public certificate for the mTLS listener (e.g. Let's Encrypt)
│   ├── server.key        # matching private key, mode 600
│   └── ...               # files for verifying the vehicle client cert chain (exact field names pending, see §6)
└── app-key.pem            # this app's own EC private key (migrated into the secret table as tesla-app-key.pem; the original was quarantined)
```

## Start / stop

```sh
bin/gideon-python services/tesla_fleet_telemetry/run.py   # checks the run directory is complete, only then docker compose up -d
docker compose -f services/tesla_fleet_telemetry/docker-compose.yml down
```

The `tesla-fleet-telemetry` entry in `config/services.toml` is `kind = "manual"`: `bin/gideon-dev deploy apply`
never starts it — until the developer account / domain / certificate / vehicle authorization in §5 of `docs/design/tesla-telemetry.md` are done,
the container would receive no real vehicle pushes anyway.

## Runtime pieces

- `tesla_token.py refresh|exchange|access`, `ft_config.py get|post|errors|tpms [VIN or last four]`: run on **server**; secrets are in server's
  `~/services/tesla-fleet-telemetry/` (overridable via `TESLA_TELEMETRY_RUNDIR`). `refresh` runs every 6 h via cron `tesla-token-refresh`.
  `tpms` reads only tire pressure from vehicle_data (408 when asleep, never wakes the car); the signing proxy's 127.0.0.1 certificate is generated per run (no more `proxy-tls/`).
- `ha_entities.py <VIN>` generates HA `tesla_mqtt.yaml` (entities + automations that trust only the latest connection, see `docs/design/tesla-telemetry-state.md`); `ha_units.py` pins tire-pressure display units to psi on HA (`--display-units` for arguments);
  steps in "Deploy" of `docs/design/tesla-telemetry-tpms.md`.
- `ops.py sync-certs|diff`: operates Ubuntu4 (1.4) over ssh. `sync-certs` runs daily via cron `tesla-cert-sync`; `diff` reconciles the repo with 1.4.
- `docker-compose.yml` / `config.base.json` / `bin/sync-certs.sh` match the 1.4 run directory byte for byte (compose runs locally in the run directory on 1.4; `run.py` is the old local start on server, no longer used).

- Bridge: `run.py gen-mosquitto` renders `mosquitto/mosquitto.conf` (600) from `mosquitto.conf.tpl` + the secret-table `tesla-mqtt.pw`. ⛔ Production already runs the bridge layout; don't redeploy before reconciling.
