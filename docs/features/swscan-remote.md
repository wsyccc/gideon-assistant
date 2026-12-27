+++
id = "swscan-remote"
title = "swscan remote read-only inventory (friday / ubuntu4 / NAS / HA / Unraid / routers)"
summary = "For machines that cannot host a clone, the server pulls software version inventories read-only over ssh and checks vulnerabilities on the server (static advisories + OSV + vendor releases); report only, no upgrades; unreachable hosts are reported as failures."
expert = "gideon-hosts"
paths = ["src/gideon/dev/swscan_remote.py", "src/gideon/node/ha_versions.py", "tests/test_swscan_remote.py"]
design = ["docs/design/swscan-remote.md"]
tests = ["tests/test_swscan_remote.py"]
+++
- Host list in `config/swscan.toml [[fleet]]` (`inventory=`, owned by the `swscan` card); fleet wiring `swscan_fleet.scan_host` / `severe_findings` / `alert_text` (steps).
- Each of the three routers must allow the full `ROUTER_CMD` string in `/jffs/gideon/wifi-gate.sh`; otherwise denied-command = reported as a failure.
- Never installs or changes anything remotely; autofix is always off.
- The linux inventory includes a `==UU` section reading unattended-upgrades status: apt security findings carry `who` (auto-upgrade / needs owner) plus `steps` with host, package and full command; unreadable = needs owner. `==UU` also reads the local codename (allowed origins judged by current config), next / last timer runs and the log tail; `annotate_apt` is shared with the server itself, the one-round wait lives in fleet (end of the design).
