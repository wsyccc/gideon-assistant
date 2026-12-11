+++
id = "bark-server"
title = "Self-hosted Bark push server"
summary = "Zero-dependency Node bark-server compatible with the official Bark iOS app; runs on server as pm2 bark-server."
expert = "gideon-hosts"
paths = ["services/bark_server/**"]
design = ["services/bark_server/README.md"]
tests = ["tests/test_bark_server.py"]
+++
- Device keys live only on server; `deploy check` verifies pm2 runs the repo copy.
- The single entry point for pushing to the owner is the capability `notify.owner_push` (`src/gideon/node/bark_push.py`); do not write another sender elsewhere.
