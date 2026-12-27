# -*- coding: utf-8 -*-
""""Run one tool call" within a turn of the butler conversation (formerly run_tc / report inside `agent.handle`).

One small function per kind of tool, `run_tool` dispatches in order; results are appended to `turn.msgs` as `role=tool` messages and recorded in `turn.calls`.
Write capabilities go only through the executor (request_id = source message id + params hash); side effects and read-back are in the executor, ⛔ never rerun here.
"""
from __future__ import annotations

import hashlib
import json

from .. import usagecards as UC
from . import capcatalog as CAT
from . import expertask as EA
from . import mailguard as MG
from . import toolpick as TP
from .slim import slim_tool_result
from .toolloop import call_key, malformed_tool_name
from .tools import cap_id
from .turnstate import Turn

# Chinese by design: tool descriptions and tool-result messages here feed the model that replies to the family.
GAP_TOOL = "report_capability_gap"       # capability-gap learning: record a gap when the butler can't do something; storage and dedup in feishu_bot/gaps.py
GAP_SPEC = {"type": "function", "function": {
    "name": GAP_TOOL,
    "description": "[gideon/gap] 工具里没有的事:记下能力缺口(给 Alex 评估要不要加这个能力)。只记录,不会做这件事。",
    "parameters": {"type": "object", "properties": {
        "question": {"type": "string", "description": "用户想办的事,一句话"},
        "missing": {"type": "string", "description": "缺什么能力 / 数据(如「读 Lark 联系人头像并看图」)"}},
        "required": ["question", "missing"], "additionalProperties": False}}}

#: capabilities whose draft Alex must see and confirm before execution: model chat entries let them through only with an executor wrapped to "hold for confirmation"
#: (the Feishu bot's ConfirmGate, holds_writes=True); entries that call the executor directly such as `gideon ask` always refuse.
OWNER_CONFIRM_CAPS = frozenset({"gmail.send_reply", "gmail.send", "school.klasso_reply"})
OWNER_CONFIRM_MESSAGE = "这个操作要先把草稿给 Alex 看、等他确认才执行,这里没有确认环节:请在飞书话题里让 Elsa 起草,他回「做」才发。"

#: usage card gate: the model calls a write capability whose card isn't in context yet → don't execute, return the card first
CARD_FIRST = "read_card_first"
CARD_FIRST_MESSAGE = "这个能力你还没读过使用卡,这次没有执行。先读下面的卡,按卡核对参数 / 前置步骤后再调一次。"

#: hint appended to the tool result when a calendar read fails temporarily (timeout / cannot connect / 5xx): the model once replied to a read timeout with
#: "I'll create it once the source recovers" -- nothing would honour that. Write capabilities dedup by themselves and, if unreadable, queue retries at 1/5/10/15/20 min (max 5) and reply to the thread.
CALENDAR_READ_FAILED_HINT = ("读日历这次超时 / 没连上,是暂时的。⛔ 别只回「等会儿再建 / 等数据源缓过来」:用户要的是建 / 改 / 删日历,"
                             "就按用户给的内容直接调对应的写能力(calendar.create_event 等,它自己会先查重);它读不到时会自动排队按 1/5/10/15/20 分钟"
                             "重试、最多 5 次,成功(附读回的时间)或都失败都会回这个话题。⛔ 以写能力这次返回的结果为准说话:返回 pending / 已排队才说「已排队重试,"
                             "结果会回这里」;待确认就说待确认、被拒绝 / 没排上就如实说。只是查日程(没要求写)才如实说这次没读到。")

SCHOOL_CACHE_CAP = "school.cache_search"
SCHOOL_LIVE_CAPS = ("school.exs_search", "school.klasso_search")
HIGH_CAPS = (SCHOOL_CACHE_CAP, "school.routine", "school.day_status", "school.calendar_snapshot") + SCHOOL_LIVE_CAPS   # high-priority sources (teacher messages / portal / school calendar)

CACHE_BYPASS_MESSAGE = ("家长刚表示缓存里的答案不对 / 过时 / 有更新:本轮已跳过缓存。请直接用 school__exs_search / school__klasso_search "
                        "实时查门户 / Klasso(英文关键词),据实时结果回答;实时结果会自动更新缓存。⛔ 不要再调缓存。")


