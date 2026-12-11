+++
id = "testing.no-outbound"
title = "Tests never touch real machines or services"
trigger = "path"
paths = ["tests/**", "services/**/test_*.py"]
enforcement = "machine"
enforced_by = ["tests/conftest.py"]
summary = "In tests sockets may only connect to loopback; no ssh/curl/claude/pm2; remotes use a fake ctx.run; on-device verification goes into progress.md."
+++
- `tests/conftest.py` automatically installs the network seal, `GIDEON_HOST_ID=mac` and a temporary state dir.
- Every test comment says "which change turns it red"; clocks, executor and LLMs are always injected fakes.
- Remote node scripts may really run in a local temp dir (reading local files only) but never reach the network.
