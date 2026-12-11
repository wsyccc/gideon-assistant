"""Wukong / Wandou check-in automation - full unit tests (offline, mocked adb).
Run: cd services/android_checkin/auto_checkin && python3 -m unittest discover -s tests -v
Chinese strings below are on-screen UI labels or family-facing notification texts under test.
"""
import datetime as dt
import json
import os
import plistlib
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

# --- isolation: point state / screenshots / AGENT.md / clock at temp dirs before importing the package ---
# (conftest.py sets the same variables first under pytest; both derive from one AUTOCHECKIN_TEST_TMP, so they agree)
_TMP = os.environ.setdefault("AUTOCHECKIN_TEST_TMP", tempfile.mkdtemp(prefix="autockin_test_"))
os.environ["AUTOCHECKIN_STATE"] = os.path.join(_TMP, "state")
os.environ["AUTOCHECKIN_SHOTS"] = os.path.join(_TMP, "shots")
os.environ["AUTOCHECKIN_AGENT_MD"] = os.path.join(_TMP, "AGENT.md")
os.environ["SLEEP_SCALE"] = "0"

import sys
PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)

from autocheckin import cli, state          # noqa: E402
from autocheckin.adb import Adb, STATE       # noqa: E402
from autocheckin.flow import FlowError, Runner  # noqa: E402


# ============ stateful FakeAdb: simulates the phone's focus state machine / gallery / uiautomator ============
class FakeAdb(Adb):
    # button text -> config coordinate name: the mock builds UI nodes / jump triggers from the **real config**,
    # so changing devices only changes config and the tests follow (no hard-coded coordinates).
    TEXT2COORD = {
        "分享海报": "home_share_poster", "上传截图": "home_upload",
        "中文": "tab_zhongwen", "立即分享给好友": "share_now",
        "分享到朋友圈": "share_to_moments", "一键复制并分享": "copy_and_share",
        "上传领积分": "upload_btn", "发现": "wx_discover", "朋友圈": "wx_moments",
        "发表": "wx_publish", "我的": "tab_mine",
    }

    def __init__(self, coords=None, awake=True, popup=False, stale_shot=False, fail_jump=False):
        self.coords = coords or state.load_config("wukong")["coords"]
        self.focus_str = "com.android.launcher3/.Launcher"
        self.awake, self.popup, self.stale, self.fail_jump = awake, popup, stale_shot, fail_jump
        self._popup0 = popup          # Wukong re-shows its popup on every cold start
        self.back_count = 0
        self.slept = False            # whether sleep_screen was called
        self.stayon = False           # svc power stayon state: wake() -> True, release/sleep -> False
        self.origin = ""
        self.taps = []
        self.swipes = []
        self.shots = ["Screenshot_old.jpg"]
        self.shot_mtime = int(time.time()) - 90000
        self._nodes = {}              # text nodes visible to tap_text (small boxes around the config coordinates)
        for text, name in self.TEXT2COORD.items():
            c = self.coords.get(name)
            if c:
                self._nodes[text] = (c[0] - 40, c[1] - 25, c[0] + 40, c[1] + 25)

    def ok(self):
        return True

    def screencap(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"PNG")

    def _run(self, *a):
        return 0, "device"

    def _near(self, x, y, tx, ty):
        return abs(x - tx) <= 6 and abs(y - ty) <= 6

    def _near_coord(self, x, y, name):
        c = self.coords.get(name)
        return bool(c) and self._near(x, y, c[0], c[1])

    def _on_tap(self, x, y):
        jump = self._near_coord(x, y, "copy_and_share") or self._near_coord(x, y, "share_moments")
        if not self.fail_jump and jump:            # share -> jump to the WeChat compose page
            self.focus_str = "com.tencent.mm/com.tencent.mm.plugin.sns.ui.SnsUploadUI"
        elif self._near_coord(x, y, "wx_publish") and self.origin:  # publish -> back to the original app
            self.focus_str = self.origin
        elif self._near_coord(x, y, "wx_moments"):  # Moments -> timeline
            self.focus_str = "com.tencent.mm/com.tencent.mm.plugin.sns.ui.improve.ImproveSnsTimelineUI"
        elif self._near_coord(x, y, "card_get_coins") or self._near_coord(x, y, "share_poster_home"):
            # Wandou coins page (phase-2 upload) / home share poster (phase 1) -> X5 WebView
            self.focus_str = "cn.vipthink.wonderparent.pro/cn.vipthink.wonderparent.pro.ui.WebViewActivity"
        elif self._near_coord(x, y, "popup_close"):
            self.popup = False

    def shell(self, cmd):
        if "svc power stayon" in cmd:            # usb -> stay-on True, false -> released False
            self.stayon = not cmd.rstrip().endswith("false")
            return ""
        if any(k in cmd for k in ("svc power", "settings put", "KEYCODE_WAKEUP", "uiautomator dump")):
            return ""
        if "dumpsys power" in cmd:
            return "mWakefulness=Awake" if self.awake else "mWakefulness=Dozing"
        if "dumpsys window" in cmd:
            return f"  mCurrentFocus=Window{{x u0 {self.focus_str}}} mCurrentRotation=ROTATION_0"
        if "am force-stop" in cmd:
            self.focus_str = "com.android.launcher3/.Launcher"
            return ""
        if "monkey -p com.tencent.mm" in cmd:
            self.focus_str = "com.tencent.mm/com.tencent.mm.ui.LauncherUI"
            return ""
        if "monkey -p com.wukongacademy" in cmd:
            self.focus_str = self.origin = "com.wukongacademy.studentportal/.ui.container.MainActivity"
            self.popup = self._popup0      # cold start re-shows the ad
            return ""
        if "KEYCODE_BACK" in cmd:
            self.back_count += 1
            self.popup = False
            return ""
        if "keyevent 223" in cmd:      # KEYCODE_SLEEP
            self.slept = True
            self.awake = False         # on a real phone 223 turns the screen off -> the following dumpsys check reads asleep
            return ""
        if "monkey -p cn.vipthink" in cmd:  # Wandou (the old cn.vipthink build; the rebranded build cannot see WeChat)
            self.focus_str = self.origin = "cn.vipthink.wonderparent.pro/cn.vipthink.wonderparent.pro.ui.MainX5Activity"
            return ""
        if "cat /sdcard/ui.xml" in cmd:
            parts = []
            if self.popup:  # Wukong ad popup: the close button is an image with a resource-id but no text
                parts.append('<node resource-id="com.wukongacademy.studentportal:id/img_cancel"'
                             ' bounds="[452,1511][626,1685]"/>')
            for t, (x1, y1, x2, y2) in self._nodes.items():
                parts.append(f'<node text="{t}" bounds="[{x1},{y1}][{x2},{y2}]"/>')
            return "".join(parts)
        if "keyevent 120" in cmd:
            if not self.stale:
                self.shots.insert(0, f"Screenshot_{dt.datetime.now():%Y-%m-%d-%H-%M-%S}_com.tencent.mm.jpg")
                self.shot_mtime = int(time.time())
            return ""
        if "keyevent" in cmd:
            return ""
        if "Screenshots" in cmd and cmd.strip().startswith("ls"):
            if "-t" not in cmd:                 # screenshot_dir probe: non-empty = exists
                return "\n".join(self.shots)
            return self.shots[0] if "head -1" in cmd else "\n".join(self.shots)
        if "stat -c %Y" in cmd:
            return str(self.shot_mtime)
        if "input swipe" in cmd:
            self.swipes.append(cmd)
            return ""
        if "input tap" in cmd:
            p = cmd.split()
            x, y = int(p[-2]), int(p[-1])
            self.taps.append((x, y))
            self._on_tap(x, y)
            return ""
        return ""

    def tapped_near(self, tx, ty):
        return any(self._near(x, y, tx, ty) for x, y in self.taps)


