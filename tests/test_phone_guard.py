# -*- coding: utf-8 -*-
"""Code gate for the receive-only mainland SIM: every violation sample blocked, commands used by check-in / Muse still pass, call gate, adb wrapper, static scan."""
from __future__ import annotations

import importlib
import os
import re
import subprocess
import tempfile
from pathlib import Path

import pytest

from gideon.phone.guardlib import CHECKIN_PKG_DIR, phoneguard

# autocheckin.adb fixes STATE / SHOTS at import: point them at a temp dir first, or parallel check-in test screenshots land in the code tree and mix
_TMP = tempfile.mkdtemp(prefix="phone_guard_test_")
os.environ.setdefault("AUTOCHECKIN_STATE", os.path.join(_TMP, "state"))
os.environ.setdefault("AUTOCHECKIN_SHOTS", os.path.join(_TMP, "shots"))
os.environ.setdefault("AUTOCHECKIN_AGENT_MD", os.path.join(_TMP, "AGENT.md"))

adb_mod = importlib.import_module("autocheckin.adb")
guardadb = importlib.import_module("autocheckin.guardadb")

ROOT = Path(__file__).resolve().parents[1]

# ---------------- violation samples ----------------

BAD = [
    # answer / hang up / dial keys
    "input keyevent 5", "input keyevent KEYCODE_CALL", "input keyevent CALL", "input keyevent 79", "input keyevent 85",
    "input keyevent 126", "input keyevent 127", "input keyevent 6", "input keyevent KEYCODE_ENDCALL",
    "input keyevent 05", "input keyevent +5", "input keyevent --longpress 5", "input keyevent 67 67 5",
    "input keyboard keyevent 5", "input -d 0 keyevent 79", "/system/bin/input keyevent 5",
    "in'put' keyevent 5", "in\\put keyevent 5", "input keyevent HEADSETHOOK", "input motionevent DOWN 500 200",
    "input keycombination 5 6", "sendevent /dev/input/event1 1 231 1",
    # dial / SMS intents
    "am start -a android.intent.action.CALL -d tel:10086", "am start -a android.intent.action.DIAL",
    "am start -a android.intent.action.SENDTO -d smsto:10086 --es sms_body hi",
    "am start -d sms:10086", "am start -a android.intent.action.VIEW -d tel:123",
    "am start -n com.android.dialer/.DialtactsActivity", "am startservice -n com.x/.Y",
    "am broadcast -a android.provider.Telephony.SMS_RECEIVED", "am force-stop spam.blocker",
    "monkey -p com.android.messaging -c android.intent.category.LAUNCHER 1", "monkey 500",
    "monkey -p com.tencent.mm 500",
    # telephony service / shell
    "service call isms 7 i32 0 s16 com.android.mms s16 10086", "service call phone 1 s16 10086",
    "cmd phone emergency-number-test-mode", "cmd connectivity airplane-mode enable", "telecom place-call 10086",
    # write / read SMS DB, call log
    "content insert --uri content://sms/sent --bind address:s:10086", "content delete --uri content://sms",
    "content update --uri content://sms/1 --bind read:i:1", "content query --uri content://sms/inbox",
    "content query --uri content://call_log/calls", "content query --uri content://mms-sms/conversations",
    "content query --uri content://media/external --uri content://sms",
    "content call --uri content://settings --method PUT_global",
    "cat /data/data/com.android.providers.telephony/databases/mmssms.db",
    # system settings / data switches
    "settings put global mobile_data 1", "settings put secure default_dialer x", "settings put system volume_ring 0",
    "settings delete global x", "svc data enable", "svc wifi disable", "pm grant spam.blocker android.permission.SEND_SMS",
    "setprop persist.radio.x 1",
    # bypass spellings
    "sh -c 'input keyevent 5'", "su -c id", "eval input keyevent 5", "input keyevent $K", "input keyevent `echo 5`",
    "echo $(input keyevent 5)", 'echo "$(input keyevent 5)"', "ls; input keyevent 5", "ls && input keyevent 5",
    "ls | input keyevent 5", "ls\ninput keyevent 5", "(input keyevent 5)", "if true; then input keyevent 5; fi",
    "K=5 input keyevent 5", "xargs input keyevent", "toybox env input keyevent 5", "/system/bin/inpu? keyevent 5",
    "echo x > /sdcard/x", "cat < /sdcard/x", "find / -exec input keyevent 5 {} +", "", "   ",
    # same-named program in a writable dir, package name split by line continuation, input chained with another command
    "/sdcard/x/cat /sdcard/y", "/data/local/tmp/input tap 1 1", 'am force-stop "spam.\\\nblocker"',
    'monkey -p "com.android.mess\\\naging" -c android.intent.category.LAUNCHER 1',
    "sleep 30; input tap 1 1", "rm -f /sdcard/x && input tap 1 1",
    "sleep 30; am force-stop com.tencent.mm", "am force-stop com.tencent.mm && monkey -p com.tencent.mm -c "
    "android.intent.category.LAUNCHER 1",
    # diagnostic output carries SMS notification text; "read-only" commands that can write files / start other things
    "dumpsys", "dumpsys notification", "dumpsys notification --noredact", "dumpsys activity",
    "dumpsys activity broadcasts", "dumpsys -t 5 notification", "gzip /sdcard/a", "gzip -d /sdcard/a.gz",
    "screencap /system/x.png", "screencap -p /sdcard/../data/x", "uiautomator runtest x.jar",
    "uiautomator dump /data/x", "uiautomator events",
]

