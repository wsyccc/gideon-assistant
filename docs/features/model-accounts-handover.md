+++
id = "model-accounts-handover"
title = "Account pool only on friday; Gideon uses it by interface (incl. pool-notify receiver)"
summary = "Pool code and scheduled jobs live only on friday, self-installed and upgraded; Gideon installs, upgrades and tracks no tags (poolsvc / pool upgrade-watch retired); picking / switching / credentials go through the pool MCP; the table's gideon channel POSTs to pool-notify."
expert = "gideon-dev"
paths = ["services/pool_notify/**"]
design = ["docs/design/model-accounts-handover.md", "docs/design/pool-client.md", "docs/design/pool-credentials.md"]
tests = ["tests/test_ownerdm.py", "tests/test_pool_client.py", "tests/test_pool_codex.py"]
+++
- The pool's job list is only in the table's `fleet.machines.<machine>` (⛔ not copied into services.toml); the pool self-installs on friday (per `fleet.update.track`); ⛔ Gideon never installs / upgrades / pins it or installs a pool shell elsewhere (`pool install` / `env` / `upgrade-watch` and `dev/poolsvc.py` deleted).
- Upgrade / credential delivery results reach `pool-notify` via the table's gideon channel (events `pool_upgraded` / `pool_upgrade_failed` / `fleet_push_failed` / `fleet_push_recovered` etc., verbatim DM to Alex); the receiver belongs to card `owner-dm` (code `ownerdm.py`, run template `services/pool_notify/`).
- Picking / switching / rules / quota / credential location all go through `poolclient` (MCP, `pool-client.md`); credential files are delivered by the pool, Gideon ⛔ never generates / caches / refreshes them (a codex session's `auth.json` is only a symlink, `agents/poolcodex.py`).
