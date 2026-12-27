# Local codex binary broken: auto rollback, pin, report once

> Code `src/gideon/agents/codexbin.py`; tests `tests/test_codexbin.py`; scheduled job `codex-binary-guard` (`config/services.toml`, server).

## Why

codex upgraded itself to 0.177.0. server's CPU (Celeron J1900, no AVX) cannot run the instructions the new build uses: `codex exec` is killed by the kernel with `trap invalid opcode` as soon as the
tokio worker threads start (SIGILL; Python sees -4, through shell / `timeout` 132).
`codex --version` and app-server `initialize` still answer — so **only a real exec round shows it**. Every codex step failed until `~/.codex/packages/standalone/current` was pointed back at 0.175.0 by hand.

## What happens

| Where | On SIGILL |
| --- | --- |
| runner tier 2 (`agents/codex.py`) | judged by the exit signal only (words quoted in the failure body ⛔ do not count). ⛔ No report to the pool (no account cooldown), ⛔ no account switch (it would crash the same); call `codexbin.heal` to roll back to a working build and retry once with the same account (only none / read / search tiers: write / device may crash after a tool finished writing, a rerun would repeat side effects; if `GIDEON_CODEX_BIN` is pinned to the broken release, use `current/bin/codex`); unfixable → `unavailable`, runner drops to the next tier |
| dispatch first Codex round (`_first_run_codex`) | heal + record `Relay.fault = {engine: codex, account: "", kind: broken}`; `_drive` verifies first as usual (out-of-bounds changes may have been pushed before the crash; verified → close normally), then skips relay (resuming would crash too) and takes the "account / engine broken" path to redispatch with another engine |
| relay resume (`_resume_and_check`) | if a closing marker was written before the crash, close by it; else as above, write the "account unusable" (`ACCOUNT_TAG`) blocked marker and end the watch; dispatch switches engine |
| `codexdev.run_round` | -4 from SIGILL is reported as 132: -4 is relay's own "dev credential cannot be renewed" sentinel, else it would be swallowed as `blocked: dev cred` |
| Breaker DM | `kind=broken` says "the local codex program cannot run, the account is fine", ⛔ never "account broken, log in again" |

`heal` (shared by the scheduled job and the three places above, serialized by a file lock):

1. `current` is in the pin table → no probe, repoint; else (if the caller asks) probe once offline, no SIGILL → change nothing (only send unsent reports).
2. Broken → **first** write the pin record (not lost if killed during repoint / notify), probe other installed versions newest first, atomically repoint to the first working one (temp link in the same dir + rename)
   and read back; if codex itself changed current meanwhile (upgraded during the seconds of probing) → ⛔ do not overwrite, return `changed`, check again next time.
3. Each broken version is **reported once** (system bot, category `codex.binary`: host, version, rolled back to); a failed report is resent next check (even when current is healthy); nothing to roll back to is also reported once ("no version to roll back to", main session must install an older one).

Probe: `codex exec` with a provider pointing at `127.0.0.1:9` (discard, nobody listening), a one-off CODEX_HOME (under `~/.cache`; codex refuses
`/tmp`), proxy variables removed. A broken build SIGILLs in ~1.3s (after `turn.started`); a good one keeps reconnecting — **it counts as runnable only if it survives 8 s after `turn.started`**
(the window starts at turn.started: under load no turn arrives within 8 s of process start, which was misjudged error);
any other exit in the window (old build not knowing the arguments) or no turn after 30 s (stuck at startup) = `error`: not a broken version, ⛔ not a rollback target either;
`error` for current → `probe_error` (⛔ not called runnable, runner does not retry). The process group is cleared however it ends. ⛔ No egress, ⛔ no model, ⛔ no login.

## Source of truth and periodic checks

