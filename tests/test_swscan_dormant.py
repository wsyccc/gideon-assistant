# -*- coding: utf-8 -*-
"""swscan after dev-harness goes dormant: no handoff call and no "broken" report, Gideon upgrades node / pm2, company repos and services are neither scanned nor reported.
Docs: docs/design/swscan.md (part 9), devharness-cutover.md. Each comment says "which change turns it red"; all commands are injected fakes, no network, no subprocesses."""
from __future__ import annotations

import contextlib
import copy
import json
import subprocess
import time

import pytest

from gideon import devharnesscut as AC
from gideon.dev import swscan as SW
from gideon.dev import swscan_brew as BR
from gideon.dev import swscan_fleet as F
from gideon.dev import swscan_global as G
from gideon.dev import swscan_handoff as SH

DORMANT = {"devharness": {"dormant": True}}


def real_cfg(**extra) -> dict:
    cfg = copy.deepcopy(SW.load_config())
    cfg.update(extra)
    return cfg


# ---------------------------------------------------------------- criteria

def test_dormant_reason_sources(tmp_path):
    marker = tmp_path / "dormancy.json"
    cfg = {"devharness": {"marker_files": [str(marker)]}}
    assert AC.dormant_reason(cfg, env={}) == ""                       # Red if: no marker counts as dormant = node / pm2 taken away while dev-harness is awake
    marker.write_text('{"dormant": false}', encoding="utf-8")
    assert AC.dormant_reason(cfg, env={}) == ""
    marker.write_text("{broken", encoding="utf-8")
    assert AC.dormant_reason(cfg, env={}) == ""                       # Red if: unreadable counts as dormant (dev-harness's own rule: unreadable = awake)
    marker.write_text('{"dormant": "true"}', encoding="utf-8")
    assert AC.dormant_reason(cfg, env={}) == ""                       # Red if: the string "true" also counts as on (only boolean true does)
    marker.write_text('{"dormant": true, "since": "2026-12-28"}', encoding="utf-8")
    assert "dormancy marker" in AC.dormant_reason(cfg, env={})               # Red if: dev-harness's marker is not recognized = after dormancy it still calls the entry and reports it broken
    assert AC.dormant_reason(cfg, env={AC.PIN_ENV: "off"}) == ""      # Red if: pinning off does not override the local marker file (tests would be skewed by the host state)
    assert AC.dormant_reason({}, env={AC.PIN_ENV: "on"})              # Red if: pinning on has no effect
    assert AC.dormant_reason({"devharness": {"dormant": True}}, env={})   # Red if: the manual switch in swscan.toml has no effect
    assert AC.dormant_reason({"handoff": {"retire_after": "2026-12-31"}}, now=time.mktime(time.strptime("2027-01-01", "%Y-%m-%d")), env={})
    assert AC.dormant_reason({}, env={AC.SIM_ENV: "1"})               # Red if: the drill switch does not count as dormant = the drill misses this path


def test_missing_handoff_binary_alone_is_not_dormancy(tmp_path):
    # Red if: dormancy is judged by "handoff entry file missing": mac / friday have no dev-harness, so node / pm2 would be seen as unowned and upgraded early
    cfg = {"handoff": {"bin": str(tmp_path / "dev_harness" / "bin" / "upgrade-handoff")}}
    assert AC.dormant_reason(cfg, env={}) == ""


def test_repo_config_registers_marker_files_and_switch_off():
    # Red if: swscan.toml loses [devharness] marker_files = Gideon cannot see dormancy; dormant defaults to true = node / pm2 grabbed right now
    ac = SW.load_config()["devharness"]
    assert ac["dormant"] is False
    assert any(p.endswith("dev_harness/deploy/dormancy.json") for p in ac["marker_files"])


# ---------------------------------------------------------------- handoff: no call, no "broken" report when dormant

def test_handoff_skipped_when_marker_says_dormant(tmp_path, monkeypatch):
    monkeypatch.delenv(AC.PIN_ENV)   # conftest pins off (no local marker read); this one really reads the marker file
    marker = tmp_path / "dormancy.json"
    marker.write_text('{"dormant": true}', encoding="utf-8")
    calls, pushes = [], []
    cfg = {"handoff": {"bin": "/x/upgrade-handoff", "retire_after": "2099-01-01"}, "devharness": {"marker_files": [str(marker)]}}
    fixed = {"status": "fixed", "env": "/e", "package": "certifi", "severity": "high", "from": "1", "to": "2"}
    res = SH.run_handoffs({"server": {"ok": True, "fix": [fixed]}}, cfg, run=lambda a, timeout=0: calls.append(a) or (1, "boom"),
                          push=lambda *a, **k: pushes.append(a), path=tmp_path / "h.json")
    # Red if: with the marker present it still calls the handoff entry (rc 1 → pending piles up) or pushes "entry broken" (rc 4 repeats)
    assert calls == [] and pushes == [] and res["retired"] and "dormancy marker" in res["why"]
    assert not (tmp_path / "h.json").exists()   # Red if: the dormant branch writes the state file (pending changed)


