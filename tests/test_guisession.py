# -*- coding: utf-8 -*-
"""friday / rusty GUI session self-heal + Spotlight: target-machine script, rules, two graphs. Remote / clock / push / checkpoints are all fake."""
from __future__ import annotations

import base64
import contextlib
import json
import os
import stat
from types import SimpleNamespace

import pytest

from gideon import config as C
from gideon.adapters import flowgraph as FG
from gideon.connectors._remote import RemoteOutcomeUnknown
from gideon.core.executor import BeforeEffectError
from gideon.hostguard import guisession as G
from gideon.hostguard import guisession_flow as F
from gideon.node import gui_session as N

DOC = C.REPO_ROOT / "docs" / "design" / "gui-session.md"
SPOT_OFF = {v: "off" for v in N.SPOT_VOLS}


# ---------------------------------------------------------------- target-machine script

def fake_run(table: dict, calls: list | None = None):
    """(rc, out, err) by keyword found in argv; not registered = cannot tell."""
    def run(argv, timeout=15):
        if calls is not None:
            calls.append(list(argv))
        line = " ".join(argv)
        for key, val in table.items():
            if key in line:
                return val
        return None, "", "?"
    return run


@pytest.mark.parametrize("console,domain,lw,want", [
    ("alex", False, False, "present"), ("root", True, False, "present"), ("root", False, True, "present"),
    ("root", False, False, "lost"), ("root", None, False, "unknown"), (None, False, False, "unknown"),
    ("root", False, None, "unknown")])
def test_session_judged_lost_only_when_all_three_say_so(console, domain, lw, want):
    # Red if: any evidence unreadable / says present, yet judged lost (would trigger a reboot); all three say no but not judged so
    assert N.judge("alex", console, domain, lw) == want


def test_session_reads_launchctl_domain_codes():
    # Red if: an unknown launchctl exit code is taken as "no such domain"
    run = fake_run({"stat": (0, "root\n", ""), "launchctl": (125, "", ""), "pgrep": (1, "", "")})
    assert N.session(run, "alex", 501)[0] == "lost"
    run = fake_run({"stat": (0, "root\n", ""), "launchctl": (5, "", ""), "pgrep": (1, "", "")})
    assert N.session(run, "alex", 501)[0] == "unknown"


def test_someone_using_signals_are_read():
    # Red if: screen sharing connected / terminal just used / keyboard-mouse idle read in the wrong unit
    net = "tcp4 0 0 10.0.1.9.5900 10.0.1.2.5555 ESTABLISHED\ntcp4 0 0 *.5900 *.* LISTEN\n"
    assert N.screen_share(fake_run({"netstat": (0, net, "")})) is True
    assert N.screen_share(fake_run({"netstat": (0, "tcp4 0 0 *.5900 *.* LISTEN\n", "")})) is False
    assert N.screen_share(fake_run({})) is None
    assert N.hid_idle_s(fake_run({"ioreg": (0, '  "HIDIdleTime" = 67000000000\n', "")})) == 67
    assert N.hid_idle_s(fake_run({"ioreg": (0, "nothing", "")})) is None
    who = ("alex     console  Dec 20 16:34 03:58   179\n"
           "alex     ttys001  Dec 22 10:00 00:07   555 (10.0.1.3)\n")
    assert N.tty_idle_s(fake_run({"who": (0, who, "")})) == 420          # the console line does not count
    assert N.tty_idle_s(fake_run({"who": (0, "", "")})) == -1
    assert N.tty_idle_s(fake_run({})) is None
    assert [N.parse_idle(w) for w in (".", "old", "01:02", "??")] == [0, 86400, 3720, 0]


def test_busy_reports_marks_not_command_lines():
    # Red if: command lines carrying credentials are passed back to the controller as is (they end up in checkpoints / logs)
    out = "git push https://x:secretvalue@host main\n/bin/zsh\n"
    assert N.busy(fake_run({"ps": (0, out, "")})) == ["git push"]


def test_spotlight_parses_mdutil_and_lists_other_enabled_volumes():
    # Red if: a system volume with indexing on is read as off; unreadable read as off; other volumes with indexing on are missed
    out = ("/:\n\tIndexing enabled. \n/System/Volumes/Data:\n\tIndexing and searching disabled.\n"
           "/System/Volumes/Preboot:\n\tIndexing disabled.\n/Users/Shared/x:\n\tError: unknown indexing state.\n"
           "/Volumes/Models:\n\tIndexing enabled. \n")
    vols, other = N.spotlight(fake_run({"mdutil": (0, out, "")}))
    assert vols == {"/": "on", "/System/Volumes/Data": "off", "/System/Volumes/Preboot": "off"}
    assert other == ["/Volumes/Models"]
    assert set(N.spotlight(fake_run({}))[0].values()) == {"unknown"}


def fake_lstat(monkeypatch, uid=0, mode=stat.S_IFREG | 0o755):
    monkeypatch.setattr(N.os, "lstat", lambda p: SimpleNamespace(st_uid=uid, st_mode=mode))


def test_root_entry_ok_only_when_root_owned_and_sudo_allows(monkeypatch):
    # Red if: a user-writable script is still sudo'ed; sudo asking a password counts as usable; the probe passes a subcommand (would really act)
    usage = (2, "", "usage: devharness-gui ... | reboot-if-no-gui [--dry-run] | spotlight-off")
    calls: list = []
    fake_lstat(monkeypatch)
    assert N.entry_state(fake_run({"sudo": usage}, calls)) == "ok"
    assert calls == [["/usr/bin/sudo", "-k", "-n", "/usr/local/sbin/devharness-gui"]]
    assert N.entry_state(fake_run({"sudo": (1, "", "sudo: a password is required")})) != "ok"
    fake_lstat(monkeypatch, uid=501)
    assert N.entry_state(fake_run({"sudo": usage})) != "ok"
    fake_lstat(monkeypatch, mode=stat.S_IFREG | 0o777)
    assert N.entry_state(fake_run({"sudo": usage})) != "ok"
    monkeypatch.setattr(N.os, "lstat", lambda p: (_ for _ in ()).throw(OSError()))
    assert "not installed" in N.entry_state(fake_run({}))


@pytest.mark.parametrize("bad", [
    {"op": "rm"}, {"op": "probe", "browser": {"port": 80, "label": "x"}},
    {"op": "probe", "browser": {"port": 9333, "label": "a b;c"}}, {"op": "probe", "dev_harness_state": "/etc/passwd"},
    {"op": "heal", "heal": ["sshd"]}, {"op": "reboot"}, {"op": "reboot", "in_use_idle_s": 0}])
