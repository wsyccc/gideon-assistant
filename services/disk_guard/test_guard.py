# -*- coding: utf-8 -*-
"""host-disk-guard graph: identify the disk by volume UUID / not mounted → diskutil mount once and read back / cannot mount → alert once / report recovery.

diskutil output is all fake (plist), ⛔ no ejecting drills on a real disk; push is fake too under the no-network seal.
Red if: the disk is identified by volume name again; not mounted but not mounted by us / mounted without read-back; read-only / wrong disk / unplugged taken as fine; alerts every beat / never; recovery not reported;
the allowlist gains format / erase / unmount / eject / repair; the guard hangs when diskutil hangs; the guard and the dispatch gate judge health with different scratch.probe.
"""
from __future__ import annotations

import importlib.util
import plistlib
from pathlib import Path

import pytest

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("disk_guard_flow", HERE / "guard.py")
G = importlib.util.module_from_spec(spec)
spec.loader.exec_module(G)
FG = G._fg()
DOC = HERE.parent.parent / "docs/design/host-disk-guard.md"
CFG = {**__import__("json").loads((HERE / "config.json").read_text())}
UUID = CFG["volume_uuid"]
OTHER = "11111111-2222-3333-4444-555555555555"
MP = "/Volumes/Models"


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path_factory, monkeypatch):
    """real_run reads / writes the stuck-pid record in the state directory: tests always point at a temp dir, ⛔ never the real ~/.local/state/gideon/hostdisk."""
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path_factory.mktemp("gstate")))


def plist(**kw) -> bytes:
    return plistlib.dumps(kw)


def info(uuid=UUID, mp=MP, writable=True, name="Models") -> bytes:
    return plist(VolumeUUID=uuid, MountPoint=mp, WritableVolume=writable, Writable=writable, VolumeName=name)


NOT_FOUND = plist(Error=True, ErrorMessage="Could not find disk: " + UUID, ExitCode=1)


class FakeDisk:
    """Fake diskutil + fake mount point probe. mode: mounted / unmounted / readonly / absent / elsewhere / hang."""

    def __init__(self, mode="mounted", occupied_by: str | None = None, mount_works=True):
        self.mode, self.occupied_by, self.mount_works = mode, occupied_by, mount_works
        self.calls: list[list] = []

    def run(self, argv, timeout):
        self.calls.append(list(argv))
        if argv[1] == "mount":
            if self.mount_works:
                self.mode = "mounted"
                return 0, b"Volume Models on disk7s1 mounted\n", ""
            return 1, b"", "Volume failed to mount"
        dev = argv[3]
        if dev == UUID:
            return {"mounted": (0, info(), ""), "readonly": (0, info(writable=False), ""),
                    "unmounted": (0, info(mp=""), ""), "absent": (1, NOT_FOUND, ""),
                    "elsewhere": (0, info(mp="/Volumes/Models 1"), ""),
                    "hang": (-1, b"", "did not return in 15s")}[self.mode]
        return 0, info(uuid=self.occupied_by or OTHER, name="Other"), ""      # who occupies the mount point

    def mounted(self, p) -> bool:        # is something at the mount point (not our disk)
        return self.occupied_by is not None

    @property
    def verbs(self):
        return [c[1] for c in self.calls]


class Pusher:
    def __init__(self, status="succeeded"):
        self.status, self.sent = status, []

    def __call__(self, title, body, rid):
        self.sent.append((title, body, rid))
        return self.status


class P:        # fake scratch.Status
    def __init__(self, ok=True, kind="ok", detail=""):
        self.ok, self.kind, self.detail = ok, kind, detail


def tick(tmp_path, disk, push, now, *, probe=None, cfg=None, dry=False):
    return G.run_once(cfg=cfg or CFG, run=disk.run, probe=probe or (lambda r: P()), push=push, d=tmp_path, now=now,
                      root=Path(MP) / "gideon", mp=Path(MP), mounted=disk.mounted, dry_run=dry, out=lambda *_: None)


