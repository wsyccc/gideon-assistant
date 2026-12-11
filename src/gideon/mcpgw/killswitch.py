# -*- coding: utf-8 -*-
"""One-tap Lark kill switch for the public MCP entry. Design: docs/design/public-mcp.md (Monitoring and kill switch).

- Capability `mcpgw.kill` (write, server): write the kill flag -> readback = re-read the flag from disk + the local gateway
  answers 403 on `/mcp` right now (gateway not running = connection refused, also counts as closed, recorded honestly as
  serving=false; 401 / 200 etc. = gateway did not honor the flag -> unknown).
- Card: the system bot DMs Alex one "kill public entry" button, value = {"mcpgw": "kill"}. There is NO "resume" on the card:
  reopening to the internet requires `bin/gideon-mcp resume` on the server (probe first); the phone can only close, never open.
- Button rules live in code: only Alex is accepted; every click gets a new request_id (closing is idempotent, repeated
  clicks just rewrite the flag). Never reuse an old request_id - otherwise "close -> CLI resume -> click the same card again"
  would be treated as a replay by the executor and return the old receipt without actually closing.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import threading
import time
import uuid
from pathlib import Path

from .state import State, write_private

CAP_ID = "mcpgw.kill"
SUPERSEDED_MARK = "superseded-by-resume"
BUTTON = {"mcpgw": "kill"}
NOTIFY_CATEGORY = "netsec.risk"
ALERT_FALLBACK_CATEGORY = "mcpgw.alert"   # Fallback push when a gateway alert card definitely was not sent (one Feishu message; Bark only if Feishu is fully down)
ALERT_BARK_CATEGORY = "mcpgw.alert.bark"   # Fallback when the card failed before sending (Feishu itself unusable): Bark only
INFLIGHT_FILE = "mcpgw_kill_state.json"     # Under the Feishu bot state dir: {pending, seen}
_INFLIGHT_LOCK = threading.Lock()
SEEN_CAP = 200
_CARD_LOCK = threading.Lock()                  # Serializes card patches (new click vs background recovery)
_CARD_TS: dict = {}                            # message_id -> click order (time, seq) of the last result written to the card (persisted as card_ts in the state file)
_SEQ_LOCK = threading.Lock()
_LAST_SEQ = 0
MS_NS = 10**6


def _next_seq() -> int:
    """Click receive order: local nanoseconds, strictly increasing within the process (two clicks in the same ms stay ordered; wall clock only grows across restarts)."""
    global _LAST_SEQ
    with _SEQ_LOCK:
        _LAST_SEQ = max(_LAST_SEQ + 1, time.time_ns())
        return _LAST_SEQ


def click_ns(event_ms: int, local_ns: int) -> int:
    """Click time (ns). Feishu create_time has only ms resolution: use the **last nanosecond of that ms** -
    any resume in the same ms (whatever the real order) is treated as before the click => the click still closes (closing is the
    safe direction; cost: a click that truly preceded a same-ms resume closes again, and Alex just resumes again).
    Never use the start of the ms: a click after a same-ms resume would then look older and not close.
    Capped at the local callback receive time (a fast Feishu clock cannot make an old click override a later resume)."""
    return min(int(event_ms) * MS_NS + MS_NS - 1, local_ns) if event_ms else local_ns


def _ms(sec: float) -> int:
    """Seconds -> millisecond bucket (floor; tolerates int/1000 float error). Legacy sub-ms timestamps land in the same bucket."""
    return math.floor(float(sec) * 1000 + 1e-6)


def _order(v) -> tuple[int, int, int]:
    """card_ts value -> (click ms bucket, non-success?, receive seq). New format {"ms","bad","seq"};
    legacy formats (float seconds / [seconds, ...]) are floored to the ms bucket, missing fields = 0."""
    if isinstance(v, dict):
        return int(v.get("ms") or 0), int(v.get("bad") or 0), int(v.get("seq") or 0)
    if isinstance(v, (list, tuple)):
        return _ms(v[0]), (int(v[1]) if len(v) == 3 else 0), int(v[-1]) if len(v) > 1 else 0
    return _ms(v), 0, 0


# ---------- Capability ----------

def local_base(cfg: dict) -> str:
    s = cfg["server"]
    return f"http://{s['bind']}:{int(s['port'])}"


NOT_LISTENING, UNREACHABLE = 0, -1


def _http(base: str, timeout: float = 4.0) -> int:
    """-> HTTP status; NOT_LISTENING = connection refused (nobody on the port, definitely not running);
    UNREACHABLE = timeout / reset / other error (the gateway may still be serving; must NOT count as closed)."""
    import urllib.error
    import urllib.request
    r = urllib.request.Request(base + "/mcp", data=b"{}", method="POST", headers={"Content-Type": "application/json"})
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # Ignore http_proxy: a 403 from a proxy is not the gateway's
    try:
        with direct.open(r, timeout=timeout) as resp:  # base = local gateway LAN address (bind from config)
            return int(resp.status)
    except urllib.error.HTTPError as e:
        return int(e.code)
    except urllib.error.URLError as e:
        return NOT_LISTENING if isinstance(e.reason, ConnectionRefusedError) else UNREACHABLE
    except ConnectionRefusedError:
        return NOT_LISTENING
    except OSError:
        return UNREACHABLE


def local_status(cfg: dict, req=None) -> int:
    """Status of the local gateway for an unauthorized POST /mcp right now; 0 = connection refused (not running); -1 = undetermined (timeout / reset)."""
    return int((req or _http)(local_base(cfg)))


def _deps(ctx):
    """Tests inject fake state / config / request via ctx; production uses real files and real HTTP."""
    from . import server as S
    st = getattr(ctx, "mcpgw_state", None) or State()
    cfg = getattr(ctx, "mcpgw_cfg", None) or S.load_config()
    return st, cfg, getattr(ctx, "mcpgw_req", None)


def kill(params: dict, ctx) -> dict:
    """if_not_resumed_since (ns, optional): used by restart recovery - if anyone resumed after that, do not close (BeforeEffectError -> failed, card says so)."""
    st, cfg, req = _deps(ctx)
    since = params.get("if_not_resumed_since")
    if not st.set_kill(True, unless_resumed_after=int(since) if since else None):
        from ..core.executor import BeforeEffectError
        raise BeforeEffectError(SUPERSEDED_MARK + ": the entry was resumed on the server after this click; not closing, per the newer decision")
    st.audit(ev="kill_on", via=str(getattr(ctx, "principal", ""))[:60], **({"recover_since": int(since)} if since else {}))
    return {"killed": st.killed(), "http": local_status(cfg, req)}


def verify_kill(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Re-read from disk with a fresh State + hit the gateway again: flag present, and gateway answers 403 or refuses the connection (definitely not listening); timeout / reset = unconfirmed."""
    st, cfg, req = _deps(ctx)
    killed, code = State(st.root).killed(), local_status(cfg, req)
    return killed and code in (403, NOT_LISTENING), {"killed": killed, "http": code, "serving": code > 0}


