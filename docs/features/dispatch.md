+++
id = "dispatch"
title = "Dispatch to gideon-dev sessions"
summary = "dispatch builds an out-of-repo git worktree per backlog item and starts a claude -p --agent <owning expert> (or codex, see codex-dev) session in it (ops: no worktree), one at a time; rate limits go to relay; on completion it verifies by read-back and cleans up."
expert = "gideon-dev"
paths = ["src/gideon/dev/dispatch.py", "src/gideon/dev/dblock.py", "src/gideon/dev/dispatchpark.py", "src/gideon/dev/selfheal.py", "config/selfheal_declarations.toml"]
design = ["docs/design/dispatch.md", "docs/design/dispatch-repair.md", "docs/design/dispatch-server.md", "docs/design/dispatch-ops.md", "docs/design/dispatch-selfheal.md"]
tests = ["tests/test_dispatch.py", "tests/test_dispatch_server.py", "tests/test_selfheal.py", "tests/test_selfheal_route.py"]
+++
- The dispatcher never writes the repo (state lives in the state dir); worktree at `~/.local/state/gideon/worktrees/<id>` (branch dispatch/<id>); fetch failure / unmerged leftover branch / item not pushed -> refuse.
- **Who does it** (`agent_for`, card `expert-dev`): dispatch to the expert by code ownership; ops builds no worktree; recorded in `history.jsonl`.
- Verification (in the worktree): item done with a valid live-test section in evidence (`backlog.live_test_problem`), clean, pushed to origin/main, session left a done marker, domain-session landing ownership (`landcheck`) -> remove worktree + branch, fast-forward the main worktree; ops (`ops=True`) skips the git-tree check, only done/blocked + live-test section.
- Failed: relay resumes the original session to repair (max 2 rounds); still failing / blocked -> park, `selfheal` classifies: redispatch if self-healable, otherwise notify the owner right away, then continue with the next item; 3 failures in a row stop the queue.
- Sessions carry `GIDEON_DISPATCH_SESSION`: `relay start` is a no-op; relay lock held -> wait.
- Resident dispatch host (server; friday evaluated and rejected, `dispatch-friday.md`): cross-host single flight = gideon DB advisory lock (`dblock.py`, DB unreachable -> refuse); server cron `dispatch tick` starts the queue;
  server sessions use managed accounts from the NAS source of truth (`agents.claude.SessionAuth`), sleeping until reset when all are cooling; available memory < `MIN_FREE_MB` -> postpone; `dispatch drain` drains. Doc `docs/design/dispatch-server.md`.
- Review-debt hint: written into `Verdict.detail`; never changes the verification result.
- Killed with -9 at the 6 h per-round cap: `_timeout_report` logs an event + Bark; in DB mode blocked marks are also written to table `dispatch_park`, visible across hosts.
- **Stuck self-heal** (`selfheal.py`): code classification -> redispatch / back off / deploy read-back / notify owner; convergence gate, persistent-failure gate, declaration gate (`config/selfheal_declarations.toml`); `dispatch order|pause|resume|heal`.
