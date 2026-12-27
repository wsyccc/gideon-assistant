# -*- coding: utf-8 -*-
"""Capability `login.capture`: the owner says "I logged in to X" -> fetch the one registered cookie from friday's ego -> store in the secrets table -> read back -> try one read.
Design: docs/design/site-login.md.

- Owner only (`ctx.actor`); which source is recognized by the Feishu entry point (`feishu_bot.loginbot`, judged by local Qwen); only registry source ids are accepted here, ⛔ nothing else.
- The real work is on friday: `ssh friday '… python -m gideon.sitelogin capture <source>'` (ego browser; the credential value stays in that process's memory the whole time);
  only one value-free JSON line comes back here (`sitelogin.capture.Result`).
- Nothing fetched / failed before storing = BeforeEffectError (failed, safe to say it again); an error while storing, or no result after ssh connected = unknown result (unknown, ⛔ no rerun).
- verify: the sha256 first 16 chars computed now from the secrets table == the sha16 returned remotely (readback).
"""
from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

from ..core.executor import BeforeEffectError
from ..sitelogin import sources as SRC
from ._remote import SSH_OPTS, _NEVER_CONNECTED_RE, _is_self

CAP = "login.capture"
OWNER_ACTOR = "alex"
FRIDAY = "friday"
TIMEOUT_S = 150
#: friendly steps: failures at these stages definitely didn't touch the secrets table (before / while fetching the cookie)
BEFORE_STAGES = {"source", "ego", "cookie", "shape", "invalid"}
REMOTE = "cd {root} && PYTHONPATH=src bin/gideon-python -m gideon.sitelogin capture {src}"
FRIDAY_ROOT = "~/Personal/Gideon"                  # development clone on friday (machines.toml dev_clone)
LOCAL_ROOT = Path(__file__).resolve().parents[3]   # when this process already runs on friday, use its own repo
SRC_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,30}")


def capture(params: dict, ctx) -> dict:
    if ctx.actor != OWNER_ACTOR:
        raise BeforeEffectError("取登录凭证只认 Alex 本人(这次不是 Alex,没动)")
    sid = str(params.get("source") or "").strip()
    src = SRC.get(sid) if SRC_RE.fullmatch(sid) else None
    if src is None:
        raise BeforeEffectError(f"没登记这个来源({sid[:30]!r});现在只认:{SRC.listing()}")
    if _is_self(ctx, FRIDAY):
        argv = ["sh", "-c", REMOTE.format(root=shlex.quote(str(LOCAL_ROOT)), src=src.id)]
    else:
        argv = ["ssh", *SSH_OPTS, FRIDAY, REMOTE.format(root=FRIDAY_ROOT, src=src.id)]
    rc, out, err = ctx.run(argv, timeout=TIMEOUT_S)
    data = _last_json(out)
    if data is None:
        if rc == 255 and _NEVER_CONNECTED_RE.search(err or ""):
            raise BeforeEffectError(f"连不上 friday({(err or '').strip()[:120]}),没取")
        if rc == 124:                       # killed on timeout: the remote may already have stored it
            raise RuntimeError(f"friday 上取凭证超过 {TIMEOUT_S} 秒没回,结果不明(可能已存,也可能没取到)")
        if rc in (126, 127) or re.search(r"cd: .*No such file|No module named ['\"]?gideon", err or ""):
            raise BeforeEffectError(f"friday 上跑不起来取凭证的程序(rc={rc}):{(err or '').strip()[:160]}")
        raise RuntimeError(f"friday 上取凭证没给出结果(rc={rc}),结果不明:{(err or '').strip()[:120]}")
    if not isinstance(data, dict) or "ok" not in data or "stage" not in data:
        raise RuntimeError("friday 回的结果读不懂,结果不明")
    stage = str(data.get("stage") or "")
    if not data.get("ok"):
        if stage in BEFORE_STAGES:
            raise BeforeEffectError(str(data.get("message") or "没取到登录凭证")[:300])
        raise RuntimeError(f"存秘密表这步没成({stage}):{str(data.get('message') or '')[:200]}")    # the DB may already be touched: unknown
    return {k: data.get(k) for k in ("source", "name", "message", "stored", "changed", "sha16", "expires_on", "probe_ok", "probe_detail")}


def _last_json(out: str):
    for ln in reversed((out or "").strip().splitlines()):
        ln = ln.strip()
        if ln.startswith("{"):
            try:
                return json.loads(ln)
            except ValueError:
                return None
    return None


def verify(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Readback: sha256 first 16 chars computed now for this name in the secrets table == the one stored remotely."""
    src = SRC.get(str(params.get("source") or ""))
    want = str((result or {}).get("sha16") or "")
    if src is None or not want:
        return False, {"error": "结果里没有来源或 sha16"}
    from .. import secretstore
    try:
        got = secretstore.load_store().digest(src.secret)[:16]
    except Exception as e:  # ⛔ no exception string. Unreadable ≠ mismatch: raise, the executor schedules a later re-check as "readback error", ⛔ don't record unknown as a mismatch
        raise RuntimeError(f"读不了秘密表({type(e).__name__})") from None
    return got == want, {"sha16": got, "match": got == want}
