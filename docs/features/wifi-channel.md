+++
id = "wifi-channel"
title = "Wi-Fi 2.4 GHz congestion monitor and automatic channel switching"
summary = "Every 2 minutes server records chanim/client counts from the main router + two AiMesh nodes; only repeated congestion within a window switches to the best of 1/6/11 (debounce, min gap, daily cap), then reads back and notifies the owner."
expert = "gideon-hosts"
paths = ["services/wifi_channel/**"]
design = ["docs/design/wifi-channel.md", "docs/design/wifi-channel-flow.md"]
tests = ["services/wifi_channel/test_watch.py", "services/wifi_channel/test_flow.py"]
+++
- Runs only on server; the router ssh key is in `~/services/wifi-channel/ssh.json` (not in the repo). `auto_switch` is on; set it to false to only push suggestions. Command literals must match the router's wifi-gate.sh whole-string allowlist; tests lock them.
- Remote commands are always `/bin/sh -c '…'` or a direct command, ⛔ never bare `sh` (on the router it is a Broadcom memory read/write tool); `check_remote_cmd` blocks it.
- After a write, only read back, never retry; persist `pending` before writing so a crash leads to a readback only. The main flow is the LangGraph graph `WifiFlow` (checked against the design doc mermaid); empty / partial scans stop at `scan_check`, unscored.
- Threshold / scoring changes directly affect the home Wi-Fi and the owner's phone: document the rationale; `config.json` is also a test fixture.
- Node client counts use fronthaul wlX.1; node health checks (x_Setting / br0 / flapping / channel ≠ main router) alert, and their command must be allowed by the router gate, otherwise they are silently skipped (see the design doc).
