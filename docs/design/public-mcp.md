# Unified public MCP entry point

`https://gideon.home.example/mcp`: the single entry through which Grok (in the car) and Muse (Marketplace agent) connect from **their own clouds**. Design decision: open it, but with solid protection.
Code `src/gideon/mcpgw/`, config `config/mcp_gateway.toml`, ops `bin/gideon-mcp`, tests `tests/test_mcpgw*.py`.

## Topology

```
Grok / Muse cloud ──443──▶ NPM (ubuntu4 10.0.1.4) ──only /mcp /oauth/* /.well-known/oauth-*──▶ gideon-mcp (server 10.0.1.6:18765, LAN only)
                                                                                      │ allow-list + strict validation
                                                                                      ▼
                                                                         executor (identity mcp:<profile>, idempotent request_id, readback, receipts)
```

No new port; it goes through NPM on 443. NPM's allow rules are the first layer, and **the gateway itself only accepts exact paths** (second layer): `/mcp`, `/oauth/{register,authorize,token,revoke,resource}`, `/.well-known/oauth-authorization-server`, `/.well-known/oauth-protected-resource` (public OAuth discovery metadata). Everything else is 404.

## Threat model and countermeasures

See `docs/reference/public-mcp-threats.md` (threat → countermeasure → code location, authorize-page CSP, probe checklist).

## Tool allow-lists

Defined in `mcpgw/tools.py` (`TOOLS`), enabled per profile in `config/mcp_gateway.toml`. **Capability not enabled → the tool is invisible to every client** (not in `tools/list`, nonexistent for `tools/call`).

| Profile | Tool → capability | Status |
| --- | --- | --- |
| grok | `ac_set_temperature` (18–26) → `ha.climate_set` | enabled |
| grok | `curtain` (open/close) → `ha.cover_set` | enabled |
| grok | `announce` (≤ 120 chars, optional room) → `ha.say_room` | enabled, Google speakers only |
| muse | `check_floor` → `idle.floor_check`, returns only `satisfied` yes / no, never the number | enabled, verified on target |
| muse | `scrub_outbound` → `idle.scrub_text`, returns `clean` + categories | enabled, verified on target |
| muse | `ask_owner` → `muse.owner_confirm` (button card) | enabled |
| muse | `record_sale` → `idle.record_sale` (asks the owner first) | enabled |

Spending / vehicle-control / deletion capabilities are never allow-listed (`FORBIDDEN_CAPS` + tests). Unimplemented capabilities aren't faked.

## Monitoring and kill switch

- **Audit**: one JSON line per call / rejection / authorization / revocation / kill in `~/.local/state/gideon/mcpgw/audit.jsonl` (600; no tokens; strings as lengths), shipped by logship.
- **Alerts** (system bot, same kind at most once per 10 min): new client registration, unauthorized spike (≥ 20 in 5 min), calls outside the allow-list, rate limit exceeded, passphrase lockout, refresh replay.
- **Kill switch**: `bin/gideon-mcp kill` (flag file, read back) → **every** request reads back 403; `resume` restores; no restart. Backstop: disable the NPM proxy host. Confirm with `probe <base> --expect-closed`.
- **Lark one-tap shutdown / alert cards (one per event, sent in the background) / netsec baseline / daily probe**: `public-mcp-killswitch.md`.
- **Revocation**: `bin/gideon-mcp revoke --client <id>` or `--all` (incl. long-lived keys); `/oauth/revoke` self-service.

## Secrets

- Passphrase: `bin/gideon-mcp passwd` (≥ 12 chars) → `~/.config/gideon/mcp-gateway.pw` (600, scrypt) → `bin/gideon secret put mcp-gateway.pw --from-file …` (secret table, `secretstore.KNOWN`).
- **Public clients + PKCE**, no client secret; tokens stored as hashes; never in the repo, argv or logs.
- Without a passphrase the authorize page returns 503; there is no default passphrase.

## External probe

`bin/gideon-mcp probe <base>` (checklist on the threats page; 19 items PASS on server); the daily probe is in `public-mcp-killswitch.md`.

