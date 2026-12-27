+++
id = "dispatch"
title = "Dispatch to gideon-dev sessions"
summary = "dispatch builds an out-of-repo git worktree per backlog item and starts an agy / codex / claude session in it (auto picks by engine_prefs.toml windows, next vendor on quota, cards agy-dev / codex-dev; ops: no worktree), one at a time; rate limits go to relay; on completion it verifies by read-back and cleans up."
expert = "gideon-dev"
paths = ["src/gideon/dev/dispatch.py", "src/gideon/dev/dispatchflow.py", "src/gideon/dev/dispatchhost.py", "src/gideon/dev/dblock.py", "src/gideon/dev/dispatchpark.py", "src/gideon/dev/dispatchdb.py", "src/gideon/dev/selfheal.py", "config/selfheal_declarations.toml"]
design = ["docs/design/dispatch.md", "docs/design/dispatch-repair.md", "docs/design/dispatch-server.md", "docs/design/dispatch-ops.md", "docs/design/dispatch-selfheal.md", "docs/design/dispatch-claude-ticket.md", "docs/design/dispatch-friday.md", "docs/design/dispatch-state-db.md", "docs/design/dispatch-flow.md"]
tests = ["tests/test_dispatch.py", "tests/test_dispatch_server.py", "tests/test_dispatchhost.py", "tests/test_dispatchdb.py", "tests/test_selfheal.py", "tests/test_selfheal_route.py", "tests/test_dispatch_replay.py"]
+++
- The dispatcher never writes the repo (state goes to the DB, `dispatch-state-db.md`); worktree at `~/.local/state/gideon/worktrees/<id>` (branch dispatch/<id>); fetch failure / unmerged leftover branch / item not pushed -> refuse.
- **Who does it** (`agent_for`, card `expert-dev`): the expert by code ownership; ops builds no worktree; recorded in history. Handling one item is a graph.
- Verification (in the worktree): item done with a valid live-test section in evidence (`backlog.live_test_problem`), clean, pushed to origin/main, session left a done marker, domain-session landing ownership (`landcheck`) -> remove worktree + branch, fast-forward the main worktree; ops (`ops=True`) skips the git-tree check, only done/blocked + live-test section.
- Failed: relay resumes the original session to repair (max 2 rounds); still failing / blocked -> park, `selfheal` classifies: redispatch if self-healable, otherwise notify the owner right away, then continue with the next item; 3 failures in a row stop the queue.
- Sessions carry `GIDEON_DISPATCH_SESSION`: `relay start` is a no-op; relay lock held -> wait.
- Dispatch host = `dispatcher` in machines.toml (now friday; `dispatchhost.py`); cross-host single flight = DB lock (`dblock.py`); both hosts install the tick, non-dispatchers skip; managed accounts sleep while cooling; `drain` drains.
- Review-debt hint: written into `Verdict.detail`; never changes the verification result.
- Killed at the 6 h cap: event + Bark; blocked marks also go to `dispatch_park`.
- **Stuck self-heal** (`selfheal.py`): code classification -> redispatch / back off / deploy read-back / notify owner; convergence gate, persistent-failure gate, declaration gate (`config/selfheal_declarations.toml`); `dispatch order|pause|resume|heal`.
