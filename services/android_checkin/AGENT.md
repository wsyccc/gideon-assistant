# services/android_checkin — Android device automation workspace (index · required reading)

> **This is the agent index: what this workspace does, how to use it, and where the details are.**
> Before doing anything in this directory, **read this file in full**, then read only the sub-docs that matter for
> **this** change -- don't read every sub-doc, and don't retry from stale memory things we already solved.
>
> **Two hard gates** (`auto_checkin/.claude/hooks/require-android-agent-read.py`, triggered when editing non-doc files here):
> 1. **Read AGENT.md (this file)** -- Write/Edit of code here without it -> exit 2.
> 2. **Before writing code also read [REVIEW_GUIDE.md](REVIEW_GUIDE.md)** -- how to write and which docs to update.
> Editing docs themselves (AGENT.md / REVIEW_GUIDE.md / anything under docs/) is never gated.

---

## Device and environment (fixed facts)

- **Phone**: **MI 6 (sagit), LineageOS 22.2 / Android 15**, **1080x1920**, density 480. **Everyday ADB uses the normal
  shell; temporary `adb root` is supported but must be followed by `adb unroot`.** Connected over USB or Wi-Fi.
  (Why this phone: LineageOS has **no Google Photopicker**; GET_CONTENT goes `com.android.documentsui` -> Gallery
  (gallery3d), which **accepts injected taps** -- this solved the old phone's "photo picker ignores injected touches"
  dead end on the Wandou upload.)
  The old Redmi (1080x2400 / Android 16) is retired; coordinates are **per device per resolution**, re-record all of
  them when the device changes.
- **adb may not be on the default PATH**: the wrappers set `ADB` / `PATH` in `alex/_env.sh`.
- Coordinates belong to **this phone at this resolution**; a new device or resolution means re-recording all of them.

## Sub-doc index (read on demand)

| Task | Read | What it is |
|---|---|---|
| **Write / change any code here** | **[REVIEW_GUIDE.md](REVIEW_GUIDE.md)** (hard gate) | coding rules, requirements, docs to update afterwards |
| Any real-device adb automation | [docs/adb-toolbox.md](docs/adb-toolbox.md) | cold start / wake / screen-off / three locator strategies / ad popups / WeChat / WebView patterns + common pitfalls |
| Push a notification to the iPhone | [docs/bark.md](docs/bark.md) | how Bark is called on the LAN |
| Wukong / Wandou Moments check-in | [auto_checkin/AGENT.md](auto_checkin/AGENT.md) | full coordinate library + pitfalls + scheduling + architecture |

## Features

### auto_checkin/ -- Wukong & Wandou Moments check-in automation
Weekly: share the poster from the app -> post to WeChat Moments -> screenshot after a delay -> upload back in the app
to earn points. One Python framework + one JSON config per app (coordinates + flow steps + schedule window); a
supervisor agent with a model fallback chain; scheduled runs; results pushed to the iPhone via Bark. Details in
[auto_checkin/AGENT.md](auto_checkin/AGENT.md).
- Device monitoring: `monitor/usb_watch.sh` checks ADB connectivity, power and battery every 5 minutes;
  `monitor/power_watch.py` sends Bark alerts on power loss, recovery and low battery, so a drained phone is noticed
  before a check-in is missed.
- Fixed Wi-Fi ADB on port 5555 is configured to start at boot (see docs/adb-toolbox.md).

## Working discipline (standard moves)

1. **Read this index first -> then the sub-docs relevant to this task** (otherwise the hook blocks you, or you repeat old mistakes).
2. **Before writing code -> read [REVIEW_GUIDE.md](REVIEW_GUIDE.md)** (second hard gate).
3. Tap misses / wrong focus -> look at the live screenshot + the known-coordinate tables -> `uiautomator dump` for the
   real bounds; prefer tap_text / find_id, and don't use fixed coordinates for entries that drift (see docs/adb-toolbox.md).
4. **Never repeat a publish / upload action** (it would post to Moments twice / claim rewards twice); on failure first
   check whether it already succeeded.
5. **After writing, record new coordinates / pitfalls / features in the right doc** (sub AGENT.md / this index /
   docs/) so the next run is easier (see REVIEW_GUIDE).
6. Touch only the apps relevant to the task; all operations go through adb; portrait orientation is locked by the scripts -- don't change it.
- The SIM is receive-only: `adb shell` passes a code gate (`autocheckin/phoneguard.py`; dialling / sending SMS / the answer key / reading SMS are all blocked,
  and logged to `state/phone/violations.jsonl`); before touching the UI it waits out an incoming call. Bare `adb` goes through the `guardbin/adb` shell. Spec: `docs/design/phone-guard.md`.
- **The only way to the MI 6** = `auto_checkin/guardbin/adb` (server): bare `adb` (absolute paths included) in a session / over ssh is refused by the door, ⛔ never call `adb.real` directly.
