# -*- coding: utf-8 -*-
"""Read the tail of a Claude Code session transcript (JSONL) to classify session state and the rate-limit reset time; all criteria live in the pool.

- Transcripts → `poolclient.judge_transcript` (`classify_output family=claude`, `transcript_text` / `transcript_record`):
  last conversation record / skip isSidechain / structured resetsAt before banner / ACTIVE·ENDED·LIMITED·TRANSIENT·AUTH·FATAL / Cloudflare marker, all computed by the pool;
- banner / failure text → `poolclient.judge_text` (`classify_text` scope=banner / tail);
- No local rate-limit / auth / Cloudflare word lists; pool unreachable = `UNKNOWN` (callers treat it as undecidable, re-judge next tick), never fall back to local criteria;
- This module only reads file tails, finds session files and wraps the pool reply as `SessionState`. Doc: `docs/design/pool-client.md` (transcript / banner judging).
"""
from __future__ import annotations

import glob
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..agents import poolclient as PC
from ..timeutil import local_tz

# States (closed vocabulary; same values as the pool's `session.state`; UNKNOWN = the pool cannot tell, this module only)
ACTIVE = "active"
ENDED = "ended"
LIMITED = "limited"
TRANSIENT = "transient"
AUTH = "auth"
FATAL = "fatal"
EMPTY = "empty"
UNKNOWN = "unknown"
STATES = (ACTIVE, ENDED, LIMITED, TRANSIENT, AUTH, FATAL, EMPTY, UNKNOWN)

# Stable data markers (kept in Chinese: matched verbatim by selfheal / relay and stored in existing backlog rows).
#: Fixed tag relay writes into the blocked reason when still blocked after backoff; dispatch self-heal recognizes a
#: "temporary Cloudflare block" by it (selfheal.decide).
CF_BLOCK_TAG = "Cloudflare 临时拦截"
#: The fixed sentence inside relay's reason parentheses (selfheal deletes exactly this sentence, ⛔ not the whole
#: parenthetical). Meaning: "403 Attention Required, not an account problem, retry later".
CF_BLOCK_WHY = "403 Attention Required,不是号的问题,稍后重试"


@dataclass(frozen=True)
class SessionState:
    state: str
    at: datetime | None = None          # time of the last conversation record (UTC)
    resets_at: datetime | None = None   # LIMITED only: reset time (UTC); None if unparseable
    limit_type: str = ""                # five_hour / seven_day / ... (from quotaLimits)
    detail: str = ""                    # banner or raw error text (truncated)
    uuid: str = ""                      # uuid of the last record, used to tell whether anything progressed since
    #: codex / agy FATAL only: "FATAL candidate" while the pool verdict is unreachable (cannot tell rate limit / bad account / permanent / transient).
    #: relay counts it as unknown like Claude (UNKNOWN_FATAL_MAX); once the pool is back fatal_hint settles it as FATAL / TRANSIENT
    pool_unknown: bool = False
    fatal_hint: bool = False            # when pool_unknown: the local FATAL_RE matched (permanent only if the pool still finds no account fault)
    cloudflare: bool = False            # TRANSIENT and a Cloudflare 403 block page (marked by the pool): transient, no account cooldown


def _dt(epoch: float | None) -> datetime | None:
    return datetime.fromtimestamp(epoch, timezone.utc) if epoch is not None else None


def zone_name(tz: Any) -> str:
    """tzinfo -> zone name the pool accepts (used for banners without a zone): IANA name; UTC / fixed zero offset -> "UTC"; other fixed offsets have no name -> "" (pool default)."""
    key = getattr(tz, "key", "")
    if key:
        return str(key)
    try:
        return "UTC" if tz is not None and tz.utcoffset(None) == timedelta(0) else ""
    except (TypeError, ValueError):
        return ""


def _tz_name() -> str:
    """Local zone name (banners without a zone are read in it)."""
    return zone_name(local_tz())


