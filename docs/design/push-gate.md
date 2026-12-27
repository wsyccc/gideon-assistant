# Push kit: landed / pre-push serial lock / push-hold

> Mirrors the dev harness's `lib/landedcheck.py`, `lib/prepushlock.py`, `lib/pushhold.py` (design decision: copy the dev harness's battle-tested
> hard gates in full). Logic only in `src/gideon/dev/pushgate.py` (the module docstring explains each rule); tests `tests/test_pushgate.py`.
> The full suite runs in parallel per machine: when the caller passes no pytest args `parallel_args` decides, friday `-n min(12, cores − 6)`, mac `cores − 2`, others serial (`dispatch-friday.md`).

## Commands

```
bin/gideon-dev landed [<rev>…] [--branch main] [--no-fetch] [--json]   # rc 0 on origin/<branch> / 1 not / 2 undecidable
bin/gideon-dev push-hold set [<rev>] --reason '…'                        # default HEAD
bin/gideon-dev push-hold clear <rev> --reason '…'                        # rev may be a prefix of the held sha (after rebase the original may be gone from the branch)
bin/gideon-dev push-hold list [--all]                                    # --all includes released history (who, when, why)
bin/gideon-dev prepush                                                   # called by githooks/pre-push, stdin = git's ref list
```

## (1) landed: closure = the commit is on origin

- **Problem**: several sessions push to the same origin/main. When your push is rejected (someone pushed first), their push may already have
  carried your commit; conversely a push returning 0 may have pushed another ref. Using the push command's result as the closure criterion is wrong
  both ways: duplicate pushes / falsely judging something undelivered.
- **Rule**: after `git fetch origin`, `git merge-base --is-ancestor <sha> origin/<branch>`.
- **Three states**: `landed` (0) / `not-landed` (1, go push) / `unknown` (2: rev unknown locally, fetch failed, git error). unknown beats
  not-landed; an empty list is unknown. The last line is a self-contained summary (`| tail -1` works, but don't let a pipe swallow rc).
- **Dispatch verification** (`Dispatcher.tree_problems`) uses the same `check_landed(where, ["HEAD"])`: unknown -> git failure (not repairable, the
  session isn't asked to push again), not-landed -> "not on origin" (with the count of unpushed commits). The dispatch prompt says only landed counts.

## (1.5) backlog done checks the commit is in main

Continued in `docs/design/done-landed.md`: on `backlog done`, the commit ids in evidence and the worktree HEAD must both be in origin/main (the same `check_landed`).

## (2) pre-push serial lock: sessions don't run full suites in parallel

- **Problem**: dispatch worktrees, the main session and the owner pushing at once each run the full suite in pre-push and slow each other down. A
  worse variant was measured in the dev harness: a lock wait cap of 120 s < one full run, so every latecomer waited out the cap and "ran anyway" ->
  5 parallel full runs, load 500, no commit landed for 25 minutes.
- **How**: one local flock `<state dir>/prepush/prepush.lock` (state dir = `GIDEON_STATE_DIR` or `~/.local/state/gideon`, shared by all worktrees /
  clones). pytest runs only while holding the lock, which is released afterwards; holder card `prepush.holder.json` (pid, start time, dir, branch);
  waiters print "waiting for whom, for how long" every 30 s.
- **How long**: `QUEUE_DEPTH × SUITE_WALL_S` (constants in code, = willing to queue behind 3 worst-case holders), hard cap `MAX_WAIT_S`; env
  `GIDEON_PREPUSH_LOCK_WAIT_S` overrides (invalid values fall back to the default, 0 = don't wait). ⛔ Never a constant shorter than one full run.
- **Wait exhausted**: tests don't run, the push fails, rc 75 (EX_TEMPFAIL). Correct path: let it finish, then push; if the holder is truly stuck,
  stop it and push. ⛔ No degrading to parallel, ⛔ no switch to disable the lock, ⛔ don't delete the lock file, ⛔ never --no-verify.
- Waiting happens before pytest starts and doesn't consume test time.

## (3) push-hold: commits not to push yet can't be carried along

- **Problem**: `git push` pushes branches. If the owner says "don't push this yet", any other session pushing the same branch carries it along
  without a word from git (this actually happened in the dev harness).
- **Ledger**: `<git-common-dir>/gideon/push-holds.jsonl`, shared by all worktrees of the repo (holds set in the main worktree are visible to dispatch
  worktree pushes); outside the worktree. Append-only: one line per `hold` / `release` (sha, patch-id, title, reason, `user@host`, pid, time); the
  last entry for a sha wins.
- **Who may set / clear**: anyone, but both need a reason (>= 4 chars, placeholders don't count), and clearers leave their name. It guards against
  well-meaning agents going astray, not adversaries -- so no fake strength like "only the owner may clear"; the dispatch prompt tells sessions ⛔
  never to clear the owner's holds.
- **Rule** (pre-push, for every ref git feeds in): do the commits newly sent by this ref (`rev-list <local> --not <remote_sha>`; remote sha unknown
  locally / new branch -> `--not --remotes`) include a held commit -- by sha, or by `git patch-id --stable` to recognize the same change after a
  rebase (dispatch sessions `pull --rebase` before pushing; sha-only matching would void holds on every rebase). If so -> blocked (rc 1), naming who
  set it, the reason and two correct paths: `push-hold clear`, or push only the part before the hold (a `git push origin <sha>:<ref>` computed on the
  first-parent chain, guaranteed not to carry the hold).
- **Not blocked**: local == remote (nothing sent), ref deletion, branches not containing it, already on the target ref (not in the range). Being on
  *some* remote branch only produces a "hold is moot" hint, ⛔ never an exemption: a held commit pushed to a backup branch still blocks pushing main.
- **Undecidable always blocks** (rc 3): unparseable / unreadable ledger lines, git unable to compute ranges / patch-ids. The only fail-open is a
  missing ledger file (never used), in which case no git runs except one `rev-parse --git-common-dir`.
- Holds are local: unpushed commits exist only on the machine that created them, so other machines can't push them.

## (4) When red, report which tree + re-run dirty trees on a clean copy

- **Problem**: several sessions / the owner may share one worktree. When the full suite is red, it's unclear whether "the commits being pushed are
  broken" or "**uncommitted** WIP in the worktree broke tests" -- very different handling, identical logs.
- **How** (only after a red run, zero cost when green): first print which tree ran red (repo path, branch, short HEAD sha, dirty or not via
  `git status --porcelain`); if dirty -> create a **clean copy of HEAD** (`git worktree add --detach` in a **sibling dir** of the repo -- in `/tmp`
  tests deriving paths from the repo's parent would go extra red, as measured in the dev harness) and run the same pytest for diagnosis: green =
  the red came from uncommitted changes, not the commits being pushed; still red = the commits are broken.
- **⛔ Diagnosis only; it never changes whether the push passes**; errors in the diagnosis fail open and never hide or rewrite a real red.

## Hook order

`githooks/pre-push`: read all stdin (prevents SIGPIPE) -> clear `git rev-parse --local-env-vars` (git exports GIT_DIR when pushing from a worktree) ->
check .venv -> `bin/gideon-dev prepush`: env registry gate (cheapest) -> gate ratchets -> hold gate -> take the lock -> full pytest (with attribution diagnosis when red).
