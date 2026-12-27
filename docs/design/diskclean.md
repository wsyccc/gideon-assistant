# Scheduled local disk cleanup for Gideon (diskclean)

Design decision: almost everything on the disks of every machine should be in current use; unused things are cleaned on a schedule.
Only things **Gideon itself** produced are cleaned here; old versions of shared software (node / npm / claude / codex / brew / pip caches) belong to `swclean.md`, ⛔ not deleted here.
Source of truth: `src/gideon/dev/diskclean.py` (criteria and protections) + `config/diskclean.toml` (switch, days, allow-listed dirs).

## What is cleaned (three kinds)

| Kind | Scope | Delete condition |
| --- | --- | --- |
| worktree | `<state dir>/worktrees/bl-*` | backlog item done / dropped ≥ `grace_days` (3) days ago; registered in `git worktree list`; `git status --porcelain --ignored=matching` shows only rebuildable caches (`__pycache__/`, `*.pyc`, `.pytest_cache/`, `.rules-gate/`, local backlog / knowledge-card caches — `git worktree remove` deletes ignored files too, so `.venv/`, `secrets*.toml` etc. stay); `git rev-list HEAD --not --remotes` is 0 → `git worktree remove` (⛔ never --force) + delete the `dispatch/<id>` branch already merged into origin/main |
| | item **dropped** with unpushed commits | deleted as abandoned: the commits must hang on a local branch; recorded in the backlog notes and read back before deleting (can't record → keep; already recorded → don't repeat) |
| | unregistered `worktrees/bl-*` containing only `.rules-gate/` | same backlog condition → delete the dir (leftover written back by hooks after worktree removal) |
| | `worktrees/.gideon-prepush-clean-*` | one-off detached copies from pre-push diagnostics (`pushgate._clean_worktree_rerun`, leaked if the process is killed): newest mtime in the tree ≥ 3 days, clean, HEAD on some branch or remote |
| allow-listed sweep | **first-level** entries of dirs listed in `[[sweep]]` | name matches `match`, newest mtime in the tree ≥ `days`; entries containing a registered worktree (review's `at-<sha>`) → `git worktree remove` first, then delete the whole dir |
| local service logs | `log` of this host's services in `config/services.toml` | last written ≥ `[logs].days` (30) days ago; logship watermark has the same inode and offset == size; no month files left in the stage and empty watermark `sizes` (logship deletes them only after a clean `--checksum` verify — the content receipt); the Synology reads back bytes ≥ the local file and the month file of the last write (UTC, or 3 hours later) is non-empty; no process has it open, and no non-root user with unreadable fds could write it |

Current allow-list: `review-*` (14 days), `agents/work/*` (one-off runner cwds, 14 days), `*.bak-*` / `*.bak` in a few dirs (14 days),
sessions and project dirs under Gideon's own Claude config dirs `agents/claude-home/<account>/projects` (30 days), and shell snapshots / session env / todos / debug / file history / paste cache in the same dirs (30 days).

**Not cleaned**: open / doing / blocked worktrees, worktrees with changes, done items' worktrees with unpushed commits, `face/` (used by face recognition), `gideon.db`,
credentials such as `agents/credentials.json`, the top level of Claude config dirs (`.claude.json` / `settings.json` / `backups/` / `plugins/`),
`.quarantine-*` (retired secret originals; see `knowledge/gideon-dev/retire-migrated-secret-originals.md`), `~/scratch` (cleaned by hand), `/tmp`.

## Protections (in code; config can't override)

- `check_conf`: sweep dirs must start with `~/`, be under `ALLOWED_ROOTS` (`~/.local/state/gideon`, `~/services`), contain no `..`, have no wildcard at the first level under the root,
  and stay out of `FORBIDDEN_DIRS` (worktrees / face / logship / nasprune / diskclean); `match` must be a first-level name; no days value below `MIN_DAYS` (3).
- `PROTECTED_NAMES` on the entry or in its subtree (`.credentials.json` / `credentials.json` / `.claude.json` / `auth.json` / `.env` / `gideon.db` / `*.pem` / `*.key`) → not deleted.
- Symlink entries are neither deleted nor followed; entries containing a `.git` not in the worktree registry (someone else's repo) → not deleted; `git worktree list` fails → worktrees untouched.
- Unreadable fds of root processes are not a blind spot: Gideon services all run as this user (services.toml) and root doesn't write these logs.
- The worktree the cleanup runs in is never deleted; unreadable backlog / unparsable `updated` = unjudgeable, untouched.

## One round (`bin/gideon-dev disk clean [--execute] [--no-notify]`)

1. Build the full list (age and bytes per item) and **first** write `~/.local/state/gideon/diskclean/last-plan.json` and the plan line in `history.jsonl`;
2. Delete (requires `--execute` and `armed = true`, otherwise dry run); each item is rechecked right before deletion (log inode / size / mtime and open state, tree mtime / protected names / newly appeared .git, worktree backlog status / clean / unpushed); if changed it is kept (recorded as "pre-delete recheck", not an error) until next round; worktrees go through git, everything else `rmtree` / `unlink`; prunable entries already in the registry are also `git worktree prune`d;
3. Read back: each path gone, worktrees (incl. nested) absent from `git worktree list`, nothing prunable; mismatches are errors, rc=1; write the result line (what was deleted, bytes freed, errors).
Local deletion is deterministic: readback "still there" = not deleted; there is no "unknown result"; the next round rejudges by the same criteria, ⛔ never adding --force.

Scheduled job `diskclean-server` (server, daily at 04:41, `config/services.toml`); Bark (passive, `cleanup` class) when something was actually deleted or errored.
`history.jsonl` / `last-plan.json` are records shipped to the Synology by logship (`diskclean` in `config/records.toml`).
The report lists as "stuck" only really blocked items (with the first sentence of the block reason); open / doing are just "N trees in progress"; `backlog-unblock.md` works on the stuck ones daily.

## Existing-solution evaluation

- Candidates: `tmpreaper`, systemd-tmpfiles, Claude Code's `cleanupPeriodDays`: age only; none know worktrees, backlog state or "shipped first".
- Conclusion: build it, reusing dispatch's worktree convention, logship's watermark and nasprune's rsync listing parser.

## Source of truth and periodic checks

- Backlog status: the gideon DB on the Synology (`Backlog.get`); worktree registry: `git worktree list --porcelain`; log shipping: logship `offsets.json` + Synology `rsync --list-only`.
- Per-round results in `diskclean/history.jsonl`; `svchealth` watches the scheduled job with `max_silence = 3d`.

## How changing facts are derived

- "Unused for how long" is always the **newest** mtime in the whole tree (never the dir's own mtime, which deletions rewrite); worktrees use the latest done / drop time in the backlog log (`updated` if there is no log; later notes don't postpone).
- "Log fully shipped" is watermark offset == current size, cross-checked with bytes read back from the Synology.

## Agent fallback

No model: all criteria are deterministic. Unjudgeable (backlog unreadable, git failure, Synology unlistable, /proc unreadable) → **never delete**, record the reason, rejudge next round.

## What will change / what to do on errors

- A new dir that accumulates long-lived stuff: add a `[[sweep]]` to `config/diskclean.toml` (the self-check blocks bad dirs); new credential names go into `PROTECTED_NAMES`.
- To pause real deletion: commit `armed = false` and it becomes a dry run.
- rc=1 (readback mismatch / git can't remove a locked worktree) → check Bark and the result lines in `history.jsonl`, fix by hand, the next round converges; ⛔ never add --force.
- Other machines (rusty / friday) hold very little Gideon data, so it isn't deployed there; add a services.toml entry if needed.
