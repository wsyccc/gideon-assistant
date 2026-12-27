# Unified agent calls (gideon.agents.runner) and Gideon's own model-account layer

All LLM / agent use in Gideon goes through one entry point, so ordering, account switching and auth exist once.

**Cloud account pool: the standalone package `model_accounts`**:
- Host-slot injection is retired: Gideon does not import `model_accounts` and reaches the pool only over MCP (`poolclient.py`); `LEGACY_IMPORTERS` is empty, the machine name comes from `hostid.machine_name()`.
- Model names / thinking levels live only in the NAS tier table (`model-tiers.md`), engine order in `model-panel.md`; the pool call-site structure is `poolpick.SITE_TIERS` (CLI `bin/gideon-dev pool …`):
  **every cloud reasoning tier is permanently capped at `high`** (no `xhigh`/`max`/`astra`); the runtime workhorse is still Qwen4 on friday.
- Account switching, cooldowns, reserve line, reservation, usage and retirement all belong to the pool; `cooldown.py` is gone.
- Unregistered call site -> the Gideon Lark bot DMs the owner and stops; ledger / calibration directories follow the pool home's `.env` (`model-accounts-handover.md`; Gideon never runs calibrate/collect/refresh itself); `.claude/settings.json` installs `hook calib-gate` (non-zero folds to 2).

> Pages: this page · [Tool permissions, usage and machine gates](agents-usage.md)

## Order (`CHAIN` / `REVIEW_CHAIN` / `CLOUD_CHAIN` are defined only in the runner)

| Tier | What | Auth | When unavailable |
| --- | --- | --- | --- |
| 1 qwen | Local Qwen on Friday (OpenAI-compatible API) | LAN, `~/.config/gideon/gateway.toml`; `api_key_file` (600) | No config -> skip; 429 / 503 -> `rate_limited`, fall through at once |
| 2 codex | `codex exec`, throwaway CODEX_HOME; pick / switch / cooldown via the pool's `pick_family` / `report_outcome` | The `auth.json` the pool delivers to this machine (no refresh_token), symlinked into the throwaway dir; paid slots use the pool's env | No account / all full / limited -> next tier |
| 3 agy | Logged-in agy (`agy.py`); tool tiers / images only on this machine | Slot chosen by `pool.pick("agy")` | Wait / quota hit -> `rate_limited`, next tier |
| 4 claude | `claude -p`, Gideon's own config dir; on rate limit / auth failure reports to the pool, which switches account | env given by the pool's flow ticket | No account / all cooling / pool retired it -> overall failure |

When subscriptions come with free API credit, one extra tier calling `openai_api` directly sits in front of the whole chain (`openai-api.md`).

Inside the window claude goes before agy, and families the pool says are retired are not listed: the order is computed by `runner.active_chain` (tier-by-tier self-callers use it too; tests pin `_wall`). Code review (dev-review) reads its own order from `engine_prefs.toml [dev_review]`, permanently codex → claude → agy (`dev-review.md`). agy permissions / images: `agy-leg.md`.
Images are shrunk to a budget before going into local Qwen (`imagefit.py`, all images together capped by `IMAGE_BUDGET_TOKENS`; cloud tiers get the originals).

## Qwen tier: the shared inference service on friday

- **Shared** with dev-harness, **each with its own key**; Gideon calls it only through `runner.QwenBackend`.
- **Key**: `api_key_file` in `gateway.toml` (preferred) points to a 600 file; wrong permissions -> refuse (fall through); `api_key_env` second. The key never appears in logs / exception text / `Attempt.detail`.
- **Retries belong to the `local_llm` library** (never wrap another retry around it); advice=defer_or_fallback -> `rate_limited`, fall to codex at once; anything else `failed`.
- **Every call passes priority / purpose / budget_s**: `AgentTask.priority` (default interactive, budget capped at 90s; batch jobs use `background`); thinking level follows server caps, **medium at minimum** (`AgentTask.think` accepts only medium / high / xhigh; minimal / low raise at construction; unset = `think_for`; search / Pi tiers carry a level too, ⛔ thinking is never off); truncation is not success; usage goes to `llm_usage.jsonl`.
- **Tool loop**: tools != none goes to `qwen_tools.run_tools` -> local_llm Pi loop (allowlist / sandbox / output caps enforced by the library); a failure carries its class and empty text; the search tier uses the library's `websearch.run`.
- **Not done**: key source of truth in the DB + local cache.

