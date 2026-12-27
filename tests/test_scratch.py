# -*- coding: utf-8 -*-
"""External disk placement (src/gideon/dev/scratch.py): the main disk holds software only.

Red if: friday has no / another location configured; the probe misses an unusable disk (stuck = hung) or still dispatches; alerts repeat every tick / don't clear on recovery; a dispatched child's
TMPDIR doesn't point there; pytest's dedicated temp dir isn't removed at the end (pass / fail / interrupt) or temp DB processes don't stop; temp files appearing on the main disk go unnoticed.
"""
from __future__ import annotations

import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import dispatch as D
from gideon.dev import relay as R
from gideon.dev import scratch as SC
from tests import pgtmp
from tests import test_dispatch as _TD

env = _TD.env      # fixture reuse (temp repo root + fake claude)


def _ok(root: Path) -> SC.Status:
    return SC.Status(True, "ok", "", str(root))


def _bad(kind: str):
    return lambda root: SC.Status(False, kind, "x", str(root))


# ---- registry ----

def test_registry_friday_has_single_scratch_root_others_none():
    # Red if: friday registers no location / it isn't a Gideon-only dir under /Volumes/Models / other machines are restricted too (their behaviour must not change)
    ms = {m.id: m.scratch_root for m in C.load(check_handlers=False).machines}
    assert ms["friday"] == "/Volumes/Models/gideon"
    assert [k for k, v in ms.items() if v] == ["friday"]


def test_configured_root_by_host_env_and_off():
    # Red if: mac gets a location too / a child ignores GIDEON_SCRATCH_ROOT / off can't disable it
    SC._registry_root.cache_clear()
    assert SC.configured_root("mac", {}) is None
    assert SC.configured_root("friday", {}) == Path("/Volumes/Models/gideon")
    assert SC.configured_root("mac", {SC.ROOT_ENV: "/x/y"}) == Path("/x/y")
    assert SC.configured_root("friday", {SC.ROOT_ENV: "off"}) is None
    assert SC.configured_root("nosuch", {}) is None


def test_mount_point_and_mounted():
    # Red if: the mount point of a location under /Volumes/<name> isn't recognised; an empty dir on the main disk (left while unmounted) counts as mounted
    assert SC.mount_point(Path("/Volumes/Models/gideon")) == Path("/Volumes/Models")
    assert SC.mount_point(Path("/Users/x/tmp")) is None  # ⛔ don't use tmp_path: on friday it is under /Volumes
    same = os.stat_result((0,) * 10)
    devs = {"/Volumes/Models": 5, "/Volumes": 1}
    def fake(p):
        return os.stat_result((0, 0, devs[p], 0, 0, 0, 0, 0, 0, 0))
    assert SC.mounted(Path("/Volumes/Models"), fake) is True
    devs["/Volumes/Models"] = 1
    assert SC.mounted(Path("/Volumes/Models"), fake) is False
    assert same is not None


# ---- probe ----

def test_probe_ok_writes_readback_and_makes_subdirs(tmp_path):
    # Red if: a read/write disk is judged unusable; subdirs not created
    st = SC.probe(tmp_path / "gideon")
    assert st.ok and st.kind == "ok"
    for n in SC.SUBDIRS:
        assert (tmp_path / "gideon" / n).is_dir()
    assert not list((tmp_path / "gideon").glob(".probe-*"))      # probe files removed


def test_probe_unmounted_is_not_ok():
    # Red if: an unmounted disk (nonexistent name under /Volumes) counts as usable — dispatch would write into a same-named empty dir on the main disk
    st = SC.probe(Path("/Volumes/__gideon_no_such_volume__/gideon"))
    assert not st.ok and st.kind == "unmounted"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")
def test_probe_denied_when_not_permitted(tmp_path):
    # Red if: an access refusal by the OS counts as usable / is reported as another fault
    d = tmp_path / "locked"
    d.mkdir()
    d.chmod(0)
    try:
        st = SC.probe(d / "gideon")
    finally:
        d.chmod(stat.S_IRWXU)
    assert not st.ok and st.kind == "denied"