# ---------- present ----------

def test_mounted_and_writable_does_nothing(tmp_path):
    """Red: a healthy disk gets mounted / a notification."""
    d, p = FakeDisk("mounted"), Pusher()
    r = tick(tmp_path, d, p, 1000)
    assert r["action"] == "ok" and r["kind"] == "ok"
    assert "mount" not in d.verbs and p.sent == []


def test_identifies_the_disk_by_volume_uuid_not_by_name(tmp_path):
    """Red: identifying by volume name / mount point again — every diskutil query must use the configured volume UUID (the volume name has been changed)."""
    d = FakeDisk("mounted")
    tick(tmp_path, d, Pusher(), 1000)
    assert d.calls[0] == ["diskutil", "info", "-plist", UUID]


# ---------- lost → mounted ----------

def test_unmounted_gets_exactly_one_diskutil_mount_then_readback(tmp_path):
    """Red: not mounted but not mounted by us / mounted without read-back / several mounts per beat."""
    d, p = FakeDisk("unmounted"), Pusher()
    probed = []
    r = tick(tmp_path, d, p, 1000, probe=lambda root: probed.append(root) or P())
    assert d.calls.count(["diskutil", "mount", UUID]) == 1
    assert probed == [Path(MP) / "gideon"]          # read-back = scratch.probe's write + read
    assert r["action"] == "remounted" and p.sent == []        # recovered within a beat: never alerted, no "recovered" needed


def test_mounted_but_unreadable_after_mount_is_not_ok(tmp_path):
    """Red: mounted but the read/write read-back fails (hung / no permission / mismatch) yet taken as fine."""
    d = FakeDisk("unmounted")
    r = tick(tmp_path, d, Pusher(), 1000, probe=lambda root: P(False, "hung", "did not return in 10s"))
    assert r["action"] == "failing" and r["kind"] == "hung"


# ---------- cannot mount → alert once → report recovery ----------

def test_mount_failure_alerts_once_after_two_ticks_and_recovery_reports_once(tmp_path):
    """Red: DM on a one-beat blip / never DM / push every beat / no report when fixed."""
    d, p = FakeDisk("unmounted", mount_works=False), Pusher()
    r1 = tick(tmp_path, d, p, 1000)
    assert r1["kind"] == "mount_failed" and p.sent == []          # first beat: try mounting, do not bother anyone
    r2 = tick(tmp_path, d, p, 1120)
    assert r2["notice"] == "alerted" and len(p.sent) == 1
    title, body, rid = p.sent[0]
    assert "不可用" in title and UUID in body and "不会格式化" in body and rid.startswith("hostdisk-mount_failed-")
    tick(tmp_path, d, p, 1240)
    tick(tmp_path, d, p, 1360)
    assert len(p.sent) == 1                                       # the same fault is pushed once
    d.mount_works = True
    r5 = tick(tmp_path, d, p, 1480)
    assert r5["notice"] == "recovered" and len(p.sent) == 2 and "恢复" in p.sent[1][0]
    assert "自动挂回" in p.sent[1][1]
    tick(tmp_path, d, p, 1600)
    assert len(p.sent) == 2                                       # recovery reported once too
    assert G.load_state(tmp_path)["fails"] == 0


def test_push_failure_keeps_pending_and_retries_with_a_fresh_request_id(tmp_path):
    """Red: a failed push counted as pushed (Alex never gets it) / the re-push reuses the request_id (the executor recorded failed, the same id only returns the old receipt, never sent)."""
    d, p = FakeDisk("absent"), Pusher("failed")
    tick(tmp_path, d, p, 1000)
    r = tick(tmp_path, d, p, 1120)
    assert r["notice"].startswith("push_failed") and G.load_state(tmp_path)["pending"]
    p.status = "succeeded"
    r = tick(tmp_path, d, p, 1240)
    assert r["notice"] == "alerted" and len(p.sent) == 2
    assert p.sent[0][2] != p.sent[1][2] and p.sent[0][2].rsplit("-", 1)[0] == p.sent[1][2].rsplit("-", 1)[0]
    assert p.sent[0][1] == p.sent[1][1]
    tick(tmp_path, d, p, 1360)
    assert len(p.sent) == 2


