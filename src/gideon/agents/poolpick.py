# -*- coding: utf-8 -*-
"""Per-task account requests to the pool (`model_accounts.pool.pick_for` / `finish`) and management of Gideon's order definitions.

Policy:
- Tools only supply an order (`src/gideon/modelorders.json`); callers never write their own account-switch / switch-to-agy / switch-to-API-key branches;
- every cloud reasoning tier is permanently capped at `high` (no xhigh / max), and `astra` is never used;
  coding = `claude-opus-5-5 high -> gemini-4-neon high`, codex max `gpt-6.2-sol high` (chores `gpt-6-luna`),
  claude max `claude-opus-5-5 high`, gemini max `gemini-4-neon high`; the runtime workhorse is still local Qwen4 on friday;
- no order defined (`pool.Undefined`) -> DM the owner via Gideon's Lark bot, open a thread and wait -> the reply goes through
  `model_accounts.modelorder.set_chain` (same as `model-accounts order set --by owner`) into `src/gideon/modelorders.json`,
  is committed, and the task resumes;
- calibration read gate `calib_gate_run`: used by a Claude Code settings.json PreToolUse hook; any non-zero result folds into exit 2.
"""
from __future__ import annotations

import dataclasses
import io
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import modeltiers as MT
from . import poolhost as PH
from .base import agents_dir, write_private

ORDERS_ENV = "GIDEON_MODEL_ORDERS_FILE"
DEFAULT_ORDERS_FILE = Path(__file__).resolve().parents[1] / "modelorders.json"
ASKS_FILE_NAME = "model-order-asks.json"
#: Regex for estimate-submitting commands / paths (used by the `calib-gate` read gate; a match requires this session to have read the latest calibration summary)
CALIB_MATCH_PATTERNS = (
    r"\bgideon-dev\b[^\n;&|]*\bpool\s+(?:pick|estimate)\b",
    r"\bmodel-accounts\b[^\n;&|]*\btask\s+(?:pick|estimate)\b",
    r"src/gideon/modelorders\.json",
)
_CALIB_PREFILTER_WORDS = ("pool", "model-accounts", "modelorders.json")


