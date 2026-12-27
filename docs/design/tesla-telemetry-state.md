# Tesla doors / windows / lock: send on change + disconnect fallback

> Pages: [first](tesla-telemetry.md), [continued](tesla-telemetry-ops.md), [tire pressure](tesla-telemetry-tpms.md).

**Problem**: doors / windows / Locked used `interval_seconds=300`. Tesla sends on change, but changes within the interval of the last
send are throttled. A "passenger door open" was sent, the matching close was held back, Locked went out, then the car slept and
disconnected → the close was never sent and HA `tesla_door_open` stuck at on.

- **Root fix**: `DoorState` / 4 windows / `Locked` / `SentryMode` use 1s (the minimum; they change rarely, so signal volume is
  negligible), pushed with `ft_config.py post` (telemetry config only, ⛔ no vehicle commands) and read back with `get`. While the car
  sleeps it reads `synced=false`, turning true once it wakes.
- **Fallback**: the `connectivity` record (retained) → `tesla/<VIN>/connectivity`, `Status=CONNECTED/DISCONNECTED`.
  The availability of `Tesla Door Open` and `binary_sensor.tesla_connectivity` both follow `tesla/<VIN>/connectivity_latest` (after
  "latest connection only", below); car disconnected → `unavailable`. Not applied to `Locked` (tesla.status reads it).
- **Replay**: `tests/test_tesla_fleet_telemetry.py::test_door_close_replay_1105_timeline` (300s red, 1s green).

## Latest connection only

**Problem**: when the car switches connections, the new one connects before the server times out the old one (log: new socket
connected, ~40 s later the old socket disconnected after 1714 s). The raw topic keeps only the last retained message = the old
connection's DISCONNECTED, so the car kept pushing data on the new connection (battery updated normally) while the doors stayed
`unavailable` after an HA reload. Upstream had not changed this as of v0.10.0, so it is fixed on the HA side.

- **Verdict** (source of truth and per-message semantics: the comment above `LINK_TOPIC` in `ha_entities.py` and `VERDICT_EXPR` /
  `KNOWN_EXPR`): HA automation `tesla_connectivity_latest` (mode queued, also in `tesla_mqtt.yaml`) subscribes to the raw topic. State
  lives in two input_texts: `tesla_connection_id` = id list (head = current connection, `-` = disconnected; the rest = superseded old
  connections the server has not dropped yet), `tesla_connection_meta` = head connect time + signature of the last processed message.
  The same message again (retained on restart / immediate QoS1 redelivery) = replay, republish from the list only. An old connection's
  disconnect counts as stale only within `STALE_WINDOW` seconds of the head connecting (removed from the list, republish per head);
  beyond the window / the head / an unknown id → disconnected (conservative). A new CONNECTED → becomes head, dropping a
  disconnected old head. On change: write the list, persist with `homeassistant.save_persistent_states`, then republish retained.
- **Why this shape**: raw keeps one retained message, so after an HA reload / restart only the last one is visible; saved state is
  required. `input_text` has no `initial` → restored on restart. It normally persists only every 15 minutes, hence persist before
  publish; if persisted but not published, the same message on restart is a replay and gets republished. The window covers HA being
  down while the head disconnects first and an old connection later (on startup only the old disconnect arrives; ⛔ must not treat the
  already-gone head as online). "Has data arrived recently" does not work: a parked car with unchanged fields pushes nothing.
- **Known gaps**: conservative (doors unavailable until the car reconnects): HA down exactly during a connection switch; head treated
  as disconnected after an unknown id disconnects; an old connection dropping later than the window. Unsafe (online until the next
  message): HA restarts within the window while the head and old connection both drop; `automation.reload` interrupting a
  "persisted, not published" step (reload does not redeliver retained; seen once end to end).
- **Tests**: `tests/test_tesla_fleet_telemetry.py::test_connectivity_latest_*` replay real log sequences (including abnormal exits and
  messages missed while HA was down) through the generated automation JSON on a minimal HA / broker. The three parsing templates that need
  HA filters were verified against HA `/api/template` (the tests hold equivalent implementations; re-verify if changed); the other templates
  matched HA's real engine and Python eval on 2312 variable combinations.
- **First deploy / self-healing**: without action it heals on the car's next connection. To recover immediately, take the txid of the
  last socket_connected in the 1.4 log (= ConnectionId, with no later matching disconnect) → `input_text.set_value` + publish a retained
  CONNECTED to `connectivity_latest` (payload carries `Note: bootstrap`). Verified: old connection really dropped → doors unavailable,
  new connection ~15 s later → recovered.
- **Deploy**: `ha_entities.py <VIN>` → HA `/config/include/tesla_mqtt.yaml` (back up first) → core check → `input_text.reload`
  → `automation.reload` → `mqtt.reload` (entity-only changes need just the last one).

## Charge state / charge port

`DetailedChargeState` / `ChargePortDoorOpen` used to report every 300s, so a quick unplug + replug lost the Disconnected / port-closed in between and the charging reminder fired on the old session.

- **Cost**: `DetailedChargeState` changes only 4–6 times per plug cycle and `ChargePortDoorOpen` twice; 1s (send on change) adds about 10 messages per cycle, negligible;
  the car only pushes on change — no polling, **no waking the car** (asleep it pushes nothing and sends the latest values on wake).
- **Unchanged**: `ACChargingEnergyIn` (continuous increments; 1s would mean one per 0.1 kWh, 100+ per 3 hours) stays 300s + 0.1 kWh threshold; its reset is the reminder's second new-session signal, visible within 5 minutes.
- Apply: `ft_config.py post` (telemetry config only) → read back with `get`; synced=false while the car sleeps, true once awake.
- Replay: `tests/test_tesla_fleet_telemetry.py::test_charge_state_and_port_report_on_change_1221_replay` (300s loses Disconnected = red, 1s = green).
