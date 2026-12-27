# -*- coding: utf-8 -*-
"""services/tesla_fleet_telemetry/run.py: only tests the guard "don't start the container until certificates / config are ready";
⛔ never the `docker compose up` success path — it would really try to pull images and touch the network, violating the test seal."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUN_PY = ROOT / "services" / "tesla_fleet_telemetry" / "run.py"


def _load_run_module():
    # services/ is not a package in this repo; load the script module by file path (no sys.path changes, no module-level import shuffling).
    spec = importlib.util.spec_from_file_location("tesla_fleet_telemetry_run", RUN_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tesla_run = _load_run_module()


def test_service_registered_as_manual_not_auto_deployed():
    # Red when: the `tesla-fleet-telemetry` entry is deleted, or its kind changes to one that `deploy apply` starts automatically
    from gideon.dev.deploy import load_services
    svc = {s.id: s for s in load_services(ROOT)}["tesla-fleet-telemetry"]
    assert svc.kind == "manual" and svc.command == "bin/gideon-python services/tesla_fleet_telemetry/run.py"


def test_missing_files_lists_exactly_whats_missing(tmp_path):
    # Red when: config.json is ready but still listed as missing; or missing files aren't listed
    d = tmp_path / "rundir"
    d.mkdir()
    (d / "config.json").write_text("{}")
    missing = tesla_run.missing_files(d)
    assert not any("config.json" in m for m in missing)
    assert any("server.crt" in m for m in missing) and any("server.key" in m for m in missing)


def test_missing_files_empty_once_everything_exists(tmp_path):
    d = tmp_path / "rundir"
    (d / "certs").mkdir(parents=True)
    (d / "config.json").write_text("{}")
    (d / "certs" / "server.crt").write_text("x")
    (d / "certs" / "server.key").write_text("x")
    (d / "mosquitto").mkdir()
    (d / "mosquitto" / "mosquitto.conf").write_text("x")
    assert tesla_run.missing_files(d) == []


def run_subprocess(rundir: Path, path_extra: str = "") -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(RUN_PY)], capture_output=True, text=True, timeout=10,
                           env={"TESLA_TELEMETRY_RUNDIR": str(rundir), "PATH": f"{path_extra}:/usr/bin:/bin"})


def test_refuses_to_start_with_empty_rundir(tmp_path):
    # Red when: the guard is broken and docker compose runs even with an empty run directory (would really pull images over the network)
    out = run_subprocess(tmp_path / "rundir")
    assert out.returncode == 1
    assert "config.json" in out.stdout and "server.crt" in out.stdout and "server.key" in out.stdout


def test_proceeds_past_the_guard_once_everything_exists(tmp_path):
    # Red when: all three files are ready but the guard still blocks — a fake docker placeholder confirms execution really reaches `docker compose`
    # (no real container, only verifying the guard lets it through), ⛔ no network, no real container.
    d = tmp_path / "rundir"
    certs = d / "certs"
    certs.mkdir(parents=True)
    (d / "config.json").write_text("{}")
    (certs / "server.crt").write_text("x")
    (certs / "server.key").write_text("x")
    fake_bin = tmp_path / "bin"
    (d / "mosquitto").mkdir()
    (d / "mosquitto" / "mosquitto.conf").write_text("x")
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text("#!/bin/bash\necho fake-docker \"$@\"\n")
    docker.chmod(0o755)
    out = run_subprocess(d, path_extra=str(fake_bin))
    assert out.returncode == 0
    assert "fake-docker compose" in out.stdout


# ---- token refresh / certificate sync / 1.4 reconciliation ----

def _load(name):
    spec = importlib.util.spec_from_file_location(f"tesla_{name}", ROOT / "services" / "tesla_fleet_telemetry" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_scheduled_tasks_registered_on_server():
    # Red when: the token-refresh / cert-sync jobs are deleted, or the host changes to ubuntu4, which has no Gideon clone (can't be installed)
    from gideon.dev.deploy import load_services
    svc = {s.id: s for s in load_services(ROOT)}
    assert svc["tesla-token-refresh"].host == "server" and svc["tesla-token-refresh"].kind == "cron"
    assert svc["tesla-token-refresh"].command.endswith("tesla_token.py refresh")
    assert svc["tesla-cert-sync"].host == "server" and svc["tesla-cert-sync"].command.endswith("ops.py sync-certs")


class _FakeStore:
    """In-memory stand-in for the secret table: records every put, ⛔ never touches the real store."""
    def __init__(self, data):
        self.data, self.puts = dict(data), []

    def get(self, name):
        return self.data[name]

    def put(self, name, value):
        self.puts.append(name)
        self.data[name] = value
        return "sha"


def _tok_with_store(tmp_path, monkeypatch, data):
    tok = _load("tesla_token")
    fake = _FakeStore(data)
    monkeypatch.setattr(tok, "D", str(tmp_path))
    monkeypatch.setattr(tok, "PENDING", str(tmp_path / ".pending-user-token.json"))
    monkeypatch.setattr(tok.secretstore, "get", fake.get)
    monkeypatch.setattr(tok.secretstore, "put", fake.put)
    return tok, fake


def test_token_refresh_persists_rotated_refresh_token(tmp_path, monkeypatch):
    # Red when: after refresh the new refresh_token isn't written back (the old one is invalid, so the next round can't refresh), or the emergency copy remains after storing
    import io, json
    tok, fake = _tok_with_store(tmp_path, monkeypatch, {
        "tesla-app.env": "TESLA_CLIENT_ID=cid\nTESLA_CLIENT_SECRET=sec\n",
        "tesla-user-token.json": json.dumps({"access_token": "a0", "refresh_token": "r0"})})
    sent = []

    def fake_open(req, timeout=0):
        sent.append(req.data.decode())
        return io.BytesIO(json.dumps({"access_token": "a1", "refresh_token": "r1", "expires_in": 28800}).encode())
    monkeypatch.setattr(tok.urllib.request, "urlopen", fake_open)
    tok.refresh()
    assert "refresh_token=r0" in sent[0] and "sec" not in sent[0]
    saved = json.loads(fake.data["tesla-user-token.json"])
    assert saved["refresh_token"] == "r1" and saved["access_token"] == "a1" and "obtained_at" in saved
    assert not (tmp_path / ".pending-user-token.json").exists()


def test_token_put_failure_keeps_600_pending_copy_and_next_run_uses_it(tmp_path, monkeypatch):
    # Red when: on store failure the new refresh_token isn't kept (lost = can never refresh again), or the next round still uses the invalidated token from the store
    import io, json, os
    import pytest
    tok, fake = _tok_with_store(tmp_path, monkeypatch, {
        "tesla-app.env": "TESLA_CLIENT_ID=cid\n", "tesla-user-token.json": json.dumps({"refresh_token": "r0"})})
    monkeypatch.setattr(tok.urllib.request, "urlopen", lambda req, timeout=0: io.BytesIO(
        b'{"access_token":"a1","refresh_token":"r1"}'))

    def boom(name, value):
        raise RuntimeError("db down")
    monkeypatch.setattr(tok.secretstore, "put", boom)
    with pytest.raises(RuntimeError):
        tok.refresh()
    pend = tmp_path / ".pending-user-token.json"
    assert json.loads(pend.read_text())["refresh_token"] == "r1" and os.stat(pend).st_mode & 0o777 == 0o600
    sent = []
    monkeypatch.setattr(tok.urllib.request, "urlopen", lambda req, timeout=0: (sent.append(req.data.decode()), io.BytesIO(
        b'{"access_token":"a2","refresh_token":"r2"}'))[1])
    monkeypatch.setattr(tok.secretstore, "put", fake.put)
    tok.refresh()
    assert "refresh_token=r1" in sent[0] and not pend.exists()


def test_token_response_without_refresh_token_is_not_saved(tmp_path, monkeypatch):
    # Red when: a response lacking refresh_token still overwrites the store (replacing a working token with a dead one)
    import io, json
    import pytest
    tok, fake = _tok_with_store(tmp_path, monkeypatch, {
        "tesla-app.env": "TESLA_CLIENT_ID=cid\n", "tesla-user-token.json": json.dumps({"refresh_token": "r0"})})
    monkeypatch.setattr(tok.urllib.request, "urlopen", lambda req, timeout=0: io.BytesIO(b'{"error":"x"}'))
    with pytest.raises(SystemExit):
        tok.refresh()
    assert fake.puts == [] and json.loads(fake.data["tesla-user-token.json"])["refresh_token"] == "r0"


def test_exchange_accepts_callback_url_and_posts_secret(tmp_path, monkeypatch):
    # Red when: the code can't be extracted from the callback URL, or client_secret / redirect_uri are missing
    import io
    tok, _ = _tok_with_store(tmp_path, monkeypatch, {"tesla-app.env": "TESLA_CLIENT_ID=cid\nTESLA_CLIENT_SECRET=sec\n"})
    sent = []

    def fake_open(req, timeout=0):
        sent.append(req.data.decode())
        return io.BytesIO(b'{"access_token":"a","refresh_token":"r","expires_in":1}')
    monkeypatch.setattr(tok.urllib.request, "urlopen", fake_open)
    tok.exchange("https://tesla.home.example/auth/callback?code=ABC123&state=s")
    assert "code=ABC123" in sent[0] and "client_secret=sec" in sent[0] and "authorization_code" in sent[0]
    assert "redirect_uri=" in sent[0]


def test_tesla_runtime_has_no_local_credential_file_reads():
    # Red when: token / private key / env are read from local files again (bypassing the secret table; rotation would diverge from the store)
    for f in ("tesla_token.py", "ft_config.py"):
        txt = (ROOT / "services" / "tesla_fleet_telemetry" / f).read_text()
        for bad in ("join(D, 'user-token.json')", "join(D, 'tesla-app.env')", "join(D, 'app-key.pem')"):
            assert bad not in txt, (f, bad)


def test_ops_sync_certs_feeds_repo_script_over_ssh():
    # Red when: the repo script isn't fed via ssh stdin (falling back to the copy on 1.4), or a failing rc is swallowed
    ops = _load("ops")
    calls = []

    def fake_run(cmd, input=None, capture_output=True, timeout=0):
        calls.append((cmd, input))
        return subprocess.CompletedProcess(cmd, 0, stdout=b"ok", stderr=b"")
    assert ops.sync_certs(fake_run) == 0
    cmd, stdin = calls[0]
    assert cmd[0] == "ssh" and cmd[-2:] == ["sh", "-s"] and b"docker restart" in stdin
    assert ops.sync_certs(lambda *a, **k: subprocess.CompletedProcess(a[0], 3, stdout=b"", stderr=b"x")) == 3


def test_ops_diff_flags_any_drift_and_unreadable():
    # Red when: content on 1.4 differs / is unreadable and diff still returns 0 (making the "empty diff" acceptance meaningless)
    ops = _load("ops")
    d = ops.DIR

    def same(cmd, input=None, capture_output=True, timeout=0):
        return subprocess.CompletedProcess(cmd, 0, stdout=(d / cmd[-1].split("tesla-fleet-telemetry/")[1]).read_bytes(), stderr=b"")
    assert ops.diff(same) == 0
    assert ops.diff(lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, stdout=b"drift", stderr=b"")) == 1
    assert ops.diff(lambda cmd, **k: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"")) == 1


def test_no_secret_in_tracked_files():
    # Red when: config.base.json contains a real MQTT password (only the @@PW@@ placeholder is allowed)
    import json
    cfg = json.loads((ROOT / "services" / "tesla_fleet_telemetry" / "config.base.json").read_text())
    assert "password" not in cfg["mqtt"] and "username" not in cfg["mqtt"]
    assert cfg["mqtt"]["broker"] == "mosquitto:1883"
    tpl = (ROOT / "services" / "tesla_fleet_telemetry" / "mosquitto.conf.tpl").read_text()
    assert "remote_password @@PW@@" in tpl


def test_compose_fleet_telemetry_does_not_mount_mosquitto_dir():
    # Red when: the fleet-telemetry service mounts the mosquitto dir (exposing the bridge's HA credentials to the internet-facing container)
    txt = (ROOT / "services" / "tesla_fleet_telemetry" / "docker-compose.yml").read_text()
    ft, br = txt.split("  mosquitto:\n")
    assert "./mosquitto" not in ft and "./mosquitto/mosquitto.conf" in br
    assert "ports:" not in br


def test_bridge_topics_only_tesla_out():
    # Red when: the bridge gains in / both or other topics (HA-side messages could flow into the local broker, or other topics leak)
    tpl = (ROOT / "services" / "tesla_fleet_telemetry" / "mosquitto.conf.tpl").read_text()
    topics = [l.strip() for l in tpl.splitlines() if l.startswith("topic ")]
    assert topics == ["topic tesla/# out 1"]


def test_render_mosquitto_conf_600_and_password_from_store(tmp_path, monkeypatch):
    from gideon import secretstore
    monkeypatch.setattr(secretstore, "get", lambda name: "s3cret\n" if name == "tesla-mqtt.pw" else "")
    out = tesla_run.render_mosquitto_conf(tmp_path)
    assert out.stat().st_mode & 0o777 == 0o600
    assert "remote_password s3cret\n" in out.read_text() and "@@PW@@" not in out.read_text()


def test_compose_hardened_both_containers():
    # Red when: any container loses read_only / cap_drop ALL / memory limit / no-new-privileges (hardening)
    txt = (ROOT / "services" / "tesla_fleet_telemetry" / "docker-compose.yml").read_text()
    for svc in txt.split("\n  mosquitto:")[0], "  mosquitto:" + txt.split("\n  mosquitto:")[1]:
        for need in ("read_only: true", "cap_drop: [ALL]", "no-new-privileges", "mem_limit:", "cpus:", 'user: "1000:1000"'):
            assert need in svc, need
    assert "SUPPRESS_TLS_HANDSHAKE_ERROR_LOGGING=false" in txt  # the sweep relies on handshake-failure logs


def test_guard_8443_script_shape():
    # Red when: script syntax broken / CA·US source restriction lost / rate limiting lost / LAN (hairpin) not allowed / not hooked into DOCKER-USER
    p = ROOT / "services" / "tesla_fleet_telemetry" / "bin" / "guard-8443.sh"
    assert subprocess.run(["sh", "-n", str(p)], capture_output=True).returncode == 0
    txt = p.read_text()
    for need in ("ipdeny.com/ipblocks/data/aggregated/$cc-aggregated.zone", "! --match-set", "-s \"$LAN\" -j RETURN",
                 "hashlimit", "connlimit", "DOCKER-USER", "--ctorigdstport 8443", "ESTABLISHED,RELATED"):
        assert need in txt, need


TIRE_FIELDS = {"TpmsPressureFl", "TpmsPressureFr", "TpmsPressureRl", "TpmsPressureRr"}
PSI_PER_BAR = 100000 / 6894.757293168  # derived independently (1 bar = 1e5 Pa, 1 psi = 6894.757293168 Pa), not read from the constant under test


def test_ft_config_fields_scope_includes_tire_pressure_and_intervals_valid():
    # Red when: the four tire-pressure fields (restored; the HA tire entities depend on them) are removed, tire pressure gets a minimum_delta (readings diverge from vehicle_data),
    # an interval exceeds Tesla's 21600 s limit, or a required field is missing
    src = (ROOT / "services" / "tesla_fleet_telemetry" / "ft_config.py").read_text(encoding="utf-8")
    ns = {}
    exec(compile(src[:src.index("def main")], "ft_config.py", "exec"), {"__name__": "x"}, ns)
    fields = ns["FIELDS"]
    assert TIRE_FIELDS <= set(fields) and all("minimum_delta" not in fields[k] for k in TIRE_FIELDS)
    assert {"Soc", "RatedRange", "TpmsSoftWarnings", "TpmsHardWarnings", "Version", "Odometer", "Gear"} <= set(fields)
    assert "EstBatteryRange" not in fields
    assert all(1 <= v["interval_seconds"] < 21600 for v in fields.values())


def _load_entities():
    spec = importlib.util.spec_from_file_location("tesla_ha_entities", ROOT / "services" / "tesla_fleet_telemetry" / "ha_entities.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_ha_entities_cover_every_ft_field_and_keep_old_ids():
    # Red when: wanted fields (incl. tire pressure) produce no entity, old entity ids (read by tesla.status) change, or unit conversion is lost
    ents = _load_entities()
    text = ents.render("VIN123")
    src = (ROOT / "services" / "tesla_fleet_telemetry" / "ft_config.py").read_text(encoding="utf-8")
    ns = {}
    exec(compile(src[:src.index("def main")], "ft_config.py", "exec"), {"__name__": "x"}, ns)
    for f in {**ns["FIELDS"], **ns["LOCATION_FIELDS"]}:
        assert f"/v/{f}\"" in text, f
    assert "EstBatteryRange" not in text
    from gideon.connectors import tesla
    for eid in tesla.ENTITIES.values():
        kind, _, obj = eid.partition(".")
        assert f"unique_id: {obj}\n" in text, eid
    assert "* 1.609344" in text and "VIN123" in text


def test_ha_entities_unique_ids_distinct_and_each_has_topic():
    import re
    text = _load_entities().render("V")
    ids = re.findall(r"unique_id: (\S+)", text)
    assert len(ids) == len(set(ids)) >= 45
    assert len(re.findall(r"state_topic: ", text)) == len(ids)


def test_scripts_import_gideon_without_pythonpath():
    """cron runs the script directly with bin/gideon-python and no PYTHONPATH: the script must import gideon on its own (removing the sys.path bootstrap turns this red)."""
    import os
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    py = ROOT / "bin" / "gideon-python"
    for name in ("tesla_token.py", "ft_config.py"):
        code = (
            "import sys;sys.path=[p for p in sys.path if not p.endswith('src')];"
            "import runpy;runpy.run_path(%r, run_name='not_main')" % str(ROOT / "services" / "tesla_fleet_telemetry" / name)
        )
        r = subprocess.run([str(py), "-c", code], env=env, capture_output=True, text=True, cwd="/")
        # after import, reading the secret table may fail in a worktree without config; unrelated here — this only locks `import gideon` itself
        assert "No module named" not in r.stderr, r.stderr[-400:]


def _ft_ns():
    src = (ROOT / "services" / "tesla_fleet_telemetry" / "ft_config.py").read_text(encoding="utf-8")
    ns = {"__name__": "x"}  # single namespace: fields_for / _scp must see module-level imports
    exec(compile(src[:src.index("def main")], "ft_config.py", "exec"), ns)
    return ns


def _jwt(scp):
    import base64, json
    body = base64.urlsafe_b64encode(json.dumps({"scp": scp}).encode()).decode().rstrip("=")
    return "h." + body + ".sig"


def test_authorize_url_asks_location_never_command_scopes():
    # Red when: the authorization link doesn't request vehicle_location, or includes vehicle-control scopes like vehicle_cmds (design decision: no vehicle commands),
    # the callback URL differs from the one used by exchange (redirect_uri mismatch on token exchange), or prompt_missing_scopes is missing (already-authorized users won't see the consent page again)
    import urllib.parse
    tok = _load("tesla_token")
    u = urllib.parse.urlparse(tok.authorize_url("cid", state="s1"))
    q = urllib.parse.parse_qs(u.query)
    assert u.netloc == "auth.tesla.com" and q["client_id"] == ["cid"] and q["response_type"] == ["code"]
    scopes = set(q["scope"][0].split(" "))
    assert scopes == {"openid", "offline_access", "vehicle_device_data", "vehicle_location"}
    assert not scopes & {"vehicle_cmds", "vehicle_charging_cmds", "energy_cmds"}
    assert q["redirect_uri"] == [tok.REDIRECT] and q["prompt_missing_scopes"] == ["true"] and q["state"] == ["s1"]


def test_authorize_url_refuses_if_command_scope_added(monkeypatch):
    # Red when: someone adds vehicle_cmds to SCOPES and the link is still generated
    import pytest
    tok = _load("tesla_token")
    monkeypatch.setattr(tok, "SCOPES", tok.SCOPES + ("vehicle_cmds",))
    with pytest.raises(SystemExit):
        tok.authorize_url("cid")


def test_scopes_of_reads_scp_from_token_payload():
    # Red when: the scp readback can't be decoded (base64 padding / wrong segment), so "token scp contains vehicle_location" can't be verified
    tok = _load("tesla_token")
    assert tok.scopes_of(_jwt(["openid", "vehicle_location"])) == ["openid", "vehicle_location"]
    assert tok.scopes_of(_jwt(None)) == []


def test_destination_fields_only_pushed_when_token_has_location_scope():
    # Red when: Destination* is configured without vehicle_location in the token (Tesla rejects the whole config), or is omitted / not 60 s while driving when the scope exists
    ns = _ft_ns()
    without = ns["fields_for"](ns["_scp"](_jwt(["openid", "vehicle_device_data"])))
    assert not [k for k in without if k.startswith("Destination")] and set(without) == set(ns["FIELDS"])
    full = ns["fields_for"](ns["_scp"](_jwt(["vehicle_device_data", "vehicle_location"])))
    assert {"DestinationName", "DestinationLocation"} <= set(full)
    assert full["DestinationName"]["interval_seconds"] == 60 and full["DestinationLocation"]["interval_seconds"] == 60
    assert all(1 <= v["interval_seconds"] < 21600 for v in full.values())


def test_destination_location_entity_has_lat_lon_attributes():
    # Red when: the destination coordinate entity lacks latitude/longitude attributes (unusable on map cards) or the name entity id changed
    text = _load_entities().render("V")
    assert "unique_id: tesla_destination\n" in text and "unique_id: tesla_destination_location\n" in text
    blk = text[text.index("unique_id: tesla_destination_location"):].split("    - name:")[0]
    assert 'json_attributes_topic: "tesla/V/v/DestinationLocation"' in blk and "'latitude': v.latitude" in blk


def _ft_fields():
    return _ft_ns()["FIELDS"]


def _deliver(changes, interval):
    """Vehicle semantics: send on change; changes within interval of the last send are throttled (only the latest kept). Returns (sent, still held)."""
    sent, last_t, pending = [], None, None
    for t, v in changes:
        if last_t is None or t - last_t >= interval:
            sent.append((t, v)); last_t = t; pending = None
        else:
            pending = (t, v)
    return sent, pending


def test_door_close_replay_1105_timeline():
    """Replays a real incident: door opened and sent → closed 250 s later → then disconnected. Red: DoorState interval back to 300 → the close is throttled and lost."""
    changes = [(0, {"PassengerFront": True}), (250, {})]
    sent, _ = _deliver(changes, _ft_fields()["DoorState"]["interval_seconds"])
    assert sent[-1][1] == {}, "the door-close must be sent before the car disconnects"
    sent300, pending = _deliver(changes, 300)  # old config = the bug
    assert sent300[-1][1] == {"PassengerFront": True} and pending is not None


def test_state_fields_interval_small():
    # Red: any door / window / lock sentinel interval > 10
    f = _ft_fields()
    for k in ("DoorState", "FdWindow", "FpWindow", "RdWindow", "RpWindow", "Locked", "SentryMode"):
        assert f[k]["interval_seconds"] <= 10, k


def test_charge_state_and_port_report_on_change_1221_replay():
    """Replay: after Stopped (unplugged) the car reports Disconnected at 40 s and Starting (plugged back) at 150 s;
    with DetailedChargeState throttled to 300 s both are held 5 minutes and the unplug is invisible. Red if: interval back to 300 → Disconnected lost."""
    f = _ft_fields()
    assert f["DetailedChargeState"]["interval_seconds"] <= 10 and f["ChargePortDoorOpen"]["interval_seconds"] <= 10
    changes = [(0, "Stopped"), (40, "Disconnected"), (150, "Starting"), (300, "Charging")]
    sent, _ = _deliver(changes, f["DetailedChargeState"]["interval_seconds"])
    assert [v for _, v in sent] == ["Stopped", "Disconnected", "Starting", "Charging"]
    sent300, _ = _deliver(changes, 300)    # old config = the bug: only Stopped, Charging, no Disconnected between
    assert [v for _, v in sent300] == ["Stopped", "Charging"]
    # the energy counter is a continuous increment, interval not lowered (1 s would report every 0.1 kWh): still 300 s + the 0.1 kWh change threshold
    assert f["ACChargingEnergyIn"] == {"interval_seconds": 300, "minimum_delta": 0.1}


def test_door_entity_unavailable_when_disconnected_and_connectivity_sensor():
    # Red: door availability_topic removed, the Connectivity entity gone, or the connectivity record not wired to mqtt (the latest-connection automation
    # subscribes to it; doors / Connectivity follow the automation's connectivity_latest; behavior replays in test_connectivity_latest_replay_1121_*)
    import json
    text = _load_entities().render("V")
    assert "unique_id: tesla_connectivity" in text
    assert 'availability_topic: "tesla/V/connectivity_latest"' in _blk(text, "tesla_door_open")
    assert _link_auto(text)["triggers"] == [{"trigger": "mqtt", "topic": "tesla/V/connectivity"}]
    cfg = json.loads((ROOT / "services" / "tesla_fleet_telemetry" / "config.base.json").read_text())
    assert cfg["records"]["connectivity"] == ["mqtt"]


# ---- Trust only the latest connection: replay the generated automation JSON step by step on a minimal HA / broker ----
# The three templates below need HA filters / tests (from_json, is mapping, is string) that Python can't eval, so equivalents are given here;
# verified on HA's /api/template. If they change in the generated output → _render can't find them → red; re-verify on HA after changing.
_HA_ONLY = {
    "{{ trigger.payload | from_json(none) }}": lambda v: _json_or_none(v["trigger"].payload),
    "{{ m.Status if m is mapping and m.Status is string else '' }}": lambda v: _str_key(v["m"], "Status"),
    "{{ m.ConnectionId if m is mapping and m.ConnectionId is string else '' }}": lambda v: _str_key(v["m"], "ConnectionId"),
    "{{ m.CreatedAt if m is mapping and m.CreatedAt is string else '' }}": lambda v: _str_key(v["m"], "CreatedAt"),
    "{{ 'ON' if (value | from_json(none)).Status == 'CONNECTED' else 'OFF' }}":
        lambda v: "ON" if _str_key(_json_or_none(v["value"]), "Status") == "CONNECTED" else "OFF",
}


def _json_or_none(s):
    import json
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return None


def _str_key(m, k):
    return m[k] if isinstance(m, dict) and isinstance(m.get(k), str) else ""


def _link_auto(text):
    """The automation section (written as JSON) in the generated YAML → the single automation."""
    import json
    body = text[text.index("\nautomation:\n") + len("\nautomation:\n"):text.index("\nmqtt:\n")]
    autos = json.loads(body)
    assert len(autos) == 1
    return autos[0]


class _Crash(Exception):
    pass


class _MiniHA:
    """Minimal broker (retained table) + HA (input_text state, steps through the generated automation, reads availability from the generated entity config).
    Only knows the actions / conditions used in the generated output; anything else → raises (test red; confirm semantics on HA first)."""

    def __init__(self, text):
        import re
        self.auto = _link_auto(text)
        it = text[text.index("input_text:\n"):text.index("\nautomation:\n")]
        self.text_ids = ["input_text." + x for x in re.findall(r"^  (\w+):$", it, re.M)]
        self.initial = re.search(r"^    initial: (.*)$", it, re.M)
        self.retained, self.state, self.persisted = {}, {t: "unknown" for t in self.text_ids}, {}
        self.clock = 1_795_000_000.0  # HA's now() (unix s); car() advances it by CreatedAt
        self.crash_after_save = False  # True = HA crashes after persisting, before publish (restart needed afterwards)
        door = _blk(text, "tesla_door_open")
        self.door_avail = re.search(r'availability_topic: "([^"]+)"', door).group(1)
        self.door_tpl = re.search(r'availability_template: "(.*)"\n', door).group(1).replace('\\"', '"')
        conn = _blk(text, "tesla_connectivity")
        self.conn_topic = re.search(r'state_topic: "([^"]+)"', conn).group(1)
        self.conn_tpl = re.search(r'value_template: "(.*)"\n', conn).group(1).replace('\\"', '"')

    def _render(self, tpl, v):
        from types import SimpleNamespace
        if tpl in _HA_ONLY:
            return _HA_ONLY[tpl](v)
        assert tpl.startswith("{{ ") and tpl.endswith(" }}") and "|" not in tpl and " is " not in tpl, tpl
        ns = {**v, "states": lambda e: self.state[e], "int": int, "now": lambda: self.clock, "as_timestamp": lambda d: d}
        ns.setdefault("trigger", SimpleNamespace(payload=None))
        return eval(tpl[3:-3], {"__builtins__": {}}, ns)  # verdict expressions only use syntax equivalent in Python / Jinja (ha_entities.VERDICT_EXPR)

    def _run(self, actions, v):
        for a in actions:
            if "variables" in a:
                for k, t in a["variables"].items():
                    v[k] = self._render(t, v)
            elif "choose" in a:
                for opt in a["choose"]:
                    assert all(c["condition"] == "template" for c in opt["conditions"])
                    if all(self._render(c["value_template"], v) for c in opt["conditions"]):
                        self._run(opt["sequence"], v)
                        break
            elif a.get("action") == "input_text.set_value":
                self.state[a["target"]["entity_id"]] = str(self._render(a["data"]["value"], v))
            elif a.get("action") == "homeassistant.save_persistent_states":
                self.persisted = dict(self.state)
                if self.crash_after_save:
                    raise _Crash()
            elif a.get("action") == "mqtt.publish":
                assert a["data"]["retain"] is True  # not retained → doors lose state again after HA restart / mqtt.reload
                assert "{{" not in a["data"]["topic"]
                self.retained[a["data"]["topic"]] = self._render(a["data"]["payload"], v)
            else:
                raise AssertionError(f"replay doesn't know action {a}")

    def deliver(self, topic, payload):
        """The broker delivers one message to HA's subscribers (the automation's mqtt trigger)."""
        from types import SimpleNamespace
        for t in self.auto["triggers"]:
            if t["trigger"] == "mqtt" and t["topic"] == topic:
                try:
                    self._run(self.auto["actions"], {"trigger": SimpleNamespace(payload=payload)})
                except _Crash:
                    self.crash_after_save = False

    def car(self, status, cid, at, ha_up=True):
        """fleet-telemetry publishes one connectivity message (retained, same format as production on 1.4); ha_up=False = HA is down, only the broker's retained is updated."""
        import json
        from datetime import datetime
        try:
            self.clock = max(self.clock, datetime.fromisoformat(at).timestamp())
        except ValueError:
            self.clock += 1
        topic, payload = "tesla/V/connectivity", json.dumps({"ConnectionId": cid, "CreatedAt": at, "Status": status},
                                                            separators=(",", ":"))
        self.retained[topic] = payload
        if ha_up:
            self.deliver(topic, payload)

    def restart(self, after=60):
        """HA restart (worst case: crash) / resubscribe, back up after `after` seconds: input_text restores the last persisted value (save_persistent_states;
        HA normally flushes every 15 min; periodic flushes aren't simulated), reset if initial is configured; the automation receives the raw retained again."""
        self.clock += after
        for t in self.text_ids:
            self.state[t] = self.initial.group(1).strip('"') if self.initial else self.persisted.get(t, "unknown")
        if "tesla/V/connectivity" in self.retained:
            self.deliver("tesla/V/connectivity", self.retained["tesla/V/connectivity"])

    def door_available(self):
        p = self.retained.get(self.door_avail)
        return p is not None and self._render(self.door_tpl, {"value": p}) == "ON"

    def connectivity(self):
        p = self.retained.get(self.conn_topic)
        return None if p is None else self._render(self.conn_tpl, {"value": p})


