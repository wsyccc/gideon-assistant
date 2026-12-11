"""Command-line entry point:
  python3 -m autocheckin run <app> <phase1|phase2>   run a flow
  python3 -m autocheckin after-phase1 <app>          verify success and schedule phase 2
  python3 -m autocheckin gate                        poll every app's schedule and fire alex_phase2 when due

Notification titles / bodies passed to notify.push below are read by the owner and stay Chinese by design.
"""
import argparse
import datetime as dt
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import state
from .adb import BASE
from .flow import FlowError, Runner

AGENT_MD = Path(os.environ.get("AUTOCHECKIN_AGENT_MD") or (BASE / "AGENT.md"))


def cmd_run(args) -> int:
    try:
        Runner(args.app).run_phase(args.phase)
        return 0
    except FlowError as e:
        print(f"FLOW_ERROR({e.code}): {e}", flush=True)
        return e.code


def cmd_preflight(args) -> int:
    """Cheap device preflight before starting alex (in the wrapper, so no model run is wasted on a missing device):
    device connected -> 0 (start alex as usual); no device -> Bark alert and return 1 (wrapper skips this run)."""
    from .adb import Adb
    adb = Adb()
    if adb.ensure_device():
        ok, why = adb.can_unlock()
        if not ok:
            from . import notify
            name = APP_CN.get(args.app, args.app)
            r = notify.push(f"{name}打卡跳过 ⚠️ 无法解锁", f"{args.phase}: {why},未启动 alex。",
                            "checkin.failed")
            print(f"preflight({args.app}/{args.phase}): cannot unlock ({why}), notified {r}")
            return 1
        print("preflight: device ready, starting alex")
        return 0
    from . import notify
    name = APP_CN.get(args.app, args.app)
    r = notify.push(
        f"{name}打卡跳过 ⚠️ 无设备",
        f"{args.phase} 触发时 adb 找不到已连接设备(USB 未插 / 未授权 / 掉线),未启动 alex,本次跳过。"
        f"接好手机后可手动重跑: python3 -m autocheckin run {args.app} {args.phase}",
        "checkin.failed")
    print(f"preflight({args.app}/{args.phase}): no device, notified {r}")
    return 1


def cmd_wifi_setup(args) -> int:
    """Enable adb-over-wifi (tcpip) while USB is connected + record the phone IP -> ensure_device falls back to
    Wi-Fi when USB drops. Rerun if the phone IP changes; a DHCP reservation on the router is recommended."""
    from .adb import Adb, WIFI_FILE, SLEEP
    adb = Adb()
    if not adb.ok():
        print("⚠️ connect the phone as a single USB device before wifi-setup (currently 0 or several devices)")
        return 1
    tgt = adb.enable_wifi(args.port)
    if not tgt:
        print("⚠️ cannot read the phone wlan0 IP -- check the phone is on Wi-Fi and wireless debugging is enabled in developer options")
        return 1
    WIFI_FILE.parent.mkdir(parents=True, exist_ok=True)
    WIFI_FILE.write_text(tgt)
    # verify Wi-Fi really connects, then disconnect to return to single USB (ensure_device reconnects on USB loss)
    _, out = adb._run("connect", tgt)
    SLEEP(1)
    ok_wifi = "connected" in out or "already" in out
    adb._run("disconnect", tgt)
    mark = "✅ Wi-Fi connection verified" if ok_wifi else "⚠️ recorded, but Wi-Fi verification failed (connect output: %s)" % out.strip()
    print(f"{mark}; recorded adb-over-wifi fallback target: {tgt} -> {WIFI_FILE}")
    print("   USB drops now fall back to Wi-Fi; rerun this command if the phone IP changes.")
    return 0 if ok_wifi else 1


