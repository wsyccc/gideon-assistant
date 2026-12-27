# Dispatch, continued: kind=ops goes to the domain expert, no worktree

> Main page `docs/design/dispatch.md`; source of truth `src/gideon/dev/dispatch.py`.

## Why

Design decision: the owner talks to a session, but the actual work should be done by Gideon's domain experts. Investigation / operations items (e.g.
"why is this calendar series one hour late") should not involve code, so there is no point in a gideon-dev session spawning a sub-agent to consult the expert and then relaying
the conclusion back into the backlog. Every item already records its `expert` (the responsible domain expert); kind=ops simply makes the dispatcher send it
straight to that expert, cutting out the middleman.

## Who does the work

`agent_for(it)` (the single criterion, `src/gideon/dev/dispatch.py`): `it.kind == "ops"` -> `it.expert`
(`backlog.validate` already forces a registered expert, so dispatch does not recheck); other kinds dispatch by code ownership (domain experts write their own domain's code, criterion `devmode.agent_for_item`, see `expert-dev.md`; only ops sessions lack `GIDEON_DEV_SESSION`, so writes to code dirs are still blocked by the coordination gate).
The chosen agent goes into `Outcome.agent` and `history.jsonl`; `Outcome.line()` shows it when it is not the default `gideon-dev`
(a suffix like `[gideon-ha]`), so you can see at a glance who did it.

**An ops item's expert must be a `mode=specialist` domain expert** (`backlog.validate`; found by adversarial review): (1) `Item.expert` defaults to
`gideon-dev`; if the creator forgot to set the real domain expert, `kind=ops` would make `agent_for` start a `gideon-dev` session — which `hooks.coord_gate`
does not govern (`is_dev_session` treats it as a dev session), and because `kind=ops` builds no worktree and `verify(ops=True)` skips the git tree, that would be
an unverified code-writing session in the shared main checkout outside the coordination gate; (2) blocking only `gideon-dev` still missed `gideon` (the daily assistant, `mode=daily`),
which the domain coordination gate allows to use write capabilities of *any* domain (`domaingate.DAILY_AGENT`). The check is therefore
`config.Expert.mode == "specialist"`, rejecting both `daily` and `development` agents. `backlog.add` / `recast` reject the combination.

**Refuse an ops item that still has a worktree from another kind** (same review): an item originally `kind=feature`/`bug` (which built
`worktrees/<id>`, possibly with unpushed changes) and then `recast` to `ops` would have its half-done work silently ignored, since the ops path never touches worktrees,
and would verify as ops. `dispatch_one` checks whether `worktree_dir(id)` exists before taking the ops branch;
if so -> `refused`, pointing to `bin/gideon-dev dispatch clean <id>` to confirm nothing is half-done.

## No worktree

ops has no code to write, so no worktree: the session starts directly in the main checkout (`Dispatcher.root`), with tool permissions from the expert's
`.claude/agents/<expert>.md` frontmatter (usually only Bash / Read / Grep / Glob, no Edit / Write).
If code really must change (`src/services/tests/bin/githooks`), the coordination gate (`hooks.coord_gate`) blocks direct edits;
the prompt (`OPS_PROMPT` step 3) tells it to run `bin/gideon-dev backlog add --kind feature --expert gideon-dev
--auto` to hand a new item to gideon-dev, and cite the new id in the ops item's evidence. The domain coordination gate
(`domaingate.py`) already lets an expert session run its own domain's write capabilities (`cap.expert == expert` or
`DAILY_AGENT`), so ops sessions are not blocked from their own domain and dispatch needs no extra allowance.

## Simplified verification

`verify(..., ops=True)` skips the whole git-tree check (no worktree, nothing to land: no fetch / dirty / landed),
and skips "review debt" (`_review_debt_suffix` — that targets dispatch branches; ops has none). It only checks the item is
`done` (with a valid live-test section, `backlog.live_test_problem`) or `blocked`. `_drive` wrap-up is simplified too:
`VERIFIED` does not run `cleanup()` (no worktree/branch to delete); failures don't append "worktree kept: ..." to detail.

Repair rounds after a failed verification also resume the original session with `--agent <expert>`, but with prompts and fix hints that never mention worktrees / git push
(`OPS_CONTINUE_PROMPT` / `OPS_REPAIR_PROMPT` / `OPS_FIX_HINT`, counterparts of `CONTINUE_PROMPT` /
`REPAIR_PROMPT` / `FIX_HINT`) — ops can only fail with "not done" or "missing live test" (the tree list is always empty); there is no
`DIRTY` / `NOT_PUSHED` / `GIT_ERROR`, so `OPS_FIX_HINT` covers just those two.

## Live test

A calendar item ("a school pickup series is one hour late") was `recast` to `kind=ops, expert=gideon-calendar` and actually dispatched on the server
(calling `Dispatcher.dispatch_one` directly to bypass the dispatcher holding the lock, with an isolated state dir,
see `knowledge/gideon-dev/dispatch-realtest-state-isolation-env-not-monkeypatch.md`). In its first round (~9.5 min) the real
`claude -p --agent gideon-calendar` session read the series data from iCloud CalDAV and HA's tzdata and found the root cause (the iCloud series RRULE had baked in an old
North American DST rule; HA's tzdata was correct); it found the fix needed an unimplemented write capability `calendar.update_series`, filed a new
item (kind=feature, expert=gideon-dev) per prompt step 3, then `backlog block` (reason: root cause, fix,
and three risks for the owner to decide) + `relay block`. No worktree was built and no repo code was touched.

## Known limits

- An ops session's tool permissions are exactly those in the expert's `.claude/agents/<expert>.md`, not configured by dispatch; if the expert
  definition changes (e.g. narrower tools), the ops capability boundary changes with it — not a bug.
- If an ops item both investigates and heavily edits in-repo docs (e.g. `knowledge/`, `progress.md`), the write gate does not block those dirs (it only blocks
  `hooks.CODE_DIRS`), but dispatch does not check whether such changes were committed and pushed (`verify(ops=True)` skips the git tree).
  The design assumes ops items neither write code nor edit repo docs, only investigate / call capabilities; for a mixed case, per
  `OPS_PROMPT`, file a new `kind=feature` item (with a worktree and verification).

## Records in the dispatch prompt

The prompt includes the last 5 records plus every requirement merged in by a duplicate match; an item that was already being worked on must account for each of them at `done` (`backlog-dedup.md`).
