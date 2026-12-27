# -*- coding: utf-8 -*-
"""hosts.pkg_upgrade: rusty brew upgrades directly over ssh, "needs a human" only on a real authorization error / real
hang; server apt calls sudo only with the whitelist + sudoers file present + `sudo -n -l` listing that passwordless
command. All ctx.run calls are faked (the rusty side replies per the real node script's payload); no real hosts."""
from __future__ import annotations

import ast
import base64
import importlib.util
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from gideon import config as C
from gideon.connectors import hostupgrade as H
from gideon.core.executor import BeforeEffectError, Executor
from gideon.core.store import Store

ROOT = Path(__file__).resolve().parents[1]
REG = C.load(ROOT / "config")
NODE = ROOT / "src" / "gideon" / "node" / "brew_upgrade.py"
CAP = "hosts.pkg_upgrade"


@dataclass
class Ctx:
    run: object
    registry: object = REG
    actor: str = "alex"


def payload_of(argv) -> dict:
    return json.loads(base64.b64decode(argv[-1].split()[-1].strip("'")))


def ver(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v))


class Rusty:
    """Fake rusty: accepts only brew_upgrade.py sent over ssh, replies per op; records every payload."""

    def __init__(self, plan, apply=None, read=None):
        self.replies = {"plan": plan, "apply": apply, "read": read}
        self.ops: list[dict] = []

    def __call__(self, argv, input=None, timeout=60):
        assert argv[0] == "ssh" and "rusty" in argv, argv
        assert input == NODE.read_text(encoding="utf-8")       # runs the registered fixed script, not an assembled command
        p = payload_of(argv)
        self.ops.append(p)
        return 0, json.dumps(self.replies[p["op"]]) + "\n", ""

    def op_names(self):
        return [p["op"] for p in self.ops]


def plan(versions=("2.102.0",), to="2.105.0", kind="formula", busy=(), pinned=False, deps=None, running=()):
    out = {"current_version": to, "installed_versions": list(versions), "pinned": pinned} if to else None
    return {"brew": "/opt/homebrew/bin/brew", "kind": kind, "versions": list(versions), "outdated": out,
            "deps": deps or {}, "busy": list(busy), "running": list(running), "source": []}


def dep(cur, new, pinned=False):
    return {"current_version": new, "installed_versions": [cur], "pinned": pinned}


def applied(rc=0, after="2.105.0", tail="==> Upgrading gh\n  2.102.0 -> 2.105.0\n==> Pouring gh--2.105.0.arm64_sequoia.bottle.tar.gz\n",
            timed_out=False, hang=False, running=()):
    return {"rc": None if timed_out else rc, "timed_out": timed_out, "log_tail": tail, "running": list(running),
            "hang": hang, "log": "/tmp/gideon-upgrade-x.log" if timed_out else "",
            "after": {"kind": "formula", "versions": [after]}}


def read(v="2.105.0"):
    return {"installed": {"kind": "formula", "versions": [v]}}


def executor(tmp_path, run):
    return Executor(REG, Store(tmp_path / "g.db"), run=run, lock_dir=tmp_path / "locks", allow_disabled=True, host="server")


def go(ex, params, rid="upg-1"):
    return ex.execute(CAP, params, principal_kind="cli", principal_id="alex", request_id=rid)


# ---------------- rusty:brew ----------------

def test_replay_bl_98c5fa34_rusty_brew_upgrades_over_ssh_without_human(tmp_path):
    # rusty gh 2.102.0 → 2.105.0. Fails if: it assumes "rusty brew needs a GUI terminal" and skips ssh / asks for a
    # human after success / counts success without read-back
    r = Rusty(plan(), applied(), read())
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh", "target": "2.105.0"})
    assert out.status == "succeeded", out.as_dict()
    assert r.op_names() == ["plan", "apply", "read"]
    assert {k: v for k, v in r.ops[1].items() if k != "busy"} == {"op": "apply", "pkg": "gh", "cask": False,
                                                                  "timeout": H.TIMEOUT, "expect": {"gh": "2.105.0"},
                                                                  "expect_new": [], "expect_kegs": {}}
    res, ev = out.receipt.result, out.receipt.verify
    assert res["action"] == "upgraded" and res["needs_human"] == "" and res["before"] == "2.102.0" and res["to"] == "2.105.0"
    assert ev["installed"] == "2.105.0" and ev["needs_human"] == "" and "upgrade-handoff notify" in ev["next"]


def test_same_request_id_replay_does_not_rerun(tmp_path):
    # Fails if: the same request_id runs brew upgrade again
    r = Rusty(plan(), applied(), read())
    ex = executor(tmp_path, r)
    go(ex, {"machine": "rusty", "package": "gh"})
    again = go(ex, {"machine": "rusty", "package": "gh"})
    assert again.receipt.replayed and r.op_names() == ["plan", "apply", "read"]


def test_already_at_target_does_not_upgrade(tmp_path):
    # Already upgraded by other means before the task arrived. Fails if: apply is called when already at target
    r = Rusty(plan(versions=("2.105.0",), to=""), None, read("2.105.0"))
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh", "target": "2.105.0"})
    assert out.status == "succeeded" and out.receipt.result["action"] == "already"
    assert "apply" not in r.op_names()


def test_latest_without_target_is_already(tmp_path):
    # Fails if: it upgrades when the formula is older than installed (openssl@3 3.6.4 vs 3.5.9)
    r = Rusty(plan(versions=("3.6.4",), to="3.5.9"), None, read("3.6.4"))
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "openssl@3"})
    assert out.status == "succeeded" and out.receipt.result["action"] == "already" and "apply" not in r.op_names()


def test_target_beyond_formula_is_refused_before_effect():
    # Fails if: it upgrades before the formula reaches the target (read-back would fall short) or reports it as done
    for p in (plan(versions=("2.102.0",), to=""), plan(versions=("2.102.0",), to="2.104.0")):
        r = Rusty(p)
        with pytest.raises(BeforeEffectError, match="not yet at target"):
            H.pkg_upgrade({"machine": "rusty", "package": "gh", "target": "2.105.0"}, Ctx(r))
        assert r.op_names() == ["plan"]


def test_cross_major_needs_allow_major():
    # Minor versions automatic, majors need approval. Fails if: 8 → 9 upgrades without allow_major, or not with it
    r = Rusty(plan(versions=("8.1.2",), to="9.0.2_1"), applied(after="9.0.2_1", tail="ok"))
    with pytest.raises(BeforeEffectError, match="crosses a major version"):
        H.pkg_upgrade({"machine": "rusty", "package": "ffmpeg"}, Ctx(r))
    assert r.op_names() == ["plan"]
    res = H.pkg_upgrade({"machine": "rusty", "package": "ffmpeg", "allow_major": True}, Ctx(r))
    assert res["action"] == "upgraded" and r.op_names() == ["plan", "plan", "apply"]


def test_pinned_and_not_installed_refused():
    # Fails if: a pinned package is upgraded / a missing package is treated as to-install
    with pytest.raises(BeforeEffectError, match="pin"):
        H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(Rusty(plan(pinned=True))))
    with pytest.raises(BeforeEffectError, match="not installed"):
        H.pkg_upgrade({"machine": "rusty", "package": "nope"}, Ctx(Rusty(plan(versions=(), kind=""))))


@pytest.mark.parametrize("busy,refused", [
    ([{"why": "colima / lima VM running", "cmd": ["pgrep"], "rc": 0, "out": "123 colima"}], True),
    ([{"why": "x", "cmd": ["pgrep"], "rc": 127, "out": ""}], True),              # cannot confirm = treat as in use
    ([{"why": "x", "cmd": ["pgrep"], "rc": 1, "out": ""}], False),
    ([{"why": "x", "cmd": ["pgrep"], "rc": 0, "out": ""}], False),
])
def test_busy_package_not_upgraded(busy, refused):
    # Same in-use rule as swscan. Fails if: docker upgrades while colima runs / upgrades when unconfirmable / refuses when confirmed idle
    r = Rusty(plan(versions=("29.9.1",), to="29.9.3", busy=busy), applied(after="29.9.3", tail="ok"))
    if refused:
        with pytest.raises(BeforeEffectError, match="in use"):
            H.pkg_upgrade({"machine": "rusty", "package": "docker"}, Ctx(r))
        assert "apply" not in r.op_names()
    else:
        assert H.pkg_upgrade({"machine": "rusty", "package": "docker"}, Ctx(r))["action"] == "upgraded"


def test_busy_groups_come_from_swscan_registration():
    # Fails if: in-use checks lack swscan's colima / tmux groups (upgrading docker / tmux would disrupt things in use)
    r = Rusty(plan(versions=("29.9.1",), to="29.9.3"), applied(after="29.9.3", tail="ok"))
    H.pkg_upgrade({"machine": "rusty", "package": "docker"}, Ctx(r))
    groups = r.ops[0]["busy"]
    assert any("docker" in g["pkgs"] and "colima" in " ".join(g["cmd"]) for g in groups)
    assert any(g["pkgs"] == ["tmux"] and g["cmd"][:2] == ["pgrep", "-lx"] for g in groups)


@pytest.mark.parametrize("deps,why", [
    ({"openssl@3": dep("3.6.4", "4.0.0")}, "crosses a major version"),
    ({"openssl@3": dep("3.6.4", "3.5.9")}, "older than installed"),
    ({"libvpx": dep("1.15.0", "1.15.2", pinned=True)}, "pin"),
])
def test_outdated_dependency_that_cannot_ride_along_blocks_upgrade(deps, why):
    # brew upgrade X also upgrades X's outdated dependencies. Fails if: a dependency crossing a major / being swapped for
    # an older formula / pinned is pulled along
    r = Rusty(plan(versions=("8.1.2",), to="8.1.3", deps=deps), applied(after="8.1.3", tail="ok"))
    with pytest.raises(BeforeEffectError, match=why):
        H.pkg_upgrade({"machine": "rusty", "package": "ffmpeg", "allow_major": True}, Ctx(r))
    assert r.op_names() == ["plan"]


def linked_dep(installed, active, new):
    return {"current_version": new, "installed_versions": list(installed), "active": active, "pinned": False}


@pytest.mark.parametrize("entry,why", [
    # 1.x in use (opt -> 1.5.0), an unlinked 2.0.0 keg kept, formula 2.1.0: brew installs and links 2.1.0 = in-use crosses a major
    (linked_dep(["1.5.0", "2.0.0"], "1.5.0", "2.1.0"), "in use 1.5.0 → 2.1.0 crosses a major version"),
    # opt link unreadable (cask / broken) and installed kegs span majors: cannot tell which is in use, require all to match
    (linked_dep(["1.5.0", "2.0.0"], "", "2.1.0"), "active version unreadable"),
    # node's active is not an installed keg (misread): not trusted, same strictness
    (linked_dep(["1.5.0", "2.0.0"], "2.9.9", "2.1.0"), "active version unreadable"),
])
def test_dependency_major_judged_on_linked_keg_not_max_installed(entry, why):
    # Fails if: the dependency major check uses the highest installed keg (2.0.0 → 2.1.0 looks minor) and lets a
    # ride-along upgrade replace the in-use 1.x with 2.x
    r = Rusty(plan(versions=("8.1.2",), to="8.1.3", deps={"libfoo": entry}), applied(after="8.1.3", tail="ok"))
    with pytest.raises(BeforeEffectError, match=why):
        H.pkg_upgrade({"machine": "rusty", "package": "ffmpeg", "allow_major": True}, Ctx(r))
    assert r.op_names() == ["plan"]


@pytest.mark.parametrize("installed", [["1.5.0", "2.0.0"], ["2.0.0", "2.0.5"]])
def test_dependency_linked_keg_same_major_rides_along(installed):
    # 2.0.0 in use (opt link), unlinked old 1.5.0 / new 2.0.5 kegs kept, formula 2.1.0 = minor, rides along normally.
    # Fails if: it requires every installed keg to share the major (ignoring a readable link) / receipt deps show a
    # version other than the one in use (the highest, 2.0.5)
    r = Rusty(plan(versions=("8.1.2",), to="8.1.3", deps={"libfoo": linked_dep(installed, "2.0.0", "2.1.0")}),
              applied(after="8.1.3", tail="ok"))
    res = H.pkg_upgrade({"machine": "rusty", "package": "ffmpeg"}, Ctx(r))
    assert r.ops[1]["expect"] == {"ffmpeg": "8.1.3", "libfoo": "2.1.0"} and res["deps"] == {"libfoo": ["2.0.0", "2.1.0"]}
    # The severity basis is passed to apply for re-checking (fails if missing / not what plan read)
    assert r.ops[1]["expect_kegs"] == {"libfoo": {"active": "2.0.0", "installed": installed}}


def test_same_major_dependency_rides_along_and_is_pinned_in_expect():
    # Fails if: a ride-along dependency is missing from expect (it would upgrade even if refreshed to a new major before apply)
    r = Rusty(plan(versions=("8.1.2",), to="8.1.3", deps={"dav1d": dep("1.5.1", "1.5.2")}), applied(after="8.1.3", tail="ok"))
    res = H.pkg_upgrade({"machine": "rusty", "package": "ffmpeg"}, Ctx(r))
    assert r.ops[1]["expect"] == {"ffmpeg": "8.1.3", "dav1d": "1.5.2"} and res["deps"] == {"dav1d": ["1.5.1", "1.5.2"]}


@pytest.mark.parametrize("pkg", ["node", "node@22", "pm2"])
def test_dev_harness_owned_target_refused_before_any_remote_call(pkg):
    # The pm2 daemon is shared; only dev-harness's pm2-node-migrate upgrades it. Fails if: node / node@N / pm2 is brew-upgraded directly
    r = Rusty(plan(versions=("26.13.0",), to="26.13.1"), applied(after="26.13.1"))
    with pytest.raises(BeforeEffectError, match="dev-harness"):
        H.pkg_upgrade({"machine": "rusty", "package": pkg}, Ctx(r))
    assert r.ops == []


def test_dev_harness_owned_dependency_blocks_upgrade():
    # Fails if: a same-major node is upgraded along as a dependency (bypassing dev-harness)
    r = Rusty(plan(versions=("1.0",), to="1.1", deps={"node": dep("26.13.0", "26.13.1")}), applied(after="1.1"))
    with pytest.raises(BeforeEffectError, match="node is upgraded by dev-harness"):
        H.pkg_upgrade({"machine": "rusty", "package": "yarn"}, Ctx(r))
    assert "apply" not in r.op_names()


@pytest.mark.parametrize("pkg", ["node", "node@22", "pm2"])
def test_dormant_dev_harness_releases_node_and_pm2(monkeypatch, pkg):
    # nobody upgrades once dev-harness is dormant; if Alex names it, upgrade it like a normal package. Red if: dev_harness_owned ignores dormancy and still refuses
    monkeypatch.setenv("GIDEON_DEV_HARNESS_DORMANT", "on")
    assert not H.dev_harness_owned(pkg)
    r = Rusty(plan(versions=("26.13.0",), to="26.13.1"), applied(after="26.13.1", tail="ok"))
    res = H.pkg_upgrade({"machine": "rusty", "package": pkg}, Ctx(r))
    assert res["action"] == "upgraded" and r.op_names() == ["plan", "apply"]
    assert r.ops[1]["dev_harness_markers"]        # a pinned variable cannot skip rusty's own marker recheck (red: whether to recheck follows the env var)


def test_dormant_dev_harness_node_dependency_rides_along(monkeypatch):
    # while dormant, node as a dependency is judged like any dependency. Red if: still blocked as "upgraded by dev-harness"
    monkeypatch.setenv("GIDEON_DEV_HARNESS_DORMANT", "on")
    r = Rusty(plan(versions=("1.0",), to="1.1", deps={"node": dep("26.13.0", "26.13.1")}), applied(after="1.1", tail="ok"))
    res = H.pkg_upgrade({"machine": "rusty", "package": "yarn"}, Ctx(r))
    assert res["action"] == "upgraded" and r.ops[1]["expect"] == {"yarn": "1.1", "node": "26.13.1"}


def test_dormant_dev_harness_keeps_other_gates_for_node(monkeypatch):
    # only ownership is released. Red if: while dormant node crosses a major version without allow_major
    monkeypatch.setenv("GIDEON_DEV_HARNESS_DORMANT", "on")
    r = Rusty(plan(versions=("26.13.0",), to="27.0.0"))
    with pytest.raises(BeforeEffectError, match="crosses a major version"):
        H.pkg_upgrade({"machine": "rusty", "package": "node"}, Ctx(r))
    assert r.op_names() == ["plan"]


def test_drill_switch_does_not_release_node(monkeypatch):
    # the drill simulates while dev-harness is alive; here it would really upgrade. Red if: is_dormant lacks real=True
    monkeypatch.setenv("GIDEON_SIM_DEV_HARNESS_GONE", "1")
    assert H.dev_harness_owned("node") and H.dev_harness_owned("pm2")


def test_unreadable_swscan_config_keeps_dev_harness_owned(monkeypatch, tmp_path):
    # unreadable = treated as awake. Red if: releases on config read failure / raises another exception (not a refusal before acting)
    monkeypatch.setenv("GIDEON_DEV_HARNESS_DORMANT", "on")
    bad = tmp_path / "swscan.toml"
    bad.write_text("[devharness\n", encoding="utf-8")
    for path in (bad, tmp_path / "missing.toml"):
        monkeypatch.setattr(H, "SWSCAN", path)
        r = Rusty(plan())
        with pytest.raises(BeforeEffectError, match="dev-harness"):
            H.pkg_upgrade({"machine": "rusty", "package": "node"}, Ctx(r))
        assert r.ops == []


def test_dev_harness_waking_during_plan_stops_before_apply(monkeypatch):
    # plan includes brew update and takes minutes. Red if: dormancy checked only at entry, so apply runs although dev-harness woke meanwhile
    monkeypatch.setenv("GIDEON_DEV_HARNESS_DORMANT", "on")

    class Wakes(Rusty):
        def __call__(self, *a, **kw):
            monkeypatch.setenv("GIDEON_DEV_HARNESS_DORMANT", "off")
            return super().__call__(*a, **kw)

    r = Wakes(plan(versions=("26.13.0",), to="26.13.1"), applied(after="26.13.1"))
    with pytest.raises(BeforeEffectError, match="dev-harness"):
        H.pkg_upgrade({"machine": "rusty", "package": "node"}, Ctx(r))
    assert r.op_names() == ["plan"] and not H.held_file().exists()


