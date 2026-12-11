# dev-review: re-review rounds and allowance after round 3

> Split out of "graded allowance" in `dev-review.md` (page limit). Logic in `src/gideon/dev/review.py` (`_rounds` /
> `legacy_rounds` / `_split` / `defer_blockers` / `done_gate`).

## After round 3, remaining blockers move to a follow-up item

state records `rounds` (+1 only when the model gives a valid verdict and it was a **complete re-review**, see below). After `DEFER_MIN_ROUNDS`
rounds, remaining blockers are first recorded with `backlog add` as a follow-up item, then linked with
`bin/gideon-dev backlog defer <follow-up id> [--blocker n|all]` (without --blocker it lists numbers) -- the command checks the round count and
that the follow-up exists and is open, and writes a note on it; ⛔ never hand-edit state. `gate_problem` allows only "linked + enough rounds +
follow-up still open/doing/blocked"; a follow-up that is done / dropped / unreadable -> blocked again; unlinked -> blocked; a re-review reporting
the same file+summary+severity keeps the link. `backlog done` goes through `done_gate`: with allowances, progress.md must mention every follow-up
id, and "allowed after round N … -> id" is appended to the evidence automatically.

## What counts as a round, when it resets

- Only complete re-reviews count: the diff wasn't truncated (batched review where every batch succeeded counts as untruncated), HEAD didn't move
  during review, deletions after old blockers were readable, and every high/medium that was open at the start and not deferred was either cleared
  by this review or reported again (same file+summary+severity = the model saw it; staged reviews don't clear old blockers, only re-report them).
  Three incomplete reviews ⛔ don't add up to 3 rounds.
- Exception (`review._unreviewable`): a `--base` re-review (not staged) whose start is later than an old blocker (can't reach it) but not later than
  the start of this work segment (`segment_start`: the latest reflog Created from / Reset to / rebase onto / fast-forward of upstream -- the merged
  sha must be on origin/main with a valid older start that is an ancestor of the pre-ff tip; branch commits before the ff (incl. rebased ones)
  must already be on origin/main; otherwise undecidable = no exemption; dispatch branches sync with `merge --ff-only` at start; computed
  iteratively oldest to newest), which prevents farming rounds by reviewing only the last tiny change, **and** where the tightest start that
  would cover it (the common ancestor of its base / also; ⛔ HEAD not merged in) and its nearest `ANCESTOR_PROBE` (30) ancestors all produce a code
  diff to HEAD that can't be reviewed fully (over `MAX_DIFF_CHARS` and not splittable / more than `MAX_BATCHES` batches, `_whole_reviewable`,
  including the mandatory old-blocker attachments) -- i.e. any review would be truncated and requiring coverage would deadlock the count (typical:
  a rebase after the blocker mixed in other commits already on main) -> that blocker doesn't block counting; others must still be cleared /
  re-reported. It is ⛔ not cleared and is deferred as usual after 3 rounds. Reachable-but-not-cleared, fully reviewable and staged reviews get no
  exemption; unreadable git gets none. Truncated reviews hint at `--base <a later start>`.
- Reset: after any state write (re-review or `backlog defer`) with no **undeferred** blockers left (all cleared, or the rest linked to follow-ups)
  = the segment is closed and `rounds` resets to 0. Long-lived branches can't use old rounds to defer a new change's first-round blockers.
- `backlog defer` stores `deferred_round` on the blocker; allowance uses `max(current rounds, deferred_round)`, so deferred blockers stay allowed
  after a reset. Pre-upgrade deferrals without `deferred_round` get it filled in at reset time; "allowed after round N" in evidence uses it.
  When the linked item is done / dropped, blockers with enough `deferred_round` may be re-linked to a new follow-up via `backlog defer` (no
  need to sit through 3 more rounds).

## Complete re-review count: closing after round 3 with follow-ups

state also records `runs` (whole-segment re-review count); defer / done / allowance use `max(rounds, runs)`; criteria (whole segment,
intersecting upstream changes, back-filling old links, `run_note`) in `dev-review-runs.md` (page limit).

## Rounds for pre-upgrade state

State written before `rounds` existed has no key: ⛔ not treated as 0, ⛔ no hand edits -- `review.legacy_rounds` reconstructs it from records in
`.rules-gate/review/`: valid = top-level object, not truncated, verdict starting with pass / concerns, findings an array, ts not later than the
state ts, and **every** `path -> mode:sha` in files matches the content of some commit in this branch (reflog fork point, else the default start)
..HEAD (`--first-parent --cc`: only this branch's commits, merges only for conflict resolutions) or the current index (⛔ matching only paths / a
single match isn't enough: records from other branches reviewing the same path don't count); count the records. `review` writes the
reconstructed value into state before reviewing (this run's record may share a digest with an old one and overwrite it with a newer ts). Re-reviewing
the same diff saves only one record (named by content digest) -> undercount, never overcount; undecidable branch range = 0. An existing key wins;
the next state write merges the reconstructed value into `rounds`.

## Locked read-modify-write of state

`update_state` (re-review) / `defer_blockers` (`backlog defer`) / `_mark_unreviewed` (all three tiers failed) / the pre-review upgrade in `run`
all do "read -> modify -> write" inside `review.state_lock`: `fcntl.flock` on `.state-<branch>.json.lock` next to the state (state is replaced by
rename each time, so locking state itself is useless). ⛔ No more overwriting others' fresh blockers with an old snapshot (interleaved defer and
re-review used to lose new blockers, revive cleared ones or drop new links). Same-thread re-entry doesn't lock again. The CLI's two defer steps
(validate -> write note -> real write) lock separately; changes in between are rejected by `expect` comparison. Reads (`gate_problem` /
`list_blockers`) don't lock: state is atomically replaced, so reads always see a complete version.