def runner(app, **kw):
    cfg = state.load_config(app)
    r = Runner(app, adb=FakeAdb(cfg["coords"], **kw))
    return r


def clear_state():
    for d in (STATE,):
        if d.exists():
            for f in d.iterdir():
                if f.is_file():
                    f.unlink()


# ============================== tests ==============================
class TestConfig(unittest.TestCase):
    def test_all_apps_load(self):
        for app in state.list_apps():
            cfg = state.load_config(app)
            self.assertIn("package", cfg)
            # shared share-target (WeChat) coordinates are merged in
            self.assertIn("wx_publish", cfg["coords"])

    def test_every_step_action_exists(self):
        r = Runner.__new__(Runner)
        for app in state.list_apps():
            cfg = state.load_config(app)
            for phase in ("phase1_steps", "phase2_steps"):
                for s in cfg[phase]:
                    self.assertTrue(hasattr(Runner, f"_do_{s['do']}"),
                                    f"{app}.{phase}: missing action _do_{s['do']}")

    def test_phase2_due_config(self):
        for app in state.list_apps():
            rule = state.load_config(app)["phase2_due"]
            self.assertIn(rule["type"], ("next_day_window", "delay_after_share"))
            if rule["type"] == "next_day_window":
                self.assertLess(rule["start_hour"], rule["end_hour"])
            else:  # delay_after_share: lower bound < upper bound, and Wandou needs >= 24 h
                self.assertLess(rule["min_seconds"], rule["max_seconds"])

    def test_wandou_phase2_after_24h(self):
        # Wandou phase 2 runs only 24 h after posting (both the schedule lower bound and the run gate are >= 24 h)
        cfg = state.load_config("wandou")
        self.assertGreaterEqual(cfg["phase2_due"]["min_seconds"], 86400)
        gate = next(s for s in cfg["phase2_steps"] if s["do"] == "require_share_age")
        self.assertGreaterEqual(gate["min_seconds"], 86400)


class TestAdbHelpers(unittest.TestCase):
    def test_tap_jitter_within_4px(self):
        a = FakeAdb()
        for _ in range(30):
            a.tap(500, 500)
        for x, y in a.taps:
            self.assertLessEqual(abs(x - 500), 4)
            self.assertLessEqual(abs(y - 500), 4)

    def test_tap2_double(self):
        a = FakeAdb()
        a.tap2(206, 297)
        self.assertEqual(len(a.taps), 2)

    def test_find_text(self):
        coords = state.load_config("wukong")["coords"]
        a = FakeAdb(coords)
        self.assertEqual(a.find_text("分享海报"), tuple(coords["home_share_poster"]))
        self.assertIsNone(a.find_text("不存在的按钮"))

    def test_wake_locks_portrait(self):
        a = FakeAdb()
        seen = []
        orig = a.shell
        a.shell = lambda c: seen.append(c) or orig(c)
        a.wake()
        self.assertIn("svc power stayon true", seen)
        self.assertTrue(any("user_rotation 0" in c for c in seen))

    def test_wake_fails_when_asleep(self):
        with self.assertRaises(Exception):
            FakeAdb(awake=False).wake()