def test_dev_harness_waking_during_plan_stops_dependency_upgrade(monkeypatch):
    # Red if: only target packages are rechecked before apply, so node is upgraded along although dev-harness woke meanwhile
    monkeypatch.setenv("GIDEON_DEV_HARNESS_DORMANT", "on")
    seen = []
    real = H._dep_problems

    def wake_after_dep_check(deps):
        out = real(deps)
        seen.append(out)
        monkeypatch.setenv("GIDEON_DEV_HARNESS_DORMANT", "off")
        return out

    monkeypatch.setattr(H, "_dep_problems", wake_after_dep_check)
    r = Rusty(plan(versions=("1.0",), to="1.1", deps={"node": dep("26.13.0", "26.13.1")}), applied(after="1.1"))
    with pytest.raises(BeforeEffectError, match="node is not upgraded here"):
        H.pkg_upgrade({"machine": "rusty", "package": "yarn"}, Ctx(r))
    assert seen == [[]] and r.op_names() == ["plan"]


def test_wrong_typed_swscan_field_keeps_dev_harness_owned(monkeypatch, tmp_path):
    # valid TOML, wrong types. Red if: AttributeError escapes (executor records unknown although nothing was done)
    bad = tmp_path / "swscan.toml"
    bad.write_text("handoff = true\n", encoding="utf-8")
    monkeypatch.setattr(H, "SWSCAN", bad)
    r = Rusty(plan())
    with pytest.raises(BeforeEffectError, match="dev-harness"):
        H.pkg_upgrade({"machine": "rusty", "package": "node"}, Ctx(r))
    assert r.ops == []


@pytest.mark.parametrize("switch,sent", [(False, True), (True, False)])
def test_marker_only_dormancy_asks_rusty_to_recheck(monkeypatch, tmp_path, switch, sent):
    # dormancy judged by marker only: pass the path to rusty to recheck; with the manual switch on the marker does not count. Red if: path not passed / passed with the switch on (rusty vetoes the manual switch)
    monkeypatch.delenv("GIDEON_DEV_HARNESS_DORMANT", raising=False)
    mark = tmp_path / "dormancy.json"
    mark.write_text('{"dormant": true}', encoding="utf-8")
    cfg = tmp_path / "swscan.toml"
    cfg.write_text(f"[devharness]\ndormant = {str(switch).lower()}\nmarker_files = [{json.dumps(str(mark))}]\n", encoding="utf-8")
    monkeypatch.setattr(H, "SWSCAN", cfg)
    r = Rusty(plan(versions=("26.13.0",), to="26.13.1"), applied(after="26.13.1", tail="ok"))
    H.pkg_upgrade({"machine": "rusty", "package": "node"}, Ctx(r))
    assert r.ops[1].get("dev_harness_markers") == ([str(mark)] if sent else None)
    r = Rusty(plan(), applied(), read())              # upgrades unrelated to node / pm2 carry none
    H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(r))
    assert "dev_harness_markers" not in r.ops[1]


def test_swscan_config_lost_during_plan_is_before_effect(monkeypatch, tmp_path):
    # Red if: a failed second config read surfaces as another exception (executor records unknown), or releases anyway
    monkeypatch.setenv("GIDEON_DEV_HARNESS_DORMANT", "on")

    class Loses(Rusty):
        def __call__(self, *a, **kw):
            monkeypatch.setattr(H, "SWSCAN", tmp_path / "gone.toml")
            return super().__call__(*a, **kw)

    r = Loses(plan(versions=("26.13.0",), to="26.13.1"))
    with pytest.raises(BeforeEffectError, match="can't tell"):
        H.pkg_upgrade({"machine": "rusty", "package": "node"}, Ctx(r))
    assert r.op_names() == ["plan"] and not H.held_file().exists()


def test_dev_harness_waking_during_plan_wins_over_manual_brew_advice(monkeypatch):
    # Red if: the source-build "ask Alex to run brew upgrade node" comes before the ownership recheck
    monkeypatch.setenv("GIDEON_DEV_HARNESS_DORMANT", "on")

    class Wakes(Rusty):
        def __call__(self, *a, **kw):
            monkeypatch.setenv("GIDEON_DEV_HARNESS_DORMANT", "off")
            return super().__call__(*a, **kw)

    r = Wakes({**plan(versions=("26.13.0",), to="26.13.1"), "source": ["node"]})
    with pytest.raises(BeforeEffectError, match="is not upgraded here"):
        H.pkg_upgrade({"machine": "rusty", "package": "node"}, Ctx(r))


@pytest.mark.parametrize("name,content,refused", [
    ("dormancy.json", '{"dormant": false}', True), ("dormancy.json", '{"dormant": "true"}', True),
    ("dormancy.json", "{broken", True), ("other.json", '{"dormant": true}', True),
    ("dormancy.json", '{"dormant": true}', False), ("dormancy.json", None, True),
])
def test_node_apply_requires_local_dormant_marker(tmp_path, monkeypatch, name, content, refused):
    # server's marker is stale while rusty already woke (or unreadable). Red if: brew starts without reading the local marker / releases when unreadable
    m = node()
    mark = tmp_path / name
    if content is not None:
        mark.write_text(content, encoding="utf-8")
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    called = []

    def popen(argv, **kw):
        called.append(argv)
        return FakeProc(kw["stdout"], "", 0)

    table = {"-axo": (0, "", ""), "outdated --json=v2": outdated(("gh", "2.102.0", "2.105.0")), "deps gh": (0, "", ""),
             "deps --installed gh": (0, "", ""), "list --": (0, "", "")}
    res = m.apply({"op": "apply", "pkg": "gh", "expect": {"gh": "2.105.0"}, "dev_harness_markers": [str(mark)]},
                  popen=popen, brew="/b", run=fake_sh(table, []))
    assert ("dev-harness" in res.get("changed", "")) is refused and bool(called) is not refused


def test_busy_dependency_blocks_upgrade():
    # Fails if: only the target is checked for in-use, and a busy dependency (tmux) is upgraded along
    busy = [{"pkgs": ["tmux"], "why": "tmux session open", "cmd": ["pgrep", "-lx", "tmux"], "rc": 0, "out": "777 tmux"}]
    r = Rusty(plan(versions=("1.0",), to="1.1", deps={"tmux": dep("3.6", "3.6a")}, busy=busy), applied(after="1.1"))
    with pytest.raises(BeforeEffectError, match="tmux: tmux session open"):
        H.pkg_upgrade({"machine": "rusty", "package": "foo"}, Ctx(r))
    assert "apply" not in r.op_names()


def test_other_brew_running_or_formula_changed_is_before_effect():
    # Fails if: it upgrades while swscan / a timed-out brew is still running; a formula change on fresh read before
    # apply (node did not run upgrade) is recorded as unknown or success
    r = Rusty(plan(running=["4100 01:02 ruby /opt/homebrew/Library/Homebrew/brew.rb upgrade tmux"]))
    with pytest.raises(BeforeEffectError, match="another brew is running"):
        H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(r))
    assert r.op_names() == ["plan"]
    r = Rusty(plan(), {"changed": "gh formula now 3.0.0 ≠ plan 2.105.0", "after": {"kind": "formula", "versions": ["2.102.0"]}})
    with pytest.raises(BeforeEffectError, match="changed between plan and apply"):
        H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(r))


def test_running_brew_checked_before_already_at_target():
    # A timed-out brew already wrote the version, wrap-up unfinished. Fails if: "already" is checked first -> succeeded
    r = Rusty(plan(versions=("2.105.0",), to="", running=["4242 09:00 ruby /opt/homebrew/Library/Homebrew/brew.rb upgrade gh"]))
    with pytest.raises(BeforeEffectError, match="another brew is running"):
        H.pkg_upgrade({"machine": "rusty", "package": "gh", "target": "2.105.0"}, Ctx(r))


def test_nonzero_rc_with_version_reached_is_unknown(tmp_path):
    # Version written, wrap-up step failed (brew link / postinstall). Fails if: succeeded based on read-back alone
    r = Rusty(plan(), applied(rc=1, after="2.105.0", tail="Error: The `brew link` step did not complete successfully"),
              read("2.105.0"))
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh", "target": "2.105.0"})
    assert out.status == "unknown" and "rc=1" in out.receipt.verify["next"] and "do not send him to a GUI terminal" in out.receipt.verify["next"]


def test_apply_payload_carries_busy_groups_for_recheck():
    # Fails if: apply lacks the in-use groups (colima / tmux started after plan go unchecked)
    r = Rusty(plan(), applied(), read())
    H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(r))
    assert r.ops[1]["busy"] == r.ops[0]["busy"] and any("tmux" in g["pkgs"] for g in r.ops[1]["busy"])


def test_timeout_reaching_version_is_still_unknown(tmp_path):
    # brew still wrapping up at timeout: the version alone does not count (post-processing may fail, it still holds
    # the lock). Fails if: succeeded once the read-back matches
    r = Rusty(plan(), applied(timed_out=True, running=["4242 08:00 ruby .../Homebrew/brew.rb upgrade gh"], after="2.105.0",
                               tail="==> Pouring"), read("2.105.0"))
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh", "target": "2.105.0"})
    assert out.status == "unknown" and "still running" in out.receipt.verify["next"]


def test_readback_jumped_major_is_unknown(tmp_path):
    # Planned 2.105.0, formula refreshed at apply time, installed 3.0.0. Fails if: an unapproved major read-back >= target counts as success
    r = Rusty(plan(), applied(after="3.0.0"), read("3.0.0"))
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh", "target": "2.105.0"})
    assert out.status == "unknown" and "crossed an unapproved major version" in out.receipt.verify["next"]


@pytest.mark.parametrize("tail,kind", [
    ("security: SecKeychainSearchCopyNext: User interaction is not allowed.", "keychain"),
    ("Error: errSecInteractionNotAllowed", "keychain"),
    ("==> Running installer for foo\nsudo: a terminal is required to read the password; either use the -S option", "sudo password"),
    ("Error: Permission denied @ apply2files - /Applications/Ghostty.app/Contents/Info.plist", "GUI authorization"),
    ("mv: rename /Applications/Ghostty.app to x: Operation not permitted", "GUI authorization"),
])
def test_needs_human_on_real_auth_errors(tail, kind):
    # Fails if: a real authorization error is not recognized (the session would wait or rerun)
    assert H.needs_human(tail).startswith(f"{H.HUMAN} ({kind})")


@pytest.mark.parametrize("tail", [
    "Error: gh: Failed to download resource \"gh\"\nDownload failed: Could not resolve host: ghcr.io",
    "Error: An exception occurred within a child process:\n  BuildError: Failed executing: make install",
    "⚠ brew over ssh on rusty (macOS 27) hangs → only the owner can run it in rusty's GUI terminal",   # an outdated task note is not an error
    "Warning: gh 2.105.0 already installed",
    "",
])
def test_no_human_for_ordinary_failures(tail):
    # Root cause of the original stall: asking a human without a real auth error. Fails if: ordinary failures /
    # outdated notes count as needing a human
    assert H.needs_human(tail) == ""


def test_failed_upgrade_without_auth_error_is_unknown_and_not_sent_to_gui(tmp_path):
    # Fails if: rc≠0 without the upgrade is reported as succeeded / failed (rerunnable) / sends the human to a GUI terminal
    r = Rusty(plan(), applied(rc=1, after="2.102.0", tail="Error: Failed to download resource"), read("2.102.0"))
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh", "target": "2.105.0"})
    assert out.status == "unknown"
    ev = out.receipt.verify
    assert ev["needs_human"] == "" and "do not send him to a GUI terminal" in ev["next"] and "do not rerun" in ev["next"]


def test_keychain_error_is_unknown_with_needs_human(tmp_path):
    # Fails if: a real keychain error does not yield "needs a human" in the receipt
    tail = "security: SecKeychainFindGenericPassword: User interaction is not allowed."
    r = Rusty(plan(), applied(rc=1, after="2.102.0", tail=tail), read("2.102.0"))
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh"})
    assert out.status == "unknown" and out.receipt.verify["next"].startswith(f"{H.HUMAN} (keychain)")


def test_timeout_hang_reports_needs_human(tmp_path):
    # The known hang: timeout + sandbox_operation.rb still alive. Fails if: the hang is not handed to a human /
    # counted as success / rerun before read-back
    running = ["4242 11:02 /opt/homebrew/Library/Homebrew/vendor/portable-ruby/current/bin/ruby sandbox_operation.rb extract"]
    r = Rusty(plan(), applied(timed_out=True, hang=True, running=running, after="2.102.0",
                               tail="==> Verifying checksum for 'gh--2.105.0.bottle.tar.gz'\n"), read("2.102.0"))
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh"})
    assert out.status == "unknown"
    res = out.receipt.result
    assert res["action"] == "timeout" and res["running"] == running and "hung" in res["needs_human"]
    assert "hung" in out.receipt.verify["next"]


def test_timeout_without_hang_is_not_human(tmp_path):
    # Just slow (still running, no sandbox hang sign). Fails if: treated as needing a human / the session is told to rerun
    r = Rusty(plan(), applied(timed_out=True, running=["4242 08:00 brew upgrade --formula gh"], after="2.102.0",
                               tail="==> Pouring"), read("2.102.0"))
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh"})
    assert out.status == "unknown" and out.receipt.verify["needs_human"] == ""
    assert "brew list --versions" in out.receipt.verify["next"]


def test_owner_only_and_bad_names_refused_before_any_remote_call(tmp_path):
    # Fails if: Sam / others can upgrade software; odd package names reach the remote
    r = Rusty(plan(), applied(), read())
    with pytest.raises(BeforeEffectError, match="only Alex"):
        H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(r, actor="sam"))
    with pytest.raises(BeforeEffectError, match="invalid package name"):
        H.pkg_upgrade({"machine": "rusty", "package": "gh; rm -rf /"}, Ctx(r))
    assert r.ops == []
    bad = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh;id"})
    assert bad.status == "needs_clarification" and r.ops == []
    missing = go(executor(tmp_path, r), {"machine": "rusty"}, rid="upg-2")
    assert missing.status == "needs_clarification" and "package" in missing.missing


def test_ssh_unreachable_is_before_effect():
    # Fails if: rusty unreachable is recorded as unknown (the session would think it may have upgraded)
    with pytest.raises(BeforeEffectError):
        H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(lambda *a, **k: (255, "", "ssh: connect to host rusty port 22: Connection refused")))


# ---------------- server:apt ----------------

#: `sudo -n -l` as actually read on server after the sudoers file was installed (alex is in the sudo group)
SUDO_LIST = ("Matching Defaults entries for alex on server:\n"
             "    env_reset, mail_badpass, secure_path=/usr/local/sbin\\:/usr/local/bin\\:/usr/sbin\\:/usr/bin\\:/sbin\\:/bin\\:/snap/bin, use_pty\n\n"
             "User alex may run the following commands on server:\n"
             "    (ALL : ALL) ALL\n"
             "    (root) NOPASSWD: /usr/bin/apt-get install --only-upgrade -y gh\n")


class Server:
    def __init__(self, before="2.102.0", cand="2.105.0", after="2.105.0", sudo=(0, "Setting up gh (2.105.0) ...", ""),
                 sim=None, listing=(0, SUDO_LIST, "")):
        self.before, self.cand, self.after, self.sudo, self.listing = before, cand, after, sudo, listing
        self.sim = sim or (0, "NOTE: This is only a simulation!\n"
                              f"Inst {{pkg}} [{before}] ({cand} cli.github.com [amd64])\nConf {{pkg}} ({cand} cli.github.com [amd64])\n", "")
        self.calls: list[list[str]] = []
        self.done = False

    def __call__(self, argv, input=None, timeout=60):
        self.calls.append(list(argv))
        if argv[0] == "dpkg-query":
            return 0, f"ii |{self.after if self.done else self.before}", ""
        if argv[:2] == ["apt-get", "-s"]:
            rc, out, err = self.sim
            return rc, out.replace("{pkg}", argv[-1]), err
        if argv[0] == "apt-cache":
            return 0, f"gh:\n  Installed: {self.before}\n  Candidate: {self.cand}\n", ""
        if argv[:2] == ["dpkg", "--compare-versions"]:
            return (0 if ver(argv[2]) >= ver(argv[4]) else 1), "", ""
        if argv == ["sudo", "-n", "-l"]:
            return self.listing
        if argv[0] == "sudo":
            self.done = self.sudo[0] == 0
            return self.sudo
        raise AssertionError(argv)

    def sudo_calls(self):
        """sudo calls that actually upgrade (excluding the `sudo -n -l` grant read-back)."""
        return [c for c in self.calls if c[0] == "sudo" and c != ["sudo", "-n", "-l"]]

    def any_sudo(self):
        return [c for c in self.calls if c[0] == "sudo"]


def test_apt_without_sudoers_needs_human_and_never_calls_sudo():
    # sudoers file missing (not set up / deleted / new machine). Fails if: sudo is called without a grant, even
    # `sudo -n -l` (with no NOPASSWD entry it asks for a password and leaves a failure in auth.log) / no exact command for Alex
    s = Server()
    with pytest.raises(BeforeEffectError) as e:
        H.pkg_upgrade({"machine": "server", "package": "gh"}, Ctx(s), exists=lambda p: False)
    assert str(e.value).startswith(f"{H.HUMAN} (server sudo)") and "sudo /usr/bin/apt-get install --only-upgrade -y gh" in str(e.value)
    assert s.any_sudo() == []


def test_apt_with_sudoers_runs_exact_whitelisted_argv(tmp_path, monkeypatch):
    # Fails if: sudo args differ from the sudoers entry (sudo would ask for a password) / the grant is not read back
    # first / success without read-back
    monkeypatch.setattr(H.os.path, "exists", lambda p: p == H.SUDOERS_FILE)
    s = Server()
    out = go(executor(tmp_path, s), {"machine": "server", "package": "gh", "target": "2.105.0"})
    assert out.status == "succeeded", out.as_dict()
    assert s.any_sudo() == [["sudo", "-n", "-l"], ["sudo", "-n", *H.apt_argv("gh")]]
    assert out.receipt.verify["installed"] == "2.105.0"


