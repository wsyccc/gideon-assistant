# -*- coding: utf-8 -*-
"""Delivery facts for doctor before it concludes: assembled by code, never guessed by the model (spec docs/design/doctor-facts.md). Read only.

Includes: which bot received, all topic messages (sender / receiving bot / replying bot / image attachments), bot process routing logs for them,
that turn's processing record, pending writes and execution receipts, correction tickets already in this topic. Unreadable items are marked as unreadable.
The receiver is decided only from event-side records (listener logs with a tag → each bot's own inbox → pending records → which app can read the message),
never inferred from who sent the reply / confirm card (the system bot sends cards for others, and vice versa).

The fact lines themselves are Chinese by design: they go into the doctor prompt that produces replies.
"""
from __future__ import annotations

import gzip
import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from ..core.store import confirm_request_id, default_path
from ..timeutil import home_tz
from . import store as S

BOTS = ("elsa", "system")
BOT_NAMES = {"elsa": "Elsa", "system": "Gideon 系统机器人"}
NOT_IN_CHAT = "230002"              # Feishu: Bot/User can NOT be out of the chat = this app is not in that chat
MSG_SHOWN = 20
MSG_CAP = 200
ARGS_CAP = 500
LOG_SHOWN = 30
LOG_CAP = 240
TEXT_CAP = 6000
CUT_NOTE = "\n(太长,后面的话题 / 日志截掉了)"


@dataclass
class Facts:
    receiver: list[str] = field(default_factory=list)     # bot ids that received the asker's message; empty = cannot tell
    why: str = ""
    thread: list[dict] = field(default_factory=list)
    thread_id: str = ""
    lines: list[str] = field(default_factory=list)
    missed: str = ""                                      # missed routing branch found by code comparison

    def text(self) -> str:
        """Truncate the tail when too long (important sections first, logs last) and say so."""
        s = "\n".join(self.lines)
        return s if len(s) <= TEXT_CAP else s[:TEXT_CAP - len(CUT_NOTE)] + CUT_NOTE


def names(bots) -> str:
    return "、".join(BOT_NAMES.get(b, b) for b in bots) or "判不出"


def _masked(v):
    """Mask strings one by one before JSON: escaping removes newlines, so "value on the line after a label" goes unrecognized."""
    from .run import safe
    if isinstance(v, str):
        return safe(v)
    if isinstance(v, dict):
        return {k: _masked(x) for k, x in v.items()}
    return [_masked(x) for x in v] if isinstance(v, (list, tuple)) else v


def _cut(value, cap: int) -> str:
    """Mask before truncating: a half-cut credential must not slip past the match."""
    s = value if isinstance(value, str) else json.dumps(_masked(value), ensure_ascii=False, default=str)
    s = _masked(s).replace("\n", " / ")
    return s[:cap] + ("…" if len(s) > cap else "")


def _bot_dir(feishu_dir: Path | None, bot: str) -> Path | None:
    if feishu_dir is None:
        return None
    return feishu_dir / "system" if bot == "system" else feishu_dir


def _json(path: Path | None):
    """Unreadable → None (not to be confused with "read, nothing there")."""
    if path is None:
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def log_lines(log_dir: Path | None, mids: set[str]) -> list[str] | None:
    """Bot process log lines (including rotated gzip) mentioning these messages, sorted by time; no log files → None."""
    files = sorted(log_dir.glob("feishu-bot-*.log*")) if log_dir else []
    if not files or not mids:
        return None
    pat = re.compile("|".join(rf"\b{re.escape(m)}\b" for m in sorted(mids)))
    out = []
    for p in files:
        try:
            raw = p.read_bytes()
            text = (gzip.decompress(raw) if p.suffix == ".gz" else raw).decode("utf-8", "replace")
        except (OSError, EOFError):
            continue
        out += [ln for ln in text.splitlines() if pat.search(ln)]
    return sorted(out)


def _tagged(lines: list[str] | None, mid: str) -> dict[str, list[str]]:
    """Listener result lines `feishu-bot[<bot>]: <mid> → <result>` → {bot: [results]}; ignored-group = it dropped it, not received."""
    out: dict[str, list[str]] = {}
    pat = re.compile(rf"feishu-bot\[(\w+)\]: {re.escape(mid)} → (\S+)")
    for ln in lines or ():
        m = pat.search(ln)
        if m and m.group(1) in BOTS and m.group(2) != "ignored-group":
            out.setdefault(m.group(1), []).append(m.group(2))
    return out


