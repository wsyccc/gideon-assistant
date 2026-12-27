# -*- coding: utf-8 -*-
"""Engine order preference (a business preference): which provider goes first for which work, decided by Alex (replaces the date segments of the old `retire.py`).


Division of labour: **Gideon handles only "preference", the pool handles "accounts"** -- this only answers "who goes first among the same engines" (window, order);
⛔ no account tables / retirement dates / cooldowns / who is usable; whether a provider's account is retired or a whole family has a usable one is the pool's job (`poolclient.family_usable`),
picking and switching go through `flow_start` / `flow_report`. Preference data is in `config/engine_prefs.toml` (env `GIDEON_ENGINE_PREFS` swaps the file, for tests);
the criteria live only here, call sites ⛔ must not keep their own dates / order.

- `claude_first(now)`: true inside the Claude priority window (before `[claude_first].until`), false afterwards automatically;
- `claude_before_agy(chain, now)`: inside the window, move a claude listed after agy ahead of it;
- `dev_order(ops, now)`: engine order for dispatch / ask sessions on auto (`[dev_auto]` / `[dev_ops]`);
- `review_chain()`: engine order for code review (dev-review), `[dev_review].chain`, permanently codex → claude → agy,
  ignores the Claude priority window (unchanged after it ends) and ⛔ doesn't affect other calls (`runner.REVIEW_CHAIN` for high-tier draft review / deals analysis as before).
Strict readers `load()` / `claude_first_until()`: missing / broken file or unknown engine name → `EnginePrefError` (used by `bin/gideon-dev` / tests);
the runtime criteria (`claude_first` / `claude_before_agy` / `dev_order`) **degrade instead of raising**: unreadable preference = no Claude priority window + built-in steady order, with a WARNING
(one typo must not stop every model call / the whole dispatch queue / doctor; ⛔ never silently use a wrong order -- the log speaks up, broken files are locked by `load()` tests).
"""
from __future__ import annotations

import logging
import os
import time
import tomllib
from datetime import datetime
from pathlib import Path

LOG = logging.getLogger(__name__)
ENV = "GIDEON_ENGINE_PREFS"
#: built-in steady order used at runtime when the preference file is unreadable (matches steady in the repo config; ⛔ fallback only, not a source of preference)
FALLBACK = {"auto": ("agy", "codex", "claude"), "ops": ("agy", "claude"), "review": ("codex", "claude", "agy")}
ENGINES = frozenset({"claude", "codex", "agy"})


class EnginePrefError(ValueError):
    """Preference file missing / broken / invalid content."""


