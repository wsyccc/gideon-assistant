# Shell discipline gate

> Mirrors the dev harness's five Bash gates (design decision: copy its battle-tested hard gates in full): require-no-gate-bypass /
> require-pipe-verdict / require-process-identity / block-orphan-background-job / require-safe-prose-quoting. The logic is Gideon's own (no
> dev-harness imports), tuned to Gideon's incidents and command corpus.

## Wiring

`src/gideon/dev/shellgate.py` (pure functions) <- `shellgate.violation(cmd)` called at the end of `hooks.bash_violation`. `bash_violation` is already
the forbidden-command check shared by all three CLIs, so one wiring point covers:

- Claude: `pre-bash` (`.claude/settings.json` PreToolUse Bash);
- Codex: `codex-pre` (shell commands; the script is extracted from `["bash","-lc","<script>"]` first);
- Qwen: `qwen-pre` (`run_shell_command`).

A hit -> exit 2 with a stderr block message naming the family, the reason and the correct path.

## Five families

| Family | Blocks | Allows (each locked by tests) | Correct path |
| --- | --- | --- | --- |
| bypass | `git commit/push` with `HUSKY=0`, `HUSKY_SKIP_HOOKS`, `SKIP` / `SKIP_*`, `*_WARN_ONLY` (segment prefix or `export` in the same command; `$X` values too); `git -c core.hooksPath=…` (on hook-running subcommands); `GIT_CONFIG_PARAMETERS` / `GIT_CONFIG_KEY_n` redirecting hooksPath; `git config core.hooksPath <not githooks>`, `--unset` / `unset`; `rm ~/.local/state/gideon/onboard|notify/…`, `gideon.db` itself or the whole state dir (push dedupe / rate-limit state); assigning / `export` / `unset` / `export -n` / `env -u`/`--unset`/`-i`/`--ignore-environment` touching `GIDEON_DISPATCH_SESSION` (notify.owner_push uses it to put dev sessions in dry-run; changing it or clearing all variables is a bypass; judged on real word tokens from `lx.items`, ⛔ not by regex over raw `layer.text`, so heredoc bodies / quoted text mentioning these words aren't blocked) | `git config --get core.hooksPath`; setting it back to `githooks` (bin/bootstrap's value); diagnostic runs like `SKIP_X=1 make check`; `HUSKY=1`, `SKIP=0`; `git push -n` (dry-run); temporary fixture repos (`git init` in the same command, or `-C /tmp/…`, `/var/folders/…`, `$TMPDIR`); read-only `echo $GIDEON_DISPATCH_SESSION` | Remove it and let hooks run; fix red errors; if unfixable, `backlog block`; to re-push the same Bark on purpose: run the notify.owner_push capability with `force=true` (recorded in the receipt); for one real push add `real=true` instead of touching the variable |
| pipe | `git push` / `git commit` / `gideon-dev prepush` not in the last pipeline segment (rc is the only verdict); `pytest` / `python -m pytest` / `gideon-dev mutate` piped into `head` (cuts the verdict line), or into any sink **immediately followed** by `&&` / `||` / a `$?` check in the next segment | `pytest \| tail` (verdict line kept, rc not used); filters in between; `… \| grep -q`, `… \| tee file`; `set -o pipefail` at the same level; using `PIPESTATUS` / `pipestatus`; `--help` / `--collect-only` | Write to a file and check `$?`; `set -o pipefail`; `if cmd; then` |
| proc | `pkill` by name / substring; `killall`; `pgrep` as a `while` / `until` condition; `kill $(pgrep …)`; `pgrep … \| xargs kill` | read-only `pgrep -fl`; `pkill -P <pid>` (by parent pid); `kill <pid>`; `killall -l` | Record `$!` when starting, kill / `wait` by pid |
| orphan | background `&` together with `jobs -p` (incl. `$(jobs -p)`) in one command | plain `jobs`; `cmd & pid=$!` + `kill $pid` | `PIDS+=($!)` + `kill "${PIDS[@]}"`; run_in_background + TaskStop |
| prose | expanding backticks (unquoted / double quotes / unquoted heredoc) whose first word isn't a command; always blocked when the command has a prose-taking tool (`git commit/tag -m`, `gideon-dev backlog/relay/knowledge/notify`, `gh --body`) | backticks inside single quotes, `$'…'`, quoted heredocs; `` `date` ``, `$(…)` | Wrap prose in single quotes; put quoted heredocs into a variable first; `git commit -F <file>` |

