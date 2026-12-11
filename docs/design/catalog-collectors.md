# Per-expert collectors: source table

> Split out of `docs/design/catalog.md` (one-page 8KB limit). Code: `src/gideon/dev/catalog_collect.py`.

Every dependency is injectable (tests pass fake fetchers / `ctx.run`); real defaults are wired in at
`bin/gideon-dev catalog refresh`.

| Expert | `available` source | `configured` source |
| --- | --- | --- |
| gideon-ha | HA core's auto-generated `homeassistant/generated/integrations.json` (not hand-copied) + HACS `hacs/default` integration/appdaemon/netdaemon lists | The real HA instance's `GET /api/config/config_entries/entry` (`node/ha_api.py`) |
| gideon-nas | No public machine-readable "all DSM packages" endpoint; small hand-written table (citing Synology's package pages) | Real `synopkg list` (SSH `nas`, `node/nas_packages.py`); name/version/description come from DSM |
| gideon-calendar | Hand-listed iCloud protocol surfaces: CalDAV/CardDAV/Find My (with RFC / official doc URLs) | Same as `enabled` (iCloud has no "configured but not wired" state) |
| gideon-android | Hand-listed official Android automation surface (adb reference); check-in app targets read from `android_checkin`'s `apps/*.json` | Local Wi-Fi ADB `pm list packages` (`connectors/android.py::adb_packages`) |
| gideon-ubuntu | No machine-readable source; small hand-written table (Portainer / Uptime Kuma / Gitea / Vaultwarden) | Real `docker ps` on Ubuntu4 (reuses `connectors/ubuntu.containers`) |
| gideon-hosts | Same as `configured` (installed / not installed) | In-repo `docs/generated/fleet-capabilities.json` (written by a real `fleet probe`; ⛔ no re-probing) |
| gideon-muse | Two hand-listed "may need to record later" items | Real cron services in `config/services.toml` with `owner = "gideon-muse"` (photo-backup) count as `enabled` — an in-house recording system with no "configured but not wired" state, same as `gideon-calendar` |
| gideon-muse | Muse has no official API / capability list; small hand-written table (source: `docs/design/muse.md` §1–3: Meta's Marketplace AI tool page + third-party blogs) | The gateway config's `[profile.muse]` (Elsa connector tools Muse already uses) |
| gideon-deals | No official capability list; small hand-written table (source: `docs/design/deals.md` sources section: research + live tests on server) | Enabled `[[source]]` entries in `config/deals.toml`; `enabled` = services in `services.toml` with owner=gideon-deals |

`enabled`: `_capability_items` reads this expert's capabilities from `config/capabilities.toml` (the in-repo config
is the source of truth); `status = "enabled"` maps to `enabled`, `disabled`/`proposed` map to `available`.
**If any `configured` source (SSH to HA/NAS/Ubuntu4, adb to the phone) is unreachable, the whole refresh fails and
⛔ nothing is written** (`BeforeEffectError` propagates; only that expert errors, others are unaffected), so the DB
keeps the last truly verified data. Design decision: an earlier fallback of "treat everything as available" let a
brief Wi-Fi blip silently overwrite verified `configured` state, which is worse than a failed refresh.
