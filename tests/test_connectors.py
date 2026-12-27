# -*- coding: utf-8 -*-
"""Connectors: the shape of remote script calls, read-only allow-lists, result normalization. All with a fake ctx.run; no real machines.
Chinese strings below are test data for Chinese-parsing connectors / remote script outputs (by design)."""
from __future__ import annotations

import base64
import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from gideon import config as C
from gideon.connectors import android, calendar, ha, hosts, tesla
from gideon.core.executor import BeforeEffectError
from gideon.core.store import Store

REG = C.load(Path(__file__).resolve().parents[1] / "config")
NODE = Path(__file__).resolve().parents[1] / "src" / "gideon" / "node"


@dataclass
class Ctx:
    run: object
    registry: object = REG
    now: object = lambda: datetime(2026, 10, 17, 9, 0, tzinfo=timezone.utc).astimezone()
    store: object = None   # notify.owner_push dedup / rate limiting checks this; tests without it don't exercise that path
    request_id: object = None  # the real executor first inserts a receipt row with this request_id, then calls the handler


def fake_run(reply: dict, seen: list, rc: int = 0):
    def run(argv, input=None, timeout=60):
        seen.append((argv, input))
        return rc, json.dumps(reply) + "\n", ""
    return run


def payload_of(argv) -> dict:
    return json.loads(base64.b64decode(argv[-1].split()[-1].strip("'")))


def test_ha_call_sends_fixed_script_and_no_token():
    # Red when: the token appears in the local command line / the model may pass arbitrary commands
    seen = []
    ha.entity_state({"entity_id": "person.alex"}, Ctx(fake_run({"state": {"entity_id": "person.alex"}}, seen)))
    argv, script = seen[0]
    assert argv[0] == "ssh" and ha.HA_SSH in argv
    assert script == (NODE / "ha_api.py").read_text()
    assert payload_of(argv) == {"op": "state", "entity_id": "person.alex"}
    assert "Bearer" not in " ".join(argv)


def test_ssh_failure_is_before_effect():
    with pytest.raises(BeforeEffectError):
        ha.entity_state({"entity_id": "person.alex"}, Ctx(lambda *a, **k: (255, "", "Connection refused")))


def test_remote_error_field_raises():
    with pytest.raises(BeforeEffectError, match="format"):
        ha.entity_state({"entity_id": "x.y"}, Ctx(fake_run({"error": "bad entity_id format"}, [])))


def test_presence_unknown_is_not_away():
    # Red when: Mia's unknown is reported as "not home"
    reply = {"states": [{"entity_id": "person.mia", "state": "unknown", "attributes": {}},
                        {"entity_id": "person.alex", "state": "not_home", "attributes": {}}]}
    people = {p["who"]: p for p in ha.presence({}, Ctx(fake_run(reply, [])))["people"]}
    assert people["Mia"]["home"] is None
    assert people["Alex"]["home"] is False


# ---------- entity lookup / indoor temperature ----------

HA_STATES = [
    {"entity_id": "climate.living_room", "state": "heat",
     "attributes": {"friendly_name": "Living Room", "current_temperature": 21.5, "temperature": 22, "unit_of_measurement": "°C"}},
    {"entity_id": "sensor.bedroom_temp", "state": "19.2",
     "attributes": {"friendly_name": "Bedroom Temp", "device_class": "temperature", "unit_of_measurement": "°C"}},
    {"entity_id": "sensor.attic_temp", "state": "unavailable",
     "attributes": {"friendly_name": "Attic Temp", "device_class": "temperature", "unit_of_measurement": "°C"}},
    {"entity_id": "light.bedroom", "state": "on", "attributes": {"friendly_name": "Bedroom Light"}},
]