def request_id_for(message_id: str, cap: str, args: dict, normalized_hash: str | None = None) -> str:
    """Prefer the hash of normalized params (「明天」 and "2026-10-18" are the same thing); raw params only if they can't be normalized."""
    basis = normalized_hash or json.dumps({"c": cap, "a": args}, sort_keys=True, ensure_ascii=False)
    return f"{message_id}-{hashlib.sha256(basis.encode()).hexdigest()[:16]}"


def calendar_read_hint(reg, cid: str, result: dict) -> str:
    """A read-only calendar capability failed for a temporary reason → hint text; otherwise '' (decided by code, not the model)."""
    cap = reg.capability(cid)
    if cap is None or cap.kind != "read" or not cid.startswith("calendar.") or result.get("status") != "failed":
        return ""
    from ..core.writeretry import classify_read_error
    text = f"{result.get('message') or ''} {(result.get('receipt') or {}).get('error') or ''}"
    return CALENDAR_READ_FAILED_HINT if classify_read_error(text) else ""


def live_ok(cid: str, result: dict) -> bool:
    """Whether a live school query was **really live**: a successful klasso_search may still fall back to the old cache (refresh=false / refresh failed), check refreshed;
    a successful exs_search means the portal was fetched (failure to fetch raises instead)."""
    if cid not in SCHOOL_LIVE_CAPS or result.get("status") != "succeeded":
        return False
    res = (result.get("receipt") or {}).get("result") or {}
    if cid != "school.klasso_search":
        return res.get("ok") is True
    if res.get("refreshed") is not True:
        return False
    hits = res.get("results") or []
    # the search runs over merged old+new cache: a matching item not re-read by this refresh (possibly the disputed old answer) isn't live-verified; no match = not found live either
    return all(h.get("live") is True for h in hits)


def load_args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    a = json.loads(raw or "{}")
    if not isinstance(a, dict):
        raise ValueError("参数不是对象")
    return a


def _args_or_empty(raw) -> dict:
    try:
        return load_args(raw)
    except (json.JSONDecodeError, ValueError, TypeError):
        return {}


def report_gap(turn: Turn, question: str, missing: str) -> dict:
    """Record a capability gap; first compare with the capability catalog and "look before judging"."""
    hits = CAT.asks_stored_credential(question, missing) or (CAT.gap_hit(question, missing) if not turn.tried else [])
    if hits:       # catalog comparison: matches an existing data source → no gap, send back to look first; asking for stored credentials = always rejected
        return {"status": "rejected", "message": CAT.hit_message(hits)}
    if turn.read_tools and not turn.tried and not turn.challenged:       # look before judging: gap reported without trying any tool → send back once to look first
        turn.challenged = True
        return {"status": "rejected", "message": "先查再判:你还没用任何现有工具 / 只读工具(证据文件、只读命令)尝试过。"
                "先调用它们查;查过仍确实做不到再报缺口。"}
    try:
        r = turn.gap_reporter(question, missing)
    except Exception as e:  # failing to record a gap must not take down the turn
        return {"status": "failed", "message": f"缺口没记上({type(e).__name__})"}
    turn.gap = turn.gap or r
    return {"status": "recorded", **r, "message": "已记下缺口,会请 Alex 评估。你只需告诉用户这个暂时不会、已记下,⛔ 不要承诺何时能做。"}


def _answer(turn: Turn, tc: dict, content: str) -> None:
    turn.msgs.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content": content})


def _as_json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _list_all(turn: Turn, tc: dict) -> None:
    """Fallback: list all capabilities, then every tool is available."""
    if not turn.expanded:
        turn.expanded = True
        have = {t["function"]["name"] for t in turn.tools}
        turn.tools.extend(t for t in turn.all_tools if t["function"]["name"] not in have)
    turn.calls.append({"capability": TP.LIST_ALL_TOOL, "args": "{}", "status": "ok"})
    _answer(turn, tc, _as_json({"status": "ok", "content": TP.list_all(turn.reg, turn.req.hidden_caps)}))


