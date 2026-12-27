# dev-review: when old blockers count as covered by a re-review

> Details of graded allowance (`docs/design/dev-review.md`). Code `src/gideon/dev/review.py` (`covered` / `unseen_deletions` /
> `default_base` / `update_state`), tests `tests/test_review.py`.

## Why

The old rule only let a whole-branch re-review ("nothing staged, no --base, not truncated") supersede all blockers. Once the branch was pushed
to main, merge-base == HEAD, so the default review had "no code changes to review", while `--base <start>` only appended locally -> accumulated
blockers could never be cleared (one item got stuck with 64). Guessing the whole-range start (base equals the range start + reflog / state
guesses) was refuted round after round by adversarial review (partially pushed to main, rebase, `worktree add -B`, no reflog, files reverted to
old versions…), so ⛔ the start is no longer guessed.

## What is recorded

- Each blocker records the `base` of the review that produced it (staged review = HEAD at the start, also marked `staged`); deletions from old
  bases shown in the prompt are recorded in `also`. Old blockers without a base use the branch's reflog fork point; no reflog = can't be cleared
  (⛔ not substituted by an explicit --base -- a later base would clear for free). Dedupe keys include base / staged / also.

## When they clear (`covered`)

Only a re-review that is not staged, not truncated, during which HEAD didn't move, whose `unseen_deletions` read succeeded and whose code worktree
is clean clears blockers, and only those in the snapshot at its start. For each blocker's base and each `also` (call it xb):
1. This review's base is xb or an ancestor; for staged-review blockers HEAD must have moved past xb.
2. Every code file changed in xb..HEAD is in this review's code diff (files reverted to an earlier base's version are invisible -> not cleared by
   default; use `--base <that blocker's base>`); any binary code file disqualifies.
3. Every line added / changed in those files in xb..HEAD and still in HEAD falls within a base..HEAD hunk; mode changes must also be visible in base..HEAD.
**Exception**: when the run successfully reads `unseen_deletions` and attaches them to the prompt (`attached`), the file set of 2 and the line
positions / modes of 3 no longer need to fall within base..HEAD -- lines reverted to base after xb (replacements, whole-file reverts, deleted and
re-added identically) are invisible in base..HEAD but shown in the attachment; binaries still disqualify. Calling `update_state` without
`attached` keeps the strict 1-3.
If satisfied, the re-review is trusted (a still-present problem is reported again; same premise as "a whole-branch re-review supersedes
everything", narrowed by range). ⛔ Never judged by the files a blocker names (cross-file problems, wrong paths / line numbers would clear for free).

## Deletions: not judged, shown to the model (`unseen_deletions`)

Every hunk after each xb that deletes lines (pure deletions and changes), pure additions whose HEAD position isn't inside a base..HEAD hunk
(re-adding lines that existed in base), plus rename / delete / mode metadata, attached verbatim to the prompt. Files are first selected via
`--raw -z` where old or new path is a code path, and both sides must be code paths; one side not, or unparseable headers = fail closed (no
clearing this time). ⛔ No filtering by position / text (another deletion on the same seam would be missed). Oversized content is batched
together with the code diff (`review.split_batches`, see dev-review.md).

## No code diff in base..HEAD

All code hunks after each xb (additions and deletions) are reviewed once by the model; only when raw shows no code change at all after xb are
they cleared without a model call; changes that can't be presented (incl. binary code files) mean no clearing this time.

## Default start (`default_base`)

Candidates = the branch fork point (latest reflog Created from / Reset to), the merge-base when not yet merged, and each blocker's base (for bases
no longer in HEAD's history after rebase / amend, their merge-base with HEAD); take the common ancestor (`merge-base --octopus`). Undecidable (no
origin/main, no reflog, already merged) -> error asking for --base, ⛔ never "no code changes". ⛔ Don't hand-edit the state file.

## Batching over the limit (`review.split_batches`)

When the diff (including old-blocker attachments) exceeds `MAX_DIFF_CHARS`: files are packed into batches <= the limit; an oversized file is split
by hunk, an oversized hunk by line (continuation blocks carry the file header + hunk header + a continuation marker; only pure-add / pure-delete
hunks may be split -- mixed hunks are one replacement and splitting would hide context); attachments are packed by section with an explanatory
line. Each batch prompt states "batch i/n" and lists all batch files (`batch_manifest`), asking the model to check cross-batch interfaces.
Findings are merged into one complete review **only if every batch is valid** (any concerns = concerns); any batch failing / invalid = the
whole run failed (not saved, nothing cleared, no round counted). Only unsplittable content or more than `MAX_BATCHES` (6) batches is
truncated. The `_unreviewable` exemption is judged by `_whole_reviewable` (code diff + attachments can't be fully reviewed even in the default number of batches).

### Items beyond the batch cap: `review --all-batches`

When the whole diff exceeds 6 batches (large moves), the default still truncates (cost control); the truncation notice and
`run_note` (done / defer refusal text) give the way: add `--all-batches` to review everything, one model call per batch. The
other rules are unchanged (any batch failing voids the whole run; HEAD moving during the review clears and counts nothing).
An unsplittable single hunk (a large rewrite) becomes a batch of its own under this switch, up to `OVERSIZE_BYTES` (100000
bytes: the prompt must fit a single command-line argument of agy / claude); larger is still truncated, and the notice says so.
The file list attached per batch is capped at `MANIFEST_MAX` (bytes). Truncated review records are saved separately
(`*-truncated.json`) and do not overwrite a complete review. The exemption is still judged with the default batch count: it
only affects round counting, does not clear blockers, and `--all-batches` changes no default behaviour. Many batches take
long; run it in the background.

Debt is recorded per branch: for both unreviewed and low items, the single filing entry ⛔ never merges them into another
branch's debt item (`backlog-dedup.md`).
