# agy leg: pick a slot from the account pool, fall through to the next tier on quota, retired subscriptions

Design decision: agy (Antigravity) is the primary engine; when agy is rate-limited the runner **switches engines**
(agy → codex → claude) rather than rotating between agy's Google accounts. The primary `codex` subscription and all Claude
subscriptions are being retired at year end, leaving only `codex_a` / `codex_b`.
Code: `src/gideon/agents/agy.py` (`AgyBackend` / `pool_pick` / `pool_report` / `Leg`), `src/gideon/agents/retire.py`.

## Options considered

- Candidates: (1) the `model_accounts` pool's `agypool.pick` / `report` (= `model-accounts agy pick`: login → Gemini key ladder,
  reads `/usage` without spending quota); (2) keep Gideon's own "switch account = switch machine" + local cooldown; (3) the pool's
  cross-provider order `pool.pick_for` (driven by `modelorders.json`).
- Maintenance: (1)(3) accounts-dev (shared with dev-harness); (2) Gideon. Licenses: all in-house. Security: keys only reach the local
  agy via env; ⛔ never leave the machine, ⛔ never logged.
- Decision: (1). (2) is disproven: all four machines are logged into the same Google account with one shared quota, so switching
  machines yields no quota and wastes calls. (3) cross-provider ordering stays with the runner's chains (consult / doctor chains
  have their own deliberate orders); re-evaluate when dispatch / the main chain adopt agy.

## Flow (`AgyBackend.run`)

1. Tier time budget not enough for even one host (`MIN_HOST_S`) → no pick, `unavailable`.
2. `pool_pick`: `agypool.read_usage()` first, then `pool.pick("agy", allow_paid=ALLOW_PAID=False, usage=…)`; the host root is injected
   via `poolhost`. Error → `unavailable` (⛔ never bypass the pool).
3. `Wait` → record fallback in the leg ledger + if the pool gave a recovery time, set local backstop cooldown `agy:google` →
   `rate_limited`; the runner continues the same task on the next tier.
4. Login slot chosen, but local `/usage` unreadable and the backstop cooldown still active → `rate_limited` (when readable, the pool wins and the backstop does not block).
5. Per host: login slots follow `hosts()` (default server → rusty → friday); local hosts run directly (env without `GEMINI_API_KEY`),
   others via ssh (`env -u GEMINI_API_KEY agy …`); key slots run only locally and ignore the host list and login cooldowns. Keys in echoed output become `***`.
6. Outcome: ok → `report ok`, clear the backstop recorded before this run (`Cooldowns.clear_if_older`, same lock), record restore;
   quota hit (agyauto `FAIL_QUOTA` or this module's QUOTA_RE) → `report limited`, backstop until "Resets in", record fallback,
   `rate_limited`, ⛔ no host switch; `FAIL_TOOL_429` (third-party tool) → `rate_limited`, not counted as quota; not logged in → cool
   that host for 6 hours (reason prefixed `auth:`) and try the next; key rejected → `report auth_failed`, `auth`; unreachable / not
   installed → next host; any other failure / timeout → do not burn other hosts.

## Retired subscriptions (`retire.py`)

- `SCHEDULE`: primary codex account `codex` and all Claude accounts (`*`), from local 2026-12-31 24:00 (BC is permanently UTC-7; the
  offset is hardcoded instead of relying on each host's tzdata).
- Used by: `codex._pool_accounts_from_rows` (runner Codex tier), `CodexSessionAuth._rows` (dispatch Codex sessions, incl. precheck
  `next_free_at`; when only retired accounts remain, pass `accounts=[]` to the pool, ⛔ not None which lets the pool discover accounts),
  `ClaudeBackend.run` (before resolving model order; re-checked on every retry), `SessionAuth.pick` (⛔ no fallback to
  `token_source="store"`). Effect: that slot is skipped silently — no error, no repeated probing.
- The pool itself is untouched; formally retiring accounts in the pool belongs to accounts-dev. Renewal → edit `SCHEDULE` and commit.

## Sources of truth and monitoring

- agy login quota: the pool reads `/usage` live (the server side is the truth); key ledger: pool `apikeys` state (under the host root).
- Inspect: the `agy` section of `bin/gideon agent status` = host cooldowns + pool pick view (`record=False`, with `backstop`) + current leg state.
  ⛔ Do not inspect keys with bare `model-accounts agy pick`: without a host root (`AGENTKIT_HOST_ROOT`) it raises HostRootUnset and cannot judge the key ledger.
- Leg ledger: `<state dir>/agents/agy-leg.json` (current) + `agy-leg.jsonl` (one line per switch; locked, event written before state, so an interrupted run over-records rather than drops).

## Deriving facts that change

- Recovery needs no timer: each new task picks again; once the pool reads not-full it returns to agy and the first success records `restored`.
- Backstop unblock time: pool `Wait.until`, or agy's "Resets in 65h1m37s" text; unrecognized → `DEFAULT_LIMIT_S`.

## Agent fallback

- agy is itself one tier of the fallback chain: when unusable it returns `rate_limited` / `unavailable` and the runner continues the chain
  (consult / doctor: Codex → agy → Claude; after Claude retires that slot is `unavailable`); if the whole chain fails the caller
  handles it (see `agents.md`).

## What may change

- Launching agy from dispatch / ask / relay and from the runner main chain / dev-review should reuse `pool_pick` / `pool_report` / `Leg`,
  order agy → codex → claude.
- Known gaps: ops tasks are Claude-only and would stall at the queue head after Claude retires; some concurrency / time-budget edge cases remain open.