def _detail(turn: Turn, tc: dict, raw, arg_str: str) -> None:
    """Catalog detail: read-only, doesn't count as "tried an existing tool"."""
    turn.calls.append({"capability": CAT.DETAIL_TOOL, "args": arg_str, "status": "ok"})
    _answer(turn, tc, _as_json({"status": "ok", "content": CAT.detail_tool(_args_or_empty(raw))}))


def _read_tool(turn: Turn, tc: dict, name: str, raw, arg_str: str) -> None:
    """Read-only tools (evidence files / read-only commands): not through the executor, the allowlist is inside the tool."""
    a = _args_or_empty(raw)
    result = turn.read_tools[name](a)
    turn.tried = True
    if result.get("status") == "ok":
        turn.sources.append(MG.evidence(a, str(result.get("content", ""))))
    if result.get("status") == "ok" and name != "knowledge_search":
        turn.seen.append(str(result.get("content", "")))
    turn.calls.append({"capability": name, "args": arg_str, "status": result.get("status"),
                       "has_content": bool(str(result.get("content") or "").strip())})   # evidence criterion for system threads
    _answer(turn, tc, slim_tool_result(result))


def _ask_expert(turn: Turn, tc: dict, raw, arg_str: str) -> None:
    a = _args_or_empty(raw)
    result = turn.expert_asker(str(a.get("expert") or ""), str(a.get("question") or turn.req.prompt))
    turn.tried = True
    if result.get("status") == "ok":
        turn.seen.append(str(result.get("content", "")))
    turn.calls.append({"capability": EA.TOOL, "args": arg_str, "status": result.get("status")})
    _answer(turn, tc, slim_tool_result(result))


def _gap(turn: Turn, tc: dict, raw, arg_str: str) -> None:
    a = _args_or_empty(raw)
    result = report_gap(turn, str(a.get("question") or turn.req.prompt), str(a.get("missing") or ""))
    turn.calls.append({"capability": GAP_TOOL, "args": arg_str, "status": result["status"]})
    _answer(turn, tc, _as_json(result))


def _execute(turn: Turn, cid: str, args: dict, rid: str | None) -> dict:
    """Run a capability through the executor (email addresses pass mailguard first; pinned / no-read ones are the bot wrapper's job)."""
    req, ex = turn.req, turn.req.executor
    refuse = note = ""
    if cid in MG.CAPS and cid not in getattr(ex, "read_pin", {}) and cid not in getattr(ex, "read_deny", {}):
        args, refuse, note = MG.check(cid, args, turn.sources)
    if refuse:
        return {"status": "rejected", "message": refuse}
    out = ex.execute(cid, args, principal_kind=req.principal_kind, principal_id=req.principal_id, request_id=rid)
    result = out.as_dict()
    if out.receipt:
        result["receipt"] = {"status": out.receipt.status, "result": out.receipt.result, "replayed": out.receipt.replayed}
        if result.get("status") == "succeeded":
            turn.sources.append(MG.evidence(args, out.receipt.result))
    if note:
        result["note"] = note
    return result


def _noted(turn: Turn, cid: str, result: dict) -> None:
    """What this turn has looked up: cache / live / high-priority sources (used by later gates)."""
    turn.tried = True
    if turn.req.persona is None and (hint := calendar_read_hint(turn.reg, cid, result)):      # the hint tells it to call write capabilities, not given to the read-only tier
        result["hint"] = hint
    turn.cache_used = turn.cache_used or (cid == SCHOOL_CACHE_CAP and result.get("status") == "succeeded")
    ok_live = live_ok(cid, result)
    turn.live_checked = turn.live_checked or ok_live
    turn.exs_live = turn.exs_live or (ok_live and cid == "school.exs_search")
    if result.get("status") == "succeeded" and cid in HIGH_CAPS:
        res = (result.get("receipt") or {}).get("result") or {}
        turn.high_seen = turn.high_seen or ("results" not in res or bool(res.get("results")))      # searched but no hit = no basis


