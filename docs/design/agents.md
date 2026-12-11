# Unified agent calls (gideon.agents.runner) and Gideon's own model-account layer

Every LLM / agent use in Gideon (patrol alert triage, photo-backup parsing, gateway fallback, check-in supervisor ...) goes through one entry point, so ordering, account switching and auth exist once.

**Cloud account pool: the standalone package `model_accounts v0.6.1`** (pinned by tag in `requirements-runtime.txt`):
- `poolhost.py` injects all 20 host slots of `model_accounts.host.SLOTS` (`project_name="gideon"`, `host_root`, `pgcli`, `notifier`, `secret_fetch`, ...).
- Model orders live in `src/gideon/modelorders.json` (`poolpick.py`, CLI `bin/gideon-dev pool pick|order-show|order-set|board`):
  **every cloud reasoning tier is permanently capped at `high`** (no `xhigh`/`max`/`astra`): coding `claude-opus-5-5 high -> gemini-4-neon high`, codex max `gpt-6.2-sol high` (chores `gpt-6-luna high`), claude `claude-opus-5-5 high`, gemini `gemini-4-neon high`; the runtime workhorse is still Qwen4 on friday.
- Account switching / cooldowns / reserve line (`reserve.RESERVES`, judged only in the pool) / reservation and `finish(usage=...)` all belong to the pool; `cooldown.py` dropped codex, `claude.py` dropped `DEFAULT_ACCOUNTS`.
- `pool.Undefined` -> DM the owner via Gideon's Lark bot in a thread -> `apply_owner_reply` (`order set --by owner`) persists, commits and resumes. `~/.config/gideon/model-accounts.env` points at the shared `MODEL_ACCOUNTS_LEDGER_DIR` / `MODEL_ACCOUNTS_CALIBRATION_DIR` (Gideon never runs calibrate/collect/refresh itself); `.claude/settings.json` installs `hook calib-gate` (non-zero folds to 2).

> Pages: this page · [Tool permissions, usage and machine gates](agents-usage.md)

## Order (fixed in `runner.CHAIN`)

| Tier | What | Auth | When unavailable |
| --- | --- | --- | --- |
| 1 qwen | Local Qwen on Friday (OpenAI-compatible API) | LAN, `~/.config/gideon/gateway.toml`; `api_key_file` (600) | No config -> skip; 429 / 503 -> `rate_limited`, fall through at once |
| 2 codex | `codex exec`, throwaway CODEX_HOME, accounts rotated by the pool | Each account's **current access_token** from the NAS source of truth (no refresh_token) | All expired / cooling / limited -> next tier |
| 3 claude | `claude -p`, Gideon's own config dir, switches account on rate limit / auth failure | Each account's setup-token from the NAS source of truth | No tokens / all cooling -> overall failure |

Fall through on unavailable, failed, rate limited, timed out or invalid output. Exceptions are redacted and recorded as `failed`; each tier's result and duration is in `AgentResult.attempts`.
Before anything goes to the cloud, labelled plaintext credentials and whole PEM private keys are masked (`feishu-confirm-binding.md`). If everything fails, the caller handles the fallback.

## Qwen tier: the shared inference service on friday

- **Shared** with dev-harness, **each with its own key**; Gideon calls it only through `runner.QwenBackend`.
- **Key**: `api_key_file` in `gateway.toml` (preferred) points to a 600 file; wrong permissions -> refuse (fall through); `api_key_env` second. The key never appears in logs / exception text / `Attempt.detail`.
- **Retries belong to the `local_llm` library** (never wrap another retry around it); advice=defer_or_fallback -> `rate_limited`, fall to codex at once; anything else `failed`.
- **Every call passes priority / purpose / budget_s**: `AgentTask.priority` (default interactive, budget capped at 90s; batch jobs use `background`); thinking level follows server caps; truncation is not success; usage goes to `llm_usage.jsonl`.
- **Tool loop**: tools != none goes to `qwen_tools.run_tools` -> local_llm Pi loop (allowlist / sandbox / output caps enforced by the library); the search tier uses `websearch.run`.

## Model tier table

See `model-tiers.md`.

## Where credentials come from (`src/gideon/agents/creds.py`)

