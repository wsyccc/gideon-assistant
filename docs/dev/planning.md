# Backlog, knowledge cards, commit gate, mutation probe

**Completely separate** from the dev harness's work backlog / knowledge cards / devharness DB on the Synology. Knowledge
cards sync across machines via git; the backlog's source of truth is the **gideon DB** on the Synology.

## Backlog

- **Source of truth = `gideon.backlog` in the gideon DB on the Synology** (design `docs/design/backlog-db.md`): server / rusty
  connect directly, the MacBook runs psql via `ssh server-remote`. `planning/backlog/<id>.toml` is only each worktree's
  local cache (gitignored, refreshed on online reads); when the DB is unreachable writes go to a local outbox, flushed
  first by the next backlog command. **Backlog changes need no commit.**
- In code, read-after-write uses `Backlog.read_back(id)` (source of truth only) + `op_landed(last_uid)` (did this op land);
  `get()` is a view that returns cache + optimistic outbox results when disconnected, ⛔ never use it to verify.
- Ids look like `bl-1a2b3c4d`. ⛔ Never hand-edit cache files; always use commands (they validate, write with rev, append timestamped logs).
- `planning/feature_list.json` holds the large phases (PA-xxx); backlog items are concrete work and can attach to a phase with `--feature PA-005`.
- Items can also attach feature-card ids (`--card <id>`, repeatable, or later `backlog cards <id> --text 'a,b'` to replace): attached open items are hinted (count and ids) at the end of the `context` read pack, ⛔ not part of the required reading (see `docs/design/backlog-db.md`).
- The session-start injection lists open items (P0 -> P3) plus a "dispatch queue" section (`hooks._dispatch_lines`): whether the dispatcher runs, the current item, the last 3 results + one usage line (file an item -> `backlog add … --auto`; start -> `dispatch start --queue`; progress -> `dispatch status`).

```bash
bin/gideon-dev backlog add --title 'ChargePoint: remind to move the car near 3 hours' --priority P1 --expert gideon-ha \
    --feature PA-006 --accept 'push at 2h50m of charging' --accept 'no push once unplugged'
bin/gideon-dev backlog list [--all] [--expert gideon-ha]
bin/gideon-dev backlog start <id>
bin/gideon-dev backlog done <id> --evidence 'tests/test_x.py::test_y;实测: ran on server, the phone got the push'
bin/gideon-dev backlog block <id> --text 'waiting for Friday'
bin/gideon-dev backlog auto <id>      # allow unattended auto-dispatch (or --auto on add); revoke with backlog manual <id>
```

`done` requires evidence; block / drop require a reason. Stuck items are unblocked daily by `bin/gideon-dev backlog unblock --execute`
(dependency done -> back to open; "waiting for live test" items check receipts against the `--until` criterion, `docs/design/backlog-unblock.md`):
give such blocks a criterion where possible, e.g.
`bin/gideon-dev backlog block <id> --text '等实测:…' --until 'cap=gmail.send_reply principal=feishu'`.

```bash
bin/gideon-dev backlog sync                  # flush the local outbox + refresh the cache (rc!=0 = something not yet in the DB)
bin/gideon-dev backlog db status             # how this machine connects, migration state, rows in the DB, outbox size
bin/gideon-dev backlog db migrate [--execute]   # create tables (run as schema owner gideon_admin; default shows the plan only)
bin/gideon-dev backlog db import [--execute]    # local *.toml -> DB (existing differing rows ⛔ not overwritten), compared row by row afterwards
bin/gideon-dev backlog db compare            # DB vs local files, row by row, field by field
```

**Closure is decided by live verification**: the `done` evidence must contain a 「实测:」 (live test) section -- the result of running
it where it really runs (the section ends at the next `;` / `；` / newline, at least 6 non-whitespace chars); if live
testing is truly impossible write 「实测: n/a — 理由」 (理由 = reason, also >= 6 chars). Invalid evidence makes `backlog done`
refuse and leaves the status unchanged; dispatch verification uses the same check (`backlog.live_test_problem`) and
records "missing live test". Old item files without the section still load (the check is not in `validate`).

**Done only after the commit is in main** (`donelanded.py`, doc `docs/design/done-landed.md`): push first, `landed HEAD` rc 0,
then done; commit ids in the evidence and the current worktree HEAD must both be in origin/main (rebased ids are replaced with the ones on main);
items without code changes write 「无代码提交」 (no code commit); undecidable cases (e.g. fetch failed) are refused. Commits of other repos are written `<repo>@<sha>` (not checked). The
experts' closing discipline is registered under `discipline` in `config/experts.toml` and generated into agent files.

