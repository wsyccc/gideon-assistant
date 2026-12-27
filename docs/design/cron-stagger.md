# Staggering cron + folding the stamp into the job process

The server's 4 cores averaged load ~2–3 with spikes to 100%: dev-harness residents were the bulk, but at :00 / :30 up to 17 Gideon
jobs cold-started Python in the same minute, each followed by a separate `bin/gideon-dev health stamp` process (≈34 interpreters at once). Dispatch has moved to friday;
the server is only the gateway (Feishu / MCP / notifications / small timers). Code: `src/gideon/dev/stagger.py`, `src/gideon/dev/cronrun.py`,
`deploy.cron_line` / `merge_crontab` / `installed_here`; tests `tests/test_stagger.py`.

## Approach

- **Minutes are ⛔ not hand-written**: the minute field of `schedule` in services.toml may only be `H` (hourly, with hour fields `H 4 * * *` / `H */6 * * *` / `H 17,18 * * *`),
  `H/N` (every N minutes, N divides 60) or `*` (every minute). A number is rejected by `load_services` (`stagger.schedule_problem`).
- **Placement** (`stagger.solve`, each machine's cron separately): sha1(id) gives the starting offset; place jobs by frequency high to low (ties by id), trying candidate offsets from the start
  onwards, picking the one with the smallest "peak jobs in any one minute of the day on this machine", then the smallest total overlap with placed jobs, then closest to the start. If a minute still has
  > `CAP` (4) afterwards → validation fails (lower frequencies). Seconds: sha1(id + "/s") % 50, the cron line starts with `sleep S;`. The same registry always yields the same crontab.
- **Ordering**: `follows = "<id>"` + `follow_min = m` (both minute fields H / H/N, hour fields *, same only_dispatcher) → offset = the leader's + m (deals-kb-ingest runs 10 minutes after deals-watch, collecting what was just delivered).
- **Stamp folded into the job process** (command ⛔ may not use shell syntax `; & | < > $`; multi-step goes into a wrapper script): cron line = `sleep S; cd <repo> && bin/gideon-python src/gideon/dev/cronrun.py <id> -- <command> >> <log> 2>&1`.
  `cronrun` runs the command entry in place via runpy (`bin/gideon-python script` / `-m module` / `bin/gideon-dev|gideon|gideon-mcp` → the corresponding module,
  exporting `PYTHONPATH=src` like the bash entries); `bash …` wrappers stay subprocesses. Afterwards the same process calls `svchealth.stamp(id, rc)` and exits with that code.
  Exit codes match the interpreter's (None → 0, int → low 8 bits, string / uncaught exception → 1); children forked by the job don't record; a run killed by a signal leaves no record.
  launchd (mac / friday) doesn't align to the clock and still appends `health stamp` after the command.
- **The dispatch tick is installed only on the dispatcher**: `only_dispatcher = true` (cron only) → installed and watched only on the machine named by `dispatcher` in machines.toml (`deploy.installed_here`,
  shared by `plan` and `health check`); while dispatch is on friday the server doesn't install it; to switch back edit machines.toml and `deploy apply` reinstalls after autosync.
- **Replay**: `bin/gideon-dev deploy stagger [--crontab FILE]`: takes this machine's crontab (or a file) as "before", generates "after" from the registry, and prints the maximum per minute,
  counts at :00 / :30 and the average per minute. For `tests/fixtures/stagger/server-crontab-20261216.txt`: before 18 (17 on ordinary hours) / after 4.

## Frequency review

| Job | Before | Now | Reason |
| --- | --- | --- | --- |
| readback-tick-server | every minute | every 2 min | first read-back at most 2 min instead of 1; 30 fewer cold starts an hour |
| gap-watch | 5 min | 10 min | drafting proposals / chasing progress isn't urgent |
| wifi-channel | 2 min | 3 min | `config.json` window_min=10 / min_hits=3: a 10-minute window still has 4 samples; ⛔ not 5 min (only 2, it would never switch) |
| dispatch-queue (server) | 10 min | not installed | the dispatcher is friday |
| doctor-run / tesla-charge-remind | 2 min | unchanged | timeliness (waiting for a stop-the-bleeding answer / unplug nudge); making doctor event-driven is a separate item |
| netsec-triage / usb_watch | 5 min | unchanged | domain timeliness; frequency kept, only staggered |

Without lowering these, cron starts would be about 4.4 per minute on average, already above the cap of 4.

## Existing options evaluated

- Candidates: (1) Jenkins' `H` hash syntax (a convention, no standalone library); (2) cronie's `RANDOM_DELAY` (one random delay for the whole crontab,
  different each time, not stable, and ignores per-minute counts); (3) systemd timers' `RandomizedDelaySec` / `FixedRandomDelay` (all 40 cron entries become user
  timer units, rewriting deploy / inventory / health); (4) our own per-id hash + greedy placement.
- Maintenance: (1)(3) are mature community practice; (4) a ~200-line pure module with tests.
- License: no third-party code (only the idea of `H`).
- Security: no new ports, credentials or outbound calls; cronrun only executes commands registered in services.toml that passed `ALLOWED_COMMANDS`.
- Decision: our own — we need "stable + capped per minute + verifiable by replay"; RANDOM_DELAY gives neither stability nor a cap, and a systemd timer migration costs far more than it gains; the syntax borrows Jenkins' `H`.

## Source of truth and periodic checks

Source of truth = `schedule` / `follows` / `only_dispatcher` in `config/services.toml` and `dispatcher` in machines.toml; the crontab is generated (`deploy apply`
rewrites the marked block, `deploy check` reports drift). `health check` looks at each job's last success every 10 minutes.

## How changing facts are derived

Offsets are computed by `solve` each time, not stored, over **all** of the machine's registered cron entries (including only_dispatcher ones not installed, so moving the dispatcher doesn't reshuffle). Adding / removing a job may move a batch to other minutes;
if `deploy apply` lands between a daily job's old and new minute, it may miss or run twice that day (acceptable).
The cap `CAP` and second range `SEC_SPREAD` are constants in stagger.py.

## Agent fallback

No model: pure code, no agent call site.

## What may change / what to do on errors

- A new job exceeds the cap: `load_services` validation fails at commit / pre-push; lower some frequencies or merge jobs as the message says.
- cronrun behaves differently from `python script` for some script (relies on an absolute `sys.argv[0]`, replaces the process with `os.execv`): move that one back to a subprocess (prefixing `bash -c`
  doesn't work; add an exception in cronrun.run with a test). A run killed by SIGKILL records no stamp; it affects only the failure count, not the silence alert.
- Once a unified message queue exists, resident workers replace some cron cold starts and the frequency table here changes with it.
