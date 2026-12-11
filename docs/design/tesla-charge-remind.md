# Charge reminder

Requirement: push on plug-in with the expected full time; for ChargePoint sessions use the account's real pricing to say when to
unplug without extra fees (not every session is ChargePoint); stay silent once unplugged. Client: `chargepoint.md`.

## What is sent (`cp_enabled = 1`)

| Item (request_id segment) | When | Content |
| --- | --- | --- |
| Plug-in `plug` | As soon as the type is known (a ChargePoint session appears, or after waiting `cp_wait_min` = 4 min); skipped if identified more than `plug_late_max_min` after plug-in | Plug-in time, where (station name + address / for non-ChargePoint whether the car is home), SoC / limit / power, expected full time + basis, one-line pricing, unplug-by time, when I'll remind, estimated cost |
| Late `cplate` | Classified other / fallback first, then a ChargePoint session appears | Same as plug-in, titled "ChargePoint session started" |
| Full `full` | charging_state = Complete, before the unplug-nudge time | SoC; cp: unplug-by time; other: unplug whenever |
| Unplug `unplug` | cp with a free period: `unplug_lead_min` (10) min before it ends | Deadline, minutes left, hourly fee afterwards, current amount in the app, expected full time |
| Overdue `cpover` | Still plugged in after the free period (within 1 hour after) | Hourly fee from now on, unplug ASAP |
| Summary `summary` | After unplug: cp waits up to `summary_wait_min` (30) for ChargePoint to settle (current_charging=done and payment_completed); other immediately | Time span, duration, SoC change; cp: amount paid (if unsettled: "currently … see the app"), charging time, kWh; other: "no fee record" |
| Fixed 3h `warn` / `overdue` | fallback (ChargePoint unreadable) or cp with incomplete pricing | See "Fixed 3-hour rule" below |
| Login expired `notice` | ChargePoint needs owner action (captcha / backoff / wrong password / no account); once per incident, cleared on recovery | Plain-language explanation + steps to copy coulomb_sess into the secrets table |

- Classification (once per session, may upgrade): an active ChargePoint session starting no earlier than 1 hour before plug-in = **cp**;
  readable but none = **other** (home / other networks, ⛔ no unplug nudge); unreadable = **fallback**. A session appearing after
  other / fallback upgrades to cp and sends `cplate`.
- Expected full: when power > 0 use Tesla telemetry `time_to_full_charge`; otherwise (limit − SoC) × `full_pack_energy` ÷ measured power;
  at the limit / zero power state the reason, ⛔ no forced estimate.
- ChargePoint read cadence: every tick (2 min) while the session is pending / within 30 min of an "other" verdict; every `cp_poll_min`
  (10) once identified; a keep-alive every `cp_keepalive_min` (25) when not charging; every tick while a summary is pending. Pricing is read once per session.
- Read-only: ChargePoint calls are limited to user_status / session detail / station info, ⛔ never start / stop (`test_cp_only_read_calls`).
- `cp_enabled = 0` → the original behaviour below (warn / overdue only).

## Echo announcements

Unplug / overdue are also announced in English on the studio Echo (overdue repeats every 15 min, ≤6 times); see `echo-announce.md`.

## Where and how it runs

- server cron `tesla-charge-remind` (`config/services.toml`, every 2 min): `services/tesla_charge_remind/run.py` →
  `gideon.tesla_charge.main`. Log `~/.local/state/gideon/logs/tesla-charge-remind.log`, state
  `~/.local/state/gideon/tesla-charge/state.json`.
- Data: HA entities fed by fleet-telemetry (`docs/design/tesla-telemetry.md`), via `connectors/ha.call` running read-only ops of
  `node/ha_api.py`: `history` (`GET /api/history/period`, state + last_changed only; `end_time` is mandatory or HA returns only
  24 hours after the start) and `state`. ⛔ No wake-up / command path at all.