def test_push_exception_does_not_crash_the_guard(tmp_path):
    """Red: a broken notification path crashes the guard (launchd sees a failure, state not saved)."""
    def boom(*a):
        raise RuntimeError("server unreachable")
    d = FakeDisk("absent")
    tick(tmp_path, d, boom, 1000)
    r = tick(tmp_path, d, boom, 1120)
    assert r["notice"].startswith("push_failed") and G.load_state(tmp_path)["pending"]
    rids = []
    tick(tmp_path, d, lambda t, b, rid: rids.append(rid) or "succeeded", 1240)
    assert rids == ["hostdisk-absent-1000-0"]        # unknown outcome → re-push with the same request_id (maybe delivered; a new id defeats executor dedup)


def test_second_episode_of_the_same_fault_gets_its_own_text_and_request_id(tmp_path):
    """Red: after recovery the same fault recurs with the same body / request_id as before — the notify layer's 24h content dedup swallows it while the guard counts it delivered."""
    d, p = FakeDisk("absent"), Pusher()
    tick(tmp_path, d, p, 1000)
    tick(tmp_path, d, p, 1120)
    d.mode = "mounted"
    tick(tmp_path, d, p, 1240)
    d.mode = "absent"
    tick(tmp_path, d, p, 5000)
    tick(tmp_path, d, p, 5120)
    alerts = [x for x in p.sent if "不可用" in x[0]]
    assert len(alerts) == 2 and alerts[0][1] != alerts[1][1] and alerts[0][2] != alerts[1][2]


def test_pending_recovery_note_is_kept_not_rebuilt_every_tick(tmp_path):
    """Red: when the recovery notice cannot be pushed, every healthy beat rebuilds it (body has the time, request_id changes) → another one the beat after it goes out."""
    d, p = FakeDisk("absent"), Pusher()
    tick(tmp_path, d, p, 1000)
    tick(tmp_path, d, p, 1120)
    d.mode = "mounted"
    p.status = "failed"
    tick(tmp_path, d, p, 1240)
    tick(tmp_path, d, p, 1360)
    rec = [x for x in p.sent if "恢复" in x[0]]
    assert len(rec) == 2 and rec[0][1] == rec[1][1]            # same body, only the attempt number changes
    p.status = "succeeded"
    tick(tmp_path, d, p, 1480)
    tick(tmp_path, d, p, 1600)
    assert len([x for x in p.sent if "恢复" in x[0]]) == 3


def test_alert_that_may_have_been_delivered_still_gets_a_recovery_note(tmp_path):
    """Red: the alert was delivered remotely but the process died before bookkeeping (push raised = unknown); on disk recovery the guard drops the pending record → Alex never gets the recovery."""
    d = FakeDisk("absent")
    calls = []

    def flaky(title, body, rid):
        calls.append(title)
        if len(calls) == 1:
            raise TimeoutError("ssh timeout (actually delivered)")
        return "succeeded"
    tick(tmp_path, d, flaky, 1000)
    tick(tmp_path, d, flaky, 1120)
    d.mode = "mounted"
    tick(tmp_path, d, flaky, 1240)
    assert any("恢复" in t for t in calls)


def test_two_faults_flapping_inside_one_outage_alert_once_each(tmp_path):
    """Red: mount_failed / unknown flapping within one outage DMs on every switch (spam)."""
    d, p = FakeDisk("unmounted", mount_works=False), Pusher()
    for i in range(10):
        d.mode = "unmounted" if i % 2 == 0 else "hang"
        tick(tmp_path, d, p, 1000 + 120 * i)
    assert len(p.sent) == 2


