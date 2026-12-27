# Shared process cleanup: pm2 daemon to the new Node, orphans / test leftovers / duplicate pm2 processes

When the dev harness goes dormant nobody maintains these shared jobs: after a Node upgrade the pm2 daemon still runs the old node (`pm2-node-auto`), duplicate pm2 processes (`pm2-dupes`), detached claude / codex and test orphans (hourly reaper, pm2 leak-reaper).
Decision: Gideon takes over the shared parts; **company ones are neither taken over nor monitored**, and company services in pm2 are ⛔ not touched. Dev harness code is read-only reference.
Code `src/gideon/dev/{pm2swap,procjudge,procguard}.py`, entry `bin/gideon-procguard`, registry `config/procguard.toml`, tests `tests/test_{pm2swap,procjudge,procguard}.py`.

## 1. pm2 daemon to the new Node (graph `pm2-swap`)

Chained with the node / pm2 upgrade: after the node upgrade (nvm installs the new version → same pm2 version into the new prefix → `~/.local/bin` symlinks repointed → nvm default follows (only if it is a concrete version) → read back, revert on failure),
the **same** `swscan_global` round calls `procguard.swap_after_node` into the graph below; every tick also enters it (swap when the daemon's node ≠ the symlink's node).

<!-- flowgraph:pm2-swap -->
```mermaid
graph TD
    START --> observe
    archive -.->|go| swap
    archive -.->|stop| record
    observe -.->|go| archive
    observe -.->|stop| record
    record --> END
    recover --> record
    swap --> verify
    verify -.->|bad| recover
    verify -.->|ok| record
```

- `observe`: which node the daemon (pid file + `ps` title; mismatch = stale / reused, treated as none) runs, versus the prefix the symlink points to. `decide`: `ok` / `no_daemon` / `blocked` (target has no pm2, or its pm2 is older than the daemon, ⛔ no downgrade) / `human` (node **major** changed, no auto swap, one DM) / `window` / `cooldown` (6h after the same old→new failure) / `gave_up` (2 failures, DM and wait) / `swap`. A tick with nothing to swap doesn't touch the pm2 lock or call jlist.
- `archive` (**under the pm2 change lock**): `pm2 jlist` unreadable = nothing done (⛔ not an empty table); `pm2 save --force` only with online services (saving an empty table wipes the dump); dump and process table saved to `~/.local/state/gideon/procguard/pm2swap/<time>/` (5 kept); dump missing an online service (name + namespace + count) = nothing done.
- `swap` (same lock, hard timeout 240s): server = `systemctl --user restart pm2-alex.service` (with `XDG_RUNTIME_DIR`, absent in cron); others = `pm2 update` run by the target prefix's node (explicit, no PATH luck).
- `verify` (≤120s): daemon on the target node, **every service online before** (name + count) back online, and after 15s the same pids with no new restarts. No jlist while the daemon is down (pm2 would start an empty daemon and destroy the scene).
- `recover`: daemon gone / none of them in the table → `pm2 resurrect` (restore the saved dump first if wiped); in the table but not online → `pm2 restart <id>` one by one by `pm_id` (online copies with the same name untouched); table unreadable = do nothing; on systemd timeout wait for the job to settle first; a single one missing from the table is reported "needs a look". If the target node won't start, fall back to the old node. ⛔ No `pm2 kill` / `delete` / `stop`.
- `record`: `swapped` / `recovered` (services back but not on the target) / `failed` (archive path in the DM) / `skipped` / `busy`; `failed` `recovered` `human` `gave_up` each DM once per key (`shared.ops`), success only in the digest.
- Swapping the daemon restarts every app in the table (company ones too): only check they came back. ⚠ app PATH is frozen in the dump: which node a service runs depends on its last start env; Gideon services pick up the new symlink when restarted via `deploy._restart_pm2`.

## 2. Orphan processes (by pid only, ⛔ never by name)

Four kinds: detached claude / codex, test leftovers, one-off pm2 daemons, duplicate pm2 processes. Criteria, protect list and re-check before acting: `docs/design/procguard-reap.md`.

## 3. Report only first, observe two days

It acts only when all four doors in `config/procguard.toml [mode]` pass: master `enforce`, today ≥ `enforce_after`, ≥ 2 days observed (from `first_observe`), dev harness stopped (`devharnesscut` says dormant, or the main session sets `dev_harness_stopped = true`; ⛔ both acting at once).
If one is missing, only "who would be handled" goes to `events.jsonl`. The pm2 daemon swap passes the same four doors (only recorded during observation).

## 4. Digest and placement

One message per machine per day after 9 (`shared.upgrade`, `request_id = procguard-digest-<host>-<date>`): who was handled / would be / can't be judged / pm2 node swap result; nothing → no message, failed push retried next tick.
`services.toml`: `procguard-server` (hourly cron, `fleet` also runs rusty over ssh), `procguard-friday` (launchd, daemon swap limited to 3–6am), `procguard-mac`.

## Off-the-shelf evaluation

- Candidates: ① the dev harness's `pm2-node-migrate` / `orphanreap` / `pm2dupes` (≈6000 lines, tied to its pods and company paths); ② `pm2 startup` (boot only); ③ `pm2 update` (swaps only, no archive or read-back); ④ systemd / launchd restart (can't judge orphan ownership); ⑤ `pkill -f` (⛔ kills by name).
- Maintenance: ① stops with the dev harness, ②③④ cover half; own criteria are pure functions + fake-IO tests.
- License: our own / system / pm2.
- Security: no sudo, no egress, signals only re-judged pids, daemon swap only via `systemctl --user` and pm2's own commands.
- Decision: own — existing pieces cover half (no "archive → read back → recover" or no ownership criteria); criteria rewritten as pure functions from the harness's lessons (age has no discriminating power, pid reuse, killing company / dispatch processes), daemon swap as a LangGraph graph.

## Source of truth and periodic checks

Daemon node = `ps` title + `/proc/<pid>/exe` (mac lsof); target node = what `~/.local/bin/node` points to; process table = `pm2 jlist`; orphans = `ps` + cwd; dispatch running = relay session dir; harness stopped = `devharnesscut`. Thresholds in `config/procguard.toml`. Weekly: piled "can't judge" in `events.jsonl`, `tries` in `pm2swap.json`.

## Deriving facts that change

Node version / prefix / nvm default are read live; company path markers and Gideon service dirs are config; windows use local time; observation days count from the first tick.

## Agent fallback

No LLM, no agent call site; what can't be judged is "left alone and reported" in the digest.

## Change / failure handling

- New machine: `[pm2swap.host.<id>]` + a timer in `services.toml`. Back to report only: `enforce = false`.
- Daemon swap failed: the DM has the archive path; manual recovery = `pm2 resurrect` with the target node (server: `systemctl --user restart pm2-alex.service`). After 2 failures no more auto tries; clear `tries` in `pm2swap.json` once handled.
- Suspected wrong kill: check that event's `cmd` / `detail` in `events.jsonl`, add the marker to `company_markers` or a protection in `procjudge.py` + test, ⛔ not just a lower threshold.
- **The dev harness may stop its copy** (after read-back on live): brain-sync's `pm2-node-auto` / `pm2-dupes`, mac / server hourly reaper, mac / friday / rusty pm2 leak-reaper; Gideon only reports until it has stopped.
  Once it has (company ones it keeps), set `dev_harness_stopped = true` (handling on).