def test_handoff_awake_still_reports_broken_entry(tmp_path, monkeypatch):
    monkeypatch.delenv(AC.PIN_ENV)
    pushes = []
    cfg = {"handoff": {"bin": "/x/upgrade-handoff", "retire_after": "2099-01-01"}, "devharness": {"marker_files": [str(tmp_path / "none.json")]}}
    fixed = {"status": "fixed", "env": "/e", "package": "certifi", "severity": "high", "from": "1", "to": "2"}
    res = SH.run_handoffs({"server": {"ok": True, "fix": [fixed]}}, cfg, run=lambda a, timeout=0: (4, "broken"),
                          push=lambda *a, **k: pushes.append(a), path=tmp_path / "h.json")
    # Red if: awake yet a broken entry is not reported (broken without dormancy = report)
    assert res["broken"] and pushes


# ---------------------------------------------------------------- node / pm2 owned by Gideon

ONLINE = '[{"name":"feishu-bot","pid":7,"pm2_env":{"status":"online","pm_id":0}}]'
DUMP = '[{"name":"feishu-bot"}]'
JLIST = ["bash", "-c", G.PM2_JLIST]


def _world(node="26.13.1", pm2="7.1.4", node_versions='["26.13.1","26.15.1","28.0.0"]', pm2_versions='["7.1.4","7.1.5"]',
           jlist=(0, ONLINE), dump=(0, DUMP)):
    st = {"node": node, "pm2": pm2, "calls": []}

    def run(argv, timeout=60):
        st["calls"].append(argv)
        if argv == ["node", "--version"]:
            return 0, f"v{st['node']}\n"
        if argv == ["pm2", "--version"]:
            return 0, f"{st['pm2']}\n"
        if argv == JLIST:
            return jlist
        if argv == ["bash", "-c", G.PM2_DUMP]:
            return dump
        if argv[:3] == ["npm", "view", "node"]:
            return 0, node_versions
        if argv[:3] == ["npm", "view", "pm2"]:
            return 0, pm2_versions
        if argv[:2] == ["bash", "-c"] and "nvm install" in argv[2]:
            st["node"] = argv[2].split("nvm install ")[1].split()[0]
        if argv[:2] == ["bash", "-c"] and "npm install -g --prefix" in argv[2] and "pm2@" in argv[2] and "$P/bin/npm" not in argv[2]:
            st["pm2"] = argv[2].split("pm2@")[1].split()[0]
        return 0, ""
    return st, run


def test_awake_node_pm2_are_handed_off_not_upgraded(tmp_path):
    st, run = _world()
    cfg = real_cfg()
    r = G.run_global("server", cfg, run=run, path=tmp_path / "g.json", apply=True, brew_plan=lambda h, c, run: [])
    # Red if: Gideon touches node / pm2 while dev-harness is awake (its pm2-node-migrate still manages them)
    acts = {(i["name"], i["action"]) for i in r["plan"] if i["name"] in ("node", "pm2")}
    assert acts == {("node", "handoff"), ("pm2", "handoff")}
    assert not r["results"] and not [c for c in st["calls"] if c[0] in ("bash", "systemctl")]


def test_dormant_plan_node_pm2_follow_minor_auto_major_ask():
    st, run = _world()
    items = G.plan_global("server", real_cfg(**DORMANT), run)
    got = sorted((i["name"], i["to"], i["action"]) for i in items if i["name"] in ("node", "pm2"))
    # Red if: still judged handoff after dormancy (nobody upgrades); minor should be auto, major 28.0.0 only ask; one pm2 entry on server (the generic one is not scanned twice)
    assert got == [("node", "26.15.1", "auto"), ("node", "28.0.0", "ask"), ("pm2", "7.1.5", "auto")]


def test_dormant_friday_scan_only_never_upgrades():
    st, run = _world()
    items = G.plan_global("friday", real_cfg(**DORMANT), run)
    # Red if: friday (model carrier only) is auto-upgraded too
    assert {i["action"] for i in items if i["name"] in ("node", "pm2")} <= {"scan_only"}