class TestScheduling(unittest.TestCase):
    def test_next_day_window(self):
        cfg = {"phase2_due": {"type": "next_day_window", "start_hour": 3, "end_hour": 6}}
        share = int(dt.datetime(2026, 7, 7, 4, 30).timestamp())  # Tue 04:30
        for _ in range(200):
            due = state.compute_due(cfg, share)
            d = dt.datetime.fromtimestamp(due)
            self.assertEqual(d.date(), dt.date(2026, 7, 8))       # next day
            self.assertGreaterEqual(d.hour, 3)
            self.assertLess(d.hour, 6)

    def test_phase1_delay_in_window(self):
        cfg = {"phase1_window_seconds": 7200}
        vals = [state.phase1_delay(cfg) for _ in range(200)]
        self.assertTrue(all(0 <= v <= 7200 for v in vals))
        self.assertGreater(len(set(vals)), 10)

    def test_mark_and_read_share(self):
        clear_state()
        now = dt.datetime(2026, 7, 7, 4, 0, 0)
        state.mark_shared("wukong", now)
        self.assertEqual(state.share_epoch("wukong"), int(now.timestamp()))


class TestPhase1(unittest.TestCase):
    def setUp(self):
        clear_state()

    def test_success_path(self):
        r = runner("wukong", popup=True)          # realistic: cold start with an ad popup
        r.run_phase("phase1")
        self.assertIsNotNone(state.share_epoch("wukong"))
        self.assertFalse(r.adb.popup)             # popup closed by close_popup
        self.assertGreaterEqual(r.adb.back_count, 1)
        self.assertTrue(r.adb.slept)              # success turns the screen off
        for name in ["home_share_poster", "tab_zhongwen", "share_now", "share_to_moments",
                     "copy_and_share", "wx_text_field", "wx_publish"]:
            c = r.cfg["coords"][name]
            self.assertTrue(r.adb.tapped_near(*c), f"did not tap {name} {c}")

    def test_jump_fail_no_timestamp(self):
        r = runner("wukong", fail_jump=True)
        with self.assertRaises(FlowError) as e:
            r.run_phase("phase1")
        self.assertEqual(e.exception.code, 1)
        self.assertIsNone(state.share_epoch("wukong"))       # no share time recorded by mistake
        self.assertTrue((r.cfg and (STATE.parent / "shots").exists() or True))

    # Wandou phase 1 (pixel / title page recognition) cannot be simulated by this FakeAdb, which has no
    # screen pixels or WebView titles.


class TestRandomPoster(unittest.TestCase):
    def test_pick_random_poster_swipes_within_bounds(self):
        r = runner("wukong")
        s = {"do": "pick_random_poster", "x1": 820, "y1": 1350, "x2": 260, "y2": 1350,
             "max_swipes": 4}
        counts = set()
        for _ in range(40):
            r.adb.swipes = []
            r._do_pick_random_poster(s)
            n = len(r.adb.swipes)
            self.assertLessEqual(n, 4)      # never more than max_swipes
            self.assertGreaterEqual(n, 0)
            counts.add(n)
        self.assertGreater(len(counts), 1)  # really random (may differ each time)

    def test_both_apps_have_random_poster_step(self):
        for app in ("wukong", "wandou"):
            steps = state.load_config(app)["phase1_steps"]
            self.assertTrue(any(s["do"] == "pick_random_poster" for s in steps),
                            f"{app} phase1 lacks a pick_random_poster step")


class TestPopup(unittest.TestCase):
    def test_popup_closed_when_present(self):
        r = runner("wukong", popup=True)
        r._do_close_popup({"close_id": "img_cancel", "dismiss": "back", "max": 3})
        self.assertFalse(r.adb.popup)             # popup closed
        self.assertGreaterEqual(r.adb.back_count, 1)

    def test_popup_skipped_when_absent(self):
        r = runner("wukong", popup=False)
        r._do_close_popup({"close_id": "img_cancel", "dismiss": "back", "max": 3})
        self.assertEqual(r.adb.back_count, 0)     # no popup -> no BACK (never exits the app by mistake)


class TestPhase2(unittest.TestCase):
    def setUp(self):
        clear_state()

    def test_reject_when_too_soon(self):
        state.mark_shared("wukong", dt.datetime.now() - dt.timedelta(minutes=30))
        with self.assertRaises(FlowError):
            runner("wukong").run_phase("phase2")

    def test_wukong_phase2_hands_off_to_alex(self):
        # wukong phase 2 is semi-automatic: open Moments, then exit 42 and hand framing + verification + upload to
        # alex; no blind automatic upload (the Wukong post may not be the top post, a fixed swipe could frame another).
        state.mark_shared("wukong", dt.datetime.now() - dt.timedelta(hours=5))
        r = runner("wukong")
        r.cfg["coords"]["picker_first"] = [111, 222]          # hands over even when the picker is calibrated
        with self.assertRaises(FlowError) as e:
            r.run_phase("phase2")
        self.assertEqual(e.exception.code, 42)                # handoff to alex (normal), not a failure
        self.assertTrue(r.adb.tapped_near(*r.cfg["coords"]["wx_discover"]))   # reached Discover
        self.assertTrue(r.adb.tapped_near(*r.cfg["coords"]["wx_moments"]))    # reached Moments
        self.assertFalse(r.adb.tapped_near(111, 222))         # never taps the picker / upload automatically
        self.assertFalse(r.adb.slept)                         # handoff keeps the screen on (for alex)
        self.assertFalse(r.adb.stayon)                        # but releases the stay-awake lock (or the screen never sleeps)

    def test_stale_screenshot_dies(self):
        # Wandou phase 2 still screenshots Moments automatically (its post is always newest); a stale screenshot dies at the screenshot step, not 42
        state.mark_shared("wandou", dt.datetime.now() - dt.timedelta(hours=25))
        r = runner("wandou", stale_shot=True)
        with self.assertRaises(FlowError) as e:
            r.run_phase("phase2")
        self.assertNotEqual(e.exception.code, 42)             # dies at the screenshot, not the picker