def test_new_outage_alerts_again_even_if_the_last_recovery_note_never_went_out(tmp_path):
    """Red: it drops again before the previous recovery notice was sent → the old alerted stays and this same-kind fault counts as "already alerted", never pushed."""
    d, p = FakeDisk("absent"), Pusher()
    tick(tmp_path, d, p, 1000)
    tick(tmp_path, d, p, 1120)                         # alert sent
    d.mode = "mounted"
    p.status = "failed"
    tick(tmp_path, d, p, 1240)                         # recovery push fails, stays pending
    d.mode = "absent"
    p.status = "succeeded"
    n = len(p.sent)
    tick(tmp_path, d, p, 5000)
    tick(tmp_path, d, p, 5120)
    assert [x for x in p.sent[n:] if "不可用" in x[0]] and G.load_state(tmp_path)["alerted"] == "absent"


def test_unknown_push_result_counts_as_sent(tmp_path):
    """Red: an unknown outcome treated as not pushed and re-pushed (rule: no rerun of side effects on unknown)."""
    d, p = FakeDisk("absent"), Pusher("unknown")
    tick(tmp_path, d, p, 1000)
    tick(tmp_path, d, p, 1120)
    tick(tmp_path, d, p, 1240)
    assert len(p.sent) == 1


def test_recovery_before_alert_is_silent_and_drops_unsent_alert(tmp_path):
    """Red: the disk recovers before the alert got out, yet a stale alert / recovery notice is sent."""
    d, p = FakeDisk("absent"), Pusher("failed")
    tick(tmp_path, d, p, 1000)
    tick(tmp_path, d, p, 1120)                     # alert prepared but push failed
    n = len(p.sent)
    d.mode = "mounted"
    tick(tmp_path, d, p, 1240)
    assert len(p.sent) == n and G.load_state(tmp_path)["pending"] is None


def test_kind_change_after_alert_alerts_again_for_the_new_fault(tmp_path):
    """Red: after alerting "not mounted" it becomes "disk not found at all" and nothing more is said (Alex thinks it is still the old problem)."""
    d, p = FakeDisk("unmounted", mount_works=False), Pusher()
    for t in (1000, 1120):
        tick(tmp_path, d, p, t)
    d.mode = "absent"
    tick(tmp_path, d, p, 1240)
    assert len(p.sent) == 2 and "absent" in p.sent[1][1]


# ---------- wrong disk / read-only / unplugged / diskutil hung: no mount, no action, alert ----------

@pytest.mark.parametrize("mode,occupied,kind", [
    ("unmounted", OTHER, "wrong_disk"),        # our disk not mounted, another volume on the mount point
    ("elsewhere", None, "elsewhere"),          # our disk mounted as "Models 1"
    ("readonly", None, "readonly"),
    ("absent", None, "absent"),
    ("hang", None, "unknown"),                 # diskutil timeout
])
def test_faults_that_remount_cannot_fix_alert_without_touching_anything(tmp_path, mode, occupied, kind):
    """Red: this kind of fault gets mounted (on a wrong disk ours would mount as Models 1) / taken as fine / not alerted."""
    d, p = FakeDisk(mode, occupied_by=occupied), Pusher()
    r1 = tick(tmp_path, d, p, 1000)
    tick(tmp_path, d, p, 1120)
    assert r1["kind"] == kind
    assert "mount" not in d.verbs and len(p.sent) == 1 and kind in p.sent[0][1]
    assert set(d.verbs) == {"info"}


def test_wrong_disk_names_the_other_volume(tmp_path):
    """Red: the wrong-disk alert cannot say what occupies the mount point."""
    d, p = FakeDisk("unmounted", occupied_by=OTHER), Pusher()
    tick(tmp_path, d, p, 1000)
    assert OTHER in tick(tmp_path, d, p, 1120)["detail"] or "Other" in tick(tmp_path, d, p, 1240)["detail"]


