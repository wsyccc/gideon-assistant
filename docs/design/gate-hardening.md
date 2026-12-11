# Gate self-hardening

Design decision: borrow the hard-rule mechanism of another codebase's `tools/rules/` (read-only reference, no imports, no changes there). It is
not about "is the code right" but "do the gates guarding the code quietly loosen over time" -- a rule deleted, an `enforcement = "machine"`
quietly changed to `judgment`, a deliberate-violation fixture deleted unnoticed, a test meant to block that is actually always skipped -- none of
these turn current tests red; only dedicated checks see them.

## Four legs

| Check | Logic | Reference counterpart | Wired in |
| --- | --- | --- | --- |
| (1) Exemption ratchet | `src/gideon/dev/exemptions.py` | `shrink.mjs` + `exemptions.mjs` | `gatecheck.check` (before taking the lock) |
| (2) Rule-strength ratchet | `src/gideon/dev/rulestrength.py` | `rulestrength.mjs` | `gatecheck.check` (before taking the lock) |
| (3) Deliberate-violation fixture list ratchet | `src/gideon/dev/fixtures.py` | `fixtures.mjs` (known-violation + `missing.tsv` + `check_hash`) | `gatecheck.check` (before taking the lock) |
| (4) enforced_by must run | `src/gideon/dev/enforcedrun.py` | `ci/enforced-checks.mjs` (verify-ran) | `pushgate.prepush` (after the full suite is green) |

Legs 1-3 only read git history (`git show` / `git grep` / `git log`, wrapped in `src/gideon/dev/ratchet.py`) and don't wait for the full suite --
as cheap as `envreg.py` -- so they run together in `gatecheck.py`, right after the env registry gate and before taking the lock. Leg 4 needs real
`--junitxml` results, only available after the full suite, so it runs in `pushgate.prepush` after the suite is green.

## Why four checks, not one

Rules can soften at three layers that one check can't all see:
- **Metadata**: the rule file itself changes (deleted / downgraded / fewer `enforced_by`) -> leg 2.
- **Evidence**: "this rule has an example that really goes red" may never have existed, or was deleted -> leg 3.
- **Execution**: even written evidence (tests) may not actually run due to renames / conditional skips -> leg 4.

Leg 1 stands apart because it governs not rules but the **exemptions** from them (inline `noqa`, skip markers in tests, lists such as
`docs/features/uncovered.txt`) -- exemptions weaken every other rule, and without a watch they quietly widen the holes regardless of how strict each rule is.

## Trailer convention

Both ratchets (1, 2) use a `Key: <reason>` (>= 6 chars) commit trailer as the approval record -- a different shape from `commitgate.py`'s
`Tests: n/a — reason` (that skips a check; this says "loosening deliberately, reviewed"), so each has its own simple regex (`ratchet.trailer`).
The trailer stays in the pushed git history; no separate local ledger.

- `Exemption: <reason>` -- approves a new exemption (1).
- `Rule-Downgrade: <reason>` -- approves a rule downgrade (2).

The missing-fixture list (3) has no escape hatch: a new rule either lands with a fixture or isn't `enforcement = "machine"` yet.

## Snapshot at introduction

The commit introducing the four legs first registered the 14 existing `enforcement = "machine"` rules that still lacked a deliberate-violation
fixture in `docs/features/rule-fixtures-missing.txt` (with `check_hash`, which expires when their `enforced_by` code / tests change, forcing
re-verification). The four legs themselves (`gate.*`) shipped with real `@pytest.mark.rule_fixture` fixtures from day one. Adding a fixture for an
old rule deletes its line -- the list only shrinks.

## Manual check

`bin/gideon-dev gate check` exposes legs 1-3 as one command, so results are visible after changing rules / adding fixtures without an actual `git push`.

## Build-vs-buy evaluation gate

A related commit gate (not a pre-push ratchet): new `docs/design/*.md` / new service ids in `config/services.toml` / new connector files need a
build-vs-buy section and the four expert-principles sections in the design; old docs are not retrofitted (only additions in this commit).
Escape hatch `Design-Eval: n/a — reason`. Logic in `src/gideon/dev/designeval.py`.
