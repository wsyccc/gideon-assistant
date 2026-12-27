+++
id = "swscan-global"
title = "Global software auto-upgrade (codex / claude / gh; node / pm2 report-only, handed to dev-harness)"
summary = "swscan --global [--fix]: minor versions auto-upgrade (snapshot -> upgrade -> readback -> self-check -> rollback -> notify); major versions are only pushed to the owner; pm2 / node are report-only (action=handoff, dev-harness upgrades them); friday is scan-only."
expert = "gideon-dev"
paths = ["src/gideon/dev/swscan_global.py", "tests/test_swscan_global.py"]
design = ["docs/design/swscan-global.md"]
tests = ["tests/test_swscan_global.py"]
+++
- Config lives in `config/swscan.toml [global]` (owned by the `swscan` card); fleet wiring in `swscan_fleet.py` (local host calls directly, ssh hosts get `--global` added).
- Each major version is asked about once (recorded only after fleet actually pushed it); a failed from->to is not retried automatically.
- pm2 / node (incl. brew node@N) are matched by name against `DEV_HARNESS_OWNED` -> `handoff`: no upgrade command, no pm2 save, no question to the owner; listed as `owned` in the fleet handoff result.
- Once node is upgraded (fixed), the same round calls `procguard.swap_after_node` to replace the pm2 daemon; the result is an item named `pm2-daemon` (`swap_result`); when tests inject a fake `run`, `swap_apply` is not wired to the real one by default (`procguard` card).