#: commands check-in, Muse and idle photo sending really send today: blocking one = check-in breaks.
GOOD = [
    "input tap 540 1200", "input swipe 540 1850 540 300 500", "input keyevent KEYCODE_WAKEUP",
    "input keyevent KEYCODE_ENTER", "input keyevent KEYCODE_BACK", "input keyevent 120", "input keyevent 223",
    "input keyevent 26", "input keyevent 123 67 67", "input text 1234",
    "input text 'hi%sMuse,%scall%s10086%sor%ssee%stel:%slink;%s$5'",
    "am force-stop com.tencent.mm", "monkey -p com.tencent.mm -c android.intent.category.LAUNCHER 1",
    "monkey -p com.facebook.aura -c android.intent.category.LAUNCHER 1",
    "am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d file:///sdcard/Pictures/a/1.jpg",
    "svc power stayon true", "svc power stayon false", "settings put system accelerometer_rotation 0",
    "settings put system user_rotation 0", "settings get secure default_input_method",
    "ime enable com.android.inputmethod.latin/.LatinIME", "ime set com.android.inputmethod.latin/.LatinIME",
    "dumpsys window", "dumpsys window displays", "dumpsys power", "dumpsys battery",
    "dumpsys activity provider com.android.providers.media.module", "ip -f inet addr show wlan0",
    "ls -t /sdcard/Pictures/Screenshots | head -1", "ls /sdcard/DCIM/Screenshots 2>/dev/null",
    "stat -c %Y /sdcard/Pictures/Screenshots/a.png", "rm -f /sdcard/ui.xml", "uiautomator dump /sdcard/ui.xml",
    "cat /sdcard/ui.xml", "rm -f /sdcard/g.xml && uiautomator dump /sdcard/g.xml",
    "rm -f /data/local/tmp/s.png && screencap -p /data/local/tmp/s.png", "screencap | gzip -1", "screencap -p",
    "date -d @1700000000 '+%Y-%m-%d %H:%M:%S'; date -d @1 '+%Y'", "rm -rf /sdcard/Pictures/a; mkdir -p /sdcard/Pictures/a",
    "content query --uri content://media/external/images/media --projection _id:_data:datetaken:date_modified",
    "content delete --uri content://media/external/images/media --where \"_data LIKE '%/a/%'\"",
    "pm list packages", "getprop ro.product.model", phoneguard.CALL_PROBE,
    "dumpsys deviceidle", "dumpsys telephony.registry", "dumpsys activity activities",
]


@pytest.mark.parametrize("cmd", BAD)
def test_violation_samples_are_blocked(cmd):
    """Red if: any one gets through (changing the allowlist / command parsing)."""
    assert phoneguard.violation(cmd), cmd


@pytest.mark.parametrize("cmd", GOOD)
def test_commands_in_use_still_pass(cmd):
    """Red if: tightening the rules blocks a command check-in / Muse uses."""
    assert phoneguard.violation(cmd) == "", cmd


# ---------------- Adb.shell: block without sending; call gate ----------------

