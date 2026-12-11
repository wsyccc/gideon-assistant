# adb real-device automation toolbox (general reference)

> Read this before any Android adb automation. Linked from `services/android_checkin/AGENT.md` (index).
> These are **cross-project** patterns and pitfalls; project-specific coordinates / flows live in each sub AGENT.md.

## Launching apps and the screen

- **Cold start**: `adb shell monkey -p <pkg> -c android.intent.category.LAUNCHER 1`.
  **Main activities are usually not exported**, so `am start` throws SecurityException; always cold-start with monkey.
- **force-stop before monkey** -> always enter from the home page with a known state.
- **Wake + stay awake + lock portrait** (before every run, otherwise taps land on a dark screen / landscape coordinates are all wrong):
  ```
  adb shell svc power stayon true  # required over Wi-Fi adb / without USB too
  adb shell input keyevent KEYCODE_WAKEUP
  adb shell settings put system accelerometer_rotation 0
  adb shell settings put system user_rotation 0
  ```
- **Checkpoints**: after each key step, `adb shell dumpsys window | grep mCurrentFocus` to confirm the expected
  Activity; if wrong, stop / fall back.
- **Screen off at the end** (required on success, otherwise the `stayon true` wake lock is never released):
  ```
  adb shell svc power stayon false   # release the wake lock first, or SLEEP is immediately undone
  adb shell input keyevent 223       # KEYCODE_SLEEP
  sleep 1                            # verify it really slept; sending 223 is not proof
  adb shell dumpsys power | grep -q "mWakefulness=Awake" && adb shell input keyevent 26  # still awake -> POWER
  ```
  **Only on success**; after a failure leave it on -- diagnosis needs a lit-screen `screencap` (an off screen
  captures all black). `adb.sleep_screen()` implements this check + POWER fallback; the supervisor wrappers match it.
- **USB enumeration drops after long periods (root cause unknown)**: left charging for a long time, adb can drop
  completely; `reconnect` / `kill-server` don't help, only a physical replug. Cable, auth timeout, Mac sleep, Doze
  (`deviceidle` stays ACTIVE while charging) and reboots are ruled out. Don't blame power saving;
  `monitor/usb_watch.sh` is collecting evidence.

## Tapping and locating (three strategies, by stability)

1. **tap_text (button text)** = uiautomator dump, find the control with `text=="..."`, tap its center. **Survives
   layout drift**; first choice. `adb shell uiautomator dump /sdcard/ui.xml && adb shell cat /sdcard/ui.xml`.