def test_payload_whitelist(bad):
    # Red if: an arbitrary op / label / path, or a reboot without "idle for how long", is accepted
    with pytest.raises(ValueError):
        N.check_payload(bad)


def node_obs(**kw):
    base = {"session": "lost", "off_file": False, "screen_share": False, "hid_idle_s": 5000.0, "tty_idle_s": -1,
            "entry": "ok"}
    base.update(kw)
    return base


@pytest.mark.parametrize("obs,why", [
    ({"session": "present"}, "not-lost"), ({"session": "unknown"}, "not-lost"), ({"off_file": True}, "off-file"),
    ({"screen_share": True}, "screen-share"), ({"screen_share": None}, "screen-share"), ({"hid_idle_s": 30.0}, "in-use"),
    ({"hid_idle_s": None}, "in-use"), ({"tty_idle_s": 60}, "in-use"), ({"tty_idle_s": None}, "in-use"),
    ({"entry": "no"}, "no-entry")])
def test_reboot_op_rechecks_on_target_and_does_not_call_root(monkeypatch, obs, why):
    # Red if: Alex connected / the session came back between the controller's look and the action, yet root reboot is still called
    calls: list = []
    monkeypatch.setattr(N, "facts", lambda run, p, now=None: node_obs(**obs))
    res = N.reboot(fake_run({}, calls), {"op": "reboot", "in_use_idle_s": 900})
    assert res == {"called": False, "why": why} and calls == []


def test_reboot_op_calls_exactly_the_narrow_entry(monkeypatch):
    # Red if: the root command gets more / fewer arguments
    calls: list = []
    monkeypatch.setattr(N, "facts", lambda run, p, now=None: node_obs())
    res = N.reboot(fake_run({"sudo": (0, "REBOOTING ok", "")}, calls), {"op": "reboot", "in_use_idle_s": 900})
    assert res["called"] and res["rc"] == 0
    assert calls == [["/usr/bin/sudo", "-n", "/usr/local/sbin/devharness-gui", "reboot-if-no-gui"]]
    calls.clear()
    N.rehearse(fake_run({"sudo": (3, "REFUSE gui-present", "")}, calls), {})
    assert calls[0][-2:] == ["reboot-if-no-gui", "--dry-run"]


def test_spotlight_op_reads_back_instead_of_trusting_rc():
    # Red if: rc 0 from the root entry alone counts as turned off
    out = "/:\n\tIndexing enabled. \n"
    res = N.spotlight_off(fake_run({"sudo": (0, "", ""), "mdutil": (0, out, "")}), {})
    assert res["spotlight"]["/"] == "on"


def test_heal_only_with_a_session_and_never_kills(monkeypatch):
    # Red if: loads while there is no session; kickstart with -k kills what is running; an unloaded one is not loaded
    monkeypatch.setattr(N, "session", lambda run, u, i: ("lost", ""))
    p = {"op": "heal", "heal": ["browser", "pm2"], "browser": {"port": 9333, "label": "me.gideon.ego-klasso"}}
    calls: list = []
    assert N.heal(fake_run({}, calls), p)["done"] == [] and calls == []
    monkeypatch.setattr(N, "session", lambda run, u, i: ("present", ""))
    res = N.heal(fake_run({"kickstart": (113, "", ""), "bootstrap": (0, "", "")}, calls), p)
    assert [d["rc"] for d in res["done"]] == [0, 0]
    assert all("-k" not in c for c in calls)
    assert calls[0][-1].endswith("/me.gideon.ego-klasso") and calls[2][-1].endswith("/com.PM2")


def test_pm2_read_passively_never_runs_pm2(tmp_path):
    # Red if: a pm2 command is run (if the daemon just exited, it starts another inside the ssh session); a reused pid is taken for the daemon; a stopped process counts as online
    home = str(tmp_path)
    assert N.pm2_names(fake_run({}), home) == []                          # no pm2.pid = no daemon
    pids = tmp_path / ".pm2" / "pids"
    pids.mkdir(parents=True)
    (tmp_path / ".pm2" / "pm2.pid").write_text("100")
    (pids / "b-web-0.pid").write_text("201")
    (pids / "gone-1.pid").write_text("999")                               # process gone
    (pids / "reused-2.pid").write_text("202")                             # pid given to someone else (parent is not the daemon)
    table = ("  100     1 PM2 v7: God Daemon (/x/.pm2)\n  201   100 node /x/b.js\n  202     1 /bin/zsh\n")
    calls: list = []
    assert N.pm2_names(fake_run({"/bin/ps": (0, table, "")}, calls), home) == ["b-web"]
    assert [c[0] for c in calls] == ["/bin/ps"]
    assert N.pm2_names(fake_run({"/bin/ps": (0, "  100     1 /bin/zsh\n  201   100 node\n", "")}), home) == []
    assert N.pm2_names(fake_run({}), home) is None                        # ps unreadable = cannot tell


def test_reboot_reads_who_is_using_last_and_skips_slow_probes(monkeypatch):
    # Red if: tens of seconds of slow probes run between looking for a user and calling reboot (someone connecting meanwhile gets cut off)
    order: list = []
    for name in ("hid_idle_s", "tty_idle_s", "screen_share", "spotlight", "pm2_names", "browser_up"):
        monkeypatch.setattr(N, name, lambda *a, _n=name, **k: (order.append(_n), False if _n == "screen_share" else 5000)[1])
    monkeypatch.setattr(N, "session", lambda run, u, i: ("lost", ""))
    monkeypatch.setattr(N, "entry_state", lambda run: (order.append("entry"), "ok")[1])
    res = N.reboot(fake_run({"ps": (0, "", ""), "sudo": (0, "REBOOTING ok", "")}), {"op": "reboot", "in_use_idle_s": 900})
    assert res["called"] and order == ["entry", "hid_idle_s", "tty_idle_s", "screen_share"]