@pytest.mark.parametrize("listing,why", [
    # alex already has (ALL : ALL) ALL -- that alone = password required, not passwordless
    ((0, SUDO_LIST.replace("    (root) NOPASSWD: /usr/bin/apt-get install --only-upgrade -y gh\n", ""), ""), "no effective"),
    ((0, SUDO_LIST.replace("(root) NOPASSWD: ", "(root) "), ""), "no effective"),                    # entry lacks NOPASSWD
    ((0, SUDO_LIST.replace("(root) NOPASSWD:", "(root) PASSWD:"), ""), "no effective"),
    ((0, SUDO_LIST.replace("(root) NOPASSWD:", "(root) NOPASSWD: SETENV:"), ""), "no effective"),   # extra SETENV: wider grant
    ((0, SUDO_LIST.replace("(root) NOPASSWD:", "(www-data) NOPASSWD:"), ""), "no effective"),        # runas is not root
    ((0, SUDO_LIST.replace("-y gh\n", "-y ghx\n"), ""), "no effective"),                          # whitelist / package mismatch
    ((0, SUDO_LIST.replace("-y gh\n", "-y gh *\n"), ""), "no effective"),                         # not this exact entry
    ((1, "", "sudo: a password is required\n"), "unreadable"),                                 # file present but no NOPASSWD effective
    # later sudoers entries override earlier ones: a later matching entry (password / negation) = not passwordless
    ((0, SUDO_LIST + "    (ALL : ALL) ALL\n", ""), r"last entry matching.*\(ALL : ALL\) ALL"),
    ((0, SUDO_LIST + "    (root) /usr/bin/apt-get\n", ""), "last entry matching"),                              # path only = any args
    ((0, SUDO_LIST + "    (ALL) PASSWD: /usr/bin/apt-get install *\n", ""), "last entry matching"),            # wildcard args
    ((0, SUDO_LIST + "    (root) NOPASSWD: /usr/bin/true, !/usr/bin/apt-get\n", ""), "last entry matching"),       # negation
    ((0, SUDO_LIST + "    (www-data) NOPASSWD: /usr/bin/true, (root) PASSWD: /usr/bin/apt-get install *\n", ""),
     "last entry matching"),                                                                                 # runas changes mid-entry
    ((0, SUDO_LIST + "    (%admin) ALL\n", ""), "last entry matching"),                                         # runas is a group: may be root
    ((0, SUDO_LIST + "    (root, www-data) PASSWD: ALL\n", ""), r"last entry matching.*\(root, www-data\)"),      # comma inside the runas list
    ((0, SUDO_LIST.replace("(root) NOPASSWD: /usr/bin/apt-get", "(root) NOPASSWD: /usr/bin/true, PASSWD: /usr/bin/apt-get"), ""),
     "last entry matching"),                                                                                 # tag changes mid-entry
])
def test_apt_grant_readback_must_list_exact_nopasswd_entry(listing, why):
    # sudoers file present != entry matches (package added without reinstall, file edited). Fails if: sudo upgrades
    # without reading back `sudo -n -l` / (ALL : ALL) ALL, password-required, other-runas or non-verbatim entries count
    # as passwordless / "last match wins" is not applied
    s = Server(listing=listing)
    with pytest.raises(BeforeEffectError, match=why) as e:
        H.pkg_upgrade({"machine": "server", "package": "gh"}, Ctx(s), exists=lambda p: True)
    assert str(e.value).startswith(f"{H.HUMAN} (server sudo)") and "sudo /usr/bin/apt-get install --only-upgrade -y gh" in str(e.value)
    assert s.sudo_calls() == []


@pytest.mark.parametrize("line", [
    "    (root) NOPASSWD: /usr/bin/true, /usr/bin/apt-get install --only-upgrade -y gh\n",   # comma-separated in the same entry
    "\t(root) NOPASSWD: /usr/bin/apt-get install --only-upgrade -y gh\n",
    "    (root) NOPASSWD: /usr/bin/apt-get install --only-upgrade -y gh  \n",                 # trailing whitespace
    # later entries that cannot match this command do not matter (other command / runas a named other user / other args)
    "    (root) NOPASSWD: /usr/bin/apt-get install --only-upgrade -y gh\n    (root) /usr/bin/systemctl restart foo\n",
    "    (root) NOPASSWD: /usr/bin/apt-get install --only-upgrade -y gh\n    (www-data) ALL\n",
    "    (root) NOPASSWD: /usr/bin/apt-get install --only-upgrade -y gh\n    (root) /usr/bin/apt-get update\n",
    # an earlier command with a digest in the same entry: ours comes later and overrides it; the digest does not
    # affect how later commands' tags are read
    "    (root) NOPASSWD: sha256:aa /usr/bin/true, /usr/bin/apt-get install --only-upgrade -y gh\n",
])
def test_apt_grant_readback_accepts_listing_shapes(line):
    # Valid `sudo -l` shapes. Fails if: a real grant with commas / tab indent / trailing whitespace is seen as not
    # effective / unrelated later entries count as overriding (stalling on Alex again)
    lst = SUDO_LIST.replace("    (root) NOPASSWD: /usr/bin/apt-get install --only-upgrade -y gh\n", line)
    assert H._granted(Ctx(Server(listing=(0, lst, ""))), "gh") == ""


#: Fake canon_path (sudo resolves symlinks before comparing dirs): server is usrmerge, /bin → /usr/bin, /sbin → /usr/sbin
USRMERGE = {"/bin": "/usr/bin", "/sbin": "/usr/sbin"}


def fake_canon(p: str) -> str:
    p = p.rstrip("/") or "/"
    return USRMERGE.get(p, p)


@pytest.mark.parametrize("later", [
    # directory rules (ending in / = any command directly in it, args ignored): sudo compares symlink-resolved dirs
    "(root) PASSWD: /usr/bin/",
    "(root) PASSWD: /bin/",                                   # usrmerge: /bin is /usr/bin
    "(root) PASSWD: /usr/*/",                                 # wildcard dir: sudo globs before comparing; unexpanded = may match
    "(root) PASSWD: /usr/bin/ install",
    # regex (sudo 1.9.10+, command or args starting with ^): always may match
    "(root) PASSWD: ^/usr/bin/apt-.*$",
    "(root) PASSWD: ^/usr/bin/true$",
    "(root) PASSWD: /usr/bin/apt-get ^install .*$",
    "(root) PASSWD: ^/usr/bin/(apt-get|apt){1,2}$",           # commas in a regex are not escaped and split it in two
    # sudo compares basename, then resolved parent dir and inode: same-name command elsewhere (/bin/apt-get is it on usrmerge)
    "(root) PASSWD: /bin/apt-get",
    "(root) PASSWD: /usr/*/apt-get install *",
    "(root) PASSWD: /usr/bin/apt-[a-z]* install *",
    # digests / options before the command (CWD= CHROOT= TIMEOUT= ...) come before tags
    "(root) PASSWD: sha256:0f1e2d3c4b5a6978" "8796a5b4c3d2e1f0" "0f1e2d3c4b5a6978" "8796a5b4c3d2e1f0 /usr/bin/apt-get",
    "(root) sha224:aa, sha256:bb /usr/bin/apt-get",
    "(root) CWD=* PASSWD: /usr/bin/apt-get",
    "(root) TIMEOUT=60 NOTAFTER=20991231000000Z /usr/bin/apt-get install *",
    # C fnmatch supports escapes and [^...] negation, Python's does not: when unsure, may match
    "(root) PASSWD: /usr/bin/apt-get install --only-upgrade -y g\\h",
    "(root) PASSWD: /usr/bin/apt-get install --only-upgrade -y [^x]h",
    # chunk with a backslash: `\\,` may be an escaped comma or a trailing backslash + split (the next chunk could be apt-get); treat as odd
    "(root) PASSWD: /usr/bin/echo a\\, /usr/bin/apt-get",
    "(root) PASSWD: sudoedit /etc/a\\\\, /usr/bin/apt-get",       # after an even number of backslashes it is a real split; pseudo-commands check backslashes first too
    # a closing paren inside brackets: protecting commas by brackets would merge two chunks and hide the later apt-get
    "(root) NOPASSWD: /usr/bin/true, PASSWD: /usr/bin/apt-get install [)]*",
    # sudo prints CWD / CHROOT values with spaces raw: the tail looks like a command, a bare `:` reveals misparsing
    "(root) CWD=/srv/a /b PASSWD: /usr/bin/apt-get",
    # variable-length options (CWD / CHROOT ...) are printed raw; with spaces the command start is unclear: chunk may match
    "(root) CWD=/srv/a /b /usr/bin/apt-get",
    "(root) CWD=* PASSWD: /usr/bin/true",
    # a bare `TAG:` mid-command (sudo always escapes `:` in non-regex commands) = misparsed (e.g. a future sudo format): may match
    "(root) TIMEOUT=60 /usr/bin/true PASSWD: /usr/bin/apt-get",
    # after a misparsed fragment, runas is untrusted too (real sudo -l never prints a comma runas mid-line, but a
    # fragment must not pass as www-data)
    "(www-data) NOPASSWD: /usr/bin/true, (root, www-data) PASSWD: /usr/bin/apt-get",
    # unrecognized shape: over-count
    "(root) PASSWD: something-sudo-prints-later /usr/bin/apt-get",
])
def test_apt_grant_later_rule_shapes_override(monkeypatch, later):
    # Later sudoers entries override earlier ones: any of these later shapes that sudo would match against apt-get
    # (password / changed options) = not passwordless; with cached credentials `sudo -n` would still run, bypassing the
    # later rule. Fails if: dir / regex / alias path / digest / option / escape / unrecognized shapes count as not overriding
    monkeypatch.setattr(H, "_canon", fake_canon, raising=False)
    s = Server(listing=(0, SUDO_LIST + f"    {later}\n", ""))
    with pytest.raises(BeforeEffectError, match="last entry matching") as e:
        H.pkg_upgrade({"machine": "server", "package": "gh"}, Ctx(s), exists=lambda p: True)
    assert str(e.value).startswith(f"{H.HUMAN} (server sudo)")
    assert s.sudo_calls() == []


@pytest.mark.parametrize("entry", [
    # options / tags are printed only when they change and later commands inherit them: ours inheriting PASSWD / CWD
    # is not the approved grant
    "(root) NOPASSWD: /usr/bin/apt-get install --only-upgrade -y gh, CWD=/ PASSWD: /usr/bin/true, "
    "/usr/bin/apt-get install --only-upgrade -y gh",
    "(root) NOPASSWD: /usr/bin/true, CWD=/ /usr/bin/apt-get install --only-upgrade -y gh",
    "(root) NOPASSWD: sha256:aa /usr/bin/apt-get install --only-upgrade -y gh",      # with a digest: different grant
    # after an unrecognized chunk, inherited options / tags are untrusted
    "(root) NOPASSWD: /usr/bin/true, weird thing, /usr/bin/apt-get install --only-upgrade -y gh",
    # regexes print raw and their comma fragments may look exactly like ours: nothing after a regex on that line is trusted
    "(root) NOPASSWD: /usr/bin/echo ^a{1, /usr/bin/apt-get install --only-upgrade -y gh",
    "(root) NOPASSWD: ^/usr/bin/apt-.*$, /usr/bin/apt-get install --only-upgrade -y gh",
    # when `\,` is an escaped comma, the next chunk is really an argument of the previous one (pseudo-commands too): not a grant
    "(root) NOPASSWD: sudoedit /etc/a\\, /usr/bin/apt-get install --only-upgrade -y gh",
    "(root) NOPASSWD: /usr/bin/echo a\\, /usr/bin/apt-get install --only-upgrade -y gh",
])
def test_apt_grant_inherited_options_are_not_the_exact_grant(entry):
    # Fails if: options / digests before the command are not parsed, so ours inheriting PASSWD counts as passwordless;
    # entries after an unrecognized chunk are still trusted
    lst = SUDO_LIST.replace("    (root) NOPASSWD: /usr/bin/apt-get install --only-upgrade -y gh\n", f"    {entry}\n")
    assert H._granted(Ctx(Server(listing=(0, lst, ""))), "gh").startswith("no effective")


@pytest.mark.parametrize("later", [
    "(root) PASSWD: /usr/sbin/",                              # another dir (not /usr/bin even after resolving)
    "(root) /sbin/",
    "(root) PASSWD: /opt/tools/bin/",
    "(root) PASSWD: sudoedit /etc/hosts",                     # pseudo-commands sudoedit / list are not apt-get
    "(root) list",
    "(root) PASSWD: sha256:aa /usr/bin/true",                 # digest / options followed by another command
    "(root) TIMEOUT=60 NOTBEFORE=20260101000000Z PASSWD: /usr/bin/true",   # fixed-length options do not affect parsing
    "(root) /usr/",                                           # ancestor dirs do not count: sudo only matches commands directly inside
    "(root) PASSWD: /",
    "(root) sha224:aa, sha256:bb /usr/bin/true",
    "(root) PASSWD: /usr/bin/apt-get update",
    "(root) PASSWD: /usr/bin/apt-get \"\"",                   # "" = no args allowed
])
def test_apt_grant_unrelated_later_rules_keep_grant(monkeypatch, later):
    # Fails if: later other dirs / pseudo-commands / other commands with digests or options count as overriding (stalling on Alex)
    monkeypatch.setattr(H, "_canon", fake_canon, raising=False)
    assert H._granted(Ctx(Server(listing=(0, SUDO_LIST + f"    {later}\n", ""))), "gh") == ""


def test_apt_dpkg_triggers_listed_not_unplanned(tmp_path, monkeypatch):
    # dpkg triggers (man-db etc.) are not listed by `apt-get -s` and are part of this command. Fails if: the receipt
    # omits triggers (nobody knows what ran as root) / triggers count as unplanned packages -> unknown (every gh upgrade
    # triggers man-db, so it would never close)
    monkeypatch.setattr(H.os.path, "exists", lambda p: True)
    s = Server(sudo=(0, "Unpacking gh (2.105.0) over (2.102.0) ...\nSetting up gh (2.105.0) ...\n"
                        "Processing triggers for man-db (2.12.0-4build2) ...\n", ""))
    out = go(executor(tmp_path, s), {"machine": "server", "package": "gh"})
    assert out.status == "succeeded", out.as_dict()
    assert out.receipt.result["triggers"] == ["man-db"] and out.receipt.result["extra"] == []


def test_apt_touching_other_packages_is_unknown(tmp_path, monkeypatch):
    # Package lists refreshed after simulation, the real run upgraded another package. Fails if: succeeded by reading
    # only the target, the unplanned side effect goes unnoticed
    monkeypatch.setattr(H.os.path, "exists", lambda p: True)
    s = Server(sudo=(0, "Unpacking gh (2.105.0) over (2.102.0) ...\nUnpacking libfoo1:amd64 (1.1) over (1.0) ...\n"
                        "Setting up libfoo1:amd64 (1.1) ...\nSetting up gh (2.105.0) ...\n", ""))
    out = go(executor(tmp_path, s), {"machine": "server", "package": "gh"})
    assert out.status == "unknown" and out.receipt.result["extra"] == ["libfoo1"]
    assert "libfoo1" in out.receipt.verify["next"]


def test_apt_readback_short_is_unknown(tmp_path, monkeypatch):
    # Fails if: apt rc=0 with read-back short counts as succeeded
    monkeypatch.setattr(H.os.path, "exists", lambda p: True)
    s = Server(after="2.102.0")
    assert go(executor(tmp_path, s), {"machine": "server", "package": "gh"}).status == "unknown"


@pytest.mark.parametrize("sudo,match", [
    ((1, "", "sudo: a password is required\n"), H.HUMAN),
    ((100, "", "E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 912 (unattended-upgr)"), "dpkg lock"),
])
def test_apt_refusals_before_effect(sudo, match):
    # sudo refused on the spot / dpkg lock unavailable = apt installed nothing. Fails if: recorded as unknown (no retry) or success
    with pytest.raises(BeforeEffectError, match=match):
        H.pkg_upgrade({"machine": "server", "package": "gh"}, Ctx(Server(sudo=sudo)), exists=lambda p: True)


def test_apt_lock_error_after_touching_packages_goes_to_readback(tmp_path, monkeypatch):
    # A maintainer script midway can also print the lock text. Fails if: already Unpacking yet recorded failed
    # (rerunnable with a new request_id)
    monkeypatch.setattr(H.os.path, "exists", lambda p: True)
    s = Server(sudo=(100, "Unpacking gh (2.105.0) over (2.102.0) ...\n", "E: Could not get lock /var/lib/dpkg/lock"))
    s.done = False
    out = go(executor(tmp_path, s), {"machine": "server", "package": "gh"})
    assert out.status == "unknown" and out.receipt.result["rc"] == 100


def test_apt_not_whitelisted_or_not_ready():
    # Fails if: sudo for a non-whitelisted package / upgrade before the candidate reaches target / crosses a major /
    # acts when already at target
    s = Server()
    with pytest.raises(BeforeEffectError, match="whitelist"):
        H.pkg_upgrade({"machine": "server", "package": "tailscale"}, Ctx(s), exists=lambda p: True)
    with pytest.raises(BeforeEffectError, match="not yet at target"):
        H.pkg_upgrade({"machine": "server", "package": "gh", "target": "2.106.0"}, Ctx(Server()), exists=lambda p: True)
    with pytest.raises(BeforeEffectError, match="crosses a major version"):
        H.pkg_upgrade({"machine": "server", "package": "gh"}, Ctx(Server(before="2.45.0-1ubuntu0.3", cand="3.0.0")),
                      exists=lambda p: True)
    done = Server(before="2.105.0", cand="2.105.0")
    assert H.pkg_upgrade({"machine": "server", "package": "gh", "target": "2.105.0"}, Ctx(done),
                         exists=lambda p: True)["action"] == "already"
    assert s.sudo_calls() == [] and done.sudo_calls() == []