def _access(fs_for: Callable, mid: str) -> tuple[dict, dict]:
    """Each app reads the message → ({bot: True readable / False not in this chat / None unreadable}, {bot: raw message})."""
    can: dict = {}
    raws: dict = {}
    for b in BOTS:
        try:
            raw = fs_for(b).get_message_raw(mid)
        except Exception as e:  # broad catch on purpose: record None if unreadable, don't block the other facts
            can[b] = False if NOT_IN_CHAT in str(e) else None
            continue
        can[b] = True if raw else None
        if raw:
            raws[b] = raw
    return can, raws


def _seen(feishu_dir: Path | None, mid: str) -> dict:
    out = {}
    for b in BOTS:
        d = _bot_dir(feishu_dir, b)
        data = _json(d / "seen.json" if d else None)
        out[b] = None if not isinstance(data, list) else mid in data
    return out


def _pending(feishu_dir: Path | None, bot: str) -> dict | None:
    d = _bot_dir(feishu_dir, bot)
    data = _json(d / "pending.json" if d else None)
    return data if isinstance(data, dict) else None


def _dropped(lines: list[str] | None, mid: str) -> set[str]:
    """Messages dropped after the group worker's re-check are also logged as seen: log says dropped and no other result line → not received."""
    drop = re.compile(rf"feishu-bot\[(\w+)\]: {re.escape(mid)} → ignored-group")
    return {m.group(1) for ln in lines or () if (m := drop.search(ln))} - set(_tagged(lines, mid))


def received_by(mid: str, *, can: dict, seen: dict, lines: list[str] | None, feishu_dir: Path | None,
                group: bool = False) -> tuple[list[str], str]:
    """→ (bots that received it, evidence). Take the first tier with a result, event side only.
    group: group message (someone @-mentioned / read as group) → "only one bot is in the chat" doesn't mean it was addressed, skip that tier."""
    tagged = _tagged(lines, mid)
    dropped = _dropped(lines, mid)
    tiers = (
        ([b for b in BOTS if b in tagged], "机器人监听进程的处理日志带它的标记"),
        ([b for b in BOTS if seen.get(b) and b not in dropped], "它自己的收件记录里有这条"),
        ([b for b in BOTS if b not in dropped and any(e.get("src") == mid for e in (_pending(feishu_dir, b) or {}).values()
                                                      if isinstance(e, dict))], "它的挂起记录由这条消息产生"),
    )
    got, why = next(((bots, reason) for bots, reason in tiers if bots), ([], ""))
    access = ";".join(f"{BOT_NAMES[b]} 应用" + {True: "读得到这条", False: "不在这个会话(230002)", None: "读不出"}[can.get(b)]
                      for b in BOTS)
    if not got and not group:
        yes, no = [b for b in BOTS if can.get(b) is True and b not in dropped], [b for b in BOTS if can.get(b) is False]
        if len(yes) == 1 and len(no) == len(BOTS) - 1:
            got, why = yes, "只有它在这个会话里"
    return got, f"{why or '没有收件记录,会话归属也定不了'};{access}"


def _when(ts) -> str:
    raw = str(ts or "")
    return datetime.fromtimestamp(int(raw) / 1000, home_tz()).strftime("%m-%d %H:%M") if raw.isdigit() else "时间不明"


def _bot_of(fs_for: Callable, sender: str) -> str:
    for b in BOTS:
        try:
            if sender and getattr(fs_for(b), "app_id", None) == sender:
                return BOT_NAMES[b]
        except Exception:  # broad catch on purpose: app not recognized is reported as such
            continue
    return "机器人(认不出是哪个应用)"


def _is_group(fs_for: Callable, raw: dict) -> bool:
    if raw.get("mentions"):
        return True
    for b in BOTS:
        try:
            mode = fs_for(b).chat_mode(str(raw.get("chat_id") or ""))
        except Exception:  # broad catch on purpose: chat type unreadable (app lacks permission) is treated as a DM
            continue
        if mode:
            return mode != "p2p"
    return False