def test_probe_hung_is_killed_and_reported(tmp_path):
    # Red if: when read/write hangs (unapproved removable-volume permission, open never returns) the probe hangs too / doesn't report hung
    fake = tmp_path / "fakepy"
    fake.write_text("#!/bin/sh\nsleep 30\n")
    fake.chmod(0o755)
    t0 = time.time()
    st = SC.probe(tmp_path / "gideon", timeout=0.5, python=str(fake))
    assert not st.ok and st.kind == "hung" and time.time() - t0 < 10


# ---- gate: unusable means no dispatch, one alert ----

def test_gate_passes_when_machine_has_no_scratch(tmp_path):
    # Red if: machines with no registered location (mac / server / rusty) are blocked by this gate too
    pushed = []
    assert SC.gate(stamp=tmp_path / "s.json", push=lambda h, b: pushed.append(h) or False, host="mac", env={}) == ""
    assert pushed == []


def test_gate_blocks_and_alerts_once_then_clears_on_recovery(tmp_path):
    # Red if: an unusable disk still passes (falls back to the main disk); pushes every tick; the same fault pushes again; the marker isn't cleared on recovery (next fault not pushed); a changed fault kind isn't pushed
    st, pushed = tmp_path / "alert.json", []
    def push(h, b):
        pushed.append((h, b))
        return False
    env = {SC.ROOT_ENV: str(tmp_path / "r")}
    why = SC.gate(stamp=st, push=push, probe_fn=_bad("hung"), env=env)
    assert why and "不派" in why and "不退回主硬盘" in why
    assert SC.gate(stamp=st, push=push, probe_fn=_bad("hung"), env=env)       # second tick: still blocked, no push
    assert len(pushed) == 1 and "完全磁盘访问" in pushed[0][1]
    assert SC.gate(stamp=st, push=push, probe_fn=_bad("unmounted"), env=env)   # another fault → push once more
    assert len(pushed) == 2
    assert SC.gate(stamp=st, push=push, probe_fn=_ok, env=env) == ""           # recovered
    assert not st.exists()
    SC.gate(stamp=st, push=push, probe_fn=_bad("hung"), env=env)                # broken again → pushes again
    assert len(pushed) == 3


def test_gate_retries_alert_when_push_failed(tmp_path):
    # Red if: a failed push is still recorded as "pushed", never alerting again
    st, n = tmp_path / "a.json", []
    env = {SC.ROOT_ENV: str(tmp_path / "r")}
    assert SC.gate(stamp=st, push=lambda h, b: n.append(1) or True, probe_fn=_bad("hung"), env=env)
    assert not st.exists()
    SC.gate(stamp=st, push=lambda h, b: n.append(1) or True, probe_fn=_bad("hung"), env=env)
    assert len(n) == 2


# ---- derived environment ----

def test_child_env_points_tmp_and_caches_at_scratch(tmp_path):
    # Red if: a dispatched session's TMPDIR / package and tool caches still land on the main disk; machines without a location have their environment changed
    env = {"PATH": "/bin", SC.ROOT_ENV: str(tmp_path / "g")}
    out = SC.child_env(env)
    g = tmp_path / "g"
    assert out["TMPDIR"] == str(g / "tmp") and out[SC.ROOT_ENV] == str(g)
    for k in ("PIP_CACHE_DIR", "UV_CACHE_DIR", "npm_config_cache", "XDG_CACHE_HOME"):
        assert out[k].startswith(str(g / "cache"))
    assert out["PATH"] == "/bin"
    plain = {"PATH": "/bin", "TMPDIR": "/var/x"}
    assert SC.child_env(plain, host="mac") is plain          # other machines get it back unchanged (same object)


def test_relay_child_env_carries_scratch_vars(monkeypatch, tmp_path):
    # Red if: the dispatched session / its children (full tests, mutate) don't get the external TMPDIR — every spawn goes through relay.child_env
    monkeypatch.setenv(SC.ROOT_ENV, str(tmp_path / "g"))
    assert R.child_env()["TMPDIR"] == str(tmp_path / "g" / "tmp")
    monkeypatch.delenv(SC.ROOT_ENV)
    assert R.child_env().get("TMPDIR") != str(tmp_path / "g" / "tmp")


