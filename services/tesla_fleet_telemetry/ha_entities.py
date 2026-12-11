#!/usr/bin/env python3
"""Generate HA's /config/include/tesla_mqtt.yaml (MQTT sensors) — the entity table lives here; the live file is its output.
Usage: ha_entities.py <VIN>   → YAML on stdout (the VIN is never in the repo; pass it at call time).
      ha_entities.py --display-units → one line "unique_id=unit …", fed to ha_units.py on HA (HA's metric system shows psi as kPa).
Units: the car pushes RatedRange / Odometer / MilesToArrival in miles and VehicleSpeed in mph; all are multiplied by 1.609344 to km here;
tire pressure arrives in bar; the state is converted to psi, attributes keep the raw bar + recommended pressure (see TIRES)."""
import json
import sys

MI = 1.609344
# (field, name, unit, device_class, state_class, decimals, multiplier, divisor)
NUMERIC = [
    ("Soc", "Battery Level", "%", "battery", "measurement", 1, 1),
    ("EnergyRemaining", "Energy Remaining", "kWh", "energy_storage", "measurement", 1, 1),
    ("NominalFullPackEnergyKwh", "Full Pack Energy", "kWh", "energy_storage", "measurement", 1, 1),
    ("RatedRange", "Battery Range", "km", "distance", "measurement", 0, MI),
    ("ACChargingPower", "Charging Power", "kW", "power", "measurement", 1, 1),
    ("ChargeAmps", "Charge Current", "A", "current", "measurement", 0, 1),
    ("ChargerVoltage", "Charger Voltage", "V", "voltage", "measurement", 0, 1),
    ("ChargeLimitSoc", "Charge Limit", "%", None, "measurement", 0, 1),
    ("TimeToFullCharge", "Time To Full Charge", "h", "duration", "measurement", 1, 1),
    ("ACChargingEnergyIn", "Charge Session Energy", "kWh", "energy", "total_increasing", 2, 1),
    ("InsideTemp", "Inside Temperature", "°C", "temperature", "measurement", 1, 1),
    ("OutsideTemp", "Outside Temperature", "°C", "temperature", "measurement", 1, 1),
    ("Odometer", "Odometer", "km", "distance", "total_increasing", 1, MI),
    ("LifetimeEnergyUsed", "Lifetime Energy Used", "kWh", "energy", "total_increasing", 1, 1),
    ("LifetimeEnergyChargedKwh", "Lifetime Energy Charged", "kWh", "energy", "total_increasing", 1, 1),
    ("MinutesToArrival", "Minutes To Arrival", "min", "duration", "measurement", 0, 1),
    ("MilesToArrival", "Distance To Arrival", "km", "distance", "measurement", 1, MI),
    ("RouteTrafficMinutesDelay", "Route Traffic Delay", "min", "duration", "measurement", 0, 1),
    ("ExpectedEnergyPercentAtTripArrival", "Energy At Arrival", "%", None, "measurement", 0, 1),
    ("MediaNowPlayingDuration", "Media Duration", "s", "duration", "measurement", 0, 0.001),
    ("MediaNowPlayingElapsed", "Media Elapsed", "s", "duration", "measurement", 0, 0.001),
    ("MediaAudioVolume", "Media Volume", None, None, "measurement", 1, 1),
    ("VehicleSpeed", "Vehicle Speed", "km/h", "speed", "measurement", 0, MI),
]
# (field, name, prefix to strip)
TEXT = [
    ("DetailedChargeState", "Charging State", "DetailedChargeState"),
    ("ScheduledChargingMode", "Scheduled Charging Mode", "ScheduledChargingMode"),
    ("FdWindow", "Window Front Driver", "WindowState"), ("FpWindow", "Window Front Passenger", "WindowState"),
    ("RdWindow", "Window Rear Driver", "WindowState"), ("RpWindow", "Window Rear Passenger", "WindowState"),
    ("HvacPower", "Hvac Power", "HvacPowerState"),
    ("Gear", "Gear", "ShiftState"),
    ("MediaPlaybackStatus", "Media Playback Status", "MediaPlaybackStatus"),
    ("MediaPlaybackSource", "Media Source", ""),
    ("MediaNowPlayingTitle", "Media Title", ""), ("MediaNowPlayingArtist", "Media Artist", ""),
    ("MediaNowPlayingAlbum", "Media Album", ""), ("MediaNowPlayingStation", "Media Station", ""),
    ("SoftwareUpdateVersion", "Software Update Version", ""),
    ("Version", "Software Version", ""),
    ("DestinationName", "Destination", ""),  # navigation destination name (needs the vehicle_location scope)
]
# Tire pressure: (field, name, axle). State in psi (what the owner reads), attribute bar = the car's raw value; the old ids tesla_tire_pressure_fl… removed earlier are not reused.
TIRES = [("TpmsPressureFl", "Tire Pressure Front Left", "front"), ("TpmsPressureFr", "Tire Pressure Front Right", "front"),
         ("TpmsPressureRl", "Tire Pressure Rear Left", "rear"), ("TpmsPressureRr", "Tire Pressure Rear Right", "rear")]
