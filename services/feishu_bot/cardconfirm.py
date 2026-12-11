# -*- coding: utf-8 -*-
"""Card buttons for pending-confirmation actions: "✅ 确认执行" (confirm) and "❌ 取消" (cancel). Replying "做" ("do") as text still works (same pending store in bot.py).

All rules live in code:
- Button value carries the pending id (pid), topic key and request_id; only the owner or whoever started this pending action may press it. Anyone else gets a no-permission notice (pending untouched).
- Confirm: first "claim" the pending entry under the lock (delete from pending.json + record pid in cards_done.json), then execute; on double-clicks only the first claims it,
  the rest see cards_done and get "already handled". Execution itself is also idempotent via the executor's request_id.
- Expiry (ttl = 30 min) disables the buttons with a notice; the card is updated to done / unknown / failed / cancelled / expired, and result cards carry no buttons.
- The callback must answer within 3 s: on confirm, return a "running" card first and hand the real execution to a job (listener puts it on a single-thread pool that owns the Store); when done, PATCH the card with the read-back result.
"""
from __future__ import annotations

import hashlib
import json
import threading

LOCK = threading.Lock()
DONE_CAP = 300
OWNER_ACTOR = "alex"
KEEP_ARG_CHARS = 120


def pending_id(src: str, items: list) -> str:
    blob = json.dumps(items, sort_keys=True, ensure_ascii=False)
    return "pc-" + hashlib.sha256((src + blob).encode()).hexdigest()[:20]


FULL_ARGS = ("body",)                                    # Reply-draft body: full text, whole line
VERBATIM_ARGS = FULL_ARGS + ("to", "subject", "in_reply_to", "teacher")   # Never truncated; shown verbatim as plain text (not rendered as Markdown, so links / asterisks stay intact)


def _fields(args: dict) -> list:
    out = []
    for k, v in (args or {}).items():
        val = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        if k in VERBATIM_ARGS:
            out.append({"is_short": k not in FULL_ARGS, "text": {"tag": "plain_text", "content": f"{k}:\n{val}"}})
        else:
            out.append({"is_short": True, "text": {"tag": "lark_md", "content": f"**{k}**\n{val[:KEEP_ARG_CHARS]}"}})
    return out


def _header(title: str, template: str) -> dict:
    return {"title": {"tag": "plain_text", "content": title[:60]}, "template": template}


def _card(header: dict, elements: list) -> dict:
    return {"config": {"wide_screen_mode": True, "update_multi": True}, "header": header, "elements": elements}


def _cap_title(reg, cid: str) -> str:
    cap = reg.capability(cid)
    return cap.title if cap else cid


def _items_elements(reg, items: list) -> list:
    els = []
    for i, h in enumerate(items, 1):
        els.append({"tag": "div", "text": {"tag": "lark_md", "content": f"**{i}. {_cap_title(reg, h['cap'])}**({h['cap']})"}})
        f = _fields(h["args"])
        if f:
            els.append({"tag": "div", "fields": f})
    return els


# User-facing card text, buttons and toasts below are Chinese by design (read by the family).
SUMMARY_MAX = 1500          # Max summary chars that fit on the card; longer ones are sent by the bot as full text first and the card shows SUMMARY_SEE_ABOVE (never truncate)
SUMMARY_SEE_ABOVE = "说明比较长,上一条已经完整发了;这里只列要做的操作。"
SUMMARY_PARTIAL = "说明比较长,上一条分段发的时候有一段没确认送到,可能不全;要做的操作都完整列在这里。"


def pending_card(reg, entry: dict, *, key: str, summary: str = "") -> dict:
    """Title says in plain words what will happen + key arguments + two buttons. summary is placed verbatim (caller guarantees <= SUMMARY_MAX)."""
    items, pid = entry["items"], entry["pid"]
    titles = "、".join(_cap_title(reg, h["cap"]) for h in items)
    base = {"pid": pid, "key": key, "rid": entry.get("rid", "")}
    els = []
    if summary:
        els.append({"tag": "div", "text": {"tag": "lark_md", "content": summary}})
    els += _items_elements(reg, items)
    els.append({"tag": "action", "actions": [
        {"tag": "button", "type": "primary", "text": {"tag": "plain_text", "content": "✅ 确认执行"},
         "value": {**base, "act": "confirm"}},
        {"tag": "button", "type": "danger", "text": {"tag": "plain_text", "content": "❌ 取消"},
         "value": {**base, "act": "cancel"}}]})
    els.append({"tag": "note", "elements": [{"tag": "plain_text", "content": "30 分钟内有效;也可以直接回「做」执行。"}]})
    return _card(_header(f"待确认:{titles}", "orange"), els)


