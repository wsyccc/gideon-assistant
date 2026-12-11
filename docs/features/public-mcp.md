+++
id = "public-mcp"
title = "Unified public MCP entry point"
summary = "Grok / Muse clouds reach Gideon via gideon.home.example/mcp: OAuth 2.1 (dynamic registration + PKCE + owner-passphrase authorize page), per-client profile allow-lists, rate limits, audit, alerts, kill switch; strong-model security review before launch."
expert = "gideon-dev"
paths = ["src/gideon/mcpgw/**", "config/mcp_gateway.toml", "bin/gideon-mcp", "services/public_mcp/**"]
design = ["docs/design/public-mcp.md", "docs/design/public-mcp-killswitch.md", "docs/design/public-mcp-key.md"]
tests = ["tests/test_mcpgw.py", "tests/test_mcpgw_killswitch.py", "services/feishu_bot/test_mcpgw_button.py", "tests/test_mcpgw_probe_cred.py", "tests/test_mcpgw_tokshape.py"]
+++
- Allow-lists in `config/mcp_gateway.toml` (per profile), tool definitions in `mcpgw/tools.py`; **tools whose capability isn't enabled are invisible to everyone**; spending / vehicle-control / deletion / internal capabilities (`FORBIDDEN_CAPS`) refuse to start even if configured.
- Exact paths only; unauthorized 401 with no tool list / version; dynamically registered clients have zero permissions until the owner's passphrase + a profile; refresh tokens rotate once, a replay revokes the whole family.
- Strict parameter schemas (unknown keys / types / ranges / control characters rejected); results pass only registered keys (Muse's `check_floor` returns yes / no only); write tools get a stable request_id and go through the executor.
- Muse's `ask_owner` and `scrub_outbound` may carry a Messenger chat ID; allowed addresses are verified against the approval.
- Kill switch = flag file; once set every request reads back 403; audit `audit.jsonl` has no tokens. The Lark one-tap shutdown button = executor `mcpgw.kill` (owner only, reads back 403, no resume on the card); daily public probe `probe-daily` (skipped without push when `public_live=false`; our own probes carry a one-time credential, so they trigger no alerts and use no registration quota). Live: pm2 resident `public-mcp` on server (ecosystem template `services/public_mcp/`, brought back at boot by the user-level pm2 unit), `public_live = true`.
- Muse long-lived Bearer key: `bin/gideon-mcp issue-key --profile muse` (muse only, needs the passphrase, plaintext written once to the terminal, only a hash stored, `revoke` → 401 immediately; see `public-mcp-key.md`). 401 audits carry a value-free `shape` diagnosis (length / prefix class incl. `hsurr` surrogates / quotes / duplicate Bearer / `match` for expired or after-cleaning matches; "Troubleshooting" in the same doc).
