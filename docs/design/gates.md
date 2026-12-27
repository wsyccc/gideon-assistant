# Gate slimming and the gate table

## Why

Gates had piled up: 6 trigger points and dozens of checks, the AGENTS.md gate table listed only some, and editing one file in
`rules/` meant reading a must-read pack far over budget (open backlog items attached to feature cards). Gates are independent
checkpoints, not a flow, so no framework change (LangGraph does not fit); the work is **registration + merging duplicates +
slimming the must-read pack**. ⛔ No lowering of red lines: `--no-verify`, secrets staying on their host (credential gate),
write readback (executor) and sealed test network stay; `tests/test_gates.py::test_red_lines_stay_registered` locks them.

## One table

- Source of truth `config/gates.toml`: one row per gate (name / trigger / what it blocks / how to pass / card / block-message
  fragments / ledger gate id / checks); code `src/gideon/dev/gates.py`, card `docs/features/gate-registry.md`.
- `bin/gideon-dev gen` produces the AGENTS.md gate table (short, under the entry-layer reading budget) and
  `docs/generated/gates.md` (how to pass + every check).
- **An unregistered new gate turns red** (`gates.reconcile`): hook events `hookrecovery.EVENTS` ↔ `[events]`; `githooks/` ↔
  `[githooks]`; gate ids in the deny ledger `denyledger.GATES` ↔ each gate's `ledger`; strings in `src/gideon/dev` (not
  docstrings) starting with "(⛔ )(Gideon )X闸:" (X gate:) ↔ each gate's `heads`; registered heads / check functions / cards /
  files that do not exist are red too.
- `bin/gideon-dev gate list` prints per-gate check counts, pending merges and code lines, and reconciles.

## Numbers before and after

| | before | after this change | after all follow-ups |
| --- | --- | --- | --- |
| AGENTS.md gate table | 12 rows (hand-written, out of sync) | 17 gates (generated, all registered) | 15 gates (ego / pool estimate moved out) |
| checks | 46 | 45 (commit-gate card receipt downgraded to a hint) | 33 (12 merged / removed) |
| must-read pack for one `rules/` file | 48 files, 57452 bytes | 18 files, 21920 bytes | — |

A "check" is one check in `config/gates.toml`, counted over the registered modules + shared entry points (`gate list`
recomputes). Each follow-up merge item edits gates.toml, runs gen and replay, and updates this table.

## Done in this change

1. Gate table + generation + reconciliation (above).
2. The must-read pack contains only rules and feature cards: `rules.required_for` no longer merges open backlog items attached to
   cards; `rules.open_backlog_hint` adds one line at the end of `context` ("card: N items (first ids)"), not counted in receipts,
   never blocking (`backlog-db.md`).
3. Read receipts are checked only before writing: the commit gate's card-receipt check is a hint (`commitgate.check` prints 💡).
4. Two false blocks fixed: a must-read doc just written by the write tool (AGENTS.md / REVIEW_GUIDE.md / rules/ / feature cards)
   counts as read; a Read starting at line 1 (offset 0/1) without limit counts as a full read.
5. Deny-ledger commands over 160 chars are also stored as `full` (≤2000) for replay.

## Replay (`bin/gideon-dev gate replay`)

Feeds ledger denials back into the current checks, judged as a fresh session (new session id: no read receipts, not a dev
session). Replayable: rules write gate / write ownership / expert call / shell; background work / ego / non-dev machine /
config validation depend on session or machine state = n/a. Old records with truncated commands are judged on the prefix:
still denied = still, undecidable = n/a (⛔ not counted as allowed); git subcommand write targets of domain sessions depend on
branch / staging at the time = n/a. Write targets resolve against the recorded `cwd` (old records: repo root; other worktree
paths are mapped to this repo); with a recorded `cmd` nothing is guessed, unrecognised targets use the hook's rule
(`hooks._unknown_in_repo`); Codex patch files come from patch headers; "Session role records" blocks are attributed by message to
the write ownership gate (the ledger records domain-coord).

Most non-replayable records are truncated prefixes; new records carry `full`, so this class shrinks.

## False blocks

The ledger does not mark false blocks; they must be read one by one. Typical friction: a Read with offset=1, expired receipts
for self-written AGENTS.md / cards (fixed for the write tool; shell / gen rewrites are a follow-up), gate directory paths inside
heredoc text taken as writes to the gate directory.

## Future

- As merges finish, check counts drop per the last column; the two `MOVE_OUT` gates lose their rows once moved.
- New gate: register first, then write the check; if it fits no gate, open a new row, ⛔ never hide it in another gate's checks.
