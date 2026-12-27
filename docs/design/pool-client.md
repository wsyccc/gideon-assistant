# Account pool API client

> Gideon has one channel to the cloud account pool: `src/gideon/agents/poolclient.py` (MCP Streamable HTTP on friday, `10.0.1.9:8766/mcp`).
> Pool-side wiring: `docs/integration/{mcp,gideon}.md` and `docs/design/poolapi.md` in the pool repo. The pool runs only on friday, everyone else uses the API, and pool upgrades need no Gideon change.

## Behavior

- Address from the account table `fleet.machines.friday.mcp_http` (env `GIDEON_POOL_MCP_URL` overrides), key from a 0600 file (`GIDEON_POOL_MCP_KEY_FILE` → table `key_file` → `~/.config/model-accounts/mcp.key`); ⛔ the key never enters logs / exceptions / the repo.
- Stateless protocol 2026-07-28: each request carries `params._meta` and the `MCP-Protocol-Version` / `Mcp-Method` / `Mcp-Name` headers; result from `structuredContent`, else JSON in `content[].text`; `isError` / JSON-RPC error → `PoolToolError`.
- **Pool unreachable**: connect error / timeout / 5xx = `PoolUnreachable`; callers may pass `wait_s` for backoff from 30s doubling up to 10 minutes. ⛔ No fallback to old local code, ⛔ no guessing accounts. 401 / 403 = `PoolAuthError`, no retry.
- Write calls (release ticket / report) that can't be sent: `send_or_spool` writes `$GIDEON_STATE_DIR/pool-spool.jsonl` (0600), `flush_spool` replays in order once connected; bad lines / explicit errors are dropped; see `pool-spool.md`.
- The tool list is fetched live (`tools_list`), not turned into code; this module has only the thin wrappers callers use (`board` / `account_list` / `pool_info`; one function per new tool).

## Division of work (rule `safety.agent-via-runner`)

- **The pool manages accounts**: which account of a vendor, rate-limit cooldown, quota, credential delivery; Gideon only asks for an account (`flow_start` etc.) and reports back (`flow_report`), ⛔ no local cooldown / rotation / rate-limit word list / credential files.
- **Gideon manages order**: coding / runtime chain (`runner.CHAIN`), review chain (`engine_prefs.toml [dev_review]`), which model to use.
- Locked by `tests/test_pool_boundary.py` (AST scan: rotation / cooldown names, rate-limit words, credential file names; ALLOW only shrinks).

## Migration pieces

Lock: the AST check in `tests/test_pool_client.py` — ⛔ no `import model_accounts` anywhere (tests / conftest fixtures included) except `poolclient.py`; `LEGACY_IMPORTERS` is empty and `model-accounts` is no longer installed by `requirements-runtime.txt` / venv, so pool upgrades don't affect Gideon.

| Piece | State |
| --- | --- |
| Adapter + lock + dashboard reads | done |
| Failure / rate-limit judgement → `classify_text` / `classify_output` | done (below) |
| `quota.py` / claude.py banner / `codexdev.limit_reset` | done, `pool-judge-transcript.md` |
| Cooldown / rotation (`flow_start` → `flow_report`) | done (below) |
| Account choice / disabling / order preference; calibration read gate (pool hook shell, `calib-gate-pool-hook`) | done |
| agy accounts / slot switching, `cooldown.py` removed | done, `agy-leg.md` |
| Quota reads / credential materialization / poolsvc retired | done, `pool-credentials.md` |
| venv dependency removed, `LEGACY_IMPORTERS` emptied | done |
| local_llm switched to friday's unified API | open |

Subprocess env (`remote.env`) and order `orders` come with account choice.

## Failure / rate-limit judgement

Criteria live only in the pool; Gideon keeps no word list. `poolclient.judge_text(text, family, scope)` calls `classify_text`, `judge_agy` calls `classify_output family=agy`, returning `Verdict.fault`:

| Pool kind | fault | Notes |
| --- | --- | --- |
| rate_limited | limited | wait until `resets_at` or switch account |
| auth_failed / quota_exhausted (no money) / org_restricted | auth | a person must log in / pay / change org settings; waiting is pointless. Exception: org-verification in `claude.classify_failure` counts as limited (as before) |
| overloaded | transient | Cloudflare / 5xx blip, not the account |
| unrecognized | "" | not an account problem |
| unreachable / auth / tool error / malformed reply | **unknown** | can't judge: `codex.classify` / `claude.classify_failure` / agy `parse` return `unknown` (runner escalates as usual); acctfault returns `unknown`, relay / dispatch only accept `in AF.FAULTS`: FATAL is re-judged as transient for now, no switch or park; the same text is asked once per 60s (not cached with `resets_at`), breaker 20→120s, `_classify` cached per round; 4 consecutive FATAL+unknown in relay park as FATAL (codex / agy too) |