- Truth: the link `~/.codex/packages/standalone/current` (`~/.local/bin/codex` → `current/bin/codex`) and the installed versions under `releases/`.
- Pin table: `~/.local/state/gideon/agents/codexbin/state.json` (`bad[release dir] = {host, detected_at, why, rolled_back_to, notified}`).
- Periodic: server cron `codex-binary-guard` every 15 min runs `services/codex_binary_guard/run.py check --probe` (thin shell adding the src path; `bin/gideon-python -m` cannot find the package in cron) (one offline probe of current, ~8 s); `status` prints read-only.

## Deriving changing facts

- ⛔ Which version runs is never hard-coded: probed every time. New CPU / fixed codex: new versions that pass are used; pins apply only to the release dir that SIGILLed.
- codex's auto-update may point `current` back at a broken version: the job repoints within 15 minutes; callers hitting it meanwhile heal on the spot.

## Agent fallback

No model: the criterion is the process exit signal. If all fail, runner drops to the Claude tier as usual.

## Local sandbox cannot start

Same class as SIGILL, the machine's fault, not the account's: on friday codex 0.174.0 read-only tiers failed every time with `fs sandbox helper failed … sandbox-exec: execvp() of
'/Users/alex/.local/bin/codex' failed: Operation not permitted`, so code review silently fell to Claude.
- Root cause (compared `codex sandbox -P` with `codex exec`): the sandbox helper re-executes "codex's own path", and runner passed the symlink
  `~/.local/bin/codex → standalone/current → releases/<version>/bin/codex`; seatbelt's read allowlist (`:minimal` + install dir + cwd) lacks the symlink's directory, so execvp is refused.
  Starting by the real path (`codex.launch_path`, read-only tiers) works; the read allowlist is not loosened: reading outside the repo / writing / networking are still refused. Write tiers unchanged.
- Future faults of this kind: recognized by `codexfault.signature` (`fs sandbox helper failed` / `sandbox-exec:` / `bwrap:` / `failed to load AGENTS.md`) → ⛔ no pool report, ⛔ no account switch,
  the tier is `unavailable` with the reason in detail (visible in code-review output); 2 consecutive identical faults on one machine → the system bot DMs Alex once (verbatim category `shared.ops`, via `gideon-owner-dm send`; friday is not in `notify.owner_push` runs_on, so ssh server-remote), a successful run resets.
  State `<state dir>/agents/codex-local-fault.json`.

## Off-the-shelf evaluation

- Candidates: (1) codex's own rollback (standalone install only upgrades, no "crashes, so go back"); (2) turn off codex auto-update (`~/.codex/config.toml`, owned by dev-harness);
  (3) pin with a package manager (npm `@openai/codex@0.175.0`).
- Maintenance: (1) does not exist; (2)(3) need dev-harness to follow, and a fixed new build would not be picked up.
- License: n/a (only changes a local link).
- Security: touches only the `~/.codex/packages/standalone/current` link; probe has no egress or credentials.
- Conclusion: build it — the only off-the-shelf option, disabling auto-update, belongs to dev-harness and blocks fixed builds; rolling back only when broken and pinning only the bad version is more precise.
  To disable auto-update, message dev-harness first, ⛔ never edit its config.

## What may change / failure handling

- codex changes the standalone layout (`current` / `releases/<version>/bin/codex`) → `heal` returns `no_install` and does nothing; adapt `releases()` / `repoint()`.
- codex's `-c model_providers.*` syntax changes → the probe exits within the window (`error`: neither broken nor a target), current untouched; with nothing to roll back to, check `probe_argv` first.
- All installed versions broken → one "nothing to roll back to" report; install a working one under standalone's `releases/`, the next check repoints.
- `main` always returns 0: a no-rollback case was already DMed, ⛔ service health should not report it as "failed" hourly.
- Known limits (follow-up backlog): on write / device crashes runner still hands the redo to Claude under "any failure drops a tier";
  a tiny window remains between compare and swap in `repoint` vs codex's updater (symlinks have no compare-and-swap); killed after notifying but before recording `notified` reports once more.
