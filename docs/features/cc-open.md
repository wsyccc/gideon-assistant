+++
id = "cc-open"
title = "MacBook Raycast \"open a Claude session\" (mac / server / rusty)"
summary = "Three Raycast entries open a Rex tab: the account pool picks the account; server / rusty use persistent tmux sessions with auto reconnect; no dev-harness dependency."
expert = "gideon-dev"
paths = ["src/gideon/ccopen/**", "services/cc_open/**", "config/cc_open.toml", "tests/test_ccopen.py"]
design = ["docs/design/cc-open.md"]
tests = ["tests/test_ccopen.py"]
+++
- ⛔ Never open a session without a login: pool unreachable / account not logged in / token missing = stop with the reason; the token is read only on the target, ⛔ never on a command line / the MacBook.
- `ccopen/target.py` is piped whole into a remote `python3` (rusty has 3.9): stdlib only. The remote shell may be zsh, quote `=name`.
- Rex force-kills 0.2s after closing a tab: cleanup runs in a detached `reap` process, ⛔ don't move it back into the tab.