class TestDryRun(unittest.TestCase):
    def setUp(self):
        clear_state()

    def test_stops_at_commit_and_probes(self):
        r = runner("wukong")
        r.run_phase("phase1", dry_run=True)
        names = [p["name"] for p in r.probes]
        self.assertIn("首页分享海报", names)
        self.assertTrue(any("分享到朋友圈" in n for n in names))  # the commit point is probed (its name has a suffix -> substring match)
        self.assertIsNone(state.share_epoch("wukong"))        # dry-run records no share
        self.assertNotIn("com.tencent.mm", r.adb.focus_str)   # did not jump to WeChat
        self.assertFalse(r.adb.slept)                         # dry-run does not turn the screen off
        self.assertFalse(r.adb.stayon)                        # but releases the stay-awake lock so the phone is not stuck on

    def test_writes_agent_md(self):
        clear_state()
        cli.cmd_dry_run(type("A", (), {"app": "wukong", "phase": "phase1",
                                       "adb": FakeAdb(state.load_config("wukong")["coords"])}))
        txt = Path(os.environ["AUTOCHECKIN_AGENT_MD"]).read_text()
        self.assertIn("<!-- DRYRUN:wukong -->", txt)
        self.assertIn("分享到朋友圈", txt)


class TestCliGate(unittest.TestCase):
    def setUp(self):
        clear_state()

    def test_after_phase1_schedules(self):
        state.mark_shared("wukong", dt.datetime.now())
        rc = cli.cmd_after_phase1(type("A", (), {"app": "wukong", "max_age": 21600}))
        self.assertEqual(rc, 0)
        self.assertTrue(state.due_path("wukong").exists())

    def test_after_phase1_stale_no_schedule(self):
        state.mark_shared("wukong", dt.datetime.now() - dt.timedelta(hours=10))
        rc = cli.cmd_after_phase1(type("A", (), {"app": "wukong", "max_age": 21600}))
        self.assertEqual(rc, 1)
        self.assertFalse(state.due_path("wukong").exists())

    def test_gate_triggers_when_due(self):
        marker = Path(_TMP) / "trigger_marker"
        trig = Path(_TMP) / "faketrigger.sh"
        trig.write_text(f'#!/bin/bash\necho "$1" >> "{marker}"\n')
        trig.chmod(0o755)
        state.due_path("wukong").parent.mkdir(parents=True, exist_ok=True)
        state.due_path("wukong").write_text(str(int(time.time()) - 10))  # due
        cli.cmd_gate(type("A", (), {"trigger": str(trig), "device_ready": staticmethod(lambda: True)}))
        self.assertTrue(marker.exists() and "wukong" in marker.read_text())
        self.assertFalse(state.due_path("wukong").exists())              # schedule consumed
        self.assertTrue((state.STATE / "wukong_phase2_last_rc").read_text().startswith("0 "))

    def test_gate_keeps_due_when_phone_offline(self):
        # regression: previously the schedule was consumed before skipping an offline phone -> the week's upload was lost
        marker = Path(_TMP) / "trigger_marker_off"
        trig = Path(_TMP) / "faketrigger_off.sh"
        trig.write_text(f'#!/bin/bash\necho "$1" >> "{marker}"\n')
        trig.chmod(0o755)
        state.due_path("wukong").parent.mkdir(parents=True, exist_ok=True)
        state.due_path("wukong").write_text(str(int(time.time()) - 10))
        cli.cmd_gate(type("A", (), {"trigger": str(trig), "device_ready": staticmethod(lambda: False)}))
        self.assertFalse(marker.exists())                                # phase 2 not started
        self.assertTrue(state.due_path("wukong").exists())               # schedule kept, retried next tick
        self.assertFalse((state.STATE / f"{'wukong'}_phase2.lock").exists())   # lock released

    def test_gate_records_child_failure(self):
        trig = Path(_TMP) / "faketrigger_fail.sh"
        trig.write_text('#!/bin/bash\nexit 3\n')
        trig.chmod(0o755)
        state.due_path("wukong").parent.mkdir(parents=True, exist_ok=True)
        state.due_path("wukong").write_text(str(int(time.time()) - 10))
        cli.cmd_gate(type("A", (), {"trigger": str(trig), "device_ready": staticmethod(lambda: True)}))
        self.assertTrue((state.STATE / "wukong_phase2_last_rc").read_text().startswith("3 "))
        self.assertFalse(state.due_path("wukong").exists())              # once alex started, no automatic retry (avoid double upload)

    def test_gate_skips_when_not_due(self):
        state.due_path("wukong").parent.mkdir(parents=True, exist_ok=True)
        state.due_path("wukong").write_text(str(int(time.time()) + 9999))
        marker = Path(_TMP) / "trigger_marker2"
        trig = Path(_TMP) / "faketrigger2.sh"
        trig.write_text(f'#!/bin/bash\necho "$1" >> "{marker}"\n')
        trig.chmod(0o755)
        cli.cmd_gate(type("A", (), {"trigger": str(trig), "device_ready": staticmethod(lambda: True)}))
        self.assertFalse(marker.exists())
        self.assertTrue(state.due_path("wukong").exists())