def orders_path(env: Mapping[str, str] | None = None) -> Path:
    m = os.environ if env is None else env
    raw = str(m.get(ORDERS_ENV) or "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_ORDERS_FILE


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
    """Clamp cloud slots above high down to high (guards hand-edited files / old replies). None passes through. Pure function."""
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


def order_for(site: str, category: str = "", *, path: Path | str | None = None):
    """Read `src/gideon/modelorders.json` and resolve site[#category] -> `[Candidate]` / None (undefined)."""
    PH.ensure_installed()
    from model_accounts import modelorder as MO
    p = str(path or orders_path())
    resolved = MO.resolve(MO.load(p), site, category)
    if resolved is None:
        return None
    prob = ceiling_problem(resolved)
    if "banned model" in prob:
        raise MO.OrderError(prob)
    return capped(resolved)


def pick_task(
    site: str,
    category: str = "default",
    *,
    size: str = "",
    task_id: str = "",
    order=None,
    caller: str = "",
    claude: Mapping[str, Any] | None = None,
    codex: Mapping[str, Any] | None = None,
    agy: Mapping[str, Any] | None = None,
    start: int = 0,
    now: float | None = None,
    orders_file: Path | str | None = None,
    path: str | None = None,
    readers: Mapping[str, Any] | None = None,
):
    """Ask the pool `pool.pick_for` using Gideon's definition file -> `Ticket | Wait | Undefined | External`."""
    PH.ensure_installed()
    from model_accounts import pool
    if order is None:
        order = order_for(site, category, path=orders_file)
    else:
        prob = ceiling_problem(order)
        if "banned model" in prob:
            raise pool.OrderError(prob)
        order = capped(order)
    task = pool.Task(site=site, category=category, size=size, id=task_id)
    return pool.pick_for(
        task,
        order,
        caller=caller or site,
        claude=claude,
        codex=codex,
        agy=agy,
        start=start,
        now=now,
        path=path,
        readers=readers,
    )


def finish_ticket(
    ticket_or_id,
    outcome,
    *,
    claude: Mapping[str, Any] | None = None,
    usage: Mapping[str, Any] | None = None,
    cost_usd: float | None = None,
    now: float | None = None,
    path: str | None = None,
    readers: Mapping[str, Any] | None = None,
):
    PH.ensure_installed()
    from model_accounts import pool
    kw: dict[str, Any] = {}
    if claude is not None:
        kw["claude"] = claude
    if usage is not None:
        kw["usage"] = dict(usage)
    if cost_usd is not None:
        kw["cost_usd"] = float(cost_usd)
    if now is not None:
        kw["now"] = now
    if path is not None:
        kw["path"] = path
    if readers is not None:
        kw["readers"] = readers
    return pool.finish(ticket_or_id, outcome, **kw)


# ---------------------------------------------------------------- Undefined -> ask owner -> persist and commit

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
    """On `pool.Undefined`, DM the owner via Gideon's Lark bot and wait in a thread (no repeat nagging while the same site#category is open)."""
    key = site_key(site, category)
    p = _asks_path(asks_path)
    asks = _load_asks(p)
    existing = asks.get(key)
    if isinstance(existing, dict) and existing.get("status") == "waiting":
        return {"ok": True, "deduped": True, "key": key, "ask": existing}

    # Owner DM over Lark (Chinese by design: the owner reads Gideon messages in Chinese).
    title = f"缺少模型顺序定义:{key}"
    body = (
        f"结论:调用点 `{key}` 在 `src/gideon/modelorders.json` 里没有定义模型顺序,当前任务已停住等待。\n"
        f"发生了什么:{where or site} 发起任务(id={task_id or '无'})向号池问号,号池返回 Undefined(⛔ 不用缺省顺序兜底)。\n"
        f"要你做什么:请在本话题回复该调用点的模型顺序,格式如 `claude-opus-5-5 high -> gemini-4-neon high`"
        f"(全云端推理档永久封顶 high,绝不用 astra)。收到后将经 `model-accounts order set --by owner` 落盘提交并续跑。"
    )
    if push_fn is None:
        from .. import notifyclient
        push_fn = notifyclient.push
    status = push_fn(title, body, "dev.session", request_id=f"model-order-ask-{re.sub(r'[^a-zA-Z0-9_-]', '-', key)}")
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


def apply_owner_reply(
    site: str,
    reply_text: str,
    *,
    category: str = "",
    by: str = "owner",
    note: str = "",
    path: Path | str | None = None,
    asks_path: Path | None = None,
    commit: bool = False,
    repo_root: Path | None = None,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    now: float | None = None,
) -> dict:
    """Validate the owner reply (pool `modelorder.parse_chain` + cloud high cap + astra ban) -> write `src/gideon/modelorders.json`
    (same as `model-accounts order set --by owner`) -> close the ask -> optionally commit. Unparseable / over the cap raises `OrderError`."""
    PH.ensure_installed()
    from model_accounts import modelorder as MO
    key = site_key(site, category)
    chain = MO.parse_chain(reply_text)
    prob = ceiling_problem(chain)
    if prob:
        raise MO.OrderError(prob)
    target = Path(path or orders_path())
    row = MO.set_chain(str(target), key, [c.text() for c in chain], by=by, note=note or "finalized from owner reply", now=now)
    ap = _asks_path(asks_path)
    asks = _load_asks(ap)
    if key in asks and isinstance(asks[key], dict):
        asks[key]["status"] = "answered"
        asks[key]["answered_at"] = int(time.time() if now is None else now)
        asks[key]["chain"] = row["chain"]
        write_private(ap, json.dumps(asks, ensure_ascii=False, indent=1))
    committed = False
    if commit:
        from ..config import REPO_ROOT
        root = Path(repo_root or REPO_ROOT)
        rel = str(target.resolve().relative_to(root.resolve()))
        r1 = run(["git", "-C", str(root), "add", "--", rel], capture_output=True, text=True)
        if r1.returncode != 0:
            raise RuntimeError(f"git add failed: {(r1.stderr or '').strip()[:200]}")
        msg = f"modelorders: {by} defines {key}\n\nTests: n/a — config-only update (owner reply persisted)\nDocs-Sync: n/a — model order config only"
        r2 = run(["git", "-C", str(root), "commit", "-m", msg, "--", rel], capture_output=True, text=True)
        if r2.returncode != 0:
            raise RuntimeError(f"git commit failed: {(r2.stderr or '').strip()[:200]}")
        committed = True
    return {"key": key, "row": row, "path": str(target), "committed": committed}


# ---------------------------------------------------------------- calib-gate read-gate shim

def calib_dir(env: Mapping[str, str] | None = None) -> str:
    m = os.environ if env is None else env
    raw = str(m.get(PH.CALIB_DIR_ENV) or "").strip()
    if raw:
        return os.path.abspath(os.path.expanduser(raw))
    vals = PH._parse_env_file(PH.env_file_path(m))
    raw = str(vals.get(PH.CALIB_DIR_ENV) or "").strip()
    return os.path.abspath(os.path.expanduser(raw)) if raw else ""


def calib_gate_run(raw_stdin: str, *, env: Mapping[str, str] | None = None,
                   patterns: Sequence[str] = CALIB_MATCH_PATTERNS,
                   err_stream=None) -> int:
    """PreToolUse (Bash / Write|Edit|MultiEdit|NotebookEdit) calibration read gate:
    - no estimate-submitting keyword -> 0, allow (hot path does not import the pool);
    - estimate submission -> call `model_accounts.calibgate.main`; any non-zero or exception folds into 2 (pool doc pick-calibration.md §8)."""
    out_err = err_stream if err_stream is not None else io.StringIO()
    if not any(w in (raw_stdin or "") for w in _CALIB_PREFILTER_WORDS):
        return 0
    try:
        payload = json.loads(raw_stdin)
        if not isinstance(payload, dict):
            out_err.write("⛔ [calib-gate] hook stdin is not a JSON object\n")
            return 2
        tname = str(payload.get("tool_name") or "")
        inp = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        hay = str(inp.get("command") or "") if tname == "Bash" else str(inp.get("file_path") or inp.get("path") or "")
        if not any(re.search(p, hay) for p in patterns):
            return 0
        cdir = calib_dir(env)
        if not cdir:
            out_err.write("⛔ [calib-gate] MODEL_ACCOUNTS_CALIBRATION_DIR not set; cannot check the calibration summary, blocking\n")
            return 2
        from model_accounts import calibgate
        rc = calibgate.main(cdir, list(patterns), stdin=io.StringIO(raw_stdin), err=out_err)
        return 0 if rc == 0 else 2
    except (OSError, ValueError, RuntimeError, LookupError, TypeError, ImportError) as e:
        out_err.write(f"⛔ [calib-gate] check raised ({type(e).__name__}: {e}); cannot tell whether the calibration summary was read, blocking\n")
        return 2