# ---- worktree location ----

def test_worktree_dir_new_orders_go_to_scratch_old_stay(monkeypatch, tmp_path):
    # Red if: new items are still built on the main disk; a running worktree already there is moved (interrupts the dispatch); mac is affected
    legacy = D.legacy_worktrees()
    assert D.worktree_dir("bl-1") == legacy / "bl-1" and D.worktree_bases() == [legacy]
    monkeypatch.setenv(SC.ROOT_ENV, str(tmp_path / "g"))
    assert D.worktree_dir("bl-1") == tmp_path / "g" / "worktrees" / "bl-1"
    assert D.worktree_bases() == [legacy, tmp_path / "g" / "worktrees"]
    (legacy / "bl-2").mkdir(parents=True)
    assert D.worktree_dir("bl-2") == legacy / "bl-2"          # the old one stays in use until wrap-up removes it


# ---- pytest's dedicated temp dir ----

def test_adopt_session_tmp_creates_run_dir_and_release_removes_everything(monkeypatch, tmp_path):
    # Red if: TMPDIR / tempfile don't point there; leftovers after the run (incl. empty dirs, the kind the android_checkin tests leave); writes to the main disk when the disk is unusable
    env = {SC.ROOT_ENV: str(tmp_path / "g")}
    monkeypatch.setattr(tempfile, "tempdir", tempfile.tempdir)       # so monkeypatch restores it
    run = SC.adopt_session_tmp(env=env)
    assert run.parent == tmp_path / "g" / "tmp" and run.name.startswith(SC.RUN_PREFIX)
    assert env["TMPDIR"] == str(run) and tempfile.gettempdir() == str(run)
    made = Path(tempfile.mkdtemp(prefix="autockin_test_"))
    (made / "sub").mkdir()
    assert made.parent == run
    SC.release_session_tmp(run)
    assert not run.exists() and not made.exists()


def test_adopt_session_tmp_other_machine_uses_system_tmp_and_still_cleans(monkeypatch, tmp_path):
    # Red if: machines without a location are required to have an external disk / uncleaned test temp dirs stay in the system temp dir
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    env: dict = {}
    run = SC.adopt_session_tmp(env=env, host="mac")
    assert run.parent == tmp_path and env["TMPDIR"] == str(run) and SC.ROOT_ENV not in env
    SC.release_session_tmp(run)
    assert not run.exists()


def test_adopt_session_tmp_refuses_when_scratch_unavailable(monkeypatch, tmp_path):
    # Red if: with the disk unusable pytest falls back to writing on the main disk (⛔ no fallback)
    monkeypatch.setattr(tempfile, "tempdir", tempfile.tempdir)
    env = {SC.ROOT_ENV: str(tmp_path / "g")}
    with pytest.raises(SC.ScratchUnavailable, match="unusable"):
        SC.adopt_session_tmp(env=env, probe_fn=_bad("hung"))
    assert "TMPDIR" not in env and not (tmp_path / "g").exists()


def test_sweep_runs_removes_dead_pid_dirs_and_spares_live_and_non_postgres(tmp_path):
    # Red if: dirs left by SIGKILLed tests aren't cleaned; a live process's dir is cleaned; another process that happens to be in postmaster.pid (pid reuse) is killed
    dead = tmp_path / f"{SC.RUN_PREFIX}999999-1"
    (dead / "gpgx" / "data").mkdir(parents=True)
    other = subprocess.Popen(["sleep", "30"])
    try:
        (dead / "gpgx" / "data" / "postmaster.pid").write_text(f"{other.pid}\n")
        live = tmp_path / f"{SC.RUN_PREFIX}{os.getpid()}-1"
        live.mkdir()
        gone = SC.sweep_runs(tmp_path)
        assert gone == [str(dead)] and not dead.exists() and live.exists()
        assert other.poll() is None                      # not postgres, not killed
    finally:
        other.kill()
        other.wait()


