# -*- coding: utf-8 -*-
"""Gideon's pool call sites (which job uses which model groups) and "order missing, ask the owner" (picking / settlement belong entirely to the pool).

Policy:
- tools only supply an order (business preference); which account, switching and retiring are decided by the pool (`poolflow`'s `flow_start` /
  `flow_report`; this module never picks accounts, settles, or records in-flight tickets);
- model names and reasoning tiers have one source of truth = the tier table (`modeltiers`, `gideon.model_tier` on the NAS); this module only holds
  the structure (`SITE_TIERS`: call site → which groups), the order table is generated on read and never stored separately in the repo;
- parsing / validation / normalization of orders belong to the pool's `order_show` (inline orders, `poolclient.order_show`); Gideon only adds its own rules:
  every cloud reasoning tier permanently capped at `high` (no xhigh / max), `astra` never used, claude ahead of gemini inside the Claude-first window (`enginepref`);
- no order defined (pool `order_show` rc 78 = a call site in code missing from `SITE_TIERS`) → DM the owner via Gideon's Lark bot and stop,
  never substitute another order;
- calibration read gate `calib_gate_run`: for a Claude Code settings.json PreToolUse hook; starts the pool-delivered hook shim (judged by the pool MCP
  `calib_gate`), any non-zero result folds into exit 2.
"""
from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import enginepref as EP
from . import modeltiers as MT
from . import poolclient as PC
from ..hostid import machine_name as _machine_name
from .base import agents_dir, write_private

LOG = logging.getLogger(__name__)

ASKS_FILE_NAME = "model-order-asks.json"
#: How long before the same still-unregistered call site is asked again (once registered it never gets here; a rollback must not be deduped forever)
ASK_AGAIN_S = 24 * 3600
#: Regex for estimate-submitting commands / paths (used by the `calib-gate` read gate; a match requires this session to have read the latest calibration summary)
CALIB_MATCH_PATTERNS = (
    r"\bgideon-dev\b[^\n;&|]*\bpool\s+(?:pick|estimate)\b",
    r"\bmodel-accounts\b[^\n;&|]*\btask\s+(?:pick|estimate)\b",
)
_CALIB_PREFILTER_WORDS = ("pool", "model-accounts")


class OrderError(ValueError):
    """Unreadable model / syntax the pool rejects / business-rule violation (the message is shown to the owner)."""


@dataclasses.dataclass(frozen=True)
class Entry:
    """One slot of an order: `"<model> <effort>[ [tier,…]]"` (as normalized by the pool)."""
    model: str
    effort: str
    tiers: str = ""                   # raw `[subscription,paid]` tail (with brackets); empty = the pool's per-vendor default

    def text(self) -> str:
        return f"{self.model} {self.effort}" + (f" {self.tiers}" if self.tiers else "")


def parse_entry(text: str) -> Entry:
    """One pool-normalized slot string → Entry (the pool already accepted the model; just split the three parts)."""
    raw = str(text or "").strip()
    tiers = ""
    m = re.search(r"\[[^\]]*\]\s*$", raw)
    if m:
        tiers, raw = m.group(0).strip(), raw[:m.start()].strip()
    words = raw.split()
    if len(words) < 2:
        raise OrderError(f"{text!r} must be written as '<model> <effort>'")
    return Entry(model=" ".join(words[:-1]), effort=words[-1].lower(), tiers=tiers)


