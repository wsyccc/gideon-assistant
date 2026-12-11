# -*- coding: utf-8 -*-
"""Read the tail of a Claude Code session transcript (JSONL) to classify session state and the rate-limit reset time.
Built on the account pool's `model_accounts.pool.classify_transcript` and `model_accounts.ratelimit`
(pool repo `docs/integration/gideon.md` §3).

- Single source of truth for transcript classification = `model_accounts.sessionstate` (= `pool.classify_transcript`)
  + `pool.classify_session`;
- A Cloudflare 403 block page is transient = `model_accounts.ratelimit.is_cloudflare_block` (`CLOUDFLARE_RE` /
  `CLOUDFLARE_WEAK_RE`), checked before AUTH; ⛔ it never cools down an account.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from model_accounts import pool as _POOL
from model_accounts import ratelimit as _RL
from model_accounts import sessionstate as _SS

from ..agents import poolhost as _PH

_PH.ensure_installed()

# States (closed vocabulary; same values as model_accounts.sessionstate)
ACTIVE = _SS.ACTIVE
ENDED = _SS.ENDED
LIMITED = _SS.LIMITED
TRANSIENT = _SS.TRANSIENT
AUTH = _SS.AUTH
FATAL = _SS.FATAL
EMPTY = _SS.EMPTY
STATES = _SS.STATES

BANNER_RE = _RL.RATE_LIMIT_BANNER_RE
FATAL_RE = _SS.FATAL_RE
AUTH_RE = _RL.AUTH_FAILURE_RE
CLOUDFLARE_RE = _RL.CLOUDFLARE_RE

# Stable data markers (kept in Chinese: matched verbatim by selfheal / relay and stored in existing backlog rows).
#: Fixed tag relay writes into the blocked reason when still blocked after backoff; dispatch self-heal recognizes a
#: "temporary Cloudflare block" by it (selfheal.decide). The pool library may supply its own value.
CF_BLOCK_TAG = getattr(_RL, "CLOUDFLARE_TAG", "Cloudflare 临时拦截")
#: The fixed sentence inside relay's reason parentheses (selfheal deletes exactly this sentence, ⛔ not the whole
#: parenthetical). Meaning: "403 Attention Required, not an account problem, retry later".
CF_BLOCK_WHY = "403 Attention Required,不是号的问题,稍后重试"


def is_cloudflare(text: str | None, *, status: int | None = None) -> bool:
    """Text is a Cloudflare block page / an error containing one -> True (temporary block, not an auth failure;
    delegates to `model_accounts.ratelimit`)."""
    s = text or ""
    if _RL.is_cloudflare_block(s, status=status):
        return True
    # Compatibility: bare cf-ray / cf-chl / Cloudflare-block wording without a 403 status code (older tests)
    return bool(CLOUDFLARE_RE.search(s))


@dataclass(frozen=True)
class SessionState:
    state: str
    at: datetime | None = None          # time of the last conversation record (UTC)
    resets_at: datetime | None = None   # LIMITED only: reset time (UTC); None if unparseable
    limit_type: str = ""                # five_hour / seven_day / ... (from quotaLimits)
    detail: str = ""                    # banner or raw error text (truncated)
    uuid: str = ""                      # uuid of the last record, used to tell whether anything progressed since


from ..timeutil import local_tz  # noqa: E402  -- single source of truth in timeutil


def _from_pool_state(st) -> SessionState:
    return SessionState(
        state=st.state,
        at=st.at,
        resets_at=st.resets_at,
        limit_type=st.limit_type,
        detail=st.detail,
        uuid=st.uuid,
    )


_BANNER_DATE_RE = re.compile(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}\b", re.I)


def parse_banner_reset(text: str | None, *, now: datetime | None = None, tz=None) -> datetime | None:
    """banner -> reset time (UTC). Delegates to `model_accounts.ratelimit.parse_reset_instant`.
    Covers a pool v0.6.1 edge case: a time-only banner (no month/day) that lands before `now - 1h` (e.g. `resets 1am`
    seen at 23:00) is moved forward one day in the target zone (keeping wall-clock time); within the past hour it stays
    today (resume immediately)."""
    if not text:
        return None
    if now is not None and now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    zone = tz if tz is not None else local_tz()
    ref = now.astimezone(zone) if now is not None else datetime.now(zone)
    try:
        got = _RL.parse_reset_instant(text, now=now, tz=zone)
    except TypeError:
        try:
            got = _RL.parse_reset_instant(text, now=ref)
        except (ValueError, TypeError, OverflowError, KeyError):
            return None
    except (ValueError, TypeError, OverflowError, KeyError):
        return None
    if got is None:
        return None
    got_utc = got.astimezone(timezone.utc)
    if not _BANNER_DATE_RE.search(text) and (ref.astimezone(timezone.utc) - got_utc) > timedelta(hours=1):
        # Time-only and more than 1h in the past -> same time tomorrow (+1 day in target zone, wall clock kept)
        local_dt = got_utc.astimezone(zone)
        next_day = local_dt.date() + timedelta(days=1)
        got_utc = datetime(next_day.year, next_day.month, next_day.day,
                           local_dt.hour, local_dt.minute, local_dt.second, tzinfo=zone).astimezone(timezone.utc)
    return got_utc


def classify_record(rec: dict, *, now: datetime | None = None) -> SessionState:
    """One conversation record -> state (delegates to `model_accounts.sessionstate.classify_record`)."""
    st = _SS.classify_record(rec, now=now)
    return _from_pool_state(st)


def read_tail_records(path: Path, max_bytes: int = 512_000) -> list[dict]:
    """Read the last max_bytes of the file and parse JSON per line (the first line may be truncated and is dropped)."""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()
            raw = fh.read()
    except OSError:
        return []
    out = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def session_state(path: Path, *, now: datetime | None = None) -> SessionState:
    """Session file -> state of the last conversation record (delegates to `model_accounts.pool.classify_transcript`)."""
    st = _POOL.classify_transcript(str(path), now=now)
    return _from_pool_state(st)


def classify_session(state: SessionState) -> dict:
    """Session state -> verdict reportable to the pool (delegates to `model_accounts.pool.classify_session`)."""
    ss = _SS.SessionState(
        state=state.state,
        at=state.at,
        resets_at=state.resets_at,
        limit_type=state.limit_type,
        detail=state.detail,
        uuid=state.uuid,
    )
    return _POOL.classify_session(ss)


def find_session_file(session_id: str, config_dir: Path) -> Path | None:
    """Find the session file under <config>/projects/*/<sid>.jsonl."""
    found = _SS.find_session_file(session_id, str(config_dir))
    return Path(found) if found else None
