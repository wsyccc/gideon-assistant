# -*- coding: utf-8 -*-
"""Read the real state before reviewing, and let code diff "what the owner wanted" against "what the bot actually did / is about to do". Pure code, read-only.

Reads four things: images the owner sent in the thread; the pending confirm card (`feishu/pending.json`, else args kept in the turn ring, else the card body in the thread);
the route this message took (turn ring; older ones from the bot process log); the original mail thread read this turn. Also judges whether a backlog item was already live before the complaint (`live_since`).
Whatever cannot be read is not mentioned, ⛔ never guessed.
"""
from __future__ import annotations

import gzip
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# Chinese by design: card texts parsed from the thread, and facts / gaps written in the owner's language.
MAIL_SEND = "gmail.send_reply"
MAIL_SENDS = (MAIL_SEND, "gmail.send")             # the two card types that send mail
MAIL_ROUTES = ("mail-compose", "mail_draft")      # action names for composing a new mail / replying to mail
_CAP_LINE = re.compile(r"\(([a-z][a-z0-9_]*\.[a-z0-9_]+)\)\s*$")
_CARD_TAIL = re.compile(r"^(✅ 确认(发送)?|❌ (取消|不发)|\d+ 小时内可点。|.*只有 Alex 能点;不过期,什么时候点都行。)$")
_BUTTON_LINE = re.compile(r"^✅ 确认(发送)?$")
_LABELS = {"收件人": "to", "抄送": "cc", "主题": "subject", "正文": "body", "附件": "attachments"}   # field names on the gmail.send card
_STATUS = (("待确认", "还挂着:他确认之后才执行,现在什么都没做"), ("已取消", "已取消,没执行"), ("✅", "已经执行了"), ("⚠️", "结果不明"),
           ("❌", "执行失败"), ("已过期", "已过期,没执行"), ("⏳", "执行中"))
_PENDING, _DONE = _STATUS[0][1], _STATUS[2][1]
_GONE = "卡面还写着待确认,但已经不在待确认里,点了不会执行"
_SUBJECT = re.compile(r'"subject"\s*:\s*"([^"\\]{4,200})"')
_ASK_PHOTO = re.compile(r"(?:\bcan|\bcould|happy to|glad to)\s+(?:also\s+)?(?:send|share|provide|attach)\s+(?:you\s+)?"
                        r"(?:some\s+|the\s+|a few\s+|more\s+)?(?:photos?|pictures?)|可以(?:再)?(?:发|补)(?:你)?(?:照片|图)", re.I)
_LOG_ROUTE = re.compile(r"feishu-bot(?:\[\w+\])?: (om_\w+) (?:选中动作|selected actions) (\S+)")   # old logs carry no bot tag


@dataclass
class Reality:
    facts: list[str] = field(default_factory=list)      # shown to the model, usable as evidence
    gaps: list[str] = field(default_factory=list)       # gaps diffed by code, told to the owner verbatim
    originals: list[str] = field(default_factory=list)  # what the bot already told them (to detect restating)
    images: int = 0
    gaps_at: float = 0.0        # when the card with gaps was sent (0 = unknown)


def sent_at(msg: dict) -> float:
    """Send time of a thread message (seconds; Feishu gives a millisecond string), unreadable → 0."""
    raw = str((msg or {}).get("ts") or "")
    return int(raw) / 1000 if raw.isdigit() else 0.0


def offers_photos(text: str) -> bool:
    return bool(_ASK_PHOTO.search(text or ""))


def parse_card(text: str, reg) -> list[dict]:
    """Body read back from a confirm / result card → [{cap, args, status}]. Not such a card → []."""
    lines = (text or "").split("\n")
    status = next((say for head, say in _STATUS if lines and lines[0].startswith(head)), "")
    if not status:
        return []
    for i, line in enumerate(lines):          # nothing from the button line on is an argument
        if _BUTTON_LINE.match(line.strip()):
            lines = lines[:i]
            break
    # nor are trailing attachment names / note lines (some read-back paths carry no button text)
    while len(lines) > 1 and (lines[-1].strip().startswith("📎 ") or _CARD_TAIL.match(lines[-1].strip()) or not lines[-1].strip()):
        lines.pop()
    threaded = any("接这条线程" in x for x in lines)      # a new-mail card lists no in_reply_to; threading is stated in the note
    out: list[dict] = []
    names: set[str] = set()
    key = ""
    for line in lines[1:]:
        m = _CAP_LINE.search(line)
        cap = reg.capability(m.group(1)) if m and reg else None
        if cap:                   # only a registered capability counts as a title: ⛔ "(example.com)" in a body must not cut the args
            names = {p.name for p in (getattr(cap, "params", None) or ())}
            out.append({"cap": m.group(1), "args": {}, "status": status})
            key = ""
            continue
        if not out or _CARD_TAIL.match(line.strip()):
            continue
        name = line.strip().rstrip(":").strip("*")
        name = _LABELS.get(name, name)
        if name in names and name not in out[-1]["args"]:
            key = name
            out[-1]["args"][key] = ""
        elif key:
            out[-1]["args"][key] += ("\n" if out[-1]["args"][key] else "") + line
    if threaded:
        for c in out:
            if c["cap"] == "gmail.send":
                c["args"].setdefault("in_reply_to", "(卡上写了接原线程)")
    return out