@pytest.mark.parametrize("setup,why", [("devharness", "dev-harness"), ("off", "off switch")])
def test_target_heal_stays_out_when_told_to(tmp_path, monkeypatch, setup, why):
    # Red if: switch off / dev-harness took over again, yet the target still loads login items
    monkeypatch.setattr(N, "me", lambda: ("alex", 501, str(tmp_path)))
    monkeypatch.setattr(N, "session", lambda run, u, i: ("present", ""))
    state = tmp_path / N.DEV_HARNESS_STATE_NAME
    p = {"op": "heal", "heal": ["pm2"], "dev_harness_state": str(state), "takeover_after_s": 1800}
    if setup == "devharness":
        state.write_text("{}")
    else:
        (tmp_path / ".config" / "devharness").mkdir(parents=True)
        (tmp_path / ".config" / "devharness" / "gui-selfheal.off").write_text("")
    calls: list = []
    res = N.heal(fake_run({}, calls), p)
    assert res["done"] == [] and why in res["why"] and calls == []


def test_node_main_prints_json_error_for_bad_input(capsys):
    # Red if: bad arguments print no JSON (the controller cannot parse it)
    assert N.main([base64.b64encode(b'{"op": "x"}').decode()]) == 1
    assert "error" in json.loads(capsys.readouterr().out)


# ---------------------------------------------------------------- rules

def conf(**kw) -> G.Conf:
    base = dict(controller="server", armed=True, lost_min_s=600, in_use_idle_s=900, busy_wait_max_s=3600,
                boot_wait_s=1200, no_reboot_s=900, takeover_after_s=1800, transient_alert_after=3,
                machines=(G.Machine("friday", "friday", "~/a/gui-selfheal-state.json", 9333, "me.gideon.ego-klasso"),))
    base.update(kw)
    return G.Conf(**base)


def obs(**kw) -> dict:
    base = {"session": "present", "evidence": "e", "boot_time": 1000, "hid_idle_s": 5000.0, "screen_share": False,
            "tty_idle_s": -1, "busy": [], "autologin_ok": True, "off_file": False, "dev_harness_age_s": None,
            "entry": "ok", "spotlight": dict(SPOT_OFF), "other_indexed": [], "browser": True, "pm2": ["p1"]}
    base.update(kw)
    return base


def lost(**kw) -> dict:
    return obs(session="lost", browser=False, **kw)


@pytest.mark.parametrize("kw,code", [
    ({"dev_harness_age_s": 100}, "observe"), ({"off_file": True}, "disabled"), ({"boot_time": None}, "cannot-judge"),
    ({"screen_share": True}, "screen-share"), ({"screen_share": None}, "cannot-judge"), ({"hid_idle_s": None}, "cannot-judge"),
    ({"hid_idle_s": 100}, "in-use"), ({"tty_idle_s": 10}, "in-use"), ({"autologin_ok": False}, "no-autologin"),
    ({"entry": "not installed"}, "no-entry")])
def test_blocker_reasons(kw, code):
    # Red if: a case that should block the reboot is let through
    assert G.blocker(lost(**kw), conf())[0] == code


def test_takeover_when_dev_harness_stops_touching_its_state():
    # Red if: dev-harness stopped (state file stale / gone / retired) but this side still only watches; or this side acts while it runs
    assert G.blocker(lost(dev_harness_age_s=1700), conf())[0] == "observe"
    assert G.blocker(lost(dev_harness_age_s=1900), conf()) is None
    assert G.blocker(lost(dev_harness_age_s=None), conf()) is None
    assert G.blocker(lost(), conf(armed=False))[0] == "disabled"


@pytest.mark.parametrize("res,kind", [
    ({"called": False, "why": "in-use"}, "transient"), ({"called": True, "rc": 0, "out": "REBOOTING ok"}, "requested"),
    ({"called": True, "rc": None, "out": ""}, "requested"), ({"called": True, "rc": 255, "out": ""}, "requested"),
    ({"called": True, "rc": 4, "out": "x: REFUSE cap limit"}, "burned"), ({"called": True, "rc": 4, "out": "REFUSE cooldown"}, "burned"),
    ({"called": True, "rc": 4, "out": "REFUSE uptime"}, "transient"), ({"called": True, "rc": 3, "out": "REFUSE gui-present"}, "transient"),
    ({"called": True, "rc": 3, "out": "REFUSE filevault"}, "no-autologin"), ({"called": True, "rc": 5, "out": ""}, "disabled"),
    ({"called": True, "rc": 1, "out": "sudo: password"}, "entry")])
def test_classify_reboot(res, kind):
    # Red if: an unknown result counts as "not sent" (would send again); an anti-storm refusal counts as temporary (would keep hitting root)
    assert G.classify_reboot(res) == kind


def test_repo_config_loads_and_floors_hold(tmp_path):
    # Red if: the in-repo config fails to load; thresholds can be set looser than the root side's
    c = G.load_conf()
    assert c.controller == "server" and {m.id for m in c.machines} == {"friday", "rusty"}
    assert c.machine("friday").browser_port == 9333 and not c.machine("rusty").browser_port
    text = (C.REPO_ROOT / "config" / "gui_session.toml").read_text(encoding="utf-8")
    for bad in (text.replace("lost_min_s = 600", "lost_min_s = 10"), text.replace('controller = "server"', 'controller = "friday"'),
                text.replace("browser_port = 9333", "browser_port = 0"), text.replace("armed = true", 'armed = "yes"')):
        (tmp_path / "config").mkdir(exist_ok=True)
        (tmp_path / "config" / "gui_session.toml").write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            G.load_conf(tmp_path, registry=C.load(check_handlers=False))


def test_service_is_registered_on_the_controller():
    # Red if: the timer is not registered / registered on the machine that can lose its session
    import tomllib
    rows = tomllib.loads((C.REPO_ROOT / "config" / "services.toml").read_text(encoding="utf-8"))["service"]
    row = next(r for r in rows if r["id"] == "gui-session")
    assert row["host"] == G.load_conf().controller and row["owner"] == "gideon-hosts"


# ---------------------------------------------------------------- graphs