def test_empty_directory_on_main_disk_is_unmounted_not_wrong_disk(tmp_path):
    """Red: an empty /Volumes/Models directory left on the main disk is taken as "another volume occupies it" and never mounted."""
    d = FakeDisk("unmounted", occupied_by=None)         # mounted() = False: an empty directory on the same device
    r = tick(tmp_path, d, Pusher(), 1000)
    assert d.calls.count(["diskutil", "mount", UUID]) == 1 and r["action"] == "remounted"


# ---------- backoff ----------

def test_mount_attempts_back_off_after_burst(tmp_path):
    """Red: a gone disk still hits diskarbitrationd every 2 minutes / never retried after backoff (not mounted even when replugged)."""
    d, p = FakeDisk("unmounted", mount_works=False), Pusher()
    for i in range(12):
        tick(tmp_path, d, p, 1000 + 120 * i)
    tries = d.calls.count(["diskutil", "mount", UUID])
    assert tries == 5 + 2          # first 5 beats (fails=0..4) + once each at fails=5, 10
    d.mount_works = True
    r = None
    for i in range(12, 20):
        r = tick(tmp_path, d, p, 1000 + 120 * i)
    assert r["kind"] == "ok"       # the next attempt during backoff still mounts


# ---------- only info / mount ----------

@pytest.mark.parametrize("argv", [
    ["diskutil", "eraseVolume", "APFS", "x", "/dev/disk7s1"], ["diskutil", "eraseDisk", "APFS", "x", "disk7"],
    ["diskutil", "apfs", "deleteVolume", UUID], ["diskutil", "unmount", UUID], ["diskutil", "unmount", "force", UUID],
    ["diskutil", "eject", UUID], ["diskutil", "repairVolume", UUID], ["diskutil", "verifyVolume", UUID],
    ["diskutil", "mount", OTHER], ["diskutil", "mount", "force", UUID], ["diskutil", "mountDisk", "disk7"],
    ["diskutil", "info", "-all"], ["diskutil", "info", "-plist"], ["diskutil", "info", "-plist", "-all"],
    ["hdiutil", "detach", MP], ["sh", "-c", "diskutil mount " + UUID],
])
def test_only_info_and_mount_of_configured_uuid_are_allowed(argv):
    """Red: the allowlist gains format / repair / eject / unmount / other volumes / non-diskutil (⛔ red line)."""
    with pytest.raises(G.Forbidden):
        G.check_argv(argv, UUID)


def test_allowed_argv_pass():
    G.check_argv(["diskutil", "info", "-plist", UUID], UUID)
    G.check_argv(["diskutil", "info", "-plist", MP], UUID)
    G.check_argv(["diskutil", "mount", UUID], UUID)


def test_flow_refuses_a_forbidden_call_even_with_an_injected_runner(tmp_path):
    """Red: the allowlist guards only the real runner and an injected fake bypasses it (tests would not notice someone adding erase to the guard)."""
    d = FakeDisk()
    app = G.DiskGuard(cfg=CFG, run=d.run, probe=lambda r: P(), push=Pusher(), d=tmp_path, now=1, root=Path(MP),
                      mp=Path(MP), mounted=d.mounted, out=lambda *_: None)
    with pytest.raises(G.Forbidden):
        app._dk(["diskutil", "unmount", UUID], 1)
    assert d.calls == []


# ---------- hard subprocess timeout ----------

def test_real_run_times_out_instead_of_hanging():
    """Red: the guard hangs with a hung diskutil (diskarbitrationd in U state), piling up in launchd."""
    import time
    t = time.time()
    rc, out, err = G.real_run(["sleep", "30"], 0.5)
    assert rc == -1 and time.time() - t < 5 and "did not return" in err


