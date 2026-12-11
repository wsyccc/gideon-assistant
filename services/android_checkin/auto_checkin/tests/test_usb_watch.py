"""usb_watch self-healing / alerts. Fake adb scripts, never touches a real phone.
Chinese strings asserted below are family-facing notification texts (Chinese by design)."""
import datetime as dt
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)



class _WatchHarness:
    """Run the real usb_watch.sh with fake adb / ping / ioreg; pushes go to a file; router, server uptime and clock are injected."""

    def _run(self, home, *, connect_ok, connect_msg="", now=None, remind=None, state_line=None,
             uname="Linux", no_timeout=False, ioreg_mi6=False, router="absent", uptime=999999, epoch=None):
        home = Path(home)
        (home / "state").mkdir(parents=True, exist_ok=True)
        (home / "state" / "adb_wifi.txt").write_text("10.0.1.41:5555\n")
        if state_line is not None:
            (home / "state" / "usb_watch.state").write_text(state_line)
        fake = home / "adb"
        fake.write_text(f"""#!/bin/bash
H="{home}"
case "$1" in
  connect) echo "$2" >> "$H/connects"
    if [ "{int(connect_ok)}" = 1 ]; then touch "$H/connected"; echo "connected to $2"; else echo "{connect_msg}"; fi ;;
  get-state) [ -f "$H/connected" ] && echo device || {{ echo "error: no devices/emulators found" >&2; exit 1; }} ;;
  reconnect) : ;;
  shell) echo "mWakefulness=Awake" ;;
esac
""")
        fake.chmod(0o755)
        # fake ioreg first on PATH: the macOS branch only sees it, independent of the host
        (home / "bin").mkdir(exist_ok=True)
        ioreg = home / "bin" / "ioreg"
        ioreg.write_text('#!/bin/bash\n' + ('echo \'"USB Product Name" = "MI 6"\'\n' if ioreg_mi6 else 'true\n'))
        ioreg.chmod(0o755)
        ping = home / "bin" / "ping"          # fake ping: wake retries never hit the network, only record the pinged address
        ping.write_text(f'#!/bin/bash\necho "$@" >> "{home}/pings"\nexit 1\n')
        ping.chmod(0o755)
        env = dict(os.environ, AUTOCHECKIN_HOME=str(home), ADB=str(fake), PY="/usr/bin/python3",
                   USB_WATCH_PUSH_STUB=str(home / "pushes"), USB_WATCH_NO_POWER="1",
                   USB_WATCH_RETRY_SLEEP="0", AUTOCHECKIN_STATE=str(home / "state"),
                   USB_WATCH_UNAME=uname, PATH=f"{home / 'bin'}:{os.environ['PATH']}",
                   USB_WATCH_ROUTER=router, USB_WATCH_SERVER_UPTIME=str(uptime))
        if epoch is not None:
            env["USB_WATCH_EPOCH"] = str(epoch)
        if no_timeout:
            env["USB_WATCH_NO_TIMEOUT"] = "1"
        if now:
            env["USB_WATCH_NOW"] = now
        if remind is not None:
            env["USB_WATCH_REMIND_SEC"] = str(remind)
        r = subprocess.run(["bash", str(Path(PROJ, "monitor", "usb_watch.sh"))], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        pushes = (home / "pushes").read_text(encoding="utf-8").splitlines() if (home / "pushes").exists() else []
        st = (home / "state" / "usb_watch.state").read_text(encoding="utf-8")
        return pushes, st, (home / "connects").read_text() if (home / "connects").exists() else ""


class TestUsbWatchSelfHeal(_WatchHarness, unittest.TestCase):
    """After a transport reset adb reconnect is useless and only adb connect recovers; alert wording / 6 h reminders /
    pre-window warnings. Fake adb scripts, never touches a real phone."""

    def test_connect_heals_when_reconnect_useless(self):
        # red if: adb connect is removed from the script -> stays DOWN, no UP logged
        with tempfile.TemporaryDirectory() as h:
            now = int(time.time())
            pushes, st, conns = self._run(h, connect_ok=True, state_line=f"DOWN {now - 7200} {now - 7200} -")
            self.assertIn("10.0.1.41:5555", conns)
            self.assertTrue(st.startswith("UP "), st)
            self.assertEqual(len(pushes), 1)
            self.assertTrue(pushes[0].startswith("checkin.ok|"), pushes)

    def test_down_alert_wifi_reason_not_usb(self):
        # red if: the text says "replug USB" again / gives no real cause
        with tempfile.TemporaryDirectory() as h:
            now = int(time.time())
            pushes, st, _ = self._run(h, connect_ok=False, connect_msg="failed to connect: No route to host",
                                      state_line=f"UP {now - 600} - -")
            self.assertTrue(st.startswith("DOWN "), st)
            self.assertEqual(len(pushes), 1)
            self.assertTrue(pushes[0].startswith("phone.offline|"))
            self.assertIn("No route to host", pushes[0])
            self.assertNotIn("拔插", pushes[0])

    def test_mac_branch_connects_without_gnu_timeout(self):
        # macOS has no GNU timeout: must still adb connect and self-heal; red if connect depends on timeout again -> no connects
        with tempfile.TemporaryDirectory() as h:
            now = int(time.time())
            pushes, st, conns = self._run(h, connect_ok=True, uname="Darwin", no_timeout=True,
                                          state_line=f"DOWN {now - 7200} {now - 7200} -")
            self.assertIn("10.0.1.41:5555", conns)
            self.assertTrue(st.startswith("UP "), st)
            self.assertTrue(pushes[0].startswith("checkin.ok|"), pushes)

    def test_mac_down_reason_uses_ioreg(self):
        for present, want in ((True, "adbd"), (False, "物理掉枚举")):
            with self.subTest(usb_present=present), tempfile.TemporaryDirectory() as h:
                now = int(time.time())
                pushes, st, conns = self._run(h, connect_ok=False, connect_msg="No route to host", uname="Darwin",
                                              no_timeout=True, ioreg_mi6=present, state_line=f"UP {now - 600} - -")
                self.assertIn("10.0.1.41:5555", conns)
                self.assertTrue(st.startswith("DOWN "), st)
                self.assertIn(want, pushes[0])
                self.assertNotIn("No route to host", pushes[0])

    def test_linux_branch_reason_ignores_ioreg(self):
        with tempfile.TemporaryDirectory() as h:
            now = int(time.time())
            pushes, _, _ = self._run(h, connect_ok=False, connect_msg="No route to host", uname="Linux",
                                     ioreg_mi6=True, state_line=f"UP {now - 600} - -")
            self.assertIn("No route to host", pushes[0])

    def test_remind_every_6h_only(self):
        # red if: the 6 h reminder is removed (only one alert for a long drop) or it alerts every round
        now = int(time.time())
        with tempfile.TemporaryDirectory() as h:
            quiet, _, _ = self._run(h, connect_ok=False, connect_msg="No route to host",
                                    state_line=f"DOWN {now - 7200} {now - 7200} -", now="2026-10-27T12:00:00-07:00")
            self.assertEqual(quiet, [])
        with tempfile.TemporaryDirectory() as h:
            loud, _, _ = self._run(h, connect_ok=False, connect_msg="No route to host",
                                   state_line=f"DOWN {now - 7 * 3600} {now - 7 * 3600} -", now="2026-10-27T12:00:00-07:00")
            self.assertEqual(len(loud), 1)
            self.assertIn("仍连不上", loud[0])

    def test_prewindow_warning_once(self):
        # Wukong window opens Tue 03:00 local; still down at 02:40 -> early warning, once per window; red if the warning is removed
        with tempfile.TemporaryDirectory() as h:
            now = int(time.time())
            line = f"DOWN {now - 3600} {now - 60} -"
            pushes, _, _ = self._run(h, connect_ok=False, connect_msg="No route to host",
                                     state_line=line, now="2026-10-27T02:40:00-07:00")
            self.assertEqual(len(pushes), 1, pushes)
            self.assertIn("30 分钟内开启", pushes[0])
            pushes2, _, _ = self._run(h, connect_ok=False, connect_msg="No route to host", now="2026-10-27T02:50:00-07:00")
            self.assertEqual(pushes2, pushes)
        with tempfile.TemporaryDirectory() as h2:
            far, _, _ = self._run(h2, connect_ok=False, connect_msg="x", state_line=line, now="2026-10-27T10:00:00-07:00")
            self.assertEqual(far, [])

    def test_no_bare_var_before_non_ascii(self):
        # macOS bash 3.2 treats the first byte of a CJK char after $TS as part of the variable name -> expands empty and leaves bytes \x80\x82.
        # red if: the script has $VAR directly followed by non-ASCII again (must be ${VAR})
        import re
        txt = Path(PROJ, "monitor", "usb_watch.sh").read_text(encoding="utf-8")
        bad = re.findall(r"\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7f]", txt)
        self.assertEqual(bad, [])

    def test_next_window_helper(self):
        from autocheckin import cli, state
        van = __import__("zoneinfo").ZoneInfo("America/Vancouver")
        cfg = state.load_config("wukong")
        self.assertTrue(cli.phase1_opens_within(cfg, dt.datetime(2026, 10, 27, 2, 40, tzinfo=van), 30))
        self.assertFalse(cli.phase1_opens_within(cfg, dt.datetime(2026, 10, 27, 2, 20, tzinfo=van), 30))
        self.assertFalse(cli.phase1_opens_within(cfg, dt.datetime(2026, 10, 28, 2, 40, tzinfo=van), 30))


# A real usb_watch.log excerpt (line times are local, UTC-7): the server was manually rebooted at 03:38Z while the
# phone stayed on Wi-Fi, charging, with continuous phone_uptime -> the old logic pushed a misleading alert.
REPLAY_1115 = """\
2026-11-15 20:35:02 MST  adb=UP    mWakefulness=Dozing mCharging=true mState=ACTIVE phone_uptime=676h
2026-11-15 20:50:02 MST  adb=DOWN(state='none')  WiFi_only(server 不接 USB)  手机不在网络上(No route to host)
2026-11-15 20:55:02 MST  adb=DOWN(state='none')  WiFi_only(server 不接 USB)  手机不在网络上(No route to host)
2026-11-15 21:00:03 MST  adb=DOWN(state='none')  WiFi_only(server 不接 USB)  手机不在网络上(No route to host)
2026-11-15 21:05:02 MST  adb=DOWN(state='none')  WiFi_only(server 不接 USB)  手机不在网络上(No route to host)
2026-11-15 21:10:02 MST  adb=DOWN(state='none')  WiFi_only(server 不接 USB)  手机不在网络上(No route to host)
2026-11-15 21:15:02 MST  adb=DOWN(state='none')  WiFi_only(server 不接 USB)  手机不在网络上(No route to host)
2026-11-15 21:20:02 MST  adb=DOWN(state='none')  WiFi_only(server 不接 USB)  手机不在网络上(No route to host)
2026-11-15 21:25:02 MST  adb=DOWN(state='none')  WiFi_only(server 不接 USB)  手机不在网络上(No route to host)
2026-11-15 21:30:03 MST  adb=DOWN(state='none')  WiFi_only(server 不接 USB)  手机不在网络上(No route to host)
2026-11-15 21:35:02 MST  adb=UP    mWakefulness=Dozing mCharging=true mState=ACTIVE phone_uptime=677h
"""
BOOT_1115 = int(dt.datetime(2026, 11, 16, 3, 38, tzinfo=dt.timezone.utc).timestamp())
MISLEAD = ("查清楚", "完全断开", "可能没电", "没电、关机")


def _plain_problem(body):
    sys.path.insert(0, str(Path(PROJ).parents[2] / "src"))
    from gideon import plainout
    return plainout.problem(body)


class TestDownJudgement(_WatchHarness, unittest.TestCase):
    """Rule out the observer (server just rebooted), then read the router table, only then conclude; local times; bodies pass the plain-language gate without model rewriting."""

    def _body(self, push):
        return push.split("|", 2)[2].replace("\\n", "\n")

    def test_server_just_rebooted_no_push_and_no_recovery(self):
        # red if: "no alert within 30 min of server boot" is removed -> immediate alert; or a recovery notice without a prior alert
        with tempfile.TemporaryDirectory() as h:
            now = 1794800000
            pushes, st, _ = self._run(h, connect_ok=False, connect_msg="No route to host", uptime=600,
                                      router="absent", state_line=f"UP {now - 900} - - 0", epoch=now)
            self.assertEqual(pushes, [])
            self.assertTrue(st.startswith("DOWN ") and st.split()[4] == "0", st)
            pushes, st, _ = self._run(h, connect_ok=True, epoch=now + 600)
            self.assertEqual(pushes, [])
            self.assertTrue(st.startswith("UP "), st)

    def test_router_sees_phone_waits_30min_and_says_on_wifi(self):
        # red if: alerts immediately although the router sees the phone / the text claims 「可能没电」 (may be out of battery) or 「查清楚」 (figured out)
        with tempfile.TemporaryDirectory() as h:
            t0 = 1794800000
            pushes, _, _ = self._run(h, connect_ok=False, connect_msg="No route to host", router="present",
                                     state_line=f"UP {t0 - 300} - - 0", epoch=t0, now="2026-11-16T12:00:00-07:00")
            self.assertEqual(pushes, [])
            pushes, _, _ = self._run(h, connect_ok=False, connect_msg="No route to host", router="present",
                                     epoch=t0 + 25 * 60, now="2026-11-16T12:25:00-07:00")
            self.assertEqual(pushes, [])
            pushes, st, _ = self._run(h, connect_ok=False, connect_msg="No route to host", router="present",
                                      epoch=t0 + 31 * 60, now="2026-11-16T12:31:00-07:00")
            self.assertEqual(len(pushes), 1, pushes)
            body = self._body(pushes[0])
            self.assertIn("多半还在 Wi-Fi 上", body)
            self.assertNotIn("没电 /", body)        # the details line no longer carries the old three-way guess; red if `why` reintroduces it
            for bad in MISLEAD:
                self.assertNotIn(bad, body)
            self.assertIsNone(_plain_problem(body))
            # recovery notice includes the earlier cause
            pushes2, _, _ = self._run(h, connect_ok=True, epoch=t0 + 40 * 60)
            self.assertEqual(len(pushes2), 2)
            self.assertTrue(pushes2[1].startswith("checkin.ok|"))
            self.assertIn("路由器设备表里当时还有手机", pushes2[1])
            self.assertIsNone(_plain_problem(self._body(pushes2[1])))

    def test_router_absent_says_maybe_not_checked(self):
        # red if: no alert when the router does not see the phone either / "may" removed / claims certainty
        with tempfile.TemporaryDirectory() as h:
            t0 = 1794800000
            pushes, st, _ = self._run(h, connect_ok=False, connect_msg="No route to host", router="absent",
                                      state_line=f"UP {t0 - 300} - - 0", epoch=t0, now="2026-11-16T12:00:00-07:00")
            self.assertEqual(len(pushes), 1, pushes)
            body = self._body(pushes[0])
            self.assertIn("可能没电", body)
            self.assertIn("路由器上也看不到", body)
            self.assertNotIn("查清楚", body)
            self.assertIsNone(_plain_problem(body))
            # wake: ping the phone before retrying
            self.assertIn("10.0.1.41", (Path(h) / "pings").read_text())

    def test_router_unreadable_waits_then_says_uncertain(self):
        with tempfile.TemporaryDirectory() as h:
            t0 = 1794800000
            pushes, _, _ = self._run(h, connect_ok=False, connect_msg="No route to host", router="unknown",
                                     state_line=f"DOWN {t0 - 10 * 60} - - 0", epoch=t0, now="2026-11-16T12:00:00-07:00")
            self.assertEqual(pushes, [])
            pushes, _, _ = self._run(h, connect_ok=False, connect_msg="No route to host", router="unknown",
                                     epoch=t0 + 21 * 60, now="2026-11-16T12:21:00-07:00")
            self.assertEqual(len(pushes), 1)
            body = self._body(pushes[0])
            self.assertIn("原因还不确定", body)
            for bad in MISLEAD:
                self.assertNotIn(bad, body)

    def test_time_is_local_no_tz_abbr(self):
        # red if: the text uses a zone abbreviation (MST / PST) or UTC again
        with tempfile.TemporaryDirectory() as h:
            t0 = 1794801002          # 2026-11-16T03:50:02Z
            pushes, _, _ = self._run(h, connect_ok=False, connect_msg="No route to host", router="absent",
                                     state_line=f"UP {t0 - 300} - - 0", epoch=t0, now="2026-11-15T20:50:00-07:00")
            want = dt.datetime.fromtimestamp(t0, __import__("zoneinfo").ZoneInfo("America/Vancouver")).strftime("%m-%d %H:%M")
            self.assertIn(f"本地时间 {want}", pushes[0])
            for abbr in ("MST", "PST", "PDT", "UTC"):
                self.assertNotIn(abbr, pushes[0])

    def test_prewindow_does_not_wait_for_hold(self):
        # 30 minutes before a window: no 30-minute wait even if the router sees the phone; red if the warning is held
        with tempfile.TemporaryDirectory() as h:
            t0 = 1794800000
            pushes, _, _ = self._run(h, connect_ok=False, connect_msg="No route to host", router="present",
                                     state_line=f"UP {t0 - 300} - - 0", epoch=t0, now="2026-10-27T02:40:00-07:00")
            self.assertEqual(len(pushes), 1, pushes)
            self.assertIn("30 分钟内开启", pushes[0])

    def test_replay_1115_real_log_no_misleading_push(self):
        # replay the real log's times: server booted at 03:38Z, phone on Wi-Fi (router sees it) or router unreadable -> no alert at all
        # red if: the boot grace is removed / immediate alert when the router sees the phone -> the 20:50 round alerts again
        van = __import__("zoneinfo").ZoneInfo("America/Vancouver")
        for router in ("present", "unknown"):
            with self.subTest(router=router), tempfile.TemporaryDirectory() as h:
                first = True
                for line in REPLAY_1115.splitlines():
                    stamp = dt.datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=van)
                    epoch = int(stamp.timestamp())
                    up = "adb=UP" in line
                    kw = dict(state_line=f"UP {epoch - 3600} - - 0") if first else {}
                    first = False
                    pushes, st, _ = self._run(h, connect_ok=up, connect_msg="failed to connect: No route to host",
                                              router=router, uptime=max(0, epoch - BOOT_1115), epoch=epoch,
                                              now=stamp.isoformat(), **kw)
                    (Path(h) / "connected").unlink(missing_ok=True)
                self.assertEqual(pushes, [], pushes)
                self.assertTrue(st.startswith("UP "), st)