def _node_main(monkeypatch, payload):
    import importlib.util
    import sys
    spec = importlib.util.spec_from_file_location("ha_api_t", NODE / "ha_api.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    monkeypatch.setattr(m, "get", lambda path: HA_STATES)
    monkeypatch.setattr(sys, "argv", ["x", base64.b64encode(json.dumps(payload).encode()).decode()])
    return m.main()


def test_node_find_filters_by_words_domain_and_class(monkeypatch):
    # Red when: fuzzy search returns entities of other domains / not matching the keywords, or slim drops climate's current_temperature
    r = _node_main(monkeypatch, {"op": "find", "query": "bedroom", "device_class": "temperature"})
    assert [x["entity_id"] for x in r["states"]] == ["sensor.bedroom_temp"] and r["total"] == 1
    r = _node_main(monkeypatch, {"op": "find", "domain": "climate"})
    assert r["states"][0]["attributes"]["current_temperature"] == 21.5
    assert "error" in _node_main(monkeypatch, {"op": "find", "domain": "Bad;"})


def test_indoor_temperatures_climate_only_with_unit():
    # Red when: machine / device temperature sensors are mixed in as room temperature, or climate readings lose units
    def run(argv, input=None, timeout=60):
        p = payload_of(argv)
        st = [s for s in HA_STATES if s["entity_id"].startswith(p["domain"] + ".")]
        return 0, json.dumps({"states": st, "total": len(st)}) + "\n", ""
    out = ha.indoor_temperatures({}, Ctx(run))["temperatures"]
    assert [t["entity_id"] for t in out] == ["climate.living_room"]
    assert out[0]["value"] == 21.5 and out[0]["unit"] == "°C"


def test_find_entities_passes_filters_and_flags_truncation():
    seen = []
    out = ha.find_entities({"query": "bedroom", "domain": "sensor"}, Ctx(fake_run({"states": [HA_STATES[1]], "total": 25}, seen)))
    assert payload_of(seen[0][0])["query"] == "bedroom" and out["truncated"] is True


# ---------- Tesla (reads the HA cache only; no wake-up / command paths) ----------

TESLA_STATES = {
    tesla.ENTITIES["battery_level"]: {"entity_id": tesla.ENTITIES["battery_level"], "state": "71",
                                       "last_updated": "2026-10-20T10:00:00+00:00"},
    tesla.ENTITIES["battery_range_km"]: {"entity_id": tesla.ENTITIES["battery_range_km"], "state": "280",
                                          "last_updated": "2026-10-20T10:00:00+00:00"},
    tesla.ENTITIES["charging_state"]: {"entity_id": tesla.ENTITIES["charging_state"], "state": "Disconnected",
                                        "last_updated": "2026-10-20T09:55:00+00:00"},
    tesla.ENTITIES["locked"]: {"entity_id": tesla.ENTITIES["locked"], "state": "on",
                                "last_updated": "2026-10-20T10:05:00+00:00"},
    tesla.ENTITIES["located_at_home"]: {"entity_id": tesla.ENTITIES["located_at_home"], "state": "on",
                                         "last_updated": "2026-10-20T10:01:00+00:00"},
}


def fake_run_by_entity(states: dict, seen: list, rc: int = 0):
    """tesla.status sends one `state` request per entity; fake states are returned by the request's entity_id (not by call order)."""
    def run(argv, input=None, timeout=60):
        seen.append(argv)
        p = payload_of(argv)
        return rc, json.dumps({"state": states[p["entity_id"]]}) + "\n", ""
    return run


def test_tesla_status_reads_all_entities_and_picks_newest_last_updated():
    # Red when: an entity is skipped, or last_updated isn't the newest of the 5
    seen = []
    out = tesla.status({}, Ctx(fake_run_by_entity(TESLA_STATES, seen)))
    assert out["battery_level"] == "71" and out["battery_range_km"] == "280"
    assert out["charging_state"] == "Disconnected"
    assert out["locked"] is True and out["located_at_home"] is True
    assert out["last_updated"] == "2026-10-20T10:05:00+00:00"   # the locked one is newest
    assert len(seen) == len(tesla.ENTITIES)


def test_tesla_status_binary_unknown_is_not_false():
    # Red when: unavailable/unknown entities are treated as False (the car never reporting does NOT mean "unlocked / not home")
    states = dict(TESLA_STATES)
    states[tesla.ENTITIES["located_at_home"]] = {"entity_id": tesla.ENTITIES["located_at_home"],
                                                  "state": "unavailable", "last_updated": None}
    out = tesla.status({}, Ctx(fake_run_by_entity(states, [])))
    assert out["located_at_home"] is None


def test_tesla_status_never_sends_a_non_read_op():
    # Red when: tesla.py someday gains a path that can wake the car / send commands — the structural guarantee comes from
    # node/ha_api.py only accepting state/states; this test locks that tesla.py really only sends op=state, not relying on code review.
    seen = []
    tesla.status({}, Ctx(fake_run_by_entity(TESLA_STATES, seen)))
    ops = {payload_of(argv)["op"] for argv in seen}
    assert ops == {"state"}


def test_tesla_status_propagates_read_failure():
    # Red when: an unreadable entity (HA unreachable / entity not created yet) is swallowed and disguised as "found"
    with pytest.raises(BeforeEffectError):
        tesla.status({}, Ctx(lambda *a, **k: (255, "", "Connection refused")))


def test_calendar_events_window_and_arrangement_tags():
    seen = []
    reply = {"events": [
        {"summary": "接 Mia 放学", "start": {"dateTime": "2026-10-19T14:30:00-07:00"},
         "end": {"dateTime": "2026-10-19T15:00:00-07:00"}, "description": "安排：学校接人\n其它"},
        {"summary": "Seattle", "start": {"date": "2026-10-18"}, "end": {"date": "2026-10-20"}}]}
    out = calendar.events({"calendar": "family", "start": date(2026, 10, 17), "days": 3}, Ctx(fake_run(reply, seen)))
    p = payload_of(seen[0][0])
    assert p["entity_id"] == "calendar.jia_ting_chu_xing_2"
    assert p["start"].startswith("2026-10-17T00:00:00") and p["end"].startswith("2026-10-20T00:00:00")
    assert out["count"] == 2
    assert out["events"][0]["all_day"] and out["events"][0]["summary"] == "Seattle"   # sorted by start
    assert out["events"][1]["arrangements"] == ["学校接人"]


def test_hosts_reachability_with_fake_probe():
    def probe(ip, port, timeout=1.5):
        return (ip != "10.0.1.9", 1.0 if ip != "10.0.1.9" else None, "")
    out = hosts.reachability({}, Ctx(None), probe=probe)
    assert out["summary"]["unreachable"] == ["friday"]
    one = hosts.reachability({"machine": "ha"}, Ctx(None), probe=probe)
    assert [m["machine"] for m in one["machines"]] == ["ha"]


def test_android_reads_local_server_state_not_ssh_rusty():
    reply = {"apps": {}, "cron": [{"tag": "android-checkin-gate", "schedule": "*/10 * * * *"}]}
    seen = []
    out = android.checkin_status({}, Ctx(fake_run(reply, seen)))
    argv = seen[0][0]
    assert argv[0] != "ssh" and "rusty" not in " ".join(argv).lower()   # no more ssh to rusty
    assert payload_of(argv)["base"] == "~/services/android-checkin"
    assert out["missing_cron_tags"] == ["android-checkin-usbwatch"]
    assert "launchd" not in out and "missing_launchd_labels" not in out


# ---------- the remote scripts themselves (run in a local temp dir, verifying read-only behavior and parsing) ----------

def run_node(script: str, payload: dict) -> dict:
    arg = base64.b64encode(json.dumps(payload).encode()).decode()
    p = subprocess.run([sys.executable, str(NODE / script), arg], capture_output=True, text=True, timeout=30)
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_android_node_script_reads_state_without_touching_pin(tmp_path):
    base = tmp_path / "svc"
    (base / "autocheckin" / "apps").mkdir(parents=True)
    (base / "state").mkdir()
    for app in ("wandou", "_wechat"):
        (base / "autocheckin" / "apps" / f"{app}.json").write_text("{}")
    (base / "state" / "wandou_last_share.txt").write_text("2026-10-14 20:45:07")
    (base / "state" / "wandou_phase2_due.txt").write_text("1792200000")
    (base / "state" / "alex_wandou_phase2_20261009.log").write_text("notify(wandou/phase2/fail)\n退出码 1\n")
    (base / "state" / "alex_wandou_phase2_20261016.log").write_text("…\n===== 退出码 0 =====\nnotify(wandou/phase2/ok): {}\n")
    ad = tmp_path / "apps"
    ad.mkdir()
    for app in ("wandou", "_wechat"):
        (ad / f"{app}.json").write_text("{}")
    pin = base / "state" / "lock_pin.txt"
    pin.write_text("1234")
    pin.chmod(0)                                                     # reading it would blow up
    out = run_node("android_status.py", {"base": str(base), "apps_dir": str(ad)})
    assert "launchd" not in out and isinstance(out["cron"], list)
    assert list(out["apps"]) == ["wandou"]                           # _wechat is shared config, not an app
    w = out["apps"]["wandou"]
    assert w["phase2_last"]["file"].endswith("20261016.log") and w["phase2_last"]["outcome"] == "ok"
    assert w["phase2_due_pending"] is not None and w["phase1_last"] is None
    assert "1234" not in json.dumps(out)


def test_ha_node_script_rejects_bad_input_before_reading_token():
    assert "error" in run_node("ha_api.py", {"op": "state", "entity_id": "../../etc/passwd"})
    assert "error" in run_node("ha_api.py", {"op": "states", "prefix": "*"})
    assert "error" in run_node("ha_api.py", {"op": "post", "path": "/services/lock/unlock"})


# ---------- NAS / Ubuntu health checks ----------

MDSTAT = """Personalities : [raid1] [raid0]
md3 : active raid1 sdd3[0]
      3896294208 blocks super 1.2 [1/1] [U]

md2 : active raid0 sdg3[0] sdh3[1]
      11711401088 blocks super 1.2 64k chunks [2/2] [UU]

md1 : active raid1 sdd2[0] sdh2[2] sdg2[1]
      2097088 blocks [16/3] [UUU_____________]

md5 : active raid1 sda5[0] sdb5[1](F)
      100 blocks super 1.2 [2/1] [U_]
"""


def load_node(name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, NODE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_mdstat_system_partition_16_slots_is_not_degraded():
    # Red when: the NAS system partition [16/3] is treated as degraded, false-alarming every day
    arrays = {a["name"]: a for a in load_node("nas_health").mdstat(MDSTAT)}
    assert not arrays["md1"]["degraded"]
    assert arrays["md2"]["no_redundancy"] and not arrays["md2"]["degraded"]
    assert arrays["md5"]["degraded"] and arrays["md5"]["failed"] == ["sdb5"]


def test_nas_health_findings():
    from gideon.connectors import nas
    reply = {"raid": load_node("nas_health").mdstat(MDSTAT),
             "volumes": [{"mount": "/volume1", "used_pct": 91.0}], "postgres_5433_listening": True}
    out = nas.health({}, Ctx(fake_run(reply, [])))
    assert not out["ok"]
    assert any("md5" in f and "降级" in f for f in out["findings"])
    assert any("/volume1" in f for f in out["findings"])


HB_CONF = """[global]
version="4.2.2"
[task_10]
name="personal dirs backup"
linkkey="SECRET"
[task_13]
name="photo backup"
unikey="SECRET"
"""


def test_hyper_backup_parse_has_no_secrets_and_age():
    # Red when: parsing leaks linkkey/unikey, or age_days is miscomputed
    last = '[task_10]\nerror_code=0\nresult="done"\nlast_backup_success_time=1000000\n'
    tasks = load_node("nas_health").hyper_backup(HB_CONF, last, '[task_10]\nstate="Backupable"\n', 1000000 + 86400 * 2)
    assert [t["name"] for t in tasks] == ["personal dirs backup", "photo backup"]
    assert tasks[0]["age_days"] == 2.0 and tasks[0]["state"] == "Backupable"
    assert tasks[1]["result"] is None and tasks[1]["age_days"] is None
    assert "SECRET" not in str(tasks)


def test_nas_health_flags_failed_and_stale_hyper_backup():
    # Red when: failed / stale / unreadable Hyper Backup tasks don't enter findings, or healthy tasks are reported
    from gideon.connectors import nas
    base = {"raid": [], "volumes": [], "postgres_5433_listening": True}
    bad = dict(base, hyper_backup=[
        {"id": "task_13", "name": "photo backup", "result": "fail", "error_code": 44, "error": "x", "age_days": 1.0},
        {"id": "task_10", "name": "personal dirs backup", "result": "done", "error_code": 0, "error": "", "age_days": 9.5},
        {"id": "task_11", "name": "docker backup", "result": "done", "error_code": 0, "error": "", "age_days": 0.5}])
    out = nas.health({}, Ctx(fake_run(bad, [])))
    f = "\n".join(out["findings"])
    assert not out["ok"] and "photo backup" in f and "personal dirs backup" in f and "docker backup" not in f
    err = nas.health({}, Ctx(fake_run(dict(base, hyper_backup=[], hyper_backup_error="PermissionError"), [])))
    assert not err["ok"]


def test_ubuntu_containers_flags_missing_and_leftovers():
    from gideon.connectors import ubuntu
    reply = {"containers": [
        {"name": "nginx_proxy", "state": "running", "status": "Up 4 days", "unhealthy": False, "restarting": False},
        {"name": "mongodb", "state": "exited", "status": "Exited (1)", "unhealthy": False, "restarting": False},
        {"name": "redis", "state": "running", "status": "Up (unhealthy)", "unhealthy": True, "restarting": False},
        {"name": "old", "state": "exited", "status": "Exited (0)", "unhealthy": False, "restarting": False}]}
    out = ubuntu.containers({}, Ctx(fake_run(reply, [])))
    f = "\n".join(out["findings"])
    assert not out["ok"]
    assert "mongodb" in f and "watchtower" in f and "redis" in f and "old" in f


# ---------- Bark push ----------

def test_owner_push_payload_has_no_key_and_failure_is_before_effect():
    from gideon.connectors import notify
    seen = []
    out = notify.owner_push({"title": "t", "body": "b", "level": "passive"},
                            Ctx(fake_run({"ok": True, "status": 200, "code": 200}, seen)))
    assert out["ok"] and payload_of(seen[0][0]) == {"title": "t", "body": "b", "level": "passive", "group": "gideon"}
    assert notify.SERVER_SSH in seen[0][0]
    with pytest.raises(BeforeEffectError):        # 4xx = bark-server explicitly rejected; 5xx counts as unclear
        notify.owner_push({"title": "t"}, Ctx(fake_run({"ok": False, "status": 400}, [])))


def test_owner_push_no_response_from_bark_server_is_unknown_not_before_effect():
    """Red when: an HTTP timeout / dropped connection in `node/bark_push.py` (its own `except Exception` branch) only gives
    `{"ok": False, "reason": ...}` without a `status` field — not the same as "bark-server explicitly rejected" (with
    `status`); whether Bark received it is unknown. Treating it as `BeforeEffectError` (confirmed no side effect) would make
    the 24h dedup / session quota consider it never happened, allowing a retry to push again for real."""
    from gideon.connectors import notify
    from gideon.connectors._remote import RemoteOutcomeUnknown
    with pytest.raises(RemoteOutcomeUnknown):
        notify.owner_push({"title": "t", "body": "b"},
                          Ctx(fake_run({"ok": False, "reason": "TimeoutError"}, [])))


def test_send_marks_transport_failure_as_unknown_not_before_effect():
    """Red when: `send()` doesn't pass `side_effect=True` — an SSH timeout / transport break (not "can't connect" but "sent
    without receiving the reply") would be treated as `BeforeEffectError` (no side effect), though Bark may have accepted
    it. Recording "no side effect" would make the 24h dedup / one-real-push-per-session quota treat the failure as "never
    happened", allowing retries and real duplicate pushes."""
    from gideon.connectors._remote import RemoteOutcomeUnknown
    from gideon.connectors import notify
    with pytest.raises(RemoteOutcomeUnknown):
        notify.send(Ctx(lambda *a, **k: (124, "", "timed out")), "t", "b")


def test_send_with_output_and_connection_closed_is_unknown_not_before_effect():
    """Red when: `rc == 255` + stderr containing `Connection` used to always mean "SSH never connected, certainly not
    sent" — but that combination also appears when the connection drops **after the remote script already ran and
    printed** (`Connection ... closed`); the side effect may have happened, and degrading to `BeforeEffectError` would let
    a retry push again for real."""
    from gideon.connectors._remote import RemoteOutcomeUnknown
    from gideon.connectors import notify
    out = '{"ok": true, "status": 200, "code": 200}\n'
    with pytest.raises(RemoteOutcomeUnknown):
        notify.send(Ctx(lambda *a, **k: (255, out, "Connection to server-remote closed")), "t", "b")


def test_send_connection_refused_is_before_effect_even_with_some_stray_output():
    """Red when: the previous test showed that "no output" itself is unreliable (the connection may drop right before the
    remote script prints its JSON; empty output proves nothing) — what to trust is stderr explicitly saying "never
    connected" (`Connection refused`/`timed out`/`No route to host`…), not whether `out` is empty. Some stray output is
    included on purpose (real ssh sometimes prints a banner / MOTD) to prove the rule no longer depends on empty `out`."""
    from gideon.core.executor import BeforeEffectError
    from gideon.connectors import notify
    with pytest.raises(BeforeEffectError):
        notify.send(Ctx(lambda *a, **k: (255, "Last login: ...\n",
                                         "ssh: connect to host server-remote port 22: Connection refused")),
                   "t", "b")


def test_bark_node_rejects_bad_level():
    assert "error" in run_node("bark_push.py", {"title": "x", "level": "loud"})


# ---------- Bark push dedup / dev-session dry-run ----------
# Incident: a dev session repeatedly ran live verification with `rm -f ~/.local/state/gideon/onboard/asked.json && bin/gideon say …`,
# and the same Tesla onboarding reminder was really pushed 8–10 times. The hard gate now lives in `notify.owner_push`, checking
# `ctx.store` (the real `core.store.Store`, gideon.db's receipt table), not any local state that can be rm'ed — verified
# below with a real Store (a throwaway sqlite in tmp_path), not a mock.

def _seed_receipt(store, *, request_id, title, body, status="succeeded", result=None, created_at=None):
    from gideon.connectors.notify import CAP_ID
    rec, _ = store.begin(request_id=request_id, capability=CAP_ID, kind="write",
                         params={"title": title, "body": body, "level": "passive"},
                         params_hash="x", actor="a", principal="cli:test")
    store.finish(request_id, status, result=result)
    if created_at:
        store.db.execute("update receipts set created_at=? where request_id=?", (created_at, request_id))
    return store.get(request_id)


def test_owner_push_dedup_skips_real_send_within_24h(tmp_path):
    """Red when: the `_recent_duplicate` call is removed (or wired back to a local json only) — there is no local state file
    here at all, only a real Store, proving the dedup really checks the receipt DB."""
    from gideon.connectors import notify
    store = Store(tmp_path / "g.db")
    _seed_receipt(store, request_id="old1", title="t", body="b", created_at="2026-10-16T10:00:00+00:00")
    seen = []
    out = notify.owner_push({"title": "t", "body": "b", "level": "active"},
                            Ctx(fake_run({"ok": True, "code": 200}, seen), store=store))
    assert out == {"ok": True, "deduped": True, "dedup_of": "old1", "dedup_status": "succeeded", "message_ids": [],
                   "dedup_via": "",
                   "note": "same title+body already pushed within 24h, not re-pushed (to re-push: force=true, recorded)"}
    assert not seen   # no remote call was really made


def test_owner_push_dedup_also_counts_a_still_running_receipt(tmp_path):
    """Red when: the process is killed after Bark really accepted the push but before `store.finish()` persisted it, so the
    receipt stays `running` (`Executor.recover_stale` only turns it `unknown` after the liveness timeout) — if
    `_is_real_send` misses `running` within that window, a new request_id treats a "possibly already pushed" record as
    never happened and pushes again for real."""
    from gideon.connectors import notify
    store = Store(tmp_path / "g.db")
    _seed_receipt(store, request_id="old1", title="t", body="b", status="running",
                  created_at="2026-10-16T10:00:00+00:00")
    seen = []
    out = notify.owner_push({"title": "t", "body": "b", "level": "active"},
                            Ctx(fake_run({"ok": True, "code": 200}, seen), store=store))
    assert out.get("deduped") is True and out["dedup_of"] == "old1"
    assert not seen


def test_owner_push_does_not_self_dedup_against_its_own_running_receipt(tmp_path):
    """Red when (verified against a real DB with a real `Executor`): `core.executor.Executor.execute` inserts a `running`
    receipt with this call's own `request_id` + params **before** calling the handler — after the previous test made
    `_is_real_send` count `running` as "really pushed", if this call's own row isn't excluded from `_recent_duplicate`'s
    candidates, every brand-new call first sees the row it just inserted and judges "already really pushed within 24h",
    with `dedup_of` equal to its own `request_id`, so nothing can ever really be sent — not an edge case but a global
    regression for **every** call (reproduced against a real DB: a `notify.owner_push` with brand-new content returned
    `deduped=True` with `dedup_of` being its own `request_id`, and Bark was never called)."""
    from gideon.connectors import notify
    store = Store(tmp_path / "g.db")
    store.begin(request_id="this-call", capability=notify.CAP_ID, kind="write",
               params={"title": "t", "body": "b", "level": "active"}, params_hash="x",
               actor="a", principal="cli:test")
    seen = []
    out = notify.owner_push({"title": "t", "body": "b", "level": "active"},
                            Ctx(fake_run({"ok": True, "code": 200}, seen), store=store, request_id="this-call"))
    assert "deduped" not in out and seen   # really sent; didn't treat itself as a duplicate


def test_owner_push_outside_24h_window_sends_again(tmp_path):
    """Red when: the dedup window becomes "forever" and records from 25h ago still block."""
    from gideon.connectors import notify
    store = Store(tmp_path / "g.db")
    _seed_receipt(store, request_id="old1", title="t", body="b", created_at="2026-10-15T08:00:00+00:00")
    seen = []
    out = notify.owner_push({"title": "t", "body": "b", "level": "active"},
                            Ctx(fake_run({"ok": True, "code": 200}, seen), store=store))
    assert out.get("ok") and "deduped" not in out and seen


def test_owner_push_force_bypasses_dedup_and_leaves_trace(tmp_path):
    """Red when: force=true is still blocked (no way to resend when truly needed); or force really pushes without a trace (no force in the result)."""
    from gideon.connectors import notify
    store = Store(tmp_path / "g.db")
    _seed_receipt(store, request_id="old1", title="t", body="b", created_at="2026-10-16T10:00:00+00:00")
    seen = []
    out = notify.owner_push({"title": "t", "body": "b", "level": "active", "force": True},
                            Ctx(fake_run({"ok": True, "code": 200}, seen), store=store))
    assert out["ok"] and out["force"] is True and seen   # really sent again, and recorded in the receipt


def test_owner_push_deduped_receipts_do_not_extend_the_window(tmp_path):
    """Red when: receipts produced by dedup short-circuits (`deduped=true`, status also succeeded) count as "really
    pushed", refreshing the 24h window every time someone asks — that content would never really be pushed again. Here the
    real push is long past 24h (over 2 days ago) with a "deduped" record from 2 hours ago in between — the real push time
    must count, so this time it really sends again and isn't kept alive by the deduped record."""
    from gideon.connectors import notify
    store = Store(tmp_path / "g.db")
    _seed_receipt(store, request_id="real-old", title="t", body="b",
                  result={"ok": True, "code": 200}, created_at="2026-10-15T08:00:00+00:00")
    _seed_receipt(store, request_id="deduped-recent", title="t", body="b",
                  result={"ok": True, "deduped": True, "dedup_of": "real-old"},
                  created_at="2026-10-17T07:00:00+00:00")
    seen = []
    out = notify.owner_push({"title": "t", "body": "b", "level": "active"},
                            Ctx(fake_run({"ok": True, "code": 200}, seen), store=store))
    assert "deduped" not in out and seen   # really sent again; not kept alive by the deduped record


def test_owner_push_session_attempt_is_marked_before_send_survives_a_crash(tmp_path, monkeypatch):
    """Red when: "this session already really pushed once" used to be carried out only via `owner_push`'s return value
    after `send()` returned successfully — if `send()` raises after really calling (SSH transport error / process killed,
    simulated with `RemoteOutcomeUnknown`), the handler never hands the result to the executor, the attempt silently
    goes unrecorded, and the same session could really push **other brand-new content** once more. Now `mark_attempt`
    persists to a separate table **before** really calling `send()`, independent of the handler's return value, surviving crashes."""
    from gideon.connectors import notify
    from gideon.connectors._remote import RemoteOutcomeUnknown
    monkeypatch.setenv("GIDEON_DISPATCH_SESSION", "sid-1")
    store = Store(tmp_path / "g.db")
    with pytest.raises(RemoteOutcomeUnknown):
        notify.owner_push({"title": "t", "body": "b", "level": "active", "real": True},
                          Ctx(lambda *a, **k: (124, "", "timed out"), store=store))
    seen = []
    with pytest.raises(BeforeEffectError) as ei:
        notify.owner_push({"title": "another title", "body": "another body", "level": "active", "real": True},
                          Ctx(fake_run({"ok": True, "code": 200}, seen), store=store))
    assert "limit 1 per session" in str(ei.value)
    assert not seen


def test_owner_push_different_body_is_not_a_duplicate(tmp_path):
    """Red when: dedup matches only by title, ignoring a different body (different content wrongly suppressed as the same)."""
    from gideon.connectors import notify
    store = Store(tmp_path / "g.db")
    _seed_receipt(store, request_id="old1", title="t", body="old steps", created_at="2026-10-16T10:00:00+00:00")
    seen = []
    out = notify.owner_push({"title": "t", "body": "new steps", "level": "active"},
                            Ctx(fake_run({"ok": True, "code": 200}, seen), store=store))
    assert "deduped" not in out and seen


def test_owner_push_dispatch_session_defaults_to_dry_run(tmp_path, monkeypatch):
    """Red when: a dev session (GIDEON_DISPATCH_SESSION set) also pushes for real by default — without the caller asking
    for real, there must be no remote call."""
    from gideon.connectors import notify
    monkeypatch.setenv("GIDEON_DISPATCH_SESSION", "sid-1")
    store = Store(tmp_path / "g.db")
    seen = []
    with pytest.raises(BeforeEffectError) as ei:
        notify.owner_push({"title": "t", "body": "b", "level": "active"},
                          Ctx(fake_run({"ok": True, "code": 200}, seen), store=store))
    assert "dry-run" in str(ei.value) and "real=true" in str(ei.value)
    assert not seen


def test_owner_push_dispatch_session_force_alone_does_not_skip_dry_run(tmp_path, monkeypatch):
    """Red when: force=true (without real=true) in a dev session is treated as "really push" — force only governs the 24h
    content dedup and can't substitute for "explicitly asked to push for real"."""
    from gideon.connectors import notify
    monkeypatch.setenv("GIDEON_DISPATCH_SESSION", "sid-1")
    store = Store(tmp_path / "g.db")
    seen = []
    with pytest.raises(BeforeEffectError) as ei:
        notify.owner_push({"title": "t", "body": "b", "level": "active", "force": True},
                          Ctx(fake_run({"ok": True, "code": 200}, seen), store=store))
    assert "dry-run" in str(ei.value)
    assert not seen


def test_owner_push_dispatch_session_real_true_sends_once(tmp_path, monkeypatch):
    """Red when: real=true in a dev session is still treated as dry-run (no remote call really made)."""
    from gideon.connectors import notify
    monkeypatch.setenv("GIDEON_DISPATCH_SESSION", "sid-1")
    store = Store(tmp_path / "g.db")
    seen = []
    out = notify.owner_push({"title": "t", "body": "b", "level": "active", "real": True},
                            Ctx(fake_run({"ok": True, "code": 200}, seen), store=store))
    assert out["ok"] and out["dispatch_session"] == "sid-1" and seen


def test_owner_push_dispatch_session_second_real_send_is_blocked(tmp_path, monkeypatch):
    """Red when: a second real=true in the same session still passes — each dispatch session may really push only once."""
    from gideon.connectors import notify
    monkeypatch.setenv("GIDEON_DISPATCH_SESSION", "sid-1")
    store = Store(tmp_path / "g.db")
    store.mark_attempt(notify.CAP_ID, "sid-1")
    seen = []
    with pytest.raises(BeforeEffectError) as ei:
        notify.owner_push({"title": "t", "body": "b", "level": "active", "real": True},
                          Ctx(fake_run({"ok": True, "code": 200}, seen), store=store))
    assert "dry-run" in str(ei.value) or "limit 1 per session" in str(ei.value)
    assert not seen


def test_owner_push_session_cap_covers_a_very_long_running_session(tmp_path, monkeypatch):
    """Red when: `_session_attempted` only looks back 48h — relay resumes / rate-limit backoff can rarely stretch one
    dispatch session beyond 48h, after which the same session id could push for real again, violating "at most once per
    session". Simulates a real push attempt 10 days ago, which must still block."""
    from gideon.connectors import notify
    monkeypatch.setenv("GIDEON_DISPATCH_SESSION", "sid-1")
    store = Store(tmp_path / "g.db")
    store.mark_attempt(notify.CAP_ID, "sid-1")
    store.db.execute("update capability_attempts set created_at=? where capability=? and tag=?",
                     ("2026-10-07T09:00:00+00:00", notify.CAP_ID, "sid-1"))
    seen = []
    with pytest.raises(BeforeEffectError):
        notify.owner_push({"title": "t", "body": "b", "level": "active", "real": True},
                          Ctx(fake_run({"ok": True, "code": 200}, seen), store=store))
    assert not seen


def test_owner_push_no_store_sends_normally():
    """Red when: test Ctx objects without store (the old shape used by other tests) crash — store is an optional dependency, not required."""
    from gideon.connectors import notify
    seen = []
    out = notify.owner_push({"title": "t", "body": "b", "level": "active"},
                            Ctx(fake_run({"ok": True, "code": 200}, seen)))
    assert out.get("ok") and seen


def test_verify_push_reports_dedup_flag():
    from gideon.connectors import notify
    ok, evidence = notify.verify_push({}, {"ok": True, "deduped": True}, Ctx(fake_run({}, [])))
    assert ok and evidence["deduped"] is True


# ---------- overview ----------

def test_overview_one_section_failing_does_not_hide_others(monkeypatch):
    # Red when: an unreadable NAS fails the whole overview / or unreadable is treated as normal
    from gideon.connectors import overview
    monkeypatch.setattr(overview.hosts, "reachability", lambda p, c: {
        "machines": [{"machine": "ha", "registered_status": "active"}, {"machine": "friday", "registered_status": "planned"}],
        "summary": {"reachable": [], "unreachable": ["ha", "friday"]}})
    monkeypatch.setattr(overview.nas, "health", lambda p, c: (_ for _ in ()).throw(BeforeEffectError("ssh timed out")))
    monkeypatch.setattr(overview.ubuntu, "containers", lambda p, c: {"findings": [], "ok": True})
    monkeypatch.setattr(overview.android, "checkin_status", lambda p, c: {
        "missing_cron_tags": [], "phone_power": {"powered": False, "low": True, "level": 9}})
    monkeypatch.setattr(overview.ha, "presence", lambda p, c: {"people": []})
    monkeypatch.setattr(overview.ha, "indoor_temperatures", lambda p, c: {"temperatures": []})
    monkeypatch.setattr(overview.netsec, "status", lambda p, c: {"findings": [], "ok": True})
    out = overview.home_overview({}, Ctx(None))
    text = "\n".join(out["attention"])
    assert not out["ok"] and "nas" in out["unreadable"]
    assert "ha 连不上" in text and "friday" not in text            # planned machines don't alarm
    assert "供电异常" in text and "ubuntu4" in out["sections"]


def test_netsec_stale_and_alerts_are_findings():
    # Red when: the patrol cron stopped for hours and the overview still says all is well
    from gideon.connectors import netsec
    out = netsec.status({}, Ctx(fake_run({"status": "NO_NEW_ALERT", "age_min": 240, "alerts": [],
                                         "services": {"ufw": "active", "fail2ban": "inactive"},
                                         "probes_pass": 14, "probes_total": 14}, [])))
    text = "\n".join(out["findings"])
    assert not out["ok"] and "240" in text and "fail2ban" in text
    ok = netsec.status({}, Ctx(fake_run({"age_min": 2, "alerts": [], "services": {"ufw": "active"},
                                        "probes_pass": 14, "probes_total": 14}, [])))
    assert ok["ok"] and ok["findings"] == []


# ---------- remote scripts: docker_status / netsec_status (really run in a local temp dir) ----------

def test_docker_status_node_parses_docker_ps(tmp_path, monkeypatch):
    # Red when: docker ps JSON fields renamed / the unhealthy check is lost
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "docker").write_text('#!/bin/sh\ncat <<"X"\n'
                                   '{"Names":"redis","Image":"redis:7","State":"running","Status":"Up 2 days (unhealthy)","RunningFor":"2 days"}\n'
                                   '{"Names":"old","Image":"mongo","State":"exited","Status":"Exited (62)","RunningFor":"3 days"}\nX\n')
    (bindir / "docker").chmod(0o755)
    arg = base64.b64encode(b"{}").decode()
    p = subprocess.run([sys.executable, str(NODE / "docker_status.py"), arg], capture_output=True, text=True,
                       env={"PATH": f"{bindir}:/usr/bin:/bin"})
    out = json.loads(p.stdout.strip().splitlines()[-1])
    by = {c["name"]: c for c in out["containers"]}
    assert by["redis"]["unhealthy"] and by["old"]["state"] == "exited"


def test_netsec_status_node_summarizes_latest(tmp_path):
    from datetime import datetime, timezone
    home = tmp_path / "hnm"
    home.mkdir()
    (home / "latest.json").write_text(json.dumps({
        "checked_utc": datetime.now(timezone.utc).isoformat(), "status": "WARNING",
        "alerts": [{"kind": "ssh_success_outside_baseline", "level": "WARNING", "summary": "unknown key"}],
        "services": {"ufw": "active"}, "health_probes": [{"ok": True}, {"ok": False}]}))
    (home / "cron.log").write_text("a\nb\n")
    out = run_node("netsec_status.py", {"home": str(home)})
    assert out["status"] == "WARNING" and out["alerts"][0]["kind"] == "ssh_success_outside_baseline"
    assert out["probes_pass"] == 1 and out["probes_total"] == 2 and out["age_min"] < 5
    assert out["recent_runs"] == ["a", "b"]
    assert out["triage"] == {"queued": 0, "recent": []}
    (home / "state" / "triage-queue").mkdir(parents=True)
    for i in range(3):
        (home / "state" / "triage-queue" / f"{i}.json").write_text("{}")
    (home / "state" / "triage-log.jsonl").write_text(json.dumps({"at": 1, "chain": "qwen:unavailable → claude:ok",
                                                                 "pushed": False, "verdicts": [{"verdict": "benign"}]}) + "\n")
    out = run_node("netsec_status.py", {"home": str(home)})
    assert out["triage"]["queued"] == 3 and out["triage"]["recent"][0]["verdicts"] == ["benign"]


def test_netsec_triage_backlog_is_a_finding():
    from gideon.connectors import netsec
    out = netsec.status({}, Ctx(fake_run({"age_min": 2, "alerts": [], "services": {}, "triage": {"queued": 4}}, [])))
    assert not out["ok"] and any("积压" in f for f in out["findings"])


# ---------- read-only collection helpers for the expert capability catalog ----------

def test_ha_config_entry_domains_sends_right_op_and_parses_domains():
    # Red when: the op name is misspelt / domains aren't passed back as is
    seen = []
    out = ha.config_entry_domains(Ctx(fake_run({"domains": ["hue", "tesla_fleet"]}, seen)))
    assert out == ["hue", "tesla_fleet"]
    assert payload_of(seen[0][0]) == {"op": "config_entries"}


def test_nas_installed_packages_returns_raw_text():
    from gideon.connectors import nas
    seen = []
    out = nas.installed_packages(Ctx(fake_run({"raw": "FileStation-1.4.3-1610: desc\n"}, seen)))
    assert out == "FileStation-1.4.3-1610: desc\n"
    argv, script = seen[0]
    assert argv[0] == "ssh" and nas.NAS_SSH in argv
    assert script == (NODE / "nas_packages.py").read_text()


def test_adb_packages_discovers_serial_then_lists_packages():
    # Red when: without a serial it doesn't look up `adb devices`, or doesn't filter rows with state!=device
    calls = []

    def run(argv, input=None, timeout=60):
        calls.append(argv)
        if argv[1] == "devices":
            return 0, "List of devices attached\n10.0.1.41:5555\tdevice\nemulator-5554\toffline\n", ""
        return 0, "package:com.wukongacademy.studentportal\npackage:com.android.vending\n", ""

    out = android.adb_packages(Ctx(run))
    assert out == {"com.wukongacademy.studentportal", "com.android.vending"}
    assert calls[0] == ["adb", "devices"]
    assert calls[1][:3] == ["adb", "-s", "10.0.1.41:5555"]


def test_adb_packages_no_device_raises_before_effect():
    out = "List of devices attached\nemulator-5554\toffline\n"
    with pytest.raises(BeforeEffectError, match="no connected phone"):
        android.adb_packages(Ctx(lambda argv, input=None, timeout=60: (0, out, "")))


def test_adb_packages_adb_devices_failure_raises_before_effect():
    with pytest.raises(BeforeEffectError, match="adb devices"):
        android.adb_packages(Ctx(lambda argv, input=None, timeout=60: (1, "", "adb: no such file")))


# ---- hosts.wifi_set_channel (fake router, no network) ----
def test_wifi_set_channel_handler_and_verify():
    cfg = {"hosts": [{"label": "router", "ip": "1.1.1.1", "iface": "eth6"}], "candidates": [1, 6, 11], "settle_s": 0}
    sent = []
    chanim = ("chanspec tx inbss obss nocat nopkt doze txop goodtx badtx glitch badplcp knoise idle timestamp\n"
              "0x1006 4 2 20 1 3 0 60 20 5 310 2 -90 60 1234\n==A\nassoclist AA:BB:CC:DD:EE:01\n==C\n6\n")

    def run(ip, cmd, timeout=20):
        sent.append(cmd)
        return (0, chanim)
    with pytest.raises(BeforeEffectError):
        hosts.wifi_set_channel({"channel": 3}, None, env=(cfg, run))
    assert sent == []
    out = hosts.wifi_set_channel({"channel": 6}, None, env=(cfg, run))
    assert out["channel"] == 6 and sent[0] == "/bin/sh -c 'nvram set wl0_chanspec=6; nvram commit; service restart_wireless'"
    ok, d = hosts.verify_wifi_set_channel({"channel": 6}, out, None, env=(cfg, run), sleep=lambda s: None)
    assert ok
    ok, _ = hosts.verify_wifi_set_channel({"channel": 11}, out, None, env=(cfg, run), sleep=lambda s: None)
    assert not ok