# Container logs from tesla-fleet-telemetry on 1.4 (socket_connected txid = ConnectionId; disconnects matched to connections by duration_sec)
_E1121 = [("CONNECTED", "ea162b95-6c2f-471b-8211-89821477ed34", "2026-11-21T22:07:12Z", True),
          ("DISCONNECTED", "ea162b95-6c2f-471b-8211-89821477ed34", "2026-11-21T22:07:12Z", False),
          ("CONNECTED", "133c74fa-163c-425e-8e88-c881094afc68", "2026-11-21T22:09:55Z", True),
          ("DISCONNECTED", "133c74fa-163c-425e-8e88-c881094afc68", "2026-11-21T22:10:10Z", False),
          ("CONNECTED", "993e0ead-ce1b-476e-87d1-be7b212095b6", "2026-11-21T22:12:46Z", True),
          ("CONNECTED", "40b88cd4-7b6f-42ed-879b-ad9d7d11803b", "2026-11-21T22:40:39Z", True),   # new connection arrives first
          ("DISCONNECTED", "993e0ead-ce1b-476e-87d1-be7b212095b6", "2026-11-21T22:41:20Z", True)]  # old connection disconnects later


def test_connectivity_latest_replay_1121_out_of_order():
    """Replay of a real sequence: old connection 993e… DISCONNECTED only after new connection 40b8… CONNECTED → doors still available (the car kept pushing);
    HA restart (crash) then receiving the raw retained (old DISCONNECTED) → still available; the car really disconnects (latest connection DISCONNECTED) → unavailable,
    still unavailable after restart. Red: verdict accepts any DISCONNECTED again (= pre-fix behavior), doors / Connectivity follow raw connectivity again, publish
    not retained, input_text configured with initial or no save_persistent_states after connect (restart restores the old id list), action structure changed so the replay can't recognize it."""
    ha = _MiniHA(_load_entities().render("V"))
    assert ha.door_available() is False  # no connection message yet
    for status, cid, at, want in _E1121:
        ha.car(status, cid, at)
        assert ha.door_available() is want, (status, cid[:8])
        assert ha.connectivity() == ("ON" if want else "OFF"), (status, cid[:8])
    assert ha._render(ha.door_tpl, {"value": ha.retained["tesla/V/connectivity"]}) == "OFF"  # raw really is stuck on disconnected (the bug's precondition)
    assert ha.state["input_text.tesla_connection_id"] == _E1121[5][1]  # currently 40b8; old 993e removed from the list after disconnecting
    ha.restart()
    assert ha.door_available() is True
    ha.car("DISCONNECTED", "40b88cd4-7b6f-42ed-879b-ad9d7d11803b", "2026-11-22T06:00:00Z")  # the car really went to sleep
    assert ha.door_available() is False and ha.connectivity() == "OFF"
    ha.restart()
    assert ha.door_available() is False
    ha.car("CONNECTED", "5c1d0000-0000-4000-8000-000000000001", "2026-11-22T07:00:00Z")  # wakes up with a new connection
    assert ha.door_available() is True
    ha.car("CONNECTED", "6e2f0000-0000-4000-8000-000000000002", "2026-11-22T07:10:00Z")  # switches connections again
    ha.car("DISCONNECTED", "5c1d0000-0000-4000-8000-000000000001", "2026-11-22T07:10:41Z")  # the old one disconnects only 41 s later
    assert ha.door_available() is True and ha.connectivity() == "ON"


