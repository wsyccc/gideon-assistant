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


## Unplugged and quickly replugged (no Disconnected in between)

The telemetry interval could swallow the Disconnected of an unplug (Stopped → Charging with the port still `on`), so the reminder kept counting from the old session.
A quick replug is a new session and the 3 hours restart. ⛔ Don't split on Stopped → Charging alone (pause-and-resume is common); it takes evidence of a new session from outside that telemetry (`apply_splits` / `cp_replug`):

| Signal | Who sees it | Split point (new session start) |
| --- | --- | --- |
| ChargePoint's active session id ≠ the id recorded for this segment, and it starts after this plug-in | `_tick` (`cp_replug`) | the new session's start (from ChargePoint) |
| The car's per-session energy counter (`sensor.tesla_charge_session_energy` = telemetry `ACChargingEnergyIn`, starts at 0 on a new charge) drops ≥ 0.1 kWh below the previous reading | `scan` (`resets`) | when the reset reading was seen |

- Split point = new session start, stored in `splits` of `state.json` (list of times; ⛔ not keyed on the original plug-in time, which moves as the 6-hour window slides) and never changed (stable recompute);
  reset-detected splits ≤ 10 minutes apart count once; another ChargePoint id change (a real second replug) still counts.
  `sc["current"]["start"]` becomes the last segment, earlier ones go to `sc["ended"]` (ended by a split: `split=True` → the summary doesn't use the current energy as its end value; the last segment ended by a real unplug doesn't count);
  the new session restarts timing and re-announces the plug-in; it doesn't inherit the old charging_state (e.g. Complete).
- ChargePoint sees it first and HA reports the real unplug later (split point falls after the ended session, ≤ 10 minutes before HA's current start) → the current session uses that split point as start, no extra one.
- A split-off segment ignores the old session ChargePoint still reports (id bound to an earlier segment / starting more than 10 minutes before this one) and waits for the new id; otherwise it binds the old id and the real new one counts again.
- Reset guards: only within a plugged session; readings within 10 minutes of the session start / last reset don't count (the first reading of a new session may still be the old value).
- Just after Stopped / charging again within 15 minutes of stopping (`WOBBLE_WATCH`), ChargePoint is read every round (normally every 10 minutes) so the 3-hour reminder doesn't beat the new id.
- Known limits (follow-ups in progress.md): ① a session older than the 6-hour window (clamped) has nothing to attach to, so a ChargePoint id change goes unnoticed (home overnight charging isn't nagged, small impact);
  ② two real replugs detected only by resets and ≤ 10 minutes apart count as one (same dedup window as for duplicate ChargePoint signals).
- Replay: `tests/test_tesla_charge_replug.py` (history + new session id / energy reset; pause-and-resume within a session still not split).
- Root cause side: `ft_config.py` changes the report interval of `DetailedChargeState` / `ChargePortDoorOpen` from 300s to 1s (send on change), cost in `tesla-telemetry-state.md`.

## Real history replay

Of 5 recorded plug-ins, 4 exceeded 3 hours (2h51m, 3h09m, 3h46m, 3h07m) and one was unplugged early at 1h40m. Replaying one of them
at 2-minute ticks: warn sent at 08:28 UTC, overdue at 08:38, nothing after the port closed at 08:45
(`tests/test_tesla_charge.py::test_real_replay_11_11_sends_warn_and_overdue_then_stops`).