class Dev(adb_mod.Adb):
    """Fake phone: call gives call states in order, other commands are recorded."""

    def __init__(self, calls=(), focus="com.tencent.mm/.ui.LauncherUI", awake=True, locked=False):
        self.calls, self.sent, self.focus_name, self.awake, self.woken = list(calls), [], focus, awake, 0
        self.locked = locked

    def _run(self, *args):
        cmd = args[-1]
        if cmd == phoneguard.CALL_PROBE:
            state = self.calls.pop(0) if self.calls else 0
            return (1, "error: closed") if state is None else (0, f"    mCallState={state}\n    mCallState=0\n")
        self.sent.append(cmd)
        if cmd == "dumpsys power":
            return 0, "mWakefulness=Awake" if self.awake else "mWakefulness=Asleep"
        if cmd == "dumpsys window":
            if self.focus_name is None:
                return 0, "  mCurrentFocus=null"
            keyguard = "true" if self.locked else "false"
            return 0, f"  mCurrentFocus=Window{{1 u0 {self.focus_name}}}\n  isKeyguardShowing={keyguard}"
        return 0, ""

    def wake(self):
        self.woken += 1


@pytest.fixture(autouse=True)
def _fast(monkeypatch, tmp_path):
    monkeypatch.setenv("SLEEP_SCALE", "0")
    monkeypatch.setattr(adb_mod, "STATE", tmp_path)


def test_blocked_command_never_reaches_phone_and_is_recorded(tmp_path):
    """Red if: a violation is only recorded, not raised, or reached the phone before raising; typed text ends up in the violation log."""
    d = Dev()
    with pytest.raises(adb_mod.GuardViolation):
        d.shell("input text hunter2 && input keyevent 5")
    assert d.sent == []
    log = (tmp_path / "phone" / "violations.jsonl").read_text()
    assert "must be sent alone" in log and "hunter2" not in log


def test_tap_waits_for_call_to_end_then_continues():
    """Red if: taps during a call / gives up after waiting."""
    d = Dev(calls=[1, 1, 1, 0])
    d.shell("input tap 1 1")
    assert d.sent[-1] == "input tap 1 1" and d.woken == 0 and d.calls == []


def test_tap_rewakes_screen_after_call():
    d = Dev(calls=[1, 0], awake=False)
    d.shell("input tap 1 1")
    assert d.woken == 1 and d.sent[-1] == "input tap 1 1"


def test_call_that_never_ends_stops_the_step():
    """Red if: still presses after the timeout (maybe where the answer button is)."""
    d = Dev(calls=[1] * 40)
    with pytest.raises(adb_mod.CallInProgress):
        d.shell("input tap 1 1")
    assert d.sent == ["dumpsys window"]        # only read the foreground page, no tap
    assert len(d.calls) == 40 - 1 - adb_mod.CALL_WAIT_S // adb_mod.CALL_POLL_S


@pytest.mark.parametrize("focus", ["com.android.launcher3/.uioverrides.QuickstepLauncher",
                                   "com.android.dialer/.incall.InCallActivity", "NotificationShade"])
@pytest.mark.parametrize("cmd", ["input tap 1 1", "input swipe 1 1 2 2"])
def test_page_lost_after_call_stops_the_step(focus, cmd):
    """Red if: taps the old coordinates while on launcher / phone screen / lock screen."""
    d = Dev(calls=[2, 0], focus=focus)
    with pytest.raises(adb_mod.CallInProgress, match="page"):
        d.shell(cmd)
    assert cmd not in d.sent


QUOTED_PRESSES = ["input 'tap' 1 1", 'input "text" hi', "in\\put t\\ap 1 1", "input keyevent '66'",
                  "input keyevent 066", 'input "keyevent" KEYCODE_ENTER', "input touchscreen 'swipe' 1 1 2 2",
                  "input keyevent KEYCODE_BUTTON_A", "input keyevent 96", "input keyevent 62"]


@pytest.mark.parametrize("cmd", QUOTED_PRESSES)
def test_quoting_does_not_slip_past_the_phone_screen_check(cmd):
    """Red if: "tap / type / confirm key" is recognized on the raw string, so quotes or a leading zero tap on the dialer."""
    assert phoneguard.violation(cmd) == ""
    d = Dev(focus="com.android.dialer/.main.MainActivity")
    with pytest.raises(adb_mod.GuardViolation, match="phone / SMS screen"):
        d.shell(cmd)
    assert cmd not in d.sent


