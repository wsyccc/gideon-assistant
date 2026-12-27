+++
id = "swscan"
title = "Software upgrade and vulnerability scanning (Python environments + other software)"
summary = "gideon-dev swscan: auto-discovers local venvs, tags ownership, compares against static advisories in config/swscan.toml and OSV (incl. MAL- malicious packages); source failures are listed explicitly, never treated as no vulnerabilities."
expert = "gideon-dev"
paths = ["src/gideon/dev/swscan.py", "src/gideon/dev/swscan_sw.py", "src/gideon/dev/swscan_src.py", "src/gideon/dev/swscan_fleet.py", "src/gideon/dev/swscan_fix.py", "src/gideon/dev/swscan_handoff.py", "src/gideon/dev/swscan_company.py", "config/swscan.toml", "tests/test_swscan.py", "tests/test_swscan_sw.py", "tests/test_swscan_src.py", "tests/test_swscan_fleet.py", "tests/test_swscan_fix.py", "tests/test_swscan_handoff.py", "tests/test_swscan_dormant.py"]
design = ["docs/design/swscan.md", "docs/design/swscan-pin.md", "docs/design/swscan-dormant.md"]
tests = ["tests/test_swscan.py", "tests/test_swscan_sw.py", "tests/test_swscan_src.py", "tests/test_swscan_fleet.py", "tests/test_swscan_fix.py", "tests/test_swscan_handoff.py", "tests/test_swscan_dormant.py"]
+++
- Scans Python environments plus (stage 1) pyenv / global npm / brew / apt / docker / probes / cert bundles, report only.
- Ownership is decided by code from config owner rules (path substring / inventory type): dev-harness / team repo / Gideon / system (apt, pyenv) / owner scripts, everything else "personal"; written into fleet.json per high-severity finding.
- Stage 2: `swscan_src.py` adds OSV severity / KEV / GHSA malware / PyPI yanked / fixed versions, enabled only with `scan(get=)`; source failures listed explicitly.
- Stage 3: `swscan --fleet` (`swscan_fleet.py`) aggregates 4 hosts daily from the server over ssh; new high-severity findings push `swscan.risk` with pasteable commands; unreachable is not "no vulnerabilities" (mac optional).
- Stage 4: `swscan_fix.py` auto-remediates local high-severity findings (`swscan --fix` / fleet `autofix`): upgrade only the hit package -> readback -> self-check -> rollback -> notify; malicious versions are uninstalled; dev-harness-owned / pinned / previously failed are report-only.
- Stage 5: `swscan_handoff.py` reports packages fleet upgraded each run to dev-harness via `bin/upgrade-handoff notify` (rc1 keep pending and retry, rc2 drop, rc4 alert) plus one heartbeat; never imports dev-harness; new pm2 / node versions are only listed as `owned`.
- Fleet pushes are merged per package; `venv-backups` is not scanned.
- Stage 6, global software auto-upgrade: see card `swscan-global` (`swscan_global.py`).
- Stage 7, remote read-only inventory: see card `swscan-remote` (fleet `inventory` entries wired in `swscan_fleet.scan_host`).
- Stage 8, rusty autopull / monitor self-alerts / brew: see card `swscan-brew`.
- Stage 10, with dev-harness dormant: handoff skipped, node / pm2 upgraded by Gideon, company repos neither scanned nor reported: design `swscan-dormant.md`.