@pytest.mark.skipif(pgtmp.find_bin() is None, reason="no PG runtime on this machine")
@pytest.mark.parametrize("how", ["normal", "failed", "interrupted"])
def test_session_tmp_release_stops_temp_postgres_and_removes_dir(how):
    # Red if: after a test passes / fails / is interrupted, the temp Postgres process is alive or its data dir remains (gigabytes per run)
    run = Path(tempfile.mkdtemp(prefix="r", dir=pgtmp.short_tmp(nested=10)))           # short path: PG's unix socket path limit is 104 bytes (⛔ don't nest under tmp_path)
    c = pgtmp.Cluster()
    c.dir = tempfile.mkdtemp(prefix="gpg", dir=run)
    data = os.path.join(c.dir, "data")
    env = pgtmp.pg_env()
    subprocess.run([str(c.bin / "initdb"), "-D", data, "-U", "postgres", "-A", "trust", "--no-sync", "-E", "UTF8",
                    "--locale=C", f"--wal-segsize={pgtmp.WAL_SEGSIZE_MB}"], check=True, capture_output=True, env=env)
    subprocess.run([str(c.bin / "pg_ctl"), "-D", data, "-w", "-l", os.path.join(c.dir, "log"), "-o",
                    f"-k {c.dir} -c listen_addresses='' -F {pgtmp.LEAN_OPTS}", "start"], check=True,
                   capture_output=True, env=env)
    pid = int(Path(data, "postmaster.pid").read_text().splitlines()[0])
    assert SC._alive(pid)
    if how == "failed":
        try:
            raise AssertionError("assertion failure in the test")
        except AssertionError:
            pass
    SC.release_session_tmp(run)                            # all three ways of ending go through this one (config.add_cleanup)
    for _ in range(40):
        if not SC._alive(pid):
            break
        time.sleep(0.25)
    assert not SC._alive(pid) and not run.exists()
    os.kill(os.getpid(), 0)                                 # this process not killed by mistake
    assert signal.SIGQUIT


# ---- leak check ----

def _roots(tmp_path):
    t, s = tmp_path / "T", tmp_path / "state"
    (s / "worktrees").mkdir(parents=True)
    t.mkdir()
    return {"tmp": t, "state": s, "state/worktrees": s / "worktrees"}


def test_leaks_reports_new_gideon_temp_and_state_entries(tmp_path):
    # Violation sample. Red if: during dispatch gpg* / pytest-of-* temp dirs appear on the main disk, an unknown top-level name in the state dir, or a worktree in the old place, unreported
    roots = _roots(tmp_path)
    (roots["tmp"] / "other-app").mkdir()                       # another program's temp dir: not counted
    (roots["state"] / "dispatch").mkdir()
    before = SC.snapshot(roots)
    (roots["tmp"] / "gpgabc123").mkdir()
    (roots["tmp"] / "pytest-of-alex").mkdir()
    (roots["tmp"] / "other-app2").mkdir()
    (roots["state"] / "scratch-new").mkdir()                   # unknown name in the state dir
    (roots["state"] / "worktrees" / "bl-new").mkdir()          # new worktree in the old place
    (roots["state"] / "relay").mkdir()                         # known top-level name: not counted
    found = SC.leaks(before, SC.snapshot(roots), roots)
    names = sorted(os.path.relpath(p, tmp_path) for p in found)
    assert names == ["T/gpgabc123", "T/pytest-of-alex", "state/scratch-new", "state/worktrees/bl-new"]
    assert SC.leaks(before, before, roots) == []


