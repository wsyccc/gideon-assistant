+++
id = "host-upgrade"
title = "Upgrade installed packages on hosts (hosts.pkg_upgrade: rusty brew over ssh / server apt)"
summary = "Upgrade tasks try it for real first: rusty brew upgrades directly over ssh; server apt uses a verbatim sudoers whitelist for passwordless runs; severity / in-use / needs-a-human are decided by code, and only a read-back version counts."
expert = "gideon-hosts"
paths = ["src/gideon/connectors/hostupgrade.py", "src/gideon/node/brew_upgrade.py", "tests/test_hostupgrade.py"]
design = ["docs/design/host-upgrade.md", "docs/design/host-upgrade-apt.md", "docs/design/host-upgrade-held.md", "docs/design/host-upgrade-deps.md", "docs/design/host-upgrade-brew-run.md"]
tests = ["tests/test_hostupgrade.py"]
+++
- Rationale: agents used to assume "rusty brew needs a GUI terminal" and stall, when it actually works over ssh; so try first, and ask a human only on `needs_human`.
- The needs-a-human criteria live only in `hostupgrade.HUMAN_SIGNS` / `needs_human` (keychain, sudo password, /Applications GUI authorization, brew hang); all other failures are reported as-is.
- No cross-major upgrade without `allow_major`; a target that is already met is left alone; outdated dependencies that would be upgraded along must not cross a major version (judged by the in-use keg via the opt link) / be pinned / go backwards; the in-use check reuses `swscan.toml [[brew.busy]]`; right before acting, re-read formulas to match the plan and make sure no other brew is running; before apt upgrades, `apt-get -s` simulates to confirm only this one package changes.
- server apt: the `APT_PACKAGES` whitelist + `SUDOERS_FILE` are installed once by the owner (content = `sudoers_text()`, copied verbatim in the design doc and reconciled by tests); not installed / entry mismatch in `sudo -n -l` (`_granted`; never use `sudo -l <cmd>`, since the owner has (ALL : ALL) ALL and it prints anything) = "needs a human" with the exact command.
- The node script runs on rusty's system python3 (3.9): brew update does not migrate; on timeout brew is not killed, and a hang counts only for this run's process tree; unclear result = unknown, never rerun.
- unknown holds the host + package: calling again for the same package while a fresh read still shows the baseline = "needs a human"; released only once the version changes.