@pytest.mark.parametrize("sim,match", [
    ((0, "Inst gh [2.102.0] (2.105.0 cli.github.com [amd64])\nInst libfoo1 [1.0] (1.1 noble [amd64])\n", ""), "would also touch Inst libfoo1"),
    ((0, "Inst gh [2.102.0] (2.105.0 x)\nRemv oldthing [0.9]\n", ""), "would also touch Remv oldthing"),
    # another package pending configuration: apt runs its maintainer scripts as root along
    ((0, "Inst gh [2.102.0] (2.105.0 x)\nConf halfdone (1.0 noble [amd64])\nConf gh (2.105.0 x)\n", ""), "would also touch Conf halfdone"),
    ((0, "Inst gh [2.102.0] (2.106.0 cli.github.com [amd64])\n", ""), "does not match candidate 2.105.0"),
    ((100, "", "E: Unable to locate package"), "simulation failed"),
])
def test_apt_simulation_guards_before_sudo(sim, match):
    # apt-get -s first shows which packages would be touched. Fails if: sudo runs although other packages would be
    # upgraded / removed; upgrades although the simulated version differs from the candidate
    s = Server(sim=sim)
    with pytest.raises(BeforeEffectError, match=match):
        H.pkg_upgrade({"machine": "server", "package": "gh"}, Ctx(s), exists=lambda p: True)
    assert s.sudo_calls() == []


def test_deb_major_strips_epoch():
    # Fails if: the epoch (1:) is taken as the major -> minor upgrades blocked / majors missed
    assert H.deb_major("1:2.3.4-1") == 2 and H.deb_major("2.45.0-1ubuntu0.3") == 2 and H.deb_major("") is None


def test_sudoers_text_matches_design_doc_and_argv():
    # The sudoers content exists only in code; the design doc quotes it verbatim. Fails if: apt_argv / whitelist
    # changes without the doc (Alex would install a mismatching entry)
    doc = (ROOT / "docs" / "design" / "host-upgrade-apt.md").read_text(encoding="utf-8")
    assert H.sudoers_text() in doc
    rules = [ln for ln in H.sudoers_text().splitlines() if not ln.startswith("#")]
    assert rules == [f"alex ALL=(root) NOPASSWD: {' '.join(H.apt_argv(p))}" for p in H.APT_PACKAGES]
    assert H.sudoers_text().isascii()
    # Read-back command: the line Alex copies must grep the entry in the full listing. Fails if: the doc goes back to
    # `sudo -n -l <command>` (alex has (ALL : ALL) ALL, so anything prints and passwordless cannot be judged) / the
    # grep text differs from the code's grant_line
    for p in H.APT_PACKAGES:
        assert f"sudo -n -l | grep -F '{H.grant_line(p)}'" in doc
    assert not re.search(r"sudo -n -l /usr/bin/", doc)


# ---------------- unknown-result hold ----------------

def held() -> dict:
    f = H.held_file()
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}


UNKNOWN_SHAPES = {
    # timeout (brew still running, version written)
    "timeout": (applied(timed_out=True, running=["4242 08:00 ruby .../Homebrew/brew.rb upgrade gh"], after="2.105.0",
                        tail="==> Pouring"), "2.105.0"),
    # read-back short (rc≠0, not upgraded)
    "short": (applied(rc=1, after="2.102.0", tail="Error: Failed to download resource"), "2.102.0"),
    # version reached but rc≠0 (wrap-up failed)
    "rc": (applied(rc=1, after="2.105.0", tail="Error: The `brew link` step did not complete successfully"), "2.105.0"),
    # read-back crossed an unapproved major
    "major": (applied(after="3.0.0"), "3.0.0"),
}


@pytest.mark.parametrize("shape", sorted(UNKNOWN_SHAPES))
def test_unknown_holds_machine_package_and_new_request_id_is_refused(tmp_path, shape):
    # After unknown, a hold is persisted per host + package with baseline = the read-back; a new request_id -> failed
    # pointing to a manual check, without even running plan (brew update). Fails if: only the `next` text says "do not
    # rerun" / a new request_id runs plan + apply again / the baseline is not the read-back version
    res, back = UNKNOWN_SHAPES[shape]
    r = Rusty(plan(), res, read(back))
    ex = executor(tmp_path, r)
    first = go(ex, {"machine": "rusty", "package": "gh", "target": "2.105.0"})
    assert first.status == "unknown", first.as_dict()
    assert held()["rusty|gh"]["baseline"] == back and held()["rusty|gh"]["request_id"] == "upg-1"
    assert "held by host + package" in first.receipt.verify["next"]
    again = go(ex, {"machine": "rusty", "package": "gh", "target": "2.105.0"}, rid="upg-2")
    assert again.status == "failed"
    assert again.message.startswith(f"{H.HUMAN} (last result unknown)") and "upg-1" in again.message
    assert "not even with a new request_id" in again.message
    assert r.op_names() == ["plan", "apply", "read", "read"]          # second call only reads back, no plan / apply


def test_apt_extra_unknown_holds_and_refuses_before_sudo(tmp_path, monkeypatch):
    # apt also touched another package = unknown. Fails if: a new request_id reaches sudo apt-get again (repeating
    # before anyone checked the extra package)
    monkeypatch.setattr(H.os.path, "exists", lambda p: True)
    s = Server(sudo=(0, "Unpacking gh (2.105.0) over (2.102.0) ...\nUnpacking libfoo1:amd64 (1.1) over (1.0) ...\n", ""))
    ex = executor(tmp_path, s)
    assert go(ex, {"machine": "server", "package": "gh"}).status == "unknown"
    assert held()["server|gh"]["baseline"] == "2.105.0"
    n = len(s.calls)
    again = go(ex, {"machine": "server", "package": "gh"}, rid="upg-2")
    assert again.status == "failed" and again.message.startswith(f"{H.HUMAN} (last result unknown)")
    assert [c[0] for c in s.calls[n:]] == ["dpkg-query"] and len(s.sudo_calls()) == 1
    # The unplanned libfoo1 is held too. Fails if: only the target is held, and asking for libfoo1 alone reports that
    # unchecked change as already done
    assert held()["server|libfoo1"]["via"] == "gh"
    extra = go(ex, {"machine": "server", "package": "libfoo1", "target": "1.1"}, rid="upg-3")
    assert extra.status == "failed" and extra.message.startswith(f"{H.HUMAN} (last result unknown)")


def test_hold_released_only_when_version_changes(tmp_path):
    # Released only after a human handled it (version changed). Fails if: released with the version unchanged / still
    # blocked after it changed (stalling after a manual upgrade) / the record is not cleared on release
    r = Rusty(plan(), applied(rc=1, after="2.102.0", tail="Error: x"), read("2.102.0"))
    ex = executor(tmp_path, r)
    assert go(ex, {"machine": "rusty", "package": "gh"}).status == "unknown"
    assert go(ex, {"machine": "rusty", "package": "gh"}, rid="upg-2").status == "failed"
    r.replies.update(plan=plan(versions=("2.105.0",), to=""), read=read("2.105.0"))       # Alex upgraded manually on rusty
    out = go(ex, {"machine": "rusty", "package": "gh", "target": "2.105.0"}, rid="upg-3")
    assert out.status == "succeeded" and out.receipt.result["action"] == "already"
    assert "rusty|gh" not in held()


def test_hold_without_readback_takes_next_read_as_baseline(tmp_path):
    # verify's read-back raises (ssh dropped) -> empty baseline. Fails if: next time the change caused by that
    # upgrade counts as human-handled and is released
    r = Rusty(plan(), applied(), {"error": "ssh dropped"})
    ex = executor(tmp_path, r)
    assert go(ex, {"machine": "rusty", "package": "gh"}).status == "unknown"
    assert held()["rusty|gh"]["baseline"] == ""
    r.replies["read"] = read("2.105.0")                    # that run actually upgraded
    assert go(ex, {"machine": "rusty", "package": "gh"}, rid="upg-2").status == "failed"
    assert held()["rusty|gh"]["baseline"] == "2.105.0"
    assert go(ex, {"machine": "rusty", "package": "gh"}, rid="upg-3").status == "failed"
    r.replies.update(plan=plan(versions=("2.106.0",), to=""), read=read("2.106.0"))       # a human handled it
    assert go(ex, {"machine": "rusty", "package": "gh"}, rid="upg-4").status == "succeeded"


def test_hold_armed_before_effect_survives_crash_after_effect(tmp_path):
    # The handler raises after acting (node script error / process killed, verify never ran). Fails if: holds are
    # only written in verify, so this unknown is not held
    r = Rusty(plan(), {"error": "brew exploded"}, read("2.102.0"))
    ex = executor(tmp_path, r)
    assert go(ex, {"machine": "rusty", "package": "gh"}).status == "unknown"
    assert go(ex, {"machine": "rusty", "package": "gh"}, rid="upg-2").status == "failed"
    assert r.op_names() == ["plan", "apply", "read"]


def test_apt_hold_armed_before_sudo_survives_crash(tmp_path, monkeypatch):
    # The process dies midway through sudo apt-get (ctx.run raises, verify never ran). Fails if: the apt side does not
    # persist a hold before acting, so a new request_id calls sudo again
    monkeypatch.setattr(H.os.path, "exists", lambda p: True)
    s = Server()

    def crash(argv, input=None, timeout=60):
        if argv[0] == "sudo" and argv != ["sudo", "-n", "-l"]:
            s.calls.append(list(argv))
            raise RuntimeError("killed mid-upgrade")
        return s(argv, input=input, timeout=timeout)
    ex = executor(tmp_path, crash)
    assert go(ex, {"machine": "server", "package": "gh"}).status == "unknown"
    again = go(ex, {"machine": "server", "package": "gh"}, rid="upg-2")
    assert again.status == "failed" and again.message.startswith(f"{H.HUMAN} (last result unknown)")
    assert len(s.sudo_calls()) == 1 and held()["server|gh"]["baseline"] == "2.102.0"


def test_inflight_upgrade_finishing_to_target_does_not_release_hold(tmp_path):
    # At timeout brew keeps running in the background and the read-back is still old; later it finishes and the
    # version becomes `to` (wrap-up may have failed). Fails if: that change counts as human-handled -> released ->
    # already -> succeeded, reporting a half-done upgrade as done
    r = Rusty(plan(), applied(timed_out=True, running=["4242 08:00 ruby .../brew.rb upgrade gh"], after="2.102.0",
                               tail="==> Pouring"), read("2.102.0"))
    ex = executor(tmp_path, r)
    assert go(ex, {"machine": "rusty", "package": "gh", "target": "2.105.0"}).status == "unknown"
    assert held()["rusty|gh"]["baseline"] == "2.102.0" and held()["rusty|gh"]["inflight"] == "y"
    r.replies.update(plan=plan(versions=("2.105.0",), to=""), read=read("2.105.0"))       # the background brew finished
    again = go(ex, {"machine": "rusty", "package": "gh", "target": "2.105.0"}, rid="upg-2")
    assert again.status == "failed" and "not counted as human-handled" in again.message
    assert held()["rusty|gh"]["baseline"] == "2.105.0" and held()["rusty|gh"]["inflight"] == ""
    r.replies.update(plan=plan(versions=("2.106.0",), to=""), read=read("2.106.0"))       # a human handled it
    assert go(ex, {"machine": "rusty", "package": "gh"}, rid="upg-3").status == "succeeded"


def test_crash_after_effect_keeps_target_version_held(tmp_path):
    # The handler raises after acting (verify never ran): brew may still run in the background. Fails if: the old
    # version becomes the baseline so brew finishing at `to` counts as human-handled / only the target was held before
    # acting, not the ride-along dependencies
    r = Rusty(plan(deps={"pcre2": dep("10.44", "10.45")}), {"error": "ssh dropped mid-apply"}, read("2.102.0"))
    ex = executor(tmp_path, r)
    assert go(ex, {"machine": "rusty", "package": "gh"}).status == "unknown"
    assert held()["rusty|pcre2"] | {"at": ""} == {"baseline": "", "to": "10.45", "request_id": "upg-1", "at": "", "via": "gh",
                                                 "inflight": "y"}
    assert go(ex, {"machine": "rusty", "package": "gh"}, rid="upg-2").status == "failed"      # baseline 2.102.0
    r.replies["read"] = read("2.105.0")                    # background brew finished: attributed to it, new baseline
    assert go(ex, {"machine": "rusty", "package": "gh"}, rid="upg-3").status == "failed"
    assert go(ex, {"machine": "rusty", "package": "gh"}, rid="upg-4").status == "failed"
    r.replies.update(plan=plan(versions=("2.106.0",), to=""), read=read("2.106.0"))       # a human handled it
    assert go(ex, {"machine": "rusty", "package": "gh"}, rid="upg-5").status == "succeeded"


def test_apt_timeout_then_refreshed_candidate_does_not_release(tmp_path, monkeypatch):
    # run_cmd timeout (124) kills sudo while apt keeps running and installs a candidate refreshed after the simulation
    # (neither baseline nor `to`). Fails if: that change counts as human-handled -> released -> already -> succeeded
    monkeypatch.setattr(H.os.path, "exists", lambda p: True)
    s = Server(sudo=(124, "", "timed out after 420s"))
    ex = executor(tmp_path, s)
    assert go(ex, {"machine": "server", "package": "gh"}).status == "unknown"
    assert held()["server|gh"]["inflight"] == "y" and held()["server|gh"]["baseline"] == "2.102.0"
    s.done, s.after = True, "2.106.0"
    out = go(ex, {"machine": "server", "package": "gh"}, rid="upg-2")
    assert out.status == "failed" and "not counted as human-handled" in out.message
    assert go(ex, {"machine": "server", "package": "gh"}, rid="upg-3").status == "failed"
    s.after = "2.107.0"                                    # a human handled it
    assert go(ex, {"machine": "server", "package": "gh"}, rid="upg-4").status == "succeeded"
    assert len(s.sudo_calls()) == 1


def test_ride_along_dependencies_are_held_too(tmp_path):
    # brew upgrade ffmpeg also upgrades dav1d, result unknown. Fails if: only the target is held -- another package's
    # upgrade pulls dav1d along again / dav1d alone upgrades directly / dependency holds are not cleared on success
    r = Rusty(plan(versions=("8.1.2",), to="8.1.3", deps={"dav1d": dep("1.5.1", "1.5.2")}),
              applied(rc=1, after="8.1.2", tail="Error: x"), read("8.1.2"))
    ex = executor(tmp_path, r)
    assert go(ex, {"machine": "rusty", "package": "ffmpeg"}).status == "unknown"
    assert held()["rusty|dav1d"]["via"] == "ffmpeg"
    other = Rusty(plan(versions=("7.0",), to="7.1", deps={"dav1d": dep("1.5.1", "1.5.2")}), applied(after="7.1"), read("7.1"))
    out = go(executor(tmp_path, other), {"machine": "rusty", "package": "libplacebo"}, rid="upg-2")
    assert out.status == "failed" and out.message.startswith(f"{H.HUMAN} (last result unknown)") and "dav1d" in out.message
    assert other.op_names() == ["plan"]
    dav = Rusty(plan(versions=("1.5.2",), to=""), None, read("1.5.2"))   # that run actually upgraded dav1d
    out = go(executor(tmp_path, dav), {"machine": "rusty", "package": "dav1d"}, rid="upg-3")
    assert out.status == "failed" and "as a dependency of ffmpeg" in out.message and dav.op_names() == ["read"]
    ok = Rusty(plan(versions=("1.0",), to="1.1", deps={"x265": dep("4.0", "4.1")}), applied(after="1.1"), read("1.1"))
    assert go(executor(tmp_path, ok), {"machine": "rusty", "package": "svt"}, rid="upg-4").status == "succeeded"
    assert "rusty|x265" not in held() and "rusty|svt" not in held()


def test_apt_timeout_with_verify_crash_stays_inflight(tmp_path, monkeypatch):
    # After a 124 timeout verify's read-back also raises (verify cannot record inflight). Fails if: the handler clears
    # inflight regardless of 124 -> the refreshed candidate installed by background apt counts as human-handled
    monkeypatch.setattr(H.os.path, "exists", lambda p: True)
    s = Server(sudo=(124, "", "timed out after 420s"))
    boom = {"on": False}

    def run(argv, input=None, timeout=60):
        if argv[0] == "sudo" and argv != ["sudo", "-n", "-l"]:
            boom["on"] = True
        elif argv[0] == "dpkg-query" and boom["on"]:
            boom["on"] = False
            raise RuntimeError("readback crashed")
        return s(argv, input=input, timeout=timeout)
    ex = executor(tmp_path, run)
    assert go(ex, {"machine": "server", "package": "gh"}).status == "unknown"
    assert go(ex, {"machine": "server", "package": "gh"}, rid="upg-2").status == "failed"      # baseline 2.102.0
    s.done, s.after = True, "2.106.0"
    assert go(ex, {"machine": "server", "package": "gh"}, rid="upg-3").status == "failed"
    assert held()["server|gh"]["baseline"] == "2.106.0"


def test_new_dependencies_are_held_too(tmp_path):
    # brew upgrade gh would newly install libnew, result unknown (maybe half-installed). Fails if: new_deps are not
    # held / checked, so another package's upgrade installs libnew again
    p = plan()
    p["new_deps"] = ["libnew"]
    r = Rusty(p, applied(rc=1, after="2.102.0", tail="Error: x"), read("2.102.0"))
    assert go(executor(tmp_path, r), {"machine": "rusty", "package": "gh"}).status == "unknown"
    assert held()["rusty|libnew"]["via"] == "gh"
    q = plan(versions=("1.0",), to="1.1")
    q["new_deps"] = ["libnew"]
    other = Rusty(q, applied(after="1.1"), read("1.1"))
    out = go(executor(tmp_path, other), {"machine": "rusty", "package": "glab"}, rid="upg-2")
    assert out.status == "failed" and "libnew" in out.message and other.op_names() == ["plan"]


