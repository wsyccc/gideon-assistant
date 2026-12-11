# dev-review complete re-review count (runs)

> Split out of `dev-review-rounds.md` (8KB page limit); the strict round count `rounds` is described there. Code `review.whole_segment_problem` / `segment_base` / `_eff_rounds` / `_settle`; tests in `tests/test_review.py`.

Motivation: a branch ran 5 untruncated whole-segment re-reviews but the machine counted only 2 rounds (after a rebase old blockers' bases were
unreachable, and rewording by the model wasn't recognized as a re-report), so `backlog defer` kept refusing, the done gate never allowed it,
and the session had to block on the owner. Per the dev discipline "after round 3, file leftovers as follow-ups", it should have been able to close.

- state also records `runs` (complete re-reviews): not staged, not truncated, HEAD unchanged during review, deletions after old blockers readable,
  **and** the whole segment was reviewed (`whole_segment_problem`) -> +1. Segment start `segment_base` = `segment_start`, else `branch_start` / the
  merge-base with origin/main. Start = segment start: counts; later than it: doesn't; earlier (a rebase pulled the default start back via old
  blockers): counts only if "code files changed elsewhere between start and segment start" and "code files changed in this segment" don't
  intersect (only within the reviewed scope; files like progress.md often change on both sides) -- when they intersect the segment may have
  reverted that change, which `start..HEAD` wouldn't show. ⛔ Recognizing / clearing old blockers is not required (that's `rounds`; the clearing
  criteria are unchanged). Reasons for not counting go into `run_note` (staged / truncated / HEAD moved / start later than segment start /
  intersects upstream changes / segment start undecidable / all tiers failed); when `--base <segment start>` would fix it (wrong start, or
  truncation with a different start) the segment-start hash is printed. `--base` is resolved to a hash before reviewing (moved refs during review
  are judged by the reviewed range); review's git calls always use `core.quotepath=off` (quoted / escaped non-ASCII paths would drop whole files).
- `backlog defer` / `gate_problem` / `done_gate` use `max(rounds, runs)` (`_eff_rounds`); `deferred_round` records it too -- including back-filling
  old links without a round count when the segment closes (`_settle(..., stamp=max(rounds, runs))`; ⛔ back-filling with strict rounds would make
  links allowed by count block done again once runs resets).
  Old blockers not recognized are not cleared and still need one `backlog add` + `backlog defer` each -- nothing is lost, at worst a follow-up
  for something already fixed.
- Reset like `rounds`: no undeferred blockers (cleared by review or deferred) -> `runs` = 0; kept when all tiers failed and the run was marked
  unreviewed. No `runs` key = 0 (not reconstructed).
- Defer refusal / done rejection messages say "last run not counted: <reason>" + the correct path (commit fixes -> no --base or
  `--base <segment start hash>`, don't review the index, don't commit while review runs -> after 3 rounds `backlog add` each leftover -> defer).
  The dispatcher treats these as process gates and re-dispatches automatically, see the PROCESS row in `dispatch-selfheal.md`.
