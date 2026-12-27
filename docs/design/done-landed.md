# Push trio, continued: backlog done verifies commits are in main

> Front page `docs/design/push-gate.md` ①; criteria in `src/gideon/dev/donelanded.py`, tests `tests/test_donelanded.py`.

- **Problem**: an item was marked done before the code was pushed (serial pre-push kept failing + behind main), its evidence
  held pre-rebase commit ids not on main; `dispatch.next_item` judges dependencies by `status == done`, so dependants were
  dispatched before the code reached main. ① only covered dispatch wrap-up. Rule: "done only after it is really written and
  committed".
- **Criterion** (`backlog done` calls `donelanded.check` after the dev-review done_gate / receipts): fetch once (failure =
  can't judge = refuse); each commit id in evidence (7–40 hex, not preceded by `-` `@` `/` `.` — backlog ids, uuids, paths,
  `<repo>@<sha>`; all-letter English words don't count; all-digit only if locally known as a commit) goes through
  `check_landed(fetch=False)`; **the current worktree HEAD** must also be on origin/main, with no uncommitted changes to
  tracked files (with a new worktree HEAD = origin/main, checking HEAD alone wouldn't catch "changed, not committed, done").
  **The worktree check (HEAD / dirty) only runs in the item's own linked worktree and not for ops**
  (`--absolute-git-dir` ≠ `--git-common-dir`; can't tell = refuse): the main checkout is shared, others' unpushed commits /
  WIP shouldn't block the main session / Alex / ops closing items, and dispatch verification also skips the git tree for ops;
  in the main checkout the evidence ids are what's checked. Nothing to check (no id + no worktree check) = no fetch; fetch has
  a 90 s timeout and `GIT_TERMINAL_PROMPT=0`.
- **Ids changed by rebase**: a not-landed commit is matched uniquely in `merge-base..origin/main` (≤3000) by "title + author
  time + author email + per-file added/deleted line counts" (Alex's identity is shared by all sessions, title and time alone
  could be claimed by a same-titled commit; amend keeps the author time, so an unpushed version with more changes would be
  taken for the pushed old one — hence line counts), else by `patch-id --stable`; a match counts as landed, the id in
  evidence is replaced with the one on main and "变基换号(旧→origin/main 上的):" (rebased ids: old → on origin/main) is
  appended (⛔ that note doesn't contain "提交" (commit), so resubmitting after reopen doesn't require the old ids). The phrase
  "无代码提交" (no code commit) alone isn't commit context.
- **Items without code**: no id in evidence → must say "无代码提交" to pass (HEAD still checked); dispatch verification
  `tree_problems` still checks the worktree for unpushed commits for such items (saying it doesn't skip). ops prompts require
  "无代码提交" in evidence.
- A locally unknown id containing letters, in a clause (split on ; ; newline) saying "提交 / commit" = can't judge → refused
  (unknown strings elsewhere aren't treated as ids; locally known commits are checked wherever they are); the message says
  "fix the typo / write `<repo>@<sha>` for another repo". Refusals start with "done 拒收" (done refused), selfheal files them
  as the "done gate" flow gate and resumes dispatch automatically without reporting to Alex.
- ⛔ Not inside `backlog.apply_op`: outbox resubmit / offline overlay go through it, and fetching again on resubmit would
  bounce verified dones.
- The dispatch prompt order is "commit and push → `landed HEAD` rc 0 → backlog done → relay done" (done used to precede push).

## Verification

- Replay a month of real done evidence against the real repo: rebased ids must map back to ids on main, and refusals must
  only be "neither an id nor 无代码提交" (required by the new rule, not false blocks).
- Treating every locally unknown hex string as undecidable over-blocks (file hashes, another repo's ids, review run ids,
  mail ids) → only ones in a "提交 / commit" clause must be commits.
