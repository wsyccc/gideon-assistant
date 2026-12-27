# agy leg: pick a slot from the account pool, fall through to the next tier on quota, retired subscriptions

Design decision: when agy (Antigravity) is rate-limited the runner **switches engines** (agy → codex → claude) instead of
rotating agy's Google accounts. Until the Claude priority window in `config/engine_prefs.toml` ends, Claude goes first
(devengine `claude → agy → codex`; consult / doctor / deals / muse-popup / pool call sites too); afterwards agy returns as
primary by itself. Code: `agents/agy.py` (`AgyBackend` / `Leg`), `agents/poolagy.py` (`AgyTicket`: pick / quota hit / slot
change via the pool flow), `agents/enginepref.py` (`claude_first` / `claude_before_agy`).

## Options considered

- Candidates: (1) the pool's agy login → Gemini key ladder, reading `/usage` without spending quota; (2) Gideon's own "switch
  account = switch machine" + local cooldown; (3) the pool's cross-provider `pool.pick_for` order.
- Maintenance / license / security: all in-house; keys reach the local agy only via env, ⛔ never leave the machine or get logged.
- Decision: (1). (2) is disproven: all machines share one Google account and quota. (3) ordering stays with the runner's
  chains; re-evaluate when dispatch / the main chain adopt agy.

## Flow (`AgyBackend.run`)

