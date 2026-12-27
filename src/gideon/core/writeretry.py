# -*- coding: utf-8 -*-
"""Retry registry for failures before the write (guide docs/design/executor-writeflow.md, "retry on pre-write failure").

Problem: asked to create an appointment, the duplicate-check calendar read timed out in HA and the bot replied "I will create it once the source recovers" —
nothing in the system would honor that; a pre-write failure (`BeforeEffectError`) went straight to failed.

Rules:
- handler raises `RetryableBeforeEffectError(kind=…)` = definitely not written, redoing the whole thing later may succeed;
  the write graph queues it only if "this capability + this kind" is in this table, retrying the whole thing (including the pre-write duplicate read) after 1 / 5 / 10 / 15 / 20 minutes, at most 5 times;
- unregistered capability / kind = plain failed as before (a handler merely claiming "retryable" never gets queued);
- unknown outcome (the request may have arrived: write request timed out waiting for the response, dropped after connect) never uses this exception; record unknown, read back first, never blindly rewrite.

Kinds (`KINDS`) only describe why it is certain nothing was written; every calendar write capability must be in `TABLE` (locked by `tests/test_writeretry.py`: an unregistered new one = red).
"""
from __future__ import annotations

import re

MAX_RETRIES = 5
#: minutes to wait before retry n (= writeflow.gap_minutes(n); a test locks the two together)
GAPS_MIN = (1, 5, 10, 15, 20)

KINDS = {
    "read_timeout": "read request timed out (HA / iCloud / ssh calendar read or duplicate check; the request wrote nothing)",
    "connect": "cannot connect (ssh / iCloud connection not established: refused, unresolvable, network down)",
    "handshake": "TLS handshake timeout / failure (connection not established, request never sent)",
    "read_5xx": "read request rejected with 5xx (HA / iCloud busy)",
    "write_5xx": "write request rejected with 5xx (iCloud replied 5xx, not accepted); only for capabilities that are idempotent on redo",
}

_READ = frozenset({"read_timeout", "connect", "handshake", "read_5xx"})
_WRITE_IDEMPOTENT = _READ | {"write_5xx"}

#: capability → pre-write failure kinds that may be queued for retry. Register write_5xx only where redoing the whole thing is surely idempotent:
#: create only (fixed UID + If-None-Match: a redo hits 412 → read back, never two events). If all 5 attempts get 5xx, record unknown (5xx does not prove rejection), not failed.
#: The rest (including update_event: scope=following is a two-step write, a 5xx may follow a committed step 1, and the redo would report not written because the old series already has UNTIL;
#: reconcile / pause: gateway 502 / 504 may return after upstream committed, redoing multi-step writes restarts halfway; school_follow, delete / cancel one / edit one / split series likewise):
#: retry only failed reads and unestablished connections.
TABLE: dict[str, frozenset[str]] = {
    "calendar.create_event": _WRITE_IDEMPOTENT,
    "calendar.create_recurring": _WRITE_IDEMPOTENT,
    "calendar.school_day_sync": _READ,
    "calendar.school_day_pause": _READ,
    "calendar.update_event": _READ,
    "calendar.school_follow": _READ,
    "calendar.delete_event": _READ,
    "calendar.delete_series": _READ,
    "calendar.cancel_occurrence": _READ,
    "calendar.move_occurrence": _READ,
    "calendar.update_series": _READ,
    "calendar.fix_timezone": _READ,
    "calendar.to_utc": _READ,
}


#: request_ids with these prefixes are not queued: background retry runs outside the originator's graph and would skip its pre-execution rechecks (target changed, entry point closed).
#: Record failed and hand back to the originating graph for a person to click again.
NO_QUEUE_PREFIXES = ("mcp-confirm:",)


def allowed(cap_id: str, kind: str | None, request_id: str = "") -> bool:
    """Whether this kind of pre-write failure of this capability should be queued for retry (not in the table = no)."""
    if request_id.startswith(NO_QUEUE_PREFIXES):
        return False
    return bool(kind) and kind in TABLE.get(cap_id, frozenset())


_CAL_HANDLERS = ("gideon.connectors.calendar_write:", "gideon.connectors.school_day:", "gideon.connectors.school_follow:")


def uncovered(capabilities) -> list[str]:
    """Calendar write capability ids (writes of the gideon-calendar expert, or handler in a calendar write module) missing from the table (test lock: new ones must be registered)."""
    return sorted(c.id for c in capabilities
                  if c.kind == "write" and c.id not in TABLE
                  and (getattr(c, "expert", "") == "gideon-calendar" or str(getattr(c, "handler", "")).startswith(_CAL_HANDLERS)))


def gap_for(n: int) -> int:
    """Minutes to wait before retry n (n ≥ 1); beyond the range = no more retries."""
    return GAPS_MIN[n - 1]


_TIMEOUT_RE = re.compile(r"timed out|TimeoutError|超时|timeout", re.I)
_HANDSHAKE_RE = re.compile(r"handshake", re.I)
_CONNECT_RE = re.compile(r"Connection refused|Connection timed out|No route to host|Could not resolve hostname|"
                         r"Network is unreachable|gaierror|Name or service not known|Temporary failure in name resolution|"
                         r"Connection closed by|Connection reset|kex_exchange_identification|Broken pipe", re.I)
_5XX_RE = re.compile(r"(?:返回|returned|HTTP|status|code)\D{0,3}5\d\d\b|\b50[0-4]\b.*(?:Gateway|Unavailable|Server Error)", re.I)


def classify_read_error(text: str) -> str | None:
    """Error text of a read-only remote call (no side effects) → kind; unrecognized = None (stays failed, never guess).
    Read-only calls only: a write request's "timed out" cannot tell whether it arrived, so it does not go through here."""
    t = text or ""
    if _HANDSHAKE_RE.search(t):
        return "handshake"
    if _5XX_RE.search(t):
        return "read_5xx"
    if _CONNECT_RE.search(t):
        return "connect"
    if _TIMEOUT_RE.search(t):
        return "read_timeout"
    return None