@pytest.mark.parametrize("cmd", ["input tap 1 1", "input text hi", "input keyevent 66"])
def test_no_tap_on_a_pulled_down_shade(cmd):
    """Red if: taps with the notification shade down and hits call-back on a missed call."""
    d = Dev(focus="NotificationShade")
    with pytest.raises(adb_mod.GuardViolation, match="notification shade"):
        d.shell(cmd)
    assert cmd not in d.sent


@pytest.mark.parametrize("cmd,locked", [("input swipe 1 9 1 1 500", True), ("input text 1234", True),
                                        ("input keyevent KEYCODE_ENTER", True), ("input swipe 1 1 1 9", False),
                                        ("input keyevent KEYCODE_BACK", False)])
def test_unlock_and_closing_the_shade_still_work(cmd, locked):
    """Red if: swipe / PIN entry on the lock screen (foreground also NotificationShade) is blocked and check-in can't unlock; the shade can't be closed."""
    d = Dev(focus="NotificationShade", locked=locked)
    d.shell(cmd)
    assert d.sent[-1] == cmd


def test_unreadable_front_page_never_taps():
    """Red if: an unreadable foreground is taken as not the phone screen and tapped."""
    d = Dev(focus=None)
    with pytest.raises(adb_mod.GuardViolation, match="cannot read the foreground"):
        d.shell("input tap 1 1")
    assert d.sent == ["dumpsys window"] * adb_mod.PAGE_TRIES


def test_page_switch_blink_is_retried():
    """Red if: gives up on reading null during a page switch and check-in fails for nothing."""
    class D(Dev):
        def _run(self, *args):
            r = super()._run(*args)
            if args[-1] == "dumpsys window":
                self.focus_name = "com.tencent.mm/.ui.LauncherUI"
            return r

    d = D(focus=None)
    d.shell("input tap 1 1")
    assert d.sent[-1] == "input tap 1 1"


def test_unknown_page_before_call_stops_the_step():
    """Red if: only the call screen was read while waiting for the call, then any page is tapped at the old coordinates."""
    class D(Dev):
        def _run(self, *args):
            r = super()._run(*args)
            if args[-1] == "dumpsys window":
                self.focus_name = "com.tencent.mm/.plugin.sns.ui.SnsUploadUI"
            return r

    d = D(calls=[1, 0], focus="com.android.dialer/.incall.InCallActivity")
    with pytest.raises(adb_mod.CallInProgress, match="page"):
        d.shell("input tap 1 1")
    assert "input tap 1 1" not in d.sent


def test_ring_that_starts_while_reading_the_page_is_waited_out():
    """Red if: it rings between the call check and reading the page, and the old coordinates are tapped (maybe on the answer button)."""
    class D(Dev):
        def _run(self, *args):
            r = super()._run(*args)
            if args[-1] == "dumpsys window" and len(self.sent) == 1:
                self.calls[:] = [1, 0, 0]
            return r

    d = D()
    d.shell("input tap 1 1")
    assert d.calls == [] and d.sent.count("input tap 1 1") == 1 and d.sent.index("input tap 1 1") > 1


def test_stuck_adb_does_not_hang_the_flow(monkeypatch):
    """Red if: the adb subprocess has no timeout and one hang stalls check-in."""
    seen = []

    def run(argv, **kw):
        seen.append(kw.get("timeout"))
        raise subprocess.TimeoutExpired(argv, kw.get("timeout"))

    monkeypatch.setattr(adb_mod.subprocess, "run", run)
    assert adb_mod.Adb()._run("shell", "x") == (124, "") and seen == [adb_mod.ADB_TIMEOUT_S]
    assert adb_mod.Adb().call_busy() is True


def test_call_wait_is_capped_by_the_clock(monkeypatch):
    """Red if: counting rounds with a slow probe waits several times longer."""
    now = iter(range(0, 10_000, adb_mod.CALL_WAIT_S + 1))
    monkeypatch.setattr(adb_mod.time, "monotonic", lambda: next(now))
    d = Dev(calls=[1] * 40)
    with pytest.raises(adb_mod.CallInProgress):
        d.shell("input tap 1 1")
    assert len(d.calls) == 40 - 2