class World:
    """Both ends faked: target state, clock, remote call log, push log."""

    def __init__(self, tmp_path, **cf):
        self.t = 1_000_000.0
        self.state = obs()
        self.calls: list = []
        self.pushes: list = []
        self.push_status = "succeeded"
        self.reboot_result: object = {"called": True, "rc": 0, "out": "REBOOTING ok"}
        self.spot_result: object = {"rc": 0, "spotlight": dict(SPOT_OFF)}
        self.heal_result: object = {"done": []}
        self.saver = FG.memory_checkpointer()
        self.env = F.Env(conf=conf(**cf), store=F.Store(tmp_path), remote=self.remote, push=self.push,
                         now=lambda: self.t, checkpointer=lambda: contextlib.nullcontext(self.saver))

    def remote(self, m, body):
        self.calls.append(body["op"] if body["op"] != "heal" else f"heal:{','.join(body['heal'])}")
        op = body["op"]
        if op == "probe":
            if self.state is None:
                raise BeforeEffectError("ssh: Connection timed out")
            return dict(self.state)
        res = {"reboot": self.reboot_result, "spotlight": self.spot_result, "heal": self.heal_result}[op]
        if isinstance(res, BaseException):
            raise res
        return res

    def push(self, title, body, category, rid):
        self.pushes.append((category, title, body, rid))
        return self.push_status

    def tick(self, minutes: int = 5, **state):
        if state:
            self.state = state["obs"]
        self.t += minutes * 60
        return F.tick(self.env)["friday"]

    def writes(self):
        return [c for c in self.calls if c != "probe"]

    def lose(self, ticks=4, **kw):
        for _ in range(ticks):
            self.tick(obs=lost(**kw))


def test_healthy_machine_opens_nothing(tmp_path):
    # Red if: threads / pushes / write ops happen although all is well
    w = World(tmp_path)
    w.tick()
    assert w.writes() == [] and w.pushes == [] and w.env.store.load()["incident"] == {}


def test_lost_session_reboots_once_then_heals_and_reports(tmp_path):
    # Red if: reboots before the wait is over; reboots more than once; browser / pm2 not checked after boot; recovery reported without read-back
    w = World(tmp_path)
    w.tick(obs=lost())
    w.tick()                                                    # lost for 5 minutes: not yet
    assert w.writes() == []
    w.tick()                                                    # 10 minutes reached: re-check → reboot
    assert w.writes() == ["reboot"]
    w.tick(obs=lost())                                          # not up yet: only wait
    w.tick(obs=None)                                            # unreachable while shutting down
    booted = w.t
    w.tick(obs=obs(boot_time=booted, browser=False, pm2=[]))    # session back, browser and pm2 not → load them
    assert w.writes() == ["reboot", "heal:browser,pm2"] and w.pushes == []
    w.tick(obs=obs(boot_time=booted, browser=True))
    assert w.writes() == ["reboot", "heal:browser,pm2"]
    (cat, title, body, _), = w.pushes
    assert cat == F.OPS and "已自动恢复" in title and "browser" in body
    assert w.env.store.load()["incident"] == {}
    w.tick()
    assert len(w.pushes) == 1


def test_session_back_before_threshold_closes_quietly(tmp_path):
    # Red if: WindowServer restarted on its own, yet it still reboots
    w = World(tmp_path)
    w.tick(obs=lost())
    w.tick(obs=obs())
    w.tick()
    assert w.writes() == [] and w.pushes == [] and w.env.store.load()["incident"] == {}


@pytest.mark.parametrize("kw", [{"dev_harness_age_s": 60}, {"screen_share": True}, {"hid_idle_s": 30}, {"tty_idle_s": 30}])
def test_never_touches_when_dev_harness_active_or_alex_using(tmp_path, kw):
    # Red if: reboots although dev-harness's copy runs / Alex is using it or screen sharing (acceptance item 1)
    w = World(tmp_path)
    w.lose(8, **kw)
    assert w.writes() == [] and w.pushes == []


def test_alex_connecting_between_judge_and_reboot_is_caught(tmp_path):
    # Red if: reboots on the previous step's observation without re-checking on site
    w = World(tmp_path)
    w.tick(obs=lost())
    w.tick()
    seq = [lost(), lost(screen_share=True)]                     # this tick: nobody on first look, someone connected at re-check
    w.env.remote = lambda m, body: (w.calls.append(body["op"]), seq.pop(0) if seq else lost(screen_share=True))[1]
    w.tick()
    assert "reboot" not in w.calls


def test_busy_machine_waits_then_goes_after_the_cap(tmp_path):
    # Red if: reboots at once while a push / full test run is going; or waits forever
    w = World(tmp_path)
    w.lose(6, busy=["git push"])
    assert w.writes() == []
    w.lose(12, busy=["git push"])
    assert w.writes() == ["reboot"]


def test_blockers_needing_alex_alert_once(tmp_path):
    # Red if: spams every tick; or stays stuck at the login window with nobody knowing
    w = World(tmp_path)
    w.lose(8, autologin_ok=False)
    assert w.writes() == [] and len(w.pushes) == 1 and w.pushes[0][0] == F.ALERT and "自动登录" in w.pushes[0][2]


def test_process_death_during_reboot_never_sends_it_twice(tmp_path):
    # Red if: the controller is killed after sending the reboot and sends it again on resume
    w = World(tmp_path)
    w.tick(obs=lost())
    w.tick()
    w.reboot_result = SystemExit("process killed")
    with pytest.raises(SystemExit):
        w.tick()
    w.reboot_result = {"called": True, "rc": 0, "out": "REBOOTING ok"}
    w.tick()
    w.tick()
    assert w.writes().count("reboot") == 1
    w.tick(obs=obs(boot_time=w.t))
    assert [p[0] for p in w.pushes] == [F.OPS]


def test_dropped_ssh_is_treated_as_requested_and_no_reboot_alerts(tmp_path):
    # Red if: resends on an unknown result; stays silent although the machine never rebooted
    w = World(tmp_path)
    w.reboot_result = RemoteOutcomeUnknown("Connection closed")
    w.lose(3)
    w.lose(6)
    assert w.writes() == ["reboot"] and len(w.pushes) == 1 and "开机时刻没变" in w.pushes[0][2]


def test_never_connected_is_not_requested_and_retried(tmp_path):
    # Red if: recorded as sent although it never connected (never retried)
    w = World(tmp_path)
    w.reboot_result = BeforeEffectError("Connection refused")
    w.lose(3)
    w.reboot_result = {"called": True, "rc": 0, "out": "REBOOTING ok"}
    w.lose(1)
    assert w.writes() == ["reboot", "reboot"] and w.env.store.load()["claims"]


@pytest.mark.parametrize("after,words", [
    (lambda w: lost(boot_time=w.t), "仍没回来"), (lambda w: None, "连不上")])
def test_failed_recovery_alerts_once_and_does_not_reboot_again(tmp_path, after, words):
    # Red if: still at the login window / unreachable after reboot → reboots again (storm); or no alert
    w = World(tmp_path)
    w.lose(3)
    state = after(w)
    for _ in range(12):
        w.tick(obs=state)
    assert w.writes() == ["reboot"] and len(w.pushes) == 1 and words in w.pushes[0][2]