def ceiling_problem(chain: Sequence[Any]) -> str:
    """Check a list of slots (`Candidate` or strings) for violations of the cloud high cap or the astra ban. Empty string = compliant. Pure function."""
    bad_eff: list[str] = []
    bad_mod: list[str] = []
    for c in chain or ():
        model = getattr(c, "model", None)
        effort = getattr(c, "effort", None)
        if model is None:
            parts = str(c).strip().split()
            model = parts[0] if parts else ""
            effort = parts[1] if len(parts) > 1 else ""
        ms = str(model or "").strip().lower()
        es = str(effort or "").strip().lower()
        if ms.startswith("local:"):
            continue
        if MT.check_cloud_model_allowed(ms):
            bad_mod.append(c.text() if hasattr(c, "text") else str(c))
        if es in MT.ABOVE_CLOUD_CEILING or ms.endswith(("-xhigh", "-max")):
            bad_eff.append(c.text() if hasattr(c, "text") else str(c))
    msgs: list[str] = []
    if bad_mod:
        msgs.append(f"banned model (never astra): {' / '.join(bad_mod)}")
    if bad_eff:
        msgs.append(f"cloud reasoning tiers are permanently capped at {MT.CLOUD_EFFORT_CEILING}; over the cap: {' / '.join(bad_eff)}")
    return ";".join(msgs)


def capped(order):
    """Clamp cloud slots above high down to high (guards old values in the DB). None passes through. Pure function."""
    if not order:
        return order
    out = []
    for c in order:
        if str(c.model).lower().startswith("local:"):
            out.append(c)
            continue
        eff = MT.cap_cloud_effort(c.effort, backend="cloud")
        mod = MT.cap_cloud_model_suffix(c.model)
        if eff != c.effort or mod != c.model:
            out.append(dataclasses.replace(c, model=mod, effort=eff))
        else:
            out.append(c)
    return out




def _claude_before_gemini(order, now: float | None = None):
    """Inside the Claude-first window (`enginepref`) move claude slots that come after gemini in front of the first gemini;
    the original order returns once the window ends. Pure function."""
    if not order or not EP.claude_first(now):
        return order
    ig = next((i for i, c in enumerate(order) if "gemini" in str(c.model).lower()), None)
    if ig is None:
        return order
    move = [i for i in range(ig + 1, len(order)) if "claude" in str(order[i].model).lower()]
    if not move:
        return order
    move_set = set(move)
    return [*order[:ig], *(order[i] for i in move), *(order[i] for i in range(ig, len(order)) if i not in move_set)]


#: Pool call site → which model groups it uses (order = the pool's picking order). Structure only; model names / tiers are read from the tier table.
#: Only call sites that really request accounts by order (dispatch / ask = `gideon/dispatch`, one-off Claude = `gideon/claude`);
#: codex / agy accounts go through `pick_family` or carry their own order; engine order: see `model-panel.md`.
SITE_TIERS: dict[str, tuple[str, ...]] = {
    "gideon/claude": ("claude.default",), "gideon/claude#dev": ("claude.dev", "agy.dev"),
    "gideon/claude#review": ("claude.review",), "gideon/claude#doctor": ("claude.doctor",),
    "gideon/dispatch": ("claude.dev", "agy.dev"), "gideon/dispatch#bug": ("claude.dev", "agy.dev"),
    "gideon/dispatch#code": ("claude.dev", "agy.dev"), "gideon/dispatch#feature": ("claude.dev", "agy.dev"),
    "gideon/dispatch#claude": ("claude.dev",), "gideon/dispatch#ops": ("claude.dev",),
}


def load_table() -> dict:
    """Pool call-site definitions (`{version, sites}`), generated each time from the tier table's current models. Sites with no readable model are left out."""
    from .modeltiers import tiers
    from .poolagy import entry
    current = tiers().table()
    sites = {}
    for key, names in SITE_TIERS.items():
        chain = [entry(t.model, t.effort) for n in names if (t := current.get(n)) is not None and t.model]
        if chain:
            sites[key] = {"chain": chain}
    return {"version": 1, "sites": sites}


#: Short cache of the pool's answer per order content + site + category (asking on every model call is wasteful); new content → new key, never a stale order
ORDER_MEMO_TTL_S = 300.0
_ORDER_MEMO: dict[tuple, tuple[float, list[str] | None]] = {}


