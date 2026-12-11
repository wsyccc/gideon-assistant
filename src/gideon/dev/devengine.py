# -*- coding: utf-8 -*-
"""Which engine a dispatched session uses. The decision lives only in `choose`.

Per the account-pool repo contract (`docs/integration/gideon.md` §2 item 5):
- Read the pool quota board `model_accounts.quotaboard.load(cli)` at `accounts["claude:<acct>"].windows["7d"]`:
  - `used_pct` is `None` = unreadable (comes with `null_reason`; ⛔ never treat it as 0);
  - `reserved` true = hit the reserve line (decided only by the pool's `reserve.RESERVES`; Gideon ⛔ never compares
    against 90 itself) -> automated tasks stop using that account;
  - every managed Claude account reserved / exhausted / cooling down -> switch to codex (stay on claude if codex is not ready);
- An explicit `claude` / `codex` is honoured (ops items always use claude).
- Transitional compatibility: callers / old tests passing the legacy `claude_usage.json` shape still parse
  `used_percentage`, but a hard-coded 90 no longer replaces the pool's `reserved` criterion.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..agents import poolhost as PH

CLAUDE, CODEX, AUTO = "claude", "codex", "auto"
ENGINES = (CLAUDE, CODEX)
CHOICES = (AUTO, *ENGINES)
ENGINE_ENV = "GIDEON_DEV_ENGINE"
#: Only for the legacy claude_usage.json shape (no `reserved` field); the board path always uses the pool's
#: `reserved` / `used_pct >= 100`.
SWITCH_PCT = 90.0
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


def claude_accounts() -> list[str]:
    """Order of managed Claude accounts (env `GIDEON_CLAUDE_ACCOUNTS` -> pool `balance.env_order()`)."""
    raw = os.environ.get("GIDEON_CLAUDE_ACCOUNTS", "")
    explicit = [n.strip() for n in raw.split(",") if n.strip()]
    if explicit:
        return explicit
    PH.ensure_installed()
    from model_accounts import balance as BAL
    return list(BAL.env_order())


def read_board(*, cli=None) -> dict:
    """Read live quota from the pool board (`model_accounts.quotaboard.load`). Unreachable -> {}."""
    PH.ensure_installed()
    from model_accounts import quotaboard as QB
    try:
        c = cli or PH.PgCli(read_only=True)
        b = QB.load(c)
        return b if isinstance(b, dict) else {}
    except (OSError, RuntimeError, ValueError, LookupError, TypeError):
        return {}


def read_usage(path: Path | None = None, *, cli=None) -> dict:
    """Prefer the pool board (`accounts["claude:<acct>"].windows["7d"]`); fall back to the local JSON when `path` is
    given explicitly or the board is unavailable."""
    if path is None:
        board = read_board(cli=cli)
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


def choose(req: str, *, ops: bool, usage: dict, accounts: list[str], claude_has_account: bool | None,
           codex_ready: Callable[[], tuple[bool, str]], now: float | None = None) -> Choice:
    """-> Choice(engine, why, facts). `codex_ready` is only called when actually switching to codex."""
    t = time.time() if now is None else now
    st = weekly_status(usage, accounts, t)
    pcts = {a: v["used_pct"] for a, v in st.items()}
    facts = {
        "claude_week_pct": {a: (round(p, 1) if p is not None else None) for a, p in pcts.items()},
        "claude_reserved": {a: v["reserved"] for a, v in st.items()},
        "claude_null_reason": {a: v["null_reason"] for a, v in st.items() if v["used_pct"] is None and v["null_reason"]},
        "requested": req,
    }
    if ops:
        return Choice(CLAUDE, "ops items always use claude (codex dev sessions only take coding items)", facts)
    if req == CLAUDE:
        return Choice(CLAUDE, "claude requested explicitly", facts)
    if req == CODEX:
        return Choice(CODEX, "codex requested explicitly", facts)

    board_mode = _is_board(usage)
    if board_mode:
        # Board path: reserve line = pool `reserved` only, exhausted = >=100%; `used_pct=None` is neither 0 nor full
        all_blocked = bool(accounts) and all(st[a]["reserved"] or st[a]["exhausted"] for a in accounts)
        if claude_has_account is False:
            want = "no Claude account available (cooling down / reserve line)"
        elif all_blocked:
            parts = [f"{a}:{'reserved' if st[a]['reserved'] else 'exhausted'}" for a in accounts]
            want = f"no managed Claude account can be given to automated tasks ({', '.join(parts)})"
        else:
            avail = [a for a in accounts if not st[a]["reserved"] and not st[a]["exhausted"] and st[a]["used_pct"] is not None]
            if avail:
                low = min(st[a]["used_pct"] for a in avail)
                return Choice(CLAUDE, f"Claude has headroom (lowest available account weekly quota {low:.0f}%)", facts)
            return Choice(CLAUDE, "Claude weekly quota unreadable (null); staying on claude per pool criteria", facts)
    else:
        known = [p for p in pcts.values() if p is not None]
        full = bool(accounts) and len(known) == len(accounts) and min(known) >= SWITCH_PCT
        if claude_has_account is False:
            want = "all Claude accounts cooling down"
        elif full:
            want = f"every Claude account weekly quota >= {SWITCH_PCT:.0f}% (lowest {min(known):.0f}%)"
        else:
            low = min((p if p is not None else 0.0) for p in pcts.values()) if pcts else None
            why = (f"Claude has headroom (lowest account weekly quota {low:.0f}%)" if low is not None and known
                   else "Claude weekly quota unreadable; assuming headroom")
            return Choice(CLAUDE, why, facts)

    ok, note = codex_ready()
    if not ok:
        return Choice(CLAUDE, f"{want}, but codex is not ready ({note}); staying on claude", facts)
    return Choice(CODEX, f"{want} → codex", facts)
