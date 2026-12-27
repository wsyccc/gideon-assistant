# -*- coding: utf-8 -*-
"""cron staggering (stagger.py) + in-process stamp (cronrun.py) + the dispatch tick installed only on the dispatcher host."""
from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import deploy as D
from gideon.dev import stagger as SG
from gideon.dev import svchealth as H

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "stagger" / "server-crontab-20261216.txt"
SERVER_ROOT = Path("/home/alex/Personal/Gideon")


@dataclasses.dataclass
class J:
    id: str
    schedule: str
    follows: str = ""
    follow_min: int = 0


# ---------------- schedule form validation ----------------

@pytest.mark.parametrize("bad", ["*/5 * * * *", "17,47 * * * *", "5-59/10 * * * *", "0 4 * * *", "H/7 * * * *",
                                 "* 4 * * *", "H 25 * * *", "H/5 * *"])
def test_handwritten_or_bad_minutes_are_rejected(bad):
    # Red if: hand-written minutes / H/N not dividing 60 / hour out of range can be registered (back to everyone crowding :00)
    assert SG.schedule_problem(bad)


@pytest.mark.parametrize("good", ["H/5 * * * *", "H * * * *", "H 4 * * *", "H */6 * * *", "H 17,18 * * *",
                                  "* * * * *", "H/30 * * * *"])
def test_hashed_forms_are_accepted(good):
    assert SG.schedule_problem(good) == ""


