# -*- coding: utf-8 -*-
"""Retired subscription accounts: past their date Gideon no longer hands them to the pool picker (no error, no re-probing); that slot is skipped.

Design decision: Claude subscriptions end at month end and agy becomes the primary engine; the main `codex` account also ends, leaving codex_a / codex_b.
Resulting chain: agy -> codex (codex_a / codex_b rotated by the pool) -> claude (slot skipped once retired).

- The rule lives only here (`retired` / `keep`). Call sites: `codex._pool_accounts_from_rows` (runner Codex tier + dispatch Codex dev sessions),
  `claude.ClaudeBackend.run` and `claude.SessionAuth.pick` (runner Claude tier + dispatch Claude dev sessions).
- This only stops *callers* from handing the account out (the pool itself is untouched); formally retiring an account in the pool belongs to the model_accounts package (shared with dev-harness).
- Subscription renewed -> delete that row from `RETIRED` (or move the date) and commit. Never keep a second copy of the date at a call site.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone


#: BC uses UTC-7 year-round since 2026-03 (server tzdata gives -0700 for 2027-01-01). Offset is hard-coded because older tzdata on some hosts would compute UTC-8, one hour late.
LOCAL_TZ = timezone(timedelta(hours=-7))
#: End of December = local 2026-12-31 24:00
MONTH_END = datetime(2027, 1, 1, tzinfo=LOCAL_TZ).timestamp()
#: (family, account name) -> (retired from this moment, reason); account name "*" = every subscription account in that family
SCHEDULE: dict[tuple[str, str], tuple[float, str]] = {
    ("codex", "codex"): (MONTH_END, "main codex account retires at end of December; only codex_a / codex_b remain"),
    ("claude", "*"): (MONTH_END, "Claude subscriptions retire at month end; agy is the primary engine"),
}
#: The active table (= SCHEDULE; a test fixture swaps in an empty table so fake clocks never hit the real retirement date, see tests/conftest.py)
RETIRED = SCHEDULE


def retired(family: str, name: str, now: float | None = None) -> str:
    """Account retired at this moment -> reason; not retired -> "". Pure function (reads only `RETIRED` and the clock)."""
    t = time.time() if now is None else now
    for key in ((family, name), (family, "*")):
        hit = RETIRED.get(key)
        if hit and t >= hit[0]:
            return hit[1]
    return ""


def keep(family: str, rows: dict, now: float | None = None) -> dict:
    """Drop accounts that are retired right now from credential rows `{name: row}`."""
    return {n: r for n, r in (rows or {}).items() if not retired(family, n, now)}
