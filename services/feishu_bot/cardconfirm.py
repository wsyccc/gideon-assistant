# -*- coding: utf-8 -*-
"""Card buttons for pending-confirmation actions: "✅ 确认" (confirm) and "❌ 取消" (cancel). Replying "做" ("do") as text still works (same pending store in bot.py).

All rules live in code:
- Button value carries the pending id (pid), topic key and request_id; only the owner or whoever started this pending action may press it. Anyone else gets a no-permission notice (pending untouched).
- Confirm: first "claim" the pending entry under the lock (delete from pending.json + record pid in cards_done.json), then execute; on double-clicks only the first claims it,
  the rest see cards_done and get "already handled". Execution itself is also idempotent via the executor's request_id.
- Expiry (`CARD_TTL` = 24 hours: a card waiting for a click expires after a day; the text reply "做" is still 30 min, bot.PENDING_TTL) disables the buttons and says why; the card is updated to done / unknown / failed / cancelled / expired, and result cards carry no buttons.
- The callback must answer within 3 s: on confirm, return a "running" card first and hand the real execution to a job (listener puts it on a single-thread pool that owns the Store); when done, PATCH the card with the read-back result.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import threading

from feishu_bot import mailreply as MR
from gideon import plainout
from gideon.core import statefile

LOCK = threading.Lock()
DONE_CAP = 300
OWNER_ACTOR = "alex"
CARD_TTL = 24 * 3600         # how long confirm-card buttons stay valid (s); the card's "clickable within N hours" and the expiry notice derive from it
KEEP_ARG_CHARS = 120
APPROVAL_RE = plainout.APPROVAL_RE
PENDING_MISSING = "这次没有准备好可确认的操作。"
RETRY_WRITE = ("\n\n【系统提示】上一份回答提到了要确认的操作，但还没有挂起。"
               "按用户最新一句和工具说明准备写入参数并调用对应写工具。只准备用户要求的操作。")


def approval_request(text: str) -> bool:
    return bool(APPROVAL_RE.search(text))


NOT_PENDING = "(这次没有挂出新的确认项,什么都没发、没改;要做的话直接说要做什么。)"
CLAUSE_STOP, SENTENCE_STOP = "。！？!?；;,\uff0c\n", "。！？!?；;\n"
#: Trailing half sentence after confirmation wording (like 「我就发给他」), removed with it; other half sentences (facts) stay
FOLLOW_RE = re.compile(r"[ \t]*(?:我|就|再|即可)[^。！？!?；;,\uff0c\n]{0,10}(?:发|做|执行|写|改|建|加|提交|取消|删除)[^。！？!?；;,\uff0c\n]*[。！？!?；;,\uff0c]?")
MIN_KEPT = 8           # fewer characters than this left after removing the confirmation wording = nothing worth keeping (like 「稿子在下面」)


def without_approval(text: str) -> str:
    """The reply asks for confirmation but nothing is pending: drop only the confirmation clause and still send what was found. Replacing the whole reply with
    PENDING_MISSING would swallow the answer (the mail was found and read, yet only "nothing ready to confirm" went out).
    Whether an earlier confirm card still exists in the thread is unknown here, so never say "nothing is waiting for your confirmation"."""
    if not approval_request(text):
        return text
    out = text
    while m := APPROVAL_RE.search(out):
        start = max(out.rfind(c, 0, m.start()) for c in CLAUSE_STOP) + 1
        end = min((i for c in CLAUSE_STOP if (i := out.find(c, m.end())) >= 0), default=len(out))
        if end < len(out) and out[end] != "\n":
            end += 1
        while out[end - 1:end] in (",", "\uff0c") and (more := FOLLOW_RE.match(out, end)):     # never delete the next sentence past a full stop
            end = more.end()
        out = out[:start] + out[end:]
    out = re.sub(r"[,\uff0c][ \t]*(?=\n|$)", "。", out).strip()
    if len(re.sub(r"[\W_]+", "", out)) < MIN_KEPT:
        return PENDING_MISSING
    return out if NOT_PENDING in out else f"{out}\n\n{NOT_PENDING}"


def keep_first_answer(first, retry, held: list) -> bool:
    """The retry round for the missing write tool (RETRY_WRITE) exists only to create the pending write. Nothing pending and the first round has content worth keeping -> keep the first (a rerun has no
    first-round tool results and would overwrite the mail found); first round found nothing but the retry did -> use the retry. retry=None = the retry did not answer."""
    def read(r) -> bool:
        return any(c.get("status") in ("succeeded", "ok") and not str(c.get("capability")).startswith("gideon_")
                   for c in getattr(r, "calls", None) or ())
    if held or without_approval(first.text) == PENDING_MISSING:
        return False
    return read(first) or not read(retry)


def card_summary(text: str) -> str:
    """Remove sentences with reply-a-word or verbal-approval instructions. The card lists parameters and buttons itself."""
    if not approval_request(text):
        return text
    chunks = re.split(r"(?<=[。！？!?；;])", text)
    return "".join(part for part in chunks if not approval_request(part)).strip()


def pending_id(src: str, items: list) -> str:
    blob = json.dumps(items, sort_keys=True, ensure_ascii=False)
    return "pc-" + hashlib.sha256((src + blob).encode()).hexdigest()[:20]


FULL_ARGS = ("body",)                                    # Reply-draft body: full text, whole line
VERBATIM_ARGS = FULL_ARGS + ("to", "cc", "subject", "in_reply_to", "teacher")   # Never truncated; shown verbatim as plain text (not rendered as Markdown, so links / asterisks stay intact)
CARD_TITLES = {"gmail.send_reply": "发送 Gmail 回信", "gmail.send": "发送邮件", "school.klasso_reply": "发送 Klasso 回复"}
MAIL_LABELS = {"to": "收件人", "cc": "抄送", "subject": "主题", "body": "正文", "attachments": "附件"}


def ttl_for(entry: dict, ttl: float = CARD_TTL) -> float:
    """Send-mail confirm cards never expire (a card to be executed can be clicked any time); others follow `CARD_TTL`."""
    return float("inf") if MR.sends_mail(entry.get("items")) else ttl


def _fields(args: dict, mail: bool = False) -> list:
    out = []
    for k, v in (args or {}).items():
        val = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        label = MAIL_LABELS.get(k, k) if mail else k
        if mail and k == "in_reply_to":              # new-mail card: the card header already names the thread by subject
            continue
        if k == "attachments":                       # attachment names are content summaries: only say how many
            n = len([x for x in val.split(",") if x])
            unit = "个" if mail else "张图片"           # reply card layout unchanged: the correction expert parses it back
            out.append({"is_short": True, "text": {"tag": "plain_text", "content": f"{label}:\n{n} {unit}"}})
        elif k in VERBATIM_ARGS:
            out.append({"is_short": k not in FULL_ARGS, "text": {"tag": "plain_text", "content": f"{label}:\n{val}"}})
        else:
            out.append({"is_short": True, "text": {"tag": "lark_md", "content": f"**{k}**\n{val[:KEEP_ARG_CHARS]}"}})
    return out


def _header(title: str, template: str) -> dict:
    return {"title": {"tag": "plain_text", "content": title[:60]}, "template": template}


def _card(header: dict, elements: list) -> dict:
    return {"config": {"wide_screen_mode": True, "update_multi": True}, "header": header, "elements": elements}


def _cap_title(reg, cid: str) -> str:
    cap = reg.capability(cid)
    return CARD_TITLES.get(cid, cap.title if cap else cid)


def _items_elements(reg, items: list) -> list:
    els = []
    for i, h in enumerate(items, 1):
        els.append({"tag": "div", "text": {"tag": "lark_md", "content": f"**{i}. {_cap_title(reg, h['cap'])}**({h['cap']})"}})
        f = _fields(h["args"], h["cap"] == MR.CAP_NEW)
        if f:
            els.append({"tag": "div", "fields": f})
    return els


# User-facing card text, buttons and toasts below are Chinese by design (read by the family).
def _preview_elements(entry: dict) -> list:
    """Attachment preview: thumbnails for images, names for files."""
    els = []
    for p in entry.get("preview") or []:
        if p.get("img"):
            els.append({"tag": "img", "img_key": p["img"], "alt": {"tag": "plain_text", "content": p.get("name", "")},
                        "mode": "fit_horizontal", "preview": True})
        else:
            els.append({"tag": "div", "text": {"tag": "plain_text", "content": f"📎 {p.get('name', '')}"}})
    return els


SUMMARY_MAX = 1500          # Max summary chars that fit on the card
SUMMARY_FOLLOWS = "要确认的操作都列在这里。详细说明另发。"


def pending_card(reg, entry: dict, *, key: str, summary: str = "") -> dict:
    """Title says in plain words what will happen + key arguments + two buttons. summary is placed verbatim (caller guarantees <= SUMMARY_MAX)."""
    items, pid = entry["items"], entry["pid"]
    titles = "、".join(_cap_title(reg, h["cap"]) for h in items)
    base = {"pid": pid, "key": key, "rid": entry.get("rid", "")}
    origin = (entry.get("mail") or {}).get("origin_key", "")
    if origin and origin != key:              # started by someone else, card in Alex's DM: unhandled messages in the original thread, never click it away first
        base["okey"] = origin
    els = []
    if summary:
        els.append({"tag": "div", "text": {"tag": "lark_md", "content": summary}})
    els += _items_elements(reg, items)
    els += _preview_elements(entry)
    mail = MR.sends_mail(items)
    els.append({"tag": "action", "actions": [
        {"tag": "button", "type": "primary", "text": {"tag": "plain_text", "content": "✅ 确认发送" if mail else "✅ 确认"},
         "value": {**base, "act": "confirm"}},
        {"tag": "button", "type": "danger", "text": {"tag": "plain_text", "content": "❌ 不发" if mail else "❌ 取消"},
         "value": {**base, "act": "cancel"}}]})
    who = (entry.get("mail") or {}).get("requester", "")
    note = (((f"{ {'sam': 'Sam', 'alex': 'Alex'}.get(who, who)} 要发的,从 Alex 的邮箱发出;" if who else "")
             + "只有 Alex 能点;不过期,什么时候点都行。") if mail else f"{CARD_TTL // 3600} 小时内可点。")
    els.append({"tag": "note", "elements": [{"tag": "plain_text", "content": note}]})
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
    return statefile.load(path, default)


def _save(path, data) -> None:
    statefile.save(path, data)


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


def handle_action(act: dict, *, st, reg, actor_of, run_items, now, ttl: float, patch=None, on_claim=None, on_result=None,
                  on_cancel=None, on_cancel_now=None):
    """act: {sender, value:{act,pid,key,rid}, message_id}. actor_of(sender) -> actor or None.
    run_items(entry) -> (full text, overall status); patch(message_id, card) updates the card.
    -> (callback response dict, job or None): job is the function to really execute after confirm (caller puts it on the worker thread; tests call it directly)."""
    v = act.get("value") or {}
    mid = act.get("message_id", "")
    pid, key, what = v.get("pid", ""), v.get("key", ""), v.get("act", "")
    if what not in ("confirm", "cancel"):
        return _resp("warning", "这张卡没有这个操作。"), None
    actor = actor_of(act.get("sender", ""))
    if actor is None or not actor.can_invoke:
        return _resp("error", "无权限:只有登记过的家人能操作"), None
    with LOCK:
        pend = _load(st / "pending.json", {})
        entry = pend.get(key)
        done = _load(st / "cards_done.json", {})
        if pid in done:
            return _resp("info", "这条已经处理过了,不会重复执行"), None
        if entry and entry.get("pid") != pid:
            return _resp("warning", "这张卡已被这个话题里更新的一张待确认取代,没执行;请点最新那张"), None
        if not entry:
            return _resp("warning", f"这条待确认已不在了(超过 {ttl / 3600:g} 小时,或已在对话里回过「做」/「取消」),没执行"), None
        if entry.get("card_mid") and mid != entry["card_mid"] and mid not in (entry.get("card_copies") or ()):
            return _resp("warning", "请点原话题里的确认卡。"), None
        if actor.id != OWNER_ACTOR and MR.sends_mail(entry.get("items")):   # sends from Alex's mailbox: others must not click this card away
            return _resp("error", "无权限:发邮件只有 Alex 能点"), None
        if actor.id != OWNER_ACTOR and actor.id != entry.get("actor", ""):
            return _resp("error", "无权限:只有 Alex 或发起这件事的人能确认"), None
        if now - entry["ts"] > ttl_for(entry, ttl):
            pend.pop(key, None)
            _save(st / "pending.json", pend)
            done[pid] = "expired"
            _save(st / "cards_done.json", done)
            return _resp("warning", f"已过期:卡发出超过 {ttl / 3600:g} 小时没点,没执行;要做请再说一次",
                         result_card(reg, entry, "expired")), None
        if what == "confirm" and on_claim:
            on_claim(key, entry, mid)
        pend.pop(key, None)                                  # Claim it: any later click sees cards_done
        _save(st / "pending.json", pend)
        done[pid] = "cancelled" if what == "cancel" else "claimed"
        _save(st / "cards_done.json", done)
    others = [m for m in (entry.get("card_mid"), *(entry.get("card_copies") or ())) if m and m != mid] if patch else []

    def patch_others(card: dict) -> None:      # update re-sent copies too, so none still looks clickable
        for other in others:
            try:
                patch(other, card)
            except Exception as e:  # deliberately broad -- optional step
                print(f"feishu-bot: failed to update confirm card copy {other}: {type(e).__name__}", file=sys.stderr)

    if what == "cancel":
        if on_cancel_now is not None and entry.get("mail"):
            on_cancel_now(entry)
        tell = on_cancel is not None and entry.get("mail")

        def job_c() -> None:
            patch_others(result_card(reg, entry, "cancelled"))
            if tell:
                on_cancel(entry)
        return _resp("info", "已取消", result_card(reg, entry, "cancelled")), job_c if tell or others else None

    def job() -> None:
        text, status = run_items(entry)
        mark_done(st, pid, status)
        if on_result is not None:
            on_result(key, entry, mid, text, status)
        elif patch and mid:
            patch(mid, result_card(reg, entry, status, text))
        patch_others(result_card(reg, entry, status, text))
    return _resp("info", "执行中…", result_card(reg, entry, "running")), job
