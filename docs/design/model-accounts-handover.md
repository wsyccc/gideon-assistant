# The account pool lives only on friday; Gideon uses it over an interface (formerly "pool takeover")

> Card `model-accounts-handover`; code `agents/poolclient.py` (MCP client), `ownerdm.py` (`serve` = the pool-notify receiver).
> Pool contract: pool repo `docs/integration/{mcp,gideon}.md` (§10), `docs/design/{fleet,poolapi,registry}.md`.

## Current state

- Pool code, scheduled jobs and the credential source of truth are only on **friday**, which installs and upgrades itself (per
  the account table's `fleet.update.track`); server / rusty / mac have no pool shell, no pool jobs, no MCP service.
- **Gideon uses it over the pool MCP**: pick / switch / cooldown / failure judgement / quota / account → env / config dir all go
  through `poolclient` (address = the table's `fleet.machines.friday.mcp_http`, key in a 0600 file, `pool-client.md`). Pool
  unreachable = "no account for now", retry with backoff, ⛔ no fallback to old local code, ⛔ no guessing accounts.
- **Credential files are delivered by the pool**: friday's fleet-push every 30 minutes sends Claude token files / Codex
  `auth.json` (no refresh_token) to each machine per `fleet.machines.<machine>.push`. Gideon ⛔ never generates / caches /
  refreshes account credentials (old `Creds`, `credentials.json`, `managed_auth` deleted; a Codex session's `auth.json` is only
  a symlink to the delivered one, `agents/poolcodex.py`); `base.py` still strips API keys before starting children.
- **Retired**: `dev/poolsvc.py`, the `pool install` / `pool env` / `pool upgrade-watch` subcommands, the `pool-upgrade-watch`
  service (server cron), "reinstall after pool upgrade" in `deploy reload`, `gideon agent sync`. The pool upgrades itself; no
  pinning / upgrade backlog items (the `model-accounts` line in `requirements-runtime.txt` goes once `LEGACY_IMPORTERS` is empty).
- ⛔ Never run `model-accounts deploy install` on server / rusty / mac (it writes the shell back and installs per the table;
  `jobs: []` installs no jobs, but the shell returns).

## The pool's gideon channel (HTTP receiver pool-notify)

With `notify.channels.gideon` in the table (`type: gideon`, `url` = `http://10.100.0.1:8780/notify`, `token_file`) the pool POSTs
`{source, event, route, title, text, machine, at}` with a Bearer token (pool `registry.md` §4). Receiver =
`bin/gideon-owner-dm serve --bind 10.100.0.1 --port 8780 [--token-file …]` (server pm2 `pool-notify`, template
`services/pool_notify/ecosystem.config.cjs`):

- level → relay class: `alert` / `guide` → `shared.accounts.alert`; `digest` / `info` / other → `shared.accounts.notice`; then
  the same path as `send` (verbatim, readback).
- Pool upgrade / credential delivery events (`pool_upgraded` / `pool_upgrade_failed` / `fleet_push_failed` /
  `fleet_push_recovered`) reach Alex this way too; Gideon files no upgrade items from them.
- request_id = `pool-notify:<machine>:<event>:<hash of event+title+text+at>`: a pool retry of the same send is idempotent; a
  resend with a new `at` is caught by the 24h same title+body dedup.
- Responses: delivered 200 `{ok, message_id}`; unknown 202 (the pool counts 2xx as delivered ⇒ ⛔ no resend); certainly not
  sent 502 (pool retries); bad request 400; bad token 401.
- ⛔ Never listen on 0.0.0.0 (refused by code); the token is read per request, unreadable / empty = 401. Bodies may carry a
  re-authorisation page key URL (`#k=…`): `sent.jsonl` records only source / event / title / result, access log off.

## Existing options evaluated

(1) the pool's installer (a pool shell on each machine); (2) each machine uses it over the pool MCP; (3) the pool's
`fleet-push` delivers credentials. Conclusion: (2)+(3); (1) void (the pool no longer installs outside friday). License: private
repo. Security: plaintext HTTP on the home LAN, keys never in logs / git; credentials travel only as fleet-push files,
⛔ never over the interface.

## Truth and periodic checks

- Truth: the master account table (read / written by the pool), pool repo `docs/integration/mcp.md` and live `tools/list`.
  When the pool CHANGELOG adds tools / changes meaning, check the thin `poolclient` wrapper.
- Check: `pool_info` (version, last credential delivery); `bin/gideon agent status` per-account availability; pool notices
  reach Alex via pool-notify.

## Facts that change / agent fallback / future

- Address, key path and tool list are read live, not cached; no model, only deterministic rules. A new caller machine = a row in
  `fleet.machines` (`jobs: []`, `push`, `ssh`); friday delivers on its next tick.
- friday unreachable → retry with backoff (30 s doubling, cap 10 min); 401 / 403 key changes are a human task; write reports
  that cannot be sent are queued and resent on reconnect.
