# -*- coding: utf-8 -*-
"""swscan stage 6, global software: a fake world (command table), no network, no subprocesses. Each comment says which change would make it fail.
Push text asserted below is owner-facing Chinese by design."""
from __future__ import annotations

import json

from gideon.dev import swscan_fleet as F
from gideon.dev import swscan_global as G

DENO = {"name": "deno", "probe": ["deno", "-v"], "regex": r"v(\d+\.\d+\.\d+)", "latest": ["latest-deno"],
        "upgrade": [["inst", "{to}"]], "rollback": [["back", "{prev}"]], "selfcheck": [["selfchk"]]}
CODEX = {"name": "codex", "probe": ["codex", "-v"], "regex": r"codex-cli (\d+\.\d+\.\d+)", "latest": ["latest-codex"],
         "upgrade": [["codex", "update"]], "latest_only": True}
GH = {"name": "gh", "probe": ["gh", "-v"], "regex": r"gh version (\d+\.\d+\.\d+)", "latest": ["latest-gh"]}
CFG = {"global": {"auto_hosts": ["server"], "scan_only_hosts": ["friday"],
                  "tool": [DENO, CODEX, GH]}}


class World:
    """Fake host: version table + command log (calls). pm2 / node belong to dev-harness, so the pm2 daemon is not simulated here."""
    def __init__(self, deno="24.1.0", codex="0.163.0", latest_deno='["24.1.0","24.2.0","26.13.0"]',
                 latest_codex='["0.163.0","0.165.0"]', selfcheck_rc=0, inst_rc=0):
        self.v = {"deno": deno, "codex": codex, "gh": "2.102.0", "node": "24.1.0", "pm2": "6.0.13"}
        self.latest = {"latest-deno": latest_deno, "latest-codex": latest_codex, "latest-gh": "v2.102.0",
                       "latest-node": '["24.1.0","24.2.0","26.13.0"]', "latest-pm2": '["6.0.13","6.0.14","7.0.0"]'}
        self.selfcheck_rc, self.inst_rc = selfcheck_rc, inst_rc
        self.calls: list[list[str]] = []

    def run(self, argv, timeout=60):
        self.calls.append(argv)
        a = argv[0]
        if a in self.latest:
            return 0, self.latest[a]
        if argv == ["deno", "-v"]:
            return 0, f"v{self.v['deno']}\n"
        if a == "codex" and argv[1] == "-v":
            return 0, f"codex-cli {self.v['codex']}\n"
        if a == "gh":
            return 0, f"gh version {self.v['gh']} (x)\n"
        if a == "inst":
            if self.inst_rc:
                return self.inst_rc, "boom"
            self.v["deno"] = argv[1]
            return 0, ""
        if a == "back":
            self.v["deno"] = argv[1]
            return 0, ""
        if a == "selfchk":
            return self.selfcheck_rc, "bad" if self.selfcheck_rc else ""
        if argv == ["codex", "update"]:
            self.v["codex"] = "0.165.0"
            return 0, ""
        return 0, ""


def plan(host, w):
    return G.plan_global(host, CFG, w.run)


# Version levels: codex 0.163->0.165 is minor (auto); deno 24->26 changes major -> major. Fails if classify treats 0.x as major.
def test_classify():
    assert G.classify("0.163.0", "0.165.0") == "minor"
    assert G.classify("1.2.3", "1.2.9") == "patch"
    assert G.classify("24.1.0", "26.13.0") == "major"
    assert G.classify("1.0.0", "1.0.0") == "none"
    assert G.parse_versions('["1.0.0","1.1.0-rc.1","v2.3.4"]') == ["1.0.0", "2.3.4"]   # pre-releases excluded, v prefix accepted


# deno 24 with only 26 available -> ask only, no auto; auto only for a newer same-major version. Fails if ask is treated as auto.
def test_plan_major_only_asks():
    w = World(latest_deno='["24.1.0","26.13.0"]')
    items = [i for i in plan("server", w) if i["name"] == "deno"]
    assert [(i["action"], i["to"]) for i in items] == [("ask", "26.13.0")]
    w = World()
    items = [i for i in plan("server", w) if i["name"] == "deno"]
    assert [(i["action"], i["to"]) for i in items] == [("auto", "24.2.0"), ("ask", "26.13.0")]


