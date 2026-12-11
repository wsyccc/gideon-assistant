# Charge reminder: detecting "this plug-in" from HA history

Code `src/gideon/tesla_charge.py::scan`; main design doc `tesla-charge-remind.md`.

## Detecting "this plug-in"

Each tick reads the last `lookback_hours` (6h) of history for `sensor.tesla_charging_state` + `binary_sensor.tesla_charge_port_open`
and walks it in time order (`find_session`):

| Event | Handling |
| --- | --- |
| charging_state ∈ NoPower / Starting / Charging / Stopped / Complete, no open session, port not closed | Open a new session; start = this moment (= plug-in) |
| charging_state = Disconnected | End |
| Charge port off | End (measured: the port closes on unplug, Disconnected arrives ~5 minutes later) |
| unknown / unavailable | Ignore (HA restart / MQTT reconnect) |
| Stopped → Charging mid-session (power drops to 0 and resumes) | Same session, timer not reset |

Telemetry is asynchronous: if a plugged-in state arrives before port-on (port still recorded as off), it is remembered and the plug-in
is recognised when the port turns on (if the state was ≤10 minutes early use its time, otherwise count from port-open, so a stale
state from the previous unplug cannot pull the start back). If charging_state stays at a plugged-in value with no new history change
when the port opens, the session also starts from port-open. For a port-open-inferred session, a Disconnected within 10 minutes is
treated as a late report of the previous unplug and ignored while the port is still open. A missing entity in history (renamed /
deleted) counts as an HA read failure, ⛔ never as "not plugged in". Each tick holds `tick.lock` (non-blocking); if the previous tick
is still running, skip, so the state file is never read-modify-written concurrently.

The start is the plug-in, not "Charging began": fleet-telemetry reports charging_state only every 5 minutes, and NoPower / Starting
→ Charging is exactly 5 minutes apart; taking the earlier one makes reminders early rather than late. A session that started before
the window (first history entry at = window start) is marked `clamped` and treated as too old to notify.

## Real history replay

Of 5 recorded plug-ins, 4 exceeded 3 hours (2h51m, 3h09m, 3h46m, 3h07m) and one was unplugged early at 1h40m. Replaying one of them
at 2-minute ticks: warn sent at 08:28 UTC, overdue at 08:38, nothing after the port closed at 08:45
(`tests/test_tesla_charge.py::test_real_replay_11_11_sends_warn_and_overdue_then_stops`).
