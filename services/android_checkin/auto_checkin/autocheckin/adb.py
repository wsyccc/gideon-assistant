"""adb wrapper: jittered taps, screenshots, focus, wake (with portrait lock), cold start."""
import os
import random
import re
import shutil
import subprocess
import time
from pathlib import Path

from . import adbdoor, phoneguard

BASE = Path(__file__).resolve().parent.parent
# Runtime dir (state / screenshots / private env): outside the repo when deployed (~/services/android-checkin on
# server); the code dir BASE is read-only. Without AUTOCHECKIN_HOME it falls back to BASE (old layout / unit tests).
HOME = Path(os.environ.get("AUTOCHECKIN_HOME") or BASE)
# Paths can be overridden by env vars (unit tests isolate them into temp dirs)
SHOTS = Path(os.environ.get("AUTOCHECKIN_SHOTS") or (HOME / "shots"))
STATE = Path(os.environ.get("AUTOCHECKIN_STATE") or (HOME / "state"))
ADB_BIN = os.environ.get("ADB") or shutil.which("adb") or "adb"
# adb-over-wifi fallback target (ip:port), written by `autocheckin wifi-setup` while USB is connected;
# ensure_device falls back to it when USB drops. No file = no Wi-Fi configured, USB only.
WIFI_FILE = Path(os.environ.get("AUTOCHECKIN_WIFI_FILE") or (STATE / "adb_wifi.txt"))
# Lock-screen PIN (digits only) so wake() can unlock automatically. gitignored; never commit it (same rule as tokens).
LOCK_PIN_FILE = Path(os.environ.get("AUTOCHECKIN_PIN_FILE") or (STATE / "lock_pin.txt"))


def adb_exe() -> str:
    """This framework passes the code gate itself: machines with the door (adbdoor) installed call adb.real directly. Resolved every time (the door may be added / removed)."""
    return adbdoor.real_binary(ADB_BIN)


def SLEEP(sec: float) -> None:
    """Single entry point for all waits; SLEEP_SCALE scales them globally (for unit tests)."""
    time.sleep(sec * float(os.environ.get("SLEEP_SCALE", "1")))


class AdbError(RuntimeError):
    pass


class UnlockError(AdbError):
    """Unlock failed (still locked on read-back / bouncer never appeared): stop, never retry."""


class GuardViolation(AdbError):
    """The command hit the code gate (phoneguard): it never reached the phone."""


class CallInProgress(AdbError):
    """A call never ended, or the page did not come back after it: this step was not done."""


#: stopping on these screens after a call = the original page did not come back (launcher / phone screen / lock screen). ⛔ package name alone: WeChat's main screen is also LauncherUI
LOST_PAGE = re.compile(r"com\.android\.launcher3/|org\.lineageos\.trebuchet/|com\.android\.dialer/|"
                       r"com\.android\.incallui|com\.android\.server\.telecom|NotificationShade")
#: longest wait (seconds) when a call shows up before touching the screen, checked every CALL_POLL_S
CALL_WAIT_S = 60
CALL_POLL_S = 2
#: foreground page read before a tap can be empty while pages switch: max reads
PAGE_TRIES = 3
#: if it rings again after reading the page, go back and wait; max rounds
CLEAR_TRIES = 3
#: longest wait for one adb command (seconds); a stuck probe must not hang the check-in
ADB_TIMEOUT_S = 60