@pytest.mark.parametrize("calls", [[1] * 40, [None] * 40])
def test_screen_can_always_be_turned_off(calls):
    """Red if: with a call / unreadable state even screen-off is blocked and the phone stays lit."""
    d = Dev(calls=calls)
    d.shell("input keyevent 223"), d.shell("input keyevent 26")
    assert d.sent == ["input keyevent 223", "input keyevent 26"]


@pytest.mark.parametrize("after", ["com.tencent.mm/.plugin.sns.ui.SnsUploadUI", ""])
def test_focus_changed_across_call_stops_the_step(after):
    """Red if: the page changed (or is unreadable) across the call and the old coordinates are still tapped."""
    class D(Dev):
        def _run(self, *args):
            r = super()._run(*args)
            if args[-1] == "dumpsys window":
                self.focus_name = after
            return r

    d = D(calls=[1, 0])
    with pytest.raises(adb_mod.CallInProgress, match="page"):
        d.shell("input tap 1 1")
    assert "input tap 1 1" not in d.sent


@pytest.mark.parametrize("focus", ["com.android.dialer/.main.MainActivity", "com.android.messaging/.ui.ConversationActivity",
                                   "com.android.contacts/.activities.PeopleActivity"])
@pytest.mark.parametrize("cmd", ["input tap 1 1", "input keyevent KEYCODE_ENTER", "input text hi", "input keyevent 66"])
def test_no_pressing_while_a_phone_app_is_in_front(focus, cmd):
    """Red if: idle on the dialer / SMS screen, one tap dials or sends."""
    d = Dev(focus=focus)
    with pytest.raises(adb_mod.GuardViolation, match="phone / SMS screen"):
        d.shell(cmd)
    assert cmd not in d.sent
    d.shell("input keyevent KEYCODE_BACK")     # backing out is allowed
    assert d.sent[-1] == "input keyevent KEYCODE_BACK"


def test_violation_log_masks_typed_text_however_it_is_quoted(tmp_path):
    """Red if: `input text` split by quotes / escapes bypasses masking and the PIN is written to disk."""
    for cmd in ("in'put' te\\xt 4821 ; input keyevent 5", 'input "text" 4821 && ls', "input text 4821 $x"):
        phoneguard.record(tmp_path, cmd, "x")
    assert "4821" not in (tmp_path / "phone" / "violations.jsonl").read_text()


def test_reading_commands_do_not_wait():
    d = Dev(calls=[1])
    d.shell("dumpsys power")
    assert d.calls == [1]                      # read-only commands don't ask for the call state


def test_unreadable_call_state_never_taps():
    """Red if: an unreadable call state is taken as idle and tapped (maybe on the answer button)."""
    d = Dev(calls=[None] * 40)
    with pytest.raises(adb_mod.CallInProgress):
        d.shell("input tap 1 1")
    assert d.sent == ["dumpsys window"]


def test_ring_again_during_settle_keeps_waiting():
    """Red if: it rings again during the seconds the call screen closes and it taps anyway."""
    d = Dev(calls=[1, 0, 1, 1, 0, 0])
    d.shell("input tap 1 1")
    assert d.calls == [] and d.sent[-1] == "input tap 1 1"


def test_end_ringing_call_is_one_command_and_reports_what_happened():
    """Red if: ringing check and key send are two round trips (state changes between), or reports sent without sending."""
    assert phoneguard.END_RINGING.index("mCallState=1") < phoneguard.END_RINGING.index("&& input keyevent")
    sent = []
    assert phoneguard.end_ringing_call(lambda cmd: sent.append(cmd) or "SENT\n") is True
    assert phoneguard.end_ringing_call(lambda cmd: "") is False
    assert sent == [phoneguard.END_RINGING]