Call sites: `acctfault.account_fault` (family any, scope full) and `plain_ask` (uses the pool's plain-language `fix`), `claude.classify_failure` (claude / tail), `codex.classify` (codex / full), `agy.failure_kind` / `parse` (`classify_output family=agy`: quota / auth / tool_429), `agy.reset_seconds` (agy / tail `resets_at` minus now), `codexdev._classify` (via `codex.classify`).

Kept: `codexdev.FATAL_RE` / `agydev.FATAL_RE` for permanent errors that aren't the account's (too long / no such model). Real replies replayed from `tests/fixtures/pool_classify_replay.json` (re-record with `tests/poolreplay.py`).

## Cooldown / rotation via pool flow

The pool side is a LangGraph state machine (`ticketflow`): `flow_start` gets an account, `flow_report` reports; **rate-limited / auth failed = the pool cools it, avoids it and returns a new ticket**. Gideon's `poolflow.py` is a thin mapping, no graph.

- Migrated: Claude dispatch sessions (`SessionAuth`, `relay._limited_via_pool`, `dispatch._first_run_fault`), see `relay.md` (managed accounts). Shapes in `tests/fixtures/pool_flow_shapes.json`.
- We choose the flow id: timeout → `flow_show` to recover, otherwise register for reclaim (`pool-lost.md`); ⛔ unreachable pool = no account for now, ask again in 5 minutes.
- **Later**: codex session accounts.

## Account choice / disabling / order preference

- Gideon keeps only **business preferences**: `config/engine_prefs.toml` (Claude priority windows, dispatch / ask engine order, `enginepref.py`) and the NAS tier table (which model / effort for which work: built live by `poolpick.load_table`, parsed via `order_show`, `order_for` caps at high / bans astra); choosing and disabling accounts is the pool's.
- `ClaudeBackend` / `ask` / dispatch all use flows (`OneShotAuth` / `AskAuth` / `SessionAuth`); `usable_names` / `family_usable` / `keep_usable` read `account_list.usable` (can't tell = None, ⛔ not disabled); `retire.py` / `account_order` removed; `bin/gideon-dev pool retire` lists / schedules disabling (writes need owner `confirm`).

## Quota reads

`poolclient.usage_read(family)` reads each account's 5h / 7d, reset times, staleness and reserve line; `usage_report(machine, rate_limits, login_email)` reports status-line readings (the pool matches by email; unknown returns `recorded: 0` without raising; accepts the `{rc, result}` envelope; 2s forward timeout). The exporter's `/status` `claude.<account>` reads only `usage_read`; status-line pushes are forwarded by the exporter; ⛔ nothing here reads `.credentials.json` or calls the official usage API (lock `test_nothing_in_gideon_reads_local_claude_credentials_or_official_usage_api`).

## Off-the-shelf evaluation

- Official MCP SDK (Python 3.15 compatibility unverified, one more pinned dependency) vs hand-written `urllib` (`mcp.md` §1 says it suffices): hand-written; the key stays in memory and a 0600 file.

## Source of truth and periodic checks

- Truth: the pool repo's `docs/integration/mcp.md` and live `tools/list`; address / key path = `fleet.machines.friday.mcp_http`. When the pool CHANGELOG adds tools / changes meaning, check `tools_list()` and the wrappers (tools are only added).

## Deriving facts that change / agent fallback

Address, key file and tool list are read live, not cached (parameters per `inputSchema` of `tools/list`; wrappers pass only non-None). No model here; pool down ⛔ no agent substitute, ⛔ no picking from a local snapshot: back off and raise `PoolUnreachable`, callers treat it as "no account for now".

## Change / failure handling

- friday unreachable → backoff; 401 / 403 key change is a human task; the spool is replayed by `flush_spool`; when the exporter can't read, `/status` carries `error`.
- Always pass the full account id (`Step.account_id`), ⛔ not the short name; late reports: `pool-lost.md`.
