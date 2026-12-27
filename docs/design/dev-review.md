# dev-review: adversarial review of code changes by a second agent

> Mirrors the dev harness's require-dev-review gate. The original once blocked commits and now only records review debt; Gideon copies the
> current form, not the blocking generation -- automated review isn't stable enough yet, and blocking would frequently hurt unattended dispatch
> sessions; recording debt already ensures it stays visible instead of quietly disappearing behind "tests are green anyway".

## Why

Gideon's code is written almost entirely by unattended `gideon-dev` sessions started by dispatch (`docs/design/dispatch.md`), with no human
walking through a PR. Green unit tests only prove "does what the assertions check", not "a good implementation without missed edge cases" --
exactly what human code review adds. With no human available, a second model call (via `gideon.agents.runner`, separate from the call that
wrote the code) takes a look.

## Two entry points, separate responsibilities

1. **`bin/gideon-dev review [--base REF] [--all-batches]`** (`src/gideon/dev/review.py::run`) -- actually runs an adversarial review: online, calls a model,
   slow (seconds to tens of seconds), **triggered explicitly by developers / dispatch sessions**, not hooked into git (hooks must be fast and offline).
   - What: `git diff --cached` if something is staged; otherwise everything from `--base` (default `git merge-base origin/main HEAD`) to `HEAD` --
     a dispatch item is usually a branch off origin/main, so the default covers "what this item changed".
   - How: `gideon.agents.runner.run_agent` (docs/design/agents.md); the review chain is `[dev_review].chain` in `config/engine_prefs.toml` =
     **codex -> claude -> agy, permanently** (`enginepref.review_chain()`: it does not follow the Claude-priority window and does not change after it;
     it covers code review only, other chains such as `REVIEW_CHAIN` are unchanged). codex counts as failed only after all three pool accounts were
     tried, then claude, then agy (tools=read allows only in-repo read_file, plan mode, model `agy.review`). Tiers that failed earlier and why are
     written to the output (`↪ …`), `Verdict.fallbacks` and the review record; a local codex that won't start: `codex-binary-guard.md`. The point is
     a second pair of eyes.
   - The prompt (`review.PROMPT`) asks only for correctness issues (logic errors, edge cases, resource leaks, concurrency / idempotency, security),
     not style; `tools="read"` lets it read `cwd=root` for context, ⛔ nothing outside cwd (cwd can't be in `/tmp`, see
     `knowledge/gideon-dev/codex-permission-profile-read-cwd.md`). **The diff body is limited to paths covered by `blobs` via
     `git diff -- <code paths>`**, ⛔ never an unfiltered diff -- non-code files staged alongside (credentials, `.env`…) are never sent to external
     Codex / Claude (`safety.secrets-stay-on-host`).
   - Diffs over `MAX_DIFF_CHARS` (60000) are reviewed completely in batches by file (see "batching" in dev-review-coverage.md); only unsplittable
     content or too many batches is truncated (add `--all-batches` to review a large item completely), and **truncated runs don't count as coverage** (`save_record(..., truncated=True)`, skipped by `reviewed_shas`).
   - Pure deletions / renames out of code paths count as "deleting code" and record the **pre-delete** `mode:sha` (the deleted content is visible
     in the diff and worth reviewing); the `mode:` prefix makes a pure `chmod +x` (same blob sha) a real change.
   - Results are saved to `.rules-gate/review/<digest>.json` (gitignored, same mechanism as `claims.py`). Digest = first 16 hex chars of sha256 over
     the sorted `{path: mode:sha}` covered -- unchanged content and modes map to the same file (overwritten); ⛔ not keyed by commit sha (which always changes).
   - All tiers failing / `findings` not a "list of dicts" -> nothing saved, no coverage (same as never reviewed; ⛔ model output drift must not
     silently become "reviewed, no problems" and erase real debt); the CLI prints `⛔` and returns rc 1; any completed run is rc 0 --
     **the command itself blocks nothing**. A `verdict` outside `pass`/`concerns` doesn't crash and is recorded in detail.

2. **Recording debt at commit time** (`commitgate.check` -> `review.staged_debt` / `review.record_debt`) on every `git commit`:
   - **Only when the commit itself will pass** (after `if not v.ok: return 1`) -- a commit rejected by another gate never landed and shouldn't create
     debt for changes never committed; the whole step is wrapped in `except Exception`, surprises only print a warning.
   - Reuses `commitgate.CODE_RE`/`TEST_RE` to compute `mode:sha` of staged code files and compares with `review.reviewed_shas` (truncated records
     don't count). Debt -> `review.record_debt`: takes the current branch (`git symbolic-ref --short HEAD` -- ⛔ not `rev-parse --abbrev-ref HEAD`,
     which fails with rc 128 on an unborn HEAD); title fixed as `审查欠账:<branch>` (review debt); an `ACTIVE` item with the same title gets a note appended,
     otherwise a new one is created (⛔ no duplicates).
   - **Notes store `path@mode:sha`, not just names**: dispatch deletes the item's branch after verification, so when the debt is handled the branch
     may be gone; with the blob sha, `git cat-file -p <sha>` recovers the exact content as long as it's reachable from history (e.g. merged into
     main). Shas are full 40-char `--no-abbrev` (`--raw`'s default abbreviations may become ambiguous as the repo grows); **the file list is never
     truncated** -- dropped entries would be unrecoverable once the branch is deleted.

## Visibility in dispatch reports

After `dispatch.Dispatcher.verify` judges `VERIFIED` it calls `_review_debt_suffix`: using the **injected `self.git`** (not direct `subprocess` --
isolated worktrees in tests use `FakeGit`) it gets the branch name, checks for an open review-debt item with that title and appends it to
`Verdict.detail` (so `Outcome.line()` shows it); the query is wrapped in `except Exception` so nothing can break an already `VERIFIED` result.
⛔ It only reads existing local items and never triggers a real review during verification. **It is not a threshold**: `result` stays `VERIFIED`
and the item is cleaned up as usual.

## Known boundaries (deliberate, not bugs)

- `record_debt` dedupes by "open item with exactly this title"; a hand-edited title creates a new item -- deliberately, titles aren't mutable query keys.
- **Coverage is per file content, not per "set reviewed together"**: if A and B were reviewed together and A then changed and was reviewed alone,
  both count as reviewed, yet the new combination (e.g. A's changed signature vs. B's call) was never seen together. Content addressing means
  "unchanged content needs no re-review" at the cost of the whole-commit view; cross-file incompatibilities are covered by unit / integration
  tests, this gate is just another net.
- `review()` reviews one contiguous diff; no incremental "just the lines added after commit X".

## Graded allowance

Debt is only appropriate for low severity. Findings must carry severity (missing / invalid = format failure). `.rules-gate/review/state-<branch>.json`
stores unfixed high/medium; `review.gate_problem` is the shared check for `backlog done` and `dispatch.verify`.
- When blockers count as covered by a re-review and how the default start is chosen: `docs/design/dev-review-coverage.md`.
- Low severity is recorded as debt; all tiers unavailable: no block, marked unreviewed + debt + a dev.session push. Remaining gap: blockers can't be cleared after a file is reverted entirely.
- Allowance after round 3 via follow-up items, and reconstructing rounds for pre-upgrade state: `docs/design/dev-review-rounds.md`.
