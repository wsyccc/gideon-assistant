# Gideon secret table

`dev_harness_secret` is read-only and belongs to the dev harness (see `agents.md`). The master copy of Gideon's own secrets (starting with the Qwen
key) lives in `gideon.secret` in the gideon DB on the Synology (`backlog_sql/0009_secret.sql`; gideon_rw reads/writes, gideon_ro can't read); code `src/gideon/secretstore.py`.

- Commands: `bin/gideon secret put <name> --from-file <600 file>`, `bin/gideon secret get-to-file <name> --out <path>`,
  `bin/gideon secret refresh` (rebuilds `~/.config/gideon/qwen.key`, 600), `bin/gideon secret digest <name>`.
- Values only travel: 600 file -> process memory -> psql stdin (dollar quoting) -> DB; ⛔ never argv / logs / exception strings (failures report only the first line, masked).
- Read-back: after put, the sha256 computed in the DB == local; after get-to-file, the file's sha256 == the DB's. The sha256 is over the value with
  surrounding whitespace stripped, not the file hash (they differ when the file ends with a newline).
- New secrets with a local cache -> add to `secretstore.KNOWN`; other machines run `bin/gideon secret refresh` after `git pull`.

## Hard gate and inventory of scattered credentials

**Hard gate**: the source of truth for authentication credentials (tokens / cookies / sessions / private keys / API keys) may only be `gideon.secret`
on the Synology. The commit gate `credgate.py` checks **added lines** in staged diffs under src/ services/: a line with both a file read/write action
and a credential-shaped path, or credentials going into print / logs -> blocked, **no escape hatch** (only an end-of-line `# credgate: ok — reason`,
which puts the reason in front of reviewers). The block message gives the correct path: `bin/gideon secret put` to store it; programs read
credentials only via `secretstore` get-to-file (a 600 temporary copy, rebuildable with `secret refresh`). Old code isn't retrofitted; items are
migrated one by one per the table below.

**Inventory** (local credentials read by code; each migration backed up into the table first, original deleted only after a matching sha256 read-back):

| Credential | Local location / reader | Status |
| --- | --- | --- |
| Qwen key | `~/.config/gideon/qwen.key` (`gateway/llm.py`, `secretstore.KNOWN`) | In the secret table |
| Tesla user token / app private key / signing cert | user-token.json, tesla-app.env, app-key.pem under `GIDEON_TESLA_DIR` (`services/tesla_fleet_telemetry/tesla_token.py`, `ft_config.py`); the refresh_token rotates on every use and must be written back | **Migrated**: `tesla-user-token.json` / `tesla-app.env` / `tesla-app-key.pem`; `tesla_token.py` uses `secretstore.get/put`; after rotation it first writes a 600 emergency copy `.pending-user-token.json`, stores it (sha256 read-back) and deletes the copy only on success, preferring the copy next round; `ft_config.py` gets the key into a 700 temp dir and deletes it after use. The self-signed loopback proxy-tls cert / ca-chain stay in the runtime dir (not auth credentials). Originals were moved into a 700 quarantine dir for later deletion (knowledge card `retire-migrated-secret-originals`) |
| HA token | `node/ha_api.py` / `ha_say.py` / `ha_set.py` / `ha_versions.py` read `/run/s6/container_environment/SUPERVISOR_TOKEN` on HA over SSH | **Not migrated**: a token issued by the HA Supervisor to the SSH add-on container, rotated on add-on restart, ⛔ not a credential we hold; copying it out would make it leave HA. No HA long-lived tokens exist on server / friday / rusty / ubuntu4. HA's own `/config/secrets.yaml` is read natively by HA |
| ai_usage exporter tokens | `AI_USAGE_TOKEN` (exporter / HA REST sensors / svchealth temperature alerts) and `CLAUDE_PUSH_TOKEN` (statusline quota pushes) in server `ai_usage/.env` | **Migrated**: `ai-usage.env` (two KEY=VALUE lines), cache `~/.config/gideon/ai-usage.env` 600; `exporter.py` / `claude_statusline.py` / `svchealth.fetch_host_metrics` read the cache first; `.env` keeps only non-secret settings. HA's copy of the read token is `ai_usage_authorization` in HA `secrets.yaml` (read natively; rotate both together) |
| Bark key | BARK_BASE / BARK_DEVICE_KEY in server `ai_usage/.env`, BARK_BASE / BARK_KEY in the android-checkin `claude_env.sh` (same key) | **Migrated**: `bark.env` (two KEY=VALUE lines), cache `~/.config/gideon/bark.env` 600; the central `node/bark_push.py` reads the cache (node scripts can't import gideon); the fallback to the old `.env`, stale config references and leftover copies were removed / quarantined |
| MQTT credentials | Tesla telemetry / HA broker config | **Migrated / inventoried**: the Tesla bridge password = `tesla-mqtt.pw` (`run.py gen-mosquitto` via secretstore). The HA broker side is the Mosquitto add-on options `logins` with a single `tesla_ft` whose password matches `tesla-mqtt.pw` by sha256 => the source of truth is already the secret table; add-on options are Supervisor-native storage. Rotation: `secret put tesla-mqtt.pw` -> change the tesla_ft password in add-on options and restart -> `run.py gen-mosquitto` on ubuntu4. The `homeassistant` / `addons` accounts are issued by Supervisor service discovery, ⛔ not ours |
| CalDAV (iCloud) password | formerly `icloud_account_pwd` in HA `/config/secrets.yaml` (read only by `node/caldav.py`) | **Migrated**: `icloud-caldav.pw`; `calendar_write.caldav` fetches it and injects it via stdin into `node/caldav.py` (`_remote.run_node_script(secrets=…)`, ⛔ never argv); the secrets.yaml line was removed with a quarantined backup. HA's own CalDAV integration keeps a copy in `.storage/core.config_entries` (HA-native). **Rotation**: new value into a 600 temp file -> `secret put icloud-caldav.pw --from-file …` -> reconfigure the CalDAV integration in HA -> read back with `bin/gideon run calendar.audit_timezone` |
| ai_usage_exporter credentials | **No longer read**: the exporter touches no `.credentials.json` at all; quota goes through the account pool's `usage_read` / `usage_report`; the next cell is the historical inventory | **Not migrated**: this is the Claude Code CLI's own login state; the CLI is the source of truth and writer, and the refresh_token rotates on every use => a copy in the secret table would expire on first refresh, and refreshing with it would break the CLI login. Like SUPERVISOR_TOKEN, ⛔ not a credential we hold; setup-tokens used by automation are kept separately on the NAS; files are 600 |
| A messaging-client session (inactive service) | formerly a `.session` file + API_ID / API_HASH in `.env` | **Migrated**: a StringSession string + a two-line env in the secret table; the client fetches them on demand with an in-memory session, ⛔ no `.session` file; originals quarantined; re-login stores automatically (sha256 read-back) |

## Names only

`SecretStore.names()` lists names only (⛔ never values) for the capability catalog; the catalog's name list is cached locally for 6h (`<state dir>/catalog/secret-names.json`), falling back to the old cache if the DB query fails.