PSI_PER_BAR = 14.5037738  # 1 bar = 100000 Pa,1 psi = 6894.757 Pa
# Recommended (cold) tire pressure, bar: Fleet Telemetry has no such field (the official proto only has TpmsPressure* / LastSeen* / soft & hard warnings), so it comes from Fleet API
# vehicle_data tpms_rcp_front_value / tpms_rcp_rear_value (read back 2.9 / 2.9). After changing tires / cars
# `ft_config.py tpms` reports DRIFT; update this from the readback and regenerate.
RCP = {"front": 2.9, "rear": 2.9}
RCP_SOURCE = "Fleet API vehicle_data tpms_rcp_front_value / tpms_rcp_rear_value, read 2026-11-21"
_TIRE_V = "{% set v = value | float(none) %}"
# Location: payload is {"latitude":..,"longitude":..}; state = "lat,lon", attributes latitude / longitude (usable on map cards)
LOCATION = [("DestinationLocation", "Destination Location")]
_LOC = "{% set v = value | from_json(none) %}"
_LOC_STATE = (_LOC + "{{ (v.latitude | round(5) | string) ~ ',' ~ (v.longitude | round(5) | string)"
              " if v is mapping and v.latitude is number and v.longitude is number else none }}")
_LOC_ATTR = _LOC + "{{ ({'latitude': v.latitude, 'longitude': v.longitude} if v is mapping else {}) | tojson }}"
# (field, name, device_class, template); empty template = payload true/false maps directly
BINARY = [
    ("Locked", "Locked", "lock_inverted", ""),  # on = locked (tesla.status locked=True is on); no device_class
    ("LocatedAtHome", "Located At Home", None, ""),
    ("LocatedAtWork", "Located At Work", None, ""),
    ("LocatedAtFavorite", "Located At Favorite", None, ""),
    ("ChargePortDoorOpen", "Charge Port Open", "opening", ""),
    ("SoftwareUpdateAvailable", "Software Update Available", "update", ""),
    ("SentryMode", "Sentry Mode", None, "{{ 'ON' if (value | from_json(none)) == 'SentryModeStateOn' else 'OFF' }}"),
    ("DoorState", "Door Open", "door",
     "{% set d = value | from_json(none) %}{{ 'ON' if d and (d.values() | select | list | length) > 0 else 'OFF' }}"),
    ("TpmsHardWarnings", "Tire Hard Warning", "problem", "{{ 'ON' if (value | from_json(none)) else 'OFF' }}"),
    ("TpmsSoftWarnings", "Tire Soft Warning", "problem", "{{ 'ON' if (value | from_json(none)) else 'OFF' }}"),
]


CONN_TPL = "{{ 'ON' if (value | from_json(none)).Status == 'CONNECTED' else 'OFF' }}"
STALE_GUARDED = {"DoorState"}