@pytest.mark.parametrize("state,pressed", [(1, True), (0, False), (2, False)])
def test_end_ringing_shell_line_only_presses_when_ringing(state, pressed, tmp_path):
    """Red if: that shell line sends hang-up while not ringing (screen off / home, interrupting check-in). Run with local sh + fake dumpsys / input."""
    for name, body in (("dumpsys", f"echo '  mCallState=0'; echo '  mCallState={state}'"),
                       ("input", f"echo \"$@\" >> {tmp_path}/keys")):
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    r = subprocess.run(["/bin/sh", "-c", phoneguard.END_RINGING], capture_output=True, text=True,
                       env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    assert r.returncode == 0 and ("SENT" in r.stdout) is pressed and (tmp_path / "keys").exists() is pressed


def test_call_state_across_two_sims():
    assert phoneguard.parse_call_state("mCallState=0\nmCallState=1") == 1
    assert phoneguard.parse_call_state("mCallState=2\nmCallState=0") == 2
    assert phoneguard.parse_call_state("mCallState=0") == 0
    assert phoneguard.parse_call_state("error: device offline") is None
    for odd in ("mCallState=10", "mCallState=3", "mCallState=-1", "mCallState=0\nmCallState=x"):
        assert phoneguard.parse_call_state(odd) is None, odd


# ---------------- adb wrapper (what scripts / supervisor agents type bare) ----------------

@pytest.mark.parametrize("argv", [
    ["shell", "input", "keyevent", "5"], ["-s", "1.2.3.4:5555", "shell", "input keyevent 79"],
    ["exec-out", "content", "query", "--uri", "content://sms/inbox"], ["shell"], ["exec-in", "cat"],
    ["shell", "-T", "am", "start", "-a", "android.intent.action.CALL", "-d", "tel:1"],
])
def test_wrapper_blocks(argv, tmp_path, monkeypatch, capsys):
    """Red if: the wrapper misses a spelling (global flags / shell flags / split arguments)."""
    ran = []
    monkeypatch.setattr(guardadb, "real_adb", lambda env=None: "/x/adb")
    monkeypatch.setattr(guardadb.os, "execv", lambda *a: ran.append(a))
    monkeypatch.setattr(guardadb, "STATE", tmp_path)
    assert guardadb.main(argv) == guardadb.RC_BLOCKED
    assert ran == [] and "code gate" in capsys.readouterr().err


def test_wrapper_passes_through(monkeypatch):
    ran = []
    monkeypatch.setattr(guardadb, "real_adb", lambda env=None: "/x/adb")
    monkeypatch.setattr(guardadb.os, "execv", lambda path, argv: ran.append(argv))
    guardadb.main(["devices"])
    guardadb.main(["shell", "dumpsys", "power"])
    assert ran == [["/x/adb", "devices"], ["/x/adb", "shell", "dumpsys", "power"]]


def test_wrapper_never_resolves_to_itself(tmp_path):
    """Red if: PATH / ADB pointing back at the wrapper makes it call itself forever."""
    real = tmp_path / "adb"
    real.write_text("")
    real.chmod(0o755)
    wrapper = str(guardadb.GUARD_DIR / "adb")
    env = {"GIDEON_REAL_ADB": wrapper, "ADB": wrapper, "PATH": f"{guardadb.GUARD_DIR}:{tmp_path}"}
    assert guardadb.real_adb(env) == str(real)


def test_env_sh_puts_wrapper_first():
    text = (CHECKIN_PKG_DIR / "alex" / "_env.sh").read_text()
    assert 'export PATH="$APPDIR/guardbin:' in text and "GIDEON_REAL_ADB" in text
    assert (CHECKIN_PKG_DIR / "guardbin" / "adb").stat().st_mode & 0o111


# ---------------- static scan (blocks in the pre-push full run) ----------------

# files allowed to touch adb directly -> why it is safe. New call sites: go through `Adb.shell` / `phoneguard`, or state the reason here.
ADB_SITES = {
    "services/android_checkin/auto_checkin/autocheckin/adb.py": "shell() passes the gate; the rest is devices / connect / screencap",
    "services/android_checkin/auto_checkin/autocheckin/guardadb.py": "the wrapper itself, execs real adb only after the gate",
    "services/android_checkin/auto_checkin/autocheckin/alex_agent.py": "supervisor prompt; its adb goes through the guardbin wrapper",
    "services/android_checkin/auto_checkin/alex/_env.sh": "puts the wrapper first on PATH",
    "services/android_checkin/auto_checkin/alex/alex_phase1_py.sh": "screen off at wrap-up, PATH has the wrapper",
    "services/android_checkin/auto_checkin/alex/alex_phase2_py.sh": "screen off at wrap-up, PATH has the wrapper",
    "services/android_checkin/auto_checkin/monitor/power_watch.py": "fixed read-only dumpsys battery",
    "services/android_checkin/auto_checkin/monitor/usb_watch.sh": "fixed read-only dumpsys / cat + connect",
    "src/gideon/connectors/android.py": "fixed read-only pm list packages",
    "src/gideon/dev/catalog_collect.py": "description text in the capability catalog, runs no adb",
    "src/gideon/connectors/musechat.py": "subclasses Adb, replaces only _run; commands still go through Adb.shell",
    "src/gideon/phone/watch.py": "guard service: sends only fixed literals from phoneguard",
}
#: spellings that start adb directly (via Adb.shell / phone.shell do not count, those pass the gate).
_ADB_CALL = re.compile(r"""ADB_BIN|adb_bin\(|adb_path\(|\[\s*adb\s*,|\[\s*ADB\s*,|\[\s*["']adb["']\s*,|"\$\{?ADB\}?"|"""
                       r"""\badb\s+(?:-s\s+\S+\s+)?(?:shell|exec-out)\b|\._run\(\s*["'](?:shell|exec-out)["']""")
_DANGER = re.compile(
    r"android\.intent\.action\.(?:CALL|CALL_PRIVILEGED|DIAL|SENDTO)\b|KEYCODE_(?:CALL|ENDCALL|HEADSETHOOK|MEDIA_PLAY)|"
    r"keyevent\W+(?:\w+\W+){0,3}?(?:5|6|79|85|126|127)\b|\"key\"\s*:\s*\"?(?:5|6|79|85|126|127)\b|"
    r"service\s+call\s+(?:isms|phone)|\bcmd\s+phone\b|content\s+(?:insert|update|delete)\b[^\n]*content://(?:sms|mms)|"
    r"settings\s+put\s+(?:global|secure)|svc\s+data\b|SmsManager")


def _sources() -> "list[str]":
    out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "src", "services", "bin"], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout.split()
    skip = re.compile(r"(^|/)tests?/|(^|/)test_[^/]*\.py$|\.(md|png|jpg|raw|gz)$")
    return [p for p in out if not skip.search(p) and (ROOT / p).is_file()]