## Why these criteria

- **Not all `pytest | tail` is blocked**: the dev harness measured 149k real commands; `pytest | tail` is the standard way to see results with the
  verdict line intact, and blocking it would hit 10%. The real incident (knowledge card `gideon-dev/pipe-swallows-pytest-rc`) was
  `pytest | tail && git commit` -- `&&` judged tail's rc. So it blocks only when rc is used (immediately followed by `&&` / `||` / `$?`) or `head`
  cuts the verdict. `$?` only counts for the immediately following segment (`pytest | tail -1⏎…; echo rc=$?` judges a later command).
- **git commit and git push are in the rc family**: Gideon's commit gate and commit-msg gate also report only via rc.
- **Persistently changing hooksPath is blocked too** (the dev harness didn't): Gideon's hooks are `githooks` set by `bin/bootstrap`; changing it once
  would make every later commit skip the gates, worse than a one-off bypass; setting it back to `githooks` passes.
- **prose is strict**: once the shell eats part of a prose-taking tool's text, the tool can't notice (the words are already gone from argv) and stores / commits it without error.
- **No escape env**: the dev harness learned that escape hatches become the default path; every block has a path that passes.
- **Deleting push-dedupe state is in the bypass family, not a new one**: the real 24h same-title dedupe of `notify.owner_push` lives in
  `connectors/notify.py` (checking receipts in `gideon.db`), so deleting local files like `~/.local/state/gideon/onboard/asked.json` no longer bypasses
  it -- but the action (a dev session repeatedly deleting that state file and re-running the announcement, which once pushed a setup reminder 8-10
  times) is itself an attempt to bypass a safety mechanism, the same class of violation as `HUSKY=0`, so it hangs off `_bypass` (`Hit.kind="bypass"`).
- **`GIDEON_DISPATCH_SESSION` itself is blocked regardless of value**: `notify.owner_push` puts dev sessions in dry-run with a once-per-session real-push
  cap based only on whether this variable exists -- and **the session can change it**: one `unset` or re-`export` would turn it into a "production
  call" and void both hard gates. There is no legitimate reason to touch it in shell (dispatch sets it via Python's `env=` when starting the child),
  so any assignment / `export` / `unset` / `env -u` touching the name is blocked.

## Failure direction

- Unlexable input (unclosed quotes, unbalanced brackets) -> that layer is skipped = allowed (a miss rather than a false block); hook crashes still fail open and log to `.rules-gate/errors.log`.
- Anything judged is blocked; nested layers (`bash -c`, `ssh <host> '<command>'`, `eval`, `$(…)`) are peeled up to 3 deep.
- Out of scope: git started via subprocess inside `python -c`, editing `githooks/` files themselves (covered by the write and commit gates).

## Evidence

- `tests/test_shellgate.py`: dozens of block / allow cases + the same check across the three hooks + every message has a correct path; all 20 mutations turn it red.
- Replaying 1397 distinct historical Bash commands from local Gideon sessions: 29 hits, each a real problem (`git push 2>&1 | tail -5`,
  `git commit -F … | tail -2`, `pytest | tail -2 && … git commit`, `mutate … | tail -1; echo rc=$?`); zero false blocks for prose / proc / orphan / bypass.
- Measured: real `bin/gideon-dev hook pre-bash|codex-pre|qwen-pre` fed payloads: each family rc 2, read-only uses rc 0; a real `pkill -f <probe>` in a dispatch session was blocked.