def _epoch(now: datetime | None) -> float | None:
    if now is None:
        return None
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.timestamp()


def _from_pool(ts: PC.TranscriptState) -> SessionState:
    if ts.unknown:
        return SessionState(UNKNOWN, detail=ts.why)
    return SessionState(state=ts.state, at=_dt(ts.at), resets_at=_dt(ts.resets_at), limit_type=ts.limit_type,
                        detail=ts.detail, uuid=ts.uuid, cloudflare=ts.cloudflare)


def is_cloudflare(text: str | None) -> bool:
    """Text is a Cloudflare block page / an error containing one -> True (the `cloudflare` flag of pool `classify_text`). Pool unreachable -> False (cannot tell; no local fallback)."""
    return PC.judge_text(text, "claude", "tail").cloudflare


def parse_banner_reset(text: str | None, *, now: datetime | None = None, tz: Any = None) -> datetime | None:
    """banner -> reset time (UTC). Pool `classify_text` scope=banner; unreadable / pool unreachable -> None (callers use their own default wait)."""
    if not text:
        return None
    name = zone_name(tz) if tz is not None else _tz_name()
    v = PC.judge_text(text, "claude", "banner", tz=name or "", now=_epoch(now))
    return _dt(v.resets_at)


def classify_record(rec: dict, *, now: datetime | None = None) -> SessionState:
    """One conversation record -> state (pool `classify_output transcript_record`). Not a user / assistant record -> UNKNOWN (the pool cannot tell)."""
    return _from_pool(PC.judge_transcript(record=rec, tz=_tz_name(), now=_epoch(now)))


def read_tail_text(path: Path, max_bytes: int = PC.TRANSCRIPT_MAX_BYTES) -> str:
    """Read at most max_bytes from the end of the file (the pool's `transcript_text` limit is 256 KiB), dropping the cut first line. Unreadable = "".
    (If the last record alone exceeds max_bytes, no line in the tail is complete = ""; `session_state` handles that case.)"""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()
            raw = fh.read()
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace")
    while len(text.encode("utf-8")) > max_bytes and "\n" in text:       # bad bytes decode to U+FFFD and grow (3 bytes): drop whole leading lines by encoded size
        text = text.split("\n", 1)[1]
    return text if len(text.encode("utf-8")) <= max_bytes else ""


def read_tail_records(path: Path, max_bytes: int = 512_000) -> list[dict]:
    """Read the last max_bytes and parse records line by line (only for the cli to find cwd, no state judging)."""
    import json
    out = []
    for line in read_tail_text(path, max_bytes).splitlines():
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
    """Session file -> state of the last conversation record (pool `classify_output transcript_text`; only the tail is sent).
    Unreadable / empty file -> EMPTY; pool unreachable -> UNKNOWN."""
    text = read_tail_text(path)
    if not text.strip():
        try:
            if path.stat().st_size > PC.TRANSCRIPT_MAX_BYTES:    # last record exceeds the pool limit: cannot send it, undecidable (not EMPTY: relay would count no progress)
                return SessionState(UNKNOWN, detail=f"the last record exceeds {PC.TRANSCRIPT_MAX_BYTES} bytes, cannot send it to the pool")
        except OSError:
            pass
    return _from_pool(PC.judge_transcript(text=text, tz=_tz_name(), now=_epoch(now)))


def find_session_file(session_id: str, config_dir: Path) -> Path | None:
    """Find the session file at <config>/projects/*/<sid>.jsonl (plain glob, no cwd-encoding rules; several hits -> newest)."""
    if not session_id or not str(config_dir):
        return None
    hits = glob.glob(os.path.join(glob.escape(str(config_dir)), "projects", "*", glob.escape(session_id) + ".jsonl"))

    def _m(p: str) -> float:
        try:
            return os.path.getmtime(p)
        except OSError:
            return -1.0
    hits.sort(key=_m, reverse=True)
    return Path(hits[0]) if hits else None