def path() -> Path:
    raw = os.environ.get(ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    from ..config import REPO_ROOT
    return REPO_ROOT / "config" / "engine_prefs.toml"


def _order(table: dict, key: str, where: str, *, allow_codex: bool) -> tuple[str, ...]:
    raw = table.get(key)
    if not isinstance(raw, list) or not raw or not all(isinstance(x, str) for x in raw):
        raise EnginePrefError(f"{where}.{key} must be a list of engine names, e.g. [\"agy\", \"claude\"]")
    names = tuple(raw)
    bad = [x for x in names if x not in ENGINES or (x == "codex" and not allow_codex)]
    if bad or len(set(names)) != len(names):
        raise EnginePrefError(f"{where}.{key} has unknown / duplicate / disallowed engines: {bad or list(names)}"
                              + (" (ops: codex has no --agent, not accepted)" if "codex" in names and not allow_codex else ""))
    return names


def _read(p: Path | None) -> dict:
    f = p or path()
    try:
        return tomllib.loads(f.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise EnginePrefError(f"cannot read engine preferences ({f}): {type(e).__name__}: {str(e)[:120]}") from e


def _window(d: dict) -> float:
    """Validate / parse only the Claude priority window (`claude_first_until` and chain ordering depend on this section only, ⛔ a typo in the dispatch order section must not stall every model call site)."""
    sect = d.get("claude_first")
    if sect is None:
        return 0.0                                       # no window written = no Claude priority window
    until = sect.get("until") if isinstance(sect, dict) else None
    if until is None and isinstance(sect, dict):
        return 0.0
    if isinstance(until, datetime) and until.tzinfo is not None:
        return until.timestamp()
    raise EnginePrefError("[claude_first].until must be a time with a timezone offset, e.g. 2027-01-01T00:00:00-07:00")


def _review(d: dict) -> tuple[str, ...]:
    """`[dev_review].chain`: absent = built-in order; if present it must be valid with claude before agy (`runner.active_chain` moves claude ahead of agy inside the Claude priority window,
    so an order with agy first would change with the window, ⛔ not accepted)."""
    t = d.get("dev_review")
    if t is None:
        return FALLBACK["review"]
    if not isinstance(t, dict):
        raise EnginePrefError("[dev_review] must be a section: chain = [\"codex\", \"claude\", \"agy\"]")
    names = _order(t, "chain", "dev_review", allow_codex=True)
    if "agy" in names and "claude" in names and names.index("agy") < names.index("claude"):
        raise EnginePrefError("[dev_review].chain must list claude before agy (inside the window the runner moves claude ahead, so agy first would vary with the window)")
    return names


def load_review(p: Path | None = None) -> tuple[str, ...]:
    """Strict reader: code review order (reads / validates only `[dev_review]`, ⛔ not affected by typos in the dispatch order sections)."""
    return _review(_read(p))


def load(p: Path | None = None) -> dict:
    """Read and validate preferences → `{until, auto: {claude_first, steady}, ops: {...}}` (read each time, small file; call sites don't cache)."""
    d = _read(p)
    out: dict = {"until": _window(d)}
    for key, where, codex in (("auto", "dev_auto", True), ("ops", "dev_ops", False)):
        t = d.get(where)
        if not isinstance(t, dict):
            raise EnginePrefError(f"missing section [{where}]")
        out[key] = {"claude_first": _order(t, "claude_first", where, allow_codex=codex),
                    "steady": _order(t, "steady", where, allow_codex=codex)}
    return out


def claude_first_until() -> float:
    return _window(_read(None))


def claude_first(now: float | None = None) -> bool:
    """True inside the Claude priority window; false at and after its end (back to the steady order). The only source of the date = `config/engine_prefs.toml`; unreadable → false, with a warning."""
    try:
        until = claude_first_until()
    except EnginePrefError as e:
        LOG.warning("cannot read engine preferences, assuming no Claude priority window: %s", e)
        return False
    return (time.time() if now is None else now) < until


def claude_before_agy(chain: tuple[str, ...], now: float | None = None) -> tuple[str, ...]:
    """Inside the window, move a `claude` listed after `agy` ahead of `agy` (e.g. codex→agy→claude → codex→claude→agy);
    the original chain returns after the window. Unchanged if the chain lacks both agy and claude, or claude is already before agy."""
    if not claude_first(now) or "agy" not in chain or "claude" not in chain:
        return chain
    ia, ic = chain.index("agy"), chain.index("claude")
    if ic < ia:
        return chain
    rest = [x for x in chain if x != "claude"]
    rest.insert(rest.index("agy"), "claude")
    return tuple(rest)


def dev_order(*, ops: bool = False, now: float | None = None) -> tuple[str, ...]:
    """Engine order for dispatch / ask sessions on auto: `claude_first` inside the window, `steady` outside; unreadable → built-in steady order with a warning (queue keeps going)."""
    try:
        prefs = load()
    except EnginePrefError as e:
        LOG.warning("cannot read engine preferences, dispatch order uses the built-in steady %s: %s", FALLBACK["ops" if ops else "auto"], e)
        return FALLBACK["ops" if ops else "auto"]
    t = time.time() if now is None else now
    pick = prefs["ops" if ops else "auto"]
    return pick["claude_first"] if t < prefs["until"] else pick["steady"]


def review_chain() -> tuple[str, ...]:
    """Engine order for code review (dev-review): `[dev_review].chain` (permanent, ⛔ doesn't follow the Claude priority window); unreadable → built-in codex → claude → agy with a warning."""
    try:
        return load_review()
    except EnginePrefError as e:
        LOG.warning("cannot read engine preferences, code review order uses the built-in %s: %s", FALLBACK["review"], e)
        return FALLBACK["review"]