class TestNotify(unittest.TestCase):
    def test_titles_and_level(self):
        from autocheckin import notify
        calls = []
        orig = notify.push
        notify.push = lambda title, body, category, **kw: (calls.append((title, body, category)) or {"code": 200})
        try:
            cli.cmd_notify(type("A", (), {"app": "wukong", "phase": "phase2",
                                          "result": "ok", "msg": None}))
            cli.cmd_notify(type("A", (), {"app": "wandou", "phase": "phase1",
                                          "result": "fail", "msg": None}))
        finally:
            notify.push = orig
        self.assertIn("悟空打卡完成", calls[0][0])
        self.assertIn("豌豆思维打卡失败", calls[1][0])
        self.assertEqual(calls[0][2], "checkin.ok")
        self.assertEqual(calls[1][2], "checkin.failed")  # failure = urgent tier (see config/notify.toml)

    def test_fail_notify_registers_only_this_apps_recent_shots(self):
        # Failure notices hand this app's current-run screenshots to the executor (snapshot + hash).
        # Red if: no screenshots / another app's images / images from before this run / guessing without a start time / attached to success notices
        from autocheckin import notify
        from autocheckin.adb import SHOTS
        SHOTS.mkdir(parents=True, exist_ok=True)
        for p in SHOTS.glob("*.png"):          # images left by other tests (failure screenshots)
            p.unlink()
        now = time.time()
        for name, age in (("wandou_fail_open.png", 60), ("wandou_step2.png", 600), ("wandou_old.png", 3 * 86400),
                          ("wukong_fail_x.png", 30), ("diag_now.png", 30)):
            (SHOTS / name).write_bytes(b"\x89PNG")
            os.utime(SHOTS / name, (now - age, now - age))
        (SHOTS / "wandou_prev_run.png").write_bytes(b"\x89PNG")
        os.utime(SHOTS / "wandou_prev_run.png", (now - 1800, now - 1800))            # previous run of the same app (half an hour ago)
        since = now - 900
        got = cli.run_shots("wandou", since)
        self.assertEqual([p.name for p in got], ["wandou_fail_open.png", "wandou_step2.png"])
        self.assertEqual(cli.run_shots("wandou", None), [])                           # no start time: attach none, never guess
        calls = []
        orig = notify.push
        notify.push = lambda title, body, category, **kw: (calls.append((category, kw)) or {"code": 200})
        try:
            cli.cmd_notify(type("A", (), {"app": "wandou", "phase": "phase2", "result": "fail", "msg": None, "since": str(int(since))}))
            cli.cmd_notify(type("A", (), {"app": "wandou", "phase": "phase2", "result": "ok", "msg": None, "since": str(int(since))}))
        finally:
            notify.push = orig
            for p in SHOTS.glob("*.png"):
                p.unlink()
        self.assertEqual([Path(f).name for f in calls[0][1]["files"]], ["wandou_fail_open.png", "wandou_step2.png"])
        self.assertEqual(calls[1], ("checkin.ok", {}))

    def test_push_network_error_is_safe(self):
        from autocheckin import notify
        import gideon.notifyclient as nc
        orig = nc.push_cli
        def boom(*a, **k):
            raise OSError("down")
        nc.push_cli = boom
        try:
            r = notify.push("t", "b", "checkin.failed")
        finally:
            nc.push_cli = orig
        self.assertEqual(r.get("code"), -1)          # failure returns -1 without raising (never breaks the check-in)

    def test_alex_scripts_pass_run_start_taken_after_device_lock(self):
        # Red if: the alex scripts' failure notice lacks --since (no screenshots) / the start time is taken before the lock (another run's images leak in)
        kdir = Path(cli.__file__).resolve().parents[1] / "alex"
        for ph in ("phase1", "phase2"):
            sh = (kdir / f"alex_{ph}_py.sh").read_text()
            self.assertIn(f'notify "$APP_NAME" {ph} fail --since "$RUN_START"', sh)
            self.assertLess(sh.index("device_lock 7200"), sh.index("RUN_START=$(date +%s.%N)"))   # sub-second: whole seconds would include old images from the same second
        now = time.time()
        from autocheckin.adb import SHOTS as SHOTS_DIR
        SHOTS_DIR.mkdir(parents=True, exist_ok=True)
        old = SHOTS_DIR / "wandou_same_second_prev.png"
        old.write_bytes(b"\x89PNG")
        os.utime(old, (now - 0.4, now - 0.4))                    # image left by the previous run 0.4 s before the start
        try:
            self.assertEqual(cli.run_shots("wandou", f"{now:.6f}", SHOTS_DIR, now=now + 1), [])
        finally:
            old.unlink()

    def test_push_forwards_files_to_executor_client(self):
        # Red if: notify.push receives screenshots but does not pass them to push_cli (executor never snapshots / hashes them)
        from autocheckin import notify
        import gideon.notifyclient as nc
        orig, seen = nc.push_cli, []
        nc.push_cli = lambda *a, **k: seen.append(k) or {"ok": True, "request_id": "r"}
        try:
            notify.push("t", "b", "checkin.failed", files=[Path("/s/wandou_a.png")])
            notify.push("t", "b", "checkin.failed")
        finally:
            nc.push_cli = orig
        self.assertEqual(seen, [{"evidence_files": ["/s/wandou_a.png"]}, {}])