def test_real_run_does_not_pile_up_a_new_diskutil_while_a_hung_one_is_alive(tmp_path, monkeypatch):
    """Red: when diskutil cannot be killed (U state) a new one starts every 2 minutes, accumulating stuck processes."""
    import os
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    pidf = tmp_path / "hostdisk" / G.HUNG_PID
    pidf.parent.mkdir(parents=True)
    pidf.write_text(str(os.getpid()))                       # a surely alive pid poses as the stuck diskutil
    monkeypatch.setattr(G, "_is_diskutil", lambda pid: True)
    rc, out, err = G.real_run(["echo", "hi"], 5)
    assert rc == -1 and "has not exited" in err and out == b""
    import subprocess
    dead = subprocess.Popen(["true"])
    dead.wait()
    pidf.write_text(str(dead.pid))                          # exited: clear the record, run as usual
    assert G.real_run(["echo", "hi"], 5)[:2] == (0, b"hi\n") and not pidf.exists()
    pidf.write_text(str(os.getpid()))                       # pid reused by another process (not diskutil) → not stuck, run as usual
    monkeypatch.setattr(G, "_is_diskutil", lambda pid: False)
    assert G.real_run(["echo", "hi"], 5)[0] == 0
    pidf.write_text(str(dead.pid))                          # dry-run (record=False) leaves the real run's record alone
    assert G.real_run(["echo", "hi"], 5, record=False)[0] == 0 and pidf.exists()


def test_unkillable_diskutil_is_recorded_only_by_real_runs(tmp_path, monkeypatch):
    """Red: an unkillable diskutil's pid is not recorded (the next beat stacks another) / dry-run writes the record shared with real runs."""
    import subprocess

    class Stuck:
        pid = 999999

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired("diskutil", timeout)

        def kill(self):
            pass

        def poll(self):
            return None
    monkeypatch.setattr(G.subprocess, "Popen", lambda *a, **k: Stuck())
    pidf = G.state_dir() / G.HUNG_PID
    assert G.real_run(["diskutil", "info"], 0.1, record=False)[0] == -1 and not pidf.exists()
    assert G.real_run(["diskutil", "info"], 0.1)[0] == -1 and pidf.read_text() == "999999"


def test_a_second_run_is_skipped_while_a_tick_holds_the_lock(tmp_path):
    """Red: a manual run overlapping a launchd beat, both read-modify-write the same state (overwriting confirmed notification state)."""
    d = FakeDisk("absent")
    with G.tick_lock(tmp_path) as got:
        assert got
        r = tick(tmp_path, d, Pusher(), 1)
        assert r["action"] == "busy" and d.calls == []
    assert tick(tmp_path, d, Pusher(), 2)["action"] == "failing"          # runs normally once the lock is free


def test_hung_stat_or_probe_becomes_a_fault_instead_of_hanging_the_guard(tmp_path):
    """Red: a hung mount point stat / read-back (in-process, no timeout) traps the guard itself and no alert goes out."""
    import time
    cfg = {**CFG, "info_timeout_s": 0.3, "probe_timeout_s": 0.2, "probe_grace_s": 0.1}
    slow = FakeDisk("unmounted")
    slow.mounted = lambda p: time.sleep(5)
    t = time.time()
    r = G.run_once(cfg=cfg, run=slow.run, probe=lambda r: P(), push=Pusher(), d=tmp_path / "a", now=1, root=Path(MP),
                   mp=Path(MP), mounted=slow.mounted, out=lambda *_: None)
    assert r["kind"] == "unknown" and "stat" in r["detail"] and time.time() - t < 3
    ok = FakeDisk("mounted")
    t = time.time()
    r = G.run_once(cfg=cfg, run=ok.run, probe=lambda r: time.sleep(30), push=Pusher(), d=tmp_path / "b", now=1,
                   root=Path(MP), mp=Path(MP), mounted=ok.mounted, out=lambda *_: None)
    assert r["kind"] == "hung" and time.time() - t < 3