def test_connectivity_latest_conservative_when_unknown_or_malformed():
    """Red: with the latest id unknown (first deploy, input_text empty / unknown) an old DISCONNECTED is ignored (doors available out of nowhere), a disconnect without ConnectionId
    is ignored, or a bad payload / unknown Status changes the online state."""
    for first in ("unknown", ""):
        ha = _MiniHA(_load_entities().render("V"))
        ha.state["input_text.tesla_connection_id"] = first
        ha.retained["tesla/V/connectivity_latest"] = '{"ConnectionId":"x","Status":"CONNECTED"}'
        ha.car("DISCONNECTED", "993e0ead-ce1b-476e-87d1-be7b212095b6", "2026-11-21T22:41:20Z")
        assert ha.door_available() is False, repr(first)
    ha = _MiniHA(_load_entities().render("V"))
    ha.car("CONNECTED", "40b88cd4-7b6f-42ed-879b-ad9d7d11803b", "t")
    before = dict(ha.retained)
    for bad in ("not json", "null", '{"Status":"WEIRD","ConnectionId":"zz"}', '{"ConnectionId":"zz"}', '[1,2]'):
        ha.deliver("tesla/V/connectivity", bad)
    assert ha.retained == before and ha.door_available() is True
    ha.deliver("tesla/V/connectivity", '{"Status":"DISCONNECTED"}')  # disconnect without id: can't tell which → treat as disconnected
    assert ha.door_available() is False
    ha.deliver("tesla/V/connectivity", '{"Status":"CONNECTED"}')  # connect without id: can't record → no change (⛔ never online out of nowhere)
    assert ha.door_available() is False