def test_release_held_is_alex_escape_hatch_and_takes_the_lock(tmp_path):
    # Alex checked and wants to upgrade again with the version unchanged: release_held removes that entry under the
    # same lock as the code's read-modify-write. Fails if: it cannot remove / does not lock (racing the pre-apply write
    # and erasing a fresh hold)
    import fcntl
    import threading
    r = Rusty(plan(), applied(rc=1, after="2.102.0", tail="Error: x"), read("2.102.0"))
    assert go(executor(tmp_path, r), {"machine": "rusty", "package": "gh"}).status == "unknown"
    done = threading.Event()
    with open(H.held_file().parent / "held.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        t = threading.Thread(target=lambda: (H.release_held("rusty", "gh"), done.set()))
        t.start()
        assert not done.wait(0.3)                          # lock held: waits
    t.join(5)
    assert done.is_set() and held() == {}
    assert H.release_held("rusty", "gh") is None


def test_apt_sudo_text_after_apt_started_is_not_before_effect(tmp_path, monkeypatch):
    # stderr has sudo's password text, but apt already started (stdout has output; a maintainer script's sudo failed).
    # Fails if: treated as sudo refusing on the spot -> failed + hold removed, so a half-done upgrade reruns with a new request_id
    monkeypatch.setattr(H.os.path, "exists", lambda p: True)
    s = Server(sudo=(1, "Reading package lists...\nUnpacking gh (2.105.0) over (2.102.0) ...\n", "sudo: a password is required\n"))
    s.done = False
    ex = executor(tmp_path, s)
    assert go(ex, {"machine": "server", "package": "gh"}).status == "unknown"
    assert "server|gh" in held()
    assert go(ex, {"machine": "server", "package": "gh"}, rid="upg-2").status == "failed" and len(s.sudo_calls()) == 1


@pytest.mark.parametrize("entry", [{"baseline": 2}, {"baseline": "2.102.0", "to": None}, "2.102.0"])
def test_hold_record_with_wrong_types_fails_closed(entry):
    # Fails if: a numeric baseline / null `to` / non-dict entry is still read, compares unequal to the version string,
    # and passes as human-handled
    f = H.held_file()
    f.parent.mkdir(parents=True)
    f.write_text(json.dumps({"rusty|gh": entry}), encoding="utf-8")
    r = Rusty(plan(), applied(), read("2.105.0"))
    with pytest.raises(BeforeEffectError, match="hold record unreadable"):
        H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(r))
    assert r.ops == []


def test_release_write_failure_is_before_effect(tmp_path):
    # Version changed and should release, but the record is not writable (disk full / permissions). Fails if: the
    # exception escapes and the executor records unknown (nothing was done) / it upgrades anyway
    f = H.held_file()
    f.parent.mkdir(parents=True)
    f.write_text(json.dumps({"rusty|gh": {"baseline": "2.102.0", "request_id": "upg-1", "at": "x"}}), encoding="utf-8")
    f.parent.chmod(0o500)
    try:
        r = Rusty(plan(), applied(), read("2.105.0"))
        out = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh"}, rid="upg-2")
        assert out.status == "failed" and "hold for gh not updated" in out.message and r.op_names() == ["read"]
    finally:
        f.parent.chmod(0o700)


def test_hold_is_per_machine_and_package(tmp_path, monkeypatch):
    # Fails if: a hold on rusty gh also blocks other rusty packages / server's gh (or holds are not per package)
    r = Rusty(plan(), applied(rc=1, after="2.102.0", tail="Error: x"), read("2.102.0"))
    assert go(executor(tmp_path, r), {"machine": "rusty", "package": "gh"}).status == "unknown"
    r2 = Rusty(plan(versions=("1.0",), to="1.1"), applied(after="1.1"), read("1.1"))
    assert go(executor(tmp_path, r2), {"machine": "rusty", "package": "jq"}, rid="upg-2").status == "succeeded"
    monkeypatch.setattr(H.os.path, "exists", lambda p: True)
    assert go(executor(tmp_path, Server()), {"machine": "server", "package": "gh"}, rid="upg-3").status == "succeeded"
    assert set(held()) == {"rusty|gh"}


def test_confirmed_not_done_after_arm_clears_hold(tmp_path, monkeypatch):
    # The hold is written before acting; confirmed not done afterwards (node's fresh read changed / ssh never
    # connected / sudo refused / dpkg lock unavailable) = failed, must be removed. Fails if: the hold stays without any
    # action and blocks the next call as "unknown"
    r = Rusty(plan(), {"changed": "gh formula now 3.0.0 ≠ plan 2.105.0", "after": {"kind": "formula", "versions": ["2.102.0"]}})
    assert go(executor(tmp_path, r), {"machine": "rusty", "package": "gh"}).status == "failed"
    assert held() == {}

    def never_connected(argv, input=None, timeout=60):
        if payload_of(argv)["op"] == "apply":
            return 255, "", "ssh: connect to host rusty port 22: Connection refused"
        return r(argv, input=input, timeout=timeout)
    assert go(executor(tmp_path, never_connected), {"machine": "rusty", "package": "gh"}, rid="upg-2").status == "failed"
    assert held() == {}
    monkeypatch.setattr(H.os.path, "exists", lambda p: True)
    for i, sudo in enumerate([(1, "", "sudo: a password is required\n"),
                              (100, "", "E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 912")]):
        out = go(executor(tmp_path, Server(sudo=sudo)), {"machine": "server", "package": "gh"}, rid=f"apt-{i}")
        assert out.status == "failed" and held() == {}


def test_success_and_already_leave_no_hold(tmp_path):
    # Fails if: success / already leaves a hold (blocking the next upgrade)
    r = Rusty(plan(), applied(), read())
    assert go(executor(tmp_path, r), {"machine": "rusty", "package": "gh"}).status == "succeeded"
    r2 = Rusty(plan(versions=("2.105.0",), to=""), None, read("2.105.0"))
    out = go(executor(tmp_path, r2), {"machine": "rusty", "package": "gh", "target": "2.105.0"}, rid="upg-2")
    assert out.status == "succeeded" and held() == {}


def test_hold_fails_closed_when_record_or_version_unreadable(tmp_path):
    # Fails if: a corrupt hold record counts as no hold / an unreadable installed version while held counts as
    # released / acting although the record is not writable
    f = H.held_file()
    f.parent.mkdir(parents=True)
    f.write_text("{not json", encoding="utf-8")
    r = Rusty(plan(), applied(), read())
    with pytest.raises(BeforeEffectError, match="hold record unreadable"):
        H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(r))
    assert r.ops == []
    f.write_text(json.dumps({"rusty|gh": {"baseline": "2.102.0", "request_id": "upg-1", "at": "x"}}), encoding="utf-8")
    with pytest.raises(BeforeEffectError, match="cannot read the installed version") as e:
        H.pkg_upgrade({"machine": "rusty", "package": "gh"},
                      Ctx(lambda *a, **k: (255, "", "ssh: connect to host rusty port 22: Connection refused")))
    assert str(e.value).startswith(f"{H.HUMAN} (last result unknown)")
    f.unlink()
    f.parent.chmod(0o500)                                   # no hold, but read-only dir: readable (empty), not writable
    try:
        r = Rusty(plan(), applied(), read())
        with pytest.raises(BeforeEffectError, match="hold record not writable"):
            H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(r))
        assert r.op_names() == ["plan"]
    finally:
        f.parent.chmod(0o700)


# ---------------- node/brew_upgrade.py (the copy that runs on rusty) ----------------

