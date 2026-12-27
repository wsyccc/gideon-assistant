# Codex hook trust mechanism (split from `docs/design/agent-gate-parity.md`)

When hooks are not trusted, `codex exec` **silently skips** project-level `.codex/hooks.json` hooks (no error, no block).
This page covers how trust is stored, how we check it, and why trust is not written automatically.

## Options considered

To answer "does Codex on this machine trust this repo's hooks?":

1. **Reimplement Codex's trust hash** (port `hook_hash` / `version_for_toml` from `codex-rs` to Python and compare with
   `trusted_hash` in `~/.codex/config.toml`). Feasible (the source was cross-checked, see below), but maintaining someone
   else's hash silently breaks when Codex changes the algorithm, and adds our own TOML parsing surface.
2. **Use Codex's own `codex app-server` → `hooks/list` JSON-RPC method.** Built in (`codex features list` shows `hooks` as
   stable); it returns `currentHash` / `trustStatus` already computed and follows any algorithm change automatically.
3. No third-party tool does this (it is Codex-internal).

Decision: option 2. `codexhooks.py` starts one `codex app-server --stdio` and asks `hooks/list`; it never recomputes hashes.
The source reading in option 1 is only a cross-check for understanding. Free (uses the installed `codex` binary) and no new
security surface (read-only; never writes `~/.codex/config.toml`).

## Observed state

| Machine | codex version | trust state of the two `.codex/hooks.json` hooks |
| --- | --- | --- |
| Mac | — | trusted (the trust prompt was approved in an interactive codex run) |
| server | 0.151.0 | untrusted (confirmed with `hooks/list`; nobody had approved it interactively) |
| rusty | 0.154.0 | untrusted |

Untrusted behavior of `codex exec` (verified on server): `apply_patch` writes the file, rc=0, **zero hook log lines**
(even with `RUST_LOG=codex_hooks=debug`) — the hook is not "run and allowed", it is **never invoked**. This differs from
Claude, whose `.claude/settings.json` hooks always run. Lesson: "all three agents have hooks wired" ≠ "all three are
actually gated"; Codex adds a trust precondition.

## Trust storage format and hash (cross-check only, not our source of truth)

`~/.codex/config.toml`:

```toml
[hooks.state."<absolute path of hooks.json>:<event label>:<group_index>:<handler_index>"]
trusted_hash = "sha256:<hex>"
```

- The event label in the key is snake_case like `pre_tool_use` / `session_start` (`codex-rs/hooks/src/lib.rs::
  hook_event_key_label`), not `PreToolUse`; `group_index` / `handler_index` are the hook's indices in the event array and
  its `hooks` array (Gideon's `.codex/hooks.json` has one group with one handler per event, so `0:0`).
- `current_hash`: the hook's **normalized declaration** (event name + matcher + the single handler's config, with defaults
  such as `timeout` and `async` filled in; the declared text, **not** the command after `${VAR}` expansion) serialized to
  TOML, then to JSON with keys sorted recursively, UTF-8, sha256, prefixed `sha256:` (`codex-rs/config/src/fingerprint.rs::
  version_for_toml` + `codex-rs/hooks/src/engine/discovery.rs::hook_hash`). **The hash does not depend on the machine path**:
  server and rusty produce identical `currentHash` values; only the absolute path in the key differs.
- Changing command / matcher / timeout in `.codex/hooks.json` → `current_hash` changes → the old `trusted_hash` stops
  matching (`trustStatus` drops from `trusted` to `modified`). That is why the hash is never hardcoded in Gideon:
  `codexhooks.query()` asks codex for the **current** `currentHash` each time, no caching, no precomputation.

**No need to implement the hash ourselves**: `codex app-server` (JSON-RPC over stdio) has a `hooks/list` method
(`codex app-server generate-json-schema --out <dir>` yields the full `HooksListParams` / `HooksListResponse` schema).
Given a `cwds` list, each returned `HookMetadata` carries `currentHash` + `trustStatus` (`untrusted` / `trusted` /
`modified` / `managed`) + `key`. That is exactly what `codexhooks.query()` does; verified on server and rusty (no login
needed; `initialize` with a dummy `clientInfo` is enough). There is no matching `hooks/trust` write method (the generated
schema has only `hooks/list`); the TUI's "trust this hook" action (internal names `TrustHook` / `SetHookTrusted`, visible
via `strings`) writes `~/.codex/config.toml` directly.

## How worktree paths are covered

Verified on server with cwd = a dispatch linked worktree under `~/.local/state/gideon/worktrees/`: `hooks/list` returns
`sourcePath` = the **main clone's** `.codex/hooks.json`, not the worktree's copy (the worktree has an identical checked-out
file, but Codex's project config layer does not use it). So **once the main clone is trusted, every dispatch worktree is
covered** — no per-worktree trust step. Re-verified on rusty with a temporary linked worktree.

## Dispatch sessions (their own CODEX_HOME)

Trust lives in the `config.toml` of the **CODEX_HOME**; it follows the directory, not the account: each dispatched Codex
session has its own CODEX_HOME (`codex-dev.md`, "how to start"), so trusting the default `~/.codex` does not cover it (such a
session directory reports every hook untrusted). Code therefore writes the **session's own** directory (⛔ never
`~/.codex/config.toml`, which belongs to dev-harness):

- `CodexSession.prepare()` → `trust_hooks()`: write the base file first (project trust) → ask `hooks/list` with that
  CODEX_HOME → for every hook whose source is the **main clone's** `.codex/hooks.json` (`hook_sources`; ⛔ not the linked
  worktree's copy, which the session can edit) write `[hooks.state."<key>"] trusted_hash = <currentHash>` → ask again to
  read back (one retry if unreadable); judged by `codexhooks.session_status` plus a structural check of the matchers of the
  entries read back (codex-pre catches apply_patch / Bash, codex-post takes Bash): unreadable / no hooks / any entry not
  trusted|managed / a gate missing → there is a problem.
- When dispatch picks codex it does this first (`_codex_hook_problem`, event `codex_hook_trust`); with a problem ⛔ codex is
  not started, the next engine is chosen by cause and recorded in `engine_choice.why`; the leg switch uses the same check
  (`_codex_hook_probe`). It is redone after the account wait just before the first real start and before every relay resume
  (a pull of new hooks into the main clone changes the hash): first round fails → auto switches leg, otherwise `HOOKS_RC`;
  a resume that fails → block.
- The launcher still passes `--dangerously-bypass-hook-trust` as a second line (hooks run even if the hash changes mid-round).
  Three comparison runs on friday (0.174) are on the next page.
- Health check: `bin/gideon-dev codex-hooks status|oneline --session` (creates a throwaway session directory under the state
  dir, trusts and reads back the same way, deletes it); the fleet `codex_session_hooks` check is exactly this (`fleet.md`).

Why there is no automatic trust write during deploy (this is about the default `~/.codex`), per-machine evidence and source
references: see `docs/design/codex-hook-trust-evidence.md`.
