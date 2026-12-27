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
- All quota via the account pool: `claude.<account>` = pool `usage_read` (`poolclient.usage_read`, 5 s cache) mapped to old keys; `model_accounts` / `credit_lots` = `pool_status board` (`credit_est.lots[*]`); the reserve line shows as "at reserve line (kept for the owner)", ⛔ not as exhausted, ⛔ no own comparison against 90; `usage_pool` says whether this read worked; unreadable → `unavailable` + note, ⛔ no fallback to local snapshots.
- Status-line pushes (`claude_statusline.py`) carry the `.claude.json` login email; `accept_push` validates and forwards to the pool's `usage_report` (pool matches by email, ⛔ not by directory; unknown 409, pool down 503 retry with backoff; no local quota store); `CLAUDE_CODE_OAUTH_TOKEN` etc. sessions send no numbers. Non-server machines go via `ssh server-remote` → `--relay` (8765 only open to HA). Install with `install_statusline.py` (original command into `--inner`, ⛔ don't change the dev harness wrapper); dashboard `data_note` + HA `ha_usage_cards.py`.
- The exporter ⛔ never reads / writes any `.credentials.json` / `.oauth-token`, ⛔ refreshes tokens, ⛔ calls Anthropic's usage / profile APIs, ⛔ pushes "please re-login" (locked by `test_nothing_in_gideon_reads_local_claude_credentials_or_official_usage_api`).
- Host metrics include `cpu_temp_c` / `cpu_temp_error`: server reads coretemp, rusty runs macmon over ssh; unreadable = null plus a reason, never 0 (field table in the README). macmon hosts also emit `gpu_percent` / `gpu_temp_c` / `gpu_power_w` / `gpu_error` from the same sample, likewise null plus a reason when unreadable.
- Remote hosts (rusty / friday) reuse the same collection when `usage_metrics = true` in `config/machines.toml`; an offline host only nulls its own fields + error.
