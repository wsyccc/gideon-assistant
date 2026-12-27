+++
id = "phone-guard"
title = "Mainland SIM receive only (hang up calls / push SMS and calls to Alex / code gate)"
summary = "MI 6 mainland SIM: resident phone-guard on server hangs up calls and pushes new SMS text and caller judgement via Elsa to Alex only; every adb shell passes a code gate, dialling / sending SMS / answering are blocked."
expert = "gideon-android"
paths = ["src/gideon/phone/**", "services/phone_guard/**", "tests/test_phone_guard.py", "tests/test_phone_watch.py", "tests/test_adb_door.py"]
design = ["docs/design/phone-guard.md"]
tests = ["tests/test_phone_guard.py", "tests/test_phone_watch.py", "tests/test_adb_door.py"]
+++
- ⛔ Receive only: no answering, dialling or replying to SMS; `KEYCODE_ENDCALL` only in `phoneguard.end_ringing_call` (after confirming ringing).
- ⛔ SMS text never enters a model or the guard service's disk: the push process turns off the plain-language rewrite (`GIDEON_PLAIN=off`).
- New `adb` call sites must be registered in `tests/test_phone_guard.py::ADB_SITES`, else the full suite goes red.
- Sole entry to the MI 6 = `guardbin/adb`; bare `adb` in sessions is refused by the door installed by `autocheckin/adbdoor.py` (server, manual "Sole entry").
- SpamBlocker's config belongs to Alex; code only reads its rejections from the system call log.