def node():
    spec = importlib.util.spec_from_file_location("brew_upgrade_node", NODE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_node_script_is_py38_stdlib_only():
    # rusty's system python3 is 3.9. Fails if: 3.9+ syntax / third-party libraries are used
    src = NODE.read_text(encoding="utf-8")
    tree = ast.parse(src, feature_version=(3, 8))
    mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert mods <= {"__future__", "base64", "json", "os", "re", "subprocess", "sys", "tempfile", "time"}


def bottles(*names, tag="arm64_golden_gate"):
    """Fake `brew --cache --formula` reply: one bottle path per formula (observed shape: <sha256>--<name>--<version>.<tag>.bottle.tar.gz)."""
    return "".join("/Users/rusty/Library/Caches/Homebrew/downloads/%s--%s--1.0.%s.bottle.tar.gz\n"
                   % ("0" * 64, n.rsplit("/", 1)[-1], tag) for n in names)


def sources(*names):
    """Fake `brew --cache --formula --build-from-source` reply: one source archive per formula (observed shape <sha256>--<name>-<version>.tar.gz)."""
    return "".join("/Users/rusty/Library/Caches/Homebrew/downloads/%s--%s-1.0.tar.gz\n" % ("1" * 64, n.rsplit("/", 1)[-1])
                   for n in names)


def fake_sh(table: dict, seen: list):
    def run(argv, timeout=120, extra=None):
        seen.append((list(argv), extra))
        for key, reply in table.items():
            if " ".join(argv[1:]).startswith(key):
                return reply
        if argv[1:4] == ["--cache", "--formula", "--build-from-source"]:   # bottles by default; source-build cases give explicit replies
            return 0, sources(*argv[4:]), ""
        if argv[1:3] == ["--cache", "--formula"]:
            return 0, bottles(*argv[3:]), ""
        if argv[1:4] == ["info", "--json=v2", "--formula"]:
            return 0, tabs(*argv[4:]), ""
        if argv[1:] in (["list", "--formula", "--versions"], ["list", "--cask", "--versions"]):   # installed inventory (compared before / after update)
            return 0, "", ""
        return 1, "", ""
    return run


def NOFS(d):
    """Fake opt / linked link dirs: all empty (plan's inventory does not read the local filesystem)."""
    return {}


def tabs(*names, **override):
    """Fake `brew info --json=v2 --formula` reply: one per formula, installed kegs poured from bottles without options;
    override replaces installed by name."""
    return json.dumps({"formulae": [{"name": n.rsplit("/", 1)[-1], "full_name": n,
                                     "installed": override.get(n, [{"version": "1.0", "used_options": [],
                                                                     "built_as_bottle": True, "poured_from_bottle": True}])}
                                    for n in names], "casks": []})


def test_node_plan_reads_outdated_rc1_and_runs_only_pgrep():
    # Fails if: outdated's rc=1 (something outdated) counts as failure / payload commands other than pgrep run / the
    # wrong package is read
    seen = []
    out_json = json.dumps({"formulae": [{"name": "gh", "installed_versions": ["2.102.0"], "current_version": "2.105.0",
                                         "pinned": False}], "casks": []})
    out_json = json.dumps({"formulae": [{"name": "gh", "installed_versions": ["2.102.0"], "current_version": "2.105.0",
                                         "pinned": False},
                                        {"name": "tmux", "installed_versions": ["3.6"], "current_version": "3.6a"},
                                        {"name": "lame", "installed_versions": ["3.100"], "current_version": "4.0"}],
                           "casks": []})
    run = fake_sh({"list --formula --versions gh": (0, "gh 2.102.0\n", ""), "-axo": (0, "  1 10:00 launchd\n", ""),
                   "update --quiet": (0, "", ""), "outdated --json=v2": (0, out_json + "\n", "Warning: something"),
                   "deps gh": (0, "tmux\nlibnew\n", ""), "deps --installed gh": (0, "zlib\n", ""),
                   "list --formula -1": (0, "gh\ntmux\nzlib\n", ""), "-lx tmux": (1, "", "")}, seen)
    res = node().plan({"op": "plan", "pkg": "gh", "busy": [{"pkgs": ["tmux"], "cmd": ["pgrep", "-lx", "tmux"], "why": "t"},
                                                            {"pkgs": ["gh"], "cmd": ["rm", "-rf", "/"], "why": "evil"},
                                                            {"pkgs": ["docker"], "cmd": ["pgrep", "colima"], "why": "c"}]},
                      run=run, brew="/opt/homebrew/bin/brew", readlink=lambda p: "../Cellar/gh/2.102.0",
                      resolve=lambda p: "/opt/homebrew/Cellar/tmux/3.6", links=NOFS)
    assert res["kind"] == "formula" and res["versions"] == ["2.102.0"] and res["running"] == []
    assert res["outdated"] == {"current_version": "2.105.0", "installed_versions": ["2.102.0"], "pinned": False}
    assert res["deps"] == {"tmux": {"current_version": "3.6a", "installed_versions": ["3.6"], "pinned": False, "active": "3.6"}}
    assert res["new_deps"] == ["libnew"]                       # dependency added by the new formula, not yet installed
    assert [(b["pkgs"], b["rc"]) for b in res["busy"]] == [(["tmux"], 1), (["gh"], -1)]   # docker group unrelated, not run
    assert not any(a[0] == "rm" for a, _ in seen) and not any("colima" in a for a, _ in seen)
    assert any(a[1:4] == ["outdated", "--json=v2", "--greedy"] and (x or {}).get("HOMEBREW_NO_AUTO_UPDATE") == "1"
               for a, x in seen)
    # brew update disables update-report migrations. Fails if: update lacks HOMEBREW_DISABLE_LOAD_FORMULA
    assert [x for a, x in seen if a[1:2] == ["update"]] == [{"HOMEBREW_DISABLE_LOAD_FORMULA": "1"}]
    assert res["update_changed"] == ""


def test_node_plan_stops_when_other_brew_running():
    # Fails if: brew update runs while another brew is running (lock contention)
    seen = []
    ps = "  4100 01:02 /opt/homebrew/Library/Homebrew/vendor/portable-ruby/current/bin/ruby /opt/homebrew/Library/Homebrew/brew.rb upgrade tmux\n"
    res = node().plan({"op": "plan", "pkg": "gh"}, run=fake_sh({"list --formula --versions gh": (0, "gh 2.102.0", ""),
                                                                 "-axo": (0, ps, "")}, seen), brew="/b", links=NOFS)
    assert len(res["running"]) == 1 and not any(a[1:2] == ["update"] for a, _ in seen)


def test_node_plan_errors_and_cask_fallback():
    # Fails if: judging continues after brew update fails / a cask-installed package is reported as not installed
    seen = []
    bad = node().plan({"op": "plan", "pkg": "gh"}, run=fake_sh({"list --formula --versions gh": (0, "gh 2.102.0", ""),
                                                                 "-axo": (0, "", ""),
                                                                 "update --quiet": (1, "", "network down")}, seen),
                      brew="/b", links=NOFS)
    assert "brew update failed" in bad["plan_error"] and "error" not in bad
    cask = node().installed("/b", "ghostty", fake_sh({"list --formula --versions ghostty": (1, "", ""),
                                                      "list --cask --versions ghostty": (0, "ghostty 1.3.1\n", "")}, []))
    assert cask == {"kind": "cask", "versions": ["1.3.1"], "active": ""}
    assert node().installed("/b", "gh", fake_sh({}, [])) == {"kind": "", "versions": [], "active": ""}


def test_node_installed_active_keg_is_opt_link_not_max():
    # A kept unlinked newer keg is not "installed". Fails if: the highest of brew list --versions is taken as in use
    # (falsely reporting already / upgraded)
    m = node()
    seen = []
    inst = m.installed("/opt/homebrew/bin/brew", "gh", fake_sh({"list --formula --versions gh": (0, "gh 2.105.0 2.102.0", "")}, []),
                       readlink=lambda p: seen.append(p) or "../Cellar/gh/2.102.0")
    assert inst["active"] == "2.102.0" and seen == ["/opt/homebrew/opt/gh"]
    def boom(p):
        raise OSError("no link")
    assert m.installed("/b", "gh", fake_sh({"list --formula --versions gh": (0, "gh 2.105.0", "")}, []), readlink=boom)["active"] == ""


def test_node_plan_dependency_entries_carry_linked_keg():
    # Ride-along dependencies must carry the in-use version (opt link) so the connector can judge the major from it.
    # Fails if: entries lack active / it reads something other than <prefix>/opt/<dep> / a link to a non-installed
    # keg is accepted / an unreadable link raises
    m = node()
    out_json = json.dumps({"formulae": [{"name": "ffmpeg", "installed_versions": ["8.1.2"], "current_version": "8.1.3"},
                                        {"name": "libfoo", "installed_versions": ["1.5.0", "2.0.0"], "current_version": "2.1.0"},
                                        {"name": "libbar", "installed_versions": ["3.0"], "current_version": "3.1"},
                                        {"name": "libbaz", "installed_versions": ["4.0"], "current_version": "4.1"}],
                           "casks": []})
    run = fake_sh({"list --formula --versions ffmpeg": (0, "ffmpeg 8.1.2", ""), "-axo": (0, "", ""),
                   "update --quiet": (0, "", ""), "outdated --json=v2": (1, out_json, ""),
                   "deps ffmpeg": (0, "libfoo\nlibbar\nlibbaz\n", ""), "deps --installed ffmpeg": (0, "", ""),
                   "list --formula -1": (0, "ffmpeg\nlibfoo\nlibbar\nlibbaz\n", "")}, [])
    kegs = {"/opt/homebrew/opt/libfoo": "/opt/homebrew/Cellar/libfoo/1.5.0", "/opt/homebrew/opt/libbar": "/opt/homebrew/Cellar/libbar/9.9"}

    def resolve(p):
        if p not in kegs:
            raise OSError("no link")
        return kegs[p]
    res = m.plan({"op": "plan", "pkg": "ffmpeg"}, run=run, brew="/opt/homebrew/bin/brew",
                 readlink=lambda p: "../Cellar/ffmpeg/8.1.2", resolve=resolve, links=NOFS)
    assert res["active"] == "8.1.2" and "active" not in res["outdated"]
    assert {d: e["active"] for d, e in res["deps"].items()} == {"libfoo": "1.5.0", "libbar": "", "libbaz": ""}
    assert res["deps"]["libfoo"]["installed_versions"] == ["1.5.0", "2.0.0"]


def outdated2(formulae=(), casks=()):
    """Fake `brew outdated --json=v2` reply with formula / cask given separately: each item (name, installed, formula)."""
    def rows(entries):
        return [{"name": n, "installed_versions": [c], "current_version": v, "pinned": False} for n, c, v in entries]
    return 1, json.dumps({"formulae": rows(formulae), "casks": rows(casks)}), ""


def _plan_ffmpeg(table, seen=None):
    """Fake plan of ffmpeg on rusty (8.1.2 installed): table overrides the outdated / deps / --cache replies."""
    base = {"list --formula --versions ffmpeg": (0, "ffmpeg 8.1.2", ""), "-axo": (0, "", ""), "update --quiet": (0, "", ""),
            "deps --installed ffmpeg": (0, "", ""), "list --formula -1": (0, "ffmpeg\nlibfoo\ngh\n", "")}
    return node().plan({"op": "plan", "pkg": "ffmpeg"}, run=fake_sh({**table, **base}, [] if seen is None else seen),
                       brew="/opt/homebrew/bin/brew", readlink=lambda p: "../Cellar/ffmpeg/8.1.2",
                       resolve=lambda p: "/opt/homebrew/Cellar/libfoo/1.5", links=NOFS)


def test_node_formula_and_cask_with_same_name_do_not_overwrite():
    # outdated's formulae / casks were once merged into one name-keyed table, so a same-name cask overwrote the
    # formula's candidate. Fails if: formula dependency libfoo 1.5 → 2.0 (major) is masked by the same-name cask's
    # 1.0 → 1.1 and passes as minor; target formula ffmpeg 8 → 9 is masked by the same-name cask's 8.1.3
    res = _plan_ffmpeg({"outdated --json=v2": outdated2([("ffmpeg", "8.1.2", "9.0"), ("libfoo", "1.5", "2.0")],
                                                        [("ffmpeg", "8.1.2", "8.1.3"), ("libfoo", "1.0", "1.1")]),
                        "deps ffmpeg": (0, "libfoo\n", "")})
    assert res["outdated"]["current_version"] == "9.0"
    assert res["deps"]["libfoo"]["current_version"] == "2.0" and res["deps"]["libfoo"]["active"] == "1.5"
    with pytest.raises(BeforeEffectError, match="libfoo in use 1.5 → 2.0 crosses a major version"):
        H.pkg_upgrade({"machine": "rusty", "package": "ffmpeg", "allow_major": True}, Ctx(Rusty(
            {**plan(versions=("8.1.2",), to="9.0"), "deps": res["deps"], "source": []})))
    # only the same-name cask is outdated, not the formula dependency: no ride-along (fails if: the cask entry poses as the formula dependency)
    res = _plan_ffmpeg({"outdated --json=v2": outdated2([("ffmpeg", "8.1.2", "8.1.3")], [("libfoo", "1.0", "1.1")]),
                        "deps ffmpeg": (0, "libfoo\n", "")})
    assert res["deps"] == {} and res["outdated"]["current_version"] == "8.1.3"


def test_node_apply_recheck_reads_formula_table_not_same_name_cask(tmp_path, monkeypatch):
    # apply's fresh read checks the same table. Fails if: the (cask-masked) planned libfoo 1.1 matches the fresh read
    # and brew upgrade takes formula libfoo 1.5 to 2.0
    m = node()
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    called = []
    run = fake_sh({"-axo": (0, "", ""), "list --": (0, "ffmpeg\nlibfoo\n", ""), "deps ffmpeg": (0, "libfoo\n", ""),
                   "deps --installed ffmpeg": (0, "", ""),
                   "outdated --json=v2": outdated2([("ffmpeg", "8.1.2", "8.1.3"), ("libfoo", "1.5", "2.0")],
                                                   [("libfoo", "1.0", "1.1")])}, [])
    res = m.apply({"op": "apply", "pkg": "ffmpeg", "expect": {"ffmpeg": "8.1.3", "libfoo": "1.1"}, "expect_new": [],
                   "expect_kegs": {"libfoo": {"active": "", "installed": ["1.0"]}}},
                  popen=lambda argv, **kw: called.append(argv), brew="/b", run=run, resolve=lambda p: "/b/Cellar/libfoo/1.5")
    assert "libfoo now 2.0 ≠ plan 1.1" in res["changed"] and called == []


def _plan_tool(deps, formulae, casks, have, cache=None, seen=None):
    """Fake plan of cask tool on rusty (3.0 installed): deps = output of `brew deps --cask tool`."""
    table = {"list --formula --versions tool": (1, "", ""), "list --cask --versions tool": (0, "tool 3.0", ""),
             "-axo": (0, "", ""), "update --quiet": (0, "", ""), "deps --cask tool": (0, deps, ""),
             "outdated --json=v2": outdated2(formulae, casks), "list --formula -1": (0, have, "")}
    if cache:
        table["--cache"] = cache
    return node().plan({"op": "plan", "pkg": "tool"}, run=fake_sh(table, [] if seen is None else seen), brew="/b",
                       resolve=lambda p: "/b/Cellar/" + p.rsplit("/", 1)[-1] + "/1.5", links=NOFS)


@pytest.mark.parametrize("formulae,have", [
    ([("tool", "1.0", "1.1")], "tool\n"),        # same-name formula outdated: would be upgraded along
    ([], ""),                                     # same-name formula not installed: would be newly installed
])
def test_node_cask_dependency_same_name_as_target_fails_closed(formulae, have):
    # A cask target depends on a same-name formula that would be touched; expect / holds are keyed by name, so keys
    # collide. Fails if: it is dropped by name (taken as the target) and the formula upgrade / install goes unchecked
    assert "same name as the target" in _plan_tool("tool\n", formulae, [("tool", "3.0", "3.1")], have)["plan_error"]
    # same-name formula installed and current: untouched, proceeds normally (fails if: always refused)
    assert _plan_tool("tool\n", [], [("tool", "3.0", "3.1")], "tool\n")["outdated"]["current_version"] == "3.1"


def test_node_cask_target_dependencies_are_formulae():
    # `brew deps --cask` lists only formula dependencies (verified: veracrypt's depends_on cask is not listed).
    # Fails if: a cask target's dependencies are looked up in the cask table (cask 1.1 masking formula libfoo 1.5 →
    # 2.0) / the target in the formula table / the (cask) target is passed to brew --cache --formula
    seen = []
    res = _plan_tool("libfoo\nzstd\n", [("libfoo", "1.5", "2.0"), ("zstd", "1.5.6", "1.5.7"), ("tool", "0.9", "1.0")],
                     [("tool", "3.0", "3.1"), ("libfoo", "1.0", "1.1")], "libfoo\nzstd\n", seen=seen)
    assert res["outdated"]["current_version"] == "3.1" and res["source"] == [] and res["new_deps"] == []
    assert {d: (e["current_version"], e["active"]) for d, e in res["deps"].items()} == {
        "libfoo": ("2.0", "1.5"), "zstd": ("1.5.7", "")}
    assert [a[1:] for a, _ in seen if a[1] in ("--cache", "info")] == [
        ["--cache", "--formula", "--build-from-source", "libfoo", "zstd"], ["--cache", "--formula", "libfoo", "zstd"],
        ["info", "--json=v2", "--formula", "libfoo", "zstd"]]
    # should some Homebrew list cask dependencies: absent from brew list --formula = new, brew --cache --formula fails -> nothing done
    res = _plan_tool("macfuse\n", [], [("tool", "3.0", "3.1")], "",
                     cache=(1, "", 'Error: No available formula with the name "macfuse".'))
    assert "brew --cache --formula unreadable" in res["source_error"]


def test_node_source_build_detected_from_brew_cache():
    # `brew deps` omits build dependencies; formulae touched by the upgrade (target / ride-along / new) without an
    # applicable bottle build from source and install / upgrade build dependencies along. Listed in source per
    # Homebrew's own judgement (`brew --cache --formula` default vs `--build-from-source` files: different and the
    # default has bottle shape = poured). Fails if: unchecked / only the target checked / a source archive is not
    # recognized / file name alone trusted (source URL shaped like a bottle) / line count or order mismatch still
    # counts as bottle / unreadable treated as fine
    table = {"outdated --json=v2": outdated2([("ffmpeg", "8.1.2", "8.1.3"), ("libfoo", "1.5", "1.6")]),
             "deps ffmpeg": (0, "libfoo\nlibnew\n", "")}
    seen = []
    res = _plan_ffmpeg(table, seen=seen)
    names = ["ffmpeg", "libfoo", "libnew"]
    assert res["source"] == [] and res["source_error"] == "" and [a[1:] for a, _ in seen if a[1] in ("--cache", "info")] == [
        ["--cache", "--formula", "--build-from-source", *names], ["--cache", "--formula", *names],   # source run first
        ["info", "--json=v2", "--formula", *names]]

    def cache(pour, build=sources(*names), info=None):      # the source key comes first: fake_sh matches prefixes first-come
        c = {"--cache --formula --build-from-source": (0, build, ""), "--cache --formula": (0, pour, "")}
        return {**c, "info --json=v2": (0, info, "")} if info else c
    src = "/c/" + "a" * 64 + "--libfoo-1.6.tar.gz\n"
    by_src = [{"version": "1.5", "used_options": [], "built_as_bottle": False, "poured_from_bottle": False}]
    by_opt = [{"version": "1.5", "used_options": ["--with-x"], "built_as_bottle": True, "poured_from_bottle": True}]
    for c, want in [(cache(bottles("ffmpeg") + src + bottles("libnew"), sources("ffmpeg") + src + sources("libnew")), ["libfoo"]),
                    (cache(bottles(*names).replace(".bottle.tar.gz", ".bottle.2.tar.gz")), []),
                    (cache(bottles("libfoo", "ffmpeg", "libnew")), ["ffmpeg", "libfoo"]),      # order mismatch
                    (cache(bottles("ffmpeg", "libfoo")), names),                                # one line missing
                    (cache(bottles("ffmpeg", "libfoox", "libnew")), ["libfoo"]),
                    # a tap's source URL shaped like a bottle: both modes give the same file = source build
                    (cache(bottles(*names), bottles(*names)), names),
                    # bottle exists, but the installed keg was not poured / has options: the installer builds from source again
                    (cache(bottles(*names), info=tabs(*names, libfoo=by_src)), ["libfoo"]),
                    (cache(bottles(*names), info=tabs(*names, ffmpeg=by_opt)), ["ffmpeg"]),
                    (cache(bottles(*names), info=tabs("ffmpeg", "libfoo")), ["libnew"])]:       # names mismatch in info
        assert _plan_ffmpeg({**table, **c})["source"] == want, c
    # unreadable: plan does not error (a target already reached must still return already); source_error goes to the connector
    for bad, why in (({"--cache": (1, "", "Error: No available formula")}, "brew --cache --formula unreadable"),
                     ({"--cache --formula --build-from-source": (1, "", "Error: boom")}, "brew --cache --formula unreadable"),
                     ({"info --json=v2": (1, "", "boom")}, "brew info --json=v2 unreadable"),
                     ({"info --json=v2": (0, "not json", "")}, "brew info --json=v2 unreadable")):
        res = _plan_ffmpeg({**table, **bad})
        assert "plan_error" not in res and why in res["source_error"] and res["outdated"]["current_version"] == "8.1.3", bad
    # target not outdated = no action (already): bottles not checked. Fails if: checked anyway
    seen = []
    res = _plan_ffmpeg({"outdated --json=v2": outdated2([("libfoo", "1.5", "1.6")]), "deps ffmpeg": (0, "libfoo\n", "")},
                       seen=seen)
    assert res["outdated"] is None and not any(a[1] in ("--cache", "info") for a, _ in seen)


def test_node_apply_refuses_when_upgrade_would_build_from_source(tmp_path, monkeypatch):
    # Bottles at plan time, but at apply's fresh read a formula to be touched has none (another brew update swapped
    # formulae) -> nothing done. Fails if: apply checks only versions and starts a source build
    m = node()
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    called = []
    run = fake_sh({"-axo": (0, "", ""), "list --": (0, "gh\n", ""), "deps gh": (0, "", ""), "deps --installed gh": (0, "", ""),
                   "outdated --json=v2": outdated(("gh", "2.102.0", "2.105.0")),
                   "--cache": (0, "/c/" + "b" * 64 + "--gh-2.105.0.tar.gz\n", "")}, [])
    res = m.apply({"op": "apply", "pkg": "gh", "expect": {"gh": "2.105.0"}, "expect_new": [], "expect_kegs": {}},
                  popen=lambda argv, **kw: called.append(argv), brew="/b", run=run)
    assert "build from source" in res["changed"] and "gh" in res["changed"] and called == []
    # unreadable at the fresh read (source_error): also nothing done. Fails if: unreadable counts as bottle
    run = fake_sh({"-axo": (0, "", ""), "list --": (0, "gh\n", ""), "deps gh": (0, "", ""), "deps --installed gh": (0, "", ""),
                   "outdated --json=v2": outdated(("gh", "2.102.0", "2.105.0")), "info --json=v2": (1, "", "boom")}, [])
    res = m.apply({"op": "apply", "pkg": "gh", "expect": {"gh": "2.105.0"}, "expect_new": [], "expect_kegs": {}},
                  popen=lambda argv, **kw: called.append(argv), brew="/b", run=run)
    assert "brew info --json=v2 unreadable" in res["changed"] and called == []


def test_node_apply_bottle_checks_bounded_by_remaining_budget(tmp_path, monkeypatch):
    # In apply each bottle-check command's timeout comes out of the remaining budget (leaving MIN_WAIT); if not enough,
    # do nothing -- so they cannot exhaust the caller's ssh timeout and turn a no-op into an unknown result.
    # Fails if: fixed timeouts are used / it checks when the budget is short
    m = node()
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    called, timeouts = [], []
    table = {"-axo": (0, "", ""), "list --": (0, "gh\n", ""), "deps gh": (0, "", ""), "deps --installed gh": (0, "", ""),
             "outdated --json=v2": outdated(("gh", "2.102.0", "2.105.0"))}
    p = {"op": "apply", "pkg": "gh", "timeout": 60, "expect": {"gh": "2.105.0"}, "expect_new": [], "expect_kegs": {}}
    base = fake_sh(table, [])

    def run(argv, timeout=120, extra=None):
        timeouts.append((argv[1], timeout))
        return base(argv, timeout, extra)
    ticks = iter([0, 38])                           # start 0; 38 s used at bottle check: 60 - 38 - MIN_WAIT (10) = 12
    res = m.apply(dict(p), popen=lambda argv, **kw: called.append(argv) or FakeProc(kw["stdout"], "", 0), brew="/b", run=run,
                  clock=lambda: next(ticks, 38))
    assert [t for a, t in timeouts if a in ("--cache", "info")] == [12, 12, 12] and res["rc"] == 0 and len(called) == 1
    ticks = iter([0, 50])                           # 0 left: no check, no action
    called.clear()
    res = m.apply(dict(p), popen=lambda argv, **kw: called.append(argv), brew="/b", run=fake_sh(table, []),
                  clock=lambda: next(ticks, 50))
    assert "not enough budget left to check bottles" in res["changed"] and called == []


def test_connector_source_build_needs_human_before_apply():
    # Source build = build dependencies skip ownership / in-use checks and exceed the unattended budget -> to Alex,
    # ⛔ no apply. Fails if: apply runs although plan reported source / missing source or source_error counts as bottle
    r = Rusty({**plan(), "source": ["gh", "libfoo"]})
    with pytest.raises(BeforeEffectError, match=r"^needs a human \(rusty source build\).*gh, libfoo"):
        H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(r))
    assert r.op_names() == ["plan"]
    p = plan()
    del p["source"]
    for bad in (p, {**plan(), "source_error": "brew info --json=v2 unreadable"}):
        r = Rusty(bad)
        with pytest.raises(BeforeEffectError, match="cannot confirm whether it would build from source"):
            H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(r))
        assert r.op_names() == ["plan"]


def test_connector_source_build_checked_after_other_refusals():
    # The source-build handoff comes after dependency ownership / severity / in-use / hold checks -- a handoff must not
    # hide blockers to handle first (e.g. tmux in use). Fails if: source build reports "needs a human" first and the
    # in-use / major-crossing dependency is not reported
    busy = [{"pkgs": ["tmux"], "why": "tmux session open", "cmd": ["pgrep", "-x", "tmux"], "rc": 0, "out": "777"}]
    for p, why in (({**plan(busy=busy), "source": ["gh"]}, "in use"),
                   ({**plan(deps={"lame": dep("3.100", "4.0")}), "source": ["gh"]}, "lame 3.100 → 4.0 crosses a major version"),
                   ({**plan(), "new_deps": ["node"], "source": ["gh"]}, "also newly install node")):
        r = Rusty(p)
        with pytest.raises(BeforeEffectError, match=why):
            H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(r))
        assert r.op_names() == ["plan"]
    # target given and already reached: returns already even if source builds cannot be checked. Fails if:
    # source_error is reported before already
    r = Rusty({**plan(versions=("2.105.0",), to="2.106.0"), "source_error": "brew --cache --formula unreadable"})
    assert H.pkg_upgrade({"machine": "rusty", "package": "gh", "target": "2.105.0"}, Ctx(r))["action"] == "already"


def test_connector_uses_active_keg_for_before_and_readback(tmp_path):
    # Fails if: an unlinked 2.105.0 keg counts as already at target, no upgrade
    p = plan(versions=("2.105.0", "2.102.0"))
    p["active"] = "2.102.0"
    r = Rusty(p, applied(), {"installed": {"kind": "formula", "versions": ["2.105.0", "2.102.0"], "active": "2.105.0"}})
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh", "target": "2.105.0"})
    assert out.receipt.result["action"] == "upgraded" and out.receipt.result["before"] == "2.102.0" and out.status == "succeeded"
    r2 = Rusty(p, applied(), {"installed": {"kind": "formula", "versions": ["2.105.0", "2.102.0"], "active": "2.102.0"}})
    assert go(executor(tmp_path, r2), {"machine": "rusty", "package": "gh", "target": "2.105.0"}, rid="upg-2").status == "unknown"


def test_new_dependencies_checked_for_dev_harness_and_pinned_in_apply():
    # Dependencies added by the new formula are installed along by brew. Fails if: newly installing node
    # (dev-harness's) is not blocked / new dependencies are not re-checked in apply
    p = plan()
    p["new_deps"] = ["node"]
    with pytest.raises(BeforeEffectError, match="also newly install node"):
        H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(Rusty(p)))
    p["new_deps"] = ["libnew"]
    r = Rusty(p, applied())
    res = H.pkg_upgrade({"machine": "rusty", "package": "gh"}, Ctx(r))
    assert r.ops[1]["expect_new"] == ["libnew"] and res["new_deps"] == ["libnew"]


class FakeProc:
    def __init__(self, fh, text, rc, pid=4100):
        os.write(fh, text.encode()) if isinstance(fh, int) else fh.write(text)   # apply passes the log file's fd
        self.rc = rc
        self.pid = pid

    def wait(self, timeout=None):
        if self.rc is None:
            raise subprocess.TimeoutExpired("brew", timeout)
        return self.rc


def outdated(*entries):
    """Fake `brew outdated --json=v2` reply: entries = (name, installed, formula)."""
    return 0, json.dumps({"formulae": [{"name": n, "installed_versions": [c], "current_version": v, "pinned": False}
                                       for n, c, v in entries], "casks": []}), ""


