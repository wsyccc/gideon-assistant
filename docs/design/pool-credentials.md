# Credential materialisation handed to the pool / retiring pool deployment pieces

> Split page: [pool interface client](pool-client.md). Pool contract: pool repo `docs/integration/mcp.md` §3 (credential
> files are delivered by friday's fleet-push), `gideon.md` §10.


- Codex: `agents/poolcodex.py` thinly maps `pick_family family=codex` (returns `Pick`: account id / name / tier / env) and
  `report_outcome` (ok / limited (with `until`) / auth_failed); `codex.CodexBackend` and `codexdev.CodexSessionAuth` use only
  it. The pool-delivered `CODEX_HOME/auth.json` (no refresh_token) is **symlinked** into the throwaway / session CODEX_HOME,
  ⛔ never generated / copied / refreshed; paid-slot keys only in the child env. Auth failures are only reported to the pool,
  ⛔ no local forced re-pull.
- Removed: `Creds` in `agents/creds.py` (token from the NAS DB + `credentials.json` cache; only masking / fingerprint +
  `purge_legacy_copies` remain), `codex.managed_auth`, `gideon agent sync`, `dev/poolsvc.py` (installing the pool shell /
  reinstall after upgrade / upgrade items on tags), `pool env|install|upgrade-watch`, service `pool-upgrade-watch`. The pool
  upgrades itself.
- Kept, with reasons: Claude's `claude-home/<account>` is Claude Code runtime state (no credentials, token via env), not the
  pool's `CLAUDE_CONFIG_DIR` (the owner's interactive dir on friday); the `poolhost` host slot and the model_accounts venv
  dependency were removed once the three consumers had migrated. Locked by `tests/test_pool_codex.py`.

## Off-the-shelf evaluation

- Candidates: ① credentials over the interface (the old `Creds` way) ② friday fleet-push delivers files, Gideon only takes
  "account → env / config dir" ③ each machine runs a pool shell and materialises itself.
- Maintenance: ② maintained by the pool (`fleet-push` every 30 minutes); ① the pool deliberately doesn't offer it; ③ void
  since pool v0.10.0. License: private repos, all the owner's.
- Security: ② credentials only go over ssh into 0600 files on the target, never into caller processes / logs; ① would put
  them in the caller's process and logs.
- Conclusion: use as-is, ② — the pool owner's direction (pool `mcp.md` §3); Gideon only thinly maps `pick_family` / `report_outcome`
  / `account_env`.

## Source of truth and periodic checks

- Source of truth: the pool's live `tools/list` (params per inputSchema). Check `poolcodex` and recorded shapes
  (`tests/test_pool_codex.py`) when the pool CHANGELOG adds tools / changes semantics.

## How changing facts are derived

- Env keys / `CODEX_HOME` path from the pool, and whether auth.json has arrived: read on every `pick` (`link_auth` checks the
  file live), ⛔ no cache; account availability and cooldown only as the pool says.

## Agent fallback

- No model. Pool unreachable = temporarily no account (runner escalates / relay waits), ⛔ no substitute agent, ⛔ no local
  guessing.

## What will change / failure handling

- Reply shape changes: the recorded samples in `tests/test_pool_codex.py` go red first; fix `poolcodex.parse`. fleet-push
  didn't deliver: `link_auth` answers "没有 auth.json" (no auth.json), the tier is `unavailable` without cooling the account;
  check the last delivery result in the pool's `pool_info`.
- Pool unreachable: `poolclient` retries with backoff; unsendable `report_outcome` goes to a pending queue and is sent once
  reconnected.