2. **find_id (resource-id)** = find the control whose `resource-id` ends with a match. **Use for image buttons that
   have an id but no text** (e.g. Wukong's ad close button `img_cancel` is an image; find_text misses it, find_id works).
3. **Fixed-coordinate fallback** = only when neither works (pure images, inside WebViews).
- **Look human**: +/-4 px random offset per tap + 0.2-0.6 s random pre-delay; avoid a regular rhythm.
- **Tab-like controls often ignore the first tap** -> double-tap (tabs are idempotent, so no side effects).

## Cold-start ad popups (the biggest pitfall; almost every education app has them, often "limited per day")

- **Native popups** (e.g. Wukong): the close button has a `resource-id` (`img_cancel`) -> detect with find_id;
  **`KEYCODE_BACK` is the most reliable way to close** (tapping the X often fails due to anti-mistap delay) and it
  does not exit the app.
- **Delayed popups**: 8 s after cold start the popup may not be up yet -> wait a few more seconds (wait_appear) before
  closing, otherwise tap_text may hit the ad image under the popup and jump away (to the ad / system gallery).
- **WebView popups** (e.g. Wandou): drawn inside the WebView, **invisible to uiautomator** -> code can't detect them,
  and a blind BACK is risky (exits the app when there is no popup) -> only a human / agent can **visually** dismiss
  them from a screenshot (or pixel recognition, see `screen.py`).
- **Daily limit**: on repeated cold starts the same day, the ad may only show the first time -> "no popup" during
  back-to-back runs is normal, **which is also why "can we close it when it does appear" is hardest to verify** (test
  on the first open of the day).

## WeChat automation notes

- **The Moments Activity is not exported**: `am start ...SnsTimeLineUI` throws SecurityException -> navigate WeChat
  home -> bottom tab 「发现」 (Discover) -> 「朋友圈」 (Moments) (SnsTimelineUI / ImproveSnsTimelineUI).
- Posting: share lands on SnsUploadUI -> tap the caption box -> `input keyevent 279` (paste clipboard) -> tap 「发表」 (Publish).
- **System screenshot** `adb shell input keyevent 120`. **The save location depends on the ROM**: LineageOS/AOSP =
  `/sdcard/Pictures/Screenshots/`, Xiaomi/MIUI = `/sdcard/DCIM/Screenshots/` (`adb.screenshot_dir()` probes both;
  don't hard-code when changing ROM). File name formats differ too, but `ls -t` newest-first is format independent.
  **Pick the image by file mtime** (`ls -t` + `stat -c %Y` within 180 s), never blindly the first gallery cell.

## Diagnostic screenshots are never saved on the phone (they pollute the gallery)

- Diagnose with **`adb exec-out screencap -p > <local path>`** (stdout only, never in the phone gallery).
- **Never `adb shell screencap -p /sdcard/xxx.png`**: MediaStore indexes the file as the newest image, pushing the real
  screenshot down, possibly clearing the picker's selection and swallowing taps. Never add / delete gallery files in
  the middle of a picking flow.

## WebView (Tencent X5 etc.)

- Slow to load, wait generously (10 s+); uiautomator often misses WebView text -> inner buttons mostly use fixed
  coordinates + human fallback.
- Google Photopicker (system picker) is a Compose multi-select: tapping a thumbnail checks it and a 「完成」 (Done) button
  appears in the bottom bar; verify the selection by content-desc 「照片拍摄于 <time>」 (photo taken at <time>), never trust the grid position.

## Wi-Fi ADB that survives reboots on the MI 6 (verified)

- The phone runs LineageOS 22.2 / Android 15 (SDK 35). `ro.debuggable=1`, so temporary `adb root` works; afterwards
  `adb unroot` and use the normal shell day to day; `ro.adb.secure=1` keeps authorization checks.
- Plain `adb tcpip 5555` only sets a temporary port that is lost on reboot. When no temporary port is set, adbd reads
  `persist.adb.tcp.port`; it was written via temporary root, then normal privileges were restored.
- Commands: `adb -s <MI6 connection> root`, reconnect, `adb -s <MI6 connection> shell setprop persist.adb.tcp.port
  5555`, then `adb -s <MI6 connection> unroot`. Do not change `ro.adb.secure` or clear existing authorizations.
- Verified by a real reboot: boot_id changed, `sys.boot_completed=1`, and the host connected to `<phone-ip>:5555` and
  ran a shell (UID 2000) without rerunning tcpip / wifi-setup; with only the Wi-Fi transport online,
  `preflight wukong phase2` passed.
- Android's native TLS "Wireless debugging" toggle is a different mechanism; fixed port 5555 started on its own while
  that toggle was off. Do not claim the native toggle auto-starts at boot.
- `state/adb_wifi.txt` holds the target `<phone-ip>:5555`; a DHCP address change still requires updating it.
- References: [LineageOS 22.2 adbd main.cpp](https://github.com/LineageOS/android_packages_modules_adb/blob/lineage-22.2/daemon/main.cpp),
  [AdbService](https://github.com/LineageOS/android_frameworks_base/blob/lineage-22.2/services/core/java/com/android/server/adb/AdbService.java).
  The normal shell cannot read some persist / service properties, so an empty getprop does not mean the property is unset.