class TestPhoneDownUnit(unittest.TestCase):
    """phone_down.router_sees parses real router output (fake run, no network)."""

    OUT = ("<MI 6>7A:50:1F:67:72:99>0>0>>\n==L\n1794900000 7a:50:1f:67:72:99 10.0.1.41 * 01:7a\n==A\n"
           "IP address       HW type     Flags       HW address            Mask     Device\n"
           "{arp}")

    def _sees(self, out, rc=0):
        sys.path.insert(0, str(Path(PROJ) / "monitor"))
        import phone_down
        cfg = Path(tempfile.mkdtemp()) / "c.json"
        sshj = cfg.parent / "ssh.json"
        sshj.write_text('{"argv": ["ssh", "-i", "k"]}')
        cfg.write_text('{"device_names": {"enabled": true, "ssh_json": "%s"}}' % sshj)
        os.environ.pop("USB_WATCH_ROUTER", None)
        return phone_down.router_sees("10.0.1.41", run=lambda argv, timeout: (rc, out, ""), cfg_path=str(cfg))

    def test_decide_server_reboot_holds_even_if_router_says_absent(self):
        # right after server boot even the router reading is not trusted (observer not settled); red if decide loses its boot grace
        sys.path.insert(0, str(Path(PROJ) / "monitor"))
        import phone_down
        act, cause, _, _ = phone_down.decide(now=10_000, since=9_700, uptime=600, router={"state": "absent"}, tech="x")
        self.assertEqual((act, cause), ("hold", "server_reboot"))
        act, cause, _, body = phone_down.decide(now=10_000, since=9_700, uptime=7200, router={"state": "absent"}, tech="x")
        self.assertEqual((act, cause), ("push", "router_absent"))

    def test_present_absent_unknown(self):
        # red if: a live lease counts as online (absent judged present) / a read failure counts as absent (would alert "may be out of battery")
        arp_on = "10.0.1.41     0x1         0x2         7a:50:1f:67:72:99     *        br0\n"
        arp_other = "10.0.1.8      0x1         0x2         aa:bb:cc:dd:ee:ff     *        br0\n"
        r = self._sees(self.OUT.format(arp=arp_on))
        self.assertEqual((r["state"], r["name"]), ("present", "MI 6"))
        self.assertEqual(self._sees(self.OUT.format(arp=arp_other))["state"], "absent")
        self.assertEqual(self._sees(self.OUT.format(arp=arp_on), rc=255)["state"], "unknown")
        self.assertEqual(self._sees(self.OUT.format(arp=""))["state"], "unknown")
        # same IP now another device (its MAC is not named MI 6) -> unknown, ⛔ not online; red if matched by IP only
        arp_swapped = "10.0.1.41     0x1         0x2         aa:bb:cc:dd:ee:ff     *        br0\n"
        self.assertEqual(self._sees(self.OUT.format(arp=arp_swapped))["state"], "unknown")
        # phone changed IP: configured .41 not in ARP but the MI 6 MAC is at .77 -> moved, ⛔ not absent; red without the MAC lookup
        arp_moved = "10.0.1.77     0x1         0x2         7a:50:1f:67:72:99     *        br0\n"
        r = self._sees(self.OUT.format(arp=arp_moved))
        self.assertEqual((r["state"], r.get("ip")), ("moved", "10.0.1.77"))

    def test_moved_pushes_now_and_says_new_address(self):
        sys.path.insert(0, str(Path(PROJ) / "monitor"))
        import phone_down
        act, cause, _, body = phone_down.decide(now=10_000, since=9_700, uptime=7200,
                                                router={"state": "moved", "name": "MI 6", "ip": "10.0.1.77"}, tech="x")
        self.assertEqual((act, cause), ("push", "router_moved"))
        self.assertIn("10.0.1.77", body)
        self.assertNotIn("没电", body)

    def test_usb_body_does_not_claim_usb_gone_when_adbd(self):
        # macOS branch, USB present but adbd down: the body must not claim a USB read failure; red if it hard-codes a physical fault
        sys.path.insert(0, str(Path(PROJ) / "monitor"))
        import phone_down
        _, _, _, body = phone_down.usb_alert(now=10_000, since=9_000, tech="USB 在但 adbd 掉了,可能要拔插 USB")
        self.assertNotIn("USB 连接读不到", body)
        self.assertIn("adbd", body)


if __name__ == "__main__":
    unittest.main()
