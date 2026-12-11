+++
id = "connector-nas"
title = "Synology connector"
summary = "Synology health (volumes / shares / packages); handler skeleton in the connector-base card."
expert = "gideon-nas"
paths = ["src/gideon/connectors/nas.py", "src/gideon/node/nas_health.py", "src/gideon/node/nas_packages.py"]
design = ["docs/design/deployment-hosts.md", "docs/generated/capabilities.md"]
tests = ["tests/test_connectors.py"]
+++
- `nas.py` / `node/nas_health.py`: runs the Synology's own python3 over SSH to read volumes / shares / RAID, read-only.
- Hyper Backup: `nas_health.hyper_backup` reads `synobackup.conf` (only task_* names), `last_result/backup.last` and `task_state.conf` (plain files readable by ai_agent; log dirs and linkkey / unikey are never touched); last result not done / non-zero error code / no success for more than `HB_STALE_DAYS` (8) days -> `findings` with ⚠, `ok=false`; unreadable is also ⚠.
- `installed_packages` / `node/nas_packages.py`: `synopkg list` reads installed DSM packages, used only by the expert capability-catalog
  collector (see the `catalog` card); ⛔ not a capability.
- Protocol / handler signature / node script constraints: `connector-base` card.