def _count(value) -> int:
    """Attachments argument → image count (comma-separated names in args; "2 张图片" on the card)."""
    s = str(value or "").strip()
    m = re.match(r"(\d+)\s*[张个]", s)
    return int(m.group(1)) if m else len([x for x in s.split(",") if x.strip()])


def _json(path: Path | None) -> dict | None:
    """Unreadable → None (distinct from "read, nothing inside": ⛔ never call a card dead because a read failed)."""
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def route_from_log(log_dir: Path | None, mid: str) -> str:
    """The "选中动作" (action chosen) line for this message in the bot process log (needed for cases before the turn ring recorded actions)."""
    if log_dir is None or not mid:
        return ""
    for p in sorted(log_dir.glob("feishu-bot-out*.log*")):          # mid is unique so order does not matter; skip files removed by rotation
        try:
            raw = p.read_bytes()
            text = (gzip.decompress(raw) if p.suffix == ".gz" else raw).decode("utf-8", "replace")
        except (OSError, EOFError):
            continue
        hit = [m.group(2) for m in _LOG_ROUTE.finditer(text) if m.group(1) == mid]
        if hit:
            return hit[-1]
    return ""


def _route(row: dict, mid: str, log_dir: Path | None) -> str:
    if row.get("path") == "mail-compose":
        return row["path"]
    return ",".join(row.get("actions") or ()) or route_from_log(log_dir, mid) or row.get("path", "")


def _subjects(rows: list[dict]) -> list[tuple[str, str]]:
    """Subjects carried by gmail capability receipts in the turn ring → [(capability, subject)], those that read the original (read_thread) first."""
    out = []
    for row in rows:
        for c in row.get("calls") or ():
            cap = c.get("cap", "")
            if cap.startswith("gmail.") and cap not in MAIL_SENDS:
                found = c.get("subjects") or _SUBJECT.findall(str(c.get("result") or ""))
                out += [(cap, s) for s in found]
    return sorted(out, key=lambda x: x[0] != "gmail.read_thread")


def _thread_subject(rows: list[dict], card_subject: str) -> str:
    """Which thread this mail should join: the original subject, from this thread's gmail receipts, carried in the card subject. A different subject may be a new mail;
    old mails read to learn the tone are in the receipts too, ⛔ reading alone does not count."""
    for _, found in _subjects(rows):
        subject = re.sub(r"^(?:re|fwd?):\s*", "", found, flags=re.I)
        if subject.lower() in card_subject.lower():
            return subject
    return ""


