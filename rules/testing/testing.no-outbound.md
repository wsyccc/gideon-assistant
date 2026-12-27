+++
id = "testing.no-outbound"
title = "Tests never touch real machines or services"
trigger = "path"
paths = ["conftest.py", "tests/**", "services/**/test_*.py"]
enforcement = "machine"
enforced_by = ["tests/conftest.py", "conftest.py", "services/test_outbound_seal.py"]
summary = "In tests sockets may only connect to loopback; no ssh/curl/claude/pm2; remotes use a fake ctx.run; on-device verification goes into progress.md."
+++
- The root `conftest.py` seals both test suites. Tests state what turns them red; clocks, executor, models and remotes are fakes.
