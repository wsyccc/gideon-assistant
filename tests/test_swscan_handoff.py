# -*- coding: utf-8 -*-
"""swscan stage 5 dev-harness handoff: fake entry point, no processes. Each comment says what change makes it fail."""
from __future__ import annotations

import json

from gideon.dev import swscan_handoff as H
from gideon.dev import swscan_fleet as F

FIXED = {"key": "k", "status": "fixed", "detail": "d", "env": "/e", "package": "certifi", "severity": "high",
         "from": "1", "to": "2", "advisory": "GHSA-1"}


def hosts(*fix):
    return {"server": {"ok": True, "fix": list(fix)}, "mac": {"ok": False, "fix": []}}


class Fake:
    def __init__(self, rc=0, verdict="unrelated"):
        self.rc, self.verdict, self.calls = rc, verdict, []

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[1] == "heartbeat":
            return 0, json.dumps({"ok": True, "verdict": "recorded"})
        return self.rc, json.dumps({"ok": self.rc == 0, "verdict": self.verdict, "why": "w"})


CFG = {"handoff": {"bin": "/x/upgrade-handoff"}}


def go(tmp_path, h, run, push=None):
    return H.run_handoffs(h, CFG, now=1e9, run=run, push=push, path=tmp_path / "h.json")


def test_merge_advisories_and_security_flag(tmp_path):
    # Fails if: merging is removed / security is always False
    f2 = {**FIXED, "key": "k2", "advisory": "GHSA-2", "severity": "medium"}
    run = Fake()
    r = go(tmp_path, hosts(FIXED, f2), run)
    n = [c for c in run.calls if c[1] == "notify"]
    assert len(n) == 1 and "--security" in n[0] and n[0].count("--advisory") == 2
    assert n[0][n[0].index("--from") + 1] == "1" and n[0][n[0].index("--to") + 1] == "2"
    assert r["done"][0]["verdict"] == "unrelated"


def test_medium_not_security_and_removed_not_reported(tmp_path):
    # Fails if: medium/low also get --security, or removed is reported as an upgrade
    run = Fake()
    go(tmp_path, hosts({**FIXED, "severity": "medium"}, {**FIXED, "status": "removed", "to": ""}), run)
    n = [c for c in run.calls if c[1] == "notify"]
    assert len(n) == 1 and "--security" not in n[0]


def test_rc1_stays_pending_and_resent_rc2_dropped(tmp_path):
    # Fails if: rc1 does not stay pending (lost report) / rc2 is resent
    go(tmp_path, hosts(FIXED), Fake(rc=1))
    st = json.loads((tmp_path / "h.json").read_text())
    assert len(st["pending"]) == 1
    run = Fake(rc=0, verdict="merged")
    go(tmp_path, hosts(), run)   # no new upgrades this run; pending is still resent
    assert len([c for c in run.calls if c[1] == "notify"]) == 1
    assert json.loads((tmp_path / "h.json").read_text())["pending"] == {}
    go(tmp_path, hosts(FIXED), Fake(rc=2))
    run = Fake()
    go(tmp_path, hosts(FIXED), run)
    assert not [c for c in run.calls if c[1] == "notify"]


def test_broken_pushes_once_and_keeps_pending(tmp_path):
    # Fails if: a broken entry point is not alerted / alerted every run / pending is lost
    pushes = []

    def push(*a):
        pushes.append(a)
        return "succeeded"
    r = go(tmp_path, hosts(FIXED), Fake(rc=255), push)
    assert len(r["broken"]) == 1 and len(pushes) == 1
    go(tmp_path, hosts(), Fake(rc=255), push)
    assert len(pushes) == 1
    assert len(json.loads((tmp_path / "h.json").read_text())["pending"]) == 1


def test_heartbeat_lists_only_ok_hosts_with_stable_sweep_id(tmp_path):
    # Fails if: failed hosts are listed in the heartbeat / sweep-id includes time of day
    run = Fake()
    r = go(tmp_path, hosts(FIXED), run)
    hb = [c for c in run.calls if c[1] == "heartbeat"][0]
    assert hb[hb.index("--machines") + 1] == "server" and hb[hb.index("--sweep-id") + 1] == "swscan-2001-09-09"
    assert hb[hb.index("--upgraded") + 1] == "1" and r["heartbeat"] == "recorded"


def test_fleet_calls_handoff_and_survives_its_crash(tmp_path):
    # Fails if: run_fleet does not call handoff / a handoff crash sinks the summary
    cfg = {"fleet": [{"id": "server", "local": True}]}
    rep0 = {"envs": [], "software": []}
    seen = []
    ok = {"sent": 0, "done": [], "retry": [], "invalid": [], "broken": [], "heartbeat": "recorded"}
    r = F.run_fleet(cfg, local_scan=lambda: rep0, push=lambda *a: "succeeded", path=tmp_path / "f.json",
                    handoff=lambda h, c, n: seen.append(1) or ok)
    assert seen and r["handoff"]["heartbeat"] == "recorded" and "heartbeat recorded" in F.summarize(r)
    r = F.run_fleet(cfg, local_scan=lambda: rep0, push=lambda *a: "succeeded", path=tmp_path / "f2.json",
                    handoff=lambda h, c, n: 1 / 0)
    assert "error" in r["handoff"]


# Global software / brew auto-upgrades (incl. deps brew pulled along) are reported to dev-harness too;
# brew uses --ecosystem brew and no --env. Fails if: only fix (pip) results are reported, not global.
def test_global_and_brew_upgrades_notified(tmp_path):
    h = {"rusty": {"ok": True, "fix": [], "global": {"results": [
        {"status": "fixed", "name": "docker", "eco": "brew", "from": "29.9.1", "to": "29.9.3",
         "also": [{"name": "docker-compose", "from": "5.2.0", "to": "5.7.0"}, {"name": "newdep", "from": "", "to": "1"}]},
        {"status": "fixed", "name": "codex", "from": "0.163.0", "to": "0.165.0"},
        {"status": "unknown", "name": "tmux", "eco": "brew", "from": "3.7b", "to": "3.8"}]}}}
    run = Fake()
    go(tmp_path, h, run)
    n = {c[c.index("--software") + 1]: c for c in run.calls if c[1] == "notify"}
    assert set(n) == {"docker", "docker-compose", "codex"}
    d = n["docker"]
    assert d[d.index("--ecosystem") + 1] == "brew" and "--env" not in d and d[d.index("--to") + 1] == "29.9.3"
    assert d[d.index("--machine") + 1] == "rusty" and d[d.index("--source") + 1] == "gideon"
    assert "--ecosystem" not in n["codex"]


# Target unknown / failed but readback shows a dep changed -> the dep is still reported. Fails if: only fixed counts.
def test_brew_also_reported_even_if_target_not_fixed(tmp_path):
    h = {"rusty": {"ok": True, "fix": [], "global": {"results": [
        {"status": "unknown", "name": "tmux", "eco": "brew", "from": "3.7b", "to": "3.8",
         "also": [{"name": "libevent", "from": "2.1.13", "to": "2.1.13_1"}]}]}}}
    run = Fake()
    go(tmp_path, h, run)
    assert [c[c.index("--software") + 1] for c in run.calls if c[1] == "notify"] == ["libevent"]