def test_dormant_apply_upgrades_node_then_pm2_with_readback(tmp_path):
    st, run = _world()
    r = G.run_global("server", real_cfg(**DORMANT), run=run, path=tmp_path / "g.json", apply=True, brew_plan=lambda h, c, run: [])
    res = {x["name"]: x for x in r["results"]}
    # Red if: nothing done after dormancy / fixed reported although the readback failed
    assert res["node"]["status"] == "fixed" and st["node"] == "26.15.1"
    assert res["pm2"]["status"] == "fixed" and st["pm2"] == "7.1.5"
    scripts = [" ".join(c) for c in st["calls"] if c[0] in ("bash", "pm2")]
    assert any("nvm install 26.15.1" in s for s in scripts)
    assert any("ln -sfn" in s and "v26.15.1" in s for s in scripts)          # Red if: the symlink does not point at the new prefix = node readback will not change
    assert scripts.index(next(s for s in scripts if "pm2 save" in s)) < scripts.index(next(s for s in scripts if "pm2@7.1.5" in s))   # Red if: the dump is saved after installing
    assert any("systemctl --user restart pm2-alex.service" in s for s in scripts)   # Red if: the daemon is not swapped on server
    assert not [s for s in scripts if "pm2 kill" in s or "pm2 delete" in s]


def test_dormant_rusty_pm2_uses_pm2_update_not_systemd(tmp_path):
    st, run = _world()
    r = G.run_global("rusty", real_cfg(**DORMANT), run=run, path=tmp_path / "g.json", apply=True, brew_plan=lambda h, c, run: [])
    # Red if: systemctl is run on rusty (launchd, no systemd unit); or the daemon is not swapped
    assert not [c for c in st["calls"] if "systemctl" in " ".join(c)]
    assert ["pm2", "update"] in st["calls"]
    assert {x["name"]: x["status"] for x in r["results"]}["pm2"] == "fixed"


def test_pm2_upgrade_failing_readback_rolls_back_and_restarts_daemon(tmp_path):
    st, run0 = _world()

    def run(argv, timeout=60):
        if argv[:2] == ["bash", "-c"] and "pm2@7.1.5" in argv[2]:
            st["calls"].append(argv)
            return 0, ""   # install "succeeds" but the version is unchanged: readback mismatch
        return run0(argv, timeout)
    r = G.run_global("server", real_cfg(**DORMANT), run=run, path=tmp_path / "g.json", apply=True, brew_plan=lambda h, c, run: [])
    pm2 = {x["name"]: x for x in r["results"]}["pm2"]
    # Red if: fixed reported despite the mismatch / no rollback (the daemon already restarted, rollback restarts it again)
    assert pm2["status"] in ("rolled_back", "unknown") and "read back" in pm2["detail"]
    restarts = [c for c in st["calls"] if "systemctl --user restart" in " ".join(c)]
    assert len(restarts) == 2


class _FreeLock:
    @contextlib.contextmanager
    def __call__(self, **kw):
        yield True


class _BusyLock:
    @contextlib.contextmanager
    def __call__(self, **kw):
        yield False


def test_pm2_mutating_upgrade_needs_the_pm2_lock():
    st, run = _world()
    tool = G.tool_for(real_cfg()["global"], "pm2", "server")
    it = {"name": "pm2", "cur": "7.1.4", "to": "7.1.5", "host": "server", "level": "patch"}
    r = G.apply_one(it, tool, {}, run, dormant=True, lock=_BusyLock())
    # Red if: it acts without the pm2 lock (collides with dev-harness / deploy restarting pm2 services)
    assert r["status"] == "failed" and r["before_effect"] and "pm2" in r["detail"]
    assert not [c for c in st["calls"] if c[0] in ("bash", "systemctl")] and st["pm2"] == "7.1.4"


# ---------------------------------------------------------------- bl-1191d01f:hardening the upgrade script

def test_server_pm2_systemctl_steps_carry_xdg_runtime_dir():
    tool = G.tool_for(real_cfg()["global"], "pm2", "server")
    for key in ("upgrade", "rollback"):
        steps = [" ".join(st) for st in tool[key] if "systemctl --user" in " ".join(st)]
        # Red if: cron has no XDG_RUNTIME_DIR, bare systemctl --user cannot reach the user bus (npm installed but the daemon cannot be swapped, nor rolled back)
        assert steps and all('XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}" systemctl --user' in s for s in steps)