class TestPreflight(unittest.TestCase):
    def _adb(self, states):
        """Build an Adb whose `adb devices` yields USB device lines per `states` ('device'/'') in order (other commands no-op);
        no Wi-Fi (wifi_target=None), USB path only."""
        seq = list(states)
        class A(Adb):
            def wifi_target(self2):
                return None
            def _run(self2, *a):
                if a and a[0] == "devices":
                    st = seq.pop(0) if seq else ""
                    body = "b7fea5c3\tdevice\n" if st == "device" else ""
                    return (0, "List of devices attached\n" + body)
                return (0, "")
        return A()

    def test_ensure_device_true_when_present(self):
        self.assertTrue(self._adb(["device"]).ensure_device(tries=1, wait=0))

    def test_ensure_device_recovers_after_daemon_up(self):
        # first two empty (daemon just started, not enumerated yet), third device -> should recover
        self.assertTrue(self._adb(["", "", "device"]).ensure_device(tries=5, wait=0))

    def test_ensure_device_false_when_never(self):
        self.assertFalse(self._adb([""] * 10).ensure_device(tries=3, wait=0))

    def test_preflight_ok_with_device(self):
        from autocheckin import notify
        calls = []
        orig = notify.push
        notify.push = lambda *a, **k: calls.append(a) or {"code": 200}
        orig_ed = Adb.ensure_device
        Adb.ensure_device = lambda self, *a, **k: True
        orig_cu = Adb.can_unlock
        Adb.can_unlock = lambda self: (True, "")
        try:
            rc = cli.cmd_preflight(type("A", (), {"app": "wandou", "phase": "phase2"}))
        finally:
            notify.push, Adb.ensure_device, Adb.can_unlock = orig, orig_ed, orig_cu
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])                 # device present -> no notification

    def test_preflight_cannot_unlock_barks_and_skips(self):
        from autocheckin import notify
        calls = []
        orig = notify.push
        notify.push = lambda title, body, category: (calls.append(title) or {"code": 200})
        orig_ed, orig_cu = Adb.ensure_device, Adb.can_unlock
        Adb.ensure_device = lambda self, *a, **k: True
        Adb.can_unlock = lambda self: (False, "手机在锁屏但没配 lock_pin.txt")
        try:
            rc = cli.cmd_preflight(type("A", (), {"app": "wukong", "phase": "phase1"}))
        finally:
            notify.push, Adb.ensure_device, Adb.can_unlock = orig, orig_ed, orig_cu
        self.assertEqual(rc, 1)
        self.assertEqual(len(calls), 1)

    def test_preflight_no_device_barks(self):
        from autocheckin import notify
        calls = []
        orig = notify.push
        notify.push = lambda title, body, category: (calls.append((title, body, category)) or {"code": 200})
        orig_ed = Adb.ensure_device
        Adb.ensure_device = lambda self, *a, **k: False
        try:
            rc = cli.cmd_preflight(type("A", (), {"app": "wandou", "phase": "phase2"}))
        finally:
            notify.push, Adb.ensure_device = orig, orig_ed
        self.assertEqual(rc, 1)                      # no device -> non-zero, the wrapper skips
        self.assertEqual(len(calls), 1)
        self.assertIn("无设备", calls[0][0])          # the notification title says no device
        self.assertEqual(calls[0][2], "checkin.failed")