- Notification: `notify.owner_push`, class `tesla.charge` (`config/notify.toml`: daily → proactive level, DM, `kind = "life"` → sent by Elsa to the owner only; life reminders belong to Elsa, not the system bot).
- ChargePoint: `gideon.chargepoint.Client` (read-only, token in `~/.local/state/gideon/chargepoint/session`); failures there do not affect the HA half.

## Detecting "this plug-in"

See `tesla-charge-session.md` (HA state history → plug-in / unplug, async telemetry, real-history replay).

## Fixed 3-hour rule (fallback / incomplete pricing / `cp_enabled = 0`)

- At `warn_after_min` (170) after plug-in send "almost 3 hours, go unplug": plug-in time, elapsed, SoC, power, minutes left.
- At `overdue_after_min` (180), if still plugged in, send "3 hours reached, still plugged in" (once). If the first run is already past 3h, send only this one.
- After `give_up_after_min` (240), unsent reminders are dropped (server / HA outage; a late reminder is useless).
- If the car's last report is older than `stale_note_min` (20) min, the message notes "may already be unplugged".
- Write safety: persist `sending` before sending; push result unknown / exception → record unknown, ⛔ never resend; failed → retry next
  tick with a new request_id (`-r2`/`-r3`), at most 3 times. request_id = `tesla-charge-<warn|overdue>-<plug-in UTC time>`, so it is
  the same even if the state file is lost; the executor dedups by request_id.
- HA unreadable: only counted; after 5 consecutive ticks (10 min) exit non-zero for service-health to pick up.

## Existing options evaluated

- How ChargePoint is read: see "Existing options evaluated" in `chargepoint.md` (decision: stdlib read-only client).
- **Candidates**: ① ChargePoint / Tesla app notifications (only "full / stopped", no time limit); ② HA automation (`for: 2:50` / timer):
  loses timers on HA restart and duplicates Gideon's notification / dedup / receipts; ③ Gideon cron reading HA history + `notify.owner_push`.
- **Maintenance / license**: ③ depends only on HA's stable history REST and existing entities; no new dependency.
- **Security**: read-only HA, ⛔ never wakes the car or sends commands; owner DM only.
- Decision: ③ — recomputed from history every tick, so restarts / missed runs lose nothing; unified outlet with request_id dedup and receipts.

## Source of truth and periodic checks

- The only source of truth for plug-in / unplug = HA state history of `sensor.tesla_charging_state` + `binary_sensor.tesla_charge_port_open`
  (pushed by the car via fleet-telemetry); SoC / power are current values. What was sent = `~/.local/state/gideon/tesla-charge/state.json` + executor receipts.
- Periodic check: service-health expects a successful cron exit within 30 min; repeated "HA history read failed" in the log = telemetry / HA chain problem, hand to gideon-ha.

## Deriving facts that change

- ChargePoint rates / free duration are fetched per session (`parse_price`), ⛔ never hard-coded; fixed-rule durations and lead times live in
  `config/tesla_charge.toml`.
- Compute all times in UTC, display in `home_tz()` (IANA name; tzdata defines the offset, including BC's permanent daylight time).
- charging_state values follow Tesla `ChargeState` (NoPower / Starting / Charging / Stopped / Complete / Disconnected); unknown values
  neither start nor end a session (like unknown), so no false pushes.

## Agent fallback

None: deterministic state sequences. Undecidable cases are stated in the message ("may already be unplugged"); repeated HA
read failures → non-zero exit for service-health, ⛔ no guessing.

## What may change / what to do on errors

- Telemetry down while the car is unplugged: state stuck at plugged-in → at most two extra messages, marked "no report for N min".
- New car / renamed entities: change the entity constants at the top of `tesla_charge.py` (together with the naming convention in `tesla-telemetry.md` §8).
- A home charger gets installed: no ChargePoint session → handled as other automatically, no unplug nudge.
- More recipients / urgent Bark: change the `tesla.charge` class in `config/notify.toml`; no code change.