@pytest.mark.parametrize("jlist", [(1, ""), (124, "timeout"), (0, ""), (0, "[PM2] error: daemon unreachable"), (0, '[{"name":"x"'), (3, "")])
def test_pm2_jlist_unreadable_fails_before_touching_anything(tmp_path, jlist):
    st, run = _world(node_versions='["26.13.1"]', jlist=jlist)
    p = tmp_path / "g.json"
    r = G.run_global("server", real_cfg(**DORMANT), run=run, path=p, apply=True, brew_plan=lambda h, c, run: [])
    pm2 = {x["name"]: x for x in r["results"]}["pm2"]
    # Red if: unreadable taken as an empty table (save skipped but restart = restore from a stale dump); or rollback runs (it restarts the daemon too)
    assert pm2["status"] == "failed" and pm2["before_effect"] and ("daemon not running" if jlist[0] == 3 else "jlist") in pm2["detail"]
    assert not [c for c in st["calls"] if "npm install" in " ".join(c) or "systemctl" in " ".join(c) or c == ["pm2", "save"]]
    assert json.loads(p.read_text())["tried"] == {}   # Red if: recorded as tried = not retried next round


def test_pm2_save_failure_fails_before_touching_anything():
    st, run0 = _world()

    def run(argv, timeout=60):
        if argv == ["pm2", "save"]:
            st["calls"].append(argv)
            return 1, "EACCES"
        return run0(argv, timeout)
    tool = G.tool_for(real_cfg()["global"], "pm2", "server")
    it = {"name": "pm2", "cur": "7.1.4", "to": "7.1.5", "host": "server", "level": "patch"}
    r = G.apply_one(it, tool, {}, run, dormant=True, lock=_FreeLock())
    # Red if: the new version is installed and restarted although save failed (stale dump)
    assert r["status"] == "failed" and r["before_effect"] and "pm2 save" in r["detail"]
    assert not [c for c in st["calls"] if "npm install" in " ".join(c) or "systemctl" in " ".join(c)]


def _apply_server_pm2(run):
    tool = G.tool_for(real_cfg()["global"], "pm2", "server")
    it = {"name": "pm2", "cur": "7.1.4", "to": "7.1.5", "host": "server", "level": "patch"}
    return G.apply_one(it, tool, {}, run, dormant=True, lock=_FreeLock())


def test_pm2_empty_table_does_not_restart_from_old_dump():
    st, run = _world(jlist=(0, "[PM2] Spawning PM2 daemon\n[]"))
    r = _apply_server_pm2(run)
    # Red if: it restarts on an empty table = resurrect the old dump and start deleted services
    assert r["status"] == "failed" and r["before_effect"] and "empty" in r["detail"]
    assert not [c for c in st["calls"] if "npm install" in " ".join(c) or "systemctl" in " ".join(c) or c[:2] == ["pm2", "save"]]


def test_pm2_save_never_forces_and_tolerates_warning_lines():
    st, run = _world(jlist=(0, ">>>> In-memory PM2 is out-of-date\n" + ONLINE))
    r = _apply_server_pm2(run)
    # Red if: --force is used (a daemon gone midway would overwrite the dump with an empty table); or a warning line makes the table unparseable, never upgradable
    assert r["status"] == "fixed" and [c for c in st["calls"] if c[:2] == ["pm2", "save"]] == [["pm2", "save"]]


def _after_restart(reply, *, until: int = 99):
    """From the 1st restart on (until the until-th) jlist answers reply(); returns (st, run)."""
    st, run0 = _world()

    def run(argv, timeout=60):
        restarts = sum("systemctl --user restart" in " ".join(c) for c in st["calls"])
        if argv == JLIST and 1 <= restarts < until:
            st["calls"].append(argv)
            return reply()
        return run0(argv, timeout)
    return st, run


def _restarts(st):
    return sum("systemctl --user restart" in " ".join(c) for c in st["calls"])


@pytest.mark.parametrize("until,status", [(2, "rolled_back"), (99, "unknown")])
def test_pm2_services_missing_after_restart_is_not_success(until, status):
    st, run = _after_restart(lambda: (0, "[]"), until=until)
    r = _apply_server_pm2(run)
    # Red if: fixed reported on version and ping only; rolled_back reported while services are still missing
    assert r["status"] == status and "feishu-bot" in r["detail"]
    assert st["calls"].count(["sleep", "10"]) >= 5   # Red if: just started and not yet online is judged lost (no time given)


def test_pm2_crash_looping_service_is_not_success():
    n = []

    def reply():
        n.append(1)
        return 0, json.dumps([{"name": "feishu-bot", "pid": 100 + len(n), "pm2_env": {"status": "online", "restart_time": len(n)}}])
    st, run = _after_restart(reply)
    r = _apply_server_pm2(run)
    # Red if: online at the sampling instant counts as back
    assert r["status"] == "unknown" and "keeps restarting" in r["detail"]