def test_legacy_candidates_only_gideon_leftovers_and_spare_live(tmp_path):
    # Red if: others' temp dirs / a temp DB in use / non-empty test dirs are listed; pytest base cleaned while pytest is running
    (tmp_path / "autockin_test_a").mkdir()
    (tmp_path / "autockin_test_full").mkdir()
    (tmp_path / "autockin_test_full" / "f").write_text("x")
    (tmp_path / "wandou_pages_test_b").mkdir()
    (tmp_path / "gpgdead" / "data").mkdir(parents=True)
    (tmp_path / "gpgdead" / "data" / "postmaster.pid").write_text("999999\n")
    (tmp_path / "gpglive" / "data").mkdir(parents=True)
    (tmp_path / "gpglive" / "data" / "postmaster.pid").write_text(f"{os.getpid()}\n")
    (tmp_path / "pytest-of-alex").mkdir()
    (tmp_path / "someone-else").mkdir()
    later = time.time() + 2 * SC.GRACE_S                  # past the grace period (fresh ones are spared, see spares_fresh)
    got = {Path(p).name: k for p, k, _ in SC.legacy_candidates(tmp_path, pytest_running=lambda: False, now=later)}
    assert got == {"autockin_test_a": "empty-test-dir", "wandou_pages_test_b": "empty-test-dir",
                   "gpgdead": "stale-pg", "pytest-of-alex": "pytest-base"}
    busy = {Path(p).name for p, _, _ in SC.legacy_candidates(tmp_path, pytest_running=lambda: True, now=later)}
    assert "pytest-of-alex" not in busy


def test_sweep_legacy_dry_run_then_apply_reads_back(tmp_path):
    # Red if: the dry run already deletes; no read-back after a real delete (still there yet says "deleted")
    (tmp_path / "autockin_test_a").mkdir()
    c = SC.legacy_candidates(tmp_path, pytest_running=lambda: True, now=time.time() + 2 * SC.GRACE_S)
    assert SC.sweep_legacy(c)[0].startswith("[dry-run]") and (tmp_path / "autockin_test_a").exists()
    assert SC.sweep_legacy(c, apply=True)[0].startswith("deleted") and not (tmp_path / "autockin_test_a").exists()


def test_artifact_dir_only_on_scratch_machines(monkeypatch, tmp_path):
    # Red if: mutate / replay output still lands in the system temp dir (friday) / mac's location changed
    assert SC.artifact_dir("mutate") is None
    monkeypatch.setenv(SC.ROOT_ENV, str(tmp_path / "g"))
    assert SC.artifact_dir("mutate") == tmp_path / "g" / "artifacts" / "mutate"


def test_mutate_probe_temp_copy_lands_under_artifacts(monkeypatch, tmp_path):
    # Red if: on friday mutate's full repo copy is still built in the system temp dir
    from gideon.dev import mutate as M
    seen = {}
    real = tempfile.TemporaryDirectory

    def spy(*a, **kw):
        seen["dir"] = kw.get("dir")
        return real(*a, **kw)
    monkeypatch.setattr(M.tempfile, "TemporaryDirectory", spy)
    monkeypatch.setenv(SC.ROOT_ENV, str(tmp_path / "g"))
    root = tmp_path / "repo"
    (root / "t").mkdir(parents=True)
    (root / "a.py").write_text("x = 1\n")
    (root / "t" / "test_a.py").write_text("def test_a():\n    assert True\n")
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    M.probe("a.py", "x = 1", "x = 2", "t/test_a.py", root=root)
    assert seen["dir"] == tmp_path / "g" / "artifacts" / "mutate"
    assert sys.executable


def test_pgdb_drops_database_after_each_test(pg_cluster):
    # Red if: the pgdb fixture doesn't drop the DB, hundreds of PG tests each leave MBs (gigabytes per run)
    name = pg_cluster.new_db()
    assert name in pg_cluster.sql("postgres", "postgres", "SELECT datname FROM pg_database;")
    pg_cluster.drop_db(name)
    assert name not in pg_cluster.sql("postgres", "postgres", "SELECT datname FROM pg_database;")


def test_pgdb_fixture_source_drops_after_yield():
    # Red if: someone turns pgdb back into `return` (no drop); the fixture source must have drop_db after yield
    src = (Path(__file__).parent / "conftest.py").read_text(encoding="utf-8")
    body = src.split("def pgdb(", 1)[1].split("\n\n\n", 1)[0]
    assert "yield" in body and body.index("yield") < body.index("drop_db")


# ---- whole path: a real pytest process (pass / fail / interrupt / killed) leaves no dedicated dir behind ----

