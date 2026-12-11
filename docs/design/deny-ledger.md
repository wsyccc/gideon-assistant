# Gate deny ledger

## Why

A typical bad reaction of a blocked agent is "try another phrasing": each block yields a new workaround until one slips through, or it spins on the same gate and burns quota.
One block is normal (the gate is working); the same session hitting the same gate repeatedly means either the agent misread the right path, or the gate misfired / the right path is unclear — both should stop,
and the latter should become a backlog item to fix the gate. This judgment is code, not prompt text.

## What it does

- **Logging**: `hooks.main` is the single entry for every hook event from all three CLIs (Claude / Codex / Qwen). It captures `_main`'s output;
  if the result is a block (exit 2, or Stop's `{"decision":"block"}`) it calls `denyledger.on_deny`, appending one line to
  `.rules-gate/deny-ledger/<session>.jsonl`: `at / session / event / gate / target / message (first line)`.
  Any new gate going through this entry is logged automatically.
- **Gate identification**: by fixed fragments of the block message (`denyledger.GATES`: coordination gate, rule-write gate, rule / card format, shell-discipline gate,
  git stash, hard rules, two background-work gates, the ego TaskSpace close gate `ego-stop` (fragment = `egogate.GATE_TAG`), config validation); unknown -> `other`. `tests/test_denyledger.py` pins each gate's **real message** so every gate stays recognizable.
- **Target**: file path (relative inside the repo) / command (one line, truncated to 160 chars) / Agent description / "end turn".
- **Escalation** (counted per session per gate; thresholds `STOP_AT` / `FILE_AT` in code):
  - From the 3rd block: append to the message "stop, don't retry with another phrasing; reread the message and card for the right path; if it can't work or looks like a false block -> dispatch session runs
    `backlog block` + `relay block`, interactive session tells the owner". For Stop events this goes into `reason`.
  - 5th block: auto `backlog add` (kind=bug, P2, gideon-dev, not auto-dispatched) a "gate gap" item, notes carry session, gate, last 5 blocked targets;
    one per (session, gate) (a `filed` line in the ledger). If filing fails -> message asks to file manually; retried on the next block.
- **Never changes whether something is blocked**: ledger I/O and filing errors fail open; the original block stands; errors go to `.rules-gate/errors.log`.
- Unrecognized session id (empty / illegal chars) -> logged to `_nosession.jsonl`, no escalation (otherwise different sessions would be counted together).

## Scope

Agent tool hooks only (`bin/gideon-dev hook <event>`). git hooks (commit-msg commit gate, pre-push) run outside sessions and have no session id, so they are not logged.

## Tests

`tests/test_denyledger.py`: real-message recognition for each gate, no escalation on blocks 1–2, stop on block 3, one item filed on block 5, separate counts per gate / session,
filing failure doesn't change the block, Stop reason appended, end-to-end through the real entry `hooks.main` (Claude / Codex / Qwen). conftest stops tests from writing the real ledger.