def _write_agent_dryrun(app: str, probes_by_phase: dict) -> None:
    """Write the button coordinates found by dry-run back into the <!-- DRYRUN:app --> block of AGENT.md (whole block
    replaced). When coordinates break, the agent can try the last successfully located coordinates first."""
    lines = [f"### dry-run probe · {app}  (updated {dt.datetime.now():%F %T})", ""]
    for phase, probes in probes_by_phase.items():
        lines.append(f"**{phase}**")
        if not probes:
            lines.append("- (no probe results)")
        for p in probes:
            pos = p.get("pos")
            posf = f"[{pos[0]}, {pos[1]}]" if pos else "❌ not located"
            flag = " <- commit point (not tapped)" if p.get("commit") else ""
            lines.append(f"- {p['name']} (text '{p.get('text', '')}') -> {posf}{flag}")
        lines.append("")
    block = "\n".join(lines).rstrip() + "\n"
    begin, end = f"<!-- DRYRUN:{app} -->", f"<!-- /DRYRUN:{app} -->"
    wrapped = f"{begin}\n{block}{end}"

    text = AGENT_MD.read_text() if AGENT_MD.exists() else "# AGENT.md\n"
    pat = re.compile(re.escape(begin) + r".*?" + re.escape(end), re.DOTALL)
    if pat.search(text):
        text = pat.sub(wrapped, text)
    else:
        text = text.rstrip() + "\n\n" + wrapped + "\n"
    AGENT_MD.write_text(text)
    print(f"wrote {app} dry-run coordinates to {AGENT_MD}")


def cmd_dry_run(args) -> int:
    """Inspect without submitting: stop at commit steps (share to Moments / upload) and record button coordinates -> AGENT.md."""
    r = Runner(args.app, adb=getattr(args, "adb", None))   # tests can inject a FakeAdb (offline)
    phases = [args.phase] if args.phase else ["phase1", "phase2"]
    probes_by_phase = {}
    for ph in phases:
        r.probes = []
        try:
            r.run_phase(ph, dry_run=True)
        except FlowError as e:
            print(f"[dry-run] {args.app} {ph} aborted ({e.code}): {e}")
        probes_by_phase[ph] = list(r.probes)
    _write_agent_dryrun(args.app, probes_by_phase)
    return 0


APP_CN = {"wukong": "悟空", "wandou": "豌豆思维"}   # app display names used in Chinese notifications
#: Max number of this-run screenshots attached to a failure notice
RUN_SHOT_MAX = 6


def run_shots(app: str, since, shots_dir=None, now=None) -> list:
    """Screenshots taken by this app's current run (newest first, at most RUN_SHOT_MAX) -> attached to the failure
    notice as evidence. "This run" = after `since`, recorded once the alex script holds the device lock (held until the
    notice is sent, so no other run touches the phone) + this app's file prefix.
    ⛔ Never another app's images; ⛔ no start time -> attach none (guessing a time window would pick up the
    previous run of the same app)."""
    from .adb import SHOTS
    try:
        start = float(since)
    except (TypeError, ValueError):
        return []
    d = Path(shots_dir or SHOTS)
    t = time.time() if now is None else now
    out = []
    try:
        for p in d.glob(f"{app}_*.png"):
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            if p.is_file() and not p.is_symlink() and start <= mt <= t + 60:
                out.append((mt, p))
    except OSError:
        return []
    return [p for _, p in sorted(out, reverse=True)[:RUN_SHOT_MAX]]


def cmd_notify(args) -> int:
    """Send the check-in result notice: result=ok success / fail failure (still failing after alex stepped in)."""
    from . import notify
    name = APP_CN.get(args.app, args.app)
    if args.result == "ok":
        r = notify.push(f"{name}打卡完成 ✅",
                        args.msg or "朋友圈已发 + 截图已上传,本周打卡闭环",
                        "checkin.ok")
    else:
        shots = run_shots(args.app, getattr(args, "since", None))
        r = notify.push(f"{name}打卡失败 ⚠️",
                        args.msg or f"{args.phase} 未完成,claude_alex 介入后仍未搞定,需人工看看",
                        "checkin.failed", **({"files": shots} if shots else {}))
    print(f"notify({args.app}/{args.phase}/{args.result}): {r}")
    return 0 if r.get("code") == 200 else 1