def _capability(turn: Turn, tc: dict, cid: str, raw, arg_str: str) -> None:
    """Registered capability: read the card → executor (write capabilities with request_id) → result back to the model."""
    req, reg = turn.req, turn.reg
    card = ""                          # read capability, first call, not carded at start: attach the card to the result
    rid = None
    try:
        args = load_args(raw)
        if cid in req.owner_confirm and not getattr(req.executor, "holds_writes", False):
            raise PermissionError(OWNER_CONFIRM_MESSAGE)
    except (json.JSONDecodeError, ValueError, TypeError) as e:
        result = {"status": "rejected", "message": f"参数不是合法 JSON:{e}"}
    except PermissionError as e:
        result = {"status": "rejected", "message": str(e)}
    else:
        cap = reg.capability(cid)
        card = (UC.card_text(cid) or UC.fallback_text(cap)) if cap is not None and cid not in turn.carded else ""
        if card:
            turn.shown.add(cid)
        if card and cap.kind == "write":             # write capability without having read the card: ⛔ don't execute, give the card first so it checks params and calls again
            turn.gated.add(call_key(tc))
            turn.calls.append({"capability": cid, "args": arg_str, "status": CARD_FIRST})
            _answer(turn, tc, _as_json({"status": CARD_FIRST, "message": CARD_FIRST_MESSAGE, "card": card}))
            return
        rid = (request_id_for(req.message_id, cid, args, req.executor.normalized_hash(cid, args))
               if cap and cap.kind == "write" else None)
        result = _execute(turn, cid, args, rid)
    _noted(turn, cid, result)
    entry = {"capability": cid, "args": arg_str, "status": result.get("status"), "result": result}   # result: used by conversation memory to archive tool results
    if result.get("pending") is True and (res_rid := (result.get("receipt") or {}).get("request_id") or rid):
        entry["task"] = res_rid        # queued task id: exit gate gateway/promise checks "queued" claims with it
    turn.calls.append(entry)
    _answer(turn, tc, slim_tool_result({"usage_card": f"{UC.MARK}(第一次用这个能力,读结果前先看卡)\n{card}", **result} if card else result))


HIDDEN_MESSAGE = "这一轮不能用这个能力,没有执行。要卖东西:请 Alex 在 Elsa 私聊发照片和一句卖多少加币。"


def run_tool(turn: Turn, tc: dict) -> None:
    """Run one tool call (allowlist / catalog / read-only / expert / gap / capability), append the result to the messages."""
    fn = tc.get("function") or {}
    name = fn.get("name", "")
    cid = cap_id(name)
    raw = fn.get("arguments")
    arg_str = raw if isinstance(raw, str) else json.dumps(raw or {}, ensure_ascii=False)
    persona = turn.req.persona
    if persona and cid not in persona.allow:           # read-only tier: nothing off the list runs (catalog tools / invented capabilities too)
        turn.calls.append({"capability": cid, "args": arg_str, "status": "denied"})
        _answer(turn, tc, _as_json({"status": "rejected", "message": persona.denied}))
    elif cid in turn.req.hidden_caps:                   # capability hidden this turn (name visible in catalog text): a forced call doesn't run or hold for confirmation
        turn.calls.append({"capability": cid, "args": arg_str, "status": "denied"})
        _answer(turn, tc, _as_json({"status": "rejected", "message": HIDDEN_MESSAGE}))
    elif name == TP.LIST_ALL_TOOL:
        _list_all(turn, tc)
    elif name == CAT.DETAIL_TOOL:
        _detail(turn, tc, raw, arg_str)
    elif name in turn.read_tools:
        _read_tool(turn, tc, name, raw, arg_str)
    elif turn.expert_asker and name == EA.TOOL:          # ask an expert (read-only)
        _ask_expert(turn, tc, raw, arg_str)
    elif turn.gap_reporter and name == GAP_TOOL:
        _gap(turn, tc, raw, arg_str)
    elif cid == SCHOOL_CACHE_CAP and turn.req.cache_bypass:           # cache judged wrong / stale: don't run, force a live query
        turn.calls.append({"capability": cid, "args": arg_str, "status": "bypassed"})
        _answer(turn, tc, _as_json({"status": "bypassed", "message": CACHE_BYPASS_MESSAGE}))
    else:
        if turn.gap_reporter and turn.reg.capability(cid) is None and not malformed_tool_name(str(name or "")):   # calling a nonexistent tool = a gap (and counts as tried); empty / truncated names don't
            turn.tried = True
            report_gap(turn, turn.user_q or turn.req.prompt, f"(模型想调用不存在的工具 {name})")
        _capability(turn, tc, cid, raw, arg_str)
