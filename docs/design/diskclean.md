# Scheduled local disk cleanup for Gideon (diskclean)

Design decision: almost everything on the disks of every machine should be in current use; unused things are cleaned on a schedule.
Only things **Gideon itself** produced are cleaned here; old versions of shared software (node / npm / claude / codex / brew / pip caches) belong to the dev-harness janitor, ⛔ not here.
Source of truth: `src/gideon/dev/diskclean.py` (criteria and protections) + `config/diskclean.toml` (switch, days, allow-listed dirs).

## What is cleaned (three kinds)

| Kind | Scope | Delete condition |
| --- | --- | --- |
| worktree | `<state dir>/worktrees/bl-*` | backlog item done / dropped with `updated` ≥ `grace_days` (3) days ago; registered in `git worktree list`; `git status --porcelain --ignored=matching` shows only rebuildable caches (`__pycache__/`, `*.pyc`, `.pytest_cache/`, `.rules-gate/`, local backlog / knowledge-card caches — `git worktree remove` deletes ignored files too, so `.venv/`, `secrets*.toml` etc. stay); `git rev-list HEAD --not --remotes` is 0 → `git worktree remove` (⛔ never --force) + delete the `dispatch/<id>` branch already merged into origin/main |
| | unregistered `worktrees/bl-*` containing only `.rules-gate/` | same backlog condition → delete the dir (leftover written back by hooks after worktree removal) |
| | `worktrees/.gideon-prepush-clean-*` | one-off detached copies from pre-push diagnostics (`pushgate._clean_worktree_rerun`, leaked if the process is killed): newest mtime in the tree ≥ 3 days, clean, HEAD on some branch or remote |
| allow-listed sweep | **first-level** entries of dirs listed in `[[sweep]]` | name matches `match`, newest mtime in the tree ≥ `days`; entries containing a registered worktree (review's `at-<sha>`) → `git worktree remove` first, then delete the whole dir |
| local service logs | `log` of this host's services in `config/services.toml` | last written ≥ `[logs].days` (30) days ago; logship watermark same inode and offset == file size; no remaining month files for the service in the stage and empty watermark `sizes` (logship deletes stage month files only after a clean `--checksum` verify — that is the content receipt, not size alone); the Synology reads back cumulative bytes ≥ the local file, and the month file for the UTC month of the last write (or the month 3 hours later) exists and is non-empty; no process in `/proc/*/fd` has it open, and no non-root user has "unreadable fds and can write this file" |

Current allow-list: `review-*` (14 days), `agents/work/*` (one-off runner cwds, 14 days), `*.bak-*` / `*.bak` in a few dirs (14 days),
sessions and project dirs under Gideon's own Claude config dirs `agents/claude-home/<account>/projects` (30 days), and shell snapshots / session env / todos / debug / file history / paste cache in the same dirs (30 days).

**Not cleaned**: open / doing / blocked worktrees, worktrees with changes / unpushed commits, `face/` (used by face recognition), `gideon.db`,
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

## Existing-solution evaluation

- Candidates: `tmpreaper` / `tmpwatch` (delete trees by atime/mtime), systemd-tmpfiles (age rules in `/etc/tmpfiles.d`), Claude Code's built-in `cleanupPeriodDays` (only its own current config dir's sessions).
- Maintenance: systemd-tmpfiles ships with the OS; tmpreaper is low-activity; all only look at age.
- License: GPL / LGPL, free.
- Security: none understand git worktrees (may lose unpushed commits), backlog state or "delete only after shipped"; systemd-tmpfiles needs root edits to `/etc`.
- Conclusion: build it, reusing dispatch's worktree convention, logship's watermark and nasprune's rsync listing parser.

## Source of truth and periodic checks

- Backlog status: the gideon DB on the Synology (`Backlog.get`); worktree registry: `git worktree list --porcelain`; log shipping: logship `offsets.json` + Synology `rsync --list-only`.
- Per-round results in `diskclean/history.jsonl`; `svchealth` watches the scheduled job with `max_silence = 3d`.

## How changing facts are derived

- "Unused for how long" is always the **newest** mtime in the whole tree (never the dir's own mtime, which deletions rewrite); worktrees use the backlog `updated` (notes added after done / dropped only postpone, never advance).
- "Log fully shipped" is watermark offset == current size, cross-checked with bytes read back from the Synology.

## Agent fallback

No model: all criteria are deterministic. Unjudgeable (backlog unreadable, git failure, Synology unlistable, /proc unreadable) → **never delete**, record the reason, rejudge next round.

## What will change / what to do on errors

- A new dir that accumulates long-lived stuff: add a `[[sweep]]` to `config/diskclean.toml` (the self-check blocks bad dirs); new credential names go into `PROTECTED_NAMES`.
- To pause real deletion: commit `armed = false` and it becomes a dry run.
- rc=1 (readback mismatch / git can't remove a locked worktree) → check Bark and the result lines in `history.jsonl`, fix by hand, the next round converges; ⛔ never add --force.
- Other machines (rusty / friday) hold very little Gideon data (inventory: rusty 196K, friday only the in-use ego-klasso), so it isn't deployed there; add a services.toml entry for that host if needed.
