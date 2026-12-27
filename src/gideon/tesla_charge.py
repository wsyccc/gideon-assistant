# -*- coding: utf-8 -*-
"""Charge reminders: push once on plug-in (where, ETA to full, whether this charger bills / how / unplug-by time),
compute the unplug reminder from ChargePoint pricing read via the API (10 minutes before free parking ends), notify when
full, and push a summary after unplugging (duration, energy, amount paid on ChargePoint). Non-ChargePoint sessions (no active
session in the ChargePoint account) get no unplug nudges. Design doc: `docs/design/tesla-charge-remind.md`.

- Plug / unplug detection reads HA only (entities pushed by fleet-telemetry, via `ha.call` -> read-only ops in
  `node/ha_api.py`); never wakes the car or sends commands.
- Session = plug-in to unplug, recomputed every tick from HA state history (`scan`), NOT from "what the last tick saw":
  missed cron runs, server restarts and paused charging don't shift the start. Unplug = `charging_state` becomes
  Disconnected **or** the charge port closes (observed: the port closes first).
- ChargePoint is read-only (`gideon.chargepoint`, never start / stop); unreadable -> fall back to the fixed 3-hour rule
  (warn / overdue) and say so.
- Unplugged and quickly re-plugged (telemetry reports every 5 min, so no Disconnected may show up): the ChargePoint session id changed / the car's
  session energy counter reset -> split into two parts (`apply_splits` / `cp_replug`; the old one gets its summary, the new one is timed afresh); ⛔ never split on Stopped -> Charging alone.
- What was sent is persisted to `~/.local/state/gideon/tesla-charge/state.json` (keyed by plug-in time); record
  `sending` before pushing. The push
  request_id is derived from plug-in time + message kind, with executor idempotency as backstop: each message is sent
  once per session, and an unknown result is never resent.
- Echo announcements: unplug / cpover are also read out in English on the studio Echo via the executor's
  `ha.echo_announce`. After cpover, repeat every
  `cpover_repeat_min` minutes until unplug or the ChargePoint session is done, at most `cpover_repeat_max` times; each
  slot is tried once
  (persist `sending` first; request_id = plug-in time + slot). Echo offline -> don't switch speakers; the push notes it.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import sys
import tomllib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import chargepoint as CP
from .timeutil import home_tz

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config" / "tesla_charge.toml"
CATEGORY = "tesla.charge"

CHARGING_STATE = "sensor.tesla_charging_state"
PORT_OPEN = "binary_sensor.tesla_charge_port_open"
BATTERY = "sensor.tesla_battery_level"
POWER = "sensor.tesla_charging_power"
LIMIT = "sensor.tesla_charge_limit"
TTF = "sensor.tesla_time_to_full_charge"        # hours; only trustworthy when power > 0 (reports 0 when not charging)
PACK = "sensor.tesla_full_pack_energy"          # kWh
ENERGY = "sensor.tesla_charge_session_energy"   # kWh added this session (AC; the car's ACChargingEnergyIn, starts from 0 on each new charge)
HOME = "binary_sensor.tesla_located_at_home"

#: charging_state values that mean "plugged in" (Tesla ChargeState enum); Disconnected = unplugged; unknown / unavailable are not signals.
PLUGGED = frozenset({"NoPower", "Starting", "Charging", "Stopped", "Complete"})
UNPLUGGED = "Disconnected"

MAX_SEND_ATTEMPTS = 3          # push failed (before side effect): retry up to 3 attempts; unknown is never resent
HA_FAIL_EXIT_AFTER = 5         # exit non-zero only after this many consecutive HA read failures (for service-health); ignore blips
KEEP_DAYS = 2
HELD_MAX = timedelta(minutes=10)   # a plugged-in state arriving up to this long before port-on still counts (telemetry interval 5 min x 2)
ENERGY_RESET_DROP = 0.1        # kWh: the session energy counter dropping this much below the previous reading = reset = the car started a new charge
WOBBLE_WATCH = timedelta(minutes=15)   # after entering Stopped / resuming, re-read ChargePoint every tick for this long to catch "unplugged and quickly re-plugged"


@dataclass(frozen=True)
class Cfg:
    warn_after_min: int = 170
    overdue_after_min: int = 180
    give_up_after_min: int = 240
    lookback_hours: int = 6
    stale_note_min: int = 20
    cp_enabled: int = 1          # 0 = don't read ChargePoint; pure fixed 3-hour behaviour (no plug / full / summary pushes)
    cp_wait_min: int = 4         # after plug-in, wait this long for a ChargePoint session before deciding "not ChargePoint"
    cp_poll_min: int = 10        # re-read an identified session this often
    cp_keepalive_min: int = 25   # when not charging, refresh the rolling token this often (it expires if idle too long)
    unplug_lead_min: int = 10    # nudge to unplug this many minutes before free parking ends
    plug_late_max_min: int = 60  # sessions identified later than this after plug-in get no "plugged in" push
    summary_wait_min: int = 30   # after unplug, wait this long for ChargePoint to settle, then summarize what was read
    summary_max_min: int = 120   # unplugged longer than this without a summary: skip it
    echo_enabled: int = 1        # 0 = no Echo announcements (push only)
    cpover_repeat_min: int = 15  # after the free period, repeat on Echo every N minutes
    cpover_repeat_max: int = 6   # max repeats after the free period (excluding the on-time one)


def load_cfg(path: Path = CONFIG) -> Cfg:
    d = tomllib.loads(path.read_text(encoding="utf-8"))
    cfg = Cfg(**{k: int(d[k]) for k in Cfg.__dataclass_fields__ if k in d})
    if not 0 < cfg.warn_after_min < cfg.overdue_after_min < cfg.give_up_after_min < cfg.lookback_hours * 60:
        raise ValueError(f"tesla_charge.toml durations must satisfy 0 < warn < overdue < give_up < lookback: {cfg}")
    if not (0 < cfg.cp_wait_min < cfg.plug_late_max_min and 0 < cfg.unplug_lead_min < 60
            and 0 < cfg.summary_wait_min < cfg.summary_max_min and cfg.cp_poll_min > 0 and cfg.cp_keepalive_min > 0
            and cfg.cpover_repeat_min > 0 and 0 <= cfg.cpover_repeat_max <= 12):
        raise ValueError(f"tesla_charge.toml ChargePoint durations are invalid: {cfg}")
    return cfg


def state_path() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "tesla-charge" / "state.json"


def _ts(s: str) -> datetime:
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def find_session(history: dict[str, list[dict]], window_start: datetime) -> dict | None:
    """The current plugged-in session (see `scan`); None when unplugged."""
    cur = scan(history, window_start)["current"]
    return {"start": cur["start"], "clamped": cur["clamped"]} if cur else None


def scan(history: dict[str, list[dict]], window_start: datetime) -> dict:
    """-> {"current": current session | None, "ended": [unplugged within window {"start","end","clamped"}...], "cs": latest charging_state}.

    Identify "the current session" from HA state history: {"start": datetime, "clamped": bool}, or None when unplugged.

    - Start = first plugged-in charging_state after an unplug (NoPower / Starting / Charging / ...); Stopped then
      Charging mid-session is not a new session.
    - End = charging_state becomes Disconnected, or the charge port closes (off). Plugged-in states arriving while the
      port is closed don't open a session (late telemetry).
    - clamped: start == window start (HA's first row is a snapshot at the window start), i.e. the real plug-in is
      older than the window; callers treat it as too old.
    unknown / unavailable neither start nor end a session (they appear on HA restarts / MQTT reconnects).
    """
    events = [(_ts(r["at"]), 0, "cs", r.get("state")) for r in history.get(CHARGING_STATE, []) if r.get("at")]
    # Port changes at the same timestamp sort first: plug-in only counts once the port is open; port-close ends first
    events += [(_ts(r["at"]), -1, "port", r.get("state")) for r in history.get(PORT_OPEN, []) if r.get("at")]
    events += [(_ts(r["at"]), 1, "en", r.get("state")) for r in history.get(ENERGY, []) if r.get("at")]
    events.sort(key=lambda e: (e[0], e[1]))
    session: dict | None = None
    port_off = False
    held: datetime | None = None    # plugged-in state that arrived while the port was closed (telemetry is async)
    cs_now: str | None = None       # latest meaningful charging_state (unknown / unavailable don't overwrite)
    cs_at: datetime | None = None   # its time
    ended: list[dict] = []

    def opened(start: datetime, **kw) -> dict:
        return {"start": start, "clamped": start <= window_start, "resets": [], "wobble": None, "en_last": None, **kw}

    def closed(sess: dict, end: datetime) -> dict:
        return {"start": sess["start"], "end": end, "clamped": sess["clamped"], "resets": sess["resets"]}

    for at, _, src, st in events:
        if src == "en":
            # session energy counter (the car's ACChargingEnergyIn): only grows within a session; a drop = the car started a new charge.
            # only looked at while plugged in; ignored within HELD_MAX of the session start / last reset (a new session's first reading may still be the old value)
            v = _num(st)
            if v is None or session is None:
                continue
            last = session["en_last"]
            base = session["resets"][-1]["at"] if session["resets"] else session["start"]
            if last is not None and v < last[1] - ENERGY_RESET_DROP and at - base > HELD_MAX:
                session["resets"].append({"at": at.replace(microsecond=0), "prev": last[0]})
            session["en_last"] = (at, v)
            continue
        if src == "port":
            if st == "off":
                port_off = True
                if session:
                    ended.append(closed(session, at))
                session = None
                held = None
            elif st == "on":
                port_off = False
                if session is None and cs_now in PLUGGED:
                    # Port opened while charging_state is already plugged-in (may never change again in history): infer plug-in.
                    # Trust the earlier state's timestamp only if it is close to port-open (<= HELD_MAX); else count from port-open
                    start = held if held is not None and at - held <= HELD_MAX else at
                    session = opened(start, port_on=at)
                held = None
            continue
        prev_cs = cs_now
        if st in PLUGGED or st == UNPLUGGED:
            cs_now, cs_at = st, at
        if st == UNPLUGGED:
            if session and session.get("port_on") and not port_off and at - session["port_on"] <= HELD_MAX:
                continue   # Disconnected right after an inferred session while the port is open: likely a late event from the previous unplug
            if session:
                ended.append(closed(session, at))
            session = None
            held = None
        elif st in PLUGGED and session is None:
            if port_off:
                held = held or at
            else:
                session = opened(at)
        elif st in PLUGGED and (st == "Stopped") != (prev_cs == "Stopped"):
            # entering Stopped / resuming from Stopped: maybe just a pause, maybe unplugged (or unplugged and quickly re-plugged) with telemetry not yet reporting Disconnected
            session["wobble"] = at
    cur = None
    if session:
        cur = {"start": session["start"], "clamped": session["clamped"], "resets": session["resets"],
               "wobble": session["wobble"]}
    return {"current": cur, "ended": ended, "cs": cs_now, "cs_at": cs_at}


def _key(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def apply_splits(sc: dict, st: dict) -> None:
    """Split "one plug-in that actually changed sessions": telemetry reports about every 5 min, so a quick re-plug shows no Disconnected in between.
    Split point = the new session's start, recorded in `st["splits"]` (ISO times, not keyed by the original plug-in time: it moves as the 6-hour window slides).
    Sources: the car's session energy counter reset (`scan` resets), the ChargePoint session id changed (`_tick` via `add_split`); once recorded they never change,
    a newly found point within ≤ HELD_MAX of a recorded one is the same. ⛔ Never split on Stopped → Charging alone.
    Result: a split point inside a plug-in (ended / current) cuts it into parts; `sc["current"]["start"]` becomes the last part's start (`is_split`),
    earlier parts go into `sc["ended"]` (ended by a split: `split=True`; the last part ended by a real unplug: False).
    A split point after an ended session and ≤ HELD_MAX from the current one's HA start (ChargePoint noticed first, HA reported the re-plug later) → the current one takes that point as its start,
    no separate part. A new part does not carry over the pre-split charging_state (that belongs to the old part)."""
    known = sorted(_ts(x) for x in st.get("splits", []))
    cur = sc["current"]
    for sess in sc["ended"] + ([cur] if cur else []):
        for r in sess.get("resets", []):
            if all(abs((r["at"] - k).total_seconds()) > HELD_MAX.total_seconds() for k in known):
                known = sorted(known + [r["at"]])
    st["splits"] = [_key(k) for k in known]

    def inside(e: dict, k: datetime) -> bool:
        # a split point in the last HELD_MAX of an unplugged session = that unplug's late HA record (ChargePoint saw the new session first, HA logged port off later): do not split inside it
        return e["start"] < k < e["end"] - HELD_MAX

    out: list[dict] = []
    for e in sc["ended"]:
        pts = [e["start"]] + [k for k in known if inside(e, k)] + [e["end"]]
        for i, (a, b) in enumerate(zip(pts, pts[1:])):
            out.append({"start": a, "end": b, "clamped": e["clamped"] if i == 0 else False, "split": i < len(pts) - 2})
    if cur:
        start = cur["start"]
        orphan = [k for k in known if start - HELD_MAX <= k < start and not any(inside(e, k) for e in sc["ended"])]
        snapped = bool(orphan)
        if snapped:
            start = max(orphan)
        pts = [start] + [k for k in known if k > start]
        for a, b in zip(pts, pts[1:]):
            out.append({"start": a, "end": b, "clamped": cur["clamped"] if a == cur["start"] else False, "split": True})
        if snapped or len(pts) > 1:
            cur["start"], cur["clamped"], cur["is_split"] = pts[-1], False, True
            if sc.get("cs_at") is not None and sc["cs_at"] < cur["start"]:
                sc["cs"] = None
            if cur.get("wobble") is not None and cur["wobble"] < cur["start"]:
                cur["wobble"] = None
    sc["ended"] = out


def add_split(st: dict, at: datetime) -> bool:
    """ChargePoint session id changed: record a split point (the new session's start); same time already recorded → False."""
    at = at.replace(microsecond=0)
    known = [_ts(x) for x in st.get("splits", [])]
    if at in known:
        return False
    st["splits"] = [_key(k) for k in sorted(known + [at])]
    return True


def act_start(act: dict, details: dict) -> datetime | None:
    """Start of ChargePoint's active session: the start from `user_status`, else the session detail's start_time (ms)."""
    start = act.get("start")
    if not start and (details.get(act["session_id"]) or {}).get("start_time"):
        return datetime.fromtimestamp(details[act["session_id"]]["start_time"] / 1000, timezone.utc)
    return _ts(start) if start else None


def cp_replug(rec: dict, act: dict | None, details: dict, session: dict) -> datetime | None:
    """ChargePoint's active session id ≠ the id recorded for this part, and it started after this plug-in → the new session's start; otherwise None."""
    old = rec.get("cp") or {}
    if rec.get("mode") != "cp" or not act or not old.get("session_id") or str(act.get("session_id")) == str(old["session_id"]):
        return None
    t = act_start(act, details)
    if t is None:
        return None
    return t if t > session["start"] and (not old.get("start") or t > _ts(old["start"])) else None


def due(session: dict | None, now: datetime, cfg: Cfg, sent: dict) -> str | None:
    """Which message is due this tick: "warn" (2h50m) / "overdue" (3h) / None. Anything sent (any non-failed result) is
    not resent; nothing after give_up; past 3h without a warn, send only overdue (never both back to back)."""
    if not session or session["clamped"]:
        return None
    mins = (now - session["start"]).total_seconds() / 60
    if mins >= cfg.give_up_after_min:
        return None
    kind = "overdue" if mins >= cfg.overdue_after_min else "warn" if mins >= cfg.warn_after_min else None
    if kind is None:
        return None
    rec = sent.get(kind) or {}
    if rec.get("status") and (rec["status"] != "failed" or rec.get("attempts", 0) >= MAX_SEND_ATTEMPTS):
        return None
    return kind


def _dur(mins: float) -> str:
    """Duration for family-facing text (Chinese by design)."""
    m = int(mins)
    return f"{m // 60} 小时 {m % 60} 分" if m >= 60 else f"{m} 分钟"


def _num(s) -> float | None:
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def message(kind: str, start: datetime, now: datetime, cur: dict[str, dict], cfg: Cfg) -> tuple[str, str]:
    """Family-facing text (Chinese by design): plug-in time, elapsed, battery / power, go unplug.
    cur = {entity_id: slim_state} (missing if unreadable)."""
    mins = (now - start).total_seconds() / 60
    left = cfg.overdue_after_min - mins
    plug = start.astimezone(home_tz()).strftime("%H:%M")
    bits = []
    bat = _num((cur.get(BATTERY) or {}).get("state"))
    if bat is not None:
        bits.append(f"电量 {bat:.0f}%")
    pw = _num((cur.get(POWER) or {}).get("state"))
    if pw is not None:
        bits.append(f"功率 {pw:.1f} kW" if pw > 0 else "已停充(功率 0),枪还插着")
    seen = [_ts(s["last_updated"]) for s in cur.values() if s and s.get("last_updated")]
    stale = (now - max(seen)).total_seconds() / 60 if seen else None
    if stale is not None and stale >= cfg.stale_note_min:
        bits.append(f"车 {int(stale)} 分钟没上报,可能已经拔了")
    info = (";" + ",".join(bits)) if bits else ""
    if kind == "warn":
        title = "充电快 3 小时了,去拔枪"
        body = (f"{plug} 插的枪,已经 {_dur(mins)}{info}。ChargePoint 限时 3 小时,"
                f"还剩约 {max(math.ceil(left), 0)} 分钟,去拔枪吧。")
    else:
        title = "充电已满 3 小时,还没拔枪"
        body = f"{plug} 插的枪,已经 {_dur(mins)}{info}。ChargePoint 3 小时限时已到,尽快去拔。"
    return title, body


def _load(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(p: Path, d: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _stamp(key: str) -> str:
    return key.replace(":", "").replace("-", "").replace("+", "p")[:15]


def request_id(key: str, kind: str, attempt: int) -> str:
    return f"tesla-charge-{kind}-{_stamp(key)}" + (f"-r{attempt}" if attempt > 1 else "")


def tick(ha_call: Callable[[dict], dict], push: Callable[..., str], now: datetime, cfg: Cfg,
         spath: Path, log: Callable[[str], None] = print, cp=None, say=None) -> int:
    """Run one tick under a lock; if the previous tick is still running (slow HA / push, cron overlap) skip, never
    read-modify-write the state file concurrently."""
    spath.parent.mkdir(parents=True, exist_ok=True)
    with (spath.parent / "tick.lock").open("w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("previous tick still running, skipping")
            return 0
        return _tick(ha_call, push, now, cfg, spath, log, cp, say)


def _sendable(rec: dict, kind: str) -> bool:
    """Still sendable: never sent, or last attempt failed and under the retry cap; sending / unknown / succeeded are final."""
    r = rec.get(kind) or {}
    return not r.get("status") or (r["status"] == "failed" and r.get("attempts", 0) < MAX_SEND_ATTEMPTS)


def _send(push: Callable[..., str], st: dict, spath: Path, rec: dict, key: str, kind: str, title: str, body: str,
          now: datetime, log: Callable[[str], None]) -> str:
    """Send one message: persist `sending`, then push; a crash records unknown (never resent); failed retries next tick with a new request_id."""
    attempt = int((rec.get(kind) or {}).get("attempts", 0)) + 1
    rid = request_id(key, kind, attempt)
    rec[kind] = {"status": "sending", "attempts": attempt, "request_id": rid, "at": now.isoformat(timespec="seconds")}
    _save(spath, st)
    try:
        status = push(title, body, CATEGORY, rid)
    except Exception as e:  # push crashed, result unknown: record unknown, don't resend
        status = "unknown"
        log(f"push raised: {type(e).__name__} {str(e)[:200]}")
    rec[kind]["status"] = status
    _save(spath, st)
    log(f"session {key} sent {kind}: {status} ({rid})")
    return status


# Notes appended to the family-facing push (Chinese by design).
SAY_NOTE = {"offline": "Echo 不在线,没播。", "failed": "Echo 播报失败,没播。", "rejected": "Echo 播报没执行,没播。"}


def say_text(kind: str, rec: dict, now: datetime) -> str:
    """Short English sentence for Echo (Alexa does not speak Mandarin; English announcements verified audible).
    ChargePoint's free part is parking (park_rate is an hourly idle fee); never say "free charging"."""
    if kind == "warn":      # fixed 3-hour rule (ChargePoint pricing incomplete / unreadable): nearly 3 hours
        return "Your car has been charging at the charger for almost 3 hours. Please unplug."
    if kind == "overdue":
        return "The 3 hour limit at the charger has been reached. Please unplug."
    if kind == "unplug":
        left = max(math.ceil((_free_end(rec) - now).total_seconds() / 60), 1)
        return f"Your car's free parking time at the charger ends in {left} minutes. Please unplug."
    price = _price(rec)
    rate, cur = price.get("park_rate"), str(price.get("currency") or "")
    pay = (f" You are now paying {rate:g} dollars per hour." if rate and cur in ("CAD", "USD") else "")
    return f"Free parking time at the charger is over.{pay} Please unplug."


def cpover_slot(fe: datetime, now: datetime, rec: dict, cfg: Cfg) -> int | None:
    """Which post-free-period slot to announce (0 = the on-time one, 1..max = repeats); None if nothing is due.
    None when the ChargePoint session is done / over the cap / this or a later slot was already tried / less than
    repeat_min - 2 minutes since the last announcement. Missed old slots are not replayed; only the current one."""
    if now < fe or ((rec.get("cp") or {}).get("detail") or {}).get("current_charging") == "done":
        return None
    i = int((now - fe).total_seconds() // (cfg.cpover_repeat_min * 60))
    box = (rec.get("say") or {}).get("cpover") or {}
    done = [int(k) for k in box]
    if i > cfg.cpover_repeat_max or (done and max(done) >= i):
        return None
    # At least repeat_min - 2 minutes since the last actual announcement (2-minute cron jitter): if the first one was delayed, don't fire the next immediately
    if done and now - _ts(box[str(max(done))]["at"]) < timedelta(minutes=cfg.cpover_repeat_min - 2):
        return None
    return i


def _say(say: Callable[[str, str], str], st: dict, spath: Path, rec: dict, key: str, kind: str, slot: int | None,
         text: str, now: datetime, log: Callable[[str], None]) -> str:
    """Announce one slot: persist `sending`, then call; a crash records unknown; each slot is tried once (the next slot comes 15 minutes later)."""
    rid = f"tesla-charge-say-{kind}-{_stamp(key)}" + (f"-n{slot}" if slot is not None else "")
    box = rec.setdefault("say", {})
    entry = {"status": "sending", "request_id": rid, "at": now.isoformat(timespec="seconds")}
    if slot is None:
        box[kind] = entry
    else:
        box.setdefault(kind, {})[str(slot)] = entry
    _save(spath, st)
    try:
        status = say(text, rid)
    except Exception as e:  # announcement crashed, result unknown: record unknown, don't replay
        status = "unknown"
        log(f"Echo announce raised: {type(e).__name__} {str(e)[:200]}")
    entry["status"] = status
    _save(spath, st)
    log(f"session {key} Echo {kind}{'' if slot is None else f'#{slot}'}: {status} ({rid})")
    return status


def _fixed_remind(say, push, st: dict, spath: Path, rec: dict, key: str, session: dict, now: datetime,
                  cfg: Cfg, cur, log) -> None:
    """Unplug reminders of the fixed 3-hour rule (warn 2h50m / overdue 3h): push + English announcement on Echo at the same time.
    The announcement follows the unplug convention: each kind is tried once (persist sending first; request_id = plug-in time + kind),
    Echo offline / failed → the push says it was not announced; reads the persisted result, so an earlier tick that announced without pushing is noted too."""
    kind = due(session, now, cfg, rec)
    if not kind:
        return
    if say and cfg.echo_enabled and kind not in (rec.get("say") or {}):
        _say(say, st, spath, rec, key, kind, None, say_text(kind, rec, now), now, log)
    said = ((rec.get("say") or {}).get(kind) or {}).get("status")
    t, b = message(kind, session["start"], now, {e: cur.get(e) for e in (BATTERY, POWER)}, cfg)
    _send(push, st, spath, rec, key, kind, t, b + SAY_NOTE.get(said or "", ""), now, log)


class _Cur:
    """Current values read on demand this tick (each entity at most once; unreadable = missing, still send with one line fewer)."""

    def __init__(self, ha_call: Callable[[dict], dict], log: Callable[[str], None]):
        self.ha_call, self.log, self.d = ha_call, log, {}

    def get(self, eid: str) -> dict:
        if eid not in self.d:
            try:
                self.d[eid] = self.ha_call({"op": "state", "entity_id": eid})["state"] or {}
            except Exception as e:  # remind anyway even if this value is unreadable
                self.log(f"read {eid} failed: {type(e).__name__}")
                self.d[eid] = {}
        return self.d[eid]

    def num(self, eid: str) -> float | None:
        return _num(self.get(eid).get("state"))

    def all(self) -> dict[str, dict]:
        return {k: v for k, v in self.d.items() if v}


class _NoCur:
    """For the summary of a part split off earlier: current battery / session energy belong to the new part, do not use them as this part's end values."""

    def num(self, eid: str) -> float | None:
        return None


def _hm(t: datetime) -> str:
    return t.astimezone(home_tz()).strftime("%H:%M")


def eta_full(cur: _Cur, now: datetime) -> tuple[datetime | None, str]:
    """ETA to full + basis. With power > 0 prefer Tesla telemetry's time-to-full; else (limit - SoC) x pack capacity / measured power;
    at limit / power 0 / unreadable -> (None, reason). Reason strings are family-facing (Chinese by design)."""
    soc, lim, pw = cur.num(BATTERY), cur.num(LIMIT), cur.num(POWER)
    if soc is not None and lim is not None and soc >= lim:
        return None, f"电量 {soc:.0f}% 已到上限 {lim:.0f}%"
    if pw is None or pw <= 0:
        return None, "还没开始充 / 已停充,预计不了"
    ttf = cur.num(TTF)
    if ttf is not None and ttf > 0:
        return now + timedelta(hours=ttf), f"Tesla 估算还要 {_dur(ttf * 60)}"
    pack = cur.num(PACK)
    if soc is not None and lim is not None and pack:
        h = (lim - soc) / 100 * pack / pw
        return now + timedelta(hours=h), f"按 ({lim:.0f}% − {soc:.0f}%) × {pack:.0f} kWh ÷ {pw:.1f} kW 算"
    return None, "电量 / 上限读不到,预计不了"


def _status_line(cur: _Cur) -> str:
    bits = []
    soc, lim, pw = cur.num(BATTERY), cur.num(LIMIT), cur.num(POWER)
    if soc is not None:
        bits.append(f"电量 {soc:.0f}%" + (f"(上限 {lim:.0f}%)" if lim is not None else ""))
    if pw is not None:
        bits.append(f"功率 {pw:.1f} kW" if pw > 0 else "功率 0")
    return ",".join(bits)


def _stale(cur: _Cur, now: datetime, cfg: Cfg) -> str:
    seen = [_ts(s["last_updated"]) for s in cur.all().values() if s.get("last_updated")]
    stale = (now - max(seen)).total_seconds() / 60 if seen else None
    return f"(车 {int(stale)} 分钟没上报,可能已经拔了)" if stale is not None and stale >= cfg.stale_note_min else ""


def _cp_where(c: dict) -> str:
    d = c.get("detail") or {}
    name = d.get("company_name") or d.get("device_name") or f"桩 {c.get('device_id') or '?'}"
    addr = ", ".join(x for x in (d.get("address1"), d.get("city")) if x)
    return f"ChargePoint · {name}" + (f"({addr})" if addr else "")


# Family-facing message text from here to auth_msg (Chinese by design).
def _cp_err_text(kind: str | None, err: str | None) -> str:
    return {"captcha": "登录被 ChargePoint 验证码拦了", "blocked": "登录失效、自动重登在退避中",
            "login": "账号密码登录失败", "nocreds": "秘密表里没有 ChargePoint 账号",
            "auth": "登录失效", "net": "网络不通", "http": "接口报错", "parse": "接口返回读不懂"}.get(
        kind or "", f"读不到({(err or '')[:60]})")


def _price(rec: dict) -> dict:
    return ((rec.get("cp") or {}).get("price")) or {"ok": False, "unknown": ["计价没读到"]}


def _free_end(rec: dict) -> datetime | None:
    c = rec.get("cp") or {}
    return CP.free_until(_price(rec), _ts(c["start"])) if c.get("start") else None


def plug_msg(rec: dict, session: dict, now: datetime, cur: _Cur, cfg: Cfg) -> tuple[str, str]:
    """First message on plug-in (or a late one when the ChargePoint session shows up): where, battery / power, ETA,
    billing, unplug-by time."""
    mode = rec["mode"]
    eta, basis = eta_full(cur, now)
    eta_txt = f"预计 {_hm(eta)} 充满({basis})" if eta else basis
    line2 = ";".join(x for x in (_status_line(cur), eta_txt) if x)
    plug = _hm(session["start"])
    if mode == "cp":
        c = rec["cp"]
        price = _price(rec)
        fe = _free_end(rec)
        head = f"{plug} 插的枪,{_cp_where(c)},ChargePoint 会话 {_hm(_ts(c['start']))} 开始。"
        fee = f"收费:{CP.describe(price)}。"
        if fe:
            charge_h = max((eta - now).total_seconds() / 3600, 0) if eta else None
            sess_h = (now - _ts(c["start"])).total_seconds() / 3600
            charged_h = (_num((c.get("detail") or {}).get("charging_time")) or 0) / 3.6e6
            est = CP.estimate(price, charged_h + charge_h, sess_h + charge_h) if charge_h is not None else None
            tail = f"{_hm(fe)} 前拔不额外收费,我 {_hm(fe - timedelta(minutes=cfg.unplug_lead_min))} 提醒你去拔。"
            if eta and eta > fe:
                tail += f"预计充满晚于免费期,{_hm(fe)} 后每小时 {price['park_rate']:g} {price['currency']}。"
            elif est is not None:
                tail += f"按预计充满后就拔,这次约 {est:.2f} {price['currency']}。"
            return f"插枪了:ChargePoint,{_hm(fe)} 前拔不额外收费", "\n".join((head, line2, fee + tail))
        if price.get("ok"):
            return ("插枪了:ChargePoint,停多久都不另收费",
                    "\n".join((head, line2, fee + "没有超时占位费,不催拔;充满告诉你。")))
        warn_at = session["start"] + timedelta(minutes=cfg.warn_after_min)
        return ("插枪了:ChargePoint(计价没读全,按 3 小时提醒)",
                "\n".join((head, line2, fee + f"计价没读全,拔枪按固定 3 小时规则:{_hm(warn_at)} 提醒你。")))
    if mode == "other":
        home = cur.get(HOME).get("state")
        where = "车在家" if home == "on" else "车不在家" if home == "off" else ""
        return ("插枪了:不是 ChargePoint 桩",
                "\n".join((f"{plug} 插的枪" + (f"({where})" if where else "") + ",ChargePoint 账号里没有进行中的会话,"
                           "当家充 / 其它桩。", line2, "只在充满时告诉你,不催拔枪。")))
    warn_at = session["start"] + timedelta(minutes=cfg.warn_after_min)
    why = _cp_err_text(rec.get("cp_err_kind"), rec.get("cp_err"))
    return ("插枪了(ChargePoint 读不到,按 3 小时提醒)",
            "\n".join((f"{plug} 插的枪。", line2,
                       f"ChargePoint {why},不知道是不是 ChargePoint 桩、怎么收费;拔枪按固定 3 小时规则:{_hm(warn_at)} 提醒你。")))


def unplug_msg(kind: str, rec: dict, now: datetime, cur: _Cur, cfg: Cfg) -> tuple[str, str]:
    price, fe, c = _price(rec), _free_end(rec), rec["cp"]
    paid = (c.get("detail") or {}).get("total_amount")
    so_far = f"到现在 App 记 {float(paid):.2f} {price['currency']}。" if _num(paid) is not None else ""
    eta, basis = eta_full(cur, now)
    full = f"预计 {_hm(eta)} 充满。" if eta else f"{basis}。"
    status = _status_line(cur)
    stale = _stale(cur, now, cfg)
    if kind == "unplug":
        left = max(math.ceil((fe - now).total_seconds() / 60), 0)
        return (f"{_hm(fe)} 前去拔枪(ChargePoint 免费期快到)",
                f"{_cp_where(c)}:免费停车 {_hm(fe)} 结束,还剩约 {left} 分钟,之后每小时 "
                f"{price['park_rate']:g} {price['currency']}。{status}{stale};{full}{so_far}")
    return ("ChargePoint 免费期已过,还没拔枪",
            f"{_cp_where(c)}:免费停车 {_hm(fe)} 已结束,现在起每小时 {price['park_rate']:g} {price['currency']},"
            f"尽快拔。{status}{stale}。{so_far}")


def full_msg(rec: dict, now: datetime, cur: _Cur, cfg: Cfg) -> tuple[str, str]:
    fe = _free_end(rec) if rec.get("mode") == "cp" else None
    status = _status_line(cur)
    if fe:
        tail = f"{_hm(fe)} 前拔不额外收费,我 {_hm(fe - timedelta(minutes=cfg.unplug_lead_min))} 再提醒你去拔。"
    elif rec.get("mode") == "cp" and _price(rec).get("ok"):
        tail = "这桩没有超时占位费,拔不拔随你。"
    elif rec.get("mode") == "other":
        tail = "不是 ChargePoint 桩,拔不拔随你。"
    else:
        tail = "拔枪仍按固定 3 小时规则提醒。"
    return "充满了", f"{status}。{tail}"


def summary_msg(rec: dict, end: datetime, start: datetime, cur: _Cur, final: bool) -> tuple[str, str]:
    mins = (end - start).total_seconds() / 60
    bits = [f"{_hm(start)}–{_hm(end)} 插了 {_dur(mins)}"]
    b0, b1 = _num(rec.get("battery_start")), cur.num(BATTERY)
    if b0 is not None and b1 is not None:
        bits.append(f"电量 {b0:.0f}% → {b1:.0f}%")
    c = rec.get("cp")
    if rec.get("mode") == "cp" and c:
        d = c.get("detail") or {}
        cur_code = d.get("currency_iso_code") or _price(rec).get("currency") or ""
        amt = _num(d.get("total_amount"))
        kwh = _num(d.get("energy_kwh"))
        ch = _num(d.get("charging_time"))
        if amt is not None:
            bits.append(f"ChargePoint {'实付' if final else '目前记'} {amt:.2f} {cur_code}"
                        + ("" if final else "(还没结算完,以 App 为准)"))
        else:
            bits.append("ChargePoint 费用没读到,看 App")
        extra = [f"充电 {_dur(ch / 60000)}" if ch else "", f"{kwh:.1f} 度" if kwh else ""]
        if any(extra):
            bits.append("、".join(x for x in extra if x))
        where = _cp_where(c)
    elif rec.get("mode") == "other":
        kwh = cur.num(ENERGY)
        if kwh:
            bits.append(f"充进 {kwh:.1f} 度(车记)")
        where = "非 ChargePoint 桩,没有费用记录"
    else:
        where = "ChargePoint 当时读不到,费用看 App"
    return "拔枪了:本次充电小结", f"{where}:" + ",".join(bits) + "。"


def auth_msg(kind: str) -> tuple[str, str]:
    steps = ("要你动手一次:电脑浏览器登录 driver.chargepoint.com → F12 → Application → Cookies → 复制 coulomb_sess 的值,"
             "存成一个文件,在 server 上运行 bin/gideon secret put chargepoint.coulomb_sess --from-file <那个文件>。"
             "存好后下一轮自动用上。")
    if kind == "nocreds":
        steps = "秘密表里没有 chargepoint.login(一行 JSON {\"username\": …, \"password\": …}),用秘密录入入口填上。"
    return ("ChargePoint 读不到了,充电提醒先按固定 3 小时",
            f"ChargePoint 那边:{_cp_err_text(kind, None)}。在修好之前,插枪只按固定 3 小时规则提醒拔枪、不知道费用。{steps}")


def _cp_poll(cp, sids: list[int], log: Callable[[str], None]) -> dict:
    """Poll ChargePoint once: -> {"ok", "active", "details": {sid: detail}} or {"ok": False, "kind", "err"}. Read-only."""
    snap: dict = {"ok": True, "active": None, "details": {}}
    try:
        snap["active"] = cp.user_status()
        want = list(dict.fromkeys(([snap["active"]["session_id"]] if snap["active"] else []) + sids))
        for sid in want:
            try:
                snap["details"][sid] = cp.session(sid)
            except CP.CPError as e:
                if e.kind in CP.NEEDS_ALEX or e.kind == "auth":
                    raise
                log(f"reading ChargePoint session {sid} failed: {e}")
    except CP.CPError as e:
        return {"ok": False, "kind": e.kind, "err": str(e)[:200]}
    except Exception as e:  # client bug / unexpected: treat as unreadable, never break the charge reminder
        return {"ok": False, "kind": "error", "err": f"{type(e).__name__} {str(e)[:150]}"}
    return snap


def _tick(ha_call: Callable[[dict], dict], push: Callable[..., str], now: datetime, cfg: Cfg,
          spath: Path, log: Callable[[str], None] = print, cp=None, say=None) -> int:
    """Run one tick; returns the exit code. ha_call(payload) -> ha_api result; push(title, body, category, request_id) -> status;
    cp = gideon.chargepoint.Client (None = don't read ChargePoint, pure fixed 3-hour behaviour);
    say(text, request_id) -> status (succeeded / failed / unknown / offline ...; None = don't announce)."""
    st = _load(spath)
    sessions: dict = st.setdefault("sessions", {})
    for k in [k for k in sessions if now - _ts(k) > timedelta(days=KEEP_DAYS)]:
        del sessions[k]
    if st.get("splits"):
        st["splits"] = [k for k in st["splits"] if now - _ts(k) <= timedelta(days=KEEP_DAYS)]
    window_start = now - timedelta(hours=cfg.lookback_hours)
    try:
        hist = ha_call({"op": "history", "entity_ids": [CHARGING_STATE, PORT_OPEN, ENERGY],
                        "start": window_start.isoformat(timespec="seconds"),
                        "end": now.isoformat(timespec="seconds")})["history"]
        missing = [e for e in (CHARGING_STATE, PORT_OPEN) if not hist.get(e)]
        if missing:   # HA always returns a window-start snapshot for existing entities; missing = entity gone / renamed, NOT "unplugged"
            raise LookupError(f"HA history has no {', '.join(missing)}")
    except Exception as e:  # count read failures; exit non-zero only after several consecutive ticks
        st["ha_fail"] = int(st.get("ha_fail", 0)) + 1
        _save(spath, st)
        log(f"reading HA history failed ({st['ha_fail']} in a row): {type(e).__name__} {str(e)[:200]}")
        return 1 if st["ha_fail"] >= HA_FAIL_EXIT_AFTER else 0
    st["ha_fail"] = 0
    sc = scan(hist, window_start)
    apply_splits(sc, st)     # quick re-plug (no Disconnected in between): counter reset / recorded split points → split into two parts
    session = sc["current"]
    cur = _Cur(ha_call, log)
    if cp is None:
        return _legacy(session, sessions, st, spath, cur, push, now, cfg, log, say)

    key = _key(session["start"]) if session else None
    rec = sessions.setdefault(key, {}) if session else None
    mins = (now - session["start"]).total_seconds() / 60 if session else 0.0
    # Unplugged sessions (including parts split off) that got a plug-in push and still lack a summary
    pend: list = []

    def add_pend(e: dict) -> None:
        k = _key(e["start"])
        r = sessions.get(k)
        if r and (r.get("plug") or {}).get("status") and _sendable(r, "summary") and not r.get("summary_skip"):
            if (now - e["end"]).total_seconds() / 60 > cfg.summary_max_min:
                r["summary_skip"] = True
            else:
                pend.append((k, r, e))

    for e in sc["ended"]:
        add_pend(e)

    # ---- Read ChargePoint (read-only; only as often as needed) ----
    cpst = st.setdefault("cp", {})
    last = _ts(cpst["last_call"]) if cpst.get("last_call") else None
    since = (now - last).total_seconds() / 60 if last else 1e9
    live = session is not None and not session["clamped"]
    urgent = live and (rec.get("mode") in (None, "fallback") or (rec.get("mode") == "other" and mins < 30))
    # just stopped / resumed: maybe unplugged (and quickly re-plugged) with Disconnected missed by telemetry; re-read ChargePoint to see whether the session id changed
    urgent = urgent or bool(live and session.get("wobble") and now - session["wobble"] <= WOBBLE_WATCH)
    # A cpover repeat slot is due this tick -> re-read ChargePoint first; if the session finished between polls, don't announce (don't judge from a cp_poll_min-old cache)
    # If the re-read fails, announce from cache: the source of truth for stopping is HA's plug state (read live every tick); when ChargePoint is unreadable, an extra announcement beats silently paying idle fees
    fe0 = _free_end(rec) if live and rec.get("mode") == "cp" else None
    say_due = bool(fe0 and say and cfg.echo_enabled and now >= fe0 and cpover_slot(fe0, now, rec, cfg) is not None)
    poll = (urgent or pend or say_due or (live and since >= cfg.cp_poll_min) or since >= cfg.cp_keepalive_min)
    snap = None
    if poll:
        sids = [int(r["cp"]["session_id"]) for _, r, _ in pend if r.get("mode") == "cp" and r.get("cp")]
        if live and rec.get("mode") == "cp":
            sids.append(int(rec["cp"]["session_id"]))
        snap = _cp_poll(cp, sids, log)
        cpst["last_call"] = now.isoformat(timespec="seconds")
        if snap["ok"]:
            cpst.update(last_ok=cpst["last_call"], err=None, err_kind=None)
            cpst.pop("notice", None)
        else:
            cpst.update(err=snap["err"], err_kind=snap["kind"])
            log(f"reading ChargePoint failed: {snap['err']}")
            if snap["kind"] in CP.NEEDS_ALEX and _sendable(cpst, "notice"):
                t, b = auth_msg(snap["kind"])
                _send(push, st, spath, cpst, now.strftime("%Y-%m-%dT%H"), "notice", t, b, now, log)

    # ---- ChargePoint session id changed = unplugged and re-plugged into a new session: settle the old part as unplugged, time the new one afresh ----
    if live and snap and snap["ok"]:
        new_at = cp_replug(rec, snap["active"], snap["details"], session)
        if new_at and add_split(st, new_at):
            old = {"start": session["start"], "end": new_at.replace(microsecond=0), "clamped": session["clamped"], "split": True}
            log(f"ChargePoint session id {rec['cp']['session_id']} → {snap['active']['session_id']}: splitting {_key(session['start'])}, "
                f"new session {_key(new_at)} timed afresh")
            session = sc["current"] = {**session, "start": new_at.replace(microsecond=0), "clamped": False, "wobble": None,
                                       "is_split": True}
            sc["ended"].append(old)
            add_pend(old)
            if sc.get("cs_at") is not None and sc["cs_at"] < session["start"]:
                sc["cs"] = None   # the pre-split charging_state belongs to the old part (e.g. Complete), do not read it as the new part being "full"
            key = _key(session["start"])
            rec = sessions.setdefault(key, {})
            mins = (now - session["start"]).total_seconds() / 60

    # ---- Current plugged-in session ----
    if live:
        mode0 = rec.get("mode")
        act = snap["active"] if snap and snap["ok"] else None
        # a newly split part: do not take a session ChargePoint still reports from before the split (id bound to an earlier part / started over 10 min before this one),
        # wait for the new session id, or the new part binds the old session and the real new id later looks like the same one
        lo = HELD_MAX if session.get("is_split") else timedelta(minutes=60)
        used = {str(((sessions.get(_key(e["start"])) or {}).get("cp") or {}).get("session_id")) for e in sc["ended"] if e.get("split")}
        a0 = act_start(act, snap["details"]) if act else None
        if act and ((a0 is not None and a0 < session["start"] - lo)
                    or (session.get("is_split") and str(act["session_id"]) in used)):
            log(f"ChargePoint session {act['session_id']} started before this plug-in ({'newly split part' if session.get('is_split') else 'over 1 hour'}) or belongs to the previous part, ignoring")
            act = None
        if act and mode0 != "cp":
            c = {"session_id": act["session_id"], "device_id": act.get("device_id"), "start": act.get("start")}
            d = snap["details"].get(act["session_id"]) or {}
            c["detail"] = d
            if not c["start"] and d.get("start_time"):
                c["start"] = datetime.fromtimestamp(d["start_time"] / 1000, timezone.utc).isoformat(timespec="seconds")
            c["start"] = c["start"] or session["start"].isoformat(timespec="seconds")
            dev = c["device_id"] or d.get("device_id")
            try:
                c["price"] = CP.parse_price((cp.station(int(dev)) or {}).get("stationPrice")) if dev else CP.parse_price(None)
            except Exception as e:  # pricing unreadable: still treat as ChargePoint, remind on the fixed 3-hour rule and say so
                log(f"reading pricing for charger {dev} failed: {type(e).__name__} {str(e)[:120]}")
                c["price"] = CP.parse_price(None)
            rec["cp"], rec["mode"] = c, "cp"
        elif rec.get("mode") == "cp" and snap and snap["ok"]:
            d = snap["details"].get(int(rec["cp"]["session_id"]))
            if d:
                rec["cp"]["detail"] = d
        elif mode0 is None and mins >= cfg.cp_wait_min and snap is not None:
            if snap["ok"]:
                rec["mode"] = "other"
            else:
                rec.update(mode="fallback", cp_err=snap["err"], cp_err_kind=snap["kind"])
        mode = rec.get("mode")
        if mode and "battery_start" not in rec:
            rec["battery_start"] = cur.num(BATTERY)
        if mode and _sendable(rec, "plug") and mins <= cfg.plug_late_max_min:
            t, b = plug_msg(rec, session, now, cur, cfg)
            _send(push, st, spath, rec, key, "plug", t, b, now, log)
            rec["plug_mode"] = mode
        elif (mode == "cp" and rec.get("plug_mode") not in (None, "cp") and _sendable(rec, "cplate")):
            t, b = plug_msg(rec, session, now, cur, cfg)
            _send(push, st, spath, rec, key, "cplate", t.replace("插枪了", "ChargePoint 会话开始了"), b, now, log)
        fe = _free_end(rec) if mode == "cp" else None
        if fe:
            lead = fe - timedelta(minutes=cfg.unplug_lead_min)
            late = fe + timedelta(minutes=cfg.give_up_after_min - cfg.overdue_after_min)
            if lead <= now < fe:
                if say and cfg.echo_enabled and "unplug" not in (rec.get("say") or {}):
                    _say(say, st, spath, rec, key, "unplug", None, say_text("unplug", rec, now), now, log)
                said = ((rec.get("say") or {}).get("unplug") or {}).get("status")   # read from disk: can note it even if last tick announced but didn't push
                if _sendable(rec, "unplug"):
                    t, b = unplug_msg("unplug", rec, now, cur, cfg)
                    _send(push, st, spath, rec, key, "unplug", t, b + SAY_NOTE.get(said or "", ""), now, log)
            elif now >= fe:
                slot = cpover_slot(fe, now, rec, cfg) if say and cfg.echo_enabled else None
                if slot is not None:
                    _say(say, st, spath, rec, key, "cpover", slot, say_text("cpover", rec, now), now, log)
                done = (rec.get("say") or {}).get("cpover") or {}
                said = done[max(done, key=int)]["status"] if done else None
                if now < late and _sendable(rec, "cpover"):
                    t, b = unplug_msg("cpover", rec, now, cur, cfg)
                    _send(push, st, spath, rec, key, "cpover", t, b + SAY_NOTE.get(said or "", ""), now, log)
        elif mode == "fallback" or (mode == "cp" and not _price(rec).get("ok")):
            _fixed_remind(say, push, st, spath, rec, key, session, now, cfg, cur, log)
        if (mode and sc["cs"] == "Complete" and _sendable(rec, "full") and (rec.get("plug") or {}).get("status")
                and not (fe and now >= fe - timedelta(minutes=cfg.unplug_lead_min))):
            t, b = full_msg(rec, now, cur, cfg)
            _send(push, st, spath, rec, key, "full", t, b, now, log)
        log(f"plugged in {key}, {_dur(mins)} elapsed, mode {mode or 'pending'}")
    elif session:
        log(f"plugged in {key} (before window), not sending")
    else:
        log("not plugged in")

    # ---- Unplug summary ----
    for k, r, e in pend:
        final = True
        if r.get("mode") == "cp" and r.get("cp"):
            d = (snap or {}).get("details", {}).get(int(r["cp"]["session_id"])) if snap and snap["ok"] else None
            if d:
                r["cp"]["detail"] = d
            done = bool(d) and d.get("current_charging") == "done" and bool(d.get("payment_completed"))
            waited = (now - e["end"]).total_seconds() / 60 >= cfg.summary_wait_min
            if not done and not waited:
                continue
            final = done
        t, b = summary_msg(r, e["end"], e["start"], _NoCur() if e.get("split") else cur, final)
        _send(push, st, spath, r, k, "summary", t, b, now, log)
    _save(spath, st)
    return 0


def _legacy(session, sessions, st, spath, cur: _Cur, push, now, cfg: Cfg, log, say=None) -> int:
    """cp_enabled = 0: pure fixed 3-hour behaviour (2h50m warn / 3h overdue)."""
    if not session:
        _save(spath, st)
        log("not plugged in")
        return 0
    key = _key(session["start"])
    rec = sessions.setdefault(key, {})
    mins = (now - session["start"]).total_seconds() / 60
    if due(session, now, cfg, rec) is None:
        _save(spath, st)
        log(f"plugged in {key}{' (before window)' if session['clamped'] else ''}, {_dur(mins)} elapsed, nothing to send this tick")
        return 0
    _fixed_remind(say, push, st, spath, rec, key, session, now, cfg, cur, log)
    return 0


def main(argv: list[str] | None = None) -> int:
    from . import config as C
    from .connectors import ha
    from .core.executor import Context, run_cmd
    from .notifyclient import push
    ctx = Context(registry=C.registry(), actor="gideon-ha", principal="cron:tesla-charge-remind",
                  request_id="tesla-charge-read", run=run_cmd)
    now = datetime.now(timezone.utc)
    cfg = load_cfg()
    cp = CP.Client() if cfg.cp_enabled else None
    return tick(lambda p: ha.call(ctx, p), lambda t, b, c, r: push(t, b, c, r), now, cfg, state_path(),
                log=lambda s: print(f"{now.isoformat(timespec='seconds')} {s}", flush=True), cp=cp, say=echo_say)


def echo_say(text: str, rid: str, execute=None) -> str:
    """Call ha.echo_announce via the executor -> status; Echo offline (failed with an echo-offline error) -> "offline"."""
    import getpass
    from .connectors.echo import CAP_ID, OFFLINE_TAG
    if execute is None:
        from . import config as C
        from .core.executor import Executor
        from .core.store import Store
        execute = Executor(C.load(), Store()).execute
    out = execute(CAP_ID, {"text": text}, principal_kind="cli", principal_id=getpass.getuser(), request_id=rid)
    if out.status == "failed" and OFFLINE_TAG in (out.message or ""):
        return "offline"
    return out.status


if __name__ == "__main__":
    sys.exit(main())