# ---------- Card (Lark card text is read by Alex on the phone: Chinese by design; feishu_bot tests assert on it) ----------

def _card(title: str, template: str, lines: list[str]) -> dict:
    els = [{"tag": "div", "text": {"tag": "lark_md", "content": ln[:1500] or " "}} for ln in lines]
    els.append({"tag": "action", "actions": [
        {"tag": "button", "type": "danger", "text": {"tag": "plain_text", "content": "🛑 关闭公网入口"}, "value": dict(BUTTON)}]})
    els.append({"tag": "note", "elements": [{"tag": "plain_text", "content":
                "关闭后一切请求(含已授权的 Grok / Muse)立即 403。重新开放要在 server 上 bin/gideon-mcp resume(先 probe)。"}]})
    # Cards with buttons must use the legacy structure (schema 2.0 rejects action; verified)
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": title[:60]}, "template": template}, "elements": els}


def kill_card(summary: str = "") -> dict:
    return _card("公网 MCP 入口:一键关闭", "red", [summary or "需要时点下面的按钮,立刻关掉 gideon.home.example/mcp。"])


def result_card(status: str, evidence: dict | None, message: str = "") -> dict:
    ev = evidence or {}
    if status == "succeeded":
        how = "网关回 403" if ev.get("serving") else "网关此刻没在跑(连接被拒),旗已写好,起来也是 403"
        return _card("✅ 公网入口已关闭", "green", [f"读回:熔断旗在;{how}。"])
    if SUPERSEDED_MARK in (message or ""):
        return _card("公网入口没有再关(已被恢复覆盖)", "grey", ["这次点击之后入口已在 server 上 resume,按更新的决定没有再关;要关请再点一次。"])
    head = ("⚠️ 关闭结果不明(可再点一次,关是幂等的)", "yellow") if status == "unknown" else ("❌ 关闭失败", "red")
    return _card(head[0], head[1], [f"状态 {status};读回 {ev or '无'}。{message}".strip(),
                                    "兜底:ssh server 跑 bin/gideon-mcp kill,再到 NPM 停用 gideon.home.example。"])


