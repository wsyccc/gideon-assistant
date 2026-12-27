# Public MCP: long-lived Bearer key for Muse

> Main page `docs/design/public-mcp.md`. Code `src/gideon/mcpgw/cli.py::issue_key`, `state.py::issue_key / lookup`. Tests `tests/test_mcpgw.py` (`test_key_*`, `test_issue_key_*`, `test_pw_file_*`). 401 shape diagnosis: `tokshape.py`, `tests/test_mcpgw_tokshape.py`.

## What it does

Muse's custom connector (created in chat as a Custom Connector, credential kept in its Secure Credentials Store) cannot always complete the OAuth popup, so it gets a **long-lived Bearer key** instead.

- **No expiry, by design**: the muse profile has only four tools - floor-price check (answers yes / no only), outbound-message check, ask Alex (only sends a pending-confirmation card), record a sale. It touches no device and spends no money; worst-case leakage is visible in the audit and revocable with one command.
- **muse profile only**: hard-coded in `cli.KEY_PROFILES` (the grok profile can read home data and controls devices, so it stays OAuth-only with 1-hour access tokens). Any other profile is refused and logged as `key_refused`.
- **Issue** (Alex in his own terminal on the server): `bin/gideon-mcp issue-key --profile muse [--name NAME]` -> enter the gateway authorization password (same as the consent page, via getpass) -> the plaintext key is **written to /dev/tty exactly once** (stdout shows only the client id + readback "key active"); without a terminal it refuses. `state.json` `keys` stores only the sha256; the plaintext never enters argv / stdout / logs / audit / the repo.
- **Use**: `Authorization: Bearer <key>` on `/mcp`, treated as a muse-profile access token (same allowlist, rate limits, strict validation); cannot be used as a refresh token; every use logs `key_used` (client id, profile, IP).
- **Revoke**: `bin/gideon-mcp revoke --client <gk_…>` or `--all`, or submit the key itself to `/oauth/revoke`. The server compares against on-disk state before every read, so after a revoke by another process **the next request gets 401**. Key clients are exempt from idle cleanup and take one `max_clients` slot.
- Audit events: `key_issued` / `key_refused` (why=profile|password) / `key_used` / `revoked`; `status` adds a `keys` count and `clients` shows `key:muse`.
- Temporary state for testing / debugging: global flags `--state-dir <dir>`, `--pw-file <file>` (defaults: production state dir and password file). `--pw-file` is only allowed with a `--state-dir` that does not resolve to the production state dir (prevents issuing production keys against a self-supplied password hash); `serve` uses it too. With a temporary `--state-dir` and no `--pw-file`, the password file defaults to `<state dir>/gateway.pw` and never touches the production password. `--state-dir` is `~`-expanded and resolved, and the same path is used for checking and use.
- Two-phase issue: record `key_issued` -> persist the key as pending (inactive) -> write to the terminal -> activate. Any failure revokes immediately and reports; a process killed midway leaves only an inactive pending record (visible in `clients`, removable via `revoke`) => there is never an active key that left no trace or that nobody received.

## Troubleshooting: still 401 with a key

The `unauthorized` audit line for a failed `/mcp` auth carries `shape` (code `mcpgw/tokshape.py::shape` + `state.py::diagnose`, tests `tests/test_mcpgw_tokshape.py`) - **shape only, never the value** (no value, no slice of characters / scheme word / hash):

| Key | Meaning |
| --- | --- |
| `hdr_len` / `tok_len` / `body_len` | Length of the whole header / token part / after stripping a known prefix (a real key has `tok_len` = 46, `body_len` = 43) |
| `scheme` | `bearer` / `bearer_nospace` (`Bearer:…`, `Bearerxx`) / `raw` (no Bearer, starts with a known prefix) / `other` (another scheme; the word is not recorded) / `none` |
| `kind` | Prefix class after stripping quotes / duplicate Bearer: `gk` (key) / `hsurr` (Muse vault **surrogate** that the egress proxy failed to swap for the real key) / `gp` (probe credential) / `other` / `empty` |
| `gk_len_ok` | For `gk`, whether the length = 46 (more / fewer chars = truncated or extra paste) |
| `quoted` / `dup_bearer` / `inner_ws` / `outer_ws` / `non_ascii` / `ctrl` / `urlsafe` / `comma` | Quotes, `Bearer Bearer`, inner whitespace, surrounding whitespace, zero-width / full-width chars, control chars, charset, a proxy comma-merging two headers |
| `auth_headers` | More than one Authorization header in the request (the gateway sees only the last) |
| `other_auth_hdrs` / `other_auth_hdr_n` | Auth header **names** from the fixed allowlist (`tokshape.KNOWN_AUTH_HDRS`, e.g. `x-api-key`); auth-like names outside it are only counted (the name might be a mis-pasted credential); values never recorded |
| `match` | Not recognized as-is, but: `expired_access` / `refresh_token` (refresh token sent as Bearer) / `pending_key` (not activated); `key` / `access` (missing or wrong `Bearer`); `clean_key` / `clean_access` (valid after stripping quotes / duplicate Bearer). Absent = the gateway does not know this value |

How to read: `tail -n 50 ~/.local/state/gideon/mcpgw/audit.jsonl | grep unauthorized` (server). `kind=hsurr` -> Muse's credential proxy did not substitute; nothing to fix on the gateway. `clean_key` -> paste format error. `kind=gk` without `match` -> the key was revoked or not issued by this gateway.

## Off-the-shelf options

| Candidate | Maintenance / license | Security and fit |
| --- | --- | --- |
| Existing OAuth only (dynamic registration + consent page) | Self-maintained (live) | Muse's custom connector may not show the consent popup; its auth method is undocumented (reportedly Bearer) |
| Static Basic / header check at the reverse proxy (NPM) | NPM, open source MIT | Bypasses the gateway's per-profile allowlist and audit; revoking means editing NPM config, not per-client |
| Static Bearer issued by the gateway (this design) | Self-maintained | Reuses existing token validation / allowlist / rate limits / audit, stores only hashes, `revoke` takes effect immediately |

Decision: build it (static Bearer in the gateway). Rationale: a few dozen lines reusing the existing auth path, no new dependency or exposure, permissions still decided by the per-profile allowlist in code.

## Source of truth

Key hashes and clients live in the gateway state `~/.local/state/gideon/mcpgw/state.json` (`keys` / `clients`, server, 600); allowed profiles in `cli.KEY_PROFILES`; audit in `audit.jsonl`.

## Deriving facts that change

Key valid = its sha256 is in `keys` right now (the server compares on-disk state before every read). Visible tools = muse profile allowlist ∩ currently enabled capabilities.

## Agent fallback

No model calls: issuing, verification and revocation are all decided by code; the fallback is Alex (password, audit, `revoke`).

## What may change

If Muse supports the OAuth popup, revoke the key and switch to OAuth. Issuing keys for another profile requires changing `KEY_PROFILES` and an explicit owner decision (never the grok profile).