1. Tier time budget not enough for even one host (`MIN_HOST_S`) → no pick, `unavailable`.
2. `AgyTicket.start()`: `flow_start` (order = this tier's slot, `machine` carries the local machine name). Pool error →
   `unavailable` (⛔ never bypass the pool); a pay-per-use key slot (not `promoted`) is returned (`failed` + 0 cost) and picked
   again with `avoid`, at most 3 times.
3. No slot in the whole order → drop that flow, record fallback in the leg ledger → `rate_limited`; the runner continues the
   same task on the next tier.
4. Per host: login slots follow `hosts()` (default server → rusty → friday); local hosts run directly (env without
   `GEMINI_API_KEY`), others via ssh (`env -u GEMINI_API_KEY agy …`); key slots run only locally and ignore the host list and
   login bookkeeping. Keys in echoed output become `***`.
5. Outcome: ok → `flow_report ok`, record restore; quota hit (agyauto `FAIL_QUOTA` or the pool's `classify_text` backstop) →
   `flow_report limited` (with the "Resets in" recovery time); the pool cools that slot and, **if it returns a new ticket for
   another slot**, runs once more (at most `MAX_TICKETS` = 2 tickets, ⛔ no host switch); on wait, record fallback,
   `rate_limited`. `FAIL_TOOL_429` (third-party tool) → `rate_limited`, not reported as quota, ticket returned; not logged in →
   remember that host for 6 hours in this process (`AUTH_BAD_S`, ⛔ not persisted) and try the next; key rejected →
   `flow_report auth_failed`, `auth`; unreachable / not installed → next host; any other failure / timeout → do not burn other
   hosts. Tickets that did not succeed are returned with `release()`. This machine ⛔ never reads `/usage` or records cooldowns
   (`cooldown.py` is deleted).

## Retired subscriptions (decided by the pool)

- Which account is retired / from which day is the **pool's** business (`registry_set_retire`, the `retire` field of the account
  table); Gideon deleted its local retirement table `retire.py` and only reads the result through `poolclient.usable_names` /
  `family_usable` / `keep_usable` (the `usable` field of the pool's `account_list`, cached 60 s). If the pool cannot tell
  (unreachable / no account of that family) = `None`: ⛔ not treated as the whole family retired, ⛔ no fallback to a local table.
  Schedule / view retirement: `bin/gideon-dev pool retire` (no arguments lists accounts; `--tool --name --at --confirm` writes
  through the pool and needs the owner's confirmation).
- The time-window order preference (a business preference) is in `config/engine_prefs.toml` (`enginepref.py`: `claude_first` /
  `claude_before_agy` / `dev_order`): inside the window devengine / ask / consult / doctor / deals / musepopup /
  `poolpick.order_for` put Claude ahead of agy, and it reverts on time by itself.
- Used by: `runner.active_chain` (families with no account are skipped), `codex._pool_accounts_from_rows` /
  `CodexSessionAuth._rows` (`keep_usable`), `SessionAuth.pick` (`family_usable("claude") is False` → wait),
  `devengine.claude_gone`. Effect: that slot is skipped silently — no error, no repeated probing.

## Sources of truth and monitoring

- Quota: the pool reads `/usage` live; key ledger: pool `apikeys` state.
- `bin/gideon agent status`, `agy` section: per-host login bookkeeping, per-slot usage (`usage_read family=agy`, ⛔ opens no
  ticket), current leg.
- Leg ledger: `<state dir>/agents/agy-leg.json` + `agy-leg.jsonl` (locked, event written before state, so an interruption
  over-records rather than drops).

## Deriving facts that change

- Recovery needs no timer: each new task asks the pool for a ticket again; once the pool reads not-full it returns to agy and
  the first success records `restored`.
- Recovery time after a quota hit: agy's "Resets in 65h1m37s" text (reported as the pool's `until`); if unrecognized no time is
  reported and the pool judges by itself, ⛔ no locally guessed 1 hour.

## Agent fallback

- agy is one tier of the chain: unusable → `rate_limited` / `unavailable`, the runner continues (consult / doctor: Codex → agy
  → Claude); if the whole chain fails the caller handles it (`agents.md`).

## What may change

- Launching agy from dispatch / ask / relay, the runner main chain and dev-review should reuse `AgyTicket` / `Leg`.
- Known gaps: ops tasks are Claude-only and would stall after Claude retires; some concurrency / time-budget edge cases.

## Tool permissions of the agy tier (the module docstring of `agy.py` is the source of truth)

- Every session carries `--settings`: `toolPermission=request-review` + `trustedWorkspaces=[]` (overriding machine-wide
  always-proceed / trusted-home settings), then allows by tier: none allows nothing; read allows only `read_file(<cwd>/**)`;
  inspect adds reads of `add_dirs` + a deny per entry of `deny_paths`; write allows read/write in cwd + `command(*)`
  (`--sandbox`); device = `--dangerously-skip-permissions` + `--add-dir` (same as Claude dontAsk / Codex danger-full-access);
  MCP is always denied (the device tier too; deny still applies when authorisation is skipped). none / read / inspect carry
  `--mode plan` (no commands run, no files change; agy has no grep / list-directory tool and only reads by path).
- Asking for a tool that was not allowed → the whole turn reports `denied_actions` with an empty answer → this tier `failed`
  (reason "tools not allowed were refused"), and the runner continues with the next tier.
- Allow / deny paths are written both as given and as the symlink's real path (`_forms`). Tool tiers / images on a machine
  without agy → no slot is picked, `unavailable` at once.
- Images: the runner copies them into a throwaway directory used as cwd; agy allows that directory and the prompt names the
  files so it reads them with read_file.
- Search: agy's built-in search_web (Google) cannot be turned off; with `AgentTask.no_search` or `consult_web=False` (the source
  text must not go online) the agy tier is skipped; other offline tasks may still use agy (`web=False` only withholds network
  tools; the text is sent to Google anyway, and search also goes only to Google), and the prompt gets `NO_SEARCH_HINT` telling
  it not to search.
- Tier `agy.<tier>` (default / review / doctor / dev; current values in `models show`, `model-tiers.md`); a missing tier falls
  back to `agy.default`.

Unavailable, failed, rate limited, timed out or invalid output falls through; each tier's redacted result is in
`AgentResult.attempts`. Before anything goes to the cloud, labelled plaintext credentials and PEM private keys are masked
(`feishu-confirm-binding.md`).