def _rid(message_id: str, now) -> str:
    """A new request_id per click / per recovery run: ms + random suffix (two callbacks in the same ms do not collide on receipts)."""
    return f"mcpgw-kill:{message_id or 'nomid'}:{int(now() * 1000)}:{uuid.uuid4().hex[:8]}"


def _load_state(path: Path) -> dict:
    """{"pending": {request_id: {...}}, "seen": {event_id: ts}}; no file = empty; unreadable / corrupt -> raise
    (treating it as empty and writing back would overwrite other unfinished kills)."""
    try:
        d = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        d = {}
    return {"pending": dict(d.get("pending") or {}), "seen": dict(d.get("seen") or {}), "card_ts": dict(d.get("card_ts") or {})}


def _update(path: Path, fn):
    """Under the lock: read -> fn(d) -> one atomic write (pending and seen live in one file and one write, never half-recorded). Returns fn's result."""
    with _INFLIGHT_LOCK:
        d = _load_state(path)
        r = fn(d)
        if r is False:                               # Decided not to change (e.g. duplicate delivery): do not write, so a write failure is not mistaken for a new click
            return r
        d["seen"] = dict(list(d["seen"].items())[-SEEN_CAP:])
        d["card_ts"] = dict(list(d["card_ts"].items())[-SEEN_CAP:])
        write_private(path, json.dumps(d, ensure_ascii=False))
        return r


def _safe_update(path: Path | None, fn, what: str):
    if path is None:
        return None
    try:
        return _update(path, fn)
    except Exception as e:
        print(f"mcpgw: {what} failed {type(e).__name__}", file=sys.stderr)
        return None


