# fseventsd guard on friday

> It belongs to Gideon; the restart must be fully automatic; Alex is involved only if it fails or repeatedly reaches the daily cap; written as a graph. Facts from dev-harness: `fseventsd` (the macOS system process that records file changes, root)
> is ≤30MB when healthy; once broken it grows 15→815MB in 10 minutes, then past 10GB with 70-100% of a core (starving local models into refusing long requests), and only a restart brings it down (10.6GB→8MB, no other effect).
> The root cause (tests writing many files) is fixed by separate items in dev-harness and this repo; this is the backstop. "Size" = resident memory (RSS).

## How it runs

friday launchd service `fseventsd-guard` (`config/services.toml`, one tick per 120 s), entry `services/fseventsd_guard/run.py` → `src/gideon/hostguard/fsevents_flow.py`.
Threshold / consecutive ticks / restart cap / cooldown / readback wait live only in `config/fsevents_guard.toml`; `fsevents.check_conf` enforces floors (threshold ≥ 4 × healthy line, ticks 2–10, cooldown ≥ 5 min).

| Subcommand | What it does |
| --- | --- |
| `tick` (default) | run one tick (used by launchd) |
| `status` | read-only: current size / consecutive over-limit ticks / restarts today |
| `check` | read-only: verify authorization with `sudo -n -l` (rc 0 = exactly the agreed line and effective) |
| `sudoers` | print the sudoers file content and the check + install / readback / uninstall commands |
| `drill --threshold-mb N` | drill: low threshold, 1 tick through the real path (real restart, counts toward today, not in the daily report) |

⛔ There is no "restart with arguments": the only command ever executed is `fsevents.SUDO_ARGV` (`sudo -n /usr/bin/killall fseventsd`), neither a function parameter nor a setting;
argparse rejects extra CLI arguments; sudoers allows this exact line only, one extra argument and sudo asks for a password.

## Flow `fsevents-guard`

<!-- flowgraph:fsevents-guard -->
```mermaid
graph TD
    START --> sample
    alert --> flush
    digest --> END
    flush --> digest
    gate -.-> alert
    gate -.->|cooldown| flush
    gate -.->|go| restart
    gone --> flush
    judge -.->|quiet| flush
    judge -.->|trigger| gate
    readback --> settle
    restart -.->|refused| flush
    restart -.->|sent| readback
    sample -.-> gone
    sample -.-> judge
    sample -.->|error| unreadable
    sample -.->|resume| readback
    settle --> flush
    unreadable --> alert
```

- `sample` reads `ps` (pid / RSS / CPU); an unsettled claim left by the last tick → `resume` (readback only). `gone`: no fseventsd in the process table; clear the count and note it, no alert (launchd starts it again).
- `judge`: RSS ≥ threshold → consecutive count +1, else reset; `trigger` only when count ≥ `rounds` (3). CPU is only logged / put in the message, not judged.
- `gate` checks in order: `armed` off → alert only; `sudo -n -l` authorization not effective → alert only (before installation it just monitors and alerts); already `max_restarts_per_day` (3) today → "cap reached";
  less than `cooldown_min` (30) since the last restart → do nothing this tick; all pass → `go`. Each alert kind is sent once a day (dedup key `reason|local date`).
- `restart`: **read the size live once**; not over threshold / unreadable = refuse (record `restart_refused`, nothing done) → persist claim and count → run the fixed command. The only root-side effect; the node does just that.
- `readback`: success only if a new process (changed pid) appears with RSS ≤ `healthy_mb` (64), waiting at most `wait_s` (30) s; if sudo itself returns non-zero read once without waiting.
- `settle`: append `history.jsonl` first (once per restart, dedup by rid), then **one write**: clear claim + queue the `restart_failed` alert into `pending`; success → record `restart_ok` (daily report).
- `alert` only queues into `state.pending` (not re-queued if the key was sent or queued); `flush` sends what is in `pending`: removed only once delivered (including unknown results), undelivered (failed / rejected …) stays,
  and the next tick resends with a new request_id (`…-<attempt>`; ⛔ never reuse the old one: the executor replays the failed receipt); so neither a send failure nor a death mid-way loses an alert.
