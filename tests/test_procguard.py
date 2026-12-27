# -*- coding: utf-8 -*-
"""Locks down one procguard tick (bl-5197c114): report first without killing, act only when all conditions hold, by pid only, re-check before acting, daily digest.
Fake ps / fake kill / fake clock; no real processes, no network. Each comment says which change would turn it red."""
from __future__ import annotations

import dataclasses
import fcntl
import json
import signal
from datetime import date, datetime
from pathlib import Path

import pytest

from gideon.dev import procguard as PG
from gideon.dev import procjudge as J

ME = 501
H = 3600


def cfg(**mode):
    c = PG.load_cfg()
    c["mode"].update(mode)
    return c


def ps_text(rows, cpu=None):
    return "\n".join(f"{pid} {ppid} {uid} {tty} {etime} {(cpu or {}).get(pid, '0:01.50')} {cmd}" for pid, ppid, uid, tty, etime, cmd in rows)


AGENT = "/home/alex/.local/bin/claude -p --session-id dead-session"
ROWS = [
    (1, 0, 0, "??", "10-00:00:00", "/sbin/launchd"),
    (100, 1, ME, "??", "05:00:00", AGENT),                                   # orphan claude detached for 5 h → reap
    (101, 1, ME, "ttys003", "09:00:00", "/home/alex/.local/bin/claude"),     # interactive session
    (102, 1, ME, "??", "09:00:00", "/home/alex/.local/bin/claude -p --add-dir /home/alex/Work/Auto/dev_harness"),   # company
    (103, 1, ME, "??", "09:00:00", "/home/alex/.local/bin/codex app-server"),   # dispatch running (dispatch_live below says so)
    (104, 1, 0, "??", "09:00:00", "/home/alex/.local/bin/claude -p"),         # another user
    (105, 1, ME, "??", "00:20:00", "/home/alex/.local/bin/claude -p"),        # too young
    (106, 1, ME, "??", "10-00:00:00", "PM2 v7.1.4: God Daemon (/home/alex/.pm2)"),   # the real daemon
]


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Fake world: ps returns ROWS; every cwd is in a personal directory (except the company row); only the dispatch with session=live-1 is running."""
    state = {"killed": [], "alive": {100, 101, 102, 103, 105, 106}, "ps_extra": [], "cpu": {}, "calls": []}
    monkeypatch.setattr(PG, "_proc_fs", lambda: False)      # fake pids must not read the real /proc (Linux also uses the fake lsof / ps replies)

    def run(argv, timeout=30):
        state["calls"].append(argv)
        if argv[:2] == ["ps", "-axo"]:
            return 0, ps_text([r for r in ROWS + state["ps_extra"] if r[0] in state["alive"] | {1, 104}], state["cpu"])
        if argv[0] == "lsof":
            return 0, "\n".join(f"p{r[0]}\nn{'/home/alex/Work/Auto/dev_harness' if r[0] == 102 else '/home/alex/Personal/notes'}" for r in ROWS + state["ps_extra"])
        if argv[:2] == ["ps", "eww"]:
            return 0, "claude PATH=/bin HOME=/h " + ("GIDEON_DISPATCH_SESSION=live-1" if argv[3] == "103" else "X=1")
        return 1, ""

    def kill(pid, sig):
        state["killed"].append((pid, sig))
        if sig == signal.SIGTERM:
            state["alive"].discard(pid)

    monkeypatch.setattr(PG, "make_policy", lambda c, rows, idle=None: J.Policy(
        me_uid=ME, agent_min_age_s=c["reap"]["agent_min_age_s"], test_min_age_s=600, scratch_pm2_min_age_s=3600, dupe_min_age_s=120,
        company_markers=c["reap"]["company_markers"], scratch_markers=c["reap"]["scratch_markers"], real_pm2_homes=["/home/alex/.pm2"],
        owned_roots=["/home/alex/Personal/Gideon"], protected_pids=frozenset({99999}), realpath=lambda p: p,
        pid_alive=lambda pid: False, dispatch_live=lambda sid: sid == "live-1"))
    state.update(run=run, kill=kill)
    return state


class NoPm2:
    """A machine without pm2: the daemon-swap half does nothing (its behaviour is in test_pm2swap)."""
    host = "server"

    def now(self): return 1_700_000_000.0
    def hour(self): return 4
    def refresh(self): pass
    def method(self): return ""
    def window(self): return None
    def daemon(self): return None
    def target(self): return None
    def jlist(self): return None


def tick(world, tmp_path, c=None, *, enforce_override=None, **kw):
    clock = {"t": 0.0}
    return PG.tick(c or cfg(), "friday", d=tmp_path, run=world["run"], kill=world["kill"], sleep=lambda s: clock.update(t=clock["t"] + s),
                   clock=lambda: clock["t"], swap_io=NoPm2(), now=kw.pop("now", 1_700_000_000.0), enforce_override=enforce_override, out=lambda *_: None, **kw)


# ---- modes ----
def test_parse_etime_and_ps_rows():
    # Red if: etime forms (days / hours / minutes / seconds) misread → wrong age (a fresh process reaped as old)
    assert PG.parse_etime("05:00:00") == 5 * H and PG.parse_etime("2-01:00:00") == 49 * H and PG.parse_etime("12:30") == 750
    assert PG.parse_etime("junk") is None
    rows = PG.ps_rows(lambda a, t=30: (0, ps_text(ROWS)))
    assert rows[1]["pid"] == 100 and rows[1]["age"] == 5 * H and rows[1]["cmd"].startswith("/home/alex/.local/bin/claude -p")


def test_decide_mode_needs_every_condition():
    # Red if: any gate (master switch / date / observed N days / dev-harness stopped) skipped and acting starts
    d0 = date(2026, 12, 25)
    st = {"first_observe": 0.0}
    now = 3 * 86400
    ok = lambda c, st=st, today=d0, stopped=True, n=now: PG.decide_mode(c, st, today, n, stopped)
    assert ok(cfg(enforce=True, dev_harness_stopped=False))[0] is True
    assert ok(cfg(enforce=False))[0] is False
    assert ok(cfg(), today=date(2026, 12, 22))[0] is False
    assert ok(cfg(), st={"first_observe": now - 86400})[0] is False
    assert ok(cfg(), st={})[0] is False
    assert PG.decide_mode(cfg(dev_harness_stopped=False), st, d0, now, False)[0] is False       # dev-harness not stopped: ⛔ both acting at once
    assert PG.decide_mode(cfg(dev_harness_stopped=True), st, d0, now, False)[0] is True        # the manual switch stands in


def test_shipped_config_starts_in_observe_and_has_the_gates():
    # Red if: observe days < 2 / effective date moved earlier, a new install acts at once. dev-harness stopped its items one by one (bl-dcbbd10c), so that gate is open now
    c = PG.load_cfg()
    assert c["mode"]["observe_days"] >= 2 and c["mode"]["dev_harness_stopped"] is True
    assert PG.decide_mode(c, {"first_observe": 0.0}, date(2026, 12, 21), 86400.0, True)[0] is False


# ---- one tick: observe / act ----
def test_observe_mode_records_would_reap_and_sends_no_signal(world, tmp_path):
    # Red if: a signal is sent while observing; or "who would be handled" isn't recorded (no way to judge two days later whether to enable)
    rep = tick(world, tmp_path, enforce_override=False)
    assert rep["mode"] == "observe" and world["killed"] == []
    assert [r["pid"] for r in rep["would_reap"]] == [100]
    ev = [json.loads(x) for x in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert [(e["event"], e["pid"]) for e in ev] == [("would_reap", 100)]
    st = json.loads((tmp_path / "state.json").read_text())
    assert st["first_observe"] == 1_700_000_000.0
    tick(world, tmp_path, enforce_override=False)                       # the same entry is recorded once a day
    assert len((tmp_path / "events.jsonl").read_text().splitlines()) == 1


def test_enforce_reaps_only_the_orphan_by_pid_and_protects_everything_else(world, tmp_path):
    # Red if: acting kills interactive / company sessions / running dispatches / other users / young ones / the real pm2 daemon; or signals not sent by pid
    c = cfg(dev_harness_stopped=True, enforce_after="2020-01-01", observe_days=0)
    rep = tick(world, tmp_path, c, enforce_override=True)
    assert rep["mode"] == "enforce"
    assert [(p, s) for p, s in world["killed"]] == [(100, signal.SIGTERM)]
    assert rep["reaped"][0]["pid"] == 100 and rep["reaped"][0]["result"] == "terminated"
    ev = [json.loads(x) for x in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert ev[0]["event"] == "reaped" and ev[0]["result"] == "terminated"


def test_dry_run_writes_nothing_and_never_acts(world, tmp_path):
    # Red if: --dry-run writes state / events, or sends a signal
    rep = tick(world, tmp_path, enforce_override=True, dry=True)
    assert rep["mode"] == "observe" and world["killed"] == [] and list(tmp_path.iterdir()) == []


def test_max_per_tick_caps_the_blast_radius(world, tmp_path):
    # Red if: the criteria go wrong wholesale (e.g. everything judged orphan) and one tick reaps all; only max_per_tick should be, the rest reported
    for i in range(5):
        world["ps_extra"].append((200 + i, 1, ME, "??", "06:00:00", f"/home/alex/.local/bin/claude -p --session-id s{i}"))
        world["alive"].add(200 + i)
    c = cfg(enforce_after="2020-01-01", observe_days=0); c["reap"]["max_per_tick"] = 2
    rep = tick(world, tmp_path, c, enforce_override=True)
    assert len(rep["reaped"]) == 2 and len(rep["would_reap"]) == 4


# ---- re-check before acting ----
def verdict(pid=100, cmd=AGENT, kind="agent"):
    return J.Verdict(pid, kind, J.REAP, J.OK_AGENT, "", cmd)


def test_reap_one_refuses_when_pid_was_recycled_or_gained_a_parent(world):
    # Red if: pid recycled by another program (command line changed) / now has a live parent, and still signalled
    out = PG.reap_one(verdict(cmd="/usr/bin/other"), 5, run=world["run"], kill=world["kill"], sleep=lambda s: None)
    assert out["result"] == "changed" and world["killed"] == []
    world["ps_extra"].append((300, 77, ME, "??", "09:00:00", AGENT))
    world["alive"].add(300)
    out = PG.reap_one(verdict(pid=300), 5, run=world["run"], kill=world["kill"], sleep=lambda s: None)
    assert out["result"] == "changed" and "orphan" in out["detail"] and world["killed"] == []


def test_reap_one_escalates_to_sigkill_only_when_same_process_survives_term(world):
    # Red if: SIGKILL sent although gone after SIGTERM; or a TERM survivor isn't escalated
    calls = []

    def kill(pid, sig):
        calls.append((pid, sig))                                        # survives SIGTERM: does not exit
        if sig == signal.SIGKILL:
            world["alive"].discard(pid)
    clock = {"t": 0.0}
    out = PG.reap_one(verdict(), 3, run=world["run"], kill=kill, sleep=lambda s: clock.update(t=clock["t"] + s), clock=lambda: clock["t"])
    assert calls == [(100, signal.SIGTERM), (100, signal.SIGKILL)] and out["result"] == "killed"


def test_reap_one_ignores_a_process_that_vanished(world):
    # Red if: a gone pid is still signalled (may hit a new process)
    world["alive"].discard(100)
    out = PG.reap_one(verdict(), 3, run=world["run"], kill=world["kill"], sleep=lambda s: None)
    assert out["result"] == "gone" and world["killed"] == []


def test_module_never_kills_by_name_or_group():
    # Red if: someone adds pkill / killall / killpg for convenience (kill by name / group, exactly the red line)
    import pathlib
    src = (pathlib.Path(PG.__file__).read_text() + pathlib.Path(J.__file__).read_text())
    for bad in ("pkill", "killall", "killpg", "kill -9 -", "os.kill(-"):
        assert bad not in src.replace("⛔ never by name or process group", "")


# ---- is a dispatch session alive ----
def test_dispatch_live_reads_lock_markers_and_recent_events(monkeypatch, tmp_path):
    # Red if: a session holding the relay lock judged finished (reaped); a closed one judged running (never reaped); no session dir judged finished (should be unknown)
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    root = tmp_path / "relay"
    assert PG.dispatch_live("nope") is None
    s = root / "live"
    s.mkdir(parents=True)
    with (s / "relay.lock").open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        assert PG.dispatch_live("live") is True
    d = root / "done"
    d.mkdir()
    (d / "done").write_text("x")
    assert PG.dispatch_live("done") is False
    q = root / "quiet"
    q.mkdir()
    ev = q / "events.jsonl"
    ev.write_text("{}\n")
    assert PG.dispatch_live("quiet", now=ev.stat().st_mtime + 60) is True
    assert PG.dispatch_live("quiet", now=ev.stat().st_mtime + 7 * H) is False


def test_real_policy_protects_ancestors_and_pid_alive_semantics():
    # Red if: the sweep itself / ancestors not in protected; pid_alive reports a missing pid as alive
    import os
    rows = [{"pid": os.getpid(), "ppid": 7777, "uid": 1, "tty": "", "age": 1, "cmd": "x"}, {"pid": 7777, "ppid": 1, "uid": 1, "tty": "", "age": 1, "cmd": "y"}]
    pol = PG.make_policy(PG.load_cfg(), rows)
    assert os.getpid() in pol.protected_pids and 7777 in pol.protected_pids
    assert pol.pid_alive(os.getpid()) is True and pol.pid_alive(2 ** 22 - 3) is False


def test_cwd_is_only_read_for_candidates_not_for_the_whole_machine(monkeypatch):
    # Red if: lsof per each of hundreds of processes every tick (slow, noisy); or candidates (orphan agents) have no cwd read and are forever undecided
    seen = []
    monkeypatch.setattr(PG, "_proc_fs", lambda: False)

    def run(argv, timeout=30):
        if argv[0] == "lsof":
            seen.append(argv[argv.index("-p") + 1])
            return 0, ""
        return 1, ""
    rows = PG.ps_rows(lambda a, t=30: (0, ps_text(ROWS + [(500, 400, ME, "ttys1", "01:00:00", "vim x")])))
    pol = J.Policy(me_uid=ME, test_min_age_s=600)
    PG.to_procs(rows, pol, run)
    pids = set(seen[0].split(",")) if seen else set()
    assert {"100", "103", "106"} <= pids and "500" not in pids and "1" not in pids


# ---- daily digest ----
EV = [{"type": "proc", "event": "reaped", "pid": 9, "kind": "agent", "result": "terminated", "detail": "detached orphan"},
      {"type": "proc", "event": "would_reap", "pid": 10, "kind": "test_leak", "detail": "x"},
      {"type": "proc", "event": "unjudged", "pid": 11, "kind": "agent", "why": "unjudged", "detail": "can't read cwd"},
      {"type": "pm2swap", "status": "swapped", "from": "26.13.1", "to": "26.14.0", "detail": "all 2 online services came back"}]


def test_digest_text_lists_results_and_stays_quiet_when_nothing_happened():
    # Red if: action / pm2 Node swap results missing from the digest; a message sent when nothing happened (noise)
    t, b = PG.digest_text(EV, "observe", "report only", "server")
    assert "handled 1" in t and "would handle 1" in t and "daemon swaps 1" in t
    assert "[handled] pid 9" in b and "[pm2 Node swap] swapped 26.13.1→26.14.0" in b and "report only" in b
    assert PG.digest_text([], "observe", "report only", "server") is None


def test_run_digest_sends_once_a_day_after_the_hour_and_retries_when_push_fails(tmp_path):
    # Red if: several a day / sent before the hour / a failed push recorded as sent (digest lost) / pushed with nothing to say
    day = datetime(2026, 12, 22, 10, 0).timestamp()
    (tmp_path / "events.jsonl").write_text("\n".join(json.dumps({**e, "ts": day - 60}) for e in EV) + "\n")
    c = cfg()
    pushed = []
    push = lambda t, b, cat, rid: pushed.append((cat, rid)) or "succeeded"
    early = datetime(2026, 12, 22, 7, 0).timestamp()
    assert PG.run_digest(c, "server", "observe", "report only", d=tmp_path, push=push, now=early) == "not_due"
    assert PG.run_digest(c, "server", "observe", "report only", d=tmp_path, push=lambda *a: "failed", now=day) == "failed"
    assert PG.run_digest(c, "server", "observe", "report only", d=tmp_path, push=push, now=day) == "sent"
    assert pushed == [("shared.upgrade", "procguard-digest-server-2026-12-22-r1")]      # failed once: new request id suffix (the executor replays a failed receipt as is)
    assert PG.run_digest(c, "server", "observe", "report only", d=tmp_path, push=push, now=day + 600) == "not_due"
    nxt = day + 86400
    assert PG.run_digest(c, "server", "observe", "report only", d=tmp_path, push=push, now=nxt) == "quiet" and len(pushed) == 1


# ---- joined with the node upgrade into one flow (swscan_global) ----
def _node_world(fail_node=False):
    from tests.test_swscan_dormant import _world
    st, run = _world()
    if not fail_node:
        return st, run

    def bad(argv, timeout=60):
        if argv[:2] == ["bash", "-c"] and "nvm install" in argv[2]:
            st["calls"].append(argv)
            return 1, "boom"
        return run(argv, timeout)
    return st, bad


def _global(tmp_path, run, swap):
    import copy
    from gideon.dev import swscan as SW
    from gideon.dev import swscan_global as G
    cfg = copy.deepcopy(SW.load_config())
    cfg["devharness"] = {"dormant": True}
    return G.run_global("server", cfg, run=run, path=tmp_path / "g.json", apply=True, brew_plan=lambda h, c, run: [], swap_apply=swap)


def test_node_upgrade_triggers_the_pm2_daemon_swap_in_the_same_run(tmp_path):
    # Red if: node upgraded but the pm2 daemon not swapped (keeps running old node); or the swap result not in the summary
    st, run = _node_world()
    seen = []
    r = _global(tmp_path, run, lambda host: seen.append(host) or {"status": "swapped", "from": "26.13.1", "to": "26.15.1", "detail": "all 2 online services came back"})
    res = {x["name"]: x for x in r["results"]}
    assert res["node"]["status"] == "fixed" and seen == ["server"]
    assert res["pm2-daemon"]["status"] == "fixed" and "swapped" in res["pm2-daemon"]["detail"] and "26.13.1->26.15.1" in res["pm2-daemon"]["key"]


def test_failed_node_upgrade_does_not_swap_and_odd_swap_results_are_mapped(tmp_path):
    # Red if: daemon swapped although the node upgrade failed (rolled back); failure mapped to fixed; an unexpected swap error swallowed
    st, bad = _node_world(fail_node=True)
    seen = []
    _global(tmp_path, bad, lambda host: seen.append(host) or {"status": "swapped"})
    assert seen == []
    from gideon.dev import swscan_global as G
    f = lambda status: G.swap_result("server", lambda h: {"status": status, "detail": "x"})["status"]
    assert [f(s) for s in ("swapped", "recovered", "failed", "would_swap", "busy", "window")] == ["fixed", "rolled_back", "unknown", "skipped", "skipped", "skipped"]

    def boom(h):
        raise RuntimeError("blew up")
    assert G.swap_result("server", boom)["status"] == "unknown"      # an accident during the daemon swap = outcome unknown, ⛔ not fine


def test_injected_run_never_reaches_the_real_swap(tmp_path, monkeypatch):
    # Red if: a test injects a fake run yet reaches the real default_swap (reads / touches the real pm2)
    from gideon.dev import swscan_global as G
    monkeypatch.setattr(G, "default_swap", lambda host: (_ for _ in ()).throw(AssertionError("really swapped")))
    st, run = _node_world()
    r = _global(tmp_path, run, None)
    assert {x["name"] for x in r["results"]} == {"node", "pm2"}


def test_node_upgrade_steps_move_nvm_default_and_roll_it_back():
    # Red if: node upgrade doesn't change the nvm default (dev-harness's node-pin stopped, a new shell goes back to the old version); rollback doesn't restore it
    from gideon.dev import swscan as SW
    from gideon.dev import swscan_global as G
    node = G.tool_for(SW.load_config()["global"], "node", "server")
    assert any("nvm alias default {to}" in s[2] for s in node["upgrade"]) and any("nvm alias default {prev}" in s[2] for s in node["rollback"])
    assert all("alias/default" in s[2] for s in node["upgrade"] + node["rollback"] if "nvm alias" in s[2])    # only changes when default is a concrete version number


def test_swap_after_node_respects_the_observe_gate(tmp_path):
    # Red if: with acting off (observing), the node upgrade round really swaps the daemon
    from gideon.dev import pm2swap as PS

    class Io(NoPm2):
        def method(self): return "systemd-user"
        def daemon(self): return {"pid": 1, "pm2_ver": "7.1.4", "node_ver": "26.13.1"}
        def target(self): return {"version": "26.14.0", "prefix": "/n", "pm2_ver": "7.1.4"}

    res = PG.swap_after_node("server", cfg=cfg(), d=tmp_path, push=lambda *a: "succeeded", io=Io())
    assert res["status"] == "would_swap"


# ---- registration / entry point ----
def test_services_are_registered_on_the_right_hosts_and_entry_runs():
    # Red if: timers not registered / on the wrong host (server covers rusty, friday / mac their own); the entry fails under cron without src on the path
    from pathlib import Path
    from gideon.dev import deploy as D
    root = Path(__file__).resolve().parents[1]
    sv = {s.id: s for s in D.load_services(root)}
    assert (sv["procguard-server"].host, sv["procguard-friday"].host, sv["procguard-mac"].host) == ("server", "friday", "mac")
    assert "fleet" in sv["procguard-server"].command and all(sv[i].command.startswith("bin/gideon-python services/procguard/run.py") for i in sv if i.startswith("procguard-"))
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "-I", str(root / "services/procguard/run.py"), "--help"], capture_output=True, text=True, cwd="/")
    assert r.returncode == 0 and "tick" in r.stdout
    assert PG.load_cfg()["fleet"]["remote"] == ["rusty"]


# ---- hardening after review round 1 ----
def test_parse_cpu_formats():
    # Red if: cumulative CPU of macOS (m:ss.cc) / Linux (h:m:s / d-h:m:s) misread → idle / busy flipped
    assert PG.parse_cpu("0:01.50") == 1.5 and PG.parse_cpu("12:34.56") == 754.56 and PG.parse_cpu("1:02:03") == 3723
    assert PG.parse_cpu("2-00:00:10") == 2 * 86400 + 10 and PG.parse_cpu("junk") is None


def test_idle_needs_two_samples_far_apart_and_resets_when_pid_is_reused():
    # Red if: idle on first sight; re-judged before the gap; idle although CPU rose past the threshold; old sample kept after pid reuse (start time changed)
    r = {"cpu_sample_min_s": 1800, "cpu_idle_max_s": 30}
    st = {}
    p = lambda cpu, age: J.Proc(100, 1, ME, "??", age, "claude -p", cpu_s=cpu)
    assert PG.make_idle(st, r, 10_000.0)(p(100.0, 5 * H)) is None               # first sight
    assert PG.make_idle(st, r, 10_600.0)(p(500.0, 5 * H + 600)) is None           # 600 s apart < 1800: still no conclusion
    assert PG.make_idle(st, r, 12_000.0)(p(110.0, 5 * H + 2000)) is True          # far enough apart, +10 s CPU: idle
    assert PG.make_idle(st, r, 14_000.0)(p(400.0, 5 * H + 4000)) is False        # +290 s: working
    assert PG.make_idle(st, r, 14_100.0)(p(5.0, 60)) is None                      # start time changed = new process
    assert PG.make_idle({}, r, 1.0)(J.Proc(1, 1, ME, "??", None, "x", cpu_s=None)) is None


def test_tick_does_not_reap_a_busy_agent_and_prunes_samples_of_gone_pids(world, tmp_path, monkeypatch):
    # Red if: an agent with rising CPU is reaped; pids long gone from ps stay in the sample table (unbounded growth)
    (tmp_path / "state.json").write_text(json.dumps({"first_observe": 1.0, "cpu": {"4242": {"start": 1, "t": 1, "cpu": 1, "idle": True}}}))
    real = PG.make_idle
    monkeypatch.setattr(PG, "make_policy", lambda c, rows, idle=None: J.Policy(
        me_uid=ME, agent_min_age_s=10800, test_min_age_s=600, company_markers=c["reap"]["company_markers"], real_pm2_homes=["/home/alex/.pm2"],
        protected_pids=frozenset({99999}), realpath=lambda p: p, pid_alive=lambda pid: False, dispatch_live=lambda sid: sid == "live-1",
        idle=lambda p: False))
    c = cfg(dev_harness_stopped=True, enforce_after="2020-01-01", observe_days=0)
    rep = tick(world, tmp_path, c, enforce_override=True)
    assert world["killed"] == [] and rep["reaped"] == []
    assert "4242" not in json.loads((tmp_path / "state.json").read_text())["cpu"] and real is PG.make_idle


def test_reap_one_refuses_same_command_with_younger_age_and_compares_full_cmdline(world):
    # Red if: a pid reused by the same command (younger age) still signalled; only the first 200 chars compared, different tails taken as equal
    older = J.Verdict(100, "agent", J.REAP, J.OK_AGENT, "", AGENT, 6 * H)        # 6 h old at verdict time, ps now says only 5 h
    out = PG.reap_one(older, 5, run=world["run"], kill=world["kill"], sleep=lambda s: None)
    assert out["result"] == "changed" and world["killed"] == []
    long_a = "/home/alex/.local/bin/claude -p " + "a" * 300 + "X"
    world["ps_extra"].append((310, 1, ME, "??", "09:00:00", long_a.replace("X", "Y")))
    world["alive"].add(310)
    out = PG.reap_one(J.Verdict(310, "agent", J.REAP, J.OK_AGENT, "", long_a, 9 * H), 5, run=world["run"], kill=world["kill"], sleep=lambda s: None)
    assert out["result"] == "changed" and world["killed"] == []


def test_pm2_dupe_is_rechecked_against_a_fresh_jlist_before_the_signal(world, tmp_path):
    # Red if: pm2 learned this pid after the verdict (new pid after restart) / table unreadable / daemon changed, yet signalled per the old table
    cmd = "node /home/alex/Personal/Gideon/services/bark_server/src/server.js"
    world["ps_extra"].append((900, 77, ME, "??", "00:10:00", cmd))
    world["alive"].add(900)
    pol = J.Policy(me_uid=ME, owned_roots=["/home/alex/Personal/Gideon"], dupe_min_age_s=120, realpath=lambda p: p, pid_alive=lambda pid: True)
    app = {"name": "bark-server", "pid": 500, "status": "online", "restarts": 0, "exec_path": "/home/alex/Personal/Gideon/services/bark_server/src/server.js", "args": [], "cron": False}
    world["ps_extra"].append((500, 77, ME, "??", "09:00:00", cmd))
    world["alive"].add(500)

    class IO:
        def __init__(self, apps, dpid=77): self.apps, self.dpid = apps, dpid
        def daemon(self): return {"pid": self.dpid}
        def jlist(self): return self.apps

    def jl(a):
        return [{"name": x["name"], "pid": x["pid"], "pm2_env": {"status": x["status"], "pm_exec_path": x["exec_path"], "args": []}} for x in a]
    v = J.Verdict(900, "pm2_dupe", J.REAP, J.OK_DUPE, "", cmd, 600.0)
    ok = PG.reap_one(v, 3, run=world["run"], kill=world["kill"], sleep=lambda s: None, recheck=PG.dupe_recheck(IO(jl([app])), pol, 77, world["run"]))
    assert ok["result"] == "terminated" and world["killed"] == [(900, signal.SIGTERM)]
    world["killed"].clear(); world["alive"].add(900)
    for io in (IO(jl([{**app, "pid": 900}])), IO(None), IO(jl([app]), dpid=88)):
        out = PG.reap_one(v, 3, run=world["run"], kill=world["kill"], sleep=lambda s: None, recheck=PG.dupe_recheck(io, pol, 77, world["run"]))
        assert out["result"] == "changed" and world["killed"] == []
    world["ps_extra"][-1] = (500, 77, ME, "??", "00:00:09", "/usr/bin/unrelated")          # the pm2 copy's pid taken over by an unrelated process
    out = PG.reap_one(v, 3, run=world["run"], kill=world["kill"], sleep=lambda s: None, recheck=PG.dupe_recheck(IO(jl([app])), pol, 77, world["run"]))
    assert out["result"] == "changed" and world["killed"] == []


def test_dry_run_flows_through_fleet_and_digest_and_progress_goes_to_stderr(monkeypatch, tmp_path, capsys):
    # Red if: `fleet --dry-run` still runs a real remote tick; `digest --dry-run` really pushes and records; daemon swap progress on stdout pollutes --json
    seen = []
    assert PG.fleet_remote(PG.load_cfg(), run=lambda a, t=30: seen.append(a) or (0, '{"host": "rusty"}'), dry=True)[0]["host"] == "rusty"
    assert seen[0][-1].endswith("tick --json --dry-run")
    seen.clear()
    PG.fleet_remote(PG.load_cfg(), run=lambda a, t=30: seen.append(a) or (0, '{"host": "rusty"}'))
    assert "--dry-run" not in seen[0][-1]
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(PG, "real_push", lambda *a: pytest.fail("dry-run must not push"))
    (tmp_path / "events.jsonl").write_text(json.dumps({**EV[0], "ts": 10 ** 10}) + "\n")
    monkeypatch.setattr(PG, "state_dir", lambda: tmp_path)
    assert PG.main(["digest", "--dry-run"]) == 0
    assert "handled 1" in capsys.readouterr().out and not (tmp_path / "state.json").exists()


def test_event_ts_is_float(tmp_path):
    # Red if: event time truncated to whole seconds: the digest cursor (float) misses / repeats same-second events
    PG._event(tmp_path, "h", event="x")
    assert isinstance(json.loads((tmp_path / "events.jsonl").read_text())["ts"], float)


def test_tick_survives_a_reap_result_that_carries_detail(world, tmp_path):
    # Red if: reap_one returns a result with detail ("changed" etc.) and the duplicate keyword in `**rec, **res` raises TypeError, aborting the tick
    world["alive"].discard(100)
    world["ps_extra"].append((100, 1, ME, "??", "05:00:00", "/usr/bin/other"))
    world["alive"].add(100)                                     # after the verdict pid 100 became another program: reap_one returns changed + detail
    real = PG.reap_one
    c = cfg(dev_harness_stopped=True, enforce_after="2020-01-01", observe_days=0)
    rep = tick(world, tmp_path, c, enforce_override=True)
    assert real is PG.reap_one and isinstance(rep["reaped"], list)
    ev = [json.loads(x) for x in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert all("event" in e for e in ev)


def test_reap_one_with_detail_result_is_logged_not_raised(world, tmp_path, monkeypatch):
    # Red if: same, events can't be written when reap_one returns {"result": "changed", "detail": …}
    monkeypatch.setattr(PG, "reap_one", lambda v, t, **k: {"result": "changed", "detail": "command line changed"})
    c = cfg(dev_harness_stopped=True, enforce_after="2020-01-01", observe_days=0)
    rep = tick(world, tmp_path, c, enforce_override=True)
    assert rep["reaped"][0]["result"] == "changed"
    ev = json.loads((tmp_path / "events.jsonl").read_text().splitlines()[0])
    assert ev["event"] == "reaped" and ev["result"] == "changed" and ev["detail"] == "command line changed"


def test_redact_masks_credentials_before_they_reach_events_and_logs():
    # Red if: --token=… / Bearer … / sk-… from command lines reach events.jsonl, JSON, fleet logs as is
    t = PG.redact("claude -p --token=abc123 --api-key sk-abcdefghijklmnop1234 Authorization: Bearer xyz999 password=hunter2")
    assert "abc123" not in t and "hunter2" not in t and "xyz999" not in t and "sk-abcdefghijklmnop1234" not in t
    assert PG.redact("x" * 500) == "x" * 120


def test_env_unreadable_is_not_the_same_as_no_marker(monkeypatch):
    # Red if: unreadable env treated as "no dispatch marker" → a Codex dispatch (no session id on the command line) is an orphan; ps output without any env var is unreadable too
    monkeypatch.setattr(PG, "_proc_fs", lambda: False)
    assert PG.read_env(5, ("A",), lambda a, t=30: (0, "claude -p")) is None
    assert PG.read_env(5, ("A",), lambda a, t=30: (1, "")) is None
    assert PG.read_env(5, ("A", "B"), lambda a, t=30: (0, "claude PATH=/bin A=1")) == {"A": "1"}


def test_state_update_merges_under_lock_instead_of_overwriting(tmp_path):
    # Red if: tick and digest each write back a whole stale snapshot, the later overwriting the earlier (digest cursor / CPU samples lost)
    (tmp_path / "state.json").write_text(json.dumps({"digest_day": "2026-12-22", "cpu": {}}))
    PG._update(tmp_path, lambda cur: cur.update(cpu={"1": {}}, last_tick=5))
    PG._update(tmp_path, lambda cur: cur.update(digest_ts=9))
    st = json.loads((tmp_path / "state.json").read_text())
    assert st["digest_day"] == "2026-12-22" and st["cpu"] == {"1": {}} and st["last_tick"] == 5 and st["digest_ts"] == 9


def test_fleet_exits_nonzero_when_a_remote_host_is_unreachable(monkeypatch, tmp_path):
    # Red if: rusty ssh fails yet exit 0, so "permanently unreachable" is recorded as success by the exit0 health check
    monkeypatch.setattr(PG, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(PG, "tick", lambda *a, **k: {"mode": "observe", "why": "x"})
    monkeypatch.setattr(PG, "run_digest", lambda *a, **k: "quiet")
    monkeypatch.setattr(PG, "fleet_remote", lambda cfg, run=None, dry=False: [{"host": "rusty", "error": "ssh rc=255"}])
    assert PG.main(["fleet"]) == 1
    monkeypatch.setattr(PG, "fleet_remote", lambda cfg, run=None, dry=False: [{"host": "rusty"}])
    assert PG.main(["fleet"]) == 0


def test_failed_swap_blocks_the_pm2_software_upgrade_in_the_same_run_and_node_is_saved_first(tmp_path):
    # Red if: daemon swap failed (unknown) yet pm2 software still upgraded (restarts the daemon again over a partial dump); node result saved only after the swap, so an interruption reports unknown
    st, run = _node_world()
    path = tmp_path / "g.json"
    seen = {}

    def swap(host):
        seen["saved_before_swap"] = json.loads(path.read_text()).get("tried", {})
        return {"status": "failed", "detail": "services did not all come back", "from": "26.13.1", "to": "26.15.1"}
    r = _global(tmp_path, run, swap)
    res = {x["name"]: x for x in r["results"]}
    assert res["node"]["status"] == "fixed" and res["pm2-daemon"]["status"] == "unknown"
    assert res["pm2"]["status"] == "skipped" and "not upgrading pm2" in res["pm2"]["detail"]
    assert seen["saved_before_swap"] is not None and not any(v == "started" for k, v in seen["saved_before_swap"].items() if "node" in k)


def test_pid_recycled_during_a_slow_recheck_is_not_signalled(world):
    # Red if: the pm2 re-check blocks for tens of seconds and the pid is taken over; signalling by number afterwards kills the replacement
    cmd = "node /home/alex/Personal/Gideon/services/bark_server/src/server.js"
    world["ps_extra"].append((900, 77, ME, "??", "00:10:00", cmd))
    world["alive"].add(900)
    v = J.Verdict(900, "pm2_dupe", J.REAP, J.OK_DUPE, "", cmd, 600.0)

    def slow_ok(v, cur):                                   # the re-check "passes", but pid 900 became another program meanwhile
        world["ps_extra"][-1] = (900, 77, ME, "??", "00:00:03", "/usr/bin/something-else")
        return None
    out = PG.reap_one(v, 3, run=world["run"], kill=world["kill"], sleep=lambda s: None, recheck=slow_ok)
    assert out["result"] == "changed" and world["killed"] == []


def test_ps_failure_is_not_an_empty_table_and_concurrent_ticks_do_not_both_act(world, tmp_path):
    # Red if: ps failure taken as "no processes": observation advances, samples cleared, exit 0; two concurrent ticks signal the same pid
    bad = lambda argv, timeout=30: (1, "")
    rep = PG.tick(cfg(), "friday", d=tmp_path, run=bad, swap_io=NoPm2(), now=1_700_000_000.0, out=lambda *_: None)
    assert rep["mode"] == "error" and not (tmp_path / "state.json").exists()
    with (tmp_path / "tick.lock").open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        rep = tick(world, tmp_path, enforce_override=False)
    assert rep["mode"] == "busy" and world["killed"] == []


def test_redact_masks_url_userinfo_and_real_push_keeps_stdout_clean(monkeypatch, capsys):
    # Red if: the password in `https://user:pass@host` reaches events / JSON; the notify client prints rejection text to stdout, into `tick --json` / swscan JSON
    assert "s3cret" not in PG.redact("curl https://bob:s3cret@example.com/x")
    from gideon import notifyclient
    monkeypatch.setattr(notifyclient, "push", lambda *a: print("rejected: x") or "failed")
    assert PG.real_push("t", "b", "c", "r") == "failed"
    cap = capsys.readouterr()
    assert cap.out == "" and "rejected" in cap.err


def test_ambiguous_env_text_is_unreadable(monkeypatch):
    # Red if: macOS ps eww joins command line and env; a KEY=old-session on the command line is taken and hides the live dispatch in the real env
    monkeypatch.setattr(PG, "_proc_fs", lambda: False)
    assert PG.read_env(5, ("K",), lambda a, t=30: (0, "claude K=old PATH=/bin K=live")) is None


def test_observe_period_would_swap_also_holds_back_the_pm2_software_upgrade(tmp_path):
    # Red if: while observing (swap only "would"), the same round's pm2 upgrade still restarts / updates the daemon, bypassing the gate and per-service readback
    st, run = _node_world()
    r = _global(tmp_path, run, lambda host: {"status": "would_swap", "detail": "observing", "from": "26.13.1", "to": "26.15.1"})
    res = {x["name"]: x for x in r["results"]}
    assert res["pm2-daemon"]["status"] == "skipped" and res["pm2"]["status"] == "skipped" and "not upgrading pm2" in res["pm2"]["detail"]


# ---- whole-verdict re-check before acting (bl-afb2e2f4) ----
LEAK_DIR = "/t/gideon-run-4242-1"


def judged(world, pid=100):
    """Judge the pid once the way a tick does (cwd / env / CPU) and return (pol, verdict)."""
    rows = PG.ps_rows(world["run"])
    pol = PG.make_policy(cfg(), rows)
    v = J.judge(next(p for p in PG.to_procs(rows, pol, world["run"]) if p.pid == pid), pol)
    assert v.verdict == J.REAP
    return pol, v


def reap(world, pol, v, **kw):
    clock = {"t": 0.0}
    return PG.reap_one(v, 2, run=world["run"], kill=kw.pop("kill", world["kill"]), sleep=lambda s: clock.update(t=clock["t"] + s),
                       clock=lambda: clock["t"], recheck=PG.reap_recheck(pol, 2, world["run"]),
                       recheck_kill=PG.reap_recheck(pol, 2, world["run"], after_term=True), **kw)


def with_run(world, match, reply):
    inner = world["run"]
    world["run"] = lambda argv, timeout=30: reply if match(argv) else inner(argv, timeout)


def resumed_cpu(w, pol):
    w["cpu"][100] = "0:09.00"


def redispatched(w, pol):
    pol.dispatch_live = lambda sid: sid == "dead-session"


def moved_to_company(w, pol):
    with_run(w, lambda a: a[0] == "lsof", (0, "p100\nn/home/alex/Work/Auto/dev_harness"))


def env_now_live(w, pol):
    with_run(w, lambda a: a[:2] == ["ps", "eww"], (0, "claude PATH=/bin GIDEON_DISPATCH_SESSION=live-1"))


def env_unreadable(w, pol):
    with_run(w, lambda a: a[:2] == ["ps", "eww"], (1, ""))


def cwd_unreadable(w, pol):
    with_run(w, lambda a: a[0] == "lsof", (1, ""))


@pytest.mark.parametrize("change", [resumed_cpu, redispatched, moved_to_company, env_now_live, env_unreadable, cwd_unreadable])
def test_whole_verdict_is_rejudged_right_before_the_signal(world, change):
    # Red if: only command line / age / orphanhood re-read before acting — resumed work, re-dispatch, moved into a company dir, unreadable evidence still killed
    pol, v = judged(world)
    change(world, pol)
    out = reap(world, pol, v)
    assert out["result"] == "changed" and "should no longer be reaped" in out["detail"] and world["killed"] == []


def test_unchanged_orphan_still_gets_reaped_through_the_recheck(world):
    # Red if: the re-check overdoes it and reaps nothing even when unchanged (cleanup dead)
    pol, v = judged(world)
    assert reap(world, pol, v)["result"] == "terminated" and world["killed"] == [(100, signal.SIGTERM)]


def test_no_sigkill_when_redispatched_during_term_wait_but_shutdown_cpu_does_not_block_it(world):
    # Red if: KILL after re-dispatch during the TERM wait; or shutdown CPU counted as "working again" so TERM survivors are never collected
    pol, v = judged(world)

    def relive(pid, sig):
        world["killed"].append((pid, sig))
        pol.dispatch_live = lambda sid: True
    out = reap(world, pol, v, kill=relive)
    assert out["result"] == "survived" and world["killed"] == [(100, signal.SIGTERM)]
    world["killed"].clear()
    pol, v = judged(world)

    def stubborn(pid, sig):
        world["killed"].append((pid, sig))
        world["cpu"][100] = "0:30.00"
        if sig == signal.SIGKILL:
            world["alive"].discard(pid)
    assert reap(world, pol, v, kill=stubborn)["result"] == "killed"
    assert [s for _, s in world["killed"]] == [signal.SIGTERM, signal.SIGKILL]


@pytest.mark.parametrize("flip", ["cpu", "dispatch"])
def test_tick_rejudges_each_queued_process_not_the_batch_snapshot(world, tmp_path, monkeypatch, flip):
    # Red if: tick judges the batch once and signals all (re-check not wired): the second resumes / is re-dispatched during the first and is still killed
    world["ps_extra"].append((200, 1, ME, "??", "06:00:00", "/home/alex/.local/bin/claude -p --session-id second"))
    world["alive"].add(200)
    real, state = PG.make_policy, {"live": False}

    def policy(c, rows, idle=None):
        pol = real(c, rows, idle)
        pol.idle, pol.dispatch_live = (lambda p: True), lambda sid: sid == "live-1" or (sid == "second" and state["live"])
        return pol
    monkeypatch.setattr(PG, "make_policy", policy)
    inner = world["kill"]

    def kill(pid, sig):
        inner(pid, sig)
        if flip == "cpu":
            world["cpu"][200] = "0:20.00"
        else:
            state["live"] = True
    world["kill"] = kill
    rep = tick(world, tmp_path, cfg(dev_harness_stopped=True, enforce_after="2020-01-01", observe_days=0), enforce_override=True)
    assert [p for p, _ in world["killed"]] == [100]
    assert {r["pid"]: r["result"] for r in rep["reaped"]} == {100: "terminated", 200: "changed"}


def test_identity_is_one_ps_snapshot(world):
    # Red if: parent name from a second ps query (pid can change between queries / before kill)
    world["calls"].clear()
    cur = PG._identity(100, world["run"])
    assert (cur.ppid, cur.parent, cur.cmdline) == (1, "launchd", AGENT) and [a[:2] for a in world["calls"]] == [["ps", "-axo"]]


def test_ps_failure_is_not_reported_as_the_process_being_gone(world):
    # Red if: unreadable ps taken as "process gone": gone before acting; terminated / killed after TERM (claimed without reading) or KILL anyway
    pol, v = judged(world)
    ok = world["run"]
    broken = lambda argv, timeout=30: (1, "")
    out = PG.reap_one(v, 2, run=broken, kill=world["kill"], sleep=lambda s: None)
    assert out["result"] == "skipped" and world["killed"] == []
    down = {"on": False}

    def kill(pid, sig):
        world["killed"].append((pid, sig))
        down["on"] = True
    clock = {"t": 0.0}
    out = PG.reap_one(v, 2, run=lambda a, t=30: broken(a, t) if down["on"] else ok(a, t), kill=kill,
                      sleep=lambda s: clock.update(t=clock["t"] + s), clock=lambda: clock["t"])
    assert out["result"] == "unknown" and [s for _, s in world["killed"]] == [signal.SIGTERM]


def test_cached_idle_is_dropped_when_cpu_grows_before_the_next_sample():
    # Red if: judged idle at the last sample, CPU surges before the next one, still treated as idle
    r = {"cpu_sample_min_s": 1800, "cpu_idle_max_s": 30}
    st = {}
    p = lambda cpu, age: J.Proc(100, 1, ME, "??", age, "claude -p", cpu_s=cpu)
    PG.make_idle(st, r, 10_000.0)(p(100.0, 5 * H))
    assert PG.make_idle(st, r, 12_000.0)(p(105.0, 5 * H + 2000)) is True
    assert PG.make_idle(st, r, 12_060.0)(p(200.0, 5 * H + 2060)) is False


@pytest.mark.parametrize("cmd", ["/bin/sh ./serve.sh", "/usr/bin/sleep 999", "/bin/sleep 999",
                                 "/Library/Developer/CommandLineTools/usr/bin/python3 -m http.server"])
def test_system_path_leftovers_in_a_test_dir_are_recognised(world, cmd):
    # Red if: no cwd for orphans on system paths → sh / sleep leftovers started in a test dir never recognized
    world["ps_extra"].append((700, 1, ME, "??", "00:30:00", cmd))
    world["alive"].add(700)
    with_run(world, lambda a: a[0] == "lsof", (0, f"p700\nn{LEAK_DIR}"))
    _, v = judged(world, 700)
    assert (v.kind, v.why) == ("test_leak", J.OK_TEST)


def test_cwd_candidates_are_not_truncated_on_a_busy_machine(monkeypatch):
    # Red if: with many orphans (hundreds for one user) past a cap, later leftovers get no cwd
    monkeypatch.setattr(PG, "_proc_fs", lambda: False)
    rows = PG.ps_rows(lambda a, t=30: (0, ps_text([(1000 + i, 1, ME, "??", "01:00:00", "/usr/libexec/d") for i in range(700)])))
    asked = []

    def run(argv, timeout=30):
        asked.extend(argv[argv.index("-p") + 1].split(","))
        return 0, ""
    PG.to_procs(rows, J.Policy(me_uid=ME), run)
    assert len(asked) == 700


@pytest.mark.parametrize("cmd", [
    "git clone https://ghq8Zk3nVx0LmPq7RtYw2@github.com/o/r.git", "curl https://api.telegram.org/bot123456:AAHk3nVx0LmPq7RtYw2Zk/send",
    "curl https://x.test/cb?access_key=q8Zk3nVx0LmPq7", "curl -u bob:q8Zk3nVx0Lm https://x.test", "curl -uq8Zk3nVx0Lm:x y",
    "mysql -pq8Zk3nVx0Lm -h db", "sshpass -p q8Zk3nVx0Lm ssh h", "tool --key q8Zk3nVx0Lm", "tool --auth=q8Zk3nVx0Lm",
    "curl -H Cookie: a=1; sid=q8Zk3nVx0Lm", "curl -H X-Auth-Token: q8Zk3nVx0Lm", "curl -H 'Authorization: token q8Zk3nVx0Lm'",
    "env PGPASSWORD=q8Zk3nVx0Lm psql", "tool q8Zk3nVx0LmPq7RtYw2", "tool --data {\"password\":\"q8Zk3nVx0Lm\"}",
    "tool eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.q8Zk3nVx0Lm", "tool AIzaSyD-q8Zk3nVx0LmPq7",
    "tool https://bob:pa/ss@q8Zk3nVx0Lm@host/x"])
def test_redact_is_default_deny_for_uncommon_credential_forms(cmd):
    # Red if: only common forms recognized: bare tokens in URLs / -u / -p / cookie / random positional strings reach events.jsonl and fleet output
    t = PG.redact(cmd, 500)
    for secret in ("q8Zk3nVx0Lm", "AAHk3nVx0Lm", "ghq8Zk3nVx"):
        assert secret not in t, t


def test_redact_keeps_what_is_needed_to_tell_processes_apart():
    # Red if: over-masking: events.jsonl no longer tells which process (script path, options, port, session id gone)
    for cmd in ("node /home/alex/Personal/Gideon/services/bark_server/src/server.js",
                "/home/alex/.local/bin/claude -p --session-id 00000000-1c32-4e73-9726-000000000000",
                "/Users/alex/Personal/Gideon/.venv/bin/python3.15 -m http.server --port 8780 --bind 192.0.2.3",
                "PM2 v7.1.4: God Daemon (/tmp/gideon-run-4242-1766000000/pm2)"):
        assert PG.redact(cmd, 500) == cmd


# ---- dev-review round 1 ----
def test_a_process_titled_like_a_reaper_does_not_orphan_its_children(world):
    # Red if: a parent merely titled systemd / launchd / init (with its own parent) has its child reaped as orphan
    rows = PG.ps_rows(lambda a, t=30: (0, ps_text([(1, 0, 0, "??", "1-00:00:00", "/sbin/launchd"), (50, 40, ME, "??", "09:00:00", "systemd"),
                                                    (60, 50, ME, "??", "09:00:00", AGENT), (70, 1, ME, "??", "09:00:00", "/lib/systemd/systemd --user"),
                                                    (80, 70, ME, "??", "09:00:00", AGENT)])))
    procs = {p.pid: p for p in PG.to_procs(rows, J.Policy(me_uid=ME), world["run"])}
    assert J.is_orphan(procs[60]) is False and J.is_orphan(procs[80]) is True


def test_cpu_growth_during_a_slow_recheck_stops_the_signal(world):
    # Red if: reading cwd / env / dispatch state takes time, work resumes, still signalled on the CPU snapshot from the start
    pol, v = judged(world)

    def slow(v, cur):
        world["cpu"][100] = "0:09.00"
        return None
    out = PG.reap_one(v, 2, run=world["run"], kill=world["kill"], sleep=lambda s: None, recheck=slow, cpu_max_s=2)
    assert out["result"] == "changed" and "CPU" in out["detail"] and world["killed"] == []


def test_tick_passes_the_final_cpu_check_for_agents(world, tmp_path, monkeypatch):
    # Red if: tick doesn't wire in that last CPU comparison
    def recheck(pol, cpu_max_s, run, after_term=False):
        def check(v, cur):
            world["cpu"][100] = "0:09.00"
            return None
        return check
    monkeypatch.setattr(PG, "reap_recheck", recheck)
    rep = tick(world, tmp_path, cfg(dev_harness_stopped=True, enforce_after="2020-01-01", observe_days=0), enforce_override=True)
    assert world["killed"] == [] and rep["reaped"][0]["result"] == "changed"


def test_dupe_candidates_carry_cwd_so_company_markers_in_cwd_are_seen(world):
    # Red if: duplicate candidates lack cwd; a process with company traits only in cwd reaped as a Gideon copy
    rows = PG.ps_rows(lambda a, t=30: (0, ps_text([(900, 77, ME, "??", "00:10:00", "node /x/s.js"), (500, 77, ME, "??", "09:00:00", "node /x/s.js")])))
    with_run(world, lambda a: a[0] == "lsof", (0, "p900\nn/home/alex/Work/Auto/dev_harness\np500\nn/x"))
    pol = J.Policy(me_uid=ME, owned_roots=["/x"], company_markers=["dev_harness"], realpath=lambda p: p)
    app = {"name": "s", "pid": 500, "status": "online", "exec_path": "/x/s.js", "args": [], "cron": False}
    with_run(world, lambda a: a[:2] == ["ps", "-axo"], (0, ps_text([(900, 77, ME, "??", "00:10:00", "node /x/s.js"), (500, 77, ME, "??", "09:00:00", "node /x/s.js")])))
    assert rows and J.judge_dupes(PG._dupe_procs(77, [app], pol, world["run"]), [app], 77, pol) == []
    with_run(world, lambda a: a[0] == "lsof", (1, ""))                  # lsof unreadable: ownership unknown, don't reap
    assert [(v.verdict, v.why) for v in J.judge_dupes(PG._dupe_procs(77, [app], pol, world["run"]), [app], 77, pol)] == [(J.KEEP, J.UNJUDGED)]


def test_tracked_copy_that_exits_while_cwd_is_being_read_is_not_counted_alive(world):
    # Red if: process table read before cwd: the pm2 copy exits meanwhile, still counted alive, the only copy reaped
    state = {"alive": True}
    both = [(900, 77, ME, "??", "00:10:00", "node /x/s.js"), (500, 77, ME, "??", "09:00:00", "node /x/s.js")]

    def run(argv, timeout=30):
        if argv[0] == "lsof":
            state["alive"] = False
            return 0, "p900\nn/x\np500\nn/x"
        return 0, ps_text(both if state["alive"] else both[:1])
    PG_proc = PG._dupe_procs(77, [], J.Policy(me_uid=ME), run)
    assert [p.pid for p in PG_proc] == [900]


def test_linux_deleted_suffix_is_stripped_only_for_an_unlinked_cwd(monkeypatch):
    # Red if: test dir deleted, cwd carries ` (deleted)`, leftover unrecognized; or a directory really so named loses the suffix
    monkeypatch.setattr(PG, "_proc_fs", lambda: True)
    monkeypatch.setattr(PG.os, "readlink", lambda p: "/t/gideon-run-4242-1 (deleted)")
    monkeypatch.setattr(PG, "_unlinked", lambda link: link == "/proc/7/cwd")
    assert PG.read_cwds([7, 8]) == {7: "/t/gideon-run-4242-1", 8: "/t/gideon-run-4242-1 (deleted)"}


def test_unlinked_reads_the_link_count(tmp_path):
    # Red if: an existing dir counted deleted; unreadable counted deleted
    assert PG._unlinked(str(tmp_path)) is False and PG._unlinked(str(tmp_path / "nope")) is False


def test_redact_masks_user_assignment_form():
    # Red if: `--user=name:password` takes the generic assignment branch and short passwords leak into events / fleet JSON
    for cmd in ("curl --user=bob:q8Zk3 https://x", "curl -u=bob:q8Zk3"):
        assert "q8Zk3" not in PG.redact(cmd, 500)


@pytest.mark.parametrize("when", [1, 2])
def test_dupe_is_not_signalled_if_the_pm2_copy_is_gone_in_the_last_snapshot(world, when):
    # Red if: the ps after the re-check looks only at the target: the pm2 copy is gone, TERM (when=1) / KILL (when=2) still sent to the only one left
    cmd = "node /x/s.js"
    both = [(900, 77, ME, "??", "00:10:00", cmd), (500, 77, ME, "??", "09:00:00", cmd)]
    state = {"gone": False, "passed": 0}

    def run(argv, timeout=30):
        if argv[0] == "lsof":
            return 0, "p900\nn/x\np500\nn/x"
        return 0, ps_text(both[:1] if state["gone"] else both)
    pol = J.Policy(me_uid=ME, owned_roots=["/x"], realpath=lambda p: p)

    class IO:
        def daemon(self): return {"pid": 77}
        def jlist(self): return [{"name": "s", "pid": 500, "pm2_env": {"status": "online", "pm_exec_path": "/x/s.js"}}]
    inner = PG.dupe_recheck(IO(), pol, 77, run)

    def check(v, cur):
        bad = inner(v, cur)
        state["passed"] += 1
        state["gone"] = state["passed"] >= when        # the pm2 copy exits right after the re-check passes
        check.need = getattr(inner, "need", None)
        return bad
    clock = {"t": 0.0}
    out = PG.reap_one(J.Verdict(900, "pm2_dupe", J.REAP, J.OK_DUPE, "", cmd, 600.0), 1, run=run, kill=world["kill"],
                      sleep=lambda s: clock.update(t=clock["t"] + s), clock=lambda: clock["t"], recheck=check)
    assert [s for _, s in world["killed"]] == ([] if when == 1 else [signal.SIGTERM])
    assert out["result"] == ("changed" if when == 1 else "survived")


@pytest.mark.parametrize("cmd", ["curl --user bob:aa q8Zk3 https://x", "curl -u bob:aa q8Zk3", "tool --password aa q8Zk3",
                                 "env PGPASSWORD=aa q8Zk3 psql", "sshpass -p aa q8Zk3 ssh h", "curl --oauth2-bearer q8zkabc https://x",
                                 "curl -b sid=aa q8Zk3"])
def test_redact_drops_the_rest_when_a_credential_may_contain_spaces(cmd):
    # Red if: credential split on whitespace and only the first word masked; the rest of a spaced password leaks
    t = PG.redact(cmd, 500)
    assert "q8Zk3" not in t and "q8zkabc" not in t, t


def test_redact_keeps_the_script_after_python_u():
    # Red if: every `-u` taken as a user switch: the script path after python -u is masked
    cmd = "/usr/bin/python3 -u /home/alex/x/run.py -p --session-id abc"
    assert PG.redact(cmd, 500) == cmd


@pytest.mark.parametrize("cmd", ["env COOKIE=q8Zk3nVx0Lm curl", "Cookie=q8Zk3nVx0Lm", "curl https://bob@host/a@q8Zk3nVx0Lm",
                                 "curl https://bob:q8Zk3nVx0Lm@host/p?to=a@b", "curl https://host/p?k=q8Zk3nVx0Lm&to=a@q8Zk3nVx0Lm"])
def test_redact_cookie_assignment_and_at_signs_in_urls(cmd):
    # Red if: `COOKIE=value` kept by the auth-header branch; an @ in URL path / query makes the credential printed as host
    assert "q8Zk3nVx0Lm" not in PG.redact(cmd, 500)


# ---- dev-review counted round 2 ----
def test_no_sigkill_when_the_parent_changes_between_term_and_kill(world):
    # Red if: the parent changed (daemon exited) in the last ps before SIGKILL, KILL sent on pid + command line alone
    pol, v = judged(world)
    state = {"moved": False}
    ok = world["run"]

    def run(argv, timeout=30):
        if argv[:2] == ["ps", "-axo"] and state["moved"]:
            return 0, ps_text([(100, 7, ME, "??", "05:00:00", AGENT)])
        return ok(argv, timeout)

    def late(v, cur):
        state["moved"] = True
        return None
    clock = {"t": 0.0}
    out = PG.reap_one(v, 1, run=run, kill=lambda p, s: world["killed"].append((p, s)), sleep=lambda s: clock.update(t=clock["t"] + s),
                      clock=lambda: clock["t"], recheck_kill=late)
    assert out["result"] == "survived" and [s for _, s in world["killed"]] == [signal.SIGTERM]


@pytest.mark.parametrize("cmd", ["sshpass -p -q8Zk3 ssh h", "tool --password -q8Zk3", "curl -H X-API-Key:q8Zk3 https://x",
                                 "curl -H 'X-Auth-Token:q8Zk3'", "curl -H Authorization:q8Zk3"])
def test_redact_dash_leading_passwords_and_glued_headers(cmd):
    # Red if: a password starting with - passes as the next option; glued `name:value` headers leak
    assert "q8Zk3" not in PG.redact(cmd, 500)


def test_orphaned_python_m_copy_is_collected_end_to_end_and_env_is_read_only_for_candidates(world, tmp_path, monkeypatch):
    # Red if: collection reads no cwd / pm2 env for stray candidates (never collected); reads env of every orphan; pre-signal re-check can't recognize the stray
    mcp = str(Path(__file__).resolve().parents[1] / "bin" / "gideon-mcp")      # the real wrapper script: the module name is read from it
    cmd = "/v/bin/python -m gideon.mcpgw.cli serve"
    world["ps_extra"] += [(77, 1, ME, "??", "10-00:00:00", "PM2 v7.1.4: God Daemon (/home/alex/.pm2)"),
                          (500, 77, ME, "??", "09:00:00", cmd), (900, 1, ME, "??", "00:10:00", cmd),
                          (901, 1, ME, "??", "00:10:00", "/usr/bin/sleep 100")]
    world["alive"] |= {77, 500, 900, 901}
    read = []
    monkeypatch.setattr(PG, "read_pm2_env", lambda pid: read.append(pid) or {"PM2_HOME": "/home/alex/.pm2", "name": "public-mcp", "pm_exec_path": mcp})
    monkeypatch.setattr(PG, "read_argv", lambda pid: tuple(cmd.split()))
    old_make = PG.make_policy

    def make(c, rows, idle=None):
        return dataclasses.replace(old_make(c, rows, idle), owned_roots=[str(Path(mcp).parents[1])])
    monkeypatch.setattr(PG, "make_policy", make)

    class Pm2(NoPm2):
        def daemon(self): return {"pid": 77}
        def jlist(self): return [{"name": "public-mcp", "pid": 500, "pm2_env": {"status": "online", "pm_exec_path": mcp, "args": ["serve"]}}]
    clock = {"t": 0.0}
    c = cfg(dev_harness_stopped=True, enforce_after="2020-01-01", observe_days=0)
    rep = PG.tick(c, "server", d=tmp_path, run=world["run"], kill=world["kill"], sleep=lambda s: clock.update(t=clock["t"] + s), clock=lambda: clock["t"],
                  swap_io=Pm2(), now=1_700_000_000.0, enforce_override=True, out=lambda *_: None)
    got = {r["pid"]: r["result"] for r in rep["reaped"] if r["kind"] == "pm2_dupe"}
    assert got == {900: "terminated"} and (500, signal.SIGTERM) not in world["killed"]
    assert set(read) == {900}


def test_the_whole_twin_chain_must_still_stand_before_the_signal():
    # Red if: only the twin itself checked: the app main process / daemon above just exited and the chain moved, pm2 no longer manages the twin yet it is reaped
    rows = [(900, 1, ME, "??", "00:10:00", "w --bot"), (500, 77, ME, "??", "09:00:00", "w"), (501, 500, ME, "??", "09:00:00", "w --bot")]
    run = lambda argv, timeout=30: (0, ps_text(rows))
    chain = [(501, "w --bot", 500), (500, "w", 77)]
    assert PG._identity(900, run, chain).pid == 900
    rows[1] = (500, 1, ME, "??", "09:00:00", "w")
    with pytest.raises(PG.PeerGone):
        PG._identity(900, run, chain)


def test_orphan_proof_is_only_read_from_proc(world, monkeypatch):
    # Red if: a `name=…` inside another value in mac's mixed ps eww taken as env, a hand-started process recognized as a pm2 copy
    with_run(world, lambda a: a[:2] == ["ps", "-axo"], (0, ps_text([(900, 1, ME, "??", "00:10:00", "python /x/s.py")])))
    pol = J.Policy(me_uid=ME, owned_roots=["/x"], realpath=lambda p: p)
    app = {"name": "s", "pid": 500, "status": "online", "exec_path": "/x/s.py", "args": [], "cron": False}
    assert PG._dupe_procs(77, [app], pol, world["run"])[0].env == {J.ENV_UNREADABLE: "1"}


@pytest.mark.skipif(not Path("/proc/self/cmdline").exists(), reason="only Linux has /proc")
def test_read_argv_keeps_argument_boundaries():
    # Red if: cmdline split on whitespace: an argument with spaces and two arguments look the same
    import os
    assert PG.read_argv(os.getpid()) and PG.read_argv(2 ** 22 + 1) is None
