+++
id = "gui-session"
title = "friday / rusty GUI session self-healing + Spotlight kept off"
summary = "server checks two unattended Macs over SSH every 12 minutes: stuck at the login window → re-check, then reboot via devharness-gui for auto login and read back; in use / screen sharing ⛔ don't touch; Spotlight turned on gets turned off again."
expert = "gideon-hosts"
paths = ["src/gideon/hostguard/guisession.py", "src/gideon/hostguard/guisession_flow.py", "src/gideon/node/gui_session.py", "services/gui_session/run.py", "config/gui_session.toml", "tests/test_guisession.py"]
design = ["docs/design/gui-session.md", "docs/design/gui-session-root.md"]
tests = ["tests/test_guisession.py"]
+++
- The controller is only on server (with the target's session gone, its own LaunchAgent is gone too); graphs `gui-watch` (each tick) and `gui-selfheal` (one loss = one persistent thread on NAS PG).
- Root side has only `reboot-if-no-gui` / `spotlight-off` of `/usr/local/sbin/devharness-gui` (path and subcommands hard-coded, ⛔ never parameters / config); authorization changes are only given to Alex as commands.
- Record a claim before rebooting: if the process dies, ⛔ don't send again; unknown results are read back only by boot time.
- dev-harness's copy still running (its state file is fresh) = watch only.
- A live drill interrupts the GUI session: ask Alex to pick a time first; ⛔ don't start one on your own.
