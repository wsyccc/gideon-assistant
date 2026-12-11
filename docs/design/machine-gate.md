# No repo edits on non-dev hosts + registry gate for new env / out-of-code config

> Mirrors dev-harness `claude/hooks/block-mirror-harness-write.py` / `lib/mirrorcommit.py` (zero local commits on non-dev hosts) and
> `lib/deploytodo.py` / `deployment/deploy_todos.yaml` (new env vars must be registered). Design decision: copy dev-harness's
> battle-tested hard gates in full. Criteria live in `src/gideon/dev/machinegate.py` and `src/gideon/dev/envreg.py`.

## 1. No repo edits on non-dev hosts (`machinegate.py`)

### Problem

`docs/dev/placement.md` says "edit code only on the MacBook (later Friday); clones elsewhere only `git pull --ff-only`",
but that was prose with no gate. The main worktrees on server / Rusty are `git pull --ff-only`'d by `autosync.py` every 5 minutes, which requires a
clean worktree; one hand edit or commit (by a person or a runaway agent) makes autosync report `dirty` or `pull --ff-only
failed`, the machine never catches up with main — and **nobody is notified**; it just sits in `~/.local/state/gideon/deploy/autosync.json`.

### Role criterion (same shape as dev-harness; one for the whole repo)

The AND of two facts:
1. **Machine identity**: `hostid.is_dev_host()` — only `mac` / `friday` (`hostid.DEV_HOSTS`) are dev hosts; an unrecognized identity
   (`HostUnknown`) counts as non-dev (fail-closed).
2. **Is this repo a dispatch linked worktree**: `machinegate.is_linked_worktree` — a linked worktree's `.git`
   is a file (`gitdir: <main repo>/.git/worktrees/<name>`), the main worktree's `.git` is a directory. Every dispatched item gets
   a linked worktree outside the repo at `~/.local/state/gideon/worktrees/<id>` (`dispatch.py::worktree_dir` / `prepare_worktree`);
   sessions edit, commit and `git push origin HEAD:main` **there**; the main worktree is only touched by autosync's `git pull --ff-only`.

`machinegate.blocked(root)`: linked worktrees always pass (any machine; dispatch does this daily on server);
main worktrees on dev hosts pass (normal work on the mac); **main worktrees on non-dev hosts are always blocked** (writes + commits).

### Two layers + existing backstop

1. **The three CLI hooks** (`hooks.py`):
   - `hooks.pre_write` (Write/Edit/MultiEdit, plus shell write targets recognized by `bash_pre_write`): when `rels` is non-empty it first checks
     `machinegate.blocked(C.REPO_ROOT)`, before the rules-read check (machine identity is more fundamental).
   - The commit leg of `hooks.bash_violation`: recognizes `git commit` (incl. `--amend`, `GIT_INDEX_FILE=… git -C <dir> commit`,
     reusing the dead-command gate's segmenting / env stripping), resolves the target repo root (`-C <dir>`, else cwd, else `C.REPO_ROOT`)
     and applies `machinegate.blocked`.
   - Covers Claude (`pre-write` / `pre-bash`), Codex (`codex-pre`) and Qwen (`qwen-pre`) — all share the same functions.
2. **`githooks/pre-commit`** (`machinegate.precommit_check`, channel-independent backstop): manual `git commit` bypassing the hooks
   (typed in a terminal or run by another program) is still blocked. `core.hooksPath=githooks` is set by `bin/bootstrap` on every clone;
   linked worktrees share repo-level config, so dispatch worktree commits run this hook too — and since
   `is_linked_worktree` judges "which repo the commit targets", not "which machine", worktree commits always pass. ⛔ The only way past is
   `--no-verify` (globally forbidden).
3. **Existing backstop** (not new, but together it means "almost never happens" rather than "only line of defense"): even if both layers are bypassed
   (`git commit-tree` + `update-ref` plumbing), autosync's `dirty` / `pull --ff-only failed` still leaves a trace in
   `autosync.json`, just without notifying the owner and later than the first two layers.

### Escape hatch

`GIDEON_ALLOW_REPO_WRITE_ON_NONDEV=1`: genuine emergency requiring a hand edit in a non-dev host's main worktree. Every use is logged
(`machinegate.record_escape` appends to `.rules-gate/machine-gate-allow.log`: time, who, note), only when the action would otherwise have been
blocked (no noise for sessions that merely have the variable set). Registered in `config/env_registry.toml`.

## 2. Registry gate for new env / out-of-code config (`envreg.py`)

### Problem

"New env var → must register key, purpose, example, consequence if unset and manual steps, or deployment won't know to set it" — dev-harness enforces this
only for its own product repos; Gideon's repo had no gate: a new `os.environ.get("X")` went unregistered until the key was missing on a real host
and the feature silently didn't work.

### Criteria (four legs, all strict, same shape as dev-harness `lib/deploytodo.py`)

1. **Only lines added in this push**: `git diff origin/main...HEAD` (triple-dot = relative to merge-base) — no scanning of history;
   existing env reads are not "new", so the gate never retroactively flags old code.
2. **Skip paths that don't affect deployment**: `tests/`, `docs/`, `knowledge/`, `planning/` and `.md/.toml/.lock/.txt` are ignored;
   env names there are mostly examples, and forcing registration would only add noise.
3. **A key with a non-empty literal default = tunable, no registration required**: `os.getenv("K", "15")` (or JS `process.env.K || 'x'`)
   works without being set and should not block a push; `os.getenv("K", "")` (empty default) / `os.environ["K"]` (no default) must be registered.
4. **Registered = the key name appears literally anywhere in `config/env_registry.toml`** (⛔ not only in `key = "..."`): people may
   mention a key inside `purpose` / `manual_steps`; matching structured fields only would misjudge that as unregistered.

⛔ No `config/env_registry.toml` in the repo → pass but say so ("no ledger" must not look the same as "checked, all fine") —
a door left for possible future sub-repos without a ledger; Gideon's own repo has one.

### Entry format (`config/env_registry.toml`)

```toml
[[entry]]
key = "BARK_DEVICE_KEY"
purpose = "point-to-point notifications via the Bark push service on server"
example = "abcdEFGH1234"
if_unset = "Bark notifications fail silently; the family gets no reminders"
manual_steps = "copy the Device Key from the Bark app settings into server's secrets (not in the repo)"
```

Fill every field: key, purpose, example (⛔ never a real secret), consequence if unset, manual steps (if none, say "none, put it in an out-of-repo secrets
file"). ⛔ Not a `bin/gideon-dev gen` artifact; hand edits are fine, the format is a convention.

### Wiring

`pushgate.prepush` runs it before the hold gate (cheapest, no local pre-push lock needed): no issues / all registered / no ledger → continue;
diff base can't be computed or a new key is unregistered → `RC_ENV_GATE` (4), prints a ready-to-paste entry skeleton, **never reaches the lock and test stage**.
Standalone: `bin/gideon-dev deploy env-check`.

### Escape hatch

`GIDEON_ENV_REGISTRY_ALLOW=K1,K2` (comma-separated keys to let through this time): logged only when it actually mattered
(`envreg.record_allow` appends to `.rules-gate/env-registry-allow.log`); the reason goes into the delivery report. Registered in
`config/env_registry.toml` (even the escape hatch's own key is registered — bootstrapped).
