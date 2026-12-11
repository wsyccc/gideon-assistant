+++
id = "ai-usage-exporter"
title = "AI usage / host metrics exporter"
summary = "pm2 ai-usage-exporter on server: exports Ubuntu / Rusty metrics and Claude account quotas to the HA dashboard."
expert = "gideon-ha"
paths = ["services/ai_usage_exporter/**"]
design = ["services/ai_usage_exporter/README.md"]
tests = ["tests/test_ai_usage_exporter.py", "tests/test_ai_usage_statusline.py"]
+++
- Interpreter `bin/gideon-python` (psutil in requirements-runtime.txt); runtime dir on server `~/services/ai_usage/`; `.env` is not in the repo and holds only non-secret settings.
- `AI_USAGE_TOKEN` / `CLAUDE_PUSH_TOKEN` come from the secret table `ai-usage.env`; the exporter / statusline read the 600 cache `~/.config/gideon/ai-usage.env` first (override with `AI_USAGE_SECRET_ENV`); the cache wins on duplicate keys.
- Quota board: `/status` has a `model_accounts` key = raw output of `model_accounts.quotaboard.load` (5 s cache, `{generated_at, collectors, accounts}`), passing through `credit_est.lots[*]` and the reserve line `reserved`/`reserve_note` (shown as "at reserve line (kept for the owner)", ⛔ not as exhausted, ⛔ no own comparison against 90); during the transition the old `claude.<account>.rate_limits` keys are mapped from the board; the unusable OAuth supplementary endpoints were removed (`poll_claude_usage` / `fetch_claude_usage` / `fetch_remote_claude_usage` / `credential_health`).
- Transitional quota source = status-line pushes from each machine (`claude_statusline.py`): they carry the `.claude.json` login identity; the exporter's `accept_push` maps by org_uuid + account_uuid (⛔ not by directory name) and rejects unknowns; sessions authenticated via `CLAUDE_CODE_OAUTH_TOKEN` etc. send no numbers. Non-server machines go through `ssh server-remote` -> `--relay` (8765 is only open to HA). Install per machine with `install_statusline.py` (the original command goes into `--inner`, ⛔ the dev harness wrapper is not changed); dashboard notes in `data_note` + HA `ha_usage_cards.py`.
- The exporter ⛔ never refreshes tokens, ⛔ never writes `.credentials.json`, ⛔ never pushes "please re-login". The ingest guard is in `store_snapshot`, which reads only each account's own login `.credentials.json`, ⛔ never `.oauth-token`, ⛔ never migrates to the secret table.
- Host metrics include `cpu_temp_c` / `cpu_temp_error`: server reads coretemp, rusty runs macmon over ssh; unreadable = null plus a reason, never 0 (field table in the README). macmon hosts also emit `gpu_percent` / `gpu_temp_c` / `gpu_power_w` / `gpu_error` from the same sample, likewise null plus a reason when unreadable.
- Remote hosts (rusty / friday) reuse the same collection when `usage_metrics = true` in `config/machines.toml`; an offline host only nulls its own fields + error.
