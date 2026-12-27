# -*- coding: utf-8 -*-
"""host-disk-guard: auto-remount and alert when friday's external disk /Volumes/Models drops.

The disk holds the local models (omlx / strata) plus dispatch worktrees and test temp files (`dev/scratch.py`); without it the local models cannot start.
launchd runs the graph every 2 minutes: identify the disk (by **APFS volume UUID**, never by volume name) → not mounted: `diskutil mount <UUID>` once → read back (the same
`scratch.probe` as the dispatch gate: mount point, mkdir, write + fsync + read back + delete) → DM the owner **once**, only after `alert_after` consecutive failed ticks; report recovery.
Stopping dispatch is not done here: the gate `scratch.gate` uses the same `scratch.probe`, judges unmounted itself when the disk drops, and stops dispatching.

⛔ Only `diskutil info` and `diskutil mount <configured UUID>`: no format, verifyVolume / repair, unmount / eject (`check_argv` blocks them,
tests lock each verb). ⛔ No ejection drills on the real disk. diskutil itself can hang (diskarbitrationd stuck in U state), so every call has a hard timeout and an unkillable one is not awaited.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import plistlib
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TypedDict

HERE = Path(__file__).parent
FLOW = "host-disk-guard"
CATEGORY = "host.overheat"   # machine-level DM category (urgent / dm, evidence in the health dir); a dedicated host.disk category needs evidence_paths registered by gideon-dev, a later item
Run = Callable[[list, float], tuple]          # (argv, timeout) -> (rc, stdout bytes, error note); rc = -1 on timeout
Probe = Callable[[Path], object]              # scratch.probe: returns .ok / .kind / .detail


def state_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR")
    return (Path(base) if base else Path.home() / ".local/state/gideon") / "hostdisk"


class Forbidden(ValueError):
    """Attempt to run something outside the diskutil allowlist (format / repair / eject / unmount...)."""


def check_argv(argv: list, uuid: str) -> None:
    """Allow only `diskutil info -plist <device>` and `diskutil mount <configured UUID>`; everything else is Forbidden (no format / repair / eject / unmount)."""
    ok = (len(argv) == 4 and argv[:3] == ["diskutil", "info", "-plist"] and argv[3]
          and not str(argv[3]).startswith("-")) or argv == ["diskutil", "mount", uuid]
    if not ok:
        raise Forbidden(f"disk-guard allows only diskutil info / mount <configured UUID>, refused: {argv[:3]}")


HUNG_PID = "diskutil-hung.pid"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _is_diskutil(pid: int) -> bool:
    """The pid is alive and really is diskutil (the pid may be reused after the old diskutil exits)."""
    try:
        r = subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return True                                  # cannot tell = still alive: better not stack a new one this tick
    return "diskutil" in r.stdout


def real_run(argv: list, timeout: float, record: bool = True) -> tuple:
    """Run a subprocess with a hard timeout; on timeout kill but do not wait (one stuck in uninterruptible I/O cannot be killed, never trap the guard in it).
    Record the pid of an unkillable diskutil; while it lives, do not stack another (a lasting fault would pile up one stuck process per 2 minutes)."""
    pidf = state_dir() / HUNG_PID
    try:
        old = int(pidf.read_text().strip())
    except (OSError, ValueError):
        old = 0
    if old and _alive(old) and _is_diskutil(old):
        return -1, b"", f"the diskutil that hung last time (pid {old}) has not exited, not starting another"
    if old and record:
        pidf.unlink(missing_ok=True)
    try:
        p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                             start_new_session=True)
    except OSError as e:
        return 127, b"", f"cannot start: {e}"
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            p.kill()
            p.communicate(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if record and p.poll() is None:            # unkillable (uninterruptible I/O): record the pid so the next tick starts no new one
            try:
                pidf.parent.mkdir(parents=True, exist_ok=True)
                pidf.write_text(str(p.pid))
            except OSError:
                pass
        return -1, b"", f"did not return in {timeout:.0f}s"
    return p.returncode, out or b"", (err or b"").decode("utf-8", "replace").strip()[:200]


# ---------- parsing and judging (pure functions); detail / push strings reach the owner (Chinese by design) ----------

def parse_info(rc: int, out: bytes, err: str = "") -> dict:
    """`diskutil info -plist` → {state: found|absent|unknown, mount_point, uuid, writable, name, why}。"""
    if rc == -1 or rc == 127:
        return {"state": "unknown", "why": err or "diskutil 超时 / 起不来"}
    try:
        d = plistlib.loads(out)
    except Exception as e:  # plistlib raises all sorts of things on bad input
        return {"state": "unknown", "why": f"diskutil 输出解析不了:{type(e).__name__}"}
    if not isinstance(d, dict):
        return {"state": "unknown", "why": "diskutil 输出不是字典"}
    if d.get("Error") or rc != 0:
        msg = str(d.get("ErrorMessage") or err or f"rc={rc}")
        return {"state": "absent" if "Could not find disk" in msg else "unknown", "why": msg[:160]}
    w = d.get("WritableVolume", d.get("Writable"))
    return {"state": "found", "mount_point": str(d.get("MountPoint") or "").rstrip("/") or "",
            "uuid": str(d.get("VolumeUUID") or "").upper(), "writable": True if w is None else bool(w),
            "name": str(d.get("VolumeName") or ""), "why": ""}


def classify(by_uuid: dict, mp: str, mp_occupied: bool, occupant: dict | None = None) -> tuple[str, str]:
    """Disk identification → (kind, note). kind: mounted / unmounted / readonly / elsewhere / wrong_disk / absent / unknown.
    wrong_disk = our disk is not mounted and another volume sits on the mount point; elsewhere = our disk is mounted at another path (mount point taken → macOS mounts it as "Models 1")."""
    if by_uuid["state"] == "unknown":
        return "unknown", by_uuid["why"]
    if by_uuid["state"] == "absent":
        return "absent", "系统里没有这块盘(没插 / 没上电 / 线松了)"
    at = by_uuid["mount_point"]
    if at:
        if at != mp.rstrip("/"):
            return "elsewhere", f"盘挂在 {at},不是 {mp}"
        if not by_uuid["writable"]:
            return "readonly", f"{mp} 挂成了只读"
        return "mounted", ""
    if mp_occupied:
        who = (occupant or {}).get("name") or (occupant or {}).get("uuid") or "?"
        return "wrong_disk", f"{mp} 上挂着别的卷({who}),我们的盘没挂"
    return "unmounted", f"{mp} 没挂"


def clock(ts: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def alert_text(kind: str, detail: str, fails: int, mp: str, uuid: str, since: float = 0) -> tuple[str, str]:
    todo = {
        "mount_failed": "已自动 `diskutil mount` 但没挂上。看盘的线 / 电源 / 雷电口;到 friday 上 `diskutil info %s` 看卷状态。" % uuid,
        "absent": "系统里认不到这块盘:检查雷电线、电源、盘有没有被拔。",
        "elsewhere": f"盘被挂到了别的路径(多半 {mp} 被别的东西占着)。到 friday 上看 `mount | grep Volumes`;我不会自己卸载。",
        "wrong_disk": f"{mp} 上挂着别的卷,我们的盘没挂上。到 friday 上看 `mount | grep Volumes`;我不会自己卸载别的卷。",
        "readonly": "盘挂成只读了:可能文件系统有问题。我不会自己修复 / 格式化;到 friday 上 `diskutil info` 看,必要时用磁盘工具急救。",
        "hung": "读写盘卡住了:多半是系统「可移除宗卷」权限没给运行本守护的 python,或 diskarbitrationd 卡住(这种多半要重启 friday)。",
        "denied": "系统拒绝访问这块盘:给运行本守护的 python 开「完全磁盘访问 / 可移除宗卷」(系统设置 → 隐私与安全性)。",
        "unwritable": "盘挂着但写不进去(空间 / 只读 / 文件系统错)。到 friday 上 `df -h /Volumes/Models` 与 `diskutil info` 看。",
        "readback": "盘挂着,写进去的内容读回不一致:文件系统可能有问题,别往上写重要东西,先到 friday 上查。",
        "unknown": "diskutil 判不了(没返回 / 输出读不懂):diskarbitrationd 可能卡住,多半要重启 friday。",
    }.get(kind, "到 friday 上看盘状态。")
    body = (f"friday 外接盘 {mp}(卷 UUID {uuid})自 {clock(since)} 起连续 {fails} 次检查不正常:{kind} — {detail}。\n"
            f"影响:本地模型(omlx / strata)和派活测试临时文件都在这块盘上;派活已自动停派(盘好了自己续)。\n"
            f"要你做:{todo}\n⛔ 守护只会挂载,不会格式化 / 修复 / 弹出。")
    return "friday 外接盘不可用(自动重挂没成功)", body


def recovered_text(mp: str, kind: str, mounted_by_me: bool, since: float, now: float) -> tuple[str, str]:
    how = "守护已自动挂回并读写读回通过" if mounted_by_me else "盘已恢复读写(读回通过)"
    return "friday 外接盘恢复了", f"{mp} {how}({clock(now)};之前自 {clock(since)} 起 {kind});派活自动续派。"


@dataclass(frozen=True)
class Res:
    """Result of a timed-out / failed probe, fields matching scratch.Status (ok / kind / detail)."""
    ok: bool
    kind: str
    detail: str = ""


_HUNG = object()


def call_with_timeout(fn: Callable, timeout: float, *args):
    """Call fn in a daemon thread, return _HUNG on timeout. In-process stat / listdir also hang on a stalled volume (metadata queries have no timeout);
    never let the guard get stuck and fail to alert; the stuck thread is left and dies with the tick."""
    box: list = []

    def run() -> None:
        try:
            box.append(fn(*args))
        except Exception as e:
            box.append(e)
    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(timeout)
    if not box:
        return _HUNG
    if isinstance(box[0], Exception):
        raise box[0]
    return box[0]


@contextlib.contextmanager
def tick_lock(d: Path):
    """One lock per tick (flock, non-blocking): when a manual run overlaps launchd the later one skips, never two read-modify-writes of one state. Released when the process dies."""
    d.mkdir(parents=True, exist_ok=True)
    f = open(d / "tick.lock", "w")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    finally:
        f.close()


class GuardState(TypedDict, total=False):
    st: dict            # cross-tick state on disk: fails / kind / since / alerted / pending
    obs: dict           # first identification: {kind, detail, by_uuid}
    mount: dict         # result of the mount step: {tried, rc, out}
    final: dict         # conclusion after read-back: {kind, detail} (kind=ok is good)
    result: dict


class DiskGuard:
    """Load state → identify → (not mounted: diskutil mount once) → read back → account → (alert / recovery notice). No checkpointer: a tick takes seconds,
    the only cross-tick state is state.json (a pending notice is persisted before pushing; a re-push with the same request_id is deduped by the executor)."""

    def __init__(self, *, cfg: dict, run: Run, probe: Probe, push: Callable, d: Path, now: float,
                 root: Path, mp: Path, mounted: Callable[[Path], bool], dry_run: bool = False, out=print):
        self.cfg, self.run, self.probe, self.push, self.d, self.now = cfg, run, probe, push, d, now
        self.root, self.mp, self.mounted, self.dry, self.out = root, mp, mounted, dry_run, out
        self.uuid = cfg["volume_uuid"].upper()

    # ---- diskutil (the only exit, allowlisted) ----
    def _dk(self, argv: list, timeout: float) -> tuple:
        check_argv(argv, self.uuid)
        return self.run(argv, timeout)

    def _info(self, dev: str) -> dict:
        rc, out, err = self._dk(["diskutil", "info", "-plist", dev], self.cfg["info_timeout_s"])
        return parse_info(rc, out, err)

    def _observe(self) -> dict:
        by_uuid = self._info(self.uuid)
        occupied, occupant = False, None
        if by_uuid["state"] == "found" and not by_uuid["mount_point"]:
            m = call_with_timeout(self.mounted, self.cfg["info_timeout_s"], self.mp)
            if m is _HUNG:
                return {"kind": "unknown", "detail": f"stat {self.mp} did not return in {self.cfg['info_timeout_s']:.0f}s (volume stuck)"}
            if m:
                occupied, occupant = True, self._info(str(self.mp))
        kind, detail = classify(by_uuid, str(self.mp), occupied, occupant)
        return {"kind": kind, "detail": detail}

    def _retry_allowed(self, fails: int) -> bool:
        n = max(1, int(self.cfg["retry_burst"]))
        return fails < n or fails % n == 0           # try every tick for the first n; then every n ticks (a disk really gone: do not poke diskarbitrationd every 2 minutes)

    # ---- nodes ----
    def load(self, s: GuardState) -> GuardState:
        return {"st": load_state(self.d)}

    def observe(self, s: GuardState) -> GuardState:
        return {"obs": self._observe()}

    def mount(self, s: GuardState) -> GuardState:
        """The only write node: `diskutil mount <UUID>` once; no retry (next tick). Read-back is in verify."""
        if self.dry:
            return {"mount": {"tried": False, "why": "dry-run"}}
        rc, out, err = self._dk(["diskutil", "mount", self.uuid], self.cfg["mount_timeout_s"])
        msg = (out.decode("utf-8", "replace").strip() or err)[:200]
        self.out(f"diskutil mount rc={rc} {msg}")
        return {"mount": {"tried": True, "rc": rc, "out": msg}}

    def verify(self, s: GuardState) -> GuardState:
        """Identify again + the same scratch.probe read/write read-back as the dispatch gate; conclusion in final.kind."""
        obs = self._observe()
        m = s.get("mount") or {}
        if obs["kind"] == "unmounted":
            why = f"diskutil mount rc={m['rc']}:{m['out']}" if m.get("tried") else f"{obs['detail']}(没试挂:{m.get('why') or '?'})"
            return {"final": {"kind": "mount_failed", "detail": why}}
        if obs["kind"] != "mounted":
            return {"final": obs}
        wait = self.cfg["probe_timeout_s"] + self.cfg["probe_grace_s"]       # the probe subprocess has its own hard timeout; this covers the in-process stat before it
        st = call_with_timeout(self.probe, wait, self.root)
        if st is _HUNG:
            st = Res(False, "hung", f"read/write check of {self.root} did not return in {wait:.0f}s")
        if getattr(st, "ok", False):
            return {"final": {"kind": "ok", "detail": ""}}
        return {"final": {"kind": str(st.kind), "detail": str(getattr(st, "detail", ""))[:200]}}

    def _recover_note(self, st: dict, pend: dict | None, tried_ok: bool) -> dict | None:
        """Recovery notice: prepared only if the alert was confirmed delivered (alerted) or pushed with unknown result (pending.tried: process died mid-push, may have arrived);
        an already prepared one is kept (never rebuilt each tick: a changed body / request_id could DM twice)."""
        if pend and pend.get("recovered"):
            return pend
        since = st.get("alerted_since") or (pend or {}).get("since") or self.now
        kind0 = st.get("alerted") or (pend or {}).get("kind")
        if not (st.get("alerted") or (pend and pend.get("tried"))) or not kind0:
            return None
        title, body = recovered_text(str(self.mp), kind0, tried_ok, since, self.now)
        return {"title": title, "body": body, "base_rid": f"hostdisk-recovered-{int(since)}", "attempt": 0,
                "recovered": True, "since": since, "tried": False}

    def settle(self, s: GuardState) -> GuardState:
        """Accounting: good → reset the count (prepare a recovery notice if alerted before); bad → count, prepare an alert after alert_after consecutive ticks if this fault has not alerted.
        pending is persisted first (claim), notify pushes."""
        st = dict(s["st"])
        final = s.get("final") or self._blocked_final(s["obs"], int(st.get("fails", 0)))
        kind, detail = final["kind"], final.get("detail", "")
        tried_ok = bool((s.get("mount") or {}).get("tried")) and kind == "ok"
        pend = st.get("pending")
        if kind == "ok":
            st["pending"] = self._recover_note(st, pend, tried_ok)
            st.update(fails=0, kind="ok", since=0, last_ok=self.now)
            action = "remounted" if tried_ok else "ok"
        else:
            if st.get("kind", "ok") == "ok":                 # good → bad: a new outage, the previous alert / unsent recovery notice is closed
                st.update(alerted="", alerted_since=0, alerted_kinds=[], since=self.now)
                pend = st["pending"] = None if (pend and pend.get("recovered")) else pend
            elif st.get("kind") != kind:
                st["since"] = self.now
            st["kind"] = kind
            st["fails"] = int(st.get("fails", 0)) + 1
            if pend and (pend.get("recovered") or (pend.get("kind") != kind and not pend.get("tried"))):
                st["pending"] = pend = None      # dropped again: the old "recovered" is void; an unsent alert of the old kind is replaced by the current one
            if st["fails"] >= self.cfg["alert_after"] and kind not in st.get("alerted_kinds", []) and not pend:
                title, body = alert_text(kind, detail, st["fails"], str(self.mp), self.uuid, st["since"])
                st["pending"] = {"title": title, "body": body, "base_rid": f"hostdisk-{kind}-{int(st['since'])}",
                                 "attempt": 0, "kind": kind, "since": st["since"], "tried": False}
            action = "failing"
        if not self.dry:
            save_state(self.d, st)
        self.out(f"disk state {kind} {detail}".strip())
        return {"st": st, "result": {"action": action, "kind": kind, "detail": detail[:160], "fails": st["fails"]}}

    def notify(self, s: GuardState) -> GuardState:
        """The only push node. Persist tried first (claim → pushing), then push to the owner; pending is cleared only on success (including unknown).
        Failure (the executor recorded this request_id as failed, the same id only returns the old receipt) → attempt+1, new id next tick;
        an exception = unknown outcome: keep the id (it may have arrived; a new id would defeat dedup), re-push next tick, tried stays (a "recovered" still follows)."""
        st, pend = dict(s["st"]), dict(s["st"]["pending"])
        if self.dry:
            self.out(f"[dry-run] would push: {pend['title']}")
            return {"result": {**s["result"], "notice": "dry-run"}}
        pend["tried"] = True
        st["pending"] = pend
        save_state(self.d, st)
        ambiguous = False
        try:
            status = self.push(pend["title"], pend["body"], f"{pend['base_rid']}-{pend['attempt']}")
        except Exception as e:  # a failed push must not take down the guard; pending stays for the next tick
            status, ambiguous = f"error:{type(e).__name__}", True
        if status in ("succeeded", "unknown"):
            rec = bool(pend.get("recovered"))
            if rec:
                st.update(alerted="", alerted_since=0, alerted_kinds=[])
            else:                                            # one alert per fault kind per outage (flapping between two does not spam)
                st.update(alerted=pend["kind"], alerted_since=st.get("alerted_since") or pend["since"],
                          alerted_kinds=[*st.get("alerted_kinds", []), pend["kind"]])
            st["pending"] = None
            save_state(self.d, st)
            return {"st": st, "result": {**s["result"], "notice": "recovered" if rec else "alerted"}}
        pend.update(attempt=pend["attempt"] + (0 if ambiguous else 1), tried=ambiguous)
        save_state(self.d, st)
        return {"st": st, "result": {**s["result"], "notice": f"push_failed:{status}"}}

    def _blocked_final(self, obs: dict, fails: int) -> dict:
        """Never reached a read-back conclusion: a fault found at identification stands; not mounted but backed off this tick → mount_failed (same kind, no extra alert for backing off)."""
        if obs["kind"] == "unmounted":
            return {"kind": "mount_failed", "detail": f"{obs['detail']}(已连续 {fails} 拍没挂上,本拍退避不试)"}
        return {"kind": obs["kind"], "detail": obs["detail"]}

    # ---- routes ----
    def after_observe(self, s: GuardState) -> str:
        k = s["obs"]["kind"]
        if k == "mounted":
            return "present"
        if k == "unmounted" and self._retry_allowed(int(s["st"].get("fails", 0))):
            return "remount"
        return "blocked"

    def after_settle(self, s: GuardState) -> str:
        return "send" if s["st"].get("pending") else "quiet"

    def build(self):
        FG = _fg()
        nodes = {"load": self.load, "observe": self.observe, "mount": self.mount, "verify": self.verify,
                 "settle": self.settle, "notify": self.notify}
        return FG.build(GuardState, nodes, entry="load", name=FLOW,
                        edges=[("load", "observe"), ("mount", "verify"), ("verify", "settle"), ("notify", FG.END)],
                        branches={
                            "observe": (self.after_observe, {"present": "verify", "remount": "mount", "blocked": "settle"}),
                            "settle": (self.after_settle, {"send": "notify", "quiet": FG.END}),
                        })


# ---------- state file ----------

def load_state(d: Path) -> dict:
    try:
        v = json.loads((d / "state.json").read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(d: Path, st: dict) -> None:
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f"state.json.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, d / "state.json")


def _fg():
    src = str(HERE.parent.parent / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from gideon.adapters import flowgraph
    return flowgraph


def run_once(**kw) -> dict:
    g = DiskGuard(**kw)
    if g.dry:
        return g.build().invoke({})["result"]
    with tick_lock(g.d) as got:
        if not got:
            return {"action": "busy", "kind": "busy", "detail": "the previous tick (or a manual run) is still going, skip this tick"}
        return g.build().invoke({})["result"]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="only identify + read/write read-back; no mount, push or state write")
    a = ap.parse_args(argv)
    cfg = json.loads((HERE / "config.json").read_text())
    _fg()
    from gideon import hostid
    from gideon.dev import scratch as SC
    from gideon.dev.svchealth import executor_push
    try:
        me = hostid.host_id()
    except hostid.HostUnknown as e:
        print(f"cannot identify this host: {e}", file=sys.stderr)
        return 2
    if me != cfg["host"]:
        print(f"skipped: this is {me}, the guard only manages {cfg['host']}'s external disk")
        return 0
    try:
        root = SC.configured_root(cfg["host"])
    except SC.ScratchConfigError as e:
        print(f"cannot read the machine registry: {e}", file=sys.stderr)
        return 2
    mp = SC.mount_point(root) if root else None
    if mp is None:
        print("friday has no scratch_root under /Volumes/<name> in machines.toml, the guard has no disk to manage", file=sys.stderr)
        return 2
    import functools
    res = run_once(cfg=cfg, run=functools.partial(real_run, record=not a.dry_run), d=state_dir(), now=time.time(), root=root, mp=mp, mounted=SC.mounted,
                   probe=functools.partial(SC.probe, timeout=cfg["probe_timeout_s"]), dry_run=a.dry_run,
                   push=functools.partial(_push, executor_push))
    print(json.dumps(res, ensure_ascii=False, default=str)[:400])
    return 0                    # a bad disk is "handled and alerted", not a guard failure: a non-zero exit would be reported again by the service check


def _push(executor_push, title: str, body: str, rid: str) -> str:
    return executor_push(title, body, rid, category=CATEGORY)


if __name__ == "__main__":
    sys.exit(main())
