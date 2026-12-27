# Dispatch state in the DB, continued: measurements and follow-ups

> Main page `docs/design/dispatch-state-db.md` (tables, claim / release, mode, one-time import, DB unreachable, options); this
> page holds the measurements and follow-up list moved off it (8000-byte page limit,
> `tests/test_features.py::test_design_docs_fit_one_page`).

## Verified on the real NAS DB (friday / server)

- 0031 migrated on the real DB (`backlog db migrate --execute` → nothing pending).
- Single-machine probe on friday (all ROLLBACK): temporary item open → `dispatch_claim` = claimed, item doing rev 2, current =
  it; claiming again as another identity = `busy:<item>`; release = released, current cleared; 0 rows after rollback.
- Two machines at once: friday holds the lock with `pg_sleep(8)` after claiming; 2 s later server claims another item over ssh →
  `busy` (SKIP LOCKED), server's item stays open.
- Import rehearsal: real friday files imported in one transaction, counts checked inside the DB, one `dispatch_mode` row, then
  ROLLBACK; the post-commit readback mismatched (it was rolled back) → old files not renamed.

## Follow-ups

- Split from this change: `backlog done` and dispatch verification in one transaction + landed check; merge `blocked/` and
  `dispatch_park` into the same transaction; move the `heal/` ledger into the DB; delete `move-to` / forwarding code (depends on
  the previous three); after rollout check friday's first automatic import and server's direct reads.
- Left from dev-review round 3: put back to open when a claim starts no session / result unknown / leftover taken over
  (medium), stopping `move-to` midway loses the manual pause (medium), drain / events lost in the import window, traceback in
  the CLI's later part, backlog DB errors misreported as state DB errors, false readback mismatch in the 30 s cache window.
