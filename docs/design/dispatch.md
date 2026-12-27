# Dispatch (gideon-dev dispatch)

## Problem

A sub-agent launched from another repo cannot see `.claude/agents/gideon-*` and bypasses this repo's rule-write gate. Expert definitions and hooks load only when **the session starts inside this repo**, so dispatch starts a new `claude -p --agent gideon-dev` session in a checkout of this repo. `dispatch` turns that into code: create a dedicated worktree per item, start the session in it, hand rate limits to relay, verify by read-back when done, clean up — one item at a time.

**Dedicated worktree**: a session sharing the repo root with the main session and the owner would be blocked by their uncommitted changes, and its `git add -A` could sweep them into its commit. So each item gets a git worktree outside the repo at `~/.local/state/gideon/worktrees/<id>` (branch `dispatch/<id>`, cut from origin/main). Claude Code starts there and still loads the checked-out `.claude/` (expert definitions + hooks); `.venv` falls back to the main worktree's copy via `bin/gideon-python`.

## Usage

```bash
bin/gideon-dev dispatch next                       # preview the next queue item (auto + open, by priority)
bin/gideon-dev dispatch run <id>                   # foreground, by name (auto not required)
bin/gideon-dev dispatch queue --max 3              # foreground queue; next only after the previous verifies
bin/gideon-dev dispatch start <id>                 # background (new process group; caffeinate -i on macOS)
bin/gideon-dev dispatch start --queue --max 3      # run the queue in the background
bin/gideon-dev dispatch status                     # running?, current item/session, leftover worktrees, last 5 results
bin/gideon-dev dispatch clean <id>                 # clean a leftover worktree (must be clean + merged; never forced)
bin/gideon-dev backlog auto <id>                   # let this item into the queue (only if the owner isn't needed)
```

`run` / `queue` / `start` all accept `--nudge-idle-min` (default 20), `--max-rounds`, `--claude-bin`, `--config-dir`, `--auth login|managed`, `--no-notify`. `tick` / `drain`: see `dispatch-server.md`.

State dir `~/.local/state/gideon/dispatch/`: `dispatch.lock` (single-flight lock), `current.json` (item and session being dispatched), `history.jsonl` (one result per item), `dispatch.log` (background output). Per-session records: `relay/<session>/run-NNN.json`.

## Who does the work

By code ownership: domain code -> the domain expert, shared code -> `gideon-dev` (`expert-dev.md`); `kind=ops` see `dispatch-ops.md`.

## Flow and criteria (source of truth: `src/gideon/dev/dispatch.py`)

1. **Single flight**: take the `dispatch.lock` flock, then a cross-host advisory lock in the gideon DB (`dblock.py`); if either fails -> `refused` (DB unreachable also refuses). `start` checks before spawning a background process.
2. **Before starting**: `git fetch` must succeed, then build the worktree: `git worktree prune` -> an existing `worktrees/<id>` on branch `dispatch/<id>` is a leftover from a run that did not verify, **reuse it**; otherwise `git worktree add -B dispatch/<id> <path> origin/main`. A leftover branch with commits not on origin/main -> `refused` (never overwrite with -B). Item not open/doing -> `refused` (the new worktree is removed). The backlog's source of truth is the NAS database (`docs/design/backlog-db.md`), identical from any worktree (`Dispatcher.backlog_at`); only file mode (tests) reads the worktree copy, where unpushed items count as "backlog not pushed". **Whether the main worktree is dirty or has unpushed commits does not matter.** The dispatcher **never writes the repo** (who was dispatched is recorded only in the state dir) — the session itself runs `backlog start` (writes the DB directly, no commit).
3. **First round**: in the worktree, `claude -p --session-id <new uuid> --agent gideon-dev --permission-mode auto`. The prompt states the context (worktree path, branch, never touch the main repo or stash, push via `git push origin HEAD:main`, on rejection `git pull --rebase origin main`), carries the item's title, acceptance criteria, notes, recent log, the start-of-work graph judgement (`flowcheck.start_step()`), and the closing commands (commit+push -> `backlog done` (checks the commit is in main) -> `relay done`; if the owner is needed, `backlog block` -> commit+push -> `relay block`). Domain experts are named in the prompt; gideon-dev consults them as sub-agents as needed (with explicit `"run_in_background": false`, see `docs/design/headless-gate.md`).
4. **Session never started** (claude failed to launch / no session file written): record `unverified` and return; never enter relay (it would wait forever and stall the queue).
5. **Continuation**: handed to relay (`agent=gideon-dev`, continuation prompt names this item). A first round that ends normally without a closing marker counts as "a self-continued round" and gets nudged after 2 minutes; rate limits sleep once until the reset time, per relay's criteria. The session carries `GIDEON_DISPATCH_SESSION`, so `relay start` inside it is a no-op; if the relay lock is held, wait — not a failure (see `docs/design/dispatch-repair.md`).
6. **Verification** (read back, never trust the session's self-report; tree checked in the worktree, item read from the DB): item status is `done` + evidence has a valid live-test section (criterion `backlog.live_test_problem`, the same one `backlog done` rejects on) + worktree clean + HEAD on origin/main (`pushgate.check_landed`, = `bin/gideon-dev landed`, fetches first; undecidable -> git failure) + relay ended with done. Only then `verified`. Each failed check is one `Problem` (not done / missing live test / dirty tree / not on origin / git failure), written into the result details and the repair prompt. After `verified`, clean up: `git worktree remove`, `git branch -D dispatch/<id>`, and if the main worktree is on main, `git merge --ff-only origin/main` (skipped if it would conflict; the note suggests a manual pull). Otherwise the worktree stays (path in details). Item `blocked` -> `blocked` (details = block reason, plus dirty-tree info if any). Everything else is `unverified`.
7. **Self-repair after failed verification / failures don't stop the queue**: session wrote done but verification failed -> resume the original session with the failed checks, at most 2 rounds; still failing / session blocks -> mark blocked in the state dir + Bark, move on to the next item. See `docs/design/dispatch-repair.md`.
8. **Queue**: picks only `auto = true` and `open` items (`doing` / `blocked` / items marked blocked in the state dir are not auto-picked), ordered by priority then creation time; items already dispatched this batch are skipped. **Stops only after `MAX_CONSECUTIVE_FAILS = 3` non-verified items in a row** (likely a broken environment); any success resets the count. Never auto-redispatch the same item (a rerun may repeat side effects).
9. **Notification**: one silent Bark per batch (`gideon-dev` group): all done / done, some need your attention / 3 failures in a row, queue stopped — plus each result. relay no longer pushes on its own.

## Why not gideon.agents.runner

runner = one model call with a structured result. Dispatch starts a hook-guarded **dev session** (Claude `--agent`; or agy / Codex plus one-time dev credentials, `agy-dev.md` / `codex-dev.md`), registered in the ALLOW list of `tests/test_agent_gate.py` like relay.

## Known limits

- The queue lives on the server (`dispatch-queue` in `config/services.toml`, cron runs `dispatch tick`); the cross-host lock guarantees one dispatcher at a time. See `docs/design/dispatch-server.md`.
- The first `claude -p` round runs at most 6 h (`run_timeout_sec`); a timeout goes to relay as rc=-9.
- Verification only checks "pushed?" and "item done?"; it does not replace review: `verified` changes are still spot-checked per REVIEW_GUIDE by a human or a later session.
- Commit hygiene is enforced by the commit gate (`docs/dev/planning.md`); `git stash` by the hard-rule gate.