def test_node_apply_ok_cleans_log_and_reads_back(tmp_path, monkeypatch):
    # Fails if: brew is not started in a new session (an ssh drop would kill it) / auto update is on / the log is
    # not cleaned / no read-back / planned dependencies count as changed
    m = node()
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    got = {}

    def popen(argv, **kw):
        got.update(argv=argv, **kw)
        return FakeProc(kw["stdout"], "==> Upgrading gh\n", 0)

    run = fake_sh({"list --formula --versions gh": (0, "gh 2.105.0", ""), "-axo": (0, "", ""),
                   "outdated --json=v2": outdated(("gh", "2.102.0", "2.105.0"), ("dav1d", "1.5.1", "1.5.2_1"),
                                                  ("lame", "3.100", "4.0")),
                   "deps gh": (0, "dav1d\n", ""), "deps --installed gh": (0, "", ""),
                   "list --formula -1": (0, "gh\ndav1d\n", "")}, [])
    res = m.apply({"op": "apply", "pkg": "gh", "cask": False, "timeout": 5, "expect": {"gh": "2.105.0", "dav1d": "1.5.2_1"},
                   "expect_kegs": {"dav1d": {"active": "1.5.1", "installed": ["1.5.1"]}}},
                  popen=popen, brew="/b", run=run, resolve=lambda p: "/x/Cellar/dav1d/1.5.1")
    assert got["argv"] == ["/b", "upgrade", "--formula", "gh"] and got["start_new_session"] is True
    assert got["env"]["HOMEBREW_NO_AUTO_UPDATE"] == "1"
    assert res["rc"] == 0 and "Upgrading gh" in res["log_tail"] and res["after"]["versions"] == ["2.105.0"]
    assert list(tmp_path.iterdir()) == []


def test_node_apply_timeout_keeps_brew_and_flags_hang(tmp_path, monkeypatch):
    # Fails if: brew is killed on timeout / the sandbox_operation.rb hang is not recognized / the log is deleted instead of kept for humans
    m = node()
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    ps = ["  1 0 10:00 launchd\n",
          "  4242 4100 11:02 /opt/homebrew/.../ruby sandbox_operation.rb extract\n"
          "  4100 1 11:03 ruby /opt/homebrew/Library/Homebrew/brew.rb upgrade --cask gh\n  1 0 10:00 launchd\n"]
    base = fake_sh({"list --formula --versions gh": (0, "gh 2.102.0", ""), "deps --cask gh": (0, "", ""),
                    "list --formula -1": (0, "gh\n", ""), "outdated --json=v2": outdated2(casks=[("gh", "2.102.0", "2.105.0")])}, [])

    def run(argv, timeout=120, extra=None):          # ps empty before start (no other brew); after timeout ps shows the two hung lines
        return (0, ps.pop(0), "") if argv[0] == "ps" else base(argv, timeout, extra)

    res = m.apply({"op": "apply", "pkg": "gh", "cask": True, "timeout": 1, "expect": {"gh": "2.105.0"}},
                  popen=lambda argv, **kw: FakeProc(kw["stdout"], "==> Verifying checksum\n", None), brew="/b", run=run)
    assert res["timed_out"] and res["hang"] and len(res["running"]) == 2 and Path(res["log"]).exists()
    assert res["pid"] == 4100
    assert "Verifying checksum" in res["log_tail"]


@pytest.mark.parametrize("pkg,cask,table,expect,changed", [
    # formula refreshed to a new major after plan
    ("ghostty", True, {"outdated --json=v2": outdated2(casks=[("ghostty", "1.3.1", "2.0.0")]), "deps --cask ghostty": (0, "", "")},
     {"ghostty": "1.4.0"}, "ghostty now 2.0.0 ≠ plan 1.4.0"),
    # a dependency current at plan time is now outdated (would be upgraded along)
    ("gh", False, {"outdated --json=v2": outdated(("gh", "2.102.0", "2.105.0"), ("lame", "3.100", "4.0")),
                   "deps gh": (0, "lame\n", ""), "deps --installed gh": (0, "", "")},
     {"gh": "2.105.0"}, "lame now 4.0 ≠ plan none"),
    # target no longer outdated (just upgraded by someone else)
    ("gh", False, {"outdated --json=v2": outdated(), "deps gh": (0, "", ""), "deps --installed gh": (0, "", "")},
     {"gh": "2.105.0"}, "gh now none ≠ plan 2.105.0"),
    ("gh", False, {"outdated --json=v2": (2, "", "boom")}, {"gh": "2.105.0"}, "brew outdated unreadable"),
    # the formula gained a not-yet-installed dependency after plan (would be newly installed, skipping dev-harness / in-use checks)
    ("gh", False, {"outdated --json=v2": outdated(("gh", "2.102.0", "2.105.0")), "deps gh": (0, "libnew\n", ""),
                   "deps --installed gh": (0, "", "")}, {"gh": "2.105.0"}, "new dependencies to be installed are now ['libnew']"),
    ("gh", False, {"outdated --json=v2": outdated(("gh", "2.102.0", "2.105.0")), "deps gh": (0, "", ""),
                   "deps --installed gh": (0, "", ""), "-axo": (0, "9 0:01 ruby /opt/homebrew/Library/Homebrew/brew.rb update\n", "")},
     {"gh": "2.105.0"}, "another brew is running"),
])
def test_node_apply_rechecks_ride_along_set_before_upgrade(tmp_path, monkeypatch, pkg, cask, table, expect, changed):
    # The fresh read of "packages to touch + versions" must exactly match the plan. Fails if: it upgrades despite a
    # change / extra dependency / target no longer outdated / unreadable / another brew running
    m = node()
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    called = []

    def popen(argv, **kw):
        called.append(argv)
        return FakeProc(kw["stdout"], "", 0)

    table = {"-axo": (0, "", ""), **table, "list --": (0, "", "")}
    res = m.apply({"op": "apply", "pkg": pkg, "cask": cask, "expect": expect}, popen=popen, brew="/b", run=fake_sh(table, []))
    assert changed in res["changed"] and called == []


def _libfoo_apply(m, tmp_path, monkeypatch, installed, plan_kegs, resolve):
    """Fake apply of ffmpeg on rusty (libfoo 2.1.0 along) -> (result, argv list received by popen)."""
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    called = []

    def popen(argv, **kw):
        called.append(argv)
        return FakeProc(kw["stdout"], "", 0)
    out = json.dumps({"formulae": [{"name": "ffmpeg", "installed_versions": ["8.1.2"], "current_version": "8.1.3"},
                                   {"name": "libfoo", "installed_versions": installed, "current_version": "2.1.0"}],
                      "casks": []})
    run = fake_sh({"-axo": (0, "", ""), "outdated --json=v2": (1, out, ""), "deps ffmpeg": (0, "libfoo\n", ""),
                   "deps --installed ffmpeg": (0, "", ""), "list --formula -1": (0, "ffmpeg\nlibfoo\n", ""),
                   "list --": (0, "", "")}, [])
    p = {"op": "apply", "pkg": "ffmpeg", "expect": {"ffmpeg": "8.1.3", "libfoo": "2.1.0"}, "expect_new": []}
    if plan_kegs is not None:
        p["expect_kegs"] = {"libfoo": plan_kegs}
    return m.apply(p, popen=popen, brew="/opt/homebrew/bin/brew", run=run, resolve=resolve), called


@pytest.mark.parametrize("now,installed,plan_kegs,changed", [
    # 2.0.0 in use at plan (passed as minor), opt repointed to 1.5.0 before apply: upgrading now = 1.x → 2.1, a major
    ("1.5.0", ["1.5.0", "2.0.0"], {"active": "2.0.0", "installed": ["1.5.0", "2.0.0"]}, "libfoo now"),
    # link unchanged, an extra keg (with an unreadable link every keg must pass, so the keg set is part of the basis)
    ("2.0.0", ["1.5.0", "2.0.0"], {"active": "2.0.0", "installed": ["2.0.0"]}, "libfoo now"),
    # plan lacks the severity basis (old / buggy caller): no action
    ("2.0.0", ["2.0.0"], None, "plan None"),
])
def test_node_apply_rechecks_dependency_kegs_before_upgrade(tmp_path, monkeypatch, now, installed, plan_kegs, changed):
    # Dependencies are judged by the in-use keg; installed / in-use kegs read fresh before apply must match plan.
    # Fails if: apply only checks candidate versions and upgrades although the opt link / kegs changed after plan
    res, called = _libfoo_apply(node(), tmp_path, monkeypatch, installed, plan_kegs,
                                lambda q: "/opt/homebrew/Cellar/libfoo/" + now)
    assert "dependency installed / in-use kegs changed" in res["changed"] and changed in res["changed"] and called == []


def test_node_apply_rechecks_dependency_link_right_before_upgrade(tmp_path, monkeypatch):
    # opt switched back to 1.5.0 during the ps / in-use checks after the fresh read: look again right before start.
    # Fails if: the keg snapshot is compared only before ps / pgrep and a later switch still upgrades
    seen = []

    def resolve(q):
        seen.append(q)
        return "/opt/homebrew/Cellar/libfoo/" + ("2.0.0" if len(seen) == 1 else "1.5.0")
    plan_kegs = {"active": "2.0.0", "installed": ["1.5.0", "2.0.0"]}
    res, called = _libfoo_apply(node(), tmp_path, monkeypatch, ["1.5.0", "2.0.0"], plan_kegs, resolve)
    assert "dependency in-use keg changed right before start (libfoo)" in res["changed"] and called == [] and len(seen) == 2
    # unchanged throughout = starts normally (fails if: the pre-start check compares against something other than the planned in-use keg)
    res, called = _libfoo_apply(node(), tmp_path, monkeypatch, ["1.5.0", "2.0.0"], plan_kegs,
                                lambda q: "/opt/homebrew/Cellar/libfoo/2.0.0")
    assert "changed" not in res and called == [["/opt/homebrew/bin/brew", "upgrade", "--formula", "ffmpeg"]]


@pytest.mark.parametrize("link,make,want", [
    ("../Cellar/libfoo/1.5.0", [], "1.5.0"),
    ("@/Cellar/libfoo/1.5.0", [], "1.5.0"),                         # absolute form accepted too (@ = temp prefix)
    ("../Homebrew/Cellar/libfoo/1.5.0", ["Homebrew/Cellar/libfoo/1.5.0"], "1.5.0"),   # Intel's alternative Cellar location
    ("../Cellar/libfoo-old/1.5.0", [], ""),                         # dangling link from a rename migration whose last segment happens to be an installed version
    ("../Cellar/libfoo-old/1.5.0", ["Cellar/libfoo-old/1.5.0"], ""),   # points to another formula's keg (even if it exists)
    ("../Cellar/libfoo/missing/../2.0.0", [], ""),                  # kernel cannot resolve it (realpath would fold it literally to 2.0.0)
    ("../Cellar/libfoo/9.9", ["Cellar/libfoo/9.9"], ""),            # not an installed keg
    (None, [], ""),                                                 # no opt link
])
def test_node_dep_active_follows_real_link_to_that_formulas_keg(tmp_path, link, make, want):
    # Builds a real Cellar / opt link layout in a temp dir. Fails if: only the link's last segment is used / <prefix>/Cellar
    # is pinned (rejecting the Intel layout) / a literal normpath folds a dangling missing/.. into a valid keg
    m = node()
    for d in ["Cellar/libfoo/1.5.0", "Cellar/libfoo/2.0.0", "bin", "opt", *make]:
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
    if link is not None:
        (tmp_path / "opt" / "libfoo").symlink_to(link.replace("@", str(tmp_path), 1))
    assert m.dep_active(str(tmp_path / "bin" / "brew"), "libfoo", ["1.5.0", "2.0.0"]) == want


def test_node_dep_active_resolves_symlinked_segments_like_the_kernel(tmp_path):
    # A middle segment is itself a symlink: libfoo/sl → other/x, so `sl/../2.0.0` resolves to other/2.0.0 in the kernel
    # but folds literally to libfoo/2.0.0. Fails if: normpath folding is used (accepting a link elsewhere as libfoo 2.0.0)
    m = node()
    for d in ["Cellar/libfoo/1.5.0", "Cellar/libfoo/2.0.0", "other/x", "other/2.0.0", "bin", "opt"]:
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
    (tmp_path / "Cellar" / "libfoo" / "sl").symlink_to("../../other/x")
    (tmp_path / "opt" / "libfoo").symlink_to("../Cellar/libfoo/sl/../2.0.0")
    assert m.dep_active(str(tmp_path / "bin" / "brew"), "libfoo", ["1.5.0", "2.0.0"]) == ""


def test_node_apply_rechecks_busy_and_ps_failure_blocks(tmp_path, monkeypatch):
    # Fails if: a tmux session started after plan is not rechecked / unreadable ps counts as no other brew
    m = node()
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    called = []

    def popen(argv, **kw):
        called.append(argv)
        return FakeProc(kw["stdout"], "", 0)

    busy = [{"pkgs": ["tmux"], "cmd": ["pgrep", "-lx", "tmux"], "why": "tmux session open"}]
    common = {"deps": (0, "", ""), "list --formula -1": (0, "foo\ntmux\ngh\n", ""), "outdated --json=v2": outdated(("foo", "1.0", "1.1"), ("tmux", "3.6", "3.6a"),
                                                                    ("gh", "2.102.0", "2.105.0"))}
    res = m.apply({"op": "apply", "pkg": "foo", "expect": {"foo": "1.1"}, "busy": busy}, popen=popen, brew="/b",
                  run=fake_sh({"-axo": (0, "", ""), "-lx tmux": (0, "777 tmux\n", ""),
                               "list --formula --versions foo": (0, "foo 1.0", ""), **common}, []))
    res2 = m.apply({"op": "apply", "pkg": "tmux", "expect": {"tmux": "3.6a"}, "busy": busy}, popen=popen, brew="/b",
                   run=fake_sh({"-axo": (0, "", ""), "-lx tmux": (0, "777 tmux\n", ""), **common}, []))
    assert "changed" not in res and called == [["/b", "upgrade", "--formula", "foo"]]   # foo is unrelated to the tmux group
    assert "in-use recheck" in res2["changed"] and len(called) == 1
    res3 = m.apply({"op": "apply", "pkg": "gh", "expect": {"gh": "2.105.0"}}, popen=popen, brew="/b",
                   run=fake_sh({"-axo": (1, "", "ps: boom"), **common}, []))
    assert "another brew is running" in res3["changed"] and len(called) == 1
    assert m._brew_running(fake_sh({}, []))[0].startswith("(ps failed")


def test_node_apply_hang_needs_long_lived_sandbox_and_budget_includes_prechecks(tmp_path, monkeypatch):
    # Fails if: a 20-second sandbox extraction counts as hung (leading a human to kill a normal one) / it still waits
    # for brew after slow pre-checks (ssh times out first = unknown) / casks lack --greedy (auto-updating casks won't upgrade)
    m = node()
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    table = {"list --": (0, "gh\n", ""), "deps --cask gh": (0, "", ""), "outdated --json=v2": outdated2(casks=[("gh", "1.0", "1.1")])}
    ps = ["", "  4242 4100 00:20 ruby sandbox_operation.rb extract\n"]
    base = fake_sh(table, [])
    run = lambda argv, timeout=120, extra=None: (0, ps.pop(0), "") if argv[0] == "ps" else base(argv, timeout, extra)
    got = {}

    def popen(argv, **kw):
        got["argv"] = argv
        return FakeProc(kw["stdout"], "==> Pouring\n", None)

    res = m.apply({"op": "apply", "pkg": "gh", "cask": True, "timeout": 60, "expect": {"gh": "1.1"}}, popen=popen,
                  brew="/b", run=run)
    assert res["timed_out"] and not res["hang"] and got["argv"] == ["/b", "upgrade", "--cask", "--greedy", "gh"]
    assert m.etime_secs("05-16:09:00") == 5 * 86400 + 16 * 3600 + 540 and m.etime_secs("11:02") == 662 and m.etime_secs("x") == 0
    ticks = iter([0, 55])                       # pre-checks used 55 s, budget 60 leaves 5 < MIN_WAIT
    called = []
    res = m.apply({"op": "apply", "pkg": "gh", "cask": True, "timeout": 60, "expect": {"gh": "1.1"}},
                  popen=lambda argv, **kw: called.append(argv), brew="/b", run=fake_sh({**table, "-axo": (0, "", "")}, []),
                  clock=lambda: next(ticks))
    assert "not enough left" in res["changed"] and called == []


def test_node_brew_env_disables_cleanup_and_dependents():
    # Fails if: brew auto-cleans old versions on upgrade / upgrades dependents along
    env = node()._env()
    assert env["HOMEBREW_NO_INSTALL_CLEANUP"] == "1" and env["HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK"] == "1"


def test_node_main_rejects_bad_input():
    # Fails if: odd package names / unknown ops are executed
    m = node()

    def arg(p):
        return ["x", base64.b64encode(json.dumps(p).encode()).decode()]

    assert "invalid package name" in m.main(arg({"op": "plan", "pkg": "gh;id"}))["error"]
    assert "unknown op" in m.main(arg({"op": "uninstall", "pkg": "gh"}))["error"]
    # Bad input (not base64 / not JSON / no argument) still yields one error line, no traceback. Fails if: run_main misses these exceptions
    assert "error" in m.run_main(["x", "%%%not-base64"]) and "error" in m.run_main(["x"])
    assert "error" in m.run_main(["x", base64.b64encode(b"not json").decode()])
    for bad in (b"null", b"[]", b'"gh"'):                     # valid JSON but not an object: p.get raises AttributeError
        assert "error" in m.run_main(["x", base64.b64encode(bad).decode()])


# ---------------- brew update without migrations, ps scan right before start, hang = this brew only, log cleanup on Popen failure ----------------

def _update_run(after_formula="gh 2.102.0\nfoo 1.0\n", update_rc=0, seen=None, after_rc=0):
    """Fake rusty: plan gh; inventory is gh + foo before brew update, after_formula afterwards (after_rc≠0 = unreadable)."""
    state = {"updated": False}
    base = fake_sh({"list --formula --versions gh": (0, "gh 2.102.0", ""), "-axo": (0, "", ""), "deps gh": (0, "", ""),
                    "deps --installed gh": (0, "", ""), "list --formula -1": (0, "gh\nfoo\n", ""),
                    "outdated --json=v2": outdated(("gh", "2.102.0", "2.105.0"))}, [] if seen is None else seen)

    def run(argv, timeout=120, extra=None):
        if argv[1:2] == ["update"]:
            state["updated"] = True
            base(argv, timeout, extra)
            return update_rc, "", "boom" if update_rc else ""
        if argv[1:] == ["list", "--formula", "--versions"]:
            base(argv, timeout, extra)
            if not state["updated"]:
                return 0, "gh 2.102.0\nfoo 1.0\n", ""
            return after_rc, after_formula if after_rc == 0 else "", ""
        return base(argv, timeout, extra)
    return run