def test_connectivity_latest_missed_connect_while_ha_down_is_conservative():
    """Review finding: while HA was down it missed new connection B's CONNECTED and on startup only gets B's retained DISCONNECTED → treat as disconnected (B is unseen and can only be
    newer than the remembered one), ⛔ not ignored as an old connection while keeping the car online. A connection switch while HA is down (on startup only the remembered latest connection's DISCONNECTED) → also disconnected;
    self-heals on the car's next connection (known window, conservative). Red: the verdict ignores unseen ids as old connections."""
    b = "bbbb0000-0000-4000-8000-00000000000b"
    for tail in ([("CONNECTED", b), ("DISCONNECTED", b)],  # B connects and disconnects, HA misses all of it
                 [("CONNECTED", b), ("DISCONNECTED", "40b88cd4-7b6f-42ed-879b-ad9d7d11803b")]):  # connection switch exactly while HA is down
        ha = _MiniHA(_load_entities().render("V"))
        for status, cid, at, _ in _E1121:
            ha.car(status, cid, at)
        assert ha.door_available() is True
        for status, cid in tail:
            ha.car(status, cid, "2026-11-22T06:00:00Z", ha_up=False)
        ha.restart()
        assert ha.door_available() is False, tail
        ha.car("CONNECTED", "cccc0000-0000-4000-8000-00000000000c", "2026-11-22T07:00:00Z")
        assert ha.door_available() is True  # self-heals on the car's next connection


