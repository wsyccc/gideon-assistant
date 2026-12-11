+++
id = "swscan-brew"
title = "brew minor-version auto-upgrade + fleet clone auto-follows main / monitor self-alerts"
summary = "swscan stage 8: brew same-major auto upgrade + readback, cross-major only asks; dependency gate / in-use gate; fleet autopull fast-forwards before scanning and pushes to the owner when a clone lags or fails 2 days in a row."
expert = "gideon-dev"
paths = ["src/gideon/dev/swscan_brew.py", "tests/test_swscan_brew.py"]
design = ["docs/design/swscan-brew.md", "docs/design/swscan-brew-apply.md"]
tests = ["tests/test_swscan_brew.py", "tests/test_swscan_fleet.py", "tests/test_swscan_handoff.py"]
+++
- Config: `config/swscan.toml [brew]` and `[[fleet]] autopull / global_apply` (owned by the `swscan` card); wiring in `swscan_global.run_global`, `swscan_fleet.sync_clone / health_alerts`.
- brew has no rollback: failures / readback mismatches are only reported and the same from->to is not retried; an unclear result holds the package (`held`), and it is not auto-upgraded again even if a third version appears; in use (busy) is not recorded as tried and is retried next run.
- `brew upgrade` cannot pin a version: right before acting, re-read `brew info --json=v2` and check that the target and outdated dependency formula versions == plan and that already-latest dependency formulas are not newer than installed; if anything changed, do nothing and re-plan next run; a dependency upgraded beyond the plan on readback = unknown.
