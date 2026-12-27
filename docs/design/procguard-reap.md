# Process cleanup, continued: who counts as orphan / duplicate, and how it is re-judged before acting

Main page `docs/design/procguard.md`; code `src/gideon/dev/{procjudge,procguard}.py`.

## Criteria (by pid only, ⛔ never kill by name)

All criteria are in the header of `procjudge.py` and its tests; age alone discriminates nothing, the weight is on "parent is dead" + "ownership". Four classes: detached claude / codex (no terminal + orphan + ≥3h + cwd not company + not a running dispatch),
test leftovers (cwd / command line inside `gideon-run-<pid>-…` with that pytest pid confirmed dead + orphan + ≥10min), God Daemons in throwaway PM2_HOMEs (orphan + ≥1h, the real `~/.pm2` is never collected),
pm2 duplicates (of **Gideon's own** apps, next section).
Never touched: other users, interactive sessions with a terminal, ones with a live parent, young ones, dispatch sessions (`relay.lock` held / session dir active in the last 6h / dispatch marker with unreadable state), the patrol itself and its ancestors, the real pm2 daemon, those managed by launchd / systemd, those with unreadable environment; command lines are **redacted by default** before entering events / JSON (only option names, ordinary and short words, paths, UUIDs, URL hosts). Company ones (cwd / command line contains a `company_markers` entry of `config/procguard.toml`: `dev_harness` `Work/acme` `code/pods` etc., plus the dispatch worktrees `Work/Auto/wt-` that dev-harness creates, `.prepush-tree-` / `.prepush-kguard-`, `devharness-scratch`) and company services / tunnels in pm2 are **silent**.
Orphans are not picked by program path (`/bin/sh`, `sleep` from a test dir have only the cwd as evidence). Unreadable cwd / age = keep and report. Agents must also be "idle": the same process, two samples ≥30 minutes apart, CPU time differing <30s (first sighting is only recorded). Acting: SIGTERM → wait 10s → SIGKILL only if the same process remains; identity is checked before acting (command line, parent, age from the same ps) and then the **whole judgement is redone**: cwd / environment / CPU / dispatch state re-read through `judge` (≥2s CPU since the verdict = working again; duplicates re-read jlist + ps), judged once more before SIGKILL (without the CPU comparison); unreadable ps records skipped / unknown, ⛔ never taken as process gone; at most 10 per beat, one beat at a time per host; unreadable ps = no action this beat. ⛔ No `pkill` / `killall` / process groups (a test scans the source).

## pm2 duplicates (three origins)

dev-harness's `pm2-dupes` has let go of Gideon's own apps, so all of them must be caught here:

- **It is that app**: the script position (argv[0], or the first non-`-` word after the interpreter) is its script; or the app is registered with a `bin/gideon-*` wrapper (public-mcp / pool-notify / model-panel-api) and the process is `python -m <module exec'd on the script's last line>` (`wrapper_module` reads the script, accepting only verbatim `"$@"` pass-through).
- **Direct child of the daemon** (pid not in jlist): arguments must also match the app exactly. pm2 retitles node services to `node <script>`; ones with arguments can't be identified, only reported.
- **Stray orphans** (children left when the daemon changed or the app crashed, e.g. feishu-bot's `--bot system`): no terminal + parent dead + the pm2-injected `PM2_HOME` (= this daemon's) / `name` / `pm_exec_path` match; the same command started by hand lacks these and is not claimed. The environment is read only for processes that passed the script pre-filter. Strays are Linux only (`/proc` gives exact argv and environment; mac ps flattens them, report only); Gideon's pm2 services are all on server.
- **All need a counterpart**: collect only while the copy pm2 knows (command line checked, direct child of the daemon), or one among its descendants, is running the same thing for over 2 minutes; none = it may be the only copy, report only. Before signalling, the counterpart's parent chain must still be as it was.
- **cron-type** (apps restarted on a schedule): likewise collected only against a counterpart; no settled counterpart and running under a day = this beat's run is still going, silent.