def test_load_services_rejects_handwritten_minute(tmp_path):
    # Red if: load_services accepts a fixed minute in services.toml (staggering only advisory, nobody follows)
    cfg = tmp_path / "config"
    cfg.mkdir()
    for f in (ROOT / "config").glob("*.toml"):
        (cfg / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    s = (cfg / "services.toml").read_text(encoding="utf-8").replace('schedule = "H/30 * * * *"', 'schedule = "0,30 * * * *"', 1)
    (cfg / "services.toml").write_text(s, encoding="utf-8")
    with pytest.raises(C.ConfigError, match="hand-written"):
        D.load_services(tmp_path)


# ---------------- hash placement ----------------

def _server_cron(drop=()):
    return [s for s in D.load_services(ROOT) if s.kind == "cron" and s.host == "server" and s.id not in drop]


def test_solve_is_stable_and_within_cap_on_real_registry():
    # Red if: the same registry yields different minutes twice (every deploy rewrites crontab), or a machine in the real registry has > CAP in one minute
    for host in {s.host for s in D.load_services(ROOT) if s.kind == "cron"}:
        jobs = [s for s in D.load_services(ROOT) if s.kind == "cron" and s.host == host]
        a, b = SG.solve(jobs), SG.solve(list(reversed(jobs)))
        assert a == b
        load = [0] * SG.DAY
        for j in jobs:
            for t in SG.fires(a[j.id].minute, j.schedule.split()[1]):
                load[t] += 1
        assert max(load) <= SG.CAP
        assert all(0 <= sl.sec < SG.SEC_SPREAD for sl in a.values())


def test_solve_spreads_same_period_jobs_instead_of_stacking():
    # Red if: same-frequency jobs all land on one minute (hashing / slot picking broken, crowded again)
    jobs = [J(f"job-{i}", "H/5 * * * *") for i in range(5)]
    slots = SG.solve(jobs, cap=1)
    assert sorted(int(s.minute.split("-")[0]) for s in slots.values()) == [0, 1, 2, 3, 4]


def test_solve_raises_when_cap_cannot_hold():
    # Red if: silently exceeds the cap when it cannot fit (deploy installs, spike remains)
    with pytest.raises(ValueError, match="cap"):
        SG.solve([J(f"j{i}", "* * * * *") for i in range(5)], cap=4)


def test_follows_keeps_fixed_lag_behind_leader():
    # Red if: deals-kb-ingest is no longer 10 minutes after deals-watch (threads just put in the inbox wait another round)
    slots = SG.solve(_server_cron())
    lead = int(slots["deals-watch"].minute.split("-")[0])
    fol = int(slots["deals-kb-ingest"].minute.split("-")[0])
    assert fol == (lead + 10) % 30


def test_follows_must_point_to_same_host_cron(tmp_path):
    # Red if: follows pointing at another machine / a missing job can be registered (offset uncomputable, blows up only at deploy)
    cfg = tmp_path / "config"
    cfg.mkdir()
    for f in (ROOT / "config").glob("*.toml"):
        (cfg / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    s = (cfg / "services.toml").read_text(encoding="utf-8").replace('follows = "deals-watch"', 'follows = "repo-autosync-friday"')
    (cfg / "services.toml").write_text(s, encoding="utf-8")
    with pytest.raises(C.ConfigError, match="follows"):
        D.load_services(tmp_path)


def test_cron_line_renders_slot_and_sleep():
    # Red if: the cron line does not use the computed minute (H left as is = cron syntax error) or lacks the second offset
    sv = next(s for s in D.load_services(ROOT) if s.id == "netsec-monitor")
    ln = D.cron_line(sv, SERVER_ROOT, SG.Slot("3-59/5", 17))
    assert ln.startswith("3-59/5 * * * * sleep 17; cd /home/alex/Personal/Gideon && bin/gideon-python src/gideon/dev/cronrun.py "
                         "netsec-monitor -- bin/gideon-python services/home_network_monitor/monitor.py")
    assert " sleep " not in D.cron_line(sv, SERVER_ROOT, SG.Slot("3-59/5", 0))
    assert "H" not in D.cron_line(sv, SERVER_ROOT).split()[0]


# ---------------- replay the real crontab: the hour mark drops from 17 to ≤4 ----------------

def test_replay_real_server_crontab_peak_drops_to_cap():
    # Red if: the server crontab generated from the registry still has > 4 in one minute (acceptance: replay a 40-line crontab that had 17 at :00)
    before = FIX.read_text(encoding="utf-8")
    rb = SG.replay(before)
    assert rb.gideon[0] == 17 and rb.peak()[0] == 18 and rb.at(0) == 18   # as observed: 17 at an ordinary hour mark, 18 at 17:00 with exs-watch
    mine = [s for s in D.load_services(ROOT) if s.host == "server" and not s.only_dispatcher]
    after = D.merge_crontab(before, mine, SERVER_ROOT)
    ra = SG.replay(after)
    assert ra.peak()[0] <= SG.CAP and ra.at(0) <= SG.CAP and ra.at(30) <= SG.CAP
    assert "brain-sync-launchd" in after                  # other projects' lines kept as is
    assert after.count("health stamp") == 0               # no separate stamp process any more
    lines = SG.report(before, after)
    assert lines[0].startswith("before: peak 18 Gideon jobs in one minute") and lines[1].startswith("after: peak 4 Gideon jobs in one minute")


# ---------------- dispatch tick only on the dispatcher host ----------------

def test_dispatch_tick_installed_only_on_dispatcher(monkeypatch):
    # Red if: with friday dispatching, server still installs / watches the dispatch tick (idle Python), or switching back does not reinstall it
    sv = D.load_services(ROOT)
    monkeypatch.setattr(D, "dispatcher_host", lambda root=None: "friday")
    assert "dispatch-queue" not in {s.id for s in D.installed_here(sv, "server")}
    assert "netsec-monitor" in {s.id for s in D.installed_here(sv, "server")}
    monkeypatch.setattr(D, "dispatcher_host", lambda root=None: "server")
    assert "dispatch-queue" in {s.id for s in D.installed_here(sv, "server")}


def test_dispatcher_host_reads_machines_registry():
    # Red if: the dispatcher in machines.toml is not read (wrong dispatcher → server's tick installed wrongly)
    want = [m["id"] for m in tomllib.loads((ROOT / "config" / "machines.toml").read_text(encoding="utf-8"))["machine"]
            if m.get("dispatcher")]
    assert D.dispatcher_host(ROOT) == (want[0] if len(want) == 1 else "server")


def test_health_check_skips_uninstalled_dispatch_tick(monkeypatch, tmp_path):
    # Red if: server no longer installs the dispatch tick but health check still watches it → false "silent" an hour later
    monkeypatch.setattr(D, "dispatcher_host", lambda root=None: "friday")
    seen = {}

    def fake_check(mine, host, **kw):
        seen["ids"] = {s.id for s in mine}
        return [], []
    monkeypatch.setattr(H, "check", fake_check)
    monkeypatch.setattr(H, "check_boot", lambda host, **kw: ([], []))
    monkeypatch.setattr(H, "fetch_host_metrics", lambda **kw: {})
    assert H.main_check("server", dry_run=True) == 0
    assert "dispatch-queue" not in seen["ids"] and "netsec-monitor" in seen["ids"]


def test_only_dispatcher_only_for_cron(tmp_path):
    # Red if: launchd can also use only_dispatcher (plan does not unload launchd plists, so it would have no effect)
    cfg = tmp_path / "config"
    cfg.mkdir()
    for f in (ROOT / "config").glob("*.toml"):
        (cfg / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    s = (cfg / "services.toml").read_text(encoding="utf-8").replace(
        'id = "dispatch-queue-friday"', 'id = "dispatch-queue-friday"\nonly_dispatcher = true')
    (cfg / "services.toml").write_text(s, encoding="utf-8")
    with pytest.raises(C.ConfigError, match="only_dispatcher"):
        D.load_services(tmp_path)


# ---------------- cronrun: run the job and record the stamp in one process ----------------

def _run_line(sv, tmp_path, *, env_extra=None) -> subprocess.CompletedProcess:
    """Really run the cron line deploy generates (time fields removed): sh -c, state dir pointed at tmp."""
    ln = D.cron_line(sv, ROOT, SG.Slot("0", 0))
    cmd = ln.split(None, 5)[5].rsplit("  # gideon:", 1)[0]
    env = {**os.environ, "GIDEON_STATE_DIR": str(tmp_path / "state"), **(env_extra or {})}
    env.pop("PYTHONPATH", None)
    return subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, env=env, timeout=60)


def _svc(sid: str, command: str, log: Path) -> D.Service:
    return D.Service(id=sid, title="t", owner="gideon-dev", host="server", kind="cron", command=command,
                     schedule="H/5 * * * *", log=str(log), success="exit0", max_silence="1h")


def _stamp(tmp_path, sid) -> dict:
    return json.loads((tmp_path / "state" / "health" / f"{sid}.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("body,rc", [("print('ok')", 0), ("import sys; sys.exit(3)", 3),
                                     ("raise RuntimeError('boom')", 1), ("import sys; sys.exit('broken')", 1),
                                     ("import sys; sys.exit(256 + 2)", 2)])
def test_cronrun_exit_code_and_stamp_match_plain_python(tmp_path, body, rc):
    # Red if: exit code / stamp rc of an in-process run differs from `python script; stamp $?` (health light meaning changes)
    script = tmp_path / "job.py"
    script.write_text(body, encoding="utf-8")
    plain = subprocess.run([str(ROOT / "bin" / "gideon-python"), str(script)], capture_output=True, text=True)
    p = _run_line(_svc("probe-job", f"bin/gideon-python {script}", tmp_path / "job.log"), tmp_path)
    assert p.returncode == plain.returncode == rc
    st = _stamp(tmp_path, "probe-job")
    assert st["last_rc"] == rc and (("last_ok" in st) == (rc == 0))
    if rc == 1 and "boom" in body:
        assert "RuntimeError: boom" in (tmp_path / "job.log").read_text(encoding="utf-8")


def test_cronrun_script_sees_its_own_dir_and_file(tmp_path):
    # Red if: the script's sys.path[0] is not its own dir (sibling imports break) or __file__ / argv wrong — unlike `python script`
    d = tmp_path / "svc"
    d.mkdir()
    (d / "helper_mod.py").write_text("X = 42\n", encoding="utf-8")
    (d / "run.py").write_text("import sys, helper_mod, pathlib\n"
                              "print('X', helper_mod.X, pathlib.Path(__file__).name, sys.argv[1:], __name__)\n", encoding="utf-8")
    p = _run_line(_svc("probe-dir", f"bin/gideon-python {d / 'run.py'} --flag v", tmp_path / "dir.log"), tmp_path)
    assert p.returncode == 0
    assert "X 42 run.py ['--flag', 'v'] __main__" in (tmp_path / "dir.log").read_text(encoding="utf-8")


def test_cronrun_bash_wrapper_and_module_entry(tmp_path):
    # Red if: bash wrappers / the bin/gideon-dev entry cannot go through cronrun (health lights of check-in gate, autosync stay dark)
    sh = tmp_path / "w.sh"
    sh.write_text("exit 4\n", encoding="utf-8")
    p = _run_line(_svc("probe-bash", f"bash {sh}", tmp_path / "b.log"), tmp_path)
    assert p.returncode == 4 and _stamp(tmp_path, "probe-bash")["last_rc"] == 4
    p = _run_line(_svc("probe-dev", "bin/gideon-dev health stamp probe-inner 0", tmp_path / "d.log"), tmp_path)
    assert p.returncode == 0, (tmp_path / "d.log").read_text(encoding="utf-8")
    assert _stamp(tmp_path, "probe-dev")["last_rc"] == 0 and _stamp(tmp_path, "probe-inner")["last_rc"] == 0


def test_cronrun_module_entry_exports_pythonpath_to_children(tmp_path):
    # Red if: after running a bin/gideon-dev style entry in process, children lack PYTHONPATH=src (the bash entry exports it; child import gideon fails)
    from gideon.dev import cronrun as CR
    seen = {}
    old_env, old_argv, old_path = dict(os.environ), list(os.sys.argv), list(os.sys.path)
    try:
        def fake_run_module(mod, **kw):
            seen["mod"], seen["pp"], seen["argv"] = mod, os.environ.get("PYTHONPATH", ""), list(os.sys.argv)
            raise SystemExit(5)
        import runpy
        orig = runpy.run_module
        runpy.run_module = fake_run_module
        try:
            assert CR.run(["bin/gideon-dev", "doctor", "run"], ROOT) == 5
        finally:
            runpy.run_module = orig
    finally:
        os.environ.clear()
        os.environ.update(old_env)
        os.sys.argv[:], os.sys.path[:] = old_argv, old_path
    assert seen["mod"] == "gideon.dev.cli" and seen["pp"].split(":")[0] == str(ROOT / "src")
    assert seen["argv"][1:] == ["doctor", "run"]


def test_cronrun_forked_child_does_not_stamp(tmp_path):
    # Red if: a child forked by the job also records a stamp on normal exit (one run counted twice, failure count doubled)
    script = tmp_path / "fork.py"
    script.write_text("import os, sys\npid = os.fork()\nif pid:\n    os.waitpid(pid, 0)\nsys.exit(1)\n", encoding="utf-8")
    p = _run_line(_svc("probe-fork", f"bin/gideon-python {script}", tmp_path / "f.log"), tmp_path)
    assert p.returncode == 1
    assert _stamp(tmp_path, "probe-fork")["fails_since_ok"] == 1


def test_cronrun_usage_errors():
    # Red if: runs anyway without `--` / without a command (service id executed as a command)
    from gideon.dev import cronrun as CR
    assert CR.main(["x"]) == 2 and CR.main(["x", "bin/gideon-python", "a.py"]) == 2


# ---------------- locks added after dev-review round 1 ----------------

def _cfg_with(tmp_path, old: str, new: str) -> Path:
    cfg = tmp_path / "config"
    cfg.mkdir()
    for f in (ROOT / "config").glob("*.toml"):
        (cfg / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    s = (cfg / "services.toml").read_text(encoding="utf-8")
    assert old in s
    (cfg / "services.toml").write_text(s.replace(old, new, 1), encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("cmd", ["bin/gideon-python a.py && bin/gideon-python b.py", "bin/gideon-python a.py | tee x",
                                 "bin/gideon-python a.py; true", "bin/gideon-python a.py > x", "bin/gideon-python $HOME/a.py"])
def test_cron_command_with_shell_syntax_is_rejected(tmp_path, cmd):
    # Red if: a cron command with shell syntax can be registered — cronrun wraps only the first part, stamp records the wrong exit code
    root = _cfg_with(tmp_path, 'command = "bin/gideon-python services/tesla_fleet_telemetry/tesla_token.py refresh"', f'command = "{cmd}"')
    with pytest.raises(C.ConfigError, match="shell / crontab syntax"):
        D.load_services(root)


def test_follower_of_every_minute_or_mismatched_dispatcher_lead_is_rejected(tmp_path):
    # Red if: following a `*` every-minute job (solve gives it no minute, merge_crontab KeyError) or mismatched only_dispatcher (after the dispatcher moves
    # the leader is not installed but the follower is, deploy of the whole host blows up) can be registered
    root = _cfg_with(tmp_path, 'follows = "deals-watch"', 'follows = "dispatch-queue"')
    with pytest.raises(C.ConfigError, match="only_dispatcher"):
        D.load_services(root)
    with pytest.raises(ValueError, match="H / H/N"):
        SG.solve([J("lead", "* * * * *"), J("fol", "H/5 * * * *", follows="lead", follow_min=1)])
    # a fixed hour field (H 4) wraps to the start of the hour and runs before the leader; a follower that is * would be silently ignored
    with pytest.raises(ValueError, match="hour"):
        SG.solve([J("lead", "H 4 * * *"), J("fol", "H 4 * * *", follows="lead", follow_min=50)])
    with pytest.raises(ValueError, match="H / H/N"):
        SG.solve([J("lead", "H/30 * * * *"), J("fol", "* * * * *", follows="lead", follow_min=1)])


def test_offsets_do_not_reshuffle_when_dispatcher_moves(monkeypatch):
    # Red if: moving the dispatcher away / back changes all other server jobs' minutes (recomputed from what is installed), daily jobs may be missed that day
    sv = D.load_services(ROOT)
    slots = D.host_slots(sv, "server")
    monkeypatch.setattr(D, "dispatcher_host", lambda root=None: "server")
    with_dq = D.merge_crontab("", D.installed_here(sv, "server"), SERVER_ROOT, slots)
    monkeypatch.setattr(D, "dispatcher_host", lambda root=None: "friday")
    without = D.merge_crontab("", D.installed_here(sv, "server"), SERVER_ROOT, slots)
    assert [ln for ln in with_dq.splitlines() if "gideon:dispatch-queue" not in ln] == without.splitlines()


def test_cronrun_missing_program_still_stamps_127(tmp_path):
    # Red if: with a missing wrapper / program cronrun raises a traceback and records no stamp (`; stamp $?` recorded 127)
    from gideon.dev import cronrun as CR
    assert CR.run([str(tmp_path / "nope")], ROOT) == 127
    sh = tmp_path / "noexec"
    sh.write_text("echo hi\n", encoding="utf-8")
    sh.chmod(0o644)
    assert CR.run([str(sh)], ROOT) == 126


def test_plan_renders_offsets_from_full_host_registry(monkeypatch):
    # Red if: deploy plan recomputes staggering from what is installed right now (with friday dispatching, other server jobs get different minutes than validation computed)
    monkeypatch.setattr(D, "dispatcher_host", lambda root=None: "friday")
    monkeypatch.setattr(D, "_read_crontab", lambda: "")
    monkeypatch.setattr(D, "_pm2_jlist", lambda **kw: [])
    monkeypatch.setattr(D, "boot_status", lambda host, mine, root: ([], []))
    pl = D.plan("server", ROOT, residue=[])
    slots = D.host_slots(D.load_services(ROOT), "server")
    got = {ln.rsplit("# gideon:", 1)[1]: ln.split()[0] for ln in pl.cron_new.splitlines() if "# gideon:" in ln}
    assert "dispatch-queue" not in got and got == {k: v.minute for k, v in slots.items() if k != "dispatch-queue"}


@pytest.mark.parametrize("cmd", ["bin/gideon-python a.py 50%", "bin/gideon-python a.py #x"])
def test_cron_command_with_crontab_syntax_is_rejected(tmp_path, cmd):
    # Red if: % / # can enter a cron command — crontab treats % as newline (rest becomes stdin), # comments out `>> log`
    root = _cfg_with(tmp_path, 'command = "bin/gideon-python services/tesla_fleet_telemetry/tesla_token.py refresh"', f'command = "{cmd}"')
    with pytest.raises(C.ConfigError, match="shell / crontab syntax"):
        D.load_services(root)


def test_cronrun_unexecutable_script_without_shebang_still_stamps(tmp_path):
    # Red if: an executable without shebang (ENOEXEC) or other OSError makes cronrun raise a traceback without a stamp
    from gideon.dev import cronrun as CR
    f = tmp_path / "noshebang"
    f.write_bytes(b"\x00\x01binary")
    f.chmod(0o755)
    assert CR.run([str(f)], ROOT) == 126


def test_cronrun_signal_killed_child_maps_to_128_plus_sig(tmp_path):
    # Red if: a wrapper killed by a signal gets a negative rc stamped / exit code is not the shell's 128+sig
    from gideon.dev import cronrun as CR
    sh = tmp_path / "selfkill.sh"
    sh.write_text("#!/bin/sh\nkill -TERM $$\n", encoding="utf-8")
    sh.chmod(0o755)
    assert CR.run([str(sh)], ROOT) == 128 + 15