def test_pm2_unreadable_after_restart_is_unknown_without_rollback():
    st, run = _after_restart(lambda: (124, "timeout"))
    r = _apply_server_pm2(run)
    # Red if: unreadable taken as services lost → rollback, restarting the whole set again
    assert r["status"] == "unknown" and "cannot be read back" in r["detail"] and r["after"] == "7.1.5" and _restarts(st) == 1


@pytest.mark.parametrize("dump", [(0, "[]"), (0, '[{"name":"feishu-bot"},{"name":"deleted-svc"}]'), (0, "broken"), (0, "1"), (1, "")])
def test_pm2_save_not_reflected_in_dump_stops_before_upgrade(dump):
    st, run = _world(dump=dump)
    r = _apply_server_pm2(run)
    # Red if: pm2 save returns 0 but actually skipped (stale dump) and it restarts anyway = services missed or deleted ones started
    assert r["status"] == "failed" and r["before_effect"] and "dump" in r["detail"] and _restarts(st) == 0


def test_pm2_modules_are_not_expected_in_dump():
    jl = json.loads(ONLINE) + [{"name": "pm2-logrotate", "pid": 9, "pm2_env": {"status": "online", "pmx_module": True}}]
    st, run = _world(jlist=(0, json.dumps(jl)))
    # Red if: modules are not in the dump; comparing with them never matches on server and it can never upgrade
    assert _apply_server_pm2(run)["status"] == "fixed"