# codex replay: 0.163 -> 0.165 auto; gh has no upgrade steps, so report only, never auto.
def test_plan_codex_auto_gh_report():
    w = World(latest_deno='["24.1.0"]')
    w.latest["latest-gh"] = "v2.103.0"
    it = {i["name"]: i for i in plan("server", w)}
    assert (it["codex"]["action"], it["codex"]["to"], it["codex"]["level"]) == ("auto", "0.165.0", "minor")
    assert it["gh"]["action"] == "report" and it["gh"]["to"] == "2.103.0"


# latest_only: when latest crosses a major, codex update would jump straight to it -> no auto. Fails without the latest_only check.
def test_latest_only_blocks_auto():
    w = World(latest_codex='["0.163.0","0.165.0","1.0.0"]', latest_deno='["24.1.0"]')
    cs = [i for i in plan("server", w) if i["name"] == "codex"]
    assert [i["action"] for i in cs] == ["ask"]


# friday is scan-only: even with apply=True nothing changes. Fails if the scan-only check beyond auto_hosts is removed.
def test_friday_scan_only(tmp_path):
    w = World(latest_deno='["24.1.0"]')
    rep = G.run_global("friday", CFG, run=w.run, path=tmp_path / "g.json", apply=True)
    assert rep["results"] == [] and w.v["codex"] == "0.163.0"
    assert [a["action"] for a in rep["asked"]] == ["scan_only"]
    assert not any(c[:1] == ["codex"] and c[1:] == ["update"] for c in w.calls)


# Minor auto-upgrade + readback; a major is asked only once (not again in round two).
def test_run_global_auto_and_ask_once(tmp_path):
    w = World(latest_deno='["24.1.0","26.13.0"]')
    p = tmp_path / "g.json"
    r1 = G.run_global("server", CFG, run=w.run, path=p, apply=True)
    assert [(r["name"], r["status"]) for r in r1["results"]] == [("codex", "fixed")] and w.v["codex"] == "0.165.0"
    assert [a["name"] for a in r1["asked"]] == ["deno"] and w.v["deno"] == "24.1.0"
    r2 = G.run_global("server", CFG, run=w.run, path=p, apply=True)
    assert [x["rid"] for x in r2["results"]] == [x["rid"] for x in r1["results"]]   # only the 7-day result replay (fleet dedupes by rid), no new action
    st, sent = {}, []
    for r in (r1, r2):   # "ask once" is enforced by the pusher via its asked set
        G.push_global({"server": {"ok": True, "global": {**r, "results": []}}}, lambda *a: sent.append(a) or "succeeded", st)
    assert len(sent) == 1


# Without apply: scan only.
def test_no_apply_is_read_only(tmp_path):
    w = World(latest_deno='["24.1.0"]')
    G.run_global("server", CFG, run=w.run, path=tmp_path / "g.json")
    assert w.v["codex"] == "0.163.0"


# Self-check fails -> roll back to the old version, and no retry. Fails without the rollback call.
def test_selfcheck_fail_rolls_back(tmp_path):
    w = World(selfcheck_rc=1, latest_deno='["24.1.0","24.2.0"]')
    p = tmp_path / "g.json"
    r = G.run_global("server", CFG, run=w.run, path=p, apply=True)
    n = [x for x in r["results"] if x["name"] == "deno"][0]
    assert n["status"] == "rolled_back" and w.v["deno"] == "24.1.0"
    r2 = G.run_global("server", CFG, run=w.run, path=p, apply=True)
    assert [x["status"] for x in r2["results"] if x["name"] == "deno" and "rid" not in x] == ["skipped"]   # entries with a rid are the 7-day replay


# Rollback also fails (stuck at a third version) -> unknown carries the readback as the hold baseline; a human changes the version before the next
# scan -> not held, upgrades as usual. Fails if unknown lacks `after` (empty held makes the human-changed version the baseline).
def test_rollback_failed_unknown_holds_readback_version_not_next_scan(tmp_path):
    w = World(selfcheck_rc=1, latest_deno='["24.1.0","24.2.0"]')
    base = w.run
    w.run = lambda argv, timeout=60: (w.v.update(deno="24.1.5") or (1, "nope")) if argv[0] == "back" else base(argv, timeout)
    p = tmp_path / "g.json"
    r = G.run_global("server", CFG, run=w.run, path=p, apply=True)
    assert [x["status"] for x in r["results"] if x["name"] == "deno"] == ["unknown"]
    assert json.loads(p.read_text())["held"] == {"server|global|deno": "24.1.5"}
    w.v["deno"], w.selfcheck_rc, w.run = "24.1.1", 0, base   # handled by a human (before the next scan)
    n = len([c for c in w.calls if c[0] == "inst"])
    G.run_global("server", CFG, run=w.run, path=p, apply=True)
    assert len([c for c in w.calls if c[0] == "inst"]) == n + 1 and w.v["deno"] == "24.2.0"


