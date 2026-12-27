+++
id = "public-mcp"
title = "Unified public MCP entry point"
summary = "Alex's clients (\"owner\" profile) / the Muse cloud reach Gideon via gideon.home.example/mcp: OAuth 2.1 (dynamic registration + PKCE + Alex-passphrase authorize page), per-client profile allow-lists, rate limits, audit, alerts, kill switch; strong-model security review before launch."
expert = "gideon-dev"
paths = ["src/gideon/mcpgw/**", "config/mcp_gateway.toml", "bin/gideon-mcp", "services/public_mcp/**"]
design = ["docs/design/public-mcp.md", "docs/design/public-mcp-profiles.md", "docs/design/public-mcp-killswitch.md", "docs/design/public-mcp-key.md", "docs/design/notify-flow.md"]
tests = ["tests/test_notifyflow.py", "tests/test_mcpgw.py", "tests/test_mcpgw_killswitch.py", "services/feishu_bot/test_mcpgw_button.py", "tests/test_mcpgw_probe_cred.py", "tests/test_mcpgw_tokshape.py", "tests/test_mcpgw_owner.py", "tests/test_mcpgw_confirm.py"]
+++
- Allow-lists in `config/mcp_gateway.toml` (profiles `owner`, formerly grok, and `muse`), tool definitions in `mcpgw/tools.py` (read / direct / confirm); **tools whose capability isn't enabled are invisible to everyone**; other profiles' tools 403; identity comes only from the key's profile, ⛔ never from what the request claims.
- Important writes (send mail / calendar add, change, delete / backlog add, delete) only send a confirm card (`mcpgw/confirm.py`, graph `mcp-confirm`) and run when Alex presses 「确认执行」 (confirm and run); direct writes are only `DIRECT_WRITE_CAPS`; vehicle-control / host capabilities (`FORBIDDEN_CAPS`) refuse to start even if configured.
- Exact paths only; unauthorized 401 with no tool list / version; dynamically registered clients have zero permissions until Alex's passphrase + a profile; refresh tokens rotate once, a replay revokes the whole family.
- Strict parameter schemas (unknown keys / types / ranges / control characters rejected); results pass only registered keys (Muse's `check_floor` returns yes / no only); write tools get a stable request_id and go through the executor.
- Muse's `ask_owner` and `scrub_outbound` may carry a Messenger chat ID; allowed addresses are verified against the approval.
- Kill switch = flag file; once set every request reads back 403; audit `audit.jsonl` has no tokens. The Lark one-tap shutdown button = executor `mcpgw.kill` (Alex only, reads back 403, no resume on the card); daily public probe `probe-daily` (details in `public-mcp-killswitch.md`). Service = pm2 `public-mcp` (server, template `services/public_mcp/`).
- Muse long-lived Bearer key: `bin/gideon-mcp issue-key --profile muse` (muse only, needs the passphrase, plaintext written once to the terminal, only a hash stored, `revoke` → 401 immediately; see `public-mcp-key.md`). 401 audits carry a value-free `shape` diagnosis ("Troubleshooting" in the same doc).
- Alert sending is the graph `alertflow.py` (`kill` does not depend on the graph library).