## Model tier table

See `model-tiers.md`.

## Where credentials come from: only the pool (`agents/creds.py` now only masks / fingerprints)

- **Account credentials live only in the pool** (friday), which owns and refreshes Claude setup-tokens and Codex `auth.json`; its fleet-push delivers the files to each machine (Codex `auth.json` without refresh_token). Gideon ⛔ never reads credential tables in the NAS DB, ⛔ never generates / caches credential files (`creds.purge_legacy_copies` removes old copies), ⛔ never refreshes tokens.
- **How they are obtained**: through the pool MCP (`poolclient`, see `pool-client.md`). Claude = the flow ticket's env (token only in the child env); Codex = `poolcodex.pick` (`pick_family family=codex`) returns account name + `CODEX_HOME` / env. On auth failure only `report_outcome auth_failed` is sent; the pool decides about re-authorisation and re-delivers.
- ⛔ `base.py` still strips API keys before starting child processes; `<state dir>/agents/claude-home/<account>/` holds only Claude Code runtime state, no credentials. The pool's `CLAUDE_CONFIG_DIR` (the owner's interactive directory) is not used, so dispatch sessions switch accounts without moving transcripts.

## How one Codex call uses the pool-delivered credentials (`src/gideon/agents/codex.py` / `poolcodex.py`)

1. `poolcodex.pick(caller, allow_paid, avoid)` → account name, the pool-given `CODEX_HOME` (the directory `auth.json` was delivered to) and env; no answer / all full → this tier is `unavailable` / `rate_limited` (⛔ no guessing an account locally);
2. Build a throwaway `<state dir>/agents/codex-run/<random>/` (0700; ⛔ not under /tmp), write Gideon's own read-only-sandbox `config.toml`, and **symlink** the pool's `auth.json` into it (⛔ contents are never copied); paid slots link nothing, the key is in the pool-given env;
3. The child env sets `CODEX_REFRESH_TOKEN_URL_OVERRIDE` to a dead local port (codex cannot refresh against OpenAI);
4. Afterwards delete the whole directory (symlink included) and leave the pool's file alone; after a kill -9 the owner PID in the dir (`gideon-owner.pid`) lets the next call clear the leftovers;
5. The result is reported with `report_outcome`: rate limit `limited` (the pool cools the account until the server's real reset time and skips it next pick), auth failure `auth_failed`, success `ok`; within one task picks again with `avoid`, at most 6 times.

## Account switching, cooldowns and long sessions (pool interface)

- **Switching and cooldowns**: Claude via the pool flow (`poolflow`), Codex via `pick_family` / `report_outcome` (`poolcodex`); account-fault judgement belongs to the pool, see `pool-client.md`. For long `rc=0` output the account state is judged from stderr only.
- agy pick / quota hit / slot change go through the pool flow (`poolagy.AgyTicket`, see `agy-leg.md`); ⛔ no cooldowns recorded locally.
- **Dispatch Claude tickets** (`SessionAuth`): one ticket per session (the preflight keeps it for the session that follows, resumes reuse it), settled only at close. Details and per-account wait reasons in `dispatch-server.md`.
- **Retired subscription accounts** are decided by the pool (`registry_set_retire`; read-only via `poolclient.family_usable`); the Claude priority window is in `config/engine_prefs.toml` (`enginepref.py`); one-shot Claude calls and ask pick via the pool flow (`OneShotAuth` / `AskAuth`); agy leg switching: `agy-leg.md`.
- **Account order**: the only sources are the pool config (`ACCOUNT_ORDER`, space-separated, e.g. `claude_all claude`) and the model-order settings above; the repo has no `DEFAULT_ACCOUNTS`.
