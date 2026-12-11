+++
id = "connector-hosts"
title = "Hosts / network security connector"
summary = "Machine online checks, home network security scan status, whole-home overview; handler skeleton in the connector-base card."
expert = "gideon-hosts"
paths = ["src/gideon/connectors/hosts.py", "src/gideon/connectors/netsec.py", "src/gideon/connectors/overview.py", "src/gideon/node/netsec_status.py"]
design = ["docs/design/deployment-hosts.md", "docs/generated/capabilities.md"]
tests = ["tests/test_connectors.py"]
+++
- `hosts.py`: TCP port probes, no login; plus the write capability `hosts.wifi_set_channel` (changes the main router's 2.4G channel, reusing wifi-channel's apply_channel/readback; verify reads back all three; ⛔ no retry).
- `netsec.py` / `node/netsec_status.py`: reads the state written by the scan services (`netsec-monitor` / `netsec-triage`); does not re-scan.
- `overview.py`: aggregate; one unreadable part doesn't fail the rest (others still return); includes `indoor_temperature` (thermostat readings, see the connector-ha card).
- Protocol / handler signature / node script constraints: `connector-base` card.