## Launch (⛔ step 2 on needs owner approval)

1. Strong-model security review (`code-review high` on `src/gideon/mcpgw/` + `config/mcp_gateway.toml`) plus a live probe run; continue only if **everything passes** (done; see the threats page).
2. Set the passphrase (`passwd` + `secret put`); start with `bin/gideon-mcp serve`. Resident = pm2 `public-mcp` (template `services/public_mcp/`).
3. New NPM (ubuntu4) proxy host `gideon.home.example` → `10.0.1.6:18765`: Custom locations allow only `/mcp`, `/oauth/`, `/.well-known/oauth-authorization-server`, `/.well-known/oauth-protected-resource`, everything else `return 403`; force HTTPS; same certificate as the existing domain. **`kill` before enabling, `resume` after the probe passes**, then read back.
4. Add the connector in Grok (Muse has no entry for it) (URL `https://gideon.home.example/mcp`); enter the passphrase on the authorize page and pick the profile; read back with `gideon-mcp clients`.
5. After the probe passes set `[probe] public_live` to `true`, run `probe-daily` for real and read back PASS, and `killcard --real` to send the owner a pinned card (see `public-mcp-killswitch.md`).

## Shutdown

Emergency: the Lark card button or `ssh server 'cd ~/Personal/Gideon && bin/gideon-mcp kill'` (403 immediately); then disable the NPM proxy host; `bin/gideon-mcp revoke --all`; confirm with `probe --expect-closed`. Reverse to restore.

## Known boundaries / follow-ups

- The real source IP is accurate only when the NPM chain is trusted (`trusted_proxies`); rate limits and lockouts are in-process memory and reset on restart (the kill flag and tokens live in files).
- Self-test client: knowledge card gideon-dev/public-mcp-selftest-client.

## Existing-solution evaluation

- Candidates: official MCP Python SDK + ASGI (MIT; a dozen new dependencies, OAuth server still custom); authlib / oauthlib (BSD; primitives only); Cloudflare Access / Tailscale Funnel (commercial; Grok / Muse clouds can't use their login flows); stdlib `http.server` + `hashlib.scrypt` (~500 lines, no new dependencies).
- Maintenance: the SDKs are active; the custom code is self-maintained. License: MIT / BSD / commercial / none.
- Security: the custom version has the smallest attack surface and can be reviewed as a whole.
- Conclusion: build it on the standard library — the authorization and allow-list logic must be Gideon's own code anyway.

## Source of truth and periodic checks

- MCP (Streamable HTTP + OAuth 2.1) and RFC 8414 / 9728 / 7591 / 7009: versions in `PROTOCOLS`; reread on spec changes or connector protocol errors.
- Every gateway change runs `tests/test_mcpgw*.py` and `probe`.

## How changing facts are derived

- Token validity = sha256 hit in the state file and `exp` not passed (current clock); expired, revoked, or family-revoked after replay all derive as invalid, ⛔ "was once valid" is never cached.
- Tool visibility = the capability is `enabled` in the registry right now (computed every time).
- Source IP = the direct peer; X-Forwarded-For's last entry is used only when the peer is in `trusted_proxies`.

## Agent fallback

**No model calls** on the gateway path; everything is decided in code. The only injection surface is tool parameters, locked down by strict schemas and result filtering, so a manipulated caller can only do allow-listed, in-range things.

## What will change / what to do on errors

- New clients / tools: define in `tools.py`, enable in `mcp_gateway.toml`, and enable the capability after on-target verification (missing any of the three = invisible).
- Protocol version changes: add to `PROTOCOLS`; incompatible clients show up as failed initialize negotiation — check `tools_list` / `internal_error` in the audit.
- Errors: internal exceptions return a generic 500 and are audited; suspected attack → `kill`, check `audit` / `clients`, `revoke --all`, `probe --expect-closed`.
- unknown (executor write not confirmed by readback) is passed to the caller as "don't retry", ⛔ the gateway never reruns automatically.
