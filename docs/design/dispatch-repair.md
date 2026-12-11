# Dispatch, continued: self-repair after failed verification, and who babysits

> Main page `docs/design/dispatch.md`; source of truth `src/gideon/dev/dispatch.py`, `src/gideon/dev/relay.py`.

## Why

Design decision: when a session is stuck or fails verification, find the root cause and let it continue — don't stop. Previously one unverified item stopped the whole queue (one item per night),
and one such "failure" was a misjudgment: the dispatched session had started its own relay per AGENTS step 4, so when dispatch took over babysitting it could not get the lock,
`relay.run()` returned `already running` immediately, and dispatch went on to verify while the session was still working.

## Babysitting: dispatch sessions don't start relay

Every session (first round, continuation, repair round) carries `GIDEON_DISPATCH_SESSION=<session id>`: `relay start` inside it (per the AGENTS start order) is a no-op (prints that dispatch is babysitting), and SessionStart no longer suggests starting relay. If the relay lock is still held by another babysitter (`already running`) -> check every 30 s and verify only after that relay ends or a closing marker appears; if that relay exits without a marker -> dispatch takes over. Never treat `already running` as "session ended" and verify (that was the root cause of the false unverified).

## After a failed verification

1. **Self-repair**: relay ended with done, verification failed, and every failed check is session-fixable (not done / missing live test / dirty tree / not on origin) -> delete the done marker, write the failed checks and per-check fixes into a repair prompt, and use relay's `kick` to **resume the original session** (`--resume`, inside the relay lock, no new session; the prompt says to find the cause first and never redo completed side effects). When the session writes done again, dispatch **re-verifies**. At most `MAX_REPAIRS = 2` rounds; each round logs a `dispatch_repair` event. Not repaired: session blocked itself (needs the owner), relay judged stuck / auth failed, session never started, git failure. `kind=ops` items have no worktree (`verify(..., ops=True)` skips the git tree) -> only not done / missing live test occur; repair uses `OPS_REPAIR_PROMPT` / `OPS_FIX_HINT` (no worktree / git push).
2. **Failures don't stop the queue**: still failing after repair -> `blocked` (detail "still failing after N repair rounds: ..."); session-blocked -> `blocked` too; other failures -> `unverified`. All of these are marked blocked in the state dir `dispatch/blocked/<id>.json` (the dispatcher never writes the repo) + an immediate Bark, and **the next item is dispatched**; the queue won't auto-pick it again; `dispatch run <id>` by name clears it (the worktree is reused). `dispatch status` lists them under `blocked`.

## Tests

`tests/test_dispatch.py`: fixed in one round (same session `--resume`, prompt names the failed checks), still failing after two rounds -> blocked then next item,
session block not repaired, 3 failures in a row stop the queue, success resets the count, repair prompt for missing live test, waiting (no misjudgment) while the relay lock is held;
`tests/test_relay.py`: relay start no-op in dispatch sessions, `extra_env` / `child_env`, `kick` resumes inside the lock;
`tests/test_dev_tools.py`: session-start injection doesn't suggest relay for dispatch sessions.

## Dependent items are not "failures"

`next_item` skips items whose `depends_on` is not `done` (not its turn yet — not a failure, no verify/repair); if a dependency is
`blocked`/`dropped` -> this item is also marked `blocked` (stating which dependency and its status), following the same
"no auto-redispatch, cleared only by name" path as a session block, without self-repair (there is no session to fix; it's another item's problem). See
`docs/design/intake.md`. A dependency counts as "done" not just by the backlog `status` (a session may write done to the DB before pushing, and a failed verification
doesn't revert that field) — it must also not be in `parked_ids()` (removed only after a real verified).

**Clearing the park mark on a status=done item**: `dispatch run <id>` doesn't help (status is
`done`, so it's refused for wrong status before reaching the unpark step; never unconditionally unpark first — that would also clear
"landing never actually confirmed", see above); `dispatch clean` only handles worktrees, not park marks. After manual
confirmation (e.g. a manual `git push`), use `bin/gideon-dev dispatch unpark <id> --reason '...'` — it trusts the human
confirmation without verifying, and logs to `dispatch/events.jsonl` (`manual_unpark` event).

**When a dependency recovers, downstream items blocked by it are not reopened automatically**: item `b` blocked because of `a` has a plain
`blocked` status — like a session block, recovery is a human `backlog reopen <id>` decision; it is not reopened when `a` recovers (`reopen` / real
`done`). Each layer of a dependency chain must decide separately whether it can proceed; never assume downstream is fine once upstream is —
whether they still match (e.g. `a` changed direction and `b`'s acceptance criteria no longer apply) needs a human look, not mere status propagation.

**reopen invalidates earlier park marks**: criteria (reopen generation, shared_ok, compare-then-delete) in `dispatch-selfheal-park.md`.

**Cross-host visibility** (local leftovers: see `shared_ok`): in DB mode `park()` writes both the local state dir and the NAS DB table `gideon.dispatch_park`
(migration 0010); `unpark()` deletes both (if the shared delete fails -> raise; keeping the mark is the safe side); `parked_ids()` = local ∪ shared.
`dep_ready` / `_dep_problem` / `next_item` all use `parked_ids()`, so a block marked on host A makes host B refuse/skip items depending on it.
Shared DB unreadable -> judge by local only and warn on stderr (dispatch's cross-host lock is also unavailable then, so DB mode refuses anyway); shared park write fails -> local mark stays, warning.
File mode (tests) has no shared copy. unpark clears only the calling host's local copy + the shared row; leftover local copies on other hosts still block (safe side) and must be unparked there too.

## A domain session landed changes outside its domain

When verifying a domain-expert dev session, also check ownership of the net diff landed on origin/main since start (criterion `landcheck.py`, doc `expert-dev-landcheck.md`):
a hit -> failed check `foreign_landed`, always blocked, **never** enters the repair rounds above (not in `REPAIRABLE`); self-heal goes straight to the main session and the **main** item is set blocked
(if it needs a reopen first, park at the post-reopen generation before reopening, so a failed block write / crash midway can't cause a redispatch); never pushed to the owner (not listed in the queue-stop summary),
not counted as a consecutive failure; the start-of-work snapshot is reused by same-process redispatch before verification passes.

## Knowledge receipt

After the live-test check, verification checks the knowledge receipt (`knowledgereceipt.receipt_problem(evidence, item expert, worktree)`): evidence must contain a `知识:knowledge/<expert>/<slug>.md` line
(the card really exists in that expert's dir in the worktree) or `知识: 无新知识 — <reason, >=6 chars>` (these markers are parsed by code and stay Chinese); missing -> `NO_KNOWLEDGE` (repairable via reopen + done).
PROMPT / OPS_PROMPT always include "capture knowledge before closing". ask uses the same criterion, see `docs/design/ask.md`.

- **Services must run the new version before closing**: non-ops `verify` calls `service_version_problem` — the running version of each pm2 service registered on this host must equal the latest version the repo depends on (run autosync once, wait up to 3 min), otherwise `NO_DEPLOY` rejects; injection point `Dispatcher.service_gate`.
