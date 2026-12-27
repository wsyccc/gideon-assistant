+++
id = "android-checkin"
title = "Wandou / Wukong automatic check-in"
summary = "MI 6 over Wi-Fi ADB; autocheckin framework + one JSON per app; a cron gate schedules every 10 minutes, the flow runs deterministically and only calls the supervisor via the runner on failure; results pushed via Bark."
expert = "gideon-android"
paths = ["services/android_checkin/**"]
design = ["services/android_checkin/README.md", "docs/design/android-automation-design.md"]
tests = ["tests/test_connectors.py", "tests/test_deploy.py"]
+++
- ⛔ Before changing code read `services/android_checkin/AGENT.md` and `auto_checkin/AGENT.md` (gotchas + coordinates); back up before touching production.
- Runs on server; runtime data in `~/services/android-checkin/`; token / Bark / lock-screen PIN never enter the repo.
- Check-in: alex_agent runs the flow directly first and only calls the supervisor through `gideon.agents.runner` on failure; it self-checks the supervisor chain before starting, and if unavailable it alerts via Bark but still runs the flow.
- Supervisor permissions: supervise uses the runner `tools="device"` tier + `add_dirs` (docs / runtime data / adb dir); each tier's output tail is redacted into the alex log; after exit 42 run `svc power stayon true` first.
- Unlock / portrait: `unlock()` raises UnlockError if read-back is still locked (no retry, to avoid lockout cooldown); after wake/launch, read back rotation=0.
- Supervisor chain `SUPERVISOR_CHAIN=qwen→codex→claude`: tiers run in order; phase 1 checks for an existing post before switching tiers.
- usb_watch self-heal: on DOWN, `adb connect` first, then judge; real-cause wording; 6 h reminders; warning 30 minutes before a window opens. On macOS (no `timeout`) still connect; under bash 3.2 a `$VAR` followed by CJK text must be written `${VAR}`; down detection in `phone-offline-alert.md`.
- Posted-check: `moments_check` takes a read-only screenshot on the phone and reads it before a phase-1 rerun; posted = success, unknown = no repost + Bark. See knowledge note moments-live-check.
- The supervisor never writes the main tree: experience goes to `state/experience-notes.md`; after supervise, `quarantine_tree_writes` collects patches and restores the main tree.
- The phase-2 upload entry is recognized by page title (auto_checkin/AGENT.md #40).
- Code gate `phoneguard.py` / `guardbin/adb` (the sole entry to the MI 6): read `docs/design/phone-guard.md` before changing.