def test_missing_after_boot_heals_once_then_alerts_and_closes(tmp_path):
    # Red if: keeps loading what won't come up; or treats it as recovered
    w = World(tmp_path)
    w.lose(3)
    booted = w.t + 60
    for _ in range(6):
        w.tick(obs=obs(boot_time=booted, browser=False))
    assert w.writes() == ["reboot", "heal:browser"]
    assert len(w.pushes) == 1 and "browser" in w.pushes[0][2] and w.env.store.load()["incident"] == {}


def test_root_storm_refusal_gives_up(tmp_path):
    # Red if: hits root every tick after a cooldown / cap refusal
    w = World(tmp_path)
    w.reboot_result = {"called": True, "rc": 4, "out": "REFUSE cap 2 times within 24h"}
    w.lose(8)
    assert w.writes() == ["reboot"] and len(w.pushes) == 1 and not w.env.store.load()["claims"]


def test_transient_refusals_retry_then_alert_once(tmp_path):
    # Red if: gives up on a temporary refusal; or keeps being refused and never tells anyone
    w = World(tmp_path)
    w.reboot_result = {"called": True, "rc": 4, "out": "REFUSE uptime booted only 100s ago"}
    w.lose(9)
    assert w.writes().count("reboot") == 7 and len(w.pushes) == 1 and "连续 3 次" in w.pushes[0][2]


def test_unsent_alert_is_retried_with_a_new_request_id(tmp_path):
    # Red if: a failed push counts as sent; or the old request_id is used (the executor only replays the failed receipt)
    w = World(tmp_path)
    w.push_status = "failed"
    w.lose(4, autologin_ok=False)
    assert w.env.push_failed
    w.push_status = "succeeded"
    w.lose(3, autologin_ok=False)
    rids = [p[3] for p in w.pushes]
    assert len(rids) == 3 and len(set(rids)) == 3


def test_checkpoint_store_down_still_tells_alex(tmp_path):
    # Red if: silent when the checkpoint DB is unreachable (the session stays lost)
    w = World(tmp_path)

    @contextlib.contextmanager
    def boom():
        raise FG.FlowError("cannot reach PG")
        yield
    w.env.checkpointer = boom
    w.lose(3)
    assert len(w.pushes) == 1 and "跑不起来" in w.pushes[0][1] and w.env.push_failed


def test_spotlight_turned_back_off_and_read_back(tmp_path):
    # Red if: left on; not read back after turning off; no report when it can't be turned off / spam every tick (acceptance item 2)
    w = World(tmp_path)
    on = dict(SPOT_OFF, **{"/": "on"})
    w.tick(obs=obs(spotlight=on))
    assert w.writes() == ["spotlight"] and w.pushes[-1][0] == F.OPS
    w.pushes.clear()
    w.spot_result = {"rc": 1, "spotlight": on, "out": "FAIL mdutil"}
    w.tick()
    w.tick()
    assert [p[0] for p in w.pushes] == [F.ALERT] and w.writes().count("spotlight") == 3
    w.spot_result = RemoteOutcomeUnknown("cut off")
    w.tick()
    assert len(w.pushes) == 1


@pytest.mark.parametrize("kw,cf", [({"dev_harness_age_s": 30}, {}), ({}, {"armed": False})])
def test_spotlight_left_alone_while_dev_harness_owns_it_or_disarmed(tmp_path, kw, cf):
    # Red if: both sides act at once
    w = World(tmp_path, **cf)
    w.tick(obs=obs(spotlight=dict(SPOT_OFF, **{"/": "on"}), other_indexed=["/Volumes/Models"], **kw))
    assert w.writes() == [] and w.pushes == []


def test_broken_root_entry_and_other_volume_are_reported_once(tmp_path):
    # Red if: nobody knows the root entry was removed (found only at a real loss); indexing on other volumes goes unmentioned
    w = World(tmp_path)
    w.tick(obs=obs(entry="not installed", other_indexed=["/Volumes/Models"]))
    w.tick()
    assert len(w.pushes) == 2 and w.writes() == []
    w.tick(obs=obs())
    w.tick(obs=obs(entry="not installed"))
    assert len(w.pushes) == 3


def test_alert_can_fire_again_after_the_condition_cleared(tmp_path):
    # Red if: the old request_id is reused after recover-then-break (the executor takes it as a replay, nothing is sent)
    w = World(tmp_path)
    w.tick(obs=obs(entry="not installed"))
    w.tick(obs=obs())
    w.tick(obs=obs(entry="not installed"))
    assert len({p[3] for p in w.pushes}) == 2


def test_pm2_snapshot_comes_from_before_the_session_was_lost(tmp_path):
    # Red if: pm2 exited with the logout so the look before reboot is empty → recovery reported although pm2 did not come back
    w = World(tmp_path)
    w.tick(obs=obs(pm2=["p1", "p2"]))
    w.lose(3, pm2=[])
    w.tick(obs=obs(boot_time=w.t, pm2=["p1"]))
    assert w.writes() == ["reboot", "heal:pm2"] and w.pushes == []


def test_long_unreadable_session_is_reported_once(tmp_path):
    # Red if: forever silent and never self-healing when it can't be judged (exit codes changed in a major OS release)
    w = World(tmp_path)
    for _ in range(11):
        w.tick(obs=obs(session="unknown"))
    assert w.pushes == []
    for _ in range(5):
        w.tick()
    assert w.writes() == [] and len(w.pushes) == 1 and "判不了" in w.pushes[0][2]


def test_broken_incident_thread_still_tells_alex(tmp_path):
    # Red if: another exception in the thread (DB drops midway) only logs a failure and exits, nobody knows the session is lost
    w = World(tmp_path)

    @contextlib.contextmanager
    def boom():
        raise OSError("connection reset")
        yield
    w.env.checkpointer = boom
    w.lose(2)
    assert len(w.pushes) == 1 and w.env.push_failed


def test_tick_only_on_controller_and_status_is_read_only(tmp_path, capsys):
    # Red if: a second controller can also act; status has side effects
    w = World(tmp_path)
    assert F.main(["tick"], env=w.env, here="friday") == 1 and w.calls == []
    w.state = lost(spotlight=dict(SPOT_OFF, **{"/": "on"}))
    assert F.main(["status"], env=w.env) == 0
    assert w.writes() == [] and w.env.store.load()["incident"] == {}
    assert F.main(["tick"], env=w.env, here="server") == 0
    w.state = None
    assert F.main(["status"], env=w.env) == 0 and "unreachable" in capsys.readouterr().out


