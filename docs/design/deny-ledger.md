# Gate deny ledger

## Why

A typical bad reaction of a blocked agent is "try another phrasing": each block yields a new workaround until one slips through, or it spins on the same gate and burns quota.
One block is normal (the gate is working); the same session hitting the same gate repeatedly means either the agent misread the right path, or the gate misfired / the right path is unclear — both should stop,
and the latter should become a backlog item to fix the gate. This judgment is code, not prompt text.

## What it does

- **Logging**: `hooks.main` is the single entry for every hook event from all three CLIs (Claude / Codex / Qwen). It captures `_main`'s output;
  if the result is a block (exit 2, or Stop's `{"decision":"block"}`) it calls `denyledger.on_deny`, appending one line to
  `.rules-gate/deny-ledger/<session>.jsonl`: `at / session / event / gate / target / message (first line)`; a command over 160 chars also records
  `full` (≤ `FULL_MAX` 2000 chars, longer ones truncated with "…"), `cwd`, `cmd` (whether the target is a command), used by `bin/gideon-dev gate replay` to re-judge (see `docs/design/gates.md`).
  The ledger is synced to the NAS: target / full are redacted before truncating (`mainsession.redact`: tokens / passwords / private key blocks / passwords in URLs become `***`); U+2028 and similar line breaks are escaped as `\u2028`.
  Any new gate going through this entry is logged automatically.
- **Gate identification**: by fixed fragments of the block message (`denyledger.GATES`: coordination gate, rule-write gate, rule / card format, shell-discipline gate,
  git stash, hard rules, two background-work gates, the ego TaskSpace close gate `ego-stop` (fragment = `egogate.GATE_TAG`), config validation); unknown -> `other`. `tests/test_denyledger.py` pins each gate's **real message** so every gate stays recognizable.
- **Target**: file path (relative inside the repo) / command (one line, truncated to 160 chars) / Agent description / "end turn".
- **Escalation** (counted per session per gate; thresholds `STOP_AT` / `FILE_AT` in code):
  - From the 3rd block: append to the message "stop, don't retry with another phrasing; reread the message and card for the right path; if it can't work or looks like a false block -> dispatch session runs
    `backlog block` + `relay block`, interactive session tells the owner". For Stop events this goes into `reason`.
  - 5th block: record a "gate gap" item through the filing entry (dedup first: an open item for the same gate only gets a note, `backlog-dedup.md`; kind=bug, P2, gideon-dev, not auto-dispatched), notes carry session, gate, last 5 blocked targets;
    one per (session, gate) (a `filed` line in the ledger). If filing fails -> message asks to file manually; retried on the next block.
- **Never changes whether something is blocked**: ledger I/O and filing errors fail open; the original block stands; errors go to `.rules-gate/errors.log`.
- Unrecognized session id (empty / illegal chars) -> logged to `_nosession.jsonl`, no escalation (otherwise different sessions would be counted together).

## Scope

Agent tool hooks only (`bin/gideon-dev hook <event>`). git hooks (commit-msg commit gate, pre-push) run outside sessions and have no session id, so they are not logged.

## Tests

`tests/test_denyledger.py`: real-message recognition for each gate, no escalation on blocks 1–2, stop on block 3, one item filed on block 5, separate counts per gate / session,
filing failure doesn't change the block, Stop reason appended, end-to-end through the real entry `hooks.main` (Claude / Codex / Qwen). conftest stops tests from writing the real ledger.
