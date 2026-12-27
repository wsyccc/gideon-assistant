+++
id = "netsec-monitor"
title = "Home network security monitor"
summary = "Cron on the server checks the host and the router connection table every 5 minutes; alerts are queued, triage collects evidence for the unified model call, and only real risks are pushed via Bark."
expert = "gideon-hosts"
paths = ["services/home_network_monitor/**"]
design = ["services/home_network_monitor/README.md"]
tests = ["services/home_network_monitor/test_monitor.py", "tests/test_netsec_triage.py", "tests/test_netsec_evidence.py", "tests/test_netsec_devices.py", "tests/test_netsec_flood.py", "tests/test_netsec_card_coverage.py", "tests/test_netsec_sweep_review.py", "tests/test_netsec_flow.py"]
+++
- Server only (inspects itself + read-only router key); runtime dir `~/services/home-network-monitor`, deploy = git pull.
- Alert triage goes through `gideon.agents.runner`; if all three tiers fail, the raw alert is still pushed, marked "not AI-reviewed".
- The evidence dir holds whitelisted copies only; never private keys / env / token files (`evidence.py`).
- Rule / threshold changes must state their rationale (they change the owner's phone alerts); collection / memory issues are `OPS_KINDS` and push as minor only after 3 consecutive runs; `config.json` is also a test fixture.
- Listeners bound only to tailscale0 + tailnet ranges (CGNAT 100.64/10, fd7a:115c:a1e0::/48) are not reported; non-tailscaled or wildcard binds still go to REVIEW.