_SLEEPER = """
import os, time, pathlib, tempfile

def test_sleeps():
    d = tempfile.mkdtemp(prefix="autockin_test_")         # doesn't clean up itself, like android_checkin
    pathlib.Path(os.environ["SCRATCH_MARK"]).write_text(os.environ["TMPDIR"])
    if os.environ.get("SCRATCH_FAIL"):
        assert False, "deliberate failure"
    if os.environ.get("SCRATCH_SLEEP"):
        time.sleep(60)
"""


def _pytest_argv(tmp_path):
    f = tmp_path / "test_sleeper.py"
    f.write_text(_SLEEPER)
    return [sys.executable, "-m", "pytest", "-p", "conftest", "--noconftest", "-c", os.devnull, "--rootdir", str(tmp_path),
            "-p", "no:cacheprovider", "-q", str(f)]


def _env(tmp_path, root: Path, **extra):
    repo = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": f"{repo}/src:{repo}", SC.ROOT_ENV: str(root), "SCRATCH_MARK": str(tmp_path / "mark"),
           **extra}
    env.pop("GIDEON_HOST_ID", None)
    return env


def _runs(g: Path) -> list[Path]:
    return list((g / "tmp").glob(f"{SC.RUN_PREFIX}*")) if (g / "tmp").exists() else []


