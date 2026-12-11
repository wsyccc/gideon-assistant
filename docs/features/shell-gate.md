+++
id = "shell-gate"
title = "Shell discipline gate"
summary = "Blocks five classes of bad habits in Bash / Codex shell / Qwen shell commands, each with the correct path: bypassing hooks / deleting push-dedupe state, pipes swallowing exit codes, killing processes by name, reaping via jobs -p, backticks in prose."
expert = "gideon-dev"
paths = ["src/gideon/dev/shellgate.py"]
design = ["docs/design/shell-gate.md"]
tests = ["tests/test_shellgate.py"]
+++
- All criteria are pure functions in `shellgate.py` (with just enough sh lexing: quotes, heredocs, `$(…)`, nested `bash -c` / `ssh` scripts judged layer by layer);
  wired in one place: the end of `hooks.bash_violation`, shared by pre-bash / codex-pre / qwen-pre.
- Five families: bypass / pipe / proc / orphan / prose; every block message includes a path that passes the gate. No escape env.
- `rm ~/.local/state/gideon/onboard|notify/…`: runtime state of push dedupe / rate limiting, in the bypass family;
  the real hard gate is in `connectors.notify.owner_push` (checks receipts in `gideon.db`); this blocks the attempt to bypass itself.
- Assigning / `export` / `unset` / `env -u` on `GIDEON_DISPATCH_SESSION`: this variable decides whether this is a
  dev session; if a session could change it, it could bypass `owner_push`'s dry-run / once-per-session cap, so any touch is blocked regardless of value.
- Unlexable commands (unclosed quotes etc.) -> allowed; anything judged is blocked. The allow list (read-only, diagnostics, `pytest | tail`, grep -q / tee, pipefail,
  temp fixture repos, single-quoted / quoted heredocs) is locked case by case by tests.
- Replay of historical sessions: 29 of 1397 real commands hit, every one a real problem (`git push | tail`, `pytest | tail && git commit`, `mutate | tail; echo rc=$?`).
