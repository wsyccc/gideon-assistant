#!/usr/bin/env python3
"""When the check-in phone is unreachable: rule out the observer first, then ask the router, and only then conclude.

Motivating case: right after a manual server reboot, adb connect reported "No route to host" (empty ARP table on a
freshly booted server, the dozing phone not answering ARP) and recovered on its own ~45 minutes later; the phone was
on Wi-Fi and charging the whole time. The old logic alerted "phone off the network: dead / off / off Wi-Fi" on the
first DOWN, and a model rewrite even turned it into "confirmed: phone disconnected".

All rules are in code (usb_watch.sh calls `down` every 5 minutes, `up` on recovery):
- server up for less than SERVER_SETTLE_SEC -> no alert (the observer just started); downtime is counted from
  boot + 30 minutes;
- read the router's device table live (the network audit's read-only ssh, `devices.NAMES_CMD`, whole command
  allowlisted on the router):
  - phone still in the router ARP table -> "probably still on Wi-Fi, this side can't connect, retrying"; alert only
    after HOLD_SEC;
  - not on the router either -> only then "may be out of battery / off / off Wi-Fi", alert immediately
    (⛔ never claim certainty);
  - router unreadable -> "cause uncertain", alert after HOLD_SEC;
- a check-in window opening within 30 minutes -> stop waiting (except right after server boot);
- the body is written directly as conclusion / what happened / what you need to do / details so it passes the
  plain-language gate without model rewriting (rewrites once invented certainty);
- times are always local (zoneinfo America/Vancouver), written as 「本地时间」 (local time) without a zone abbreviation.
Alert titles / bodies / CAUSE_TEXT are read by the family and are Chinese by design.

Output (read by bash): line 1 `push <cause>` / `hold <cause>`, line 2 the title, the rest the body.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

VAN = ZoneInfo("America/Vancouver")
SERVER_SETTLE_SEC = 30 * 60      # server up for less than this: unreachability is the observer's problem, no alert
HOLD_SEC = 30 * 60               # router sees the phone / router unreadable: alert only after this long
SERVICES = Path(__file__).resolve().parents[3]          # repo services/
NETSEC_CONFIG = "~/services/home-network-monitor/config.json"
PHONE_NAME = os.environ.get("USB_WATCH_PHONE_NAME", "MI 6")   # name given to the check-in phone in the router UI

CAUSE_TEXT = {   # on recovery add "it was X"; only facts read at the time
    "router_present": "路由器设备表里当时还有手机,多半是服务器这边暂时连不上它(手机省电休眠时偶尔不回应)",
    "router_moved": "手机当时换了地址,服务器连的是旧地址",
    "router_absent": "路由器设备表里当时也没有手机,具体原因没法确定(可能掉了 Wi-Fi,也可能是手机休眠没回应)",
    "router_unknown": "当时路由器设备表没读到,具体原因没查到",
    "server_reboot": "服务器刚重启过,刚开机那阵连不上手机",
    "usb": "USB 连接掉了",
}


def van_time(epoch: int) -> str:
    return dt.datetime.fromtimestamp(epoch, VAN).strftime("%m-%d %H:%M")


def router_sees(ip: str, *, run=None, cfg_path: str | None = None) -> dict:
    """Read the router device table live -> {"state": present|absent|unknown|moved, "name", "status"}; ⛔ never raises.
    present = the router ARP table has a complete entry for this IP and that MAC is named PHONE_NAME in the router;
    IP taken by another device / unnamed MAC -> unknown (⛔ not treated as online); a live DHCP lease alone does not
    count. ⚠ ARP entries can outlive a device going offline, so present only supports "probably still there".
    USB_WATCH_ROUTER=present|absent|unknown overrides (tests / manual, no network)."""
    forced = os.environ.get("USB_WATCH_ROUTER", "").strip()
    if forced:
        return {"state": forced, "name": "MI 6" if forced == "present" else "", "status": "forced"}
    try:
        if str(SERVICES / "home_network_monitor") not in sys.path:
            sys.path.insert(0, str(SERVICES / "home_network_monitor"))
        import devices  # same parser / same read-only command as the network audit
        cfg = json.loads(Path(os.path.expanduser(cfg_path or os.environ.get("USB_WATCH_NETSEC_CONFIG")
                                                  or NETSEC_CONFIG)).read_text())
        argv = devices._argv(cfg)
        if not argv:
            return {"state": "unknown", "name": "", "status": "router device table not configured"}
        if run is None:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=15)
            rc, out = p.returncode, p.stdout
        else:
            rc, out, _err = run(argv, timeout=15)
        if rc or "==A" not in (out or ""):
            return {"state": "unknown", "name": "", "status": f"router not readable (rc={rc})"}
        arp = devices.parse_arp(out.split("==A", 1)[1].strip("\n"))
        if not arp:
            return {"state": "unknown", "name": "", "status": "router ARP table is empty"}
        if ip in arp:
            # look up the name by the MAC currently in ARP (⛔ not the lease MAC: after an IP moves the lease still names the old device)
            name = devices.parse_clientlist(out.split("==L", 1)[0]).get(arp[ip], "")
            if name != PHONE_NAME:
                return {"state": "unknown", "name": "", "status": f"this address is not {PHONE_NAME!r} on the router ({name or 'unnamed'})"}
            return {"state": "present", "name": name, "status": "ok"}
        # configured IP not in ARP, but the phone's named MAC is on another IP -> the phone changed address (⛔ not "absent")
        names = devices.parse_clientlist(out.split("==L", 1)[0])
        for other_ip, mac in arp.items():
            if names.get(mac) == PHONE_NAME:
                return {"state": "moved", "name": PHONE_NAME, "ip": other_ip, "status": "ok"}
        return {"state": "absent", "name": "", "status": "ok"}
    except Exception as e:  # any router read failure is unknown; ⛔ never crash the monitor
        return {"state": "unknown", "name": "", "status": f"router not readable ({type(e).__name__})"}


def decide(*, now: int, since: int, uptime: int | None, router: dict, tech: str,
           window: str = "", kind: str = "first") -> tuple[str, str, str, str]:
    """-> (push|hold, cause, title, body). kind=first: not alerted yet, the rules decide; remind / prewarn: already alerted, always push."""
    if kind == "first" and uptime is not None and uptime < SERVER_SETTLE_SEC:
        return ("hold", "server_reboot", "", "")
    settled = None if uptime is None else now - uptime + SERVER_SETTLE_SEC
    eff_since = max(since, settled) if settled is not None else since
    mins = max(0, (now - since) // 60)
    st = router.get("state", "unknown")
    name = router.get("name") or "打卡手机"
    detail = f"细节:{(window + ' 即将开窗;') if window else ''}{tech};本地时间 {van_time(now)}"
    if st == "absent":
        cause = "router_absent"
        title = "⚠️ 打卡手机连不上,路由器上也看不到它"
        body = ("结论:打卡手机连不上了,路由器上也看不到它,可能没电、关机或掉了 Wi-Fi。\n"
                "发生了什么:服务器重试了几次都连不上手机,路由器的在线设备表里这会儿也没有它。\n"
                "要你做什么:方便时看一眼手机有没有电、Wi-Fi 是否连着。\n" + detail)
    elif st == "moved":
        cause = "router_moved"
        title = "⚠️ 打卡手机换了地址,服务器还在连旧地址"
        body = (f"结论:路由器上看得到手机,但它的地址换成了 {router.get('ip', '?')},服务器还在连旧地址,所以连不上。\n"
                "发生了什么:手机多半还在 Wi-Fi 上,是路由器给它分了新地址;打卡要连新地址才行。\n"
                "要你做什么:不用你做;需要把打卡手机登记的地址改成新的(在路由器给手机固定地址最省事)。\n" + detail)
    elif st == "present":
        cause = "router_present"
        title = f"⚠️ 打卡手机连不上 {mins} 分钟(路由器上还看得到它)"
        body = (f"结论:路由器上还看得到手机,多半还在 Wi-Fi 上,只是服务器这边连不上它已经 {mins} 分钟,还在重试。\n"
                f"发生了什么:路由器的设备表里还有「{name}」,不太像没电或关机;服务器这边一直连不上。\n"
                "要你做什么:先不用管;如果快到打卡时间还连不上,点亮一下手机屏幕。\n" + detail)
    else:
        cause = "router_unknown"
        title = f"⚠️ 打卡手机连不上 {mins} 分钟"
        body = (f"结论:打卡手机连不上 {mins} 分钟了,原因还不确定。\n"
                "发生了什么:服务器一直连不上手机;路由器的设备表这次没读到,判断不了手机还在不在 Wi-Fi 上。\n"
                "要你做什么:方便时看一眼手机是否有电、连着 Wi-Fi。\n" + detail)
    if kind == "first" and st not in ("absent", "moved") and not window and now - eff_since < HOLD_SEC:
        return ("hold", cause, "", "")
    if kind == "remind":
        title = f"⚠️ 打卡手机仍连不上({mins} 分钟)"
    elif kind == "prewarn" or window:
        title = "⏰ 打卡窗口 30 分钟内开启,手机仍连不上"
    return ("push", cause, title, body)


def usb_alert(*, now: int, since: int, tech: str, kind: str = "first", window: str = "") -> tuple[str, str, str, str]:
    """macOS (phone on USB) branch: the physical cause was already determined via ioreg, push directly."""
    mins = max(0, (now - since) // 60)
    title = {"remind": f"⚠️ 打卡手机仍掉线({mins} 分钟)",
             "prewarn": "⏰ 打卡窗口 30 分钟内开启,手机仍掉线"}.get(kind, "⚠️ 打卡手机 adb 掉线")
    body = (f"结论:打卡手机连不上了,{tech}。\n"
            "发生了什么:电脑这边连不上手机的调试连接,原因见结论。\n"
            "要你做什么:方便时拔插一下手机的 USB 线。\n"
            f"细节:{(window + ' 即将开窗;') if window else ''}本地时间 {van_time(now)}")
    return ("push", "usb", title, body)


def recovered(*, now: int, since: int, cause: str) -> tuple[str, str]:
    mins = max(0, (now - since) // 60)
    why = CAUSE_TEXT.get(cause) or "原因没查到"
    return ("✅ 打卡手机已恢复连接",
            f"结论:打卡手机已恢复连接,前后连不上约 {mins} 分钟。\n"
            f"发生了什么:{why}。\n"
            "要你做什么:不用你做。\n"
            f"细节:本地时间 {van_time(now)}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("down")
    d.add_argument("--now", type=int, required=True)
    d.add_argument("--since", type=int, required=True)
    d.add_argument("--uptime", default="")
    d.add_argument("--ip", default="")
    d.add_argument("--tech", default="")
    d.add_argument("--window", default="")
    d.add_argument("--kind", default="first", choices=("first", "remind", "prewarn"))
    d.add_argument("--usb", action="store_true")
    u = sub.add_parser("up")
    u.add_argument("--now", type=int, required=True)
    u.add_argument("--since", type=int, required=True)
    u.add_argument("--cause", default="")
    a = ap.parse_args(argv)
    if a.cmd == "up":
        title, body = recovered(now=a.now, since=a.since, cause=a.cause)
        print(f"push {a.cause or '-'}\n{title}\n{body}")
        return 0
    if a.usb:
        res = usb_alert(now=a.now, since=a.since, tech=a.tech, kind=a.kind, window=a.window)
    else:
        uptime = int(float(a.uptime)) if a.uptime.strip() else None
        if a.kind == "first" and uptime is not None and uptime < SERVER_SETTLE_SEC:
            router = {"state": "unknown"}          # observer just started: no ssh, no alert
        else:
            ip = a.ip.split(":")[0]
            router = router_sees(ip) if ip else {"state": "unknown", "name": "", "status": "no phone address"}
        res = decide(now=a.now, since=a.since, uptime=uptime, router=router, tech=a.tech, window=a.window, kind=a.kind)
    action, cause, title, body = res
    print(f"{action} {cause}\n{title}\n{body}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