def _clear_if_patched(path: Path | None, key: str, message_id: str, card: dict, patch, click_ts: float = 0.0,
                      seq: int = 0, ok_result: bool = True) -> None:
    """Patch the card; only when patched (or there is no card) remove the in-flight marker - otherwise keep it and retry on next restart.
    Multiple clicks on the same card (incl. restart recovery): only a **later click's** result may overwrite an earlier one (_CARD_TS, recorded only
    on successful patch); an earlier task finishing late never overwrites a newer result. The whole thing runs under _CARD_LOCK, no check/patch gap.
    Order = (click time, non-success?, receive seq): Feishu click times have only ms resolution, so the true order of two same-ms clicks is unknown
    (delivery may reorder them) => within the same ms a **not-closed / undetermined result wins** and a success card cannot override it - better that Alex
    sees "not closed" and clicks again than a false "closed" (closing is the safe direction); same-ms results of equal kind fall back to receive order."""
    me = (_ms(click_ts), 0 if ok_result else 1, int(seq))
    neg = (-1, 0, 0)
    with _CARD_LOCK:
        last = _CARD_TS.get(message_id, neg)
        if path is not None and message_id:          # Ordering is persisted too (survives restart)
            try:
                v = _load_state(path)["card_ts"].get(message_id)
                last = max(last, _order(v) if v is not None else neg)
            except Exception:
                pass
        if message_id and me < last:
            ok = True                                # A later click already wrote a result: do not patch, still remove the marker
        else:
            ok = (patch(message_id, card) is not False) if (patch and message_id) else True
            if ok and message_id:
                _CARD_TS[message_id] = me

        def done(d):
            d["pending"].pop(key, None)
            v = d["card_ts"].get(message_id)
            if message_id and me >= (_order(v) if v is not None else neg):
                d["card_ts"][message_id] = {"ms": me[0], "bad": me[1], "seq": me[2]}
            return True
        if ok:
            _safe_update(path, done, "remove marker")


def _job(message_id: str, run, patch, inflight: Path | None, key: str, rid: str, click_ts: float = 0.0,
         params: dict | None = None, seq: int = 0):
    def job() -> None:
        try:
            out = run(rid, params or {})
            rec = getattr(out, "receipt", None)
            card = result_card(out.status, getattr(rec, "verify", None) if rec else None, out.message or "")
            ok_result = out.status == "succeeded"
        except Exception as e:  # Executor not built / raised: the flag may not be written; the card says so and the button stays
            card = result_card("unknown", None, f"执行异常 {type(e).__name__};可再点一次,急的话 ssh 跑 kill")
            ok_result = False
        _clear_if_patched(inflight, key, message_id, card, patch, click_ts=click_ts, seq=seq, ok_result=ok_result)
    job.urgent = True
    return job


