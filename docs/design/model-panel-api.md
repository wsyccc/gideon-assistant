# Model panel API for HA

> The HA panel reads / changes "which feature uses which model order" through this. The settings themselves: `model-panel.md`.
> Code: `src/gideon/modelapi.py`, `bin/gideon-model-api`; locked by `tests/test_model_api.py`.

## Where and who can connect

- Resident on server (pm2 `model-panel-api`, template `services/model_panel_api/`), listening only on the LAN
  `10.0.1.6:18766`; ⛔ `0.0.0.0` (refused by code), ⛔ public reverse proxy. The expected listener is registered for the
  audit (`config.json`).
- server has UFW on; HA must be allowed (needs sudo): `sudo ufw allow from 10.0.1.252 to any port 18766 proto tcp`.
  A self-test on server bypasses UFW, ⛔ local success ≠ HA can reach it.
- Only HA (`10.0.1.252`) and server itself (`--allow`) are accepted; other addresses are dropped on connect.
- Every request needs `Authorization: Bearer <key>`, else 401 (without saying whether the path exists).
  Key: `bin/gideon-model-api token` (secret table `model-panel.token` → `~/.config/gideon/model-panel.token`, 600, value
  not printed); `--rotate` replaces it, read live without restart, HA must be updated.
- Changes also need `user_id` = Alex's HA user id (`ha_user` in `config/actors.toml`), otherwise / missing = 403. HA fills
  it in and the API trusts the key holder; "panel visible only to Alex" is HA's job.
- Plain HTTP, LAN only (like HA itself and the usage exporter). Known limit: a LAN man-in-the-middle could impersonate.

## Endpoints

| Request | Body (besides `user_id`) | Does |
| --- | --- | --- |
| `GET /models` | — | levels, features, each engine's list, dropdown options, the latest revertible change |
| `POST /models/order` | `level`, `engines` (list or comma string) | change one level's order |
| `POST /models/reset` | `level` | restore the default order (with `name` = 409: a model exists only in the DB, no default) |
| `POST /models/set` | `name` (e.g. `codex.default`), `model`, `effort` (at least one) | change model / effort |
| `POST /models/undo` | `id` (the read's `undo.id`) | revert that change |
| `POST /models/catalog` | — | fetch each engine's list now (refresh button); `readback.<engine>.refreshed` shows which failed |

Read response: `live` (false = DB unreadable, content is cache / default, ⛔ never shown as current; lists and undo empty),
`levels[]` (`source` default / changed; `engines[]` with `tier` / `model` / `effort` / `choices`), `features[]`,
`catalogs.<engine>` (`fetched_at`, `note`, `models[].efforts`), `undo`. The whole page is about 42KB. On server: read
~1.6 s, order change ~13 s (includes the reminder push to Alex), list refresh ~12 s.

Change response: `{ok, status, changed, old, new, readback, superseded}`, `readback` = value re-read from the DB after
writing; `superseded` = changed by someone else before the read-back, `readback` wins. Error = `{ok:false, status, error}`:

| Code | status | Meaning |
| --- | --- | --- |
| 400 / 413 | bad_request | bad request, nothing written |
| 401 / 403 / 404 | unauthorized / forbidden / not_found | no key / not Alex / no such endpoint |
| 409 | rejected | not allowed by the rules (reason in `error`, same criteria as the CLI), nothing written |
| 502 | unknown | failed midway or can't read back: `GET /models` first, ⛔ don't just retry |
| 503 | unavailable | cannot read |

Repeats: writing the same value for order / model / reset doesn't change twice; undo carries the change id, so the same
request again is refused, ⛔ never steps back further. Undo covers panel items only: if the latest change was a non-panel
tier (e.g. the local model), `undo` is empty. The audit actor = `alex-ha@server`; changes still push Alex one notice (a
failed push doesn't affect the result).

## Wiring on the HA side

- `secrets.yaml` holds the whole line `Bearer <key>`; a `rest:` sensor reads `GET /models`, `rest_command:` sends changes.
- ⛔ Don't keep the default 10 s timeout: changes push a reminder and model changes fetch the list live; set
  `timeout: 90` on `rest_command` and use `response_variable` to get `status` / `content`.
- The script fills `user_id` with `{{ context.user_id }}` (who pressed the button).
- Sensor attributes over 16KB make the recorder warn; exclude them from recorder or split per level.

## Off-the-shelf evaluation

- Candidates: ① HA runs `bin/gideon-dev models …` over SSH; ② LiteLLM / Open WebUI admin APIs; ③ a small stdlib HTTP service here.
- Maintenance: ①③ no new dependency; ② active open source, but manages models it proxies itself.
- License: ①③ nothing new; ② MIT / custom terms.
- Security: ① gives HA an SSH key that runs commands on server; ② hands account credentials to a proxy; ③ one LAN port,
  six fixed actions, key + user checks.
- Conclusion: build it — on the existing read / write functions, adds only auth and read-back; ① is too powerful, ②
  can't drive subscription accounts (`model-panel.md`).

## Source of truth and periodic checks

Settings remain the two NAS tables `model_order` / `model_tier`, the API stores no values; who Alex is = `config/actors.toml`.
Periodic check: `alex-ha` changes in `models log`; liveness via pm2 health checks.

## How changing facts are derived

Order, models and lists are read per request; dropdown options are computed from the list by tier capability (same
criteria as the write side), ⛔ never hard-coded in HA.

## Agent fallback

Not needed: deterministic reads, writes and validation; unreadable is reported as `live: false`, unclear results as
`unknown` for a person to check.

## What will change / failure handling

A new level / model: the API picks it up. HA machine replaced or key leaked: `token --rotate` and update HA. server address
change: update ecosystem, audit expected listener and HA config. Service down: the HA panel shows unreadable, `models …`
on the CLI still works.

No LangGraph: one request = auth + one write + read-back, no branches to resume or wait for a decision.