def _thread_lines(fs_for, msgs: list[dict], mid: str, feishu_dir, lines) -> list[str]:
    asker = next((m.get("sender") for m in msgs if m.get("id") == mid), "")
    shown = msgs[-MSG_SHOWN:]
    if msgs and not any(m.get("id") == mid for m in shown):
        shown = [m for m in msgs if m.get("id") == mid] + shown
    out = []
    for m in shown:
        extra = f" · {m['images']} 张图" if m.get("images") else ""
        if m.get("from_bot"):
            who = f"{_bot_of(fs_for, m.get('sender', ''))} 发出"
        else:
            seen = _seen(feishu_dir, m.get("id", ""))
            i = m.get("id", "")
            got = [b for b in BOTS if b in _tagged(lines, i) or (seen.get(b) and b not in _dropped(lines, i))]
            who = ("提问人" if m.get("sender") == asker else "别人") + (f" → {names(got)} 收" if got else " → 没有收件记录")
        star = "*" if m.get("id") == mid else ""
        out.append(f"{star}- {_when(m.get('ts'))} {who}{extra}({m.get('id', '')}):「{_cut(m.get('text') or '', MSG_CAP)}」")
    return out


def _receipts(db: Path, ids: set[str]) -> dict | None:
    """Open the execution DB read only → {request_id: (capability, status, time)}; missing / unreadable → None."""
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            marks = ",".join("?" * len(ids))
            rows = con.execute(f"select request_id, capability, status, updated_at from receipts where request_id in ({marks})",
                               sorted(ids)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return {r[0]: tuple(r[1:]) for r in rows}


def _write_lines(feishu_dir: Path | None, ids: set[str], turns: list[dict], db: Path) -> list[str]:
    """Pending writes (each bot's pending / cards_done) + execution receipts."""
    out, wanted, unkeyed = [], {}, []                       # wanted: request_id → capability
    for b in BOTS:
        pend = _pending(feishu_dir, b)
        if pend is None:
            out.append(f"- {BOT_NAMES[b]}:挂起记录读不到")
            continue
        done = _json(_bot_dir(feishu_dir, b) / "cards_done.json") or {}
        for key, e in pend.items():
            if not isinstance(e, dict) or not ({key, e.get("src"), e.get("card_mid")} & ids):
                continue
            state = f"已处理({_cut(done[e.get('pid')], 80)})" if e.get("pid") in done else "还挂着,没执行"
            for h in e.get("items") or ():
                out.append(f"- {BOT_NAMES[b]} 挂起:{h.get('cap')}({state};卡片 {e.get('card_mid', '?')};待确认号 {e.get('pid', '?')})"
                           f" 参数 {_cut(h.get('args') or {}, ARGS_CAP)}")
                wanted[confirm_request_id(e.get("src") or "", h.get("cap", ""), h.get("args") or {})] = h.get("cap")
    for row in turns:                                       # gone from pending once tapped / expired: match by the idempotency key recorded in that turn
        for h in row.get("held") or ():
            if h.get("rid"):
                wanted.setdefault(h["rid"], h.get("cap"))
            else:
                unkeyed.append(f"- 回执 {h.get('cap')}:这条旧记录没记幂等键,认不出执行过没有")
    out += unkeyed
    if not wanted:
        return out or ["- 没有挂起过写操作"]
    got = _receipts(db, set(wanted))
    if got is None:
        return out + ["- 执行回执:读不到执行库"]
    for rid, cap in wanted.items():
        hit = got.get(rid)
        out.append(f"- 回执 {cap}:{hit[1]}({hit[2]})" if hit else f"- 回执 {cap}:本机执行库里没有对得上的回执")
    return out


def _sell_missed(msg: dict, row: dict, tags: list[str], route: str) -> str:
    """A resale message with photos that skipped the resale branch → one line saying so (pure code; silent if the route is unreadable; dup / superseded are handling labels, not routes)."""
    from ..idle import sell
    if not msg.get("images") or not sell.is_new_listing(msg.get("text") or ""):
        return ""
    logged = [] if route.startswith("-") else [x for x in route.split(",") if x]   # "-(model unavailable, degraded)" is a placeholder, not a route
    actions = list(row.get("actions") or ()) or logged
    routed = [x for x in (*actions, row.get("path") or "") if x]
    if not routed or any("sell" in x or (x.startswith("idle_") and x != "idle_inbox") for x in (*routed, *tags)):
        return ""
    held = "、".join(str(h.get("cap")) for h in row.get("held") or ())
    return (f"代码对照:{msg.get('id', '')} 这句带 {msg['images']} 张图、是代卖原话,但实际走的是 {','.join(actions) or ','.join(routed)}"
            + (f"(挂了 {held})" if held else "") + ",代卖分路漏接")


def _missed(thread: list[dict], mid: str, lines, log_dir) -> str:
    """The complaint is often just "wrong": the faulty one is an earlier message with images, so compare each up to the complaint."""
    from .reality import route_from_log
    end = next((i + 1 for i, m in enumerate(thread) if m.get("id") == mid), len(thread))
    found = []
    for m in thread[:end]:
        i = str(m.get("id") or "")
        if i and not m.get("from_bot") and m.get("images"):
            tags = [t for ts in _tagged(lines, i).values() for t in ts]
            found.append(_sell_missed(m, S.row_of(i), tags, route_from_log(log_dir, i)))
    return "\n".join(x for x in found if x)


def collect(mid: str, *, fs_for: Callable, feishu_dir: Path | None, log_dir: Path | None, msgs: list[dict] | None = None,
            thread_id: str = "", private: bool = True, db: Path | None = None) -> Facts:
    """mid = the asker's message. private=False (result may land in a group): no pending args / receipts / processing record."""
    f = Facts()
    can, raws = _access(fs_for, mid)
    seen = _seen(feishu_dir, mid)
    group = any(_is_group(fs_for, r) for r in list(raws.values())[:1])
    f.receiver, f.why = received_by(mid, can=can, seen=seen, lines=log_lines(log_dir, {mid}), feishu_dir=feishu_dir,
                                    group=group)
    reader = next((b for b in (*f.receiver, *BOTS) if b in raws), "")
    thread_id = thread_id or str(raws.get(reader, {}).get("thread_id") or "")
    if not msgs:
        try:
            fs = fs_for(reader or (f.receiver or BOTS)[0])
            msgs = fs.thread_messages(thread_id) if thread_id else [fs.get_message(mid)]
        except Exception:  # broad catch on purpose: topic unreadable is reported as is
            msgs = []
    f.thread, f.thread_id = [m for m in msgs or [] if m], thread_id
    if mid and not any(m.get("id") == mid for m in f.thread):
        try:
            if one := fs_for(reader or (f.receiver or BOTS)[0]).get_message(mid):
                f.thread.insert(0, one)
        except Exception:  # broad catch on purpose: if the extra read fails, use only what the topic has
            pass
    ids = {str(m.get("id")) for m in f.thread if m.get("id")} | ({mid} if mid else set())
    lines = log_lines(log_dir, ids)
    row = S.row_of(mid)
    f.missed = _missed(f.thread, mid, lines, log_dir)
    missing = "(本机读不到机器人状态:要在跑机器人的那台上查)" if all(v is None for v in seen.values()) else ""
    out = [f"哪个机器人收到这句:{names(f.receiver)}", f"  依据:{f.why}{missing}",
           "  (回复 / 确认卡是谁发的 ≠ 谁收到,⛔ 按它倒推)"]
    out += [f.missed] if f.missed else []
    if private:
        from .run import _turn_text
        asked = [str(m.get("id")) for m in f.thread if m.get("id") and not m.get("from_bot")]
        turns = [r for i in (asked or [mid]) if (r := S.row_of(i))]
        out += ["挂起与回执:", *_write_lines(feishu_dir, ids, turns, db or default_path())]
        cases = [c for c in S.cases().values() if c.get("mid") in ids or (thread_id and c.get("thread_id") == thread_id)]
        out += [f"本话题已有纠错单:{c['id']} {c.get('status')} {c.get('backlog') or ''}" for c in cases]
        out.append("这句的处理记录:" + (f"路由 {','.join(row.get('actions') or ()) or '没记'}\n{_cut(_turn_text(row), 1200)}"
                                   if row else "没有记录"))
    out += ["话题消息(旧→新,* 是这句):"] + (_thread_lines(fs_for, f.thread, mid, feishu_dir, lines) or ["- 读不到"])
    out.append("路由日志(机器人进程;不带 [机器人] 标记的行不能说明是谁收的):")
    out += ["- 读不到日志"] if lines is None else [f"- {_cut(x, LOG_CAP)}" for x in lines[-LOG_SHOWN:]] or ["- 没有这几条的行"]
    f.lines = out
    return f