def test_stale_confirmation_never_reboots(tmp_path):
    # Red if: the process stalled long after the re-check and on resume reboots on the old conclusion (Alex may have connected since)
    w = World(tmp_path)
    s = {"machine": "friday", "biz": "friday-1", "obs": lost(), "confirmed_at": w.t - F.CONFIRM_FRESH_S - 1}
    assert F.Healer(w.env).reboot(s) == {"route": "wait"}
    assert w.calls == [] and w.env.store.load()["claims"] == {}


def test_work_started_after_judge_delays_the_reboot(tmp_path):
    # Red if: busy is not checked at re-check, a just-started push is interrupted by the reboot
    w = World(tmp_path)
    w.tick(obs=lost())
    w.tick()
    seq = [lost()]
    w.env.remote = lambda m, body: (w.calls.append(body["op"]), seq.pop(0) if seq else lost(busy=["git push"]))[1]
    w.tick()
    assert "reboot" not in w.calls


@pytest.mark.parametrize("obs_kw,extra,why", [
    ({"dev_harness_age_s": 10}, {}, "observe"), ({"dev_harness_age_s": -1.0}, {}, "observe"), ({"busy": ["git push"]}, {}, "busy")])
def test_target_rechecks_dev_harness_and_busy_itself(monkeypatch, obs_kw, extra, why):
    # Red if: dev-harness started again / work began after the controller looked, yet the target still calls root
    calls: list = []
    monkeypatch.setattr(N, "facts", lambda run, p, now=None: node_obs(**obs_kw))
    p = {"op": "reboot", "in_use_idle_s": 900, "takeover_after_s": 1800, **extra}
    assert N.reboot(fake_run({}, calls), p) == {"called": False, "why": why} and calls == []


def test_target_reboots_busy_machine_only_after_the_wait_cap(monkeypatch):
    # Red if: the controller's wait is over but the target still refuses as busy (never reboots)
    monkeypatch.setattr(N, "facts", lambda run, p, now=None: node_obs(busy=["git push"]))
    p = {"op": "reboot", "in_use_idle_s": 900, "busy_ok": True}
    assert N.reboot(fake_run({"sudo": (0, "REBOOTING ok", "")}), p)["called"]


def test_target_leaves_spotlight_alone_when_dev_harness_is_back(tmp_path):
    # Red if: indexing is turned off without looking at dev-harness, both sides call root
    state = tmp_path / N.DEV_HARNESS_STATE_NAME
    state.write_text("{}")
    calls: list = []
    p = {"op": "spotlight", "dev_harness_state": str(state), "takeover_after_s": 1800}
    assert N.spotlight_off(fake_run({}, calls), p) == {"called": False, "why": "observe"} and calls == []


def test_unreadable_dev_harness_state_is_not_treated_as_missing(monkeypatch):
    # Red if: no permission to read the state file = dev-harness taken as stopped → both sides act
    for exc, want in ((PermissionError(), -1.0), (FileNotFoundError(), None)):
        def boom(path, exc=exc):
            raise exc
        monkeypatch.setattr(N.os, "stat", boom)
        assert N.dev_harness_age_s("/x/gui-selfheal-state.json", 100.0) == want
    assert G.blocker(lost(dev_harness_age_s=-1.0), conf())[0] == "cannot-judge"


def test_gap_between_sightings_restarts_the_wait(tmp_path):
    # Red if: one loss seen half an hour ago, only unreachable since, then reboots at once on seeing lost again
    w = World(tmp_path)
    w.tick(obs=lost())
    w.tick(obs=None)
    w.tick(minutes=30, obs=lost())
    w.tick()
    assert w.writes() == []
    w.tick()
    assert w.writes() == ["reboot"]


def test_unreadable_boot_time_alerts_but_still_reads_back_later(tmp_path):
    # Red if: an unreadable boot time counts as not rebooted and the episode is dropped; no read-back after the machine is fine
    w = World(tmp_path)
    w.lose(3)
    for _ in range(8):
        w.tick(obs=obs(boot_time=None))
    assert [p[0] for p in w.pushes] == [F.ALERT] and "读不出开机时刻" in w.pushes[0][2]
    w.tick(obs=obs(boot_time=w.t))
    assert w.pushes[-1][0] == F.OPS and w.writes() == ["reboot"] and w.env.store.load()["incident"] == {}


def test_give_up_alert_that_failed_to_send_is_sent_later(tmp_path):
    # Red if: the push fails on the give-up tick, and nobody ever learns the session is still lost
    w = World(tmp_path)
    w.lose(3)
    w.push_status = "failed"
    w.lose(5)
    w.push_status = "succeeded"
    w.pushes.clear()
    w.lose(4)
    assert len(w.pushes) == 1 and "开机时刻没变" in w.pushes[0][2] and w.writes() == ["reboot"]


def test_death_while_pushing_reuses_the_request_id(tmp_path):
    # Red if: process dies mid-send and resume uses a new request_id (the executor can't tell it is the same one, sends twice)
    w = World(tmp_path)
    rids: list = []

    def push(title, body, category, rid):
        rids.append(rid)
        if len(rids) == 1:
            raise SystemExit("process killed")
        return "succeeded"

    w.env.push = push
    with pytest.raises(SystemExit):
        w.env.once("k", "t", "b", F.OPS)
    w.t += 600
    assert w.env.once("k", "t", "b", F.OPS) and rids[0] == rids[1]


@pytest.mark.parametrize("result,heals", [(SystemExit("process killed"), 1), (BeforeEffectError("refused"), 2)])
def test_heal_is_recorded_first_and_undone_only_if_never_connected(tmp_path, result, heals):
    # Red if: process dies mid-load and loads again; or never connected yet recorded as loaded (never loads)
    w = World(tmp_path)
    w.lose(3)
    booted = w.t + 60
    w.heal_result = result
    with contextlib.suppress(SystemExit):
        w.tick(obs=obs(boot_time=booted, browser=False))
    w.heal_result = {"done": []}
    w.tick()
    w.tick()
    assert w.writes().count("heal:browser") == heals


def test_empty_pm2_snapshot_is_kept(tmp_path):
    # Red if: there was no pm2 process before the drop, but leftovers from the drop's observation are used as the snapshot
    w = World(tmp_path)
    w.tick(obs=obs(pm2=[]))
    w.lose(3, pm2=["stale"])
    w.tick(obs=obs(boot_time=w.t, pm2=[]))
    assert w.writes() == ["reboot"] and w.pushes[-1][0] == F.OPS