# Logs from 1.4: 40b8 really disconnects (duration 20770 s), two instantly-dropped connections, then 5fbe comes online
_E1122 = [("DISCONNECTED", "40b88cd4-7b6f-42ed-879b-ad9d7d11803b", False),
          ("CONNECTED", "33610204-0000-4000-8000-000000000000", True), ("DISCONNECTED", "33610204-0000-4000-8000-000000000000", False),
          ("CONNECTED", "3ea60a39-51af-4da1-a779-026bedbdda6b", True), ("DISCONNECTED", "3ea60a39-51af-4da1-a779-026bedbdda6b", False),
          ("CONNECTED", "5fbec8a4-1239-4a95-84e8-4ef56144ab5d", True)]


def test_connectivity_latest_quick_reconnects_do_not_push_out_old_connection():
    """Review finding: instantly-dropped connections must not push still-open old connections out of the list (otherwise the old connection's late disconnect = unseen → the online car is marked offline).
    Red: on a new connection a disconnected head isn't dropped, head disconnects aren't marked `-`, no cap (set_value fails beyond 255 chars), the same CONNECTED replay piles up in the list."""
    ha = _MiniHA(_load_entities().render("V"))
    for status, cid, at, _ in _E1121:
        ha.car(status, cid, at)
    for status, cid, want in _E1122:  # real sequence
        ha.car(status, cid, "2026-11-22T04:27:00Z")
        assert ha.door_available() is want, (status, cid[:8])
    assert ha.state["input_text.tesla_connection_id"] == "5fbec8a4-1239-4a95-84e8-4ef56144ab5d"
    old = "0a0a0000-0000-4000-8000-00000000000a"  # old connection still open; the car's network flaps: ten instant drops, then new connects
    ha.car("CONNECTED", old, "t")
    for i in range(10):
        ha.car("CONNECTED", f"{i:08x}-1111-4000-8000-000000000000", "t")
        ha.car("DISCONNECTED", f"{i:08x}-1111-4000-8000-000000000000", "t")
    ha.car("CONNECTED", "0b0b0000-0000-4000-8000-00000000000b", "t")
    for _ in range(3):
        ha.restart()  # raw retained = the last CONNECTED; replay: list unchanged
    assert ha.state["input_text.tesla_connection_id"].split(",") == ["0b0b0000-0000-4000-8000-00000000000b", old,
                                                                     "5fbec8a4-1239-4a95-84e8-4ef56144ab5d"]
    ha.car("DISCONNECTED", old, "t")
    assert ha.door_available() is True
    for i in range(10):  # ten simultaneously open old connections: the list is capped, never over 255 chars
        ha.car("CONNECTED", f"{i:08x}-2222-4000-8000-000000000000", "t")
    known = ha.state["input_text.tesla_connection_id"]
    assert len(known.split(",")) == 6 and len(known) <= 255 and known.split(",")[0].startswith("00000009-2222")