def cmd_phase1_delay(args) -> int:
    """Print the random phase-1 pre-delay in seconds (wrapper: sleep $(... phase1-delay <app>))."""
    print(state.phase1_delay(state.load_config(args.app)))
    return 0


def cmd_after_phase1(args) -> int:
    ts = state.share_epoch(args.app)
    if ts is None or time.time() - ts > args.max_age:
        print(f"{args.app} phase1 not confirmed (last_share missing or too old), not scheduling")
        return 1
    due = state.schedule_phase2(args.app)
    print(f"{args.app} phase2 scheduled: {dt.datetime.fromtimestamp(due):%F %T}")
    return 0


def _device_ready(args) -> bool:
    """Confirm the phone is online before gate claims a schedule (tests inject args.device_ready)."""
    probe = getattr(args, "device_ready", None)
    if probe is not None:
        return bool(probe())
    from .adb import Adb
    return Adb().ensure_device()


def cmd_gate(args) -> int:
    """For due apps: lock -> **confirm the phone is online first** -> consume the schedule -> run alex_phase2.
    cron runs it every 10 minutes.

    Previously due was renamed to consumed before phase 2 ran, so an offline phone made preflight skip and the
    week's upload was lost. Now offline -> the schedule is kept for the next tick; it is consumed only when the
    phone is online (and once alex has started it never auto-retries -- the upload may already be submitted).
    The child exit code is written to state/<app>_phase2_last_rc instead of being swallowed."""
    now = int(time.time())
    for app in state.list_apps():
        due_p = state.due_path(app)
        if not due_p.exists():
            continue
        try:
            due = int(due_p.read_text().strip())
        except ValueError:
            due_p.unlink()
            continue
        if now < due:
            continue
        lock = state.STATE / f"{app}_phase2.lock"
        try:
            lock.mkdir()
        except FileExistsError:
            continue
        try:
            if not _device_ready(args):
                print(f"{app} phase2 due but phone offline: schedule kept, retry next tick")
                continue
            trigger = args.trigger or str(BASE / "alex" / "alex_phase2_py.sh")
            if not Path(trigger).exists():          # the trigger script must exist on this host (guards against stale paths from an old host)
                print(f"{app} phase2 due but trigger script missing: {trigger}: schedule kept")
                continue
            due_p.rename(state.STATE / f"{app}_phase2_due.consumed")
            print(f"firing {app} phase2: {trigger}")
            rc = subprocess.run(["/bin/bash", trigger, app]).returncode
            (state.STATE / f"{app}_phase2_last_rc").write_text(f"{rc} {int(time.time())}\n")
            print(f"{app} phase2 finished rc={rc}")
        finally:
            lock.rmdir()
    return 0


WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def phase1_due_now(cfg: dict, now: "dt.datetime") -> bool:
    """True within 10 minutes of the phase-1 window opening (app config phase1_start, household timezone)."""
    st = cfg.get("phase1_start")
    if not st:
        return False
    return (WEEKDAYS[now.weekday()] == st["weekday"] and now.hour == int(st["hour"])
            and now.minute < 10)


def phase1_opens_within(cfg: dict, now: "dt.datetime", minutes: int) -> bool:
    """True if the phase-1 window opens within `minutes` after now (inclusive); used for offline pre-warnings."""
    st = cfg.get("phase1_start")
    if not st:
        return False
    for d in range(0, 2):
        day = now + dt.timedelta(days=d)
        if WEEKDAYS[day.weekday()] != st["weekday"]:
            continue
        opens = day.replace(hour=int(st["hour"]), minute=0, second=0, microsecond=0)
        if dt.timedelta(0) <= opens - now <= dt.timedelta(minutes=minutes):
            return True
    return False