def handle_action(value: dict, *, is_owner: bool, message_id: str, run, patch=None, now=time.time,
                  inflight: Path | None = None, event_id: str = "", event_ms: int = 0):
    """Button callback -> (callback response dict, job or None). run(request_id, params) -> executor Outcome.
    Toast texts are shown to Alex in Lark (Chinese by design).
    job.urgent = True: the listener runs it on its own thread immediately; never queue it into the single-thread pool shared with chat / model calls
    (a stuck predecessor would keep the entry open). run builds its own executor (Store is thread-bound, cannot reuse the pool's).
    inflight (state file): before replying, one atomic write records "in progress" + dedups event_id (Feishu redelivery: first one wins); removed once the result card is patched.
    Process dies midway -> on listener restart `recover` re-closes with the click time (does not close if resumed after the click, see recover)."""
    if value.get("mcpgw") != "kill":
        return {"toast": {"type": "warning", "content": "不认识的按钮"}}, None
    if not is_owner:
        return {"toast": {"type": "error", "content": "无权限:只有 Alex 能关公网入口"}}, None
    # Take the click time once and use the same value for the record and the params; prefer the Feishu event header create_time (real click time, ms),
    # so a late-delivered old click is not treated as newer than a later resume; otherwise use the local receive time. Rounding rule: see click_ns
    local_ns = time.time_ns() if now is time.time else int(now() * 1e9)
    t_ns = click_ns(event_ms, local_ns)
    t = t_ns / 1e9
    # Click ms used for card ordering: take the Feishu create_time ms bucket directly (NOT the t above capped by local receive time - two same-ms clicks
    # would be capped to different values and bypass "same-ms non-success wins"); without an event time use the local ms.
    # Also capped at the local ms: a fast Feishu clock must not leave a "future" order that shadows results of later real clicks.
    order_s = min(int(event_ms) if event_ms else local_ns // MS_NS, local_ns // MS_NS) / 1000
    seq = _next_seq()
    rid = _rid(message_id, lambda: t)

    def admit(d):
        if event_id and event_id in d["seen"]:
            return False
        if event_id:
            d["seen"][event_id] = int(t)
        d["pending"][rid] = {"message_id": message_id, "ts": t, "ts_ns": t_ns, "order_s": order_s, "seq": seq}
        return True
    admitted = _safe_update(inflight, admit, "record in-flight")
    if admitted is False:
        return {"toast": {"type": "info", "content": "这次点击已经处理过了"}}, None
    job = _job(message_id, run, patch, None if admitted is None else inflight, rid, rid, click_ts=order_s,
               params={"if_not_resumed_since": t_ns}, seq=seq)
    if admitted is None and inflight is not None:    # In-flight record failed: do not reply first and run async (nobody would know if the process died); close now, then reply
        job()
        return {"toast": {"type": "info", "content": "已执行关闭,结果见卡片"}}, None
    # Do not swap the card in the reply: the urgent thread may PATCH the result card first, and a later "running" card in the reply would overwrite it
    # Button clicks also carry the click time: if someone resumes while the task is queued / the thread falls back to the pool, it does not close
    return {"toast": {"type": "info", "content": "正在关闭公网入口…"}}, job


def recover(inflight: Path, *, run, patch=None, now=time.time) -> int:
    """Called at listener startup (background thread, does not block the long connection): clicks whose result never landed after the reply are re-closed with a **new** request_id,
    with if_not_resumed_since = click time: if someone resumed after the click -> do not close (check and flag write are atomic under kill.lock, no check-then-write gap),
    and the card says "superseded by resume"; otherwise close and read back. Results of clicks older than a resume, or of cards already patched by a newer click since startup, never overwrite newer results.
    No budget, no dropping old entries (every entry must reach a result). -> number processed."""
    n = 0
    for key, e in sorted(_load_state(inflight)["pending"].items(),
                         key=lambda kv: (float((kv[1] or {}).get("ts") or 0), int((kv[1] or {}).get("seq") or 0))):
        e = e or {}
        mid, ts = str(e.get("message_id") or ""), float(e.get("ts") or 0)
        _job(mid, run, patch, inflight, key, _rid(mid, now) + ":recover", click_ts=float(e.get("order_s") or ts),
             params={"if_not_resumed_since": int(e.get("ts_ns") or ts * 1e9)}, seq=int(e.get("seq") or 0))()
        n += 1
    return n


# ---------- Sending cards ----------

def alex_target():
    """-> (Feishu client, Alex's receive target). Reads config only, sends nothing."""
    from .. import notifycat, notifyfeishu as NF
    from ..config import registry
    table = notifycat.load()
    cat = table.categories[NOTIFY_CATEGORY]
    bot = table.bots[cat.bot]
    return NF.default_fs_for(bot), NF.targets_for(cat, bot, registry(), only=("alex",))[0]


def send_card(card: dict, key: str, *, real: bool = False, prepared=None) -> str:
    """System bot DMs Alex -> message_id. In a dev session (GIDEON_DISPATCH_SESSION) nothing is sent without real; returns "".
    prepared = a pre-fetched alex_target() (for callers that must distinguish "failed before sending" from "failed while sending")."""
    from ..core.executor import DISPATCH_SESSION_ENV
    if os.environ.get(DISPATCH_SESSION_ENV) and not real:
        print("dry-run (dev session does not send Lark cards):", card["header"]["title"]["content"])
        return ""
    fs, t = prepared or alex_target()
    return fs.send_card(t.receive_id, card, key=key, id_type=t.id_type).get("message_id") or ""


def card_key(prefix: str, text: str, bucket_s: int = 600, now=time.time) -> str:
    return f"{prefix}:{hashlib.sha256(text.encode()).hexdigest()[:16]}:{int(now() // bucket_s)}"