def result_card(reg, entry: dict, status: str, detail: str = "") -> dict:
    """status: done / unknown / failed / cancelled / expired / running。"""
    head = {"done": ("✅ 已完成", "green"), "unknown": ("⚠️ 结果不明(别重复执行)", "yellow"),
            "failed": ("❌ 失败", "red"), "cancelled": ("已取消", "grey"), "expired": ("已过期(未执行)", "grey"),
            "running": ("⏳ 执行中…", "blue")}[status]
    els = _items_elements(reg, entry["items"])
    if detail:
        els.append({"tag": "div", "text": {"tag": "lark_md", "content": detail[:1500]}})
    return _card(_header(head[0], head[1]), els)


def overall_status(statuses: list) -> str:
    if statuses and all(s == "succeeded" for s in statuses):
        return "done"
    if any(s in ("unknown", "running") for s in statuses):
        return "unknown"
    return "failed"


def _load(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _save(path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(path)


def mark_done(st, pid: str, status: str) -> None:
    with LOCK:
        d = _load(st / "cards_done.json", {})
        d[pid] = status
        _save(st / "cards_done.json", dict(list(d.items())[-DONE_CAP:]))


def _resp(kind: str, content: str, card: dict | None = None) -> dict:
    r = {"toast": {"type": kind, "content": content}}
    if card is not None:
        r["card"] = {"type": "raw", "data": card}
    return r


def handle_action(act: dict, *, st, reg, actor_of, run_items, now, ttl: float, patch=None):
    """act: {sender, value:{act,pid,key,rid}, message_id}. actor_of(sender) -> actor or None.
    run_items(entry) -> (full text, overall status); patch(message_id, card) updates the card.
    -> (callback response dict, job or None): job is the function to really execute after confirm (caller puts it on the worker thread; tests call it directly)."""
    v = act.get("value") or {}
    pid, key, what = v.get("pid", ""), v.get("key", ""), v.get("act", "")
    actor = actor_of(act.get("sender", ""))
    if actor is None or not actor.can_invoke:
        return _resp("error", "无权限:只有登记过的家人能操作"), None
    with LOCK:
        pend = _load(st / "pending.json", {})
        entry = pend.get(key)
        done = _load(st / "cards_done.json", {})
        if pid in done:
            return _resp("info", "这条已经处理过了,不会重复执行"), None
        if not entry or entry.get("pid") != pid:
            return _resp("warning", "这条待确认已失效(过期或被新的取代)"), None
        if actor.id != OWNER_ACTOR and actor.id != entry.get("actor", ""):
            return _resp("error", "无权限:只有 Alex 或发起这件事的人能确认"), None
        if now - entry["ts"] > ttl:
            pend.pop(key, None)
            _save(st / "pending.json", pend)
            done[pid] = "expired"
            _save(st / "cards_done.json", done)
            return _resp("warning", "已过期(30 分钟),未执行", result_card(reg, entry, "expired")), None
        pend.pop(key, None)                                  # Claim it: any later click sees cards_done
        _save(st / "pending.json", pend)
        done[pid] = "cancelled" if what == "cancel" else "claimed"
        _save(st / "cards_done.json", done)
    if what == "cancel":
        return _resp("info", "已取消", result_card(reg, entry, "cancelled")), None
    mid = act.get("message_id", "")

    def job() -> None:
        text, status = run_items(entry)
        mark_done(st, pid, status)
        if patch and mid:
            patch(mid, result_card(reg, entry, status, text))
    return _resp("info", "执行中…", result_card(reg, entry, "running")), job