def cmd_next_window(args) -> int:
    """For usb_watch: rc 0 = some app's window opens within --within minutes (prints the app names); rc 1 = none."""
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(os.environ.get("AUTOCHECKIN_TZ", "America/Vancouver"))
    now = dt.datetime.fromisoformat(args.now).astimezone(tz) if args.now else dt.datetime.now(tz)
    hit = [a for a in state.list_apps() if phase1_opens_within(state.load_config(a), now, args.within)]
    if hit:
        print(" ".join(hit))
        return 0
    return 1


def cmd_phase1_tick(args) -> int:
    """Run by cron every 10 minutes: when an app's phase-1 window opens, start alex_phase1 in the background
    (once per window).

    Why not cron weekday/hour directly: the server runs in UTC while posting windows are local time; using
    zoneinfo here keeps post times stable across DST / timezone changes."""
    from zoneinfo import ZoneInfo
    now = getattr(args, "now", None) or dt.datetime.now(ZoneInfo(os.environ.get("AUTOCHECKIN_TZ", "America/Vancouver")))
    started = []
    for app in state.list_apps():
        cfg = state.load_config(app)
        if not phase1_due_now(cfg, now):
            continue
        marker = state.STATE / f"{app}_phase1_started_{now:%Y%m%d}"
        try:
            state.STATE.mkdir(parents=True, exist_ok=True)
            marker.touch(exist_ok=False)          # atomic: start only once per window
        except FileExistsError:
            continue
        trigger = args.trigger or str(BASE / "alex" / "alex_phase1_py.sh")
        print(f"{now:%F %T} window open, starting {app} phase1 in background: {trigger}")
        subprocess.Popen(["/bin/bash", trigger, app], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        started.append(app)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="autocheckin")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run")
    r.add_argument("app", choices=state.list_apps())
    r.add_argument("phase", choices=["phase1", "phase2"])
    r.set_defaults(fn=cmd_run)

    dr = sub.add_parser("dry-run")
    dr.add_argument("app", choices=state.list_apps())
    dr.add_argument("phase", nargs="?", choices=["phase1", "phase2"])
    dr.set_defaults(fn=cmd_dry_run)

    d = sub.add_parser("phase1-delay")
    d.add_argument("app", choices=state.list_apps())
    d.set_defaults(fn=cmd_phase1_delay)

    a = sub.add_parser("after-phase1")
    a.add_argument("app", choices=state.list_apps())
    a.add_argument("--max-age", type=int, default=21600)
    a.set_defaults(fn=cmd_after_phase1)

    g = sub.add_parser("gate")
    g.add_argument("--trigger", help="for tests: override the alex_phase2 trigger script")
    g.set_defaults(fn=cmd_gate)

    t = sub.add_parser("phase1-tick")
    t.add_argument("--trigger", default=None)
    t.set_defaults(fn=cmd_phase1_tick)
    pf = sub.add_parser("preflight")
    pf.add_argument("app", choices=state.list_apps())
    pf.add_argument("phase", choices=["phase1", "phase2"])
    pf.set_defaults(fn=cmd_preflight)

    wf = sub.add_parser("wifi-setup")
    wf.add_argument("--port", type=int, default=5555)
    wf.set_defaults(fn=cmd_wifi_setup)

    nw = sub.add_parser("next-window")
    nw.add_argument("--within", type=int, default=30)
    nw.add_argument("--now", default=None, help="ISO time, for tests")
    nw.set_defaults(fn=cmd_next_window)

    n = sub.add_parser("notify")
    n.add_argument("app", choices=state.list_apps())
    n.add_argument("phase", choices=["phase1", "phase2"])
    n.add_argument("result", choices=["ok", "fail"])
    n.add_argument("--msg")
    n.add_argument("--since", help="start of this run (epoch seconds, recorded when the alex script got the device lock): failure notices only attach this app's screenshots taken after it")
    n.set_defaults(fn=cmd_notify)

    args = p.parse_args(argv)
    return args.fn(args)
