# -*- coding: utf-8 -*-
"""Which engine a dispatch / ask session uses. The decision lives only in `choose`.

The order is a business preference, segmented by `config/engine_prefs.toml` (read and judged only in `agents/enginepref.py`), no manual edits needed:
- **Inside the Claude-first window (before `[claude_first].until`)**: `[dev_auto].claude_first` (default claude → agy → codex, ops items
  `[dev_ops].claude_first` = claude → agy): saves agy quota and uses up the Claude Max weekly quota first; Claude unusable / out of quota still falls to agy → codex.
- **After the window**: falls back to `steady` (agy → codex → claude, ops items agy → claude); whether an account is retired / a family has any usable one is the pool's call
  (`poolclient.family_usable`, retirement scheduled by the pool's `registry_set_retire`); Gideon keeps no retired list.
- An explicit `agy` / `codex` / `claude` is honoured (ops items cannot name codex; they follow the ops order).
- `skip`: engines that already hit quota on this backlog item (dispatch leg switching, `docs/design/agy-dev.md`), skipped under auto.
- Claude weekly quota (pool board `quotaboard`) is only logged as fact (`facts`), no longer part of the decision; `weekly_status` stays for the status page / old callers.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..agents import poolclient
from ..agents import enginepref as EP
from ..agents.modelprefs import override

CLAUDE, CODEX, AGY, AUTO = "claude", "codex", "agy", "auto"
#: all engine names (order is only for display / CLI choices; the actual auto order always comes from `order_for(ops=..., now=...)`, preferences in `config/engine_prefs.toml`)
ENGINES = (AGY, CODEX, CLAUDE)
CHOICES = (AUTO, *ENGINES)
ENGINE_ENV = "GIDEON_DEV_ENGINE"
STALE_S = 8 * 86400
USAGE_FILE = Path.home() / "services" / "ai_usage" / "data" / "claude_usage.json"


@dataclass(frozen=True)
class Choice:
    engine: str
    why: str
    facts: dict = field(default_factory=dict)


def requested(cli_value: str = "") -> str:
    """CLI value -> env `GIDEON_DEV_ENGINE` -> auto; unrecognized values fall back to auto (visible in `why`)."""
    v = (cli_value or os.environ.get(ENGINE_ENV, "") or AUTO).strip().lower()
    return v if v in CHOICES else AUTO


def read_board() -> dict:
    """Read live quota through the pool interface (`poolclient.board`). Pool unreachable → {} (caller falls back to the legacy claude_usage.json shape)."""
    try:
        b = poolclient.board()
        return b if isinstance(b, dict) else {}
    except (OSError, RuntimeError, ValueError, LookupError, TypeError):
        return {}


def read_usage(path: Path | None = None) -> dict:
    """Prefer the pool board (`accounts["claude:<acct>"].windows["7d"]`); fall back to the local JSON when `path` is
    given explicitly or the board is unavailable."""
    if path is None:
        board = read_board()
        if board.get("accounts"):
            return board
    try:
        d = json.loads(Path(path or USAGE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _is_board(usage: dict) -> bool:
    return isinstance(usage, dict) and isinstance(usage.get("accounts"), dict)


def weekly_status(usage: dict, accounts: list[str], now: float) -> dict[str, dict]:
    """7d window state per Claude account: `{used_pct, reserved, exhausted, null_reason, reserve_note}`.
    - Board shape: read `accounts["claude:<acct>"].windows["7d"]` directly (the pool already computed `reserved` /
      `used_pct` / `null_reason`; ⛔ Gideon never compares against 90 itself, ⛔ never treats `None` as 0);
    - Legacy `claude_usage.json` shape (transitional only): read `rate_limits.seven_day`."""
    out: dict[str, dict] = {}
    if _is_board(usage):
        accts = usage.get("accounts") or {}
        for a in accounts:
            key = a if a.startswith("claude:") else f"claude:{a}"
            row = accts.get(key) if isinstance(accts.get(key), dict) else {}
            w = (row.get("windows") or {}).get("7d") if isinstance(row.get("windows"), dict) else None
            if not isinstance(w, dict):
                out[a] = {"used_pct": None, "reserved": False, "exhausted": False,
                          "null_reason": "no 7d window on board", "reserve_note": None}
                continue
            raw_pct = w.get("used_pct")
            pct: float | None = None
            if isinstance(raw_pct, (int, float)) and not isinstance(raw_pct, bool):
                f = float(raw_pct)
                if f == f and f not in (float("inf"), float("-inf")):
                    pct = f
            reserved = bool(w.get("reserved")) or bool((row.get("reserve") or {}).get("reserved"))
            exhausted = pct is not None and pct >= 100.0
            out[a] = {
                "used_pct": pct,
                "reserved": reserved,
                "exhausted": exhausted,
                "null_reason": w.get("null_reason") if pct is None else None,
                "reserve_note": w.get("reserve_note"),
            }
        return out

    # Transitional: legacy claude_usage.json
    for a in accounts:
        rec = usage.get(a) if isinstance(usage.get(a), dict) else {}
        w = (rec.get("rate_limits") or {}).get("seven_day") if isinstance(rec.get("rate_limits"), dict) else None
        if not isinstance(w, dict):
            out[a] = {"used_pct": None, "reserved": False, "exhausted": False,
                      "null_reason": "no data", "reserve_note": None}
            continue
        try:
            pct = float(w.get("used_percentage"))
            resets = float(w.get("resets_at") or 0)
            seen = float(w["captured_at_epoch"] if "captured_at_epoch" in w else rec.get("captured_at_epoch") or 0)
        except (TypeError, ValueError):
            out[a] = {"used_pct": None, "reserved": False, "exhausted": False,
                      "null_reason": "bad value", "reserve_note": None}
            continue
        if pct != pct or pct in (float("inf"), float("-inf")):
            out[a] = {"used_pct": None, "reserved": False, "exhausted": False,
                      "null_reason": "bad value", "reserve_note": None}
        elif resets and resets <= now:
            out[a] = {"used_pct": 0.0, "reserved": False, "exhausted": False,
                      "null_reason": None, "reserve_note": None}
        elif not seen or now - seen > STALE_S:
            out[a] = {"used_pct": None, "reserved": False, "exhausted": False,
                      "null_reason": "data too old", "reserve_note": None}
        else:
            reserved = bool(w.get("reserved"))
            out[a] = {"used_pct": pct, "reserved": reserved, "exhausted": pct >= 100.0,
                      "null_reason": None, "reserve_note": w.get("reserve_note")}
    return out


def weekly_pct(usage: dict, accounts: list[str], now: float) -> dict[str, float | None]:
    """Weekly quota percentage per account; missing / stale / bad value -> None (⛔ never 0)."""
    st = weekly_status(usage, accounts, now)
    return {a: v["used_pct"] for a, v in st.items()}


def order_for(*, ops: bool = False, now: float | None = None) -> tuple[str, ...]:
    """Engine order for auto / ops: the order Alex changed online for code writing / read-only investigation if any (`modelprefs`); otherwise inside the Claude-first window
    the `claude_first` one, afterwards falling back to `steady` (`engine_prefs.toml`)."""
    got = override("ops" if ops else "dev")
    return tuple(got) if got else EP.dev_order(ops=ops, now=now)


def claude_gone() -> str:
    """The pool says the whole Claude family is retired (`enabled` off / retire time reached; temporarily unavailable credentials don't count) → explanation; cannot tell (pool unreachable) / some account not retired → ""."""
    return "the pool says no Claude account is usable (retired)" if poolclient.family_usable("claude") is False else ""


def can_leg_switch(engine: str, *, ops: bool = False, skip: tuple[str, ...] | frozenset = (),
                   now: float | None = None) -> bool:
    """Whether a non-ops auto session that hits quota can switch legs: some engine after `engine` in the current order is neither skipped nor declared retired by the pool."""
    if ops:
        return False
    order = order_for(ops=False, now=now)
    if engine not in order:
        return False
    tried = set(skip)
    for eng in order[order.index(engine) + 1:]:
        if eng in tried:
            continue
        if eng == CLAUDE and claude_gone():
            continue
        return True
    return False


def _claude_probe(claude_ready: Callable[[], tuple[bool, str]] | None,
                  claude_has_account: bool | None, now: float) -> tuple[bool, str]:
    if gone := claude_gone():
        return False, f"Claude is retired: {gone}"
    if claude_ready is not None:
        return claude_ready()
    if claude_has_account is False:
        return False, "all Claude accounts are cooling down right now"
    return True, ""


def _hard_unavailable(note: str) -> bool:
    """Hard unavailability that sleeping won't fix (executable missing / no precheck / retired / no usable account in the source of truth)."""
    s = note or ""
    return s.startswith(("cannot find ", "no precheck", "Claude is retired", "no usable "))


def choose(req: str, *, ops: bool, usage: dict | None = None, accounts: list[str] | None = None,
           claude_has_account: bool | None = None, claude_ready: Callable[[], tuple[bool, str]] | None = None,
           codex_ready: Callable[[], tuple[bool, str]] | None = None,
           agy_ready: Callable[[], tuple[bool, str]] | None = None, skip: tuple[str, ...] | frozenset = (),
           now: float | None = None) -> Choice:
    """→ Choice(engine, why, facts). `*_ready` is called only when that engine's turn comes (not given = unusable); `skip` only applies under auto."""
    t = time.time() if now is None else now
    facts: dict = {"requested": req}
    if usage:
        st = weekly_status(usage, accounts or [], t)
        facts["claude_week_pct"] = {a: (round(v["used_pct"], 1) if v["used_pct"] is not None else None) for a, v in st.items()}
        facts["claude_reserved"] = {a: v["reserved"] for a, v in st.items()}
    if skip:
        facts["skipped"] = sorted(skip)
    if req == CLAUDE:
        return Choice(CLAUDE, "claude requested explicitly", facts)
    if req == AGY:
        return Choice(AGY, "agy requested explicitly", facts)
    if req == CODEX and not ops:
        return Choice(CODEX, "codex requested explicitly", facts)
    order = order_for(ops=ops, now=t)
    head = "ops item (codex has no --agent, takes no read-only investigation)" if ops else "auto"
    probes = {AGY: agy_ready, CODEX: codex_ready}
    notes: list[str] = []
    probe_notes: dict[str, str] = {}
    for eng in order:
        if eng in skip:
            notes.append(f"{eng} already hit its quota on this item")
            continue
        if eng == CLAUDE:
            ok, note = _claude_probe(claude_ready, claude_has_account, t)
            if ok:
                if eng == order[-1] and notes:
                    return Choice(CLAUDE, f"{head}: {'; '.join(notes)} → only claude left (last tier)", facts)
                return Choice(CLAUDE, f"{head}: claude usable" + (f" ({'; '.join(notes)})" if notes else ""), facts)
            probe_notes[eng] = note
            notes.append(f"claude unusable: {note}")
            continue
        fn = probes.get(eng)
        ok, note = fn() if fn is not None else (False, "no precheck")
        if ok:
            return Choice(eng, f"{head}: {eng} usable" + (f" ({'; '.join(notes)})" if notes else ""), facts)
        probe_notes[eng] = note
        notes.append(f"{eng} unusable: {note}")
    gone = bool(claude_gone())
    live = [e for e in order if not (e == CLAUDE and gone)] or list(order)
    unskipped = [e for e in live if e not in skip]
    waitable = [e for e in unskipped if not _hard_unavailable(probe_notes.get(e, ""))]
    pool = waitable or unskipped
    if not skip and CLAUDE in pool and EP.claude_first(t) and not override("ops" if ops else "dev"):   # a changed order is followed as is
        fallback = CLAUDE
    elif pool:
        fallback = pool[-1]
    else:
        fallback = live[-1]
    tail = "" if (fallback != CLAUDE or claude_has_account is not False) else "; Claude accounts are also cooling down right now (relay will sleep and wait)"
    return Choice(fallback, f"{head}: {'; '.join(notes) or 'no other engine'} → only {fallback} left (last tier){tail}", facts)