# bl-1191d01f: plan read the version, apply_one's first probe failed briefly → nothing done (before_effect), upgraded as usual next round.
# Fails without before_effect on the first mismatch → tried records failed and this installed version is never auto-upgraded again.
def test_first_probe_glitch_is_before_effect_and_retried(tmp_path):
    w = World(latest_deno='["24.1.0","24.2.0"]')
    base, probes = w.run, []

    def run(argv, timeout=60):
        if argv == ["deno", "-v"]:
            probes.append(1)
            if len(probes) == 2:   # 1st = plan, 2nd = apply_one before acting
                return 1, "resource temporarily unavailable"
        return base(argv, timeout)
    p = tmp_path / "g.json"
    r = G.run_global("server", CFG, run=run, path=p, apply=True)
    deno = [x for x in r["results"] if x["name"] == "deno"][0]
    assert deno["status"] == "failed" and deno["before_effect"] and not [c for c in w.calls if c[0] == "inst"]
    assert json.loads(p.read_text())["tried"] == {}
    G.run_global("server", CFG, run=run, path=p, apply=True)
    assert w.v["deno"] == "24.2.0"


# Display / fleet wiring: server injected via global_runner, results land in fleet.json with one push; friday reports scan-only.
def test_fleet_pushes_global(tmp_path):
    cfg = {"fleet": [{"id": "server", "local": True, "autofix": True}], **CFG}
    pushed = []
    rep = F.run_fleet(cfg, local_scan=lambda: {"envs": [], "software": [], "bad_sources": []}, fixer=lambda h, r: [],
                      global_runner=lambda h, apply: {"plan": [], "asked": [{"name": "deno", "cur": "24.1.0", "to": "26.13.0", "action": "ask"}],
                                                      "results": [{"key": "k", "name": "codex", "status": "fixed", "detail": "codex 0.163.0 → 0.165.0"}]},
                      push=lambda t, b, c, r: pushed.append((t, b)) or "succeeded", path=tmp_path / "f.json", now=1.0)
    assert rep["global_pushed"] == ["succeeded"]
    t, b = pushed[0]
    assert "自动升 1" in t and "[ask] deno 24.1.0 → 26.13.0" in b and "codex 0.163.0 → 0.165.0" in b


# push_global: skipped not pushed; scan-only (friday) new versions are pushed; failed hosts are not. Fails without the skipped filter.
def test_push_global_filters():
    sent = []
    def push(t, b, c, r):
        sent.append((t, b))
        return "succeeded"
    hosts = {"a": {"ok": True, "global": {"results": [{"status": "skipped", "name": "x", "detail": ""}], "asked": []}},
             "friday": {"ok": True, "global": {"results": [], "asked": [{"name": "codex", "cur": "0.1.0", "to": "0.2.0", "action": "scan_only"}]}},
             "bad": {"ok": False, "global": {"results": [{"status": "fixed", "name": "y", "detail": "d"}], "asked": []}}}
    assert G.push_global(hosts, push) == ["succeeded"]
    assert "friday" in sent[0][0] and "只扫不升" in sent[0][1]





# ---- pm2 / node: permanently report-only, upgraded by dev-harness ----
NODE_CFG = {"name": "node", "probe": ["node", "-v"], "regex": r"v(\d+\.\d+\.\d+)", "latest": ["latest-node"],
            "upgrade": [["inst", "{to}"]], "rollback": [["back", "{prev}"]]}   # upgrade deliberately configured: code still ignores it
PM2_CFG = {"name": "pm2", "probe": ["pm2", "--version"], "regex": r"^(\d+\.\d+\.\d+)", "latest": ["latest-pm2"],
           "upgrade": [["inst", "{to}"]]}


def _owned_world():
    w = World()
    orig = w.run

    def run(argv, timeout=60):
        if argv == ["node", "-v"]:
            w.calls.append(argv)
            return 0, f"v{w.v['node']}\n"
        if argv == ["pm2", "--version"]:
            w.calls.append(argv)
            return 0, f"{w.v['pm2']}\n"
        return orig(argv, timeout)
    w.run = run
    return w


