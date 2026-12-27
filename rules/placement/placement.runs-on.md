+++
id = "placement.runs-on"
title = "Every feature states where it runs"
trigger = "global"
enforcement = "machine"
enforced_by = ["src/gideon/core/executor.py", "src/gideon/config.py", "config/services.toml", "src/gideon/dev/deploy.py"]
summary = "Capabilities declare runs_on (enforced by the executor); jobs are registered in services.toml; default server."
+++
- Local identity from `~/.config/gideon/host.toml`; unknown = error.
- Most things run on server; dev / dispatch on friday; Rusty only when required; MacBook only develops and displays (host=mac without `mac_exempt_reason` is refused).
- Jobs only via `config/services.toml` + `deploy apply`; ⛔ no hand-edited crontab / launchd. Why: `docs/dev/placement.md`.
- Docker services: `needs_container = true`, host ubuntu4 only (server has no docker), checked in `dev/deploy.py`.