# Trust only the latest connection: fleet-telemetry's connectivity topic retains only the last message; when the car switches connections the new CONNECTED
# arrives first and the old connection's DISCONNECTED (not yet timed out server-side) arrives later (observed: new 40b8… connected, old 993e… disconnected 41 s later); following it verbatim
# marks the car offline while it is still pushing data. An HA automation trusts only the latest connection by ConnectionId and publishes the result retained to LINK_TOPIC; door availability and
# the Connectivity entity both follow it. State (two input_text helpers, no initial → restored on restart / reload; save_persistent_states after every change):
#   LINK_ID  id list: head = current connection (prefix `-` = disconnected), then old connections superseded but not yet dropped server-side (newest first, ≤ KEEP_IDS).
#   META_ID  "head connect time (unix s); signature of the last processed message (status initial:id:CreatedAt)".
# Verdicts:
#   ignore     bad payload / unknown Status / CONNECTED without id → no change.
#   replay     same as the last processed message (HA restart / resubscribe receiving retained, immediate QoS1 redelivery) → no state change, republish per head.
#   stale      redelivered CONNECTED of an old connection (in the list / a disconnected head); or an old connection's DISCONNECTED within STALE_WINDOW seconds of the head connecting
#              (41 s observed) → remove it from the list (⛔ disconnected old connections don't occupy slots), republish per head.
#   connect    any other CONNECTED → becomes head; a disconnected old head is dropped (instantly-dropped connections take no slot), a live old head joins the old connections.
#   disconnect any other DISCONNECTED (head / unseen id / old connection past the window / no id) → mark head `-`, remove it from the list, publish verbatim (conservative).
# "Past the window counts as disconnect" guards against: while HA is down the head disconnects first and an old connection later; on startup only the old disconnect arrives, ⛔ so the long-dead head must not be treated as online.
# Known windows (conservative = doors shown unavailable): a connection switch while HA is down; after an unseen id's disconnect the head is treated as disconnected; an old connection
# dropping later than STALE_WINDOW; a dropped disconnected head whose DISCONNECTED is redelivered after other messages. The only unsafe one: HA going down and back up within STALE_WINDOW
# while the head and an old connection disconnect in turn (an HA restart takes ~3 min, all within 5 min) → treated as online until the next message.
LINK_TOPIC = "connectivity_latest"
LINK_ID = "input_text.tesla_connection_id"
META_ID = "input_text.tesla_connection_meta"
KEEP_IDS = 6  # 6 × (36-char UUID + prefix) + commas = 227 chars, input_text limit is 255
STALE_WINDOW = 300
# The four variables parsing the raw payload need HA filters / tests (from_json, is mapping), verified on HA; all other templates only use syntax equivalent in Python / Jinja
# (⛔ no `|` filters, ⛔ no `is` tests, ⛔ no comprehensions), so tests eval them directly for replay.
LINK_PARSE = {
    "m": "{{ trigger.payload | from_json(none) }}",
    "s": "{{ m.Status if m is mapping and m.Status is string else '' }}",
    "c": "{{ m.ConnectionId if m is mapping and m.ConnectionId is string else '' }}",
    "t": "{{ m.CreatedAt if m is mapping and m.CreatedAt is string else '' }}",
}
IDS_EXPR = f"[] if states('{LINK_ID}') in ('', 'unknown', 'unavailable') else states('{LINK_ID}').split(',')"
META_EXPR = f"states('{META_ID}').split(';') if states('{META_ID}').count(';') == 1 else ['0', '']"
STEP3 = {"h": "ids[0] if ids else ''", "sig": "s[:1] + ':' + c + ':' + t", "rest": "','.join(ids[1:])",
         "head_ts": "int(meta[0]) if meta[0].isdigit() else 0", "now_ts": "int(as_timestamp(now()))"}
VERDICT_EXPR = ("'ignore' if s not in ('CONNECTED', 'DISCONNECTED') or (s == 'CONNECTED' and c == '') else "
                "('replay' if sig == meta[1] else "
                "('stale' if (s == 'CONNECTED' and (c in ids[1:] or h == '-' + c)) or "
                f"(s == 'DISCONNECTED' and c in ids[1:] and now_ts - head_ts <= {STALE_WINDOW}) else "
                "('connect' if s == 'CONNECTED' else 'disconnect')))")
_WO_C = "(',' + rest + ',').replace(',' + c + ',', ',').strip(',')"  # remove c from old connections
_KNOWN_CONNECT = ("','.join(ids) if h == c else ','.join((c + ',' + ('' if h.startswith('-') else h) + ',' + rest)"
                  f".replace(',,', ',').strip(',').split(',')[:{KEEP_IDS}])")
_KNOWN_DISCONNECT = (f"('-' + c + ',' + rest).strip(',') if h == c else "
                     f"((('-' + h.lstrip('-')) if h else '') + ',' + {_WO_C}).strip(',')")
