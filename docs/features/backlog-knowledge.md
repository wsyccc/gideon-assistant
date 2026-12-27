+++
id = "backlog-knowledge"
title = "Backlog and knowledge cards"
summary = "bin/gideon-dev backlog (truth = gideon.backlog in the NAS DB; planning/backlog/ is a local cache; offline → outbox) and knowledge (knowledge/<expert>/<slug>.md); separate from the work harness."
expert = "gideon-dev"
paths = ["src/gideon/dev/backlog.py", "src/gideon/dev/backlogdb.py", "src/gideon/dev/backlog_sql/**", "src/gideon/dev/intake.py"]
design = ["docs/dev/planning.md", "docs/design/backlog-db.md", "docs/design/intake.md"]
tests = ["tests/test_planning_tools.py", "tests/test_backlog_db.py", "tests/test_intake.py"]
+++
- ⛔ Don't hand-edit items (the next online read overwrites the cache); use the commands. `done` needs evidence with a valid `实测:` (live-test) segment (`live_test_problem`, rejected otherwise); block / drop need a reason; only `auto` items enter the dispatch queue.
- `kind`: feature / bug / chore / idea / ops (ops = investigation / operations, dispatched to the domain expert). Fix kind / expert with `backlog recast <id> --kind … --expert …` (status / evidence untouched; migration `backlog_sql/0003_backlog_kind_ops.sql`). For `kind=ops` the `expert` must be a `mode=specialist` domain expert (`validate` rejects `gideon-dev`/`gideon`) — else it runs outside the coordination gate with no worktree / git checks; see `docs/design/dispatch-ops.md`.
- Items can carry feature-card ids (`cards` field, `add --card` / `backlog cards <id> --text`): open linked items are only hinted at the end of the required pack, ⛔ not required reading; see `docs/design/backlog-db.md`.
- DB mode (repo has `config/backlog.toml` with store = "db"): every write carries a rev (DB function `gideon.backlog_apply`; rev mismatch writes nothing) + an op uid (replay dedupe); unreachable / unknown → host outbox, flushed by the next backlog command. One state machine: `backlog.apply_op`. sync() holds the outbox lock and re-checks applied(uid) on errors.
- Tests pin file mode (conftest sets `GIDEON_BACKLOG_STORE=file`); DB tests use the `pgdb` fixture (throwaway PG, tests/pgtmp.py).
- Knowledge card kinds: pitfall / howto / fact / decision; expert files list their cards (gen). Cards of the 7 `mode=specialist`
  experts have a size cap (`expertgate.KNOWLEDGE_CARD_MAX_BYTES=1536`, checked by `bin/gideon-dev expert check`;
  split the card, don't raise it), see the `expert-gate` card.
- `depends_on` / `backlog intake '<one sentence>'` (`intake.py`): one sentence → items + dependencies;
  see `docs/design/intake.md`.
