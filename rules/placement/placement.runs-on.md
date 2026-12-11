+++
id = "placement.runs-on"
title = "Every feature states where it runs"
trigger = "global"
enforcement = "machine"
enforced_by = ["src/gideon/core/executor.py", "src/gideon/config.py", "config/services.toml", "src/gideon/dev/deploy.py"]
summary = "Capabilities declare runs_on (enforced by the executor); jobs are registered in services.toml; default server."
+++
- Local identity from `~/.config/gideon/host.toml`; unknown = error. Rusty only when required; host=mac needs `mac_exempt_reason`.
- Jobs only via `config/services.toml` + `deploy apply`; ⛔ no hand-edited crontab / launchd (`docs/dev/placement.md`).
- Docker services: `needs_container = true`, host ubuntu4 only (`dev/deploy.py`).
