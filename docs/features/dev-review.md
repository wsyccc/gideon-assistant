+++
id = "dev-review"
title = "dev-review: adversarial review + review debt"
summary = "Code changes get an adversarial review by a second agent (tier chosen by the runner), results persisted; at commit time code files not covered get a review-debt backlog item (non-blocking), listed in dispatch verification reports."
expert = "gideon-dev"
paths = ["src/gideon/dev/review.py"]
design = ["docs/design/dev-review.md", "docs/design/dev-review-coverage.md", "docs/design/dev-review-rounds.md"]
tests = ["tests/test_review.py"]
+++
- `bin/gideon-dev review [--base REF] [--all-batches]`: reviews the staging area (if anything is staged) or `REF..HEAD` (default REF = merge-base with
  origin/main) with one adversarial run via `gideon.agents.runner.run_agent`; the diff body is limited to code files with
  `git diff -- <code paths>` (⛔ never an unfiltered diff, so mixed non-code content isn't sent to external models). Results are saved to
  `.rules-gate/review/<digest of file+mode:sha>.json` (gitignored). Keys include mode (not just sha): a pure chmod changes no
  content but is a real change; files deleted / renamed out of code paths use their pre-delete mode:sha (deleting code should be reviewed too); oversized diffs
  are reviewed in batches (see design), truncated parts don't count as covered; malformed `findings` count as failure (not saved).
- `commitgate.check` only when the commit itself will pass (`v.ok`, after the other gates) additionally checks (`review.staged_debt`): staged
  code files (`commitgate.CODE_RE`, excluding tests) whose current mode:sha is not covered by any saved record -> ⛔ no block (whole step in
  `except Exception`); `review.record_debt` creates / extends a `kind=chore` item titled `审查欠账:<current branch>`
  (notes store `path@mode:sha`, not just the name, so content can be retrieved with `git cat-file` even after the branch is deleted; an open item with the same title is appended
  to, not duplicated; the branch name comes from `symbolic-ref`, an unborn HEAD doesn't crash).
- `dispatch.Dispatcher.verify` also checks whether this branch's review-debt item is still open and writes it into `Verdict.detail` (doesn't change the result);
  uses the injected `self.git`, ⛔ no direct subprocess.
- Code-file detection reuses `commitgate.CODE_RE`/`TEST_RE` (commitgate lazily imports `review`).
- The review prompt also asks whether newly added agent calls in the diff could be deterministic code -- a soft judgment;
  the real commit blocking is the two machine gates in the `agent-use-registry` card.
- Graded allowance: findings must carry severity; `review.gate_problem` with unfixed high/medium -> done / verify refused; details in the design.
  Coverage criteria for clearing blockers: see the design.
- Strong-model review: order from `engine_prefs.toml [dev_review]`, standing codex->claude->agy, skipping Qwen; records include `model` / `fallbacks`.
