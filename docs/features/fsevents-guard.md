+++
id = "fsevents-guard"
title = "friday fseventsd watchdog"
summary = "friday reads fseventsd memory / CPU every 2 minutes; over 1GB 3 times in a row restarts it via a hard-coded sudoers killall, with size recheck, daily cap, cooldown and read-back of the new process; success goes only into the daily report, failure / repeated growth to the cap DMs Alex."
expert = "gideon-hosts"
paths = ["src/gideon/hostguard/__init__.py", "src/gideon/hostguard/fsevents.py", "src/gideon/hostguard/fsevents_flow.py", "services/fseventsd_guard/run.py", "config/fsevents_guard.toml", "tests/test_fsevents_guard.py"]
design = ["docs/design/fsevents-guard.md", "docs/design/fsevents-guard-sudoers.md"]
tests = ["tests/test_fsevents_guard.py"]
+++
- The flow is the graph `fsevents-guard` (the doc's mermaid is reconciled with the code): sample → consecutive over-limit → authorisation / cap / cooldown gates → restart → read back → settle → alert → daily report.
- Root side has only one hard-coded command, `fsevents.SUDO_ARGV`, allowed verbatim by sudoers; ⛔ the command is never a parameter / config; `check` judges authorisation strictly by last match.
- Threshold / consecutive count / cap / cooldown only in `config/fsevents_guard.toml` (`check_conf` enforces floors); the size is reread before restarting and refused if not over.
- A claim is saved before `restart`: if the process dies midway, the next tick only reads back, ⛔ no second killall.
- Drill: `drill --threshold-mb N` (real path, real restart, counts today, not in the daily report); ⛔ don't substitute manual killall / pkill.