def test_real_run_returns_output_and_missing_binary_is_not_a_crash():
    rc, out, _ = G.real_run(["echo", "hi"], 5)
    assert (rc, out.strip()) == (0, b"hi")
    assert G.real_run(["/nonexistent/diskutil-x"], 5)[0] == 127


def test_hung_diskutil_is_unknown_fault_not_ok(tmp_path):
    d = FakeDisk("hang")
    assert tick(tmp_path, d, Pusher(), 1)["kind"] == "unknown"


# ---------- parsing ----------

def test_parse_info_variants():
    assert G.parse_info(0, info())["state"] == "found"
    assert G.parse_info(1, NOT_FOUND)["state"] == "absent"
    assert G.parse_info(0, b"<not plist")["state"] == "unknown"
    assert G.parse_info(1, plist(Error=True, ErrorMessage="Internal error"))["state"] == "unknown"
    assert G.parse_info(-1, b"", "timeout")["state"] == "unknown"
    f = G.parse_info(0, info(uuid=UUID.lower(), mp="/Volumes/Models/"))
    assert f["uuid"] == UUID and f["mount_point"] == "/Volumes/Models"      # case / trailing slash normalised


# ---------- same criterion as the dispatch gate ----------

def test_dispatch_gate_and_guard_use_the_same_probe(tmp_path):
    """Red: the guard invents its own "is the disk fine" criterion (dispatch stops while the guard says fine / the reverse). The guard reads back with scratch.probe,
    and the dispatch gate scratch.gate uses it too: the same fake probe result, the same conclusion on both sides."""
    from gideon.dev import scratch as SC
    for status in (SC.Status(True, "ok"), SC.Status(False, "unmounted", "not mounted"), SC.Status(False, "hung", "hung"),
                   SC.Status(False, "unwritable", "read-only")):
        d = FakeDisk("mounted")
        r = tick(tmp_path / status.kind, d, Pusher(), 1, probe=lambda root, s=status: s)
        gate = SC.gate(stamp=tmp_path / f"{status.kind}.stamp", push=lambda *_: False, probe_fn=lambda root, s=status: s,
                       host="friday", env={SC.ROOT_ENV: MP + "/gideon"})
        assert (r["kind"] == "ok") == (gate == ""), status.kind


def test_real_scratch_probe_reports_unmounted_for_a_missing_volume():
    """The guard uses scratch.probe by default: an unmounted /Volumes/<name> is judged unmounted (pure stat, disk untouched)."""
    from gideon.dev import scratch as SC
    assert SC.probe(Path("/Volumes/__gideon_no_such_vol__/gideon")).kind == "unmounted"


# ---------- dry-run ----------

def test_dry_run_never_mounts_pushes_or_writes_state(tmp_path):
    """Red: --dry-run really mounts / pushes / writes."""
    d, p = FakeDisk("unmounted"), Pusher()
    for t in (1, 2, 3):
        tick(tmp_path, d, p, t, dry=True)
    assert "mount" not in d.verbs and p.sent == [] and not (tmp_path / "state.json").exists()


# ---------- main ----------

def test_main_skips_on_other_hosts(monkeypatch, capsys):
    """Red: run on another machine (server / mac) it looks for friday's disk / reports "disk lost"."""
    from gideon import hostid
    monkeypatch.setattr(hostid, "host_id", lambda: "mac")
    monkeypatch.setattr(G, "run_once", lambda **kw: pytest.fail("should not run"))
    assert G.main([]) == 0 and "skip" in capsys.readouterr().out


def test_main_wires_scratch_probe_and_exits_zero_when_disk_bad(monkeypatch, tmp_path):
    """Red: non-zero exit while the disk is bad (service health reports it again) / the read-back is not wired to scratch.probe."""
    from gideon import hostid
    from gideon.dev import scratch as SC
    seen = {}
    monkeypatch.setattr(hostid, "host_id", lambda: "friday")
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(SC, "configured_root", lambda host=None, env=None: Path(MP) / "gideon")
    monkeypatch.setattr(G, "run_once", lambda **kw: seen.update(kw) or {"kind": "absent", "action": "failing"})
    assert G.main([]) == 0
    assert seen["probe"].func is SC.probe and seen["mp"] == Path(MP) and seen["run"].func is G.real_run and seen["run"].keywords == {"record": True}