def test_connectivity_latest_stale_connected_and_crash_before_publish():
    """Review finding: a redelivered CONNECTED of an old connection ⛔ must not be promoted back to head (its later disconnect would mark the online new connection offline); if HA crashes after persisting
    but before publish, the next stale / replay message must republish from the list, ⛔ never leaving LINK_TOPIC stuck on the old state. After an unseen id's disconnect, an old connection's stale
    ⛔ must not bring the car back online. Red: stale doesn't republish / republishes a hardcoded CONNECTED, an old id's CONNECTED treated as connect, unseen disconnect doesn't mark the head `-`."""
    import json
    a, b = _E1121[4][1], _E1121[5][1]  # 993e old, 40b8 new
    ha = _MiniHA(_load_entities().render("V"))
    ha.car("CONNECTED", a, "t")
    ha.car("CONNECTED", b, "t")
    ha.car("CONNECTED", a, "t")  # QoS1 redelivery of the old connection's CONNECTED
    ha.car("DISCONNECTED", a, "t")
    assert ha.door_available() is True and json.loads(ha.retained["tesla/V/connectivity_latest"])["ConnectionId"] == b
    ha.car("CONNECTED", b, "t")  # head's CONNECTED redelivered after other messages: list unchanged (⛔ no duplicate taking a slot)
    assert ha.state["input_text.tesla_connection_id"] == b and ha.door_available() is True
    ha.car("DISCONNECTED", b, "t")
    ha.car("CONNECTED", b, "t")  # redelivered CONNECTED of a disconnected connection: ⛔ never back online
    assert ha.door_available() is False
    ha = _MiniHA(_load_entities().render("V"))
    ha.car("CONNECTED", a, "t")
    ha.crash_after_save = True
    ha.car("CONNECTED", b, "t")  # persisted but not published
    ha.car("DISCONNECTED", a, "t", ha_up=False)
    ha.restart()
    assert ha.door_available() is True and json.loads(ha.retained["tesla/V/connectivity_latest"])["ConnectionId"] == b
    ha.crash_after_save = True
    ha.car("DISCONNECTED", b, "t")  # car really sleeps: persisted but not published
    assert ha.door_available() is True  # still the old state (HA died)
    ha.restart()
    assert ha.door_available() is False
    ha = _MiniHA(_load_entities().render("V"))
    ha.car("CONNECTED", a, "t")
    ha.car("CONNECTED", b, "t")
    ha.car("DISCONNECTED", "dddd0000-0000-4000-8000-00000000000d", "t")  # unseen id disconnects: conservatively treated as disconnected
    ha.car("DISCONNECTED", a, "t")  # then the old connection's disconnect: stale, republish per head (disconnected)
    assert ha.door_available() is False


def test_connectivity_latest_ha_down_head_then_old_disconnect_is_offline():
    """Review finding (high): while HA is down head B disconnects first and old connection A later; on startup only A's retained disconnect arrives, ⛔ which must not be ignored as an old connection
    while treating the long-dead B as online (doors showing stale state). An old connection dropping later than STALE_WINDOW → also conservatively disconnected. An immediate QoS1 redelivery of the same message
    = replay, no state change. Red: the stale verdict ignores the window / uses the wrong time, replay doesn't recognize the same message."""
    a, b = "aaaa0000-0000-4000-8000-00000000000a", "bbbb0000-0000-4000-8000-00000000000b"
    ha = _MiniHA(_load_entities().render("V"))
    ha.car("CONNECTED", a, "2026-11-22T08:00:00Z")
    ha.car("CONNECTED", b, "2026-11-22T08:00:10Z")
    assert ha.door_available() is True
    ha.car("DISCONNECTED", b, "2026-11-22T08:00:20Z", ha_up=False)
    ha.car("DISCONNECTED", a, "2026-11-22T08:00:40Z", ha_up=False)
    ha.restart(after=600)
    assert ha.door_available() is False
    ha = _MiniHA(_load_entities().render("V"))
    ha.car("CONNECTED", a, "2026-11-22T08:00:00Z")
    ha.car("CONNECTED", b, "2026-11-22T08:00:10Z")
    ha.car("DISCONNECTED", a, "2026-11-22T08:06:00Z")  # old connection lingered almost 6 minutes: ambiguous → conservative
    assert ha.door_available() is False
    ha = _MiniHA(_load_entities().render("V"))
    ha.car("CONNECTED", a, "2026-11-22T08:00:00Z")
    ha.car("CONNECTED", b, "2026-11-22T08:00:10Z")
    ha.car("DISCONNECTED", a, "2026-11-22T08:00:51Z")
    before = dict(ha.state)
    ha.deliver("tesla/V/connectivity", ha.retained["tesla/V/connectivity"])  # immediate QoS1 redelivery
    assert ha.state == before and ha.door_available() is True


def test_connectivity_latest_set_then_save_then_publish():
    # Red: in state-changing branches the order of set_value / save_persistent_states / publish is reversed (announcing before persisting; a crash in between restores the old
    # state), one input_text write is missing; or the replay branch writes state (replay only republishes, never changes state)
    ch = _link_auto(_load_entities().render("V"))["actions"][5]["choose"]
    write = ["input_text.set_value", "input_text.set_value", "homeassistant.save_persistent_states", "mqtt.publish"]
    assert [x.get("action") for x in ch[0]["sequence"]] == write and [x.get("action") for x in ch[1]["sequence"]] == write
    assert {x["target"]["entity_id"] for x in ch[0]["sequence"][:2]} == {"input_text.tesla_connection_id",
                                                                         "input_text.tesla_connection_meta"}
    assert [x.get("action") for x in ch[2]["sequence"]] == ["mqtt.publish"]


def test_connectivity_latest_automation_queued_and_vin_only_in_topics():
    # Red: mode isn't queued (single drops the second of two close messages, parallel / restart reorder or interrupt set_value), the automation id changed
    # (HA would keep an extra old one), or the VIN appears outside the topic (alias / description show up in the HA UI and logs)
    import json
    a = _link_auto(_load_entities().render("WVIN1234567890ABC"))
    assert a["mode"] == "queued" and a["id"] == "tesla_connectivity_latest"
    assert "WVIN" not in json.dumps({k: v for k, v in a.items() if k not in ("triggers", "actions")})


def _blk(text, uid):
    """The entity block with unique_id uid in the generated YAML (up to the next entity)."""
    i = text.index(f"unique_id: {uid}\n")
    j = text.find("    - name:", i)
    return text[i:] if j < 0 else text[i:j]


def test_tire_pressure_entities_psi_state_bar_and_recommended_attrs(monkeypatch):
    # Red when: the four tire entity ids aren't tesla_tire_pressure_<front|rear>_<left|right> (or reuse the removed _fl ids),
    # wrong conversion factor (psi ≠ bar × 14.5038), not psi / pressure / measurement, attributes lose raw bar / recommended pressure / source, or front/rear recommendations swapped
    import re
    ents = _load_entities()
    monkeypatch.setattr(ents, "RCP", {"front": 2.8, "rear": 3.1})  # front ≠ rear, so a swap is visible
    text = ents.render("V")
    want = {"front_left": ("TpmsPressureFl", 2.8), "front_right": ("TpmsPressureFr", 2.8),
            "rear_left": ("TpmsPressureRl", 3.1), "rear_right": ("TpmsPressureRr", 3.1)}
    for pos, (field, rcp) in want.items():
        b = _blk(text, f"tesla_tire_pressure_{pos}")
        assert f'state_topic: "tesla/V/v/{field}"' in b and f'json_attributes_topic: "tesla/V/v/{field}"' in b, pos
        assert 'unit_of_measurement: "psi"' in b and "device_class: pressure" in b and "state_class: measurement" in b, pos
        k = float(re.search(r"\(v \* ([0-9.]+)\) \| round\(1\)", b).group(1))
        assert abs(k - PSI_PER_BAR) < 1e-6, pos
        assert "'bar': v," in b and f"'recommended_bar': {rcp}," in b and "'recommended_source': 'Fleet API vehicle_data" in b, pos
        assert abs(float(re.search(r"'recommended_psi': ([0-9.]+)", b).group(1)) - rcp * PSI_PER_BAR) < 0.05, pos
    assert "tesla_tire_pressure_fl\n" not in text
    # Real readings (vehicle_data) → psi HA should show: FL/RL 2.975 bar = 43.1, FR/RR 3.05 bar = 44.2, recommended 2.9 bar = 42.1
    assert (round(2.975 * k, 1), round(3.05 * k, 1), round(2.9 * k, 1)) == (43.1, 44.2, 42.1)


def test_tpms_readback_and_recommended_drift():
    # Red when: tpms readback picks the wrong keys / raises when the car is asleep (408 string) or the structure is wrong (should return {}); recommended pressure on the car vs ha_entities.RCP
    # mismatching or unreadable isn't reported as DRIFT, or a match is falsely reported
    ns = _ft_ns()
    vd = {"response": {"vehicle_state": {"tpms_pressure_fl": 2.975, "tpms_rcp_front_value": 2.9,
                                         "tpms_rcp_rear_value": 2.9, "odometer": 1}}}
    tp = ns["tpms_of"](vd)
    assert tp == {"tpms_pressure_fl": 2.975, "tpms_rcp_front_value": 2.9, "tpms_rcp_rear_value": 2.9}
    for bad in ('{"error":"vehicle unavailable"}', {"response": None}, {"response": {}}, {"response": {"vehicle_state": None}}):
        assert ns["tpms_of"](bad) == {}
    rcp = _load_entities().RCP
    assert ns["rcp_drift"](tp, rcp) == []  # real readback = in-repo RCP
    assert len(ns["rcp_drift"]({**tp, "tpms_rcp_rear_value": 3.1}, rcp)) == 1
    assert len(ns["rcp_drift"]({"tpms_pressure_fl": 2.9}, rcp)) == 2