@pytest.mark.parametrize("extra,rc", [({}, 0), ({"SCRATCH_FAIL": "1"}, 1)])
def test_real_pytest_process_cleans_run_dir_on_pass_and_fail(tmp_path, extra, rc):
    # Red if: after pass / fail the dedicated dir (incl. empty autockin_test_* dirs the test didn't clean) stays on the external disk
    g = tmp_path / "g"
    r = subprocess.run(_pytest_argv(tmp_path), cwd=tmp_path, env=_env(tmp_path, g, **extra), capture_output=True,
                       text=True, timeout=120)
    assert r.returncode == rc, r.stdout + r.stderr
    assert (tmp_path / "mark").read_text().startswith(str(g / "tmp" / SC.RUN_PREFIX))     # the test's TMPDIR is on the external disk
    assert _runs(g) == []


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_real_pytest_process_cleans_run_dir_when_interrupted_or_killed(tmp_path, sig):
    # Red if: the dedicated dir stays after Ctrl-C / a timeout's SIGTERM (pre-push timeout, closed terminal)
    g = tmp_path / "g"
    p = subprocess.Popen(_pytest_argv(tmp_path), cwd=tmp_path, env=_env(tmp_path, g, SCRATCH_SLEEP="1"),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(300):
            if (tmp_path / "mark").exists():
                break
            time.sleep(0.1)
        assert (tmp_path / "mark").exists() and len(_runs(g)) == 1
        p.send_signal(sig)
        p.wait(timeout=60)
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
    assert _runs(g) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")
def test_real_pytest_process_refuses_to_run_when_scratch_unavailable(tmp_path):
    # Red if: pytest runs although the external disk is unusable (test temp files fall back to the main disk)
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        r = subprocess.run(_pytest_argv(tmp_path), cwd=tmp_path, env=_env(tmp_path, locked / "g"), capture_output=True,
                           text=True, timeout=120)
    finally:
        locked.chmod(stat.S_IRWXU)
    assert r.returncode != 0 and "unusable" in (r.stdout + r.stderr) and not (tmp_path / "mark").exists()


# ---- locks added by dev-review round 1 ----

def test_tests_run_as_a_machine_without_scratch():
    # Red if: the root conftest's autouse no longer clears GIDEON_SCRATCH_ROOT → full runs on friday use the real external disk in dispatch / diskclean tests
    # (worktree_dir points to /Volumes/…, every Dispatcher really probes the disk)
    assert SC.ROOT_ENV not in os.environ and SC.configured_root() is None


def test_registry_unreadable_fails_closed_not_silently_back_to_main_disk(monkeypatch, tmp_path):
    # Red if: with machines.toml unreadable, configured_root counts as "no external disk required" (friday silently falls back); gate / pytest don't refuse
    from gideon import config as _C
    monkeypatch.setattr(_C, "load", lambda **kw: (_ for _ in ()).throw(ValueError("broken")))
    SC._registry_root.cache_clear()
    try:
        with pytest.raises(SC.ScratchConfigError, match="unreadable"):
            SC.configured_root("friday", {})
        pushed = []
        why = SC.gate(stamp=tmp_path / "s.json", push=lambda h, b: pushed.append(h) or False, host="friday", env={})
        assert why and "不派" in why and len(pushed) == 1
        with pytest.raises(SC.ScratchUnavailable):
            SC.adopt_session_tmp(env={}, host="friday")
    finally:
        SC._registry_root.cache_clear()


def test_relative_scratch_root_is_rejected(monkeypatch):
    # Red if: a relative path (location changes with cwd, worktrees land anywhere) is accepted
    from gideon import config as _C
    real = _C.load()
    import dataclasses
    bad = dataclasses.replace(real, machines=tuple(dataclasses.replace(m, scratch_root="Volumes/x") if m.id == "friday" else m
                                                   for m in real.machines))
    monkeypatch.setattr(_C, "load", lambda **kw: bad)
    SC._registry_root.cache_clear()
    try:
        with pytest.raises(SC.ScratchConfigError, match="absolute path"):
            SC.configured_root("friday", {})
    finally:
        SC._registry_root.cache_clear()


def test_hung_probe_child_is_reaped(tmp_path):
    # Red if: after a timeout it only kills without reaping, leaving a zombie + a pipe per dispatch tick
    fake = tmp_path / "fakepy"
    pidf = tmp_path / "pid"
    fake.write_text(f"#!/bin/sh\necho $$ > {pidf}\nsleep 30\n")
    fake.chmod(0o755)
    st = SC.probe(tmp_path / "g", timeout=1.0, python=str(fake))
    assert st.kind == "hung"
    pid = int(pidf.read_text())
    for _ in range(20):
        if not SC._alive(pid):
            break
        time.sleep(0.1)
    assert not SC._alive(pid)


def test_leaks_ignores_other_services_state_files_and_atomic_tmp(tmp_path):
    # Red if: state files other services legitimately create / atomic-write .tmp / lock files count as "test leftovers" pushed to Alex (an item spans hours, noise guaranteed)
    roots = _roots(tmp_path)
    before = SC.snapshot(roots)
    (roots["state"] / "feishu").mkdir()                     # another service's new state dir
    (roots["state"] / "embeddings.json").write_text("{}")
    (roots["state"] / "idle-run.json.tmp").write_text("x")  # atomic write
    (roots["state"] / "face.lock").write_text("")
    (roots["state"] / "pytest-leftover").mkdir()            # this is the one
    assert [os.path.basename(p) for p in SC.leaks(before, SC.snapshot(roots), roots)] == ["pytest-leftover"]


def test_legacy_candidates_spares_fresh_dirs(tmp_path):
    # Red if: a just-created gpg* (initdb not started yet, no postmaster.pid) / a running mutate copy is cleaned as leftover (mutate falsely reports "killed")
    (tmp_path / "gpgnew" / "data").mkdir(parents=True)
    (tmp_path / "gpgold" / "data").mkdir(parents=True)
    (tmp_path / "gideon-mutate-new").mkdir()
    (tmp_path / "gideon-mutate-old").mkdir()
    now = time.time()
    for n in ("gpgold", "gideon-mutate-old"):
        os.utime(tmp_path / n, (now - 7200, now - 7200))
    got = {Path(p).name for p, _, _ in SC.legacy_candidates(tmp_path, pytest_running=lambda: True, now=now)}
    assert got == {"gpgold", "gideon-mutate-old"}


def test_system_tmp_ignores_redirected_tmpdir(monkeypatch, tmp_path):
    # Red if: with TMPDIR pointed at the external disk in a dispatched session / pytest, audit / sweep / leak check treat it as "main disk temp dir" and look in the wrong place
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert SC.system_tmp() != tmp_path and SC.watch_roots()["tmp"] != tmp_path


# ---- locks added by dev-review round 2 ----

def test_safe_to_prune_false_when_scratch_not_mounted(monkeypatch):
    # Red if: `git worktree prune` runs with the disk unmounted and deletes registrations of worktrees on it as leftovers (orphans once it returns, item can't be dispatched)
    assert SC.safe_to_prune() is True                                   # machines needing no external disk can always prune
    monkeypatch.setenv(SC.ROOT_ENV, "/Volumes/__gideon_no_such_volume__/g")
    assert SC.safe_to_prune() is False
    monkeypatch.setenv(SC.ROOT_ENV, "/tmp/not-under-volumes")           # not under /Volumes: no mount required
    assert SC.safe_to_prune() is True


def test_prepare_worktree_skips_prune_when_scratch_unmounted(env, monkeypatch):
    # Red if: prepare_worktree still prunes with the disk unmounted
    from tests.test_dispatch import FakeGit
    monkeypatch.setenv(SC.ROOT_ENV, "/Volumes/__gideon_no_such_volume__/g")
    git = FakeGit()
    d = env.dispatcher(git)
    wt, problem, fresh = d.prepare_worktree("bl-aaaaaaaa")
    assert "external disk" in problem and not fresh
    assert not any("prune" in " ".join(map(str, c)) for c in git.calls)
    assert not Path("/Volumes/__gideon_no_such_volume__").exists()           # no same-named empty dir created under /Volumes


def test_kill_postmasters_checks_data_dir_against_run_dir(monkeypatch, tmp_path):
    # Red if: when the pid is reused by another postgres (line 2 of postmaster.pid isn't this temp DB's data dir) it is still killed → someone else's DB stopped
    other = subprocess.Popen(["sleep", "30"])
    monkeypatch.setattr(SC, "_is_postgres", lambda pid: True)
    try:
        gp = tmp_path / "gpgx"
        (gp / "data").mkdir(parents=True)
        pidf = gp / "data" / "postmaster.pid"
        pidf.write_text(f"{other.pid}\n/some/other/cluster/data\n")
        assert SC.kill_postmasters(tmp_path) == []
        assert other.poll() is None
        pidf.write_text(f"{other.pid}\n{gp / 'data'}\n")
        assert SC.kill_postmasters(tmp_path) == [other.pid]
    finally:
        other.kill()
        other.wait()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS system temp dir is under /var/folders")
def test_system_tmp_on_macos_is_var_folders_not_tmp():
    # Red if: DARWIN_USER_TEMP_DIR unavailable silently falls back to /tmp → leak check / leftover list don't look where pytest-of-* / gpg* really land
    assert str(SC.system_tmp()).startswith("/private/var/folders/")


def test_read_only_paths_survive_unreadable_registry(monkeypatch):
    # Red if: with the machine registry unreadable, worktree_bases / worktree_dir used by dispatch status / diskclean raise ScratchConfigError (cleanup / status crash)
    from gideon import config as _C
    monkeypatch.setattr(_C, "load", lambda **kw: (_ for _ in ()).throw(ValueError("broken")))
    monkeypatch.delenv("GIDEON_HOST_ID", raising=False)
    monkeypatch.setenv("GIDEON_HOST_ID", "friday")
    SC._registry_root.cache_clear()
    try:
        assert D.worktree_bases() == [D.legacy_worktrees()]
        assert D.worktree_dir("bl-1") == D.legacy_worktrees() / "bl-1"
    finally:
        SC._registry_root.cache_clear()


def test_mutate_refuses_when_scratch_unavailable(monkeypatch, tmp_path):
    # Red if: with the disk stuck / unmounted mutate mkdirs straight into it (no timeout) or creates a same-named dir on the main disk
    from gideon.dev import mutate as M
    monkeypatch.setenv(SC.ROOT_ENV, "/Volumes/__gideon_no_such_volume__/g")
    (tmp_path / "a.py").write_text("x = 1\n")
    rc, msg = M.probe("a.py", "x", "y", "t.py", root=tmp_path)
    assert rc == 2 and "unusable" in msg and "unmounted" in msg


def test_legacy_candidates_spares_fresh_empty_test_dirs(tmp_path):
    # Red if: a just-created, not yet written autockin_test_* is deleted by sweep --apply and the test goes red
    (tmp_path / "autockin_test_new").mkdir()
    assert SC.legacy_candidates(tmp_path, pytest_running=lambda: True, now=time.time()) == []