class Adb:
    """Real adb; unit tests subclass it as FakeAdb and replace shell/screencap/ok."""

    def _run(self, *args: str) -> "tuple[int, str]":
        try:
            r = subprocess.run([adb_exe(), *args], capture_output=True, text=True, timeout=ADB_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return 124, ""
        return r.returncode, (r.stdout or "") + (r.stderr or "")

    def _devices(self) -> "dict[str, str]":
        """{serial: state} for all adb devices (USB serials have no colon; Wi-Fi ones are ip:port)."""
        rc, out = self._run("devices")
        d = {}
        for line in out.splitlines()[1:]:
            p = line.split()
            if len(p) >= 2:
                d[p[0]] = p[1]
        return d

    def ok(self) -> bool:
        """ok only with exactly one online device: with several (USB + Wi-Fi) `adb shell` without -s is ambiguous,
        so first converge to a single device (see ensure_device)."""
        return len([s for s, st in self._devices().items() if st == "device"]) == 1

    def wifi_target(self) -> "str|None":
        """Read the persisted adb-over-wifi target ip:port; None if not configured (wifi-setup never ran)."""
        try:
            return WIFI_FILE.read_text().strip() or None
        except FileNotFoundError:
            return None

    def wlan_ip(self) -> "str|None":
        """Phone wlan0 IPv4 (needs a USB / Wi-Fi connection)."""
        import re
        m = re.search(r'inet (\d+\.\d+\.\d+\.\d+)', self.shell("ip -f inet addr show wlan0"))
        return m.group(1) if m else None

    def enable_wifi(self, port: int = 5555) -> "str|None":
        """Enable adb-over-wifi while USB is connected: read wlan0 IP + `adb tcpip <port>`, return ip:port
        (None if no IP). Afterwards `adb connect ip:port` works without USB. Writes no file (cli does)."""
        ip = self.wlan_ip()
        if not ip:
            return None
        self._run("tcpip", str(port))
        SLEEP(2)
        return f"{ip}:{port}"

    def _wake_mac_net(self) -> None:
        """Fix overnight drops: when a Mac host is in darkwake (screen off, low power) its Wi-Fi stack is half dead and
        adb-over-wifi cannot connect. -> background `caffeinate -u` declares user activity to bring the Mac fully
        awake, then `networksetup` ensures Wi-Fi is on. Non-blocking, fails silently (best effort).
        macOS only; a Linux server never sleeps."""
        import sys
        if sys.platform != "darwin":
            return
        try:
            subprocess.Popen(["caffeinate", "-u", "-t", "30"])   # declare user activity for 30 s in the background to wake the Mac
        except Exception:
            pass
        try:
            subprocess.run(["networksetup", "-setairportpower", self._wifi_iface(), "on"],
                           capture_output=True, timeout=15)
        except Exception:
            pass

    def _wifi_iface(self) -> str:
        """Mac Wi-Fi interface name (differs per machine) -> looked up dynamically; AUTOCHECKIN_WIFI_IFACE overrides; falls back to en0."""
        override = os.environ.get("AUTOCHECKIN_WIFI_IFACE")
        if override:
            return override
        try:
            import re
            out = subprocess.run(["networksetup", "-listallhardwareports"],
                                 capture_output=True, text=True, timeout=10).stdout
            m = re.search(r"Wi-Fi\s*\n\s*Device:\s*(\w+)", out)
            if m:
                return m.group(1)
        except Exception:
            pass
        return "en0"

    def ensure_device(self, tries: int = 4, wait: float = 2.0) -> bool:
        """Ensure exactly ONE online device. **USB first -> Wi-Fi fallback without USB -> otherwise False**.
        - start-server first (fixes false negatives after a daemon crash).
        - USB present: if a Wi-Fi connection is also attached, disconnect it to keep a single device.
        - No USB: try reconnect to rescue USB; still nothing -> `adb connect <wifi_target>` (needs wifi-setup).
        - **If Wi-Fi cannot connect, wake the Mac network stack (_wake_mac_net) and retry** (overnight darkwake).
        Returns False only when nothing works (-> preflight sends a Bark alert)."""
        self._run("start-server")
        woke_mac = False

        def _classify():
            devs = self._devices()
            usb = [s for s, st in devs.items() if st == "device" and ":" not in s]
            wifi = [s for s, st in devs.items() if st == "device" and ":" in s]
            return usb, wifi

        for _ in range(max(1, tries)):
            usb, wifi = _classify()
            if usb:
                for w in wifi:                     # USB first; disconnect extra Wi-Fi to converge to one device
                    self._run("disconnect", w)
                return True
            if wifi:
                return True                        # Wi-Fi only, single device, OK
            self._run("reconnect", "offline")      # no online device -> try to rescue USB first
            tgt = self.wifi_target()
            if tgt:                                # then try the Wi-Fi fallback
                self._run("connect", tgt)
                if not woke_mac:                   # Wi-Fi target unreachable -> wake the Mac network stack, retry next round
                    self._wake_mac_net()
                    woke_mac = True
                    SLEEP(3)                       # give the Mac network stack a moment
            SLEEP(wait)

        usb, wifi = _classify()
        if usb:
            for w in wifi:
                self._run("disconnect", w)
            return True
        return bool(wifi)

    def shell(self, cmd: str) -> str:
        why = phoneguard.violation(cmd)
        if why:
            phoneguard.record(STATE, cmd, why)
            raise GuardViolation(f"blocked by the code gate (mainland SIM receives only, never sends): {why}")
        if phoneguard.interactive(cmd) and not phoneguard.screen_off_only(cmd):
            why = self._clear_to_act(cmd)
            if why:
                phoneguard.record(STATE, cmd, why)
                raise GuardViolation(f"blocked by the code gate (mainland SIM receives only, never sends): {why}")
        rc, out = self._run("shell", cmd)
        return out

    def call_busy(self) -> bool:
        """Ringing / in a call, or unreadable = True: the screen must not be touched."""
        return phoneguard.parse_call_state(self._run("shell", phoneguard.CALL_PROBE)[1]) != phoneguard.IDLE

    def _page(self) -> str:
        """Component name of the foreground page (last part of mCurrentFocus); unreadable -> empty string."""
        line = self.focus()
        return line.split()[-1].rstrip("}") if line else ""

    def _front_page(self) -> str:
        """Like `_page`, but on an empty / null read during a page switch wait one second and retry; still nothing -> empty string."""
        for i in range(PAGE_TRIES):
            if i:
                SLEEP(1)
            page = self._page()
            if page and not page.endswith("=null"):
                return page
        return ""

    def _on_phone_ui(self, cmd: str) -> str:
        """On the phone / SMS screen, with the notification shade down or the foreground unreadable: no tap, swipe, typing or confirm (one press can dial or send)."""
        if not phoneguard.presses_screen(cmd):
            return ""
        page = self._front_page()
        if not page:
            return "cannot read the foreground page, not tapping"
        if phoneguard.TELEPHONY_UI.search(page):
            return "the foreground is the phone / SMS screen, no tapping"
        # on the lock screen the foreground is also NotificationShade (swipe up and PIN entry must pass)
        if "NotificationShade" in page and phoneguard.taps_or_types(cmd) and not self.is_locked():
            return "the notification shade is pulled down, not tapping (tapping a missed call calls back)"
        return ""

    def _clear_to_act(self, cmd: str) -> str:
        """Call gate + page check; if it rings again while reading the page, go back and wait. -> the reason for blocking."""
        for _ in range(CLEAR_TRIES):
            self._wait_call(cmd)
            why = self._on_phone_ui(cmd)
            if not phoneguard.presses_screen(cmd) or not self.call_busy():
                return why
        raise CallInProgress("calls keep interrupting, this step was not done")

    _resuming = False          # restoring the page after a call (another call during those steps just stops, no nesting)

    def _wait_call(self, cmd: str) -> None:
        """Call gate: no touching the screen unless idle, waiting up to CALL_WAIT_S; after a wait re-check the page (screen awake and unlocked, tapped page still there) before going on.
        Hanging up belongs to the guard service; here only wait, do not queue behind it."""
        if not self.call_busy():
            return
        if self._resuming:
            raise CallInProgress("another call while restoring the page, this step was not done")
        before = self._page()                  # usually still the original page (calls go through the blocker app first, its screen may not appear)
        if LOST_PAGE.search(before):
            before = ""
        end = time.monotonic() + CALL_WAIT_S   # probing can be slow too, cap by the clock
        for _ in range(CALL_WAIT_S // CALL_POLL_S):
            SLEEP(CALL_POLL_S)
            if not self.call_busy():
                SLEEP(CALL_POLL_S)             # wait for the call screen to close
                if not self.call_busy():       # confirm once more before acting; ringing again = keep waiting
                    break
            if time.monotonic() > end:
                raise CallInProgress(f"the call did not end in {CALL_WAIT_S} s (or the state is unreadable), this step was not done")
        else:
            raise CallInProgress(f"the call did not end in {CALL_WAIT_S} s (or the state is unreadable), this step was not done")
        self._resuming = True
        try:
            if "mWakefulness=Awake" not in self.shell("dumpsys power") or self.is_locked():
                self.wake()                    # the screen may have slept / locked after the call screen closed
            if phoneguard.presses_screen(cmd):
                # before empty = the page before the call is unknown (only the call screen / launcher was read), do not tap the old coordinates
                if not before or self._front_page() != before:
                    raise CallInProgress("after the call the original page did not come back, this step was not done")
        finally:
            self._resuming = False

    def tap(self, x: int, y: int) -> None:
        """+/-4 px random offset + 0.2-0.6 s random pre-delay (look human)."""
        dx, dy = random.randint(-4, 4), random.randint(-4, 4)
        SLEEP(random.uniform(0.2, 0.6))
        self.shell(f"input tap {x + dx} {y + dy}")

    def tap2(self, x: int, y: int) -> None:
        """Tab-like controls sometimes ignore the first tap; tabs are idempotent, so a double tap is harmless."""
        self.tap(x, y)
        SLEEP(1.2)
        self.tap(x, y)

    def keyevent(self, key: str) -> None:
        self.shell(f"input keyevent {key}")

    def focus(self) -> str:
        out = self.shell("dumpsys window")
        for line in out.splitlines():
            if "mCurrentFocus" in line:
                return line.strip()
        return ""

    def screencap(self, path: Path) -> None:
        r = subprocess.run([adb_exe(), "exec-out", "screencap", "-p"], capture_output=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(r.stdout)

    def screen(self):
        """Current screen pixels (autocheckin.screen.Screen), analysed in memory only, never saved (keeps the gallery clean).
        A raw 8 MB frame takes 4 s+ over Wi-Fi, so gzip -1 on the phone (~1.3 MB / 1.3 s); fall back to raw without gzip.
        Raises AdbError when unreadable; callers treat that as "cannot tell"."""
        import gzip
        import zlib
        from .screen import Screen
        r = subprocess.run([adb_exe(), "exec-out", "screencap | gzip -1"], capture_output=True)
        try:
            data = gzip.decompress(r.stdout)
        except (OSError, EOFError, zlib.error):
            data = b""
        if not data:                       # no gzip (empty stdout) / broken stream -> fall back to raw
            data = subprocess.run([adb_exe(), "exec-out", "screencap"], capture_output=True).stdout
        try:
            return Screen.from_raw(data)
        except ValueError as e:
            raise AdbError(f"screencap returned no pixels: {e}") from e

    def title(self) -> str:
        """Native title-bar text of Wandou's WebViewActivity (tv_title_web is readable by uiautomator; the WebView
        content is not). Empty string when not on such a page / unreadable."""
        import re
        m = re.search(r'text="([^"]*)"[^>]*?resource-id="[^"]*:id/tv_title_web"', self.dump_ui())
        return m.group(1) if m else ""

    def lock_pin(self) -> "str|None":
        """Read the lock-screen PIN (state/lock_pin.txt); None if absent (= no lock-screen password, nothing to unlock)."""
        try:
            return LOCK_PIN_FILE.read_text().strip() or None
        except FileNotFoundError:
            return None

    def is_locked(self) -> bool:
        out = self.shell("dumpsys window")
        return "mDreamingLockscreen=true" in out or "isKeyguardShowing=true" in out

    def _bouncer_up(self) -> bool:
        """The password field (passwordEntry) is visible = bouncer is ready for input."""
        return self.find_id("passwordEntry") is not None

    def unlock(self) -> None:
        """If locked and a PIN is configured: slow swipe up to raise the bouncer -> wait for the password field -> type
        the PIN -> Enter -> read back whether it really unlocked. No PIN / not locked -> no-op.
        **On failure raise UnlockError; ⛔ never retry blindly** (wrong PINs trigger a lockout cooldown).
        Root cause from a controlled experiment: a 540,1600->500 swipe of only 200 ms raised the bouncer ~3% and was
        cancelled; it needs start y>=1850, end ~300 and >=500 ms to reach PRIMARY_BOUNCER.
        If the password field does not appear, swipe at most once more, then stop without typing the PIN."""
        pin = self.lock_pin()
        if not pin or not self.is_locked():
            return
        up = False
        for _ in range(2):                      # at most two swipes (the second only if the password field did not appear)
            self.swipe(540, 1850, 540, 300, 500)
            SLEEP(1.2)
            if self._bouncer_up():
                up = True
                break
        if not up:
            raise UnlockError("unlock failed: password field (passwordEntry) did not appear after two swipes; PIN not typed")
        self.shell(f"input text {pin}")
        self.shell("input keyevent KEYCODE_ENTER")
        for _ in range(4):                      # read back: wait up to ~4 s for the keyguard to go away
            SLEEP(1)
            if not self.is_locked():
                return
        raise UnlockError("unlock failed: still locked after PIN + Enter; stopped without retry (avoid lockout cooldown)")

    def can_unlock(self) -> "tuple[bool, str]":
        """Preflight unlockability check (does not touch the screen): locked + no PIN = cannot unlock."""
        if self.is_locked() and not self.lock_pin():
            return False, "手机在锁屏但没配 lock_pin.txt"   # reason goes into the owner's notification (Chinese by design)
        return True, ""

    def rotation(self) -> "int|None":
        """Current display rotation 0..3 (0 = portrait); None if unreadable."""
        import re
        out = self.shell("dumpsys window displays")
        for pat in (r"mCurrentRotation=(?:ROTATION_)?(\d+)", r"mRotation=(?:ROTATION_)?(\d+)",
                    r"\brotation=(\d+)"):
            m = re.search(pat, out)
            if m:
                v = int(m.group(1))
                return v // 90 if v >= 90 else v
        return None

    def lock_portrait(self) -> None:
        """Disable auto-rotate + force portrait, read back rotation=0, else raise AdbError. monkey teardown / manual use
        writes accelerometer_rotation back to 1, so setting it once at the start is not enough."""
        self.shell("settings put system accelerometer_rotation 0")
        self.shell("settings put system user_rotation 0")
        SLEEP(1)
        r = self.rotation()
        if r != 0:
            raise AdbError(f"portrait lock failed: rotation={r} (expected 0)")

    def require_portrait(self) -> None:
        """Read back rotation before key taps; if not portrait, re-lock once and re-read; still wrong -> raise, never tap portrait coordinates blindly."""
        if self.rotation() == 0:
            return
        self.lock_portrait()

    def wake(self) -> None:
        """Wake + unlock (types the PIN if configured; raises UnlockError on failure) + stay awake in all power modes + portrait lock (read back)."""
        # The phone is normally on adb-over-wifi without USB; `stayon usb` would not keep it awake and long flows would
        # Doze midway. `true` covers all power modes; the finally block still calls release_stayon().
        self.shell("svc power stayon true")
        self.shell("input keyevent KEYCODE_WAKEUP")
        SLEEP(1)
        self.unlock()                          # auto-unlock when a PIN is configured; raises on failure
        self.lock_portrait()
        SLEEP(0.5)
        if "mWakefulness=Awake" not in self.shell("dumpsys power"):
            raise AdbError("screen wake failed")

    def launch(self, pkg: str, wait: float = 8) -> None:
        """Cold start: force-stop so every run enters from the home page in a known state. monkey teardown calls
        thawRotation (accelerometer_rotation=1), so re-lock portrait after launch and read it back."""
        self.shell(f"am force-stop {pkg}")
        SLEEP(2)
        self.shell(f"monkey -p {pkg} -c android.intent.category.LAUNCHER 1")
        SLEEP(wait)
        self.lock_portrait()

    # Screenshot dir depends on the ROM: LineageOS/AOSP=Pictures/Screenshots; Xiaomi/MIUI=DCIM/Screenshots
    SCREENSHOT_DIRS = ["/sdcard/Pictures/Screenshots", "/sdcard/DCIM/Screenshots"]

    def screenshot_dir(self) -> str:
        """Return the screenshot dir that actually exists on the phone (first one ls accepts)."""
        for d in self.SCREENSHOT_DIRS:
            out = self.shell(f"ls {d} 2>/dev/null")
            if "No such file" not in out and out.strip():
                return d
        return self.SCREENSHOT_DIRS[0]

    def newest_screenshot(self) -> "tuple[str, int]":
        """Return the newest gallery screenshot (file name, mtime epoch); epoch=-1 if the time is unreadable."""
        d = self.screenshot_dir()
        name = self.shell(f"ls -t {d} | head -1").strip()
        out = self.shell(f"stat -c %Y {d}/{name}").strip()
        try:
            return name, int(out)
        except ValueError:
            return name, -1

    def dump_ui(self) -> str:
        # Delete the old file first: if dump fails (WebView busy / idle timeout) cat would read the previous xml,
        # and a stale title would make open_page mistake the previous page for the current one
        self.shell("rm -f /sdcard/ui.xml")
        self.shell("uiautomator dump /sdcard/ui.xml")
        return self.shell("cat /sdcard/ui.xml")

    def find_text(self, text: str, exact: bool = True) -> "tuple[int, int]|None":
        """Locate a control's center by its text (more robust than fixed coordinates when layouts drift). None if not found."""
        import re
        xml = self.dump_ui()
        for m in re.finditer(
                r'text="([^"]*)"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml):
            t = m.group(1)
            if (t == text) if exact else (text and text in t):
                x1, y1, x2, y2 = (int(g) for g in m.groups()[1:])
                if x2 <= x1 or y2 <= y1:
                    # zero area = off screen (X5 WebView buttons not scrolled into view dump as [0,0][0,0]); tapping would hit the corner
                    continue
                return (x1 + x2) // 2, (y1 + y2) // 2
        return None

    def find_id(self, rid_suffix: str) -> "tuple[int, int]|None":
        """Locate a control's center by resource-id (suffix match). Use for image buttons with an id but no text
        (e.g. Wukong's ad close button id=img_cancel: find_text misses it, find_id works)."""
        import re
        xml = self.dump_ui()
        for m in re.finditer(
                r'resource-id="([^"]*)"[^>]*?bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml):
            if m.group(1).endswith(rid_suffix):
                x1, y1, x2, y2 = (int(g) for g in m.groups()[1:])
                return (x1 + x2) // 2, (y1 + y2) // 2
        return None

    def back(self) -> None:
        self.shell("input keyevent KEYCODE_BACK")

    def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 400) -> None:
        self.shell(f"input swipe {x1} {y1} {x2} {y2} {ms}")

    def release_stayon(self) -> None:
        """Release the stay-awake lock set by wake() (svc power stayon false), restoring the system screen timeout.
        Does not turn the screen off. Call it on success, failure and abort alike, or the screen never sleeps."""
        self.shell("svc power stayon false")

    def sleep_screen(self) -> None:
        """Turn the screen off after a successful run: release the stay-awake lock first (otherwise it wakes right back),
        then KEYCODE_SLEEP, and **verify** it really slept -- sending 223 is not proof. If still Awake, send
        KEYCODE_POWER (26) (the screen is on, so 26 always turns it off).
        Success only; on failure just release_stayon and leave the screen on for the supervisor (an off screen
        captures all black)."""
        self.release_stayon()
        self.shell("input keyevent 223")   # KEYCODE_SLEEP
        SLEEP(1.2)
        if "mWakefulness=Awake" not in self.shell("dumpsys power"):
            return                          # already asleep
        self.shell("input keyevent 26")     # 223 ignored -> POWER key as fallback