def _show(table: dict, site: str, category: str) -> list[str] | None:
    key = (hashlib.sha256(json.dumps(table, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16], site, category)
    hit = _ORDER_MEMO.get(key)
    if hit is not None and time.monotonic() < hit[0]:
        return hit[1]
    chain = PC.order_show(table, site, category)           # the pool parses / validates / normalizes; unreachable → PoolUnreachable propagates (never guess)
    _ORDER_MEMO[key] = (time.monotonic() + ORDER_MEMO_TTL_S, chain)
    return chain


def order_for(site: str, category: str = "", *, table: dict | None = None, now: float | None = None):
    """site[#category] → `[Entry]` / None (undefined). `table` is generated by default (`load_table`; a given one is used as is, for tests).
    Parsed by the pool's `order_show`; Gideon's rules on top: cap at high, ban astra (`OrderError`), claude before gemini inside the Claude-first window.
    A registered site with no readable model (neither DB nor local snapshot) → `OrderError` (don't bother the owner as if "undefined").
    Pool unreachable → raises `poolclient.PoolUnreachable` (callers treat it as "no account for now")."""
    if table is None:
        table = load_table()
        key = site_key(site, category)
        row = key if key in SITE_TIERS else site
        if row in SITE_TIERS and row not in table["sites"]:
            raise OrderError(f"no readable model for {row} (NAS unreadable and no local snapshot, or tier {', '.join(SITE_TIERS[row])} has no model name)")
    chain = _show(table, site, category)
    if chain is None:
        return None
    entries = [parse_entry(t) for t in chain]
    prob = ceiling_problem(entries)
    if "banned model" in prob:
        raise OrderError(prob)
    return _claude_before_gemini(capped(entries), now=now)


# ---------------------------------------------------------------- Undefined → ask owner
def _asks_path(path: Path | None = None) -> Path:
    return path or (agents_dir() / ASKS_FILE_NAME)


def _load_asks(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return d if isinstance(d, dict) else {}


def site_key(site: str, category: str = "") -> str:
    return f"{site}#{category}" if category else site


def ask_owner_for_order(
    site: str,
    category: str = "",
    *,
    task_id: str = "",
    where: str = "",
    asks_path: Path | None = None,
    push_fn: Callable[..., str] | None = None,
    now: Callable[[], float] = time.time,
) -> dict:
    """When the pool's `order_show` reports no order, DM the owner via Gideon's Lark bot and wait in a thread (no repeat nagging while the same site#category is open)."""
    key = site_key(site, category)
    p = _asks_path(asks_path)
    asks = _load_asks(p)
    existing = asks.get(key)
    if isinstance(existing, dict) and existing.get("status") == "waiting" \
            and now() - float(existing.get("asked_at") or 0) < ASK_AGAIN_S:
        return {"ok": True, "deduped": True, "key": key, "ask": existing}

    # Owner DM over Lark (Chinese by design: the owner reads Gideon messages in Chinese).
    title = f"缺少模型顺序定义:{key}"
    body = (
        f"结论:调用点 `{key}` 还没登记用哪组模型,当前任务已停住等待。\n"
        f"发生了什么:{where or site} 发起任务(id={task_id or '无'})向号池问号,号池说没定义(⛔ 不用缺省顺序兜底)。\n"
        f"要你做什么:回一句它该跟哪一档走(日常 / 审稿 / 写代码 / 纠错);开发会话把它登记进 `poolpick.SITE_TIERS` 后续跑。"
        f"模型名与顺序仍在模型面板里改。"
    )
    if push_fn is None:
        from .. import notifyclient
        push_fn = notifyclient.push
    status = push_fn(title, body, "dev.session", request_id=f"model-order-ask-{re.sub(r'[^a-zA-Z0-9_-]', '-', key)}-{int(now() // ASK_AGAIN_S)}")
    rec = {
        "key": key,
        "site": site,
        "category": category,
        "task_id": task_id,
        "where": where or site,
        "status": "waiting",
        "notify_status": status,
        "asked_at": int(now()),
    }
    asks[key] = rec
    write_private(p, json.dumps(asks, ensure_ascii=False, indent=1))
    return {"ok": status == "succeeded", "deduped": False, "key": key, "ask": rec}


# ---------------------------------------------------------------- calib-gate read-gate shim


#: Pool-delivered hook shim (`calibgate.hook`: digests locally which summary was read → the pool MCP `calib_gate` decides); Gideon only starts it, never imports or copies the rules
#: (pool docs/integration/mcp.md §7). Other machines have it in `~/.model-accounts/shim/src` (fleet-push), friday uses the pool's own checkout.
SHIM_SRC_ENV = "GIDEON_POOL_SHIM_SRC"
SHIM_SRC_CANDIDATES = ("~/.model-accounts/shim/src", "~/.model-accounts/checkout/src")
HOOK_PROC_TIMEOUT_S = 45.0   # the shim blocks after HOOK_TIMEOUT_S itself; this only covers it hanging
_HOOK_SNIPPET = "import sys; from model_accounts import calibgate as G; sys.exit(G.hook(sys.argv[1:]))"


def shim_src(env: Mapping[str, str] | None = None) -> str:
    """The pool shim's src dir (containing `model_accounts/calibgate.py`); if the env var is set only it counts, else try the candidates; "" if not found."""
    m = os.environ if env is None else env
    forced = str(m.get(SHIM_SRC_ENV) or "").strip()
    for c in ([forced] if forced else list(SHIM_SRC_CANDIDATES)):
        path = os.path.abspath(os.path.expanduser(c))
        if os.path.isfile(os.path.join(path, "model_accounts", "calibgate.py")):
            return path
    return ""


def calib_gate_run(raw_stdin: str, *, env: Mapping[str, str] | None = None,
                   patterns: Sequence[str] = CALIB_MATCH_PATTERNS,
                   err_stream=None, runner: Callable[..., Any] | None = None) -> int:
    """PreToolUse (Bash / Write / Edit / MultiEdit / NotebookEdit) calibration read gate:
    - no estimate-submitting keyword → 0, allow (hot path starts no subprocess);
    - otherwise start the pool shim's hook (stdin = raw hook input); the pool decides: not an estimate / latest summary fully read → 0;
      everything else (pool unreachable, shim missing, bad digest, timeout, exception) folds into 2."""
    out_err = err_stream if err_stream is not None else io.StringIO()
    if not any(w in (raw_stdin or "") for w in _CALIB_PREFILTER_WORDS):
        return 0
    try:
        src = shim_src(env)
        if not src:
            out_err.write(f"⛔ [calib-gate] pool hook shim not found (set {SHIM_SRC_ENV}, or let the pool's fleet-push deliver the shim to "
                          "~/.model-accounts/shim/src); cannot tell whether the calibration summary was read, blocking\n")
            return 2
        argv = [sys.executable, "-c", _HOOK_SNIPPET, "--mcp-url", PC.endpoint(), "--key-file", str(PC.key_file()),
                "--machine", _machine_name()]
        for pat in patterns:
            argv += ["--match", pat]
        child_env = dict(os.environ if env is None else env)
        child_env["PYTHONPATH"] = src
        res = (runner or subprocess.run)(argv, input=raw_stdin, capture_output=True, text=True, env=child_env,
                                         timeout=HOOK_PROC_TIMEOUT_S, check=False)
        if res.stderr:
            out_err.write(res.stderr if res.stderr.endswith("\n") else res.stderr + "\n")
        return 0 if res.returncode == 0 else 2
    except subprocess.TimeoutExpired:
        out_err.write(f"⛔ [calib-gate] pool hook did not finish within {HOOK_PROC_TIMEOUT_S:.0f}s, blocking (resubmit once the pool is back)\n")
        return 2
    except (OSError, ValueError, RuntimeError, LookupError, TypeError, ImportError) as e:
        out_err.write(f"⛔ [calib-gate] check raised ({type(e).__name__}: {e}); cannot tell whether the calibration summary was read, blocking\n")
        return 2