def gather(case: dict, msgs: list[dict], rows: list[dict], reg, *, feishu_dir: Path | None = None,
           log_dir: Path | None = None) -> Reality:
    """msgs = thread messages (old→new, including the owner's); rows = this thread's turn ring."""
    r = Reality()
    at = next((i for i, m in enumerate(msgs) if m.get("id") == case.get("mid")), None)
    if at is not None:          # cards after the owner's next message are another matter
        stop = next((i for i in range(at + 1, len(msgs)) if not msgs[i].get("from_bot")), len(msgs))
        msgs = msgs[:stop]
    bots = [m for m in msgs if m.get("from_bot") and not str(m.get("text", "")).startswith("🩺")]
    r.originals = [str(m.get("text") or "") for m in msgs if m.get("from_bot")] + [str(x.get("reply") or "") for x in rows]

    # route: the turn of this message, else an earlier one in the thread
    row = next((x for x in rows if x.get("mid") == case.get("mid")), {})
    route = _route(row, case.get("mid", ""), log_dir)
    if route:
        r.facts.append(f"Alex 这句走的路由:{route}")

    # confirm card: the last mail card (no mail card: the last one); if pending.json still holds it, use the original args
    # only cards from the complained-about turn on (after the owner's previous message): ⛔ no earlier finished matters
    lo = next((i for i in range((at or 0) - 1, -1, -1) if not msgs[i].get("from_bot")), 0)
    every = [(m.get("id"), c) for m in bots for c in parse_card(str(m.get("text") or ""), reg)]
    round_ids = {m.get("id") for m in msgs[lo:]}
    cards = [(mid, c) for mid, c in every if mid in round_ids]
    last = ([mid for mid, c in cards if c["cap"] in MAIL_SENDS] or [mid for mid, _ in cards] or [""])[-1]
    # images from the owner: count only up to that card (later ones are mostly screenshots of the complaint)
    cut = next((i for i, m in enumerate(msgs) if last and m.get("id") == last), len(msgs))
    owner = case.get("sender", "") if case.get("bot", "elsa") == "elsa" else ""
    sent = {mid for mid, c in every if c["cap"] in MAIL_SENDS and c["status"] == _DONE and mid != last}
    since = max((i + 1 for i, m in enumerate(msgs[:cut]) if m.get("id") in sent), default=0)     # the mail already sent took the images before it
    r.images = sum(int(m.get("images") or 0) for m in msgs[since:cut]
                   if not m.get("from_bot") and (not owner or m.get("sender") in ("", None, owner)))
    if r.images:
        r.facts.append(f"Alex 在这个话题里发了 {r.images} 张图")
    pending = _json(feishu_dir / "pending.json" if feishu_dir else None)
    entry = (pending or {}).get(case.get("thread", "")) or {}
    held: list[dict] = []
    if entry and (not cards or entry.get("card_mid") == last):
        held = [{**h, "status": _PENDING} for h in entry.get("items") or ()]
    elif cards:                   # pending.json readable but lacks this card = replaced / expired, card face not updated
        held = [{**c, "status": _GONE if pending is not None and c["status"] == _PENDING else c["status"]}
                for mid, c in cards if mid == last]
    else:
        held = next(([{**h, "status": "状态没读到"} for h in x["held"]] for x in reversed(rows) if x.get("held")), [])
    for h in held:
        args = h.get("args") or {}
        # keep newlines, no truncation: redaction (run.safe) recognizes "value on the line after a label"; escaped / cut credentials would slip through
        r.facts.append(f"确认卡({h.get('status')}):{h.get('cap')}")
        r.facts += [f"  参数 {k}:\n{v}" for k, v in args.items()]
        if h.get("cap") in MAIL_SENDS:
            _mail_gaps(r, h, rows)
    if r.gaps:
        r.gaps_at = sent_at(next((m for m in msgs if last and m.get("id") == last), {}))
    if r.gaps and route and not any(x in route for x in MAIL_ROUTES) and any(h.get("cap") in MAIL_SENDS for h in held):
        r.gaps.append(f"这一句走的是 {route} 路由(普通对话),不是代发邮件流程,所以该带的没带上")
    return r


def _mail_gaps(r: Reality, h: dict, rows: list[dict]) -> None:
    args, status = h.get("args") or {}, h.get("status", "")
    before = len(r.gaps)
    n = _count(args.get("attachments"))
    if r.images > n:
        r.gaps.append(f"确认卡没带图:你在这个话题发了 {r.images} 张图,卡上" + (f"只有 {n} 张" if n else "一张都没有"))
    if not args.get("in_reply_to"):
        subject = _thread_subject(rows, str(args.get("subject") or ""))
        if subject:
            r.gaps.append(f"没接原邮件线程「{subject}」:卡上没有要回复的那封,发出去是另起一封新邮件")
    if r.images and offers_photos(str(args.get("body") or "")):
        r.gaps.append("稿子里还写着可以再发照片,可照片你已经发了")
    if len(r.gaps) > before:
        r.gaps.append("那张确认卡还挂着,先别点确认" if status == _PENDING else f"那张确认卡现在:{status}")


# ------------------------------------------------------------------ whether the backlog item is already live

def _ts(v) -> float:
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return datetime.fromisoformat(str(v)).timestamp()
    except ValueError:
        return 0.0


def live_since(item, ts: float) -> float | None:
    """Was this backlog item live before ts (when the owner complained) → go-live time; not live / reopened for failure afterwards → None.
    Live = the log has done or "block:等实测" (code is live, only a real event is missing); the dispatcher's self-heal auto-reopen ⛔ is not a failure reopen."""
    mark, fresh = None, False
    for e in getattr(item, "log", None) or ():
        at, text = _ts(e.get("at")), str(e.get("text", ""))
        if at > ts:
            break
        if text == "start" or text.startswith("start:"):
            fresh = True            # new work started; the next go-live line counts as a new version
        elif text == "done" or text.startswith(("done:", "block:等实测", "note:等实测")):
            if mark is None or fresh:
                mark, fresh = at, False
        elif text.startswith("reopen") and not text.startswith(("reopen:dispatch 自愈", "reopen:dispatch self-heal")):
            mark = None
    return mark