_KNOWN_STALE = f"(h + ',' + {_WO_C}).strip(',') if s == 'DISCONNECTED' else ','.join(ids)"
KNOWN_EXPR = (f"(({_KNOWN_CONNECT}) if verdict == 'connect' else (({_KNOWN_DISCONNECT}) if verdict == 'disconnect' else "
              f"(({_KNOWN_STALE}) if verdict == 'stale' else ','.join(ids))))[:255]")
META_NEW_EXPR = "(('%d' % now_ts) if (verdict == 'connect' and h != c) else meta[0]) + ';' + sig"
# Payload republished per head (head UUIDs contain no quotes, so the result is valid JSON); empty list / disconnected head → DISCONNECTED
HEAD_PAYLOAD_EXPR = ("'{\"ConnectionId\":\"' + h.lstrip('-') + '\",\"Status\":\"' + "
                     "('CONNECTED' if h and not h.startswith('-') else 'DISCONNECTED') + '\"}'")


def _tpl(expr):
    return "{{ " + expr + " }}"


def link_automation(vin):
    """HA automation (dict, JSON written into YAML): subscribe to raw connectivity → verdict → publish retained to LINK_TOPIC. queued ensures arrival-order processing;
    state-changing branches write the two input_text helpers, then save_persistent_states (normally flushed every 15 min; an abnormal HA exit would restore the old state), and finally
    publish — announce only after persisting; if publishing fails after persisting, the same raw message after restart is a replay and is republished from the list."""
    link = f"tesla/{vin}/{LINK_TOPIC}"

    def publish(payload):
        return {"action": "mqtt.publish", "data": {"topic": link, "payload": _tpl(payload), "retain": True, "qos": 1}}

    def when(expr):
        return [{"condition": "template", "value_template": _tpl(expr)}]
    write = [{"action": "input_text.set_value", "target": {"entity_id": LINK_ID}, "data": {"value": _tpl("known")}},
             {"action": "input_text.set_value", "target": {"entity_id": META_ID}, "data": {"value": _tpl("newmeta")}},
             {"action": "homeassistant.save_persistent_states"}]
    return {
        "id": "tesla_connectivity_latest",
        "alias": "Tesla connectivity: follow latest connection (generated by Gideon ha_entities.py)",
        "description": f"bl-20273c0b: ignore DISCONNECTED of an older ConnectionId; publish retained to tesla/<VIN>/{LINK_TOPIC}",
        "mode": "queued", "max": 20,
        "triggers": [{"trigger": "mqtt", "topic": f"tesla/{vin}/connectivity"}],
        "actions": [
            {"variables": {"m": LINK_PARSE["m"]}},
            {"variables": {"s": LINK_PARSE["s"], "c": LINK_PARSE["c"], "t": LINK_PARSE["t"],
                           "ids": _tpl(IDS_EXPR), "meta": _tpl(META_EXPR)}},
            {"variables": {k: _tpl(v) for k, v in STEP3.items()}},
            {"variables": {"verdict": _tpl(VERDICT_EXPR)}},
            {"variables": {"known": _tpl(KNOWN_EXPR), "newmeta": _tpl(META_NEW_EXPR)}},
            {"choose": [
                {"conditions": when("verdict in ('connect', 'disconnect')"), "sequence": write + [publish("trigger.payload")]},
                {"conditions": when("verdict == 'stale'"), "sequence": write + [publish(HEAD_PAYLOAD_EXPR)]},
                {"conditions": when("verdict == 'replay'"), "sequence": [publish(HEAD_PAYLOAD_EXPR)]},
            ]},
        ],
    }


def _uid(name):
    return "tesla_" + name.lower().replace(" ", "_")