- **Source of truth**: the isolated schema `dev_harness_secret` in the NAS PostgreSQL (`10.0.1.5:5433`, DB `devharness`): table `claude_tokens` (one setup-token per account) and `codex_auth` (one ChatGPT login per account). It is the single source of truth for claude / codex auth; login / mint / refresh belong to dev-harness, Gideon is **read-only**.
- **How it connects**: a `psql` subprocess, SQL via stdin, values via stdout; tokens never in argv or logs. Uses the existing `dev_harness_token` line in the host's `~/.pgpass` (Gideon creates no roles and changes no pg_hba). The MacBook is not in pg_hba -> `ssh server-remote psql`.
- **Three read-only layers**: the script has only `SELECT`; `SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY` then `BEGIN READ ONLY`, so writes are rejected by the DB; tests lock that the script has no INSERT / UPDATE / DELETE and never names the `refresh_token` column.
- **Codex reads client columns only**: `account, id_token, access_token, account_id, last_refresh, access_exp, refresh_state, rev` -- never `refresh_token`. Gideon **never holds** a refresh_token, so it physically cannot burn one.
- **Local copy**: `<state dir>/agents/credentials.json` (state dir = `GIDEON_STATE_DIR` or `~/.local/state/gideon`), dir 0700, file 0600, atomic writes. Refetched before use if older than 1 hour (`CACHE_TTL_S`), and once forcibly when an account fails auth (the source may have just rotated). NAS unreachable -> use the existing copy (Codex access_tokens carry their own expiry and are skipped once expired); status notes "NAS query failed". No cron job needed.

## Codex refresh-token rotation risk and how it is avoided

Fact: a ChatGPT-login refresh_token is **single-use and rotates**; any 401 in a codex process holding one triggers a refresh and writes the new token locally -- the NAS copy is instantly invalid. dev-harness refreshes in exactly one place and writes back to the NAS.

Gideon's usage (`src/gideon/agents/codex.py`), per call:

1. Pick an account from the local copy: skip any whose access_token has less than `max(task timeout + 15 min, 30 min)` left, or that is cooling down;
2. Build a throwaway CODEX_HOME under `<state dir>/agents/codex-run/<random>/` (0700, not /tmp) with a **managed** `auth.json` (0600): `auth_mode = "chatgptAuthTokens"`, `refresh_token = ""`, `last_refresh` set to an instant (null makes every call 401). In this mode codex **never initiates a refresh**;
3. The child env sets `CODEX_REFRESH_TOKEN_URL_OVERRIDE` to a dead local port;
4. Afterwards compare the auth.json fingerprint: if changed, note "⚠ codex rewrote auth.json" (harmless -- no refresh_token inside); then delete the dir. kill -9 / SIGTERM skips finally -> the dir records the owner PID (`gideon-owner.pid`) and the next Codex call first removes leftovers whose owner is gone;
5. Never write back to the NAS, never touch `~/.codex*`.

Conclusion: **no refresh can be triggered** (nothing to refresh + refresh URL is a dead port), so the Codex tier is enabled.

## Account switching, cooldowns and long sessions (`model_accounts` + `cooldown.py`)

- **Claude / Codex switching and cooldowns belong to the pool**: Claude via `poolpick.pick_task` -> `model_accounts.pool.pick_for`/`finish` (`SessionAuth` reuses the same path across `--resume` turns); Codex via `model_accounts.codexpool.pick`/`report`/`classify` (account-level vocabulary supplemented in `acctfault.py`). Long `rc=0` output is judged from stderr only, so answer text mentioning auth never causes a false cooldown.
- **`cooldown.py`**: codex half removed; only local `agy` cooldowns remain (file lock, atomic writes).
- **Retired subscription accounts** (`retire.py`: all Claude, the main codex account; from end of December they are no longer handed to the pool and the slot is skipped) and agy leg switching: `agy-leg.md`. Renewal -> edit `retire.SCHEDULE` and commit.
- **Account order**: the only sources are the pool config (`ACCOUNT_ORDER`, space-separated, e.g. `claude_all claude`) and `src/gideon/modelorders.json`; the repo has no `DEFAULT_ACCOUNTS`.
