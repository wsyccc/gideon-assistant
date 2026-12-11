# Tesla tire pressure back in HA

> Pages: [first](tesla-telemetry.md), [continued](tesla-telemetry-ops.md), [doors / windows / lock](tesla-telemetry-state.md).

Tire pressure was dropped earlier because vehicle_data returned only nulls (it looked like the Model Y Standard's indirect TPMS never
reports). A later read-only check showed real values (FL/RL 2.975, FR/RR 3.05 bar, recommended 2.9 / 2.9 bar) → all four pressures were
added back to telemetry and HA.

## What was done

- **Pushed fields** (`FIELDS` ⑨ in `ft_config.py`): `TpmsPressureFl/Fr/Rl/Rr`, 300s, no `minimum_delta` (readings step by 0.025 bar
  and must match vehicle_data value for value). Worst case 4 fields × 288/day ≈ 35k/month ≈ USD 0.23, within the USD 10 free credit.
  `TpmsLastSeenPressureTime*` is not added (intermittent in vehicle_data, partly None).
- **HA entities** (`TIRES` in `ha_entities.py`): `sensor.tesla_tire_pressure_front_left / front_right / rear_left / rear_right`,
  state in psi (bar × 14.5037738, one decimal), `device_class: pressure`, `state_class: measurement`; attributes `bar` (raw value from
  the car), `recommended_bar` / `recommended_psi` / `recommended_source`. The old removed ids `tesla_tire_pressure_fl…` are not reused.
- **Display unit**: HA's metric unit system shows pressure psi as kPa → `ha_units.py` (run on HA with `sudo python3`) pins these four
  entities' registry display unit to psi. Which ones to pin comes from `ha_entities.py --display-units` (MQTT unique_ids; the real
  entity_id is looked up on HA, so renamed / taken default ids are not mis-edited; none or several found → no change, `verified=false`).
  The websocket client is reused from `services/ai_usage_exporter/ha_usage_cards.py` (both files sit in one directory on HA).
- **Read-back tools**: `ft_config.py get` prints an extra `CONFIG synced=… fields=… tpms=…` line (the full read-back used to be cut at
  1500 chars, hiding tire pressure); `ft_config.py tpms` reads only `tpms_*` from `vehicle_data?endpoints=vehicle_state` and prints
  `DRIFT` if the recommended pressure differs from the repo's `RCP`; unreadable (car asleep 408 / 401 / no tpms_*), missing or null
  wheel readings (`MISSING`), or `DRIFT` → exit 1. `post` also checks that Tesla really updated the car (`updated_vehicles` ≥ 1, no
  `skipped_vehicles`) and that read-back fields ⊇ pushed fields, otherwise `PROBLEM`, exit 1. With more than one car on the account,
  `ft_config.py <mode> <VIN or last 4>` is required (⛔ never default to the first car). VINs in printed read-back / errors are masked as `***last4`.
- **Signing proxy**: each `ft_config.py` run generates a 1-day self-signed 127.0.0.1 certificate in a 700 temp dir and uses a random
  free port (the old fixed `proxy-tls/` cert lasted only 30 days and its expiry broke get / post with `CERTIFICATE_VERIFY_FAILED`; a
  fixed 4443 port let concurrent runs hit someone else's proxy). If the proxy exits on startup → error, no request sent; if it does not
  stop within 10 s it is killed; the app private-key copy is inside the try from the moment it is written and removed on any failure.

## Existing options evaluated

- Candidates: ① official fleet-telemetry `TpmsPressure*` fields + HA MQTT sensors (path already running); ② tire entities from the
  official HA Tesla Fleet / Teslemetry integrations (polling vehicle_data or paid streaming).
- Maintenance: ① official repo is active; field names follow the official `protos/vehicle_data.proto` (it has no recommended-pressure field).
- License: fleet-telemetry Apache-2.0; MQTT is built into HA.
- Security: no new port, no new credential; `vehicle_data` is read-only and a sleeping car returns 408 without being woken; ⛔ no vehicle commands.
- Decision: use ① — add 4 fields to the existing push path; ② polls (keeps the car awake) or costs money.

## Source of truth and periodic checks

- Tire pressure follows the car-pushed `TpmsPressure*`; cross-check with Fleet API vehicle_data (`ft_config.py tpms`, read-only). Both come from the same TPMS.
- Recommended pressure source of truth = vehicle_data `tpms_rcp_front_value / tpms_rcp_rear_value`; telemetry has no such field.

## Deriving the recommended pressure

Not hard-coded in docs: the code source is `ha_entities.RCP` (+ `RCP_SOURCE` with source and read date, exposed as an attribute). After
new tires / a new car `ft_config.py tpms` prints `DRIFT` → update `RCP` from the read-back → regenerate `tesla_mqtt.yaml` (test `test_tpms_readback_and_recommended_drift`).

## Agent fallback

No model: readings are numbers pushed by the car and conversion is a constant multiply; unreadable is `unknown`, shown as such.

## What may change / what to do on errors

- Car asleep: entities keep the last pushed value (MQTT retained); an old `last_updated` is expected.
- Car stops reporting pressure again (firmware / model change): payload `null` → entity `unknown`, never a fake value.
- Entity deleted and recreated or re-registered by HA: display unit reverts to kPa; rerun `ha_units.py` (idempotent).
- A future "below recommended" reminder: attributes already carry `bar` and `recommended_bar`; who / when to remind belongs to gideon-calendar.

## Deploy (server)

1. `ft_config.py post` → `get` reads back `CONFIG … tpms=…TpmsPressureFl,…Rr…`; `synced` turns true once the car is awake.
2. `ha_entities.py <VIN>` → HA `/config/include/tesla_mqtt.yaml` (back up first) → `ha core check` → `mqtt.reload`
   (the same file holds the latest-connection automation; when it changes, follow the reload order under "Deploy" on the [doors page](tesla-telemetry-state.md)).
3. Copy `ha_usage_cards.py` + `ha_units.py` into one directory on HA → `sudo python3 ha_units.py $(ha_entities.py --display-units)`;
   all four items must print `verified: true` (`core.entity_registry` is backed up automatically first).
4. With the car awake, compare `ft_config.py tpms` against the `bar` attribute of each of the four HA entities.