@pytest.mark.parametrize("after,update_rc,after_rc,want", [
    ("gh 2.102.0\nbar 1.0\n", 0, 0, ["formula bar: (none) → 1.0", "formula foo: 1.0 → (none)"]),   # rename migration foo → bar
    ("gh 2.102.0\nfoo 1.0\nfoo2 1.0\n", 1, 0, ["formula foo2"]),        # a failed update is compared too: half-done still goes to a human
    ("", 0, 1, ["cannot read the installed inventory"]),                      # unreadable after update = cannot confirm untouched
])
def test_node_plan_brew_update_that_changes_installed_stops_with_update_changed(after, update_rc, after_rc, want):
    # Fails if: brew update changed installed packages (rename migration / half-done failed update / unreadable
    # afterwards) and judging continues, returning "not upgraded"
    seen = []
    res = node().plan({"op": "plan", "pkg": "gh"}, run=_update_run(after, update_rc, seen, after_rc), brew="/b", links=NOFS)
    assert all(w in res["update_changed"] for w in want), res
    assert "plan_error" not in res and res["outdated"] is None
    assert not any(a[1:2] == ["outdated"] for a, _ in seen)               # stops there


def test_node_plan_inventory_covers_links_and_unreadable_before_update():
    # Fails if: only brew list is compared (missing same-version pkgconf reinstall / unlink, which only change links) /
    # update runs although the inventory was unreadable before it
    m = node()
    calls = {"n": 0}

    def links(d):
        calls["n"] += 1
        if d.endswith("/opt"):                                            # second opt read (after update) = keg moved to a new dir
            return {"pkgconf": "../Cellar/pkgconf/2.5.1@%d" % (11 if calls["n"] <= 2 else 12)}
        return {}
    res = m.plan({"op": "plan", "pkg": "gh"}, run=_update_run("gh 2.102.0\nfoo 1.0\n"), brew="/b", links=links)
    assert "opt/pkgconf: ../Cellar/pkgconf/2.5.1@11 → ../Cellar/pkgconf/2.5.1@12" in res["update_changed"]
    seen = []

    def bad(d):
        raise PermissionError("denied")
    res = m.plan({"op": "plan", "pkg": "gh"}, run=_update_run(seen=seen), brew="/b", links=bad)
    assert "brew update not run" in res["plan_error"] and not any(a[1:2] == ["update"] for a, _ in seen)
    assert m.inv_diff({"a": "1"}, {"a": "1"}) == ("", [])
    assert m.inv_diff({"formula foo": "1.0", "opt/foo": "x@1"}, {"formula bar": "1.0", "opt/bar": "y@2"})[1] == ["bar", "foo"]


def test_node_fs_links_reads_targets_and_inode(tmp_path):
    # Fails if: a missing link dir counts as unreadable / only the target is recorded without inode (missing
    # same-version reinstalls) / a dangling link raises
    m = node()
    assert m.fs_links(str(tmp_path / "nope")) == {}
    (tmp_path / "Cellar" / "gh" / "2.1").mkdir(parents=True)
    opt = tmp_path / "opt"
    opt.mkdir()
    (opt / "gh").symlink_to("../Cellar/gh/2.1")
    (opt / "gone").symlink_to("../Cellar/gone/1.0")
    got = m.fs_links(str(opt))
    assert got["gh"] == "../Cellar/gh/2.1@%d" % (tmp_path / "Cellar" / "gh" / "2.1").stat().st_ino
    assert got["gone"] == "../Cellar/gone/1.0@dangling"


def test_connector_update_changed_is_unknown_and_needs_human_without_apply(tmp_path):
    # Fails if: plan's brew update changed installed packages and the connector still judges already / applies /
    # records succeeded (host changed but "all fine") / no hold (a new request_id or package reruns update before Alex
    # checks, and reports a migrated version as already)
    p = {**plan(), "update_changed": "formula foo: 1.0 → (none); formula bar: (none) → 1.0", "update_touched": ["bar", "foo"]}
    r = Rusty(p, applied(), read("2.102.0"))
    ex = executor(tmp_path, r)
    out = go(ex, {"machine": "rusty", "package": "gh", "target": "2.102.0"})
    assert out.status == "unknown" and r.op_names() == ["plan", "read"]
    res = out.receipt.result
    assert res["action"] == "update_changed" and "formula foo" in res["changed"] and res["touched"] == ["bar", "foo"]
    assert out.receipt.verify["next"].startswith(f"{H.HUMAN} (rusty brew update changed installed packages)")
    assert "do not rerun" in out.receipt.verify["next"] and "whole-host hold" in out.receipt.verify["next"]
    h = held()
    assert list(h) == ["rusty|@brew-update"] and h["rusty|@brew-update"]["request_id"] == "upg-1"
    assert "formula foo" in h["rusty|@brew-update"]["why"]
    for pkg, rid in (("gh", "upg-2"), ("ripgrep", "upg-3")):             # blocked for a new request_id and another package, without even a read-back
        again = go(ex, {"machine": "rusty", "package": pkg}, rid=rid)
        assert again.status == "failed" and again.message.startswith(f"{H.HUMAN} (last plan's brew update")
        assert H.BREW_UPDATE in again.message
    assert r.op_names() == ["plan", "read"]
    assert H.release_held("rusty", H.BREW_UPDATE) is not None and held() == {}   # released after Alex checks


def test_connector_update_changed_hold_survives_readback_crash(tmp_path):
    # The whole-host hold is written in the handler right away. Fails if: it waits for verify, so a read-back exception skips it
    r = Rusty({**plan(), "update_changed": "opt/pkgconf:a@1 → a@2"}, applied(), {"error": "ssh dropped"})
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh"})
    assert out.status == "unknown" and "rusty|@brew-update" in held()


def test_connector_plan_transport_failure_after_update_is_unknown(tmp_path):
    # plan runs brew update: disconnect / timeout / unexpected script error after connecting = unknown whether and
    # what update changed -> unknown + whole-host hold; errors node detects itself (plan_error) = failed, no hold.
    # Fails if: plan is still called as read-only (transport failure -> failed, rerunnable with a new request_id) /
    # unknown without a hold (another package reruns update) / plan_error treated as unknown
    def dropped(argv, input=None, timeout=60):
        return 255, "", "Connection to rusty closed by remote host."
    ex = executor(tmp_path, dropped)
    out = go(ex, {"machine": "rusty", "package": "gh"})
    assert out.status == "unknown", out.as_dict()
    assert "plan result unknown" in held()["rusty|@brew-update"]["why"]
    r = Rusty(plan(), applied(), read())
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "ripgrep"}, rid="upg-2")
    assert out.status == "failed" and H.HUMAN in out.message and r.ops == []
    H.release_held("rusty", H.BREW_UPDATE)
    r = Rusty({"plan_error": "brew update failed (rc=1): network down"})
    out = go(executor(tmp_path / "b", r), {"machine": "rusty", "package": "gh"})
    assert out.status == "failed" and "brew update failed" in out.message and held() == {}
    # server's apt is unaffected by rusty's whole-host hold
    assert H._hkey("rusty", H.BREW_UPDATE) == "rusty|@brew-update" and not H.PKG_RE.match(H.BREW_UPDATE)


def test_node_plan_update_timeout_is_unknown_and_target_reread():
    # Fails if: a brew update timeout (children may still run) returns plan_error (retryable) / the target's opt is
    # switched between the first version read and the inventory, and judging continues because both inventories match
    res = node().plan({"op": "plan", "pkg": "gh"}, run=_update_run("gh 2.102.0\nfoo 1.0\n", update_rc=124), brew="/b", links=NOFS)
    assert "timed out" in res["error"] and "plan_error" not in res
    m = node()
    reads = iter(["../Cellar/gh/2.102.0", "../Cellar/gh/1.9.0"])
    run = _update_run("gh 2.102.0\nfoo 1.0\n")
    base_run = run

    def run2(argv, timeout=120, extra=None):
        if argv[1:4] == ["list", "--formula", "--versions"] and argv[4:] == ["gh"]:
            return 0, "gh 2.102.0 1.9.0", ""
        return base_run(argv, timeout, extra)
    res = m.plan({"op": "plan", "pkg": "gh"}, run=run2, brew="/b", links=NOFS, readlink=lambda p: next(reads))
    assert "installed version of gh changed" in res["plan_error"]


def test_node_apply_ps_scan_is_right_before_start(tmp_path, monkeypatch):
    # Fails if: the process scan runs before the in-use checks -- a brew started during those seconds (swscan /
    # concurrent request) is missed and the upgrade starts
    m = node()
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    order, started = [], {"other": False}
    busy = [{"pkgs": ["gh"], "cmd": ["pgrep", "-x", "gh-dash"], "why": "t"}]
    base = fake_sh({"deps": (0, "", ""), "list --formula -1": (0, "gh\n", ""), "list --formula --versions gh": (0, "gh 2.102.0", ""),
                    "outdated --json=v2": outdated(("gh", "2.102.0", "2.105.0"))}, [])

    def run(argv, timeout=120, extra=None):
        order.append(argv[0] if argv[0] in ("ps", "pgrep") else "brew " + argv[1])
        if argv[0] == "pgrep":                                            # another brew starts during the in-use check
            started["other"] = True
            return 1, "", ""
        if argv[0] == "ps":
            return 0, ("  9 1 0:01 ruby /opt/homebrew/Library/Homebrew/brew.rb upgrade tmux\n" if started["other"] else ""), ""
        return base(argv, timeout, extra)
    called = []
    res = m.apply({"op": "apply", "pkg": "gh", "expect": {"gh": "2.105.0"}, "busy": busy},
                  popen=lambda argv, **kw: called.append(argv), brew="/b", run=run)
    assert "another brew is running" in res["changed"] and called == []
    assert order.index("ps") > order.index("pgrep")
    assert order[order.index("ps") + 1:] == ["brew list"]                 # after ps only the read-back for the refusal remains


@pytest.mark.parametrize("ps,hang", [
    # another brew's (swscan, pid 5000) sandbox process alive 11 min: not this run, not hung
    ("  5000 1 11:00 ruby .../Homebrew/brew.rb upgrade tmux\n  5001 5000 11:00 ruby sandbox_operation.rb extract\n"
     "  4100 1 11:03 ruby .../Homebrew/brew.rb upgrade gh\n", False),
    # this brew's grandchild (via sandbox-exec; a new session does not break the ppid chain) alive 6 min: hung
    ("  4100 1 11:03 ruby .../Homebrew/brew.rb upgrade gh\n  4300 4100 06:01 sandbox-exec -f x\n"
     "  4301 4300 06:00 ruby sandbox_operation.rb extract\n", True),
    # this run's sandbox process only 20 s old: normal extraction
    ("  4100 1 11:03 ruby .../Homebrew/brew.rb upgrade gh\n  4301 4100 00:20 ruby sandbox_operation.rb extract\n", False),
])
def test_node_apply_hang_only_counts_this_brews_process_tree(tmp_path, monkeypatch, ps, hang):
    # Fails if: any sandbox_operation.rb alive >= 5 min on the host counts as this run's hang (leading a human to kill
    # another job) / this run's grandchild is not recognized
    m = node()
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    outs = ["", ps]
    base = fake_sh({"deps": (0, "", ""), "list --formula -1": (0, "gh\n", ""), "list --formula --versions gh": (0, "gh 2.102.0", ""),
                    "outdated --json=v2": outdated(("gh", "2.102.0", "2.105.0"))}, [])
    run = lambda argv, timeout=120, extra=None: (0, outs.pop(0), "") if argv[0] == "ps" else base(argv, timeout, extra)
    res = m.apply({"op": "apply", "pkg": "gh", "expect": {"gh": "2.105.0"}, "timeout": 30},
                  popen=lambda argv, **kw: FakeProc(kw["stdout"], "==> Pouring\n", None, pid=4100), brew="/b", run=run)
    assert res["timed_out"] and res["hang"] is hang and res["running"]
    assert m.tree_hang("4100 1 0:01 x\n4100 4100 06:00 sandbox_operation.rb\n", 4100) in (True, False)   # a self-loop does not loop forever


@pytest.mark.parametrize("exc,raises", [(FileNotFoundError("no brew"), False), (RuntimeError("boom"), True)])
def test_node_apply_popen_failure_removes_temp_log(tmp_path, monkeypatch, exc, raises):
    # Fails if: the temp log stays in /tmp when Popen raises / a fork-exec failure (brew never started) counts as unknown
    m = node()
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    run = fake_sh({"-axo": (0, "", ""), "deps": (0, "", ""), "list --formula -1": (0, "gh\n", ""),
                   "list --formula --versions gh": (0, "gh 2.102.0", ""), "outdated --json=v2": outdated(("gh", "2.102.0", "2.105.0"))}, [])

    def popen(argv, **kw):
        raise exc
    if raises:
        with pytest.raises(RuntimeError):
            m.apply({"op": "apply", "pkg": "gh", "expect": {"gh": "2.105.0"}}, popen=popen, brew="/b", run=run)
    else:
        res = m.apply({"op": "apply", "pkg": "gh", "expect": {"gh": "2.105.0"}}, popen=popen, brew="/b", run=run)
        assert "failed to start brew upgrade" in res["changed"] and "nothing done" in res["changed"]
    assert list(tmp_path.iterdir()) == []


def test_connector_hang_guidance_names_this_brews_pid(tmp_path):
    # Fails if: the hang handoff's killtree guidance lacks this brew's pid (a human might kill another brew)
    r = Rusty(plan(), {**applied(timed_out=True, hang=True, after="2.102.0", tail="==> Verifying\n"), "pid": 4100},
              read("2.102.0"))
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh"})
    assert out.status == "unknown" and "killtree 4100" in out.receipt.result["needs_human"]
    assert "killtree <brew pid>" in H.needs_human("", hang=True)


def test_node_apply_dependency_link_rechecked_after_ps_scan(tmp_path, monkeypatch):
    # The last dependency keg re-check must come after ps -- a brew that starts between the re-check and ps, switches
    # opt to 1.5.0 and exits is invisible to ps; only a link check after ps catches it. Fails if: the re-check comes
    # before ps and passes on the stale in-use version
    m = node()
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    state = {"switched": False}
    out = json.dumps({"formulae": [{"name": "ffmpeg", "installed_versions": ["8.1.2"], "current_version": "8.1.3"},
                                   {"name": "libfoo", "installed_versions": ["1.5.0", "2.0.0"], "current_version": "2.1.0"}],
                      "casks": []})
    base = fake_sh({"outdated --json=v2": (1, out, ""), "deps ffmpeg": (0, "libfoo\n", ""), "deps --installed ffmpeg": (0, "", ""),
                    "list --formula -1": (0, "ffmpeg\nlibfoo\n", ""), "list --": (0, "", "")}, [])

    def run(argv, timeout=120, extra=None):
        if argv[0] == "ps":                                               # that brew switched the link and exited: absent from ps
            state["switched"] = True
            return 0, "", ""
        return base(argv, timeout, extra)
    called = []
    res = m.apply({"op": "apply", "pkg": "ffmpeg", "expect": {"ffmpeg": "8.1.3", "libfoo": "2.1.0"}, "expect_new": [],
                   "expect_kegs": {"libfoo": {"active": "2.0.0", "installed": ["1.5.0", "2.0.0"]}}},
                  popen=lambda argv, **kw: called.append(argv), brew="/opt/homebrew/bin/brew", run=run,
                  resolve=lambda q: "/opt/homebrew/Cellar/libfoo/" + ("1.5.0" if state["switched"] else "2.0.0"))
    assert "dependency in-use keg changed right before start (libfoo)" in res["changed"] and called == []


def test_node_apply_close_error_after_start_is_not_reported_as_not_done(tmp_path, monkeypatch):
    # Closing the log fd fails after brew started: ⛔ must not return "nothing done" (the connector would drop the
    # hold), ⛔ must not delete the log. Fails if: Popen and close share one try, so close's OSError counts as a start failure
    m = node()
    monkeypatch.setattr(m.tempfile, "tempdir", str(tmp_path))
    real_close = m.os.close

    def bad_close(fd):
        real_close(fd)
        raise OSError("EIO on close")
    monkeypatch.setattr(m.os, "close", bad_close)
    run = fake_sh({"-axo": (0, "", ""), "deps": (0, "", ""), "list --formula -1": (0, "gh\n", ""),
                   "list --formula --versions gh": (0, "gh 2.105.0", ""), "outdated --json=v2": outdated(("gh", "2.102.0", "2.105.0"))}, [])
    res = m.apply({"op": "apply", "pkg": "gh", "expect": {"gh": "2.105.0"}},
                  popen=lambda argv, **kw: FakeProc(kw["stdout"], "==> Upgrading gh\n", 0), brew="/b", run=run)
    assert "changed" not in res and res["rc"] == 0 and "Upgrading gh" in res["log_tail"]


def test_connector_hang_guidance_checks_pid_is_still_brew_before_kill(tmp_path):
    # The receipt's pid may have been reused (even by a later brew upgrade). Fails if: the guidance goes straight to
    # killtree <pid> / only checks a generic brew.rb upgrade string, not start time and package
    text = H.needs_human("", hang=True, pid=4100, started="2026-12-04 01:09:00", pkg="gh")
    assert text.index("ps -o lstart=,command= -p 4100") < text.index("killtree 4100") and "reused" in text
    assert "2026-12-04 01:09:00" in text and "upgrade … gh" in text
    r = Rusty(plan(), {**applied(timed_out=True, hang=True, after="2.102.0", tail="x"), "pid": 4100,
                       "started": "2026-12-04 01:09:00"}, read("2.102.0"))
    out = go(executor(tmp_path, r), {"machine": "rusty", "package": "gh"})
    assert "start time ≈ 2026-12-04 01:09:00" in out.receipt.result["needs_human"]