def _q(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render(vin):
    base = f"tesla/{vin}/v/"
    link = f"tesla/{vin}/{LINK_TOPIC}"
    auto = json.dumps([link_automation(vin)], indent=2, ensure_ascii=False)
    out = ["# Generated by services/tesla_fleet_telemetry/ha_entities.py, ⛔ do not edit; topic tesla/<VIN>/v/<field>.",
           f"# {LINK_TOPIC}: online state of the latest ConnectionId only; door availability and Connectivity follow it.",
           "input_text:", f"  {LINK_ID.split('.')[1]}:", '    name: "Tesla Connection Id"', "    max: 255",
           f"  {META_ID.split('.')[1]}:", '    name: "Tesla Connection Meta"', "    max: 255",
           "automation:"] + ["  " + ln for ln in auto.splitlines()] + ["mqtt:", "  sensor:"]
    for f, name, unit, dc, sc, nd, mult in NUMERIC:
        expr = "value | float(none)" + ("" if mult == 1 else f" * {mult}")
        out += [f'    - name: "Tesla {name}"', f"      unique_id: {_uid(name)}", f'      state_topic: "{base}{f}"',
                f"      value_template: {_q('{{ (' + expr + ') | round(' + str(nd) + ') if value not in [\"null\",\"\"] else none }}')}"]
        if unit:
            out.append(f"      unit_of_measurement: {_q(unit)}")
        if dc:
            out.append(f"      device_class: {dc}")
        out.append(f"      state_class: {sc}")
    for f, name, axle in TIRES:
        rcp = RCP[axle]
        attr = (_TIRE_V + "{{ {'bar': v, 'recommended_bar': " + str(rcp) + ", 'recommended_psi': " + str(round(rcp * PSI_PER_BAR, 1))
                + ", 'recommended_source': '" + RCP_SOURCE + "'} | tojson }}")
        out += [f'    - name: "Tesla {name}"', f"      unique_id: {_uid(name)}", f'      state_topic: "{base}{f}"',
                f"      value_template: {_q(_TIRE_V + '{{ (v * ' + str(PSI_PER_BAR) + ') | round(1) if v is number else none }}')}",
                '      unit_of_measurement: "psi"', "      device_class: pressure", "      state_class: measurement",
                f'      json_attributes_topic: "{base}{f}"', f"      json_attributes_template: {_q(attr)}"]
    for f, name, prefix in TEXT:
        tpl = ("{% set v = value | from_json(none) %}{{ (v | trim" + (f" | replace('{prefix}', '')" if prefix else "")
               + ") if v is string and (v | trim) != '' else none }}")
        out += [f'    - name: "Tesla {name}"', f"      unique_id: {_uid(name)}", f'      state_topic: "{base}{f}"',
                f"      value_template: {_q(tpl)}"]
    for f, name in LOCATION:
        out += [f'    - name: "Tesla {name}"', f"      unique_id: {_uid(name)}", f'      state_topic: "{base}{f}"',
                f"      value_template: {_q(_LOC_STATE)}", f'      json_attributes_topic: "{base}{f}"',
                f"      json_attributes_template: {_q(_LOC_ATTR)}"]
    out.append("  binary_sensor:")
    # Car online / asleep: follow LINK_TOPIC from link_automation (latest connection only), ⛔ not raw connectivity
    out += ['    - name: "Tesla Connectivity"', "      unique_id: tesla_connectivity", '      device_class: connectivity',
            f'      state_topic: "{link}"', f"      value_template: {_q(CONN_TPL)}", f'      json_attributes_topic: "{link}"']
    for f, name, dc, tpl in BINARY:
        out += [f'    - name: "Tesla {name}"', f"      unique_id: {_uid(name)}", f'      state_topic: "{base}{f}"']
        if f in STALE_GUARDED:  # door state may be stale after the car disconnects (the last close may not have been sent) → unavailable, never silently showing "open"
            out += [f'      availability_topic: "{link}"', f"      availability_template: {_q(CONN_TPL)}",
                    '      payload_available: "ON"', '      payload_not_available: "OFF"']
        if tpl:
            out.append(f"      value_template: {_q(tpl)}")
        else:
            out += ['      payload_on: "true"', '      payload_off: "false"']
        if dc and dc != "lock_inverted":
            out.append(f"      device_class: {dc}")
    return "\n".join(out) + "\n"


def display_units():
    """Entities whose display unit must be pinned in HA's entity registry {MQTT unique_id: unit} (tire pressure: otherwise HA's metric system shows psi as kPa).
    unique_id rather than entity_id: HA finds the real entity by unique_id, so renamed entities / taken default ids are never mis-edited."""
    return {_uid(name): "psi" for _, name, _ in TIRES}


if __name__ == "__main__":
    if sys.argv[1:] == ["--display-units"]:
        print(" ".join(f"{e}={u}" for e, u in display_units().items()))
    else:
        sys.stdout.write(render(sys.argv[1]))
