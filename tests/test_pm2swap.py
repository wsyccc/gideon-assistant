# -*- coding: utf-8 -*-
"""Graph that swaps the pm2 daemon to a new Node. All fake IO; real pm2 / ps / systemctl / network untouched.
Each comment says which change turns it red. Asserted report / push texts are Chinese by design."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path

import pytest

from gideon.dev import pm2lock
from gideon.dev import pm2swap as P

CFG = {"swap_timeout_s": 240, "verify_s": 30, "settle_s": 5, "lock_wait_s": 1, "retry_after_s": 21600, "max_fails": 2, "keep_archives": 2,
       "host": {"server": {"method": "systemd-user", "unit": "pm2-alex.service"}, "friday": {"method": "pm2-update", "window": [3, 6]}}}


def raw(name, pid, status="online", restarts=0, path="/home/alex/Personal/Gideon/x.py", pm_id=None, ns="default"):
    return {"name": name, "pid": pid, "pm_id": pm_id if pm_id is not None else (abs(hash(name)) % 90 + 1),
            "pm2_env": {"status": status, "restart_time": restarts, "pm_exec_path": path, "args": [], "namespace": ns}}


class FakeIO:
    """A play-acting pm2 world. scenario: ok / dead (daemon doesn't come up after swap, only resurrect brings it back) / broken_target (target node won't start, only old node works) /
    missing (one service gone after swap, restart saves it) / unrecoverable / flapping (service pid keeps changing)."""

    def __init__(self, scenario="ok", host="server", hour=4, daemon_ver="26.13.1", target_ver="26.14.0", pm2_ver="7.1.4", jlist_ok=True,
                 archive_ok=True, apps=None):
        self.host, self.scenario, self._hour, self.t = host, scenario, hour, 1_000_000.0
        self.daemon_ver, self.target_ver, self.pm2_ver, self.jlist_ok, self.archive_ok = daemon_ver, target_ver, pm2_ver, jlist_ok, archive_ok
        self.alive, self.node_on = True, daemon_ver
        self.apps = apps if apps is not None else [raw("bark", 10), raw("mcp", 11), raw("stopped-one", 0, "stopped")]
        self.calls: list = []
        self.swapped = False

    # clock
    def now(self): return self.t
    def clock(self): return self.t
    def sleep(self, s): self.t += s; self._tick()
    def hour(self): return self._hour
    def refresh(self): self.calls.append("refresh")
    def method(self): return CFG["host"].get(self.host, {}).get("method", "")
    def window(self): return CFG["host"].get(self.host, {}).get("window")

    def _tick(self):
        if self.scenario == "flapping" and self.swapped:
            for a in self.apps:
                if a["pm2_env"]["status"] == "online":
                    a["pid"] += 1

    # facts
    def daemon(self):
        return {"pid": 1, "pm2_ver": self.pm2_ver, "node_ver": self.node_on, "home": "/h/.pm2", "exe": f"/n/{self.node_on}/bin/node"} if self.alive else None

    def target(self):
        return {"node": "/n/t/bin/node", "prefix": "/n/t", "version": self.target_ver, "pm2_js": "/n/t/js", "pm2_ver": self.pm2_ver}

    def jlist(self):
        self.calls.append("jlist")
        return json.loads(json.dumps(self.apps)) if self.alive and self.jlist_ok else None

    def archive(self, dest, apps, save):
        self.calls.append(("archive", save))
        if not self.archive_ok:
            return False, "pm2 save rc=1", []
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "dump.pm2").write_text("[]")
        return True, "", [a["name"] for a in apps]

    def prune_archives(self, root, keep): self.calls.append(("prune", keep))

    def swap(self, timeout):
        self.calls.append(("swap", timeout))
        self.swapped = True
        if self.scenario == "dead":
            self.alive = False
            for a in self.apps:
                a["pid"], a["pm2_env"]["status"] = 0, "stopped"
        elif self.scenario in ("broken_target", "unrecoverable"):
            self.alive = False
        else:
            self.node_on = self.target_ver
            if self.scenario == "missing":
                self.apps = [a for a in self.apps if a["name"] != "mcp"]
        return 0, "restarted"

    def recover(self, arch, want, via):
        self.calls.append(("recover", via))
        if self.scenario == "unrecoverable":
            return ["resurrect rc=1"]
        if self.scenario == "broken_target" and via == "target":
            return ["resurrect rc=1"]
        self.alive, self.node_on = True, (self.target_ver if via == "target" else self.daemon_ver)
        for n in want:
            for a in self.apps:
                if a["name"] == n:
                    a["pid"], a["pm2_env"]["status"] = 70 + len(n), "online"
            if not any(a["name"] == n for a in self.apps):
                self.apps.append(raw(n, 90))
        return ["resurrect rc=0"]


class Lock:
    """Fake pm2 mutation lock: records whether swap happened inside it."""

    def __init__(self, got=True): self.got, self.inside = got, False

    @contextlib.contextmanager
    def __call__(self, wait_s=None, why=""):
        self.inside = True
        try:
            yield self.got
        finally:
            self.inside = False


def run(io, tmp_path, lock=None, push=None, **kw):
    pushed = []
    res = P.run_swap(io, CFG, tmp_path, lock=lock or Lock(), push=push or (lambda *a: pushed.append(a) or "succeeded"), out=lambda *_: None, **kw)
    return res, pushed


# ---- criteria ----
def facts(**kw):
    f = {"host": "server", "method": "systemd-user", "window": None,
         "daemon": {"pid": 1, "pm2_ver": "7.1.4", "node_ver": "26.13.1"},
         "target": {"version": "26.14.0", "prefix": "/n/t", "pm2_ver": "7.1.4"}}
    f.update(kw)
    return f


@pytest.mark.parametrize("patch,code", [
    ({}, "swap"),
    ({"method": ""}, "no_pm2"),
    ({"daemon": None}, "no_daemon"),
    ({"target": None}, "blocked"),
    ({"daemon": {"pid": 1, "pm2_ver": "7.1.4", "node_ver": "26.14.0"}}, "ok"),
    ({"daemon": {"pid": 1, "pm2_ver": "7.1.4", "node_ver": ""}}, "blocked"),
    ({"daemon": {"pid": 1, "pm2_ver": "7.1.4", "node_ver": "24.22.1"}}, "human"),
    ({"target": {"version": "26.14.0", "prefix": "/n/t", "pm2_ver": ""}}, "blocked"),
    ({"target": {"version": "26.14.0", "prefix": "/n/t", "pm2_ver": "7.0.4"}}, "blocked"),
    ({"window": [3, 6]}, "window"),
])
def test_decide_table(patch, code):
    # Red if: it acts although target node lacks pm2 / pm2 is older than the daemon / major version changed / outside the window; or swaps when already aligned
    assert P.decide(facts(**patch), CFG, {}, 12, 0)["code"] == code


def test_decide_window_allows_inside_hours_and_cooldown_then_give_up():
    # Red if: no swap inside the window; retries during cooldown after failure; still tries after max_fails in a row
    assert P.decide(facts(window=[3, 6]), CFG, {}, 4, 0)["code"] == "swap"
    key = "26.13.1->26.14.0"
    st = {"tries": {key: {"fails": 1, "last_fail": 1000}}}
    assert P.decide(facts(), CFG, st, 4, 1000 + 3600)["code"] == "cooldown"
    assert P.decide(facts(), CFG, st, 4, 1000 + 7 * 3600)["code"] == "swap"
    st = {"tries": {key: {"fails": 2, "last_fail": 1000}}}
    assert P.decide(facts(), CFG, st, 4, 1000 + 99 * 3600)["code"] == "gave_up"


def test_missing_and_stable_helpers():
    # Red if: an unreadable process table counts as empty (all should count as not read); one instance missing doesn't count; changing pid counts as stable
    want = {"a": 2, "b": 1}
    on = P.summarize_apps([raw("a", 1), raw("a", 2), raw("b", 3)])
    assert P.missing(want, on) == []
    assert P.missing(want, P.summarize_apps([raw("a", 1), raw("b", 3)])) == ["a"]
    assert P.missing(want, None) == ["a", "b"]
    again = P.summarize_apps([raw("a", 1), raw("a", 2), raw("b", 9)])
    assert not P.stable(on, again, want) and P.stable(on, on, want)
    assert not P.stable(on, P.summarize_apps([raw("a", 1, restarts=1), raw("a", 2), raw("b", 3)]), want)


def test_parse_jlist_survives_warning_lines_and_garbage():
    # Red if: pm2 printing a warning before the JSON ("In-memory PM2 is out-dated") makes the process table unreadable
    text = "[PM2] In-memory PM2 is out-dated, do: pm2 update\n" + json.dumps([raw("a", 1)])
    assert P.parse_jlist(text)[0]["name"] == "a"
    assert P.parse_jlist("no json") is None and P.parse_jlist("[1,") is None


# ---- one tick ----
def test_happy_path_archives_before_swap_inside_lock_and_reads_back_each_service(tmp_path):
    # Red if: no dump saved before swapping / swap outside the pm2 lock / success reported without reading each back
    io, lock = FakeIO(), Lock()
    order = []
    orig_swap = io.swap
    io.swap = lambda t: (order.append(("swap", lock.inside)), orig_swap(t))[1]
    orig_arch = io.archive
    io.archive = lambda *a, **k: (order.append(("archive", lock.inside)), orig_arch(*a, **k))[1]
    res, pushed = run(io, tmp_path, lock=lock)
    assert res["status"] == "swapped" and res["from"] == "26.13.1" and res["to"] == "26.14.0"
    assert order == [("archive", True), ("swap", True)]            # archive precedes swap, both under the lock
    assert ("archive", True) in io.calls and any(c == ("swap", 240) for c in io.calls)   # save only with online services; swap step has a hard timeout
    assert "2 个在线服务" in res["detail"] and pushed == []         # success isn't DMed, only in the daily report
    st = json.loads((tmp_path / "pm2swap.json").read_text())
    assert st["last"]["status"] == "swapped" and not st.get("tries")
    ev = [json.loads(x) for x in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert ev[-1]["type"] == "pm2swap" and ev[-1]["status"] == "swapped"


def test_nothing_to_do_does_not_take_the_lock_or_touch_pm2(tmp_path):
    # Red if: every aligned tick also takes the pm2 mutation lock / calls jlist / save (contends with others, bothers the daemon)
    io, lock = FakeIO(daemon_ver="26.14.0"), Lock()
    called = []
    lock2 = lambda *a, **k: called.append(1) or lock(*a, **k)
    res, _ = run(io, tmp_path, lock=lock2)
    assert res["status"] == "ok" and not called and "jlist" not in io.calls
    assert not (tmp_path / "events.jsonl").exists()                # nothing happened, no event written


def test_observe_mode_records_would_swap_without_any_effect(tmp_path):
    # Red if: observe mode (act=False) still archives / swaps / locks / DMs
    io, lock = FakeIO(), Lock()
    called = []
    res, pushed = run(io, tmp_path, lock=lambda *a, **k: called.append(1) or lock(*a, **k), act=False)
    assert res["status"] == "would_swap" and not called and pushed == []
    assert not any(isinstance(c, tuple) and c[0] in ("archive", "swap") for c in io.calls)
    # the same event is recorded only once a day
    run(io, tmp_path, act=False)
    assert len((tmp_path / "events.jsonl").read_text().splitlines()) == 1


def test_jlist_unreadable_or_archive_failure_means_no_effect(tmp_path):
    # Red if: an unreadable process table is taken as empty and it swaps on (restores from a stale dump, misses services); continues after save / archive failure
    io = FakeIO(jlist_ok=False)
    res, _ = run(io, tmp_path)
    assert res["status"] == "skipped" and "jlist" in res["detail"] and not io.swapped
    io = FakeIO(archive_ok=False)
    res, _ = run(io, tmp_path)
    assert res["status"] == "skipped" and "存档失败" in res["detail"] and not io.swapped
    st = json.loads((tmp_path / "pm2swap.json").read_text())
    assert not st.get("tries")                                     # nothing done = not a failure, retry next tick


def test_empty_table_swaps_without_save(tmp_path):
    # Red if: pm2 save with an empty process table (an empty dump wipes the table)
    io = FakeIO(apps=[])
    res, _ = run(io, tmp_path)
    assert res["status"] == "swapped" and ("archive", False) in io.calls and ("archive", True) not in io.calls


def test_lock_busy_or_unopenable_means_no_swap(tmp_path):
    # Red if: swaps although the pm2 lock can't be taken / lock file can't be opened (acting at the same time as dev-harness)
    io = FakeIO()
    res, _ = run(io, tmp_path, lock=Lock(got=False))
    assert res["status"] == "busy" and pm2lock.BUSY_TEXT in res["detail"] and not io.swapped

    def boom(*a, **k):
        raise pm2lock.LockError("cannot open")
    res, _ = run(FakeIO(), tmp_path, lock=boom)
    assert res["status"] == "skipped" and "没动手" in res["detail"]


def test_service_missing_after_swap_is_recovered_from_archive(tmp_path):
    # Red if: success reported with a service missing after swap; or the archive isn't used to recover
    io = FakeIO("missing")
    res, pushed = run(io, tmp_path)
    assert ("recover", "target") in io.calls and res["status"] == "swapped" and "存档恢复" in res["detail"]
    assert pushed == []


def test_daemon_dead_after_swap_is_resurrected_on_target(tmp_path):
    # Red if: nobody starts the daemon when it doesn't come up after swap (all services down)
    io = FakeIO("dead")
    res, _ = run(io, tmp_path)
    assert res["status"] == "swapped" and io.daemon()["node_ver"] == "26.14.0"


def test_target_node_broken_falls_back_to_previous_node_and_says_so(tmp_path):
    # Red if: target node won't start yet it doesn't fall back to the old node, services stay down; or back on old node it reports "swapped"
    io = FakeIO("broken_target")
    res, pushed = run(io, tmp_path)
    assert [c for c in io.calls if isinstance(c, tuple) and c[0] == "recover"] == [("recover", "target"), ("recover", "previous")]
    assert ("recover", "previous") in io.calls
    assert res["status"] == "recovered" and "previous" in res["detail"]
    assert len(pushed) == 1 and pushed[0][2] == "shared.ops" and "没成" in pushed[0][0]
    st = json.loads((tmp_path / "pm2swap.json").read_text())
    assert st["tries"]["26.13.1->26.14.0"]["fails"] == 1


def test_unrecoverable_is_failed_alerts_once_then_cools_down_then_gives_up(tmp_path):
    # Red if: unrecoverable yet reports fine; repeated DMs every tick; auto-swaps again during cooldown / after repeated failures
    io = FakeIO("unrecoverable")
    res, pushed = run(io, tmp_path)
    assert res["status"] == "failed" and "存档在" in res["detail"] and len(pushed) == 1
    io2 = FakeIO()                                                 # next tick: service world back to normal, but same old→new still cooling
    res, _ = run(io2, tmp_path)
    assert res["status"] == "cooldown" and not io2.swapped
    st = json.loads((tmp_path / "pm2swap.json").read_text())
    st["tries"]["26.13.1->26.14.0"]["last_fail"] -= 7 * 3600
    (tmp_path / "pm2swap.json").write_text(json.dumps(st))
    io3 = FakeIO("unrecoverable")
    res, pushed3 = run(io3, tmp_path)                              # cooldown over, try again, fails again → 2nd time
    assert res["status"] == "failed" and pushed3 == []             # the same key alerts only once
    st = json.loads((tmp_path / "pm2swap.json").read_text())
    st["tries"]["26.13.1->26.14.0"]["last_fail"] -= 7 * 3600
    (tmp_path / "pm2swap.json").write_text(json.dumps(st))
    res, _ = run(FakeIO(), tmp_path)
    assert res["status"] == "gave_up"


def test_flapping_services_are_not_called_stable(tmp_path):
    # Red if: pid keeps changing after swap (crash loop) yet counts as read back (checked online only once)
    io = FakeIO("flapping")
    res, _ = run(io, tmp_path)
    assert res["status"] == "failed" and "复看" in res["detail"]


def test_major_change_alerts_once_and_never_swaps(tmp_path):
    # Red if: auto-swaps even when node's major version changed (native modules may be incompatible); or DMs every tick
    io = FakeIO(daemon_ver="24.22.1")
    res, pushed = run(io, tmp_path)
    assert res["status"] == "human" and not io.swapped and len(pushed) == 1
    res, pushed = run(FakeIO(daemon_ver="24.22.1"), tmp_path)
    assert pushed == []


def test_window_blocks_swap_outside_hours(tmp_path):
    # Red if: friday swaps the daemon in the daytime too (local model in use)
    io = FakeIO(host="friday", hour=14)
    res, _ = run(io, tmp_path)
    assert res["status"] == "window" and not io.swapped
    res, _ = run(FakeIO(host="friday", hour=4), tmp_path)
    assert res["status"] == "swapped"


def test_archives_are_pruned_to_keep(tmp_path):
    # Red if: archives only grow
    io = FakeIO()
    run(io, tmp_path)
    assert ("prune", 2) in io.calls


# ---- RealIO: argv / env / reading ----
class Recorder:
    def __init__(self, replies=None): self.calls, self.replies = [], replies or {}

    def __call__(self, argv, timeout, env=None):
        self.calls.append((list(argv), timeout, dict(env or {})))
        for k, v in self.replies.items():
            if k in " ".join(argv):
                return v
        return 0, ""


def tree(tmp_path):
    prefix = tmp_path / ".nvm/versions/node/v26.14.0"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "lib/node_modules/pm2/bin").mkdir(parents=True)
    (prefix / "bin/node").write_text("")
    (prefix / "lib/node_modules/pm2/bin/pm2").write_text("")
    (prefix / "lib/node_modules/pm2/package.json").write_text('{"version": "7.1.4"}')
    link = tmp_path / ".local/bin/node"
    link.parent.mkdir(parents=True)
    link.symlink_to(prefix / "bin/node")
    return prefix, link


def test_realio_target_follows_the_symlink_and_reads_pm2_version(tmp_path):
    # Red if: target node ignores the real target of the ~/.local/bin/node symlink (the truth after upgrade); still thinks it can swap when pm2's version is unreadable
    prefix, link = tree(tmp_path)
    io = P.RealIO("server", CFG, home=tmp_path / "pm2", node_link=str(link), run=Recorder())
    t = io.target()
    assert t["version"] == "26.14.0" and t["pm2_ver"] == "7.1.4" and t["pm2_js"].endswith("pm2/bin/pm2")
    link.unlink()
    io.refresh()
    assert io.target() is None


def test_realio_daemon_reads_title_and_version_and_rejects_stale_pid(tmp_path):
    # Red if: a stale pid file / pid reused by another process is taken as the daemon (swaps the wrong process)
    home = tmp_path / "pm2"
    home.mkdir()
    (home / "pm2.pid").write_text(str(os.getpid()))
    ok = Recorder({"-o args=": (0, f"PM2 v7.1.4: God Daemon ({home})\n")})
    io = P.RealIO("server", CFG, home=home, run=ok)
    io._exe = lambda pid: "/home/alex/.nvm/versions/node/v26.13.1/bin/node"
    d = io.daemon()
    assert d["node_ver"] == "26.13.1" and d["pm2_ver"] == "7.1.4" and d["pid"] == os.getpid()
    other = Recorder({"-o args=": (0, "/usr/bin/vim x\n")})
    assert P.RealIO("server", CFG, home=home, run=other).daemon() is None
    (home / "pm2.pid").write_text("2147483000")
    assert P.RealIO("server", CFG, home=home, run=ok).daemon() is None


def test_realio_swap_commands_systemd_needs_runtime_dir_and_pm2_update_uses_target_node(tmp_path):
    # Red if: without XDG_RUNTIME_DIR in cron / timers systemctl --user fails; pm2 update uses whatever node is on PATH
    prefix, link = tree(tmp_path)
    rec = Recorder()
    io = P.RealIO("server", CFG, home=tmp_path / "pm2", node_link=str(link), run=rec)
    io.swap(77)
    argv, tmo, env = rec.calls[-1]
    assert argv == ["systemctl", "--user", "restart", "pm2-alex.service"] and tmo == 77
    assert env["XDG_RUNTIME_DIR"] == f"/run/user/{os.getuid()}" and env["DBUS_SESSION_BUS_ADDRESS"].endswith("/bus")
    io2 = P.RealIO("friday", CFG, home=tmp_path / "pm2", node_link=str(link), run=rec)
    io2.swap(88)
    argv, tmo, env = rec.calls[-1]
    assert argv[0].endswith("v26.14.0/bin/node") and argv[1].endswith("pm2/bin/pm2") and argv[2] == "update"
    assert env["PATH"].startswith(str(prefix / "bin")) and env["PM2_HOME"] == str(tmp_path / "pm2")


def test_realio_never_issues_kill_or_delete_and_restarts_only_missing_names(tmp_path):
    # Red if: recovery pm2 kill / delete hits other services; or healthy services are restarted too
    prefix, link = tree(tmp_path)
    home = tmp_path / "pm2"
    home.mkdir()
    (home / "pm2.pid").write_text(str(os.getpid()))
    jl = json.dumps([raw("bark", 10, pm_id=3), raw("mcp", 0, "errored", pm_id=7), raw("mcp", 11, pm_id=8)])
    rec = Recorder({"-o args=": (0, f"PM2 v7.1.4: God Daemon ({home})\n"), "jlist": (0, jl)})
    io = P.RealIO("friday", CFG, home=home, node_link=str(link), run=rec)
    io._exe = lambda pid: str(prefix / "bin/node")
    steps = io.recover(str(tmp_path / "arch"), {"bark": 1, "mcp": 2, "gone": 1}, "target")
    cmds = [" ".join(c[0]) for c in rec.calls]
    # restart only the offline instance by pm_id; the online same-name copy (id 8) and other services (id 3) untouched, ⛔ by name
    assert any(c.endswith("pm2 restart 7") for c in cmds) and not any(c.endswith(("restart 8", "restart 3", "restart mcp")) for c in cmds)
    assert not any(w in c.split() for c in cmds for w in ("kill", "delete", "stop"))
    assert any("gone" in s and "需人看" in s for s in steps)


def test_realio_jlist_does_not_start_a_daemon_when_none_is_running(tmp_path):
    # Red if: pm2 jlist is called with no daemon (spawns one with an empty table, clobbering what's to be recovered)
    prefix, link = tree(tmp_path)
    rec = Recorder()
    io = P.RealIO("server", CFG, home=tmp_path / "pm2", node_link=str(link), run=rec)
    assert io.jlist() is None and not any("jlist" in " ".join(c[0]) for c in rec.calls)


def test_mermaid_matches_design_doc():
    # Red if: graph edges change and the doc doesn't (doc mermaid vs code)
    from gideon.adapters import flowgraph as FG
    app = P.Pm2Swap(FakeIO(), CFG, Path("/x")).build()
    doc = Path(__file__).resolve().parents[1] / "docs/design/procguard.md"
    assert FG.doc_problem(app, doc, "pm2-swap") is None


def test_every_branch_of_the_graph_is_walked_by_some_scenario(tmp_path):
    # Red if: some graph path (archive failure / verify failure → recover / observe tick) has no scenario = a graph change goes unnoticed
    from gideon.adapters import flowgraph as FG
    seen = set()
    for scenario, kw in (("ok", {}), ("missing", {}), ("ok", {"archive_ok": False}), ("ok", {"jlist_ok": False})):
        io = FakeIO(scenario, **kw)
        g = P.Pm2Swap(io, CFG, tmp_path / scenario)
        _, walk = FG.trace(g.build(), {})
        seen |= {(a, b) for a, b in zip(walk, walk[1:])}
    assert {("observe", "archive"), ("archive", "swap"), ("archive", "record"), ("swap", "verify"), ("verify", "record"), ("verify", "recover"),
            ("recover", "record")} <= seen


# ---- hardening after review round 1 ----
def test_alert_not_delivered_is_retried_next_tick_even_when_versions_now_match(tmp_path):
    # Red if: the DM for the failing tick didn't go out (push raised) and next tick the versions match (ok) so the alert is lost → nobody knows recovery failed
    calls = []

    def flaky(*a):
        calls.append(a)
        if len(calls) == 1:
            raise RuntimeError("down")
        return "succeeded"

    res, _ = run(FakeIO("unrecoverable"), tmp_path, push=flaky)
    assert res["status"] == "failed" and len(calls) == 1
    res, _ = run(FakeIO(daemon_ver="26.14.0"), tmp_path, push=flaky)      # versions already match = ok
    assert res["status"] == "ok" and len(calls) == 2                       # re-pushed
    run(FakeIO(daemon_ver="26.14.0"), tmp_path, push=flaky)
    assert len(calls) == 2                                                 # once delivered, no more


def test_akey_namespaces_and_covers_counts_instances():
    # Red if: same-named services in different namespaces count as one; fewer copies in the dump count as complete
    a = {"name": "bark", "namespace": "company"}
    assert P.akey({"name": "bark"}) == "bark" and P.akey(a) == "company/bark"
    assert P.covers(["bark", "bark"], {"bark": 2}) == [] and P.covers(["bark"], {"bark": 2}) == ["bark"]
    assert P.covers(["bark"], {"company/bark": 1}) == ["company/bark"]
    # pm2 save writes one entry per process (each cluster entry carries the same instances): count entries, ⛔ don't multiply by instances (a partial dump would look complete)
    assert P.dump_keys([{"name": "x", "exec_mode": "cluster_mode", "instances": 2}, {"name": "x", "exec_mode": "cluster_mode", "instances": 2}, {"name": "y"}, "junk"]) == ["x", "x", "y"]
    assert P.dump_keys([{"name": "x", "exec_mode": "cluster_mode", "instances": 4}]) == ["x"]
    assert P.online_counts(P.summarize_apps([
        {"name": "bark", "pid": 3, "pm2_env": {"status": "online", "namespace": "company"}},
        {"name": "bark", "pid": 4, "pm2_env": {"status": "online"}}])) == {"company/bark": 1, "bark": 1}


def test_event_ts_is_float_seconds(tmp_path):
    # Red if: event time truncated to whole seconds, the daily report cursor (float) misses / repeats events in the same second
    io = FakeIO()
    io.t = 1_000_000.25
    run(io, tmp_path)
    ev = [json.loads(x) for x in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert ev and all(isinstance(e["ts"], float) and e["ts"] % 1 == 0.25 for e in ev)


def test_realio_recover_aborts_when_jlist_unreadable(tmp_path):
    # Red if: unreadable jlist is taken as "empty table" and resurrect → clobbers state over an unknown table
    prefix, link = tree(tmp_path)
    home = tmp_path / "pm2"
    home.mkdir()
    (home / "pm2.pid").write_text(str(os.getpid()))
    rec = Recorder({"-o args=": (0, f"PM2 v7.1.4: God Daemon ({home})\n"), "jlist": (1, "boom")})
    io = P.RealIO("friday", CFG, home=home, node_link=str(link), run=rec)
    io._exe = lambda pid: str(prefix / "bin/node")
    steps = io.recover(str(tmp_path / "arch"), {"bark": 1}, "target")
    cmds = [" ".join(c[0]) for c in rec.calls]
    assert not any(w in c.split() for c in cmds for w in ("resurrect", "restart")) and any("读不出" in s for s in steps)


def test_realio_recover_restores_archive_dump_when_live_dump_misses_services(tmp_path):
    # Red if: daemon gone and current dump lacks services (clobbered by empty table) yet resurrect produces a partial table; the archived dump isn't put back
    prefix, link = tree(tmp_path)
    home, arch = tmp_path / "pm2", tmp_path / "arch"
    home.mkdir()
    arch.mkdir()
    (arch / "dump.pm2").write_text(json.dumps([{"name": "bark"}, {"name": "mcp"}]))
    (home / "dump.pm2").write_text(json.dumps([{"name": "bark"}, {"name": "mcp"}, {"name": "x"}, {"name": "y"}])[:0] + json.dumps([{"name": "bark"}]))
    rec = Recorder()
    io = P.RealIO("friday", CFG, home=home, node_link=str(link), run=rec)
    steps = io.recover(str(arch), {"bark": 1, "mcp": 1}, "target")
    assert {a["name"] for a in json.loads((home / "dump.pm2").read_text())} == {"bark", "mcp"}
    assert any("resurrect" in " ".join(c[0]) for c in rec.calls) and any("存档放回去" in s for s in steps)


def test_realio_recover_waits_for_pending_systemd_job_after_swap_timeout(tmp_path):
    # Red if: systemctl restart timing out (rc 124) kills only the client, the job still runs, and an immediate resurrect races it
    prefix, link = tree(tmp_path)
    states = iter([(0, "activating\n"), (0, "activating\n"), (0, "active\n")])
    calls = []

    def run_(argv, timeout, env=None):
        calls.append(list(argv))
        if argv[:2] == ["systemctl", "--user"] and argv[2] == "restart":
            return 124, "timeout"
        if "is-active" in argv:
            return next(states)
        return 0, ""

    io = P.RealIO("server", CFG, home=tmp_path / "pm2", node_link=str(link), run=run_)
    io.sleep = lambda s: None
    io.swap(5)
    steps = io.recover(str(tmp_path / "arch"), {"bark": 1}, "target")
    assert sum("is-active" in c for c in calls) == 3 and any("单元状态 active" in s for s in steps)


def test_realio_daemon_ignores_a_daemon_of_another_pm2_home(tmp_path):
    # Red if: a pid file pointing at another PM2_HOME's daemon (title's home isn't ours) is treated as the real one: jlist / swap hit someone else
    prefix, link = tree(tmp_path)
    home = tmp_path / "pm2"
    home.mkdir()
    (home / "pm2.pid").write_text(str(os.getpid()))
    rec = Recorder({"-o args=": (0, "PM2 v7.1.4: God Daemon (/some/other/.pm2)\n")})
    io = P.RealIO("friday", CFG, home=home, node_link=str(link), run=rec)
    io._exe = lambda pid: str(prefix / "bin/node")
    assert io.daemon() is None
    rec2 = Recorder({"-o args=": (0, f"PM2 v7.1.4: God Daemon ({home})\n")})
    io2 = P.RealIO("friday", CFG, home=home, node_link=str(link), run=rec2)
    io2._exe = lambda pid: str(prefix / "bin/node")
    assert io2.daemon()["pid"] == os.getpid()


def test_realio_recover_does_nothing_while_the_systemd_job_is_still_running(tmp_path):
    # Red if: the systemd restart job is still activating after the full budget and resurrect races it for the same daemon
    prefix, link = tree(tmp_path)
    calls = []

    def run_(argv, timeout, env=None):
        calls.append(list(argv))
        if "restart" in argv:
            return 124, "timeout"
        if "is-active" in argv:
            return 0, "activating\n"
        return 0, ""
    io = P.RealIO("server", CFG, home=tmp_path / "pm2", node_link=str(link), run=run_)
    io.sleep = lambda s: None
    t = {"t": 0.0}
    io.clock = lambda: t.__setitem__("t", t["t"] + 30) or t["t"]
    io.swap(5)
    steps = io.recover(str(tmp_path / "arch"), {"bark": 1}, "target")
    assert not any("resurrect" in " ".join(c) or "pm2" in " ".join(c) and "restart" in " ".join(c) and "systemctl" not in c for c in calls[1:])
    assert any("没结束" in s for s in steps)


def test_realio_recover_restores_archive_dump_also_when_daemon_is_up_but_table_is_empty(tmp_path):
    # Red if: new daemon up with none of the original services and the dump already clobbered, resurrect produces an empty table (archive not put back)
    prefix, link = tree(tmp_path)
    home, arch = tmp_path / "pm2", tmp_path / "arch"
    home.mkdir()
    arch.mkdir()
    (home / "pm2.pid").write_text(str(os.getpid()))
    (arch / "dump.pm2").write_text(json.dumps([{"name": "bark"}, {"name": "mcp"}]))
    (home / "dump.pm2").write_text("[]")
    rec = Recorder({"-o args=": (0, f"PM2 v7.1.4: God Daemon ({home})\n"), "jlist": (0, "[]")})
    io = P.RealIO("friday", CFG, home=home, node_link=str(link), run=rec)
    io._exe = lambda pid: str(prefix / "bin/node")
    steps = io.recover(str(arch), {"bark": 1, "mcp": 1}, "target")
    assert {a["name"] for a in json.loads((home / "dump.pm2").read_text())} == {"bark", "mcp"} and any("resurrect" in " ".join(c[0]) for c in rec.calls)
    assert any("放回去" in s for s in steps)


def test_alert_dedupe_is_per_status_and_each_push_gets_a_fresh_request_id(tmp_path):
    # Red if: for one version pair "recovered" came first and a later "not fully recovered" is suppressed by it (urgent alert lost); retry reuses the request ID and the executor replays the failed receipt
    pushed = []
    push = lambda t, b, cat, rid: pushed.append(rid) or "succeeded"
    run(FakeIO("broken_target"), tmp_path, push=push)                       # target node won't start → old node restores: recovered
    st = json.loads((tmp_path / "pm2swap.json").read_text())
    st["tries"]["26.13.1->26.14.0"]["last_fail"] -= 7 * 3600
    (tmp_path / "pm2swap.json").write_text(json.dumps(st))
    run(FakeIO("unrecoverable"), tmp_path, push=push)                       # same version pair: this time recovery fails → failed
    assert len(pushed) == 2 and "recovered" in pushed[0] and "failed" in pushed[1] and pushed[0] != pushed[1] and pushed[0].endswith("-1") and pushed[1].endswith("-2")


def test_parse_jlist_rejects_a_damaged_outer_table_with_an_inner_empty_array():
    # Red if: broken outer JSON with only an inner `[]` counts as a valid empty table: archive / swap go on, readback loses the original online list
    assert P.parse_jlist('[{"name": "a", "args": [], broken') is None
    assert P.parse_jlist('[PM2] warn\n[{"name": "a"}]\n') == [{"name": "a"}]
    assert P.parse_jlist("[]") == []


def test_unit_query_failure_is_not_settled_and_restart_only_fills_the_missing_count(tmp_path):
    # Red if: `systemctl is-active` timing out / bus down (no clear state) counts as "job settled"; a deliberately stopped same-name copy is started although online count is met
    prefix, link = tree(tmp_path)
    io = P.RealIO("server", CFG, home=tmp_path / "pm2", node_link=str(link), run=lambda a, t, env=None: (124, "timeout"))
    io.sleep = lambda s: None
    t = {"t": 0.0}
    io.clock = lambda: t.__setitem__("t", t["t"] + 40) or t["t"]
    ok, text = io._settle_unit("pm2-alex.service", 60)
    assert ok is False and "没落定" in text
    io2 = P.RealIO("server", CFG, home=tmp_path / "pm2", node_link=str(link), run=lambda a, t, env=None: (124, "active"))     # query timed out, a stray "active" in output doesn't count
    io2.sleep = lambda s: None
    io2.clock = lambda: t.__setitem__("t", t["t"] + 40) or t["t"]
    assert io2._settle_unit("pm2-alex.service", 60)[0] is False
    home = tmp_path / "pm2"
    home.mkdir()
    (home / "pm2.pid").write_text(str(os.getpid()))
    jl = json.dumps([raw("mcp", 11, pm_id=8), raw("mcp", 0, "stopped", pm_id=9), raw("bark", 0, "errored", pm_id=3)])
    rec = Recorder({"-o args=": (0, f"PM2 v7.1.4: God Daemon ({home})\n"), "jlist": (0, jl)})
    io = P.RealIO("friday", CFG, home=home, node_link=str(link), run=rec)
    io._exe = lambda pid: str(prefix / "bin/node")
    io.recover(str(tmp_path / "arch"), {"mcp": 1, "bark": 1}, "target")
    cmds = [" ".join(c[0]) for c in rec.calls]
    assert any(c.endswith("restart 3") for c in cmds) and not any(c.endswith("restart 9") for c in cmds)


def test_archive_is_private(tmp_path):
    # Red if: dump.pm2 holds service env vars (credentials) and the archive dir / files are readable by other local users
    prefix, link = tree(tmp_path)
    home = tmp_path / "pm2"
    home.mkdir()
    (home / "dump.pm2").write_text('[{"name": "a"}]')
    io = P.RealIO("friday", CFG, home=home, node_link=str(link), run=Recorder())
    dest = tmp_path / "arch" / "t1"
    ok, _, names = io.archive(dest, [], False)
    assert ok and names == ["a"]
    assert oct(dest.stat().st_mode & 0o777) == "0o700" and oct((dest / "dump.pm2").stat().st_mode & 0o777) == "0o600"