# ---------- graph ----------

def _app(tmp_path):
    d = FakeDisk()
    return G.DiskGuard(cfg=CFG, run=d.run, probe=lambda r: P(), push=Pusher(), d=tmp_path, now=1, root=Path(MP),
                       mp=Path(MP), mounted=d.mounted, out=lambda *_: None).build()


def test_every_conditional_edge(tmp_path):
    """Red: an edge changed (e.g. "not mounted" sent to read-back, "wrong disk" sent to mount)."""
    app = _app(tmp_path)
    st = {"fails": 0}
    assert FG.route(app, "observe", {"obs": {"kind": "mounted"}, "st": st}) == "verify"
    assert FG.route(app, "observe", {"obs": {"kind": "unmounted"}, "st": st}) == "mount"
    assert FG.route(app, "observe", {"obs": {"kind": "unmounted"}, "st": {"fails": 6}}) == "settle"     # backoff
    assert FG.route(app, "observe", {"obs": {"kind": "unmounted"}, "st": {"fails": 10}}) == "mount"
    for k in ("wrong_disk", "elsewhere", "readonly", "absent", "unknown"):
        assert FG.route(app, "observe", {"obs": {"kind": k}, "st": st}) == "settle", k
    assert FG.route(app, "settle", {"st": {"pending": {"rid": "x"}}}) == "notify"
    assert FG.route(app, "settle", {"st": {"pending": None}}) == FG.END


def test_graph_paths_cover_every_edge_and_doc_matches(tmp_path):
    """Red: an edge no scenario walks / the manual flowchart disagrees with the code."""
    paths = []
    for mode, works, occ in (("mounted", True, None), ("unmounted", True, None), ("absent", True, None),
                             ("unmounted", False, None)):
        d, p = FakeDisk(mode, mount_works=works, occupied_by=occ), Pusher()
        app = G.DiskGuard(cfg=CFG, run=d.run, probe=lambda r: P(), push=p, d=tmp_path / f"{mode}{works}", now=1,
                          root=Path(MP), mp=Path(MP), mounted=d.mounted, out=lambda *_: None).build()
        for now in (1, 2, 3):                                   # alerting from the 2nd beat → notify
            app = G.DiskGuard(cfg=CFG, run=d.run, probe=lambda r: P(), push=p, d=tmp_path / f"{mode}{works}", now=now,
                              root=Path(MP), mp=Path(MP), mounted=d.mounted, out=lambda *_: None).build()
            _, path = FG.trace(app, {})
            paths.append(path)
    blk = FakeDisk("unmounted", mount_works=False)
    st = tmp_path / "blk"
    G.save_state(st, {"fails": 6, "kind": "mount_failed", "since": 1})
    app = G.DiskGuard(cfg=CFG, run=blk.run, probe=lambda r: P(), push=Pusher(), d=st, now=9, root=Path(MP),
                      mp=Path(MP), mounted=blk.mounted, out=lambda *_: None).build()
    paths.append(FG.trace(app, {})[1])
    assert FG.missing_edges(app, paths) == []
    assert FG.doc_problem(app, DOC, "host-disk-guard") is None


def test_notify_category_is_a_registered_private_message_class():
    """Red: the category the guard pushes is not registered in config/notify.toml (the executor refuses, Alex never gets it) / not a DM category ("DM Alex" becomes a group post)."""
    from gideon import notifycat
    c = notifycat.get(G.CATEGORY)
    assert c.feishu_to == "dm" and c.tier == "urgent" and c.expert == "gideon-hosts"