def test_status_survives_unreadable_idle_time(tmp_path, capsys):
    # Red if: status crashes when keyboard-mouse idle is unreadable (exactly when the state matters most)
    w = World(tmp_path)
    w.state = obs(hid_idle_s=None)
    assert F.main(["status"], env=w.env) == 0 and "unreadable" in capsys.readouterr().out


@pytest.mark.parametrize("machine,out,rc", [
    ("", "devharness-gui reboot-if-no-gui: REFUSE gui-present", 0), ("", "sudo: a password is required", 1), ("nope", "", 1)])
def test_rehearse_exit_code_reflects_the_root_answer(tmp_path, machine, out, rc):
    # Red if: sudo refused / machine name mistyped, yet the rehearsal reports success
    w = World(tmp_path)
    w.env.remote = lambda m, body: {"rc": 3, "out": out}
    assert F.main(["rehearse", "--machine", machine], env=w.env) == rc


def test_tick_interval_stays_inside_the_continuity_window():
    # Red if: the timer interval is raised to LOST_GAP_S or more → every tick counts as discontinuous, never reboots
    import tomllib
    rows = tomllib.loads((C.REPO_ROOT / "config" / "services.toml").read_text(encoding="utf-8"))["service"]
    minute = next(r for r in rows if r["id"] == "gui-session")["schedule"].split()[0]
    assert minute.startswith("H/") and int(minute[2:]) * 60 < G.LOST_GAP_S


def test_simulation_switch_does_not_let_both_sides_act(tmp_path, monkeypatch):
    # Red if: with the "pretend dev-harness is gone" drill switch on, real actions hit a live dev-harness
    monkeypatch.setenv("GIDEON_SIM_DEV_HARNESS_GONE", "1")
    w = World(tmp_path)
    w.lose(6, dev_harness_age_s=30)
    w.tick(obs=obs(dev_harness_age_s=30, spotlight=dict(SPOT_OFF, **{"/": "on"})))
    assert w.writes() == []
    assert w.env.payload(w.env.conf.machines[0], "probe")["dev_harness_state"]


@pytest.mark.parametrize("kw,cf", [({"dev_harness_age_s": 30}, {}), ({"off_file": True}, {}), ({}, {"armed": False})])
def test_readback_only_watches_once_told_to_stop(tmp_path, kw, cf):
    # Red if: the read-back stage after reboot ignores the switch / dev-harness and loads login items anyway
    w = World(tmp_path)
    w.lose(3)
    w.env.conf = conf(**cf)
    booted = w.t + 60
    for _ in range(4):
        w.tick(obs=obs(boot_time=booted, browser=False, **kw))
    assert w.writes() == ["reboot"] and "browser" in w.pushes[-1][2]


def test_heal_that_did_nothing_is_retried_a_few_times_then_alerts(tmp_path):
    # Red if: recorded as loaded although the target says it did nothing; or retried forever without alerting
    w = World(tmp_path)
    w.lose(3)
    booted = w.t + 60
    w.heal_result = {"done": [], "why": "no graphical session"}
    for _ in range(10):
        w.tick(obs=obs(boot_time=booted, browser=False))
    assert w.writes().count("heal:browser") == F.HEAL_TRIES and len(w.pushes) == 1
    assert w.env.store.load()["incident"] == {}


def test_long_unreachable_machine_fails_the_tick_and_tells_alex(tmp_path):
    # Red if: both machines unreachable for long, the timer reports success each time, nobody knows the watch is blind
    w = World(tmp_path)
    for _ in range(10):
        w.tick(obs=None)
    assert w.pushes == [] and not w.env.push_failed
    for _ in range(5):
        w.tick()
    assert w.env.push_failed and [p[0] for p in w.pushes] == [F.ALERT] and "连不上" in w.pushes[0][1]
    w.env.push_failed = False
    w.tick(obs=obs())
    w.tick(obs=None)
    assert not w.env.push_failed


def test_busy_time_only_counts_while_continuously_busy(tmp_path):
    # Red if: busy once long ago, then a just-started push is interrupted as "waited long enough"
    w = World(tmp_path)
    w.lose(4, busy=["git push"])
    w.lose(12, screen_share=True)
    w.tick(obs=lost(busy=["git push"]))
    assert w.writes() == []


def test_spotlight_notice_that_failed_to_send_is_sent_later(tmp_path):
    # Red if: turned off again but the notice was not sent, and once seen off next tick it is never said
    w = World(tmp_path)
    w.push_status = "failed"
    w.tick(obs=obs(spotlight=dict(SPOT_OFF, **{"/": "on"})))
    w.push_status = "succeeded"
    w.pushes.clear()
    w.tick(obs=obs())
    w.tick()
    assert [(p[0], "已关回去" in p[1]) for p in w.pushes] == [(F.OPS, True)]
    assert w.env.store.load()["outbox"] == {}


def test_recovery_seen_at_confirm_restarts_the_wait(tmp_path):
    # Red if: re-check saw the session back, the next drop reuses the previous accumulated time and reboots early
    w = World(tmp_path)
    w.tick(obs=lost())
    w.tick()
    seq = [lost(), obs()]
    real = w.env.remote
    w.env.remote = lambda m, body: (w.calls.append(body["op"]), seq.pop(0))[1]
    w.tick()
    w.env.remote = real
    w.tick(obs=lost())
    assert "reboot" not in w.calls


def test_unreadable_session_during_an_incident_is_still_reported(tmp_path):
    # Red if: cannot be judged after an incident opened, yet no alert and the timer still reports success
    w = World(tmp_path)
    w.tick(obs=lost())
    for _ in range(15):
        w.tick(obs=obs(session="unknown"))
    assert w.writes() == [] and len(w.pushes) == 1 and "判不了" in w.pushes[0][2] and w.env.push_failed


def test_off_file_also_stops_spotlight(tmp_path, monkeypatch):
    # Red if: the local pause switch is set, yet indexing is still turned off via the root entry
    w = World(tmp_path)
    w.tick(obs=obs(off_file=True, spotlight=dict(SPOT_OFF, **{"/": "on"})))
    assert w.writes() == []
    monkeypatch.setattr(N, "me", lambda: ("alex", 501, str(tmp_path)))
    (tmp_path / ".config" / "devharness").mkdir(parents=True)
    (tmp_path / ".config" / "devharness" / "gui-selfheal.off").write_text("")
    calls: list = []
    assert N.spotlight_off(fake_run({}, calls), {"op": "spotlight"}) == {"called": False, "why": "off-file"} and calls == []