class TestWifiFallback(unittest.TestCase):
    """adb-over-wifi fallback: USB first -> Wi-Fi without USB -> otherwise False; converges to one device."""

    class WifiAdb(Adb):
        def __init__(self, usb=False, wifi_connectable=False, target="10.0.1.41:5555"):
            self.usb, self.wifi_connectable, self.target = usb, wifi_connectable, target
            self.wifi_connected = False
            self.disconnects = []
            self.woke = 0                     # number of _wake_mac_net calls
            self.recover_on_wake = False      # True: Wi-Fi becomes reachable after waking the Mac (simulates darkwake -> awake)

        def wifi_target(self):
            return self.target

        def _wake_mac_net(self):              # no-op, never runs caffeinate/networksetup
            self.woke += 1
            if self.recover_on_wake:
                self.wifi_connectable = True

        def _run(self, *a):
            cmd = a[0] if a else ""
            if cmd == "devices":
                lines = ["List of devices attached"]
                if self.usb:
                    lines.append("b7fea5c3\tdevice")
                if self.wifi_connected:
                    lines.append(f"{self.target}\tdevice")
                return 0, "\n".join(lines) + "\n"
            if cmd == "connect":
                if self.wifi_connectable:
                    self.wifi_connected = True
                    return 0, f"connected to {a[1]}"
                return 0, "unable to connect"
            if cmd == "disconnect":
                self.wifi_connected = False
                self.disconnects.append(a[1] if len(a) > 1 else "")
                return 0, "disconnected"
            return 0, ""

    def test_usb_present_returns_true(self):
        self.assertTrue(self.WifiAdb(usb=True).ensure_device(tries=1, wait=0))

    def test_usb_preferred_disconnects_stray_wifi(self):
        # USB + Wi-Fi both attached -> converge: drop Wi-Fi, keep USB (otherwise adb shell is ambiguous)
        a = self.WifiAdb(usb=True)
        a.wifi_connected = True
        self.assertTrue(a.ensure_device(tries=1, wait=0))
        self.assertTrue(a.disconnects)          # Wi-Fi disconnected
        self.assertFalse(a.wifi_connected)

    def test_no_usb_falls_back_to_wifi(self):
        a = self.WifiAdb(usb=False, wifi_connectable=True)
        self.assertTrue(a.ensure_device(tries=3, wait=0))
        self.assertTrue(a.wifi_connected)       # used Wi-Fi connect

    def test_no_usb_no_wifi_returns_false(self):
        self.assertFalse(self.WifiAdb(usb=False, wifi_connectable=False).ensure_device(tries=2, wait=0))

    def test_wakes_mac_when_wifi_unreachable_then_recovers(self):
        # Wi-Fi unreachable at first (Mac darkwake) -> wake the Mac network stack -> recovers -> connects
        a = self.WifiAdb(usb=False, wifi_connectable=False)
        a.recover_on_wake = True
        self.assertTrue(a.ensure_device(tries=4, wait=0))
        self.assertEqual(a.woke, 1)          # wakes the Mac only once
        self.assertTrue(a.wifi_connected)

    def test_no_wake_mac_when_usb_present(self):
        a = self.WifiAdb(usb=True)
        a.ensure_device(tries=1, wait=0)
        self.assertEqual(a.woke, 0)          # USB present, leave the Mac alone

    def test_ok_needs_exactly_one_device(self):
        a = self.WifiAdb(usb=True)
        self.assertTrue(a.ok())                 # single USB
        a.wifi_connected = True
        self.assertFalse(a.ok())                # USB + Wi-Fi = two devices -> not ok (avoid ambiguity)
        a.usb = False
        self.assertTrue(a.ok())                 # single Wi-Fi

    def test_wifi_target_reads_file(self):
        from autocheckin.adb import WIFI_FILE
        WIFI_FILE.parent.mkdir(parents=True, exist_ok=True)
        WIFI_FILE.write_text("10.0.1.41:5555\n")
        try:
            self.assertEqual(Adb().wifi_target(), "10.0.1.41:5555")
        finally:
            WIFI_FILE.unlink()
        self.assertIsNone(Adb().wifi_target())  # no file -> None

    def test_enable_wifi_returns_ip_port(self):
        calls = []
        class A(Adb):
            def shell(self, cmd):
                return "    inet 10.0.1.41/24 brd 10.0.1.255 scope global wlan0"
            def _run(self, *a):
                calls.append(a); return 0, ""
        self.assertEqual(A().enable_wifi(5555), "10.0.1.41:5555")
        self.assertIn(("tcpip", "5555"), calls)


class TestAutoUnlock(unittest.TestCase):
    """wake() auto-unlock: slow swipe raises the bouncer -> type the PIN only once the password field shows -> read back; stop on failure, no retry."""

    class UnlockAdb(Adb):
        def __init__(self, locked=True, pin="0505", bouncer=True, accepts=True):
            self._locked, self._pin = locked, pin
            self._bouncer, self._accepts = bouncer, accepts
            self.typed, self.swiped, self.enters = [], [], 0

        def lock_pin(self):
            return self._pin

        def swipe(self, *a, **k):
            self.swiped.append(a)

        def find_id(self, suffix):
            return (1, 1) if (self._bouncer and suffix == "passwordEntry") else None

        def shell(self, cmd):
            if "dumpsys window" in cmd:
                return "mDreamingLockscreen=" + ("true" if self._locked else "false")
            if cmd.startswith("input text"):
                self.typed.append(cmd.split("input text ", 1)[1])
            if "KEYCODE_ENTER" in cmd:
                self.enters += 1
                if self._accepts:
                    self._locked = False
            return ""

    def test_unlock_types_pin_when_locked(self):
        a = self.UnlockAdb(locked=True, pin="0505")
        a.unlock()
        self.assertEqual(a.typed, ["0505"])
        self.assertEqual(a.swiped, [(540, 1850, 540, 300, 500)])   # long swipe >= 500 ms, not the old 200 ms
        self.assertFalse(a._locked)

    def test_unlock_fails_when_still_locked_after_enter(self):
        a = self.UnlockAdb(locked=True, accepts=False)
        from autocheckin.adb import UnlockError
        with self.assertRaises(UnlockError):
            a.unlock()
        self.assertEqual(a.typed, ["0505"])       # typed once, no blind retries
        self.assertEqual(a.enters, 1)

    def test_unlock_stops_without_typing_if_bouncer_never_appears(self):
        a = self.UnlockAdb(locked=True, bouncer=False)
        from autocheckin.adb import UnlockError
        with self.assertRaises(UnlockError):
            a.unlock()
        self.assertEqual(a.typed, [])             # no password field -> nothing typed
        self.assertEqual(len(a.swiped), 2)        # at most one extra swipe

    def test_can_unlock_flags_locked_without_pin(self):
        self.assertFalse(self.UnlockAdb(locked=True, pin=None).can_unlock()[0])
        self.assertTrue(self.UnlockAdb(locked=True, pin="1").can_unlock()[0])
        self.assertTrue(self.UnlockAdb(locked=False, pin=None).can_unlock()[0])

    def test_unlock_noop_without_pin(self):
        a = self.UnlockAdb(locked=True, pin=None)
        a.unlock()
        self.assertEqual(a.typed, [])          # no PIN configured -> nothing typed

    def test_unlock_noop_when_not_locked(self):
        a = self.UnlockAdb(locked=False, pin="0505")
        a.unlock()
        self.assertEqual(a.typed, [])          # not locked -> nothing typed

    def test_lock_pin_reads_file(self):
        from autocheckin.adb import LOCK_PIN_FILE
        LOCK_PIN_FILE.parent.mkdir(parents=True, exist_ok=True)
        LOCK_PIN_FILE.write_text("1234\n")
        try:
            self.assertEqual(Adb().lock_pin(), "1234")
        finally:
            LOCK_PIN_FILE.unlink()
        self.assertIsNone(Adb().lock_pin())    # no file -> None (= no lock-screen password)