def test_pm2_jlist_not_called_when_daemon_is_gone(tmp_path):
    p = subprocess.run(["bash", "-c", G.PM2_JLIST], env={"PM2_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
    # Red if: jlist is called with no daemon (rc would be 127 / or it spawns an empty daemon)
    assert p.returncode == 3


def test_apply_one_still_refuses_when_awake():
    st, run = _world()
    tool = G.tool_for(real_cfg()["global"], "node", "server")
    it = {"name": "node", "cur": "26.13.1", "to": "26.15.1", "host": "server", "level": "minor"}
    r = G.apply_one(it, tool, {}, run)
    # Red if: apply_one's dev-harness guard is swallowed by the dormancy check (default = awake, must refuse)
    assert r["status"] == "failed" and r.get("before_effect") and st["calls"] == []


def test_real_config_node_pm2_steps_are_safe_shapes():
    g = real_cfg()["global"]
    node = G.tool_for(g, "node", "server")
    assert node["upgrade"] and node["rollback"] and not node.get("pm2_mutate")   # Red if: a node upgrade swaps the pm2 daemon without the lock / without rollback
    for host in ("server", "rusty"):
        t = G.tool_for(g, "pm2", host)
        assert t.get("pm2_mutate") and t["upgrade"] and t["rollback"] and t["selfcheck"] and host in t["hosts"]
    assert not G.tool_for(g, "pm2", "friday").get("upgrade")                      # Red if: friday's generic entry has upgrade
    flat = json.dumps([node, G.tool_for(g, "pm2", "server")], ensure_ascii=False)
    for bad in ("pm2 kill", "pm2 delete", "rm -rf", "nvm uninstall", "sudo"):
        assert bad not in flat                                                    # Red if: a destructive command slips into the upgrade steps


# ---------------------------------------------------------------- brew

def test_dormant_brew_node_is_report_only(monkeypatch):
    outdated = {"formulae": [{"name": "node", "installed_versions": ["24.1.0"], "current_version": "24.2.0"}]}

    def run(argv, timeout=60):
        return 0, json.dumps(outdated) if "outdated" in argv else ""
    cfg = {"brew": {"bin": ["/b/brew"]}, "global": {"auto_hosts": ["rusty"], "tool": []}}
    awake = BR.plan_brew("rusty", cfg, run, exists=lambda p: True)
    dormant = BR.plan_brew("rusty", {**cfg, **DORMANT}, run, exists=lambda p: True)
    # Red if: awake yet no handoff; after dormancy brew node is auto-upgraded (swaps node under the daemon) or still says "hand to dev-harness"
    assert [i["action"] for i in awake if i["name"] == "node"] == ["handoff"]
    d = [i for i in dormant if i["name"] == "node"]
    assert [i["action"] for i in d] == ["report"] and "dev-harness" not in d[0]["detail"]


# ---------------------------------------------------------------- company repos / services are neither scanned nor reported

ENVS = [{"path": "/h/dev_harness/.venv", "owner": "dev-harness", "findings": [{"id": "X", "package": "p", "version": "1", "severity": "critical", "action": "a"}]},
        {"path": "/h/Work/acme/x/.venv", "owner": "team repo", "findings": [{"id": "Y", "package": "q", "version": "1", "severity": "high", "action": "a"}]},
        {"path": "/h/Personal/Gideon/.venv", "owner": "Gideon", "findings": [{"id": "Z", "package": "r", "version": "1", "severity": "high", "action": "a"}]}]
SOFT = [{"kind": "apt", "where": "/usr", "owner": "system", "findings": [{"id": "A", "package": "openssl", "version": "1", "severity": "high", "action": "a"}]},
        {"kind": "npm", "where": "/h/dev_harness/node_modules", "owner": "dev-harness", "findings": [{"id": "B", "package": "n", "version": "1", "severity": "high", "action": "a"}]}]


def test_drop_company_only_when_dormant():
    rep = {"envs": copy.deepcopy(ENVS), "software": copy.deepcopy(SOFT), "sources": [], "bad_sources": []}
    assert SW.drop_company(rep, {}) is rep                                  # Red if: company envs are dropped while awake (they must be reported while dev-harness exists)
    out = SW.drop_company(rep, DORMANT)
    assert [e["owner"] for e in out["envs"]] == ["Gideon"]                   # Red if: company repos remain in the report after dormancy
    assert [c["owner"] for c in out["software"]] == ["system"]                  # Red if: shared items / system packages are dropped too (the host's own security scan must stay)
    assert out["company_skipped"] == 3 and len(rep["envs"]) == 3            # Red if: the input was modified (used elsewhere)


def test_fleet_dormant_zero_company_alerts_shared_still_reported(tmp_path):
    pushes = []

    def go(cfg, name):
        local = {"envs": copy.deepcopy(ENVS[:2]), "software": copy.deepcopy(SOFT), "bad_sources": []}
        return F.run_fleet({"fleet": [{"id": "server", "local": True}], **cfg}, local_scan=lambda: local,
                           push=lambda t, b, c, r: pushes.append((t, b)) or "succeeded", path=tmp_path / name, now=1.0)
    awake = go({}, "a.json")
    n_awake = len(pushes)
    # Red if: a company high is not reported while awake (control: proves the zero alerts below come from dormancy, not from data not triggering)
    assert n_awake == 1 and ("acme" in pushes[0][1] or "dev-harness" in pushes[0][1])
    pushes.clear()
    dormant = go(DORMANT, "b.json")
    keys = [f["key"] for f in dormant["hosts"]["server"]["findings"]]
    # Red if: a company high still enters the summary / is pushed to Alex after dormancy; the shared apt high (owner system) is swallowed too
    assert not any("acme" in k for k in keys)
    assert any("openssl" in k for k in keys) and len(pushes) == 1
    assert "acme" not in pushes[0][1] and "openssl" in pushes[0][1]


def test_scan_drops_company_envs_before_enrich(tmp_path):
    home = tmp_path
    for rel in ("dev_harness/.venv", "Personal/Gideon/.venv"):
        v = home / rel
        (v / "lib/python3.15/site-packages").mkdir(parents=True)
        (v / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    cfg = {"owner": [{"match": "dev_harness", "owner": "dev-harness"}, {"match": "Personal/Gideon", "owner": "Gideon"}], **DORMANT}
    rep = SW.scan(home, cfg, fetch=lambda q: [{} for _ in q], run=lambda a, t=0: (1, ""))
    # Red if: scan() does not drop company envs at the source (a remote clone reports only its own share, server cannot catch it)
    assert [e["owner"] for e in rep["envs"]] == ["Gideon"]


def test_summary_says_skipped_with_reason_not_broken():
    rep = {"hosts": {}, "new": 0, "pushed": [], "handoff": {"retired": True, "why": "dev-harness dormancy marker /x", "upgraded": 1, "pending_left": 2,
                                                          "sent": 0, "done": [], "retry": [], "invalid": [], "broken": [], "heartbeat": "", "owned": []}}
    text = F.summarize(rep)
    # Red if: the summary does not show why nothing was handed off / calls it a broken entry
    assert "skipped" in text and "dormancy marker" in text and "broken entry" not in text


@pytest.mark.parametrize("name", ["node", "pm2"])
def test_company_owner_names_do_not_swallow_shared_software_owner(name):
    # Red if: node / pm2 ownership is taken as company (the owner rule "dev-harness" matching the node path) and swallowed by drop_company: shared items must still be reported
    comps = [{"kind": "global", "where": f"/usr/bin/{name}", "owner": "personal", "findings": [{"id": "C", "package": name, "version": "1", "severity": "high", "action": "a"}]}]
    out = SW.drop_company({"envs": [], "software": comps}, DORMANT)
    assert out["software"] == comps


# ---------------------------------------------------------------- locks added in review round 1

def test_drill_switch_never_unlocks_node_pm2_upgrades(tmp_path, monkeypatch):
    monkeypatch.setenv(AC.SIM_ENV, "1")
    st, run = _world()
    r = G.run_global("server", real_cfg(), run=run, path=tmp_path / "g.json", apply=True, brew_plan=lambda h, c, run: [])
    # Red if: the drill switch (simulating dev-harness gone while it is alive) lets real node / pm2 upgrades through: a drill would really swap the pm2 daemon
    assert {(i["name"], i["action"]) for i in r["plan"] if i["name"] in ("node", "pm2")} == {("node", "handoff"), ("pm2", "handoff")}
    assert not r["results"] and not [c for c in st["calls"] if c[0] in ("bash", "systemctl")]
    assert AC.dormant_reason({}, env={AC.SIM_ENV: "1"}) and not AC.dormant_reason({}, env={AC.SIM_ENV: "1"}, real=True)


def test_pm2_apply_rechecks_dormancy_and_version_after_getting_lock():
    st, run = _world()
    tool = G.tool_for(real_cfg()["global"], "pm2", "server")
    it = {"name": "pm2", "cur": "7.1.4", "to": "7.1.5", "host": "server", "level": "patch"}

    @contextlib.contextmanager
    def got(**kw):
        yield True
    r = G.apply_one(it, tool, {}, run, dormant=True, lock=got, still_dormant=lambda: False)
    # Red if: dev-harness woke while waiting for the lock and the daemon is still swapped per the old plan
    assert r["status"] == "failed" and r["before_effect"] and "awake again" in r["detail"]
    assert not [c for c in st["calls"] if c[0] in ("bash", "systemctl")]
    n = {"probe": 0}

    def run_changing(argv, timeout=60):   # first probe (outside the lock) reads 7.1.4; someone upgrades while waiting, reread under the lock = 7.1.5
        if argv == ["pm2", "--version"]:
            n["probe"] += 1
            return 0, "7.1.4\n" if n["probe"] == 1 else "7.1.5\n"
        return run(argv, timeout)
    r = G.apply_one(it, tool, {}, run_changing, dormant=True, lock=got, still_dormant=lambda: True)
    # Red if: no reread after locking, overwriting what someone just upgraded
    assert r["status"] == "failed" and r["before_effect"] and "version changed" in r["detail"]


def test_scan_does_not_send_company_packages_to_osv_when_dormant(tmp_path):
    for rel in ("dev_harness/.venv", "Personal/Gideon/.venv"):
        v = tmp_path / rel
        (v / "lib/python3.15/site-packages/certifi-1.0.dist-info").mkdir(parents=True)
        (v / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    sent = []

    def fetch(q):
        sent.extend(x["package"]["name"] + "|" + x["version"] for x in q)
        return [{} for _ in q]
    cfg = {"owner": [{"match": "dev_harness", "owner": "dev-harness"}, {"match": "Personal/Gideon", "owner": "Gideon"}], **DORMANT}
    SW.scan(tmp_path, cfg, fetch=fetch, run=lambda a, t=0: (127, ""))
    n_dormant = len(sent)
    sent.clear()
    SW.scan(tmp_path, {**cfg, "devharness": {}}, fetch=fetch, run=lambda a, t=0: (127, ""))
    # Red if: company envs are queried in OSV before being dropped (names / versions leak, failures recorded as source faults); control: both queried while awake
    assert n_dormant == 1 and len(sent) == 2


def test_scan_software_drops_company_components_before_osv(tmp_path, monkeypatch):
    from gideon.dev import swscan_sw as W
    cfg = {"owner": [{"match": "dev_harness", "owner": "dev-harness"}], "software": {"probes": []}, **DORMANT}
    seen = []
    monkeypatch.setattr(W, "osv_npm", lambda comps, fetch: seen.extend(c["where"] for c in comps) or ({}, {"name": "OSV", "ok": True, "error": ""}))
    monkeypatch.setattr(W, "pyenv_interpreters", lambda home: [W.comp("pyenv", "python", "3.1", "/h/dev_harness/py"), W.comp("pyenv", "python", "3.2", "/h/.pyenv/x")])
    W.scan_software(tmp_path, cfg, run=lambda a: (127, ""))
    # Red if: company components still enter the OSV batch query
    assert seen and not any("dev_harness" in w for w in seen)


def test_fleet_failed_host_does_not_resurrect_old_company_findings(tmp_path):
    old = {"hosts": {"rusty": {"ok": True, "ts": 5, "findings": [
        {"key": "rusty|/a|X|p|1", "owner": "dev-harness", "host": "rusty", "severity": "critical"},
        {"key": "rusty|/b|Z|r|1", "owner": "Gideon", "host": "rusty", "severity": "critical"}]}}}
    path = tmp_path / "f.json"
    old["alerted"] = ["rusty|/b|Z|r|1"]   # Gideon's one was pushed last round, not a new hit; only check whether the company one is brought back and re-pushed
    path.write_text(json.dumps(old), encoding="utf-8")
    cfg = {"fleet": [{"id": "rusty", "ssh": ["ssh", "rusty"], "repo": "~/x"}], **DORMANT}
    rep = F.run_fleet(cfg, run=lambda argv, timeout=None: (255, "no route"), push=lambda *a, **k: "succeeded", path=path, now=9.0)
    # Red if: a failed scan reuses the last good result and brings the old company highs back into the summary (pushed again as "new")
    assert [f["owner"] for f in rep["hosts"]["rusty"]["findings"]] == ["Gideon"]


def test_fleet_skipped_handoff_does_not_mark_results_as_handed_over(tmp_path):
    res = {"rid": "r1", "key": "k", "name": "x", "status": "fixed", "detail": "", "from": "1", "to": "2"}
    def glob(hid, apply):
        return {"plan": [], "results": [dict(res)], "asked": []}
    cfg = {"fleet": [{"id": "server", "local": True}]}

    def go(handoff, name):
        return F.run_fleet(cfg, local_scan=lambda: {"envs": [], "software": [], "bad_sources": []}, global_runner=glob,
                           push=lambda *a, **k: "succeeded", path=tmp_path / name, now=1.0, handoff=handoff)
    skipped = go(lambda hosts, cfg, now: {"retired": True, "why": "x", "upgraded": 1, "pending_left": 0, "owned": []}, "a.json")
    done = go(lambda hosts, cfg, now: {"sent": 1, "done": [], "retry": [], "invalid": [], "broken": [], "heartbeat": "x", "upgraded": 1, "owned": []}, "b.json")
    # Red if: a dormant skip also records "handed off": when dev-harness wakes (dormancy is reversible) these results are deduped away and never handed over
    assert skipped["global_seen_handoff"] == {} and "r1" in done["global_seen_handoff"]


def test_node_apply_also_rechecks_dormancy():
    st, run = _world()
    tool = G.tool_for(real_cfg()["global"], "node", "server")
    it = {"name": "node", "cur": "26.13.1", "to": "26.15.1", "host": "server", "level": "minor"}
    r = G.apply_one(it, tool, {}, run, dormant=True, still_dormant=lambda: False)
    # Red if: the recheck covers only the pm2 (pm2_mutate) branch and node still changes the shared symlink on the dormancy cached at the start of the round
    assert r["status"] == "failed" and r["before_effect"] and not [c for c in st["calls"] if c[0] == "bash"]
    r = G.apply_one(it, tool, {}, run, dormant=True, still_dormant=lambda: True)
    assert r["status"] == "fixed" and st["node"] == "26.15.1"   # control: still dormant, upgrade


def test_scan_counts_every_skipped_company_item(tmp_path, monkeypatch):
    from gideon.dev import swscan_sw as W
    v = tmp_path / "dev_harness" / ".venv"
    (v / "lib/python3.15/site-packages").mkdir(parents=True)
    (v / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    monkeypatch.setattr(W, "pyenv_interpreters", lambda home: [W.comp("pyenv", "python", "3.1", "/h/dev_harness/py")])
    cfg = {"owner": [{"match": "dev_harness", "owner": "dev-harness"}], **DORMANT}
    rep = SW.scan(tmp_path, cfg, fetch=lambda q: [{} for _ in q], run=lambda a, t=0: (127, ""))
    # Red if: envs / components filtered at the source are not counted in company_skipped (the summary sees only the leftovers filtered later)
    assert rep["company_skipped"] == 2


def test_swscan_company_module_is_the_single_source():
    from gideon.dev import swscan_company as SC
    # Red if: swscan.drop_company / COMPANY_OWNERS is not the same object as in swscan_company (two copies drifting after the split)
    assert SW.drop_company is SC.drop_company and SW.COMPANY_OWNERS is SC.COMPANY_OWNERS == frozenset({"dev-harness", "team repo"})