def test_proxy_tls_is_fresh_per_run_and_verifies_for_loopback(tmp_path):
    # Red when: the signing proxy goes back to the fixed, expiring certificate in the run dir (proxy-tls/; after it expired get / post all failed),
    # or the freshly generated cert fails Python 3.15's default (strict X509) client verification for 127.0.0.1
    import socket
    import ssl
    import threading
    cert, key = _ft_ns()["_proxy_tls"](str(tmp_path))
    srv = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv.load_cert_chain(cert, key)
    ls = socket.create_server(("127.0.0.1", 0))
    got = []

    def serve():
        c, _ = ls.accept()
        with srv.wrap_socket(c, server_side=True) as s:
            got.append(s.recv(1))
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    cli = ssl.create_default_context(cafile=cert)
    with socket.create_connection(("127.0.0.1", ls.getsockname()[1]), timeout=5) as raw:
        with cli.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
            tls.sendall(b"x")
    t.join(5)
    ls.close()
    assert got == [b"x"]
    src = (ROOT / "services" / "tesla_fleet_telemetry" / "ft_config.py").read_text(encoding="utf-8")
    main = src[src.index("def main"):]
    assert "proxy-tls/" not in main and "_proxy_tls(keydir)" in main and "cafile=pcert" in main


def test_config_readback_summary_lists_all_tpms_fields():
    # Red when: the readback summary doesn't list all Tpms* fields (the old readback was cut at 1500 chars, hiding tire pressure among 50+ fields),
    # synced is dropped, or a non-dict readback (HTTP error text) raises
    ns = _ft_ns()
    fields = {f"F{i:02d}": {"interval_seconds": 300} for i in range(60)}
    fields.update({k: {"interval_seconds": 300} for k in TIRE_FIELDS | {"TpmsSoftWarnings"}})
    line = ns["cfg_summary"]({"response": {"synced": False, "config": {"fields": fields}}})
    assert "synced=False" in line and "fields=65" in line
    assert "tpms=TpmsPressureFl,TpmsPressureFr,TpmsPressureRl,TpmsPressureRr,TpmsSoftWarnings" in line
    assert ns["cfg_summary"]('{"error":"unauthorized"}').startswith("CONFIG unreadable")
    src = (ROOT / "services" / "tesla_fleet_telemetry" / "ft_config.py").read_text(encoding="utf-8")
    assert "print(cfg_summary(r))" in src


class _FakeHAWS:
    """In-memory stand-in for HA's websocket: auth handshake + entity_registry list / get / update; stick=False simulates "update had no effect". ⛔ No network.
    registry = {entity_id: {"unique_id", "platform", "options"}}。"""
    def __init__(self, registry, stick=True):
        self.reg, self.stick, self.sent = registry, stick, []
        self.q = [{"type": "auth_required"}]

    def send(self, obj):
        import copy
        self.sent.append(obj)
        if obj.get("type") == "auth":
            self.q.append({"type": "auth_ok"})
            return
        if obj["type"] == "config/entity_registry/list":
            res = [dict(copy.deepcopy(e), entity_id=k) for k, e in self.reg.items()]
        else:
            entry = self.reg[obj["entity_id"]]
            if obj["type"] == "config/entity_registry/update" and self.stick:
                entry.setdefault("options", {})[obj["options_domain"]] = obj["options"]
            res = dict(copy.deepcopy(entry), entity_id=obj["entity_id"])
        self.q.append({"id": obj["id"], "type": "result", "success": True, "result": res})

    def recv(self):
        return self.q.pop(0)


def _load_units():
    return _load("ha_units")


def test_ha_units_pins_psi_by_unique_id_keeps_other_options_and_is_idempotent():
    # Red when: the display unit isn't written into options.sensor (HA metric still shows kPa), other options in the domain (display precision) are wiped,
    # update is sent when already psi (not idempotent), entities are guessed by entity_id instead of found by MQTT unique_id (wrong entity after rename), or a bad readback is still reported verified
    units = _load_units()
    reg = {"sensor.renamed_front_left": {"platform": "mqtt", "unique_id": "u_a", "options": {
               "sensor": {"display_precision": 1}, "sensor.private": {"suggested_unit_of_measurement": "kPa"}}},
           "sensor.u_a": {"platform": "template", "unique_id": "u_a", "options": {}},  # same name on another platform: ⛔ must not be touched
           "sensor.u_b": {"platform": "mqtt", "unique_id": "u_b", "options": {"sensor": {"unit_of_measurement": "psi"}}}}
    ws = _FakeHAWS(reg)
    out = units.set_units(ws, "tok", {"u_a": "psi", "u_b": "psi", "u_missing": "psi"})
    assert out["u_a"] == {"entity_id": "sensor.renamed_front_left", "before": None, "after": "psi",
                          "changed": True, "verified": True}
    assert reg["sensor.renamed_front_left"]["options"]["sensor"] == {"display_precision": 1, "unit_of_measurement": "psi"}
    assert reg["sensor.u_a"]["options"] == {}
    assert out["u_b"]["changed"] is False and out["u_b"]["verified"] is True
    assert out["u_missing"]["verified"] is False and out["u_missing"]["entity_id"] is None
    updates = [m for m in ws.sent if m.get("type") == "config/entity_registry/update"]
    assert [m["entity_id"] for m in updates] == ["sensor.renamed_front_left"] and updates[0]["options_domain"] == "sensor"
    ids = [m["id"] for m in ws.sent if "id" in m]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)  # HA requires increasing ids
    reg2 = {"sensor.x": {"platform": "mqtt", "unique_id": "u_a", "options": {}}}
    assert units.set_units(_FakeHAWS(reg2, stick=False), "tok", {"u_a": "psi"})["u_a"]["verified"] is False
    dup = {"sensor.x": {"platform": "mqtt", "unique_id": "u_a"}, "sensor.y": {"platform": "mqtt", "unique_id": "u_a"}}
    assert units.set_units(_FakeHAWS(dup), "tok", {"u_a": "psi"})["u_a"]["entity_id"] is None  # more than one: ⛔ never guess


def test_ha_units_args_backup_and_tire_display_units(tmp_path):
    # Red when: argument validation accepts empty units / ids with a domain or odd characters; a rerun within the same second overwrites the previous pre-change backup;
    # --display-units omits tire entities or the unit isn't psi
    units = _load_units()
    assert units.parse(["tesla_x=psi"]) == {"tesla_x": "psi"}
    for bad in ([], ["tesla_x"], ["tesla_x="], ["sensor.tesla_x=psi"], ["a b=psi"]):
        assert units.parse(bad) is None, bad
    reg = tmp_path / "core.entity_registry"
    reg.write_text("v1")
    b1 = units.backup(str(reg))
    reg.write_text("v2")
    b2 = units.backup(str(reg))
    assert b1 != b2 and Path(b1).read_text() == "v1" and Path(b2).read_text() == "v2"
    want = {f"tesla_tire_pressure_{p}": "psi" for p in ("front_left", "front_right", "rear_left", "rear_right")}
    assert _load_entities().display_units() == want


def _ft_full():
    """The whole ft_config module (main only runs under __main__), for testing main's cleanup path."""
    src = (ROOT / "services" / "tesla_fleet_telemetry" / "ft_config.py").read_text(encoding="utf-8")
    ns = {"__name__": "x", "__file__": str(ROOT / "services" / "tesla_fleet_telemetry" / "ft_config.py")}
    exec(compile(src, "ft_config.py", "exec"), ns)
    return ns


class _FakeSecrets:
    def __init__(self):
        self.keyfiles = []

    def get(self, name):
        return '{"access_token": "h.e30.s"}'

    def load_store(self):
        outer = self

        class _S:
            def get_to_file(self, name, path):
                path.write_text("PRIVATE KEY")
                outer.keyfiles.append(path)
        return _S()