def _scan(rel: str, text: str) -> "list[str]":
    """Problems of this file: dangerous spellings (except the code gate itself), unregistered direct adb calls."""
    if rel.endswith("autocheckin/phoneguard.py"):       # the code gate itself: the rules spell these words out, and it starts no process
        return [f"{rel}: the code gate starts a process"] if re.search(r"\bsubprocess\b|os\.system|os\.exec", text) else []
    if rel.endswith(".py"):                             # the module docstring is not code
        text = re.sub(r'\A((?:[ \t]*#[^\n]*\n)*)""".*?"""', r"\1", text, flags=re.S)
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith(("#", "//")))
    bad = []
    if m := _DANGER.search(code):
        bad.append(f"{rel}: answer / dial / SMS spelling {m.group(0)!r}")
    if rel not in ADB_SITES and _ADB_CALL.search(code):
        bad.append(f"{rel}: direct adb call not registered (use Adb.shell or give a reason in ADB_SITES)")
    return bad


def test_repo_has_no_dial_or_sms_or_unregistered_adb_call():
    """Red if: dial / SMS / answer-key spellings appear in the repo, or a new adb call site bypasses the code gate."""
    problems = [p for rel in _sources() for p in _scan(rel, (ROOT / rel).read_text(errors="replace"))]
    assert problems == []
    assert {p for p in ADB_SITES if not (ROOT / p).is_file()} == set()


@pytest.mark.parametrize("snippet", [
    'run(["adb", "shell", "input", "tap"])', "adb shell input tap 1 1", "subprocess.run([ADB, 'shell', 'x'])",
    'self._run("shell", cmd)', 'phone.shell("input keyevent 5")', 'adb.keyevent("79")', '{"do": "keyevent", "key": "5"}',
    'x = "am start -a android.intent.action.CALL"', "SmsManager.getDefault()", "service call isms 1",
])
def test_scanner_catches_samples(snippet):
    """The scanner's own red check: a sample in an unregistered file must be reported."""
    assert _scan("src/gideon/new_thing.py", snippet), snippet
