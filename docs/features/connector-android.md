+++
id = "connector-android"
title = "Android connector"
summary = "Connection-state readings for the check-in phone (MI 6); handler skeleton in the connector-base card. The check-in automation itself is in the android-checkin card."
expert = "gideon-android"
paths = ["src/gideon/connectors/android.py", "src/gideon/node/android_status.py"]
design = ["docs/design/deployment-hosts.md", "docs/generated/capabilities.md"]
tests = ["tests/test_connectors.py"]
+++
- `checkin_status`: check-in runs on server; reads only server-local `~/services/android-checkin/state` + `crontab -l` (line suffix `# gideon:android-checkin-gate/usbwatch`); a missing tag is reported as `missing_cron_tags`. ⛔ No ssh to rusty, no launchd. runs_on is server only.
- `android.py` / `node/android_status.py`: read phone connection / battery state over ADB, read-only; write operations (actual check-in taps) live in
  `services/android_checkin/**` (see the `android-checkin` card), not here.
- `adb_packages`: direct local Wi-Fi ADB (no SSH) running `pm list packages`, used only by the expert capability-catalog
  collector to tell whether a check-in app is installed (see the `catalog` card). ⛔ Not a capability.
- Protocol / handler signature / node script constraints are in the `connector-base` card; not repeated here.