- `digest`: once per local day after `digest.hour`, unreported `restart_ok` events are merged into one message to the ops thread (passive); none that day → nothing; drills excluded; undelivered leaves the watermark, next tick resends with a new request_id.
- Recovery: process died after `restart` → next tick `resume` checks whether the pid changed and the size fell, ⛔ no second killall; process table unreadable 3 times in a row → alert "the guard is temporarily blind" (an unreadable tick resets the over-limit count), meanwhile tick exits 1 (visible to service-health);
  `state.json` unreadable / broken → error exit 1, ⛔ never treated as an empty ledger (it would erase today's count and the unsettled restart); inspect by hand, delete, rerun.
- `ps` only matches processes of **root** named exactly `fseventsd`; the readback wait is bounded by both accumulated sleep and real elapsed time.

## Notifications

| Event | Where | Category |
| --- | --- | --- |
| Restart succeeded | daily report only (ops thread, passive) | `hosts.fsevents.digest` |
| Restart failed (readback mismatch / sudo failure), repeatedly reaching the daily cap, authorization not effective / armed off, process table unreadable | DM Alex (system bot, Alex only) | `hosts.fsevents` |

friday is not in the runs_on of `notify.owner_push`; `notifyclient.push` ssh-forwards to server's executor.
Root-side authorization (sudoers install / readback / uninstall commands, security surface) and the dev-harness handover: `fsevents-guard-sudoers.md`.

## Off-the-shelf evaluation

- Candidates: (1) macOS `launchd` resource-limit keys only govern its own jobs, not the system daemon fseventsd; (2) `monit` / `supervisord` style watchers (install, root config, run as root to watch a root process); (3) dev-harness's `syshog.py` (monitor + DM, no restart); (4) our own.
- Maintenance: (1)(2)(3) none covers "re-check / cap / readback / notification levels"; (2) is an extra resident service.
- License / cost: (1) built in; (2) GPL / BSD free; (3) dev-harness's own code.
- Security: (2) needs root configuration; here only one fixed passwordless sudo command, the smallest surface.
- Conclusion: build it — borrow dev-harness's facts (healthy line / threshold / growth), act through one sudoers line with Gideon code judging and reading back; no new dependency, no egress (alerts use existing notification exits).

## Source of truth and periodic checks

- fseventsd size: `ps -axo pid=,rss=,pcpu=,etime=,comm=` live (RSS); authorization: `sudo -n -l` live; restart count / cooldown: `state.json`; history: `history.jsonl` (logship registration is a separate item).
- Glance at the daily report: more than one automatic restart a day = the root cause (tests / processes writing many files) is still there; check that its fixes really work.

## Deriving changing facts

- Threshold 1GB is over ten times the healthy line (≤30MB, `healthy_mb` 64); the measured broken state passes 800MB within 10 minutes and only grows. After a macOS major upgrade (behaviour may change), check the trail in `state.json` and `history.jsonl`, then tune `config/fsevents_guard.toml`, ⛔ not numbers in code.
- Day boundaries are local calendar days (`timeutil.home_tz`), no fixed UTC offset.

## Agent fallback

No model: all criteria are deterministic (ps, threshold, count, readback). If it cannot judge (ps failed / process absent / sudo list not understood) it does nothing and records why; unreadable 3 times in a row alerts Alex, ⛔ no guessing.

## What may change / failure handling

- Threshold too sensitive (restarts daily) → the daily report shows it every day; raise `threshold.rss_mb` or `rounds`; too slow → the reverse. Reaching the cap alerts once that day, no flooding.
- Restart failed: the alert carries the reason (process not replaced / sudo return code / new process not down); retried after the 30-minute cooldown if still over, capped at 3/day. If urgent, run `sudo killall fseventsd` in a friday terminal.
- New machine / user: change `alex` in `sudoers` and `host = friday` together and have Alex install again; change host in `config/services.toml` too.
- To pause automatic restarts: `armed = false`, commit and push (alerts only). To stop entirely: uninstall sudoers + delete the `services.toml` entry, `deploy apply`.
- No double restarts: this is the only automatic restarter of fseventsd on friday; dev-harness's one does not restart (see above) and stops its monitoring once this is live.