`auto = true` means the item **does not need Alex present**; `bin/gideon-dev dispatch queue` only picks auto + open items;
named dispatch (`dispatch run <id>`) ignores auto. How dispatch runs and verifies: `docs/design/dispatch.md`.

## Knowledge cards

Verified, reusable lessons become cards `knowledge/<expert>/<slug>.md`, not entries in an agent's private memory (the next agent may be Codex or Qwen).

```bash
bin/gideon-dev knowledge recall shared calendar write [--expert gideon-calendar]
bin/gideon-dev knowledge add --expert gideon-ha --slug kelvin-removed --kind pitfall --title '…' --summary '…'
```

kind: pitfall / howto / fact (with a verification date) / decision (made by the owner). Expert files (`.claude/agents/gideon-*.md`) list their own cards automatically. Recall before acting.

## Commit gate (mandatory tests + doc sync)

`githooks/commit-msg` (`src/gideon/dev/commitgate.py`), regardless of which agent commits:

- Code changed (.py under src/, services/, plus bin/, githooks/) without tests -> rejected. Tests = `tests/**.py` or `test_*.py` at any depth under services (including its top level); a test file **deleted** in the same commit does not count.
- New code files, changed CLI flags, changed capability / expert / scheduled-job registrations without design-doc changes (docs/dev, docs/design, docs/reference, services/*/README.md) -> rejected.
- Feature cards (`docs/features/`): changing code owned by a card requires changing that card or a doc in its design list; matching cards need a receipt for their current version (`docs/dev/features.md`).
- Commit hygiene: if the **latest claim** on a staged path comes from another session -> rejected, with
  `git restore --staged <those paths>` in the message. Claims ledger `.rules-gate/claims/<session>.json` (`src/gideon/dev/claims.py`):
  writes allowed by the write gate (Claude / Codex / Qwen, including shell write targets it can recognize) and backlog writes
  are recorded; `githooks/post-commit` clears just-committed paths. It blocks only on positive evidence: unclaimed paths
  (edited by a human in a terminal, generated files) pass; an unrecognized current session (a human committing) is not checked.
  No escape hatch (if that session is gone and the change must be kept -> stop and report; the owner commits in a terminal).
  Shell commands record only definite write targets. The root fix is dispatch's isolated worktrees (`docs/design/dispatch.md`);
  `git stash` is blocked by the forbidden-command gate (`docs/dev/agents.md`).
- Agent gate (`docs/design/agent-use-registry.md`, ⛔ no escape hatch): new run_agent call sites must be claimed with `Agent-Use: <id>`
  (non-unique ids also rejected); a newly introduced degraded model order (absent in HEAD) must match a chain registered in
  `chain_exceptions.toml`; removing a registration (deleting the entry, clearing the id, qwen_first -> cloud_first, renaming the
  code file) while the code still uses it is also rejected (`agent-use-owner.md`).
- LangGraph gate (`commitgate.flow_verdict` → `flowcheck.verdict`): a new / largely changed multi-step flow that does not
  go through `gideon.adapters.flowgraph` -> blocked; logged to `<git-common-dir>/gideon/flowcheck.jsonl` only after the other gates pass. False positive: `Flowgraph: n/a — <reason>`;
  a small fix (≤120 lines) to a function already in `MUST`, with the migration filed as a still-open backlog item: `Flowgraph: 待迁移 bl-xxxxxxxx` (not accepted for new code / shape hits / unknown items);
  passes are also logged to the waivers log. Settle it before the commit-on-behalf step writes trailers.
  Criteria and the done graph receipt (「用图:」) in `docs/design/langgraph-start.md`.
- When truly unnecessary: add `Tests: n/a — <reason>` or `Docs-Sync: n/a — <reason>` (>= 6 chars) to the commit message; it is logged to `.git/gideon-gate-waivers.log`.

Repo-wide backstops: `tests/test_registry_coverage.py` requires every implemented capability, connector, remote script, scheduled job and dev tool to be mentioned by a test; `tests/test_doc_flag_parity.py` requires every command and flag written in docs to really exist.

## Mutation probe (do the tests have teeth?)

```bash
bin/gideon-dev mutate --file src/gideon/core/executor.py --find '        if not fresh:' --replace '        if False:' \
    --test tests/test_core.py::test_same_request_id_never_reruns_side_effect
```

Breaks the code in a temporary copy; the test must turn red (exit 0 = has teeth, 1 = no teeth, rewrite it, 2 = find not unique). Run it once after writing new tests for key defences (idempotency, read-back, placement, network seal).

`backlog prioritize <id> --text P0..P3`: change priority (`backlog.apply_op` verb=prioritize); the correct way for the main session to reorder; the server queue picks by priority.