def test_heal_resumed_after_disarm_does_nothing(tmp_path):
    # Red if: stopped between clearing the load and loading, switch turned off meanwhile, resume still loads
    w = World(tmp_path, armed=False)
    s = {"machine": "friday", "biz": "friday-1", "obs": obs(browser=False), "snapshot": []}
    assert F.Healer(w.env).heal(s) == {} and w.calls == []


@pytest.mark.parametrize("rc,times", [(113, F.HEAL_TRIES), (0, 1), (None, 1)])
def test_only_clearly_failed_heals_are_retried(tmp_path, rc, times):
    # Red if: recorded as loaded although launchctl clearly refused; reloads repeatedly on unknown / already loaded
    w = World(tmp_path)
    w.lose(3)
    booted = w.t + 60
    w.heal_result = {"done": [{"item": "browser", "rc": rc}]}
    for _ in range(10):
        w.tick(obs=obs(boot_time=booted, browser=False))
    assert w.writes().count("heal:browser") == times


def test_unknown_pm2_list_is_not_reported_as_all_back(tmp_path):
    # Red if: list not read before the drop, yet "all there" is reported after reboot
    w = World(tmp_path)
    w.lose(3, pm2=None)
    w.tick(obs=obs(boot_time=w.t, pm2=None))
    assert w.pushes[-1][0] == F.OPS and "pm2 没核" in w.pushes[-1][2] and "都在" not in w.pushes[-1][2]


def test_unreadable_busy_never_becomes_a_reboot(tmp_path, monkeypatch):
    # Red if: unreadable ps counts as "busy" and reboots after waiting an hour
    assert N.busy(fake_run({})) is None
    w = World(tmp_path)
    w.lose(16, busy=None)
    assert w.writes() == [] and len(w.pushes) == 1
    monkeypatch.setattr(N, "facts", lambda run, p, now=None: node_obs(busy=None))
    res = N.reboot(fake_run({}), {"op": "reboot", "in_use_idle_s": 900, "busy_ok": True})
    assert res == {"called": False, "why": "busy-unknown"}


def test_disarmed_between_confirm_and_reboot_is_honoured_on_resume(tmp_path):
    # Red if: interrupted after re-check, resume within 60s ignores new config and reboots although switched off
    w = World(tmp_path, armed=False)
    s = {"machine": "friday", "biz": "friday-1", "obs": lost(), "confirmed_at": w.t}
    assert F.Healer(w.env).reboot(s) == {"route": "wait"} and w.calls == []


@pytest.mark.parametrize("why,cleared", [("screen-share", True), ("in-use", True), ("busy", False)])
def test_refusal_on_target_resets_the_busy_clock(tmp_path, why, cleared):
    # Red if: target refused because someone is using it, accumulated busy time remains and a just-started push is cut once they leave
    w = World(tmp_path)
    w.reboot_result = {"called": False, "why": why}
    s = {"machine": "friday", "biz": "friday-1", "obs": lost(), "confirmed_at": w.t, "safe_since": w.t - 9999}
    out = F.Healer(w.env).reboot(s)
    assert ("safe_since" in out and out["safe_since"] is None) is cleared


def test_unknown_session_after_boot_keeps_waiting_for_readback(tmp_path):
    # Red if: briefly unjudgeable after reboot is given up as login failure, browser / pm2 not checked after recovery
    w = World(tmp_path)
    w.lose(3)
    booted = w.t + 60
    for _ in range(4):
        w.tick(obs=obs(session="unknown", boot_time=booted))
    assert w.env.store.load()["claims"] and [p[0] for p in w.pushes] == [F.ALERT]
    w.tick(obs=obs(boot_time=booted, browser=False))
    assert w.writes() == ["reboot", "heal:browser"]


def test_timed_out_kickstart_is_not_followed_by_bootstrap(monkeypatch):
    # Red if: kickstart timeout (unknown) still goes on to bootstrap, and after failure the item counts as not done and loads again
    monkeypatch.setattr(N, "session", lambda run, u, i: ("present", ""))
    calls: list = []
    res = N.heal(fake_run({}, calls), {"op": "heal", "heal": ["pm2"]})
    assert res["done"] == [{"item": "pm2", "rc": None}] and len(calls) == 1
    assert F.TIMEOUTS["heal"] > 3 * 15 + len(N.HEALS) * 2 * N.LAUNCH_TIMEOUT_S      # the ssh timeout must cover the worst case


def test_push_that_raises_does_not_stop_the_session_watch(tmp_path):
    # Red if: the notify outlet raises and this tick's session watch doesn't run at all
    w = World(tmp_path)
    w.lose(2)

    def boom(*a):
        raise RuntimeError("outlet down")

    w.env.push = boom
    w.tick(obs=lost(spotlight=dict(SPOT_OFF, **{"/": "on"})))
    assert w.writes() == ["spotlight", "reboot"] and w.env.push_failed


def test_pm2_list_is_refreshed_on_the_tick_that_closes(tmp_path):
    # Red if: the list is not recorded on the closing tick, so a new process is missed at an immediate second drop
    w = World(tmp_path)
    w.tick(obs=obs(pm2=["p1"]))
    w.tick(obs=lost())
    w.tick(obs=obs(pm2=["p1", "p2"]))
    assert w.env.store.load()["pm2"]["friday"] == ["p1", "p2"]


def test_spotlight_notice_survives_death_right_after_the_fix(tmp_path):
    # Red if: turned off but the process died before recording it, and once seen off next tick it is never said
    w = World(tmp_path)
    w.spot_result = SystemExit("process killed")
    with pytest.raises(SystemExit):
        w.tick(obs=obs(spotlight=dict(SPOT_OFF, **{"/": "on"})))
    w.tick(obs=obs())
    w.tick()
    assert [(p[0], "已关回去" in p[1]) for p in w.pushes] == [(F.OPS, True)] and w.env.store.load()["pending"] == {}


def test_graphs_match_the_design_doc(tmp_path):
    # Red if: the graph changed but the doc did not
    w = World(tmp_path)
    for app, name in ((F.build_watch(w.env), "gui-watch"), (F.build_incident(w.env, w.saver), F.FLOW)):
        assert FG.doc_problem(app, DOC, name) is None