# Acceptance: auto host + apply=True, pm2 / node have minor and major updates -> handoff only (no auto / ask), no upgrade command,
# not in pending notices (dev-harness's reminder asks the owner). Fails without plan_global's dev_harness_owned branch (minor becomes auto, runs inst).
def test_pm2_node_new_version_only_handed_off_never_upgraded(tmp_path):
    w = _owned_world()
    cfg = {"global": {"auto_hosts": ["server"], "tool": [NODE_CFG, PM2_CFG]}}
    r = G.run_global("server", cfg, run=w.run, path=tmp_path / "g.json", apply=True, brew_plan=lambda h, c, run: [])
    acts = sorted((i["name"], i["to"], i["action"]) for i in r["plan"])
    assert acts == [("node", "24.2.0", "handoff"), ("node", "26.13.0", "handoff"),
                    ("pm2", "6.0.14", "handoff"), ("pm2", "7.0.0", "handoff")]
    assert not r["results"] and not r["asked"]
    assert not [c for c in w.calls if c[0] in ("inst", "back", "npm", "systemctl") or c[:2] in (["pm2", "save"], ["pm2", "update"])]
    assert (w.v["node"], w.v["pm2"]) == ("24.1.0", "6.0.13")


# Backstop: even calling apply_one on node directly (bypassing plan) runs no upgrade steps and no probe. Fails without apply_one's dev_harness_owned guard.
def test_apply_one_refuses_dev_harness_owned_tool():
    w = _owned_world()
    it = {"name": "node", "cur": "24.1.0", "to": "24.2.0", "host": "server", "level": "minor"}
    r = G.apply_one(it, NODE_CFG, {}, w.run)
    assert r["status"] == "failed" and r.get("before_effect") and w.calls == []


# Real config: pm2 / node are still recognised as dev-harness-owned (handoff only while it is awake); [global] has no pm2_ flow params.
# The upgrade steps after dormancy are locked by tests/test_swscan_dormant.py (bl-ef07ed2a). Fails if owner is removed and renamed to escape DEV_HARNESS_OWNED.
def test_real_config_pm2_node_still_dev_harness_owned_when_awake():
    from gideon.dev import swscan as SW
    g = SW.load_config()["global"]
    for t in g["tool"]:
        if t["name"] in ("pm2", "node"):
            assert G.dev_harness_owned(t) and t.get("owner") == "dev-harness"
    assert not [k for k in g if k.startswith("pm2_")]


# brew node / node@22 / pm2 are handoff only too: no ask even across a major (the owner is never asked to reply "upgrade"). Fails without the swscan_brew branch.
def test_brew_node_formula_is_handoff():
    from gideon.dev import swscan_brew as BR
    outdated = {"formulae": [{"name": "node@22", "installed_versions": ["22.1.0"], "current_version": "22.2.0"},
                             {"name": "node", "installed_versions": ["24.1.0"], "current_version": "26.0.0"},
                             {"name": "jq", "installed_versions": ["1.7.0"], "current_version": "1.7.1"}]}

    def run(argv, timeout=60):
        if "outdated" in argv:
            return 0, json.dumps(outdated)
        return 0, ""
    cfg = {"global": {"auto_hosts": ["rusty"]}, "brew": {"bin": ["/b/brew"]}}
    items = BR.plan_brew("rusty", cfg, run, exists=lambda p: True)
    acts = {i["name"]: i["action"] for i in items}
    assert acts["node@22"] == acts["node"] == "handoff" and acts["jq"] == "auto"


# The fleet handoff result lists dev-harness-owned items and never calls notify for them (nothing was upgraded). Fails without owned_by_dev_harness, or if they go to notify.
def test_handoff_lists_owned_without_notify(tmp_path):
    from gideon.dev import swscan_handoff as SH
    calls = []
    hosts = {"server": {"ok": True, "fix": [], "global": {"results": [], "plan": [
        {"name": "pm2", "cur": "6.0.13", "to": "6.0.14", "action": "handoff"},
        {"name": "codex", "cur": "0.1.0", "to": "0.2.0", "action": "auto"}]}}}
    res = SH.run_handoffs(hosts, {"handoff": {"bin": "/x/upgrade-handoff"}}, now=1.0,
                          run=lambda argv, timeout=0: calls.append(argv) or (0, '{"verdict": "recorded"}'), path=tmp_path / "h.json")
    assert res["owned"] == ["pm2 6.0.13→6.0.14@server"]
    assert not [c for c in calls if c[1] == "notify"]
    assert "upgraded by dev-harness (Gideon does not touch): pm2 6.0.13→6.0.14@server" in F.summarize(
        {"hosts": {}, "handoff": res, "new": 0, "pushed": ""})
