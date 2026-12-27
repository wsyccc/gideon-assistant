+++
id = "host-disk-guard"
title = "Remount a dropped external disk on friday and alert"
summary = "friday launchd checks /Volumes/Models by volume UUID every 2 minutes; if unmounted, one diskutil mount, then scratch.probe read/write readback; after 2 failed ticks one DM to Alex, one more on recovery; ⛔ no format / repair / eject."
expert = "gideon-hosts"
paths = ["services/disk_guard/**"]
design = ["docs/design/host-disk-guard.md", "docs/design/scratch.md"]
tests = ["services/disk_guard/test_guard.py"]
+++
- Runs on friday only (`host` in `config.json`; other machines skip); graph `DiskGuard` (load → observe → mount → verify → settle → notify), mermaid in the design doc checked against code.
- ⛔ Only `diskutil info -plist <device>` and `diskutil mount <configured UUID>` (`check_argv`, both real and fake runners); wrong disk / read-only / unplugged / diskutil stuck only alerts; ⛔ no eject drill on the real disk, tests use fake plists.
- Readback uses `scratch.probe` (same rule as `scratch.gate`: disk gone, dispatch stops; back, resumes); mount point from friday `scratch_root`, UUID / thresholds in `config.json`.
- Notification class `host.overheat` (machine DM class, reused); pending is persisted before pushing; certain failure retries with a new `request_id`, unknown with the same id; bad disk exits 0 (handled and alerted), service-health only reports when the guard itself cannot start.
- diskutil can hang (diskarbitrationd U state): every call has a hard timeout, unkillable ones are not waited for.