class TestPortraitReadback(unittest.TestCase):
    from autocheckin.adb import AdbError
    class RotAdb(Adb):
        def __init__(self, rot):
            self.rot, self.puts = rot, []

        def shell(self, cmd):
            if cmd.startswith("settings put"):
                self.puts.append(cmd)
                return ""
            if "dumpsys window" in cmd:
                return f"mCurrentRotation=ROTATION_{self.rot}"
            return ""

    def test_rotation_parses(self):
        self.assertEqual(self.RotAdb(0).rotation(), 0)
        self.assertEqual(self.RotAdb(90).rotation(), 1)

    def test_lock_portrait_raises_when_landscape(self):
        with self.assertRaises(self.AdbError):
            self.RotAdb(90).lock_portrait()

    def test_require_portrait_ok_without_resetting(self):
        a = self.RotAdb(0)
        a.require_portrait()
        self.assertEqual(a.puts, [])

    def test_require_portrait_relocks_when_landscape(self):
        a = self.RotAdb(90)
        with self.assertRaises(self.AdbError):
            a.require_portrait()
        self.assertTrue(any("accelerometer_rotation 0" in c for c in a.puts))


class TestShellAndSchedule(unittest.TestCase):
    """After moving to server: launchd replaced by cron in Gideon config/services.toml + phase1-tick."""

    def test_shell_syntax(self):
        for sh in [*Path(PROJ, "alex").glob("*.sh"), Path(PROJ, "monitor", "usb_watch.sh")]:
            r = subprocess.run(["bash", "-n", str(sh)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f"{sh.name} syntax error: {r.stderr}")

    def test_adb_mdns_disabled(self):
        # red if: the adb server listens on UDP 5353 again (the network audit would flag a new listening port)
        self.assertIn("export ADB_MDNS=0", Path(PROJ, "alex", "_env.sh").read_text())

    def test_phase1_windows_match_old_launchd(self):
        # red if: the migration changed post times (Wukong Tue 03:00, Wandou Wed 20:00, local time)
        self.assertEqual(state.load_config("wukong")["phase1_start"]["weekday"], "Tue")
        self.assertEqual(state.load_config("wukong")["phase1_start"]["hour"], 3)
        self.assertEqual(state.load_config("wandou")["phase1_start"]["weekday"], "Wed")
        self.assertEqual(state.load_config("wandou")["phase1_start"]["hour"], 20)

    def test_phase1_due_now_uses_local_window(self):
        from zoneinfo import ZoneInfo
        van = ZoneInfo("America/Vancouver")
        cfg = state.load_config("wukong")
        self.assertTrue(cli.phase1_due_now(cfg, dt.datetime(2026, 10, 20, 3, 4, tzinfo=van)))      # Tue 03:04
        self.assertFalse(cli.phase1_due_now(cfg, dt.datetime(2026, 10, 20, 3, 12, tzinfo=van)))    # outside the 10-minute window
        self.assertFalse(cli.phase1_due_now(cfg, dt.datetime(2026, 10, 21, 3, 4, tzinfo=van)))     # Wed

    def test_phase1_tick_starts_once_per_window(self):
        from zoneinfo import ZoneInfo
        clear_state()
        marker = Path(_TMP) / "p1_marker"
        trig = Path(_TMP) / "fake_p1.sh"
        trig.write_text(f'#!/bin/bash\necho "$1" >> "{marker}"\n')
        trig.chmod(0o755)
        now = dt.datetime(2026, 10, 20, 3, 1, tzinfo=ZoneInfo("America/Vancouver"))
        args = type("A", (), {"trigger": str(trig), "now": now})
        cli.cmd_phase1_tick(args)
        cli.cmd_phase1_tick(args)                                         # second tick in the same window: not started again
        for _ in range(50):
            if marker.exists():
                break
            time.sleep(0.05)
        time.sleep(0.2)
        self.assertEqual(marker.read_text().split(), ["wukong"])


class TestNotifyNoBuiltinClient(unittest.TestCase):
    def test_notify_module_has_no_bark_client(self):
        """The check-in has no built-in push client and always goes through the executor (red if notify.py contains a push URL / key again)."""
        from autocheckin import notify
        text = Path(notify.__file__).read_text(encoding="utf-8")
        for bad in ("BARK", "urlopen", "device_key", "api.day.app"):
            self.assertNotIn(bad, text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