def test_ft_config_main_removes_key_copy_when_tls_or_proxy_fails(tmp_path):
    # Red when: steps after the app private-key copy is written but before entering try/finally (generating the proxy cert / starting the proxy) fail and the key copy stays on disk;
    # or the proxy exits right after starting (port taken) and requests still go to the empty port without an error
    import types
    import pytest
    ns = _ft_full()
    sec = _FakeSecrets()
    ns["secretstore"] = sec

    def boom(d):
        raise subprocess.CalledProcessError(1, ["openssl"])
    ns["_proxy_tls"] = boom
    with pytest.raises(subprocess.CalledProcessError):
        ns["main"]("get")
    assert sec.keyfiles and not sec.keyfiles[-1].parent.exists()

    class _DeadProxy:
        returncode, killed = 1, []

        def __init__(self, *a, **k):
            pass

        def poll(self):
            return 1

        def terminate(self):
            _DeadProxy.killed.append(1)

        def wait(self, t):
            return 1
    ns["_proxy_tls"] = lambda d: (str(tmp_path / "c.pem"), str(tmp_path / "k.pem"))
    ns["ssl"] = types.SimpleNamespace(create_default_context=lambda cafile: None)
    ns["subprocess"] = types.SimpleNamespace(Popen=_DeadProxy, DEVNULL=subprocess.DEVNULL)
    with pytest.raises(RuntimeError, match="signing proxy exited"):
        ns["main"]("get")
    assert not sec.keyfiles[-1].parent.exists() and _DeadProxy.killed
    assert ns["main"]("bogus") == 2


def test_tpms_report_exit_codes_and_vin_masked():
    # Red when: tpms unreadable (car asleep 408 / 401 / 200 without tpms_*), any wheel's reading missing or null, or recommended pressure mismatching still exits 0;
    # or the full VIN appears in printed raw text
    ns = _ft_ns()
    rcp = {"front": 2.9, "rear": 2.9}
    four = {"tpms_pressure_fl": 3.0, "tpms_pressure_fr": 3.05, "tpms_pressure_rl": 2.975, "tpms_pressure_rr": 3.075}
    ok = {"response": {"vehicle_state": {**four, "tpms_rcp_front_value": 2.9, "tpms_rcp_rear_value": 2.9}}}
    lines, rc = ns["tpms_report"](200, ok, rcp)
    assert rc == 0 and lines[0].startswith("TPMS 200 ") and len(lines) == 1
    nulls = {"response": {"vehicle_state": {**ok["response"]["vehicle_state"], "tpms_pressure_rr": None, "tpms_pressure_fl": True}}}
    lines, rc = ns["tpms_report"](200, nulls, rcp)
    assert rc == 1 and sum(ln.startswith("MISSING") for ln in lines) == 2
    lines, rc = ns["tpms_report"](200, {"response": {"vehicle_state": {**ok["response"]["vehicle_state"],
                                                                       "tpms_rcp_rear_value": 3.2}}}, rcp)
    assert rc == 1 and lines[1].startswith("DRIFT ")
    asleep = '{"response":null,"error":"vehicle unavailable: 5YJ3E1EA7KF312345 is offline or asleep"}'
    lines, rc = ns["tpms_report"](408, asleep, rcp)
    assert rc == 1 and "5YJ3E1EA7KF312345" not in lines[0] and "***2345" in lines[0]
    assert ns["tpms_report"](401, {"error": "unauthorized"}, rcp)[1] == 1
    assert ns["tpms_report"](200, {"response": {"vehicle_state": {"odometer": 1}}}, rcp)[1] == 1
    assert ns["_mask"]("vin 5YJ3E1EA7KF312345, txID 413f0781-833e") == "vin ***2345, txID 413f0781-833e"


def test_pick_vin_never_guesses_and_post_problems():
    # Red when: with more than one car on the account the first is taken by default (checking / configuring the wrong car during a car change); a last-four matching several is still taken;
    # post only checks HTTP 200: Tesla updated no car / skipped a car, or the readback lacks fields just sent (e.g. TpmsPressure*), yet success is reported
    ns = _ft_ns()
    a, b = "5YJ3E1EA7KF311111", "5YJ3E1EA7KF322222"
    assert ns["pick_vin"]([a]) == a and ns["pick_vin"]([a, b]) is None
    assert ns["pick_vin"]([a, b], "2222") == b and ns["pick_vin"]([a, b], a) == a and ns["pick_vin"]([a, b], "9999") is None
    assert ns["pick_vin"](["5YJ3E1EA7KF301111", a], "1111") is None
    sent = {"Soc": {}, "TpmsPressureFl": {}}
    good_rb = {"response": {"config": {"fields": {"Soc": {}, "TpmsPressureFl": {}, "Gear": {}}}}}
    assert ns["post_problems"]({"response": {"updated_vehicles": 1}}, good_rb, sent) == []
    assert len(ns["post_problems"]({"response": {"updated_vehicles": 0, "skipped_vehicles": {"x": a}}}, good_rb, sent)) == 1
    p = ns["post_problems"]({"response": {"updated_vehicles": 1, "skipped_vehicles": {"unsupported_firmware": [a]}}}, good_rb, sent)
    assert len(p) == 1 and a not in p[0]
    assert ns["post_problems"]({"response": {"updated_vehicles": 1}}, {"response": {"config": {"fields": {"Soc": {}}}}},
                               sent) == ["readback missing fields: TpmsPressureFl"]
    assert len(ns["post_problems"]("bad gateway", "bad gateway", sent)) == 2
    assert a not in ns["cfg_summary"]("error for " + a)


def test_stop_proxy_kills_when_terminate_hangs_and_key_dir_still_removed(tmp_path):
    # Red when: the proxy doesn't exit 10 s after terminate (wait raises TimeoutExpired) and isn't killed, or an exception skips cleanup of the private-key dir
    import types
    ns = _ft_full()
    sec = _FakeSecrets()
    ns["secretstore"] = sec
    calls = []

    class _Hung:
        returncode = None

        def __init__(self, *a, **k):
            pass

        def poll(self):
            raise RuntimeError("stop here")  # make main enter finally immediately

        def terminate(self):
            calls.append("term")

        def kill(self):
            calls.append("kill")

        def wait(self, t):
            calls.append(("wait", t))
            if "kill" not in calls:
                raise subprocess.TimeoutExpired("proxy", t)
            return -9
    ns["_proxy_tls"] = lambda d: (str(tmp_path / "c.pem"), str(tmp_path / "k.pem"))
    ns["ssl"] = types.SimpleNamespace(create_default_context=lambda cafile: None)
    ns["subprocess"] = types.SimpleNamespace(Popen=_Hung, DEVNULL=subprocess.DEVNULL)
    import pytest
    with pytest.raises(RuntimeError, match="stop here"):
        ns["main"]("get")
    assert calls[:3] == ["term", ("wait", 10), "kill"] and not sec.keyfiles[-1].parent.exists()


def test_ha_units_refuses_when_entity_id_changed_hands():
    # Red when: after listing, the entity is renamed and its old entity_id reused by another entity, yet the unit is written by the old id and reported verified
    units = _load_units()
    reg = {"sensor.tire": {"platform": "mqtt", "unique_id": "u_a", "options": {}}}
    ws = _FakeHAWS(reg)
    orig_send = ws.send

    def send(obj):
        if obj.get("type") == "config/entity_registry/get":  # after list, before get: the id changed owner
            reg["sensor.tire"] = {"platform": "template", "unique_id": "other", "options": {}}
        orig_send(obj)
    ws.send = send
    out = units.set_units(ws, "tok", {"u_a": "psi"})["u_a"]
    assert out["verified"] is False and "another entity" in out["error"]
    assert not [m for m in ws.sent if m.get("type") == "config/entity_registry/update"]
    assert reg["sensor.tire"]["options"] == {}


def test_ha_units_backup_reserves_name_exclusively(tmp_path, monkeypatch):
    # Red when: the backup checks the name before writing (not an O_EXCL claim): another process claims the same name between "check" and "write" and this copy overwrites it
    units = _load_units()
    reg = tmp_path / "core.entity_registry"
    reg.write_text("mine")
    monkeypatch.setattr(units.time, "strftime", lambda f: "20261121_000000")
    other = Path(str(reg) + ".bak_20261121_000000")
    other.write_text("theirs")  # the other side already wrote it…
    real_exists = units.os.path.exists
    monkeypatch.setattr(units.os.path, "exists", lambda q: False if str(q) == str(other) else real_exists(q))  # …but it isn't visible when checking the name
    dst = units.backup(str(reg))
    assert dst != str(other) and Path(dst).read_text() == "mine" and other.read_text() == "theirs"
