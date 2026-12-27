# -*- coding: utf-8 -*-
"""Background results go back to the original thread (manual: docs/design/reply-to-thread.md).

When the owner asks in an Elsa thread for something that runs in the background (a live deals search), the result must be replied in **the thread they asked in**, ⛔ not as a new DM.


- `from_event(ev, bot)`: source thread of this Feishu bot turn → `{bot, message_id, thread_id, root_id, chat_id}`;
  only **1:1 chats** (groups are shared by the family; deals go to the owner only) with a recognizable message_id; an explicit "DM me / send it to me separately" in this message → `{bot, dm: True}`
  (`is_dm`: switch to DM, and a still-running task for the same question goes back to DM too; `clean` rejects it).
- `WithOrigin(ex, origin)`: wraps the executor so every `execute` carries origin (executor `Context.origin`); if the wrapped executor does not accept origin
  (test double / another wrapper without `accepts_origin`) call it unchanged, ⛔ never break a capability over one extra argument.
- `clean(raw)`: validation before writing into a task record / push argument (dict or JSON string); malformed → None (treated as no thread, fall back to DM).
- `read_back(fs, mid, origin)`: after replying, read back by id and check it really is in the original thread (same thread_id, or parent / root is the original message / thread root).
"""
from __future__ import annotations

import json
import re

#: shape of a Feishu message / thread / chat id (only these are accepted, ⛔ no arbitrary strings in API paths)
MID_RE = re.compile(r"om_[A-Za-z0-9_\-]{1,80}")
THREAD_RE = re.compile(r"omt_[A-Za-z0-9_\-]{1,80}")
CHAT_RE = re.compile(r"oc_[A-Za-z0-9_\-]{1,80}")
BOTS = ("elsa", "system")
FIELDS = ("bot", "message_id", "thread_id", "root_id", "chat_id", "ts")

#: the owner explicitly asks for a DM (only then switch to DM): "私信我 / 私信发我 / 单独发我 / 发我私信 / 发私信给我";
#: a preceding negation ("别私信我", "不要单独发我") does not count — that asks to stay in the thread.
DM_RE = re.compile(r"(私信|私聊|单独)\s*(发|给|告诉|通知)?\s*(给)?\s*我|发\s*(我|给我)\s*私信|发\s*私信\s*给\s*我")
NOT_DM_RE = re.compile(r"(不要|别|不用|无需|不必|甭|不需要|没必要|不想)\s*(再|给我)?\s*(发\s*)?(私信|私聊|单独)")


def wants_dm(text: str) -> bool:
    """The last statement wins (batched "别私信我" + "改一下,搜完私信我" = wants a DM); a "私信我" covered by a negation does not count
    (a negation split across lines, "不要\n再私信我", is recognized too)."""
    t = text or ""
    nots = [m.span() for m in NOT_DM_RE.finditer(t)]
    marks = [(e, False) for _s, e in nots]
    marks += [(m.end(), True) for m in DM_RE.finditer(t)
              if not any(s <= m.start() < e or s < m.end() <= e for s, e in nots)]
    return max(marks)[1] if marks else False


def clean(raw) -> dict | None:
    """dict / JSON string → normalized origin; bad message_id or unknown bot → None."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else None
        except ValueError:
            return None
    if not isinstance(raw, dict):
        return None
    mid, bot = str(raw.get("message_id") or ""), str(raw.get("bot") or "")
    if not MID_RE.fullmatch(mid) or bot not in BOTS:
        return None
    out = {"bot": bot, "message_id": mid}
    tid, root, chat = str(raw.get("thread_id") or ""), str(raw.get("root_id") or ""), str(raw.get("chat_id") or "")
    if THREAD_RE.fullmatch(tid):
        out["thread_id"] = tid
    if MID_RE.fullmatch(root):
        out["root_id"] = root
    if CHAT_RE.fullmatch(chat):
        out["chat_id"] = chat
    if (ts := when(raw)) is not None:
        out["ts"] = ts
    return out


def when(raw) -> float | None:
    """When Feishu recorded this message (seconds; `from_event` takes event recv_ts): a replayed / late-delivered old message ⛔ must not override their later choice."""
    try:
        v = float(raw.get("ts")) if isinstance(raw, dict) and raw.get("ts") is not None else None
    except (TypeError, ValueError):
        return None
    return v if v is not None and v > 0 else None


def same_topic(a, b) -> bool:
    """Are two origins the same thread: compare thread ids when both have one, otherwise message ids."""
    a, b = clean(a), clean(b)
    if not a or not b:
        return False
    if a.get("thread_id") and b.get("thread_id"):
        return a["thread_id"] == b["thread_id"]
    # one side has no thread id: the first question (no thread yet) and a follow-up whose root points to it are the same place
    return bool({a["message_id"], a.get("root_id")} & {b["message_id"], b.get("root_id")} - {None, ""})


def is_dm(raw) -> bool:
    """This message explicitly asks for a DM (the dm mark from `from_event`)."""
    return isinstance(raw, dict) and raw.get("dm") is True


def from_event(ev: dict, bot: str) -> dict | None:
    """Feishu event → source thread; explicit DM request → {bot, dm: True}; group / unrecognized → None."""
    if ev.get("chat_type") != "p2p":
        return None
    ts = ev.get("last_recv_ts", ev.get("recv_ts"))       # batched: order by the time of the batch's last message
    if wants_dm(str(ev.get("text") or "")):
        return ({"bot": bot, "dm": True, **({"ts": float(ts)} if isinstance(ts, (int, float)) and ts > 0 else {})}
                if bot in BOTS else None)
    return clean({"bot": bot, "message_id": ev.get("message_id"), "thread_id": ev.get("thread_id"),
                  "root_id": ev.get("root_id"), "chat_id": ev.get("chat_id"), "ts": ts})


class WithOrigin:
    """Executor wrapper: execute always carries this turn's source thread; other attributes pass through to the inner one."""

    def __init__(self, ex, origin: dict | None):
        self._ex, self.origin = ex, origin

    def __getattr__(self, name):
        return getattr(self._ex, name)

    def execute(self, cap_id, raw_params, **kw):
        if self.origin and getattr(self._ex, "accepts_origin", False) is True and "origin" not in kw:
            kw["origin"] = self.origin
        return self._ex.execute(cap_id, raw_params, **kw)


def check_anchor(fs, origin: dict, owner_open_id: str) -> str:
    """Check the original message before replying: sent by the owner (open_id under this bot app), in the recorded chat, and that chat is 1:1 → ""; otherwise → why not to reply
    (reply_to is a capability argument anyone can fill; ⛔ never put an owner-only result into a group / someone else's chat). Read-only, never raises."""
    try:
        m = fs.get_message_raw(origin["message_id"])
    except (RuntimeError, OSError, ValueError) as e:      # FeishuError is a RuntimeError; unreadable means no reply (before sending, no side effects)
        return f"cannot read the original message ({type(e).__name__}), sending a DM"
    if not m or m.get("deleted"):
        return "the original message is gone, sending a DM"
    sender = m.get("sender") if isinstance(m.get("sender"), dict) else {}
    if not owner_open_id or sender.get("id") != owner_open_id:
        return "the original message is not from the owner, sending a DM"
    chat = str(m.get("chat_id") or "")
    if origin.get("chat_id") and chat != origin["chat_id"]:
        return "the original message is not in the recorded chat, sending a DM"
    try:
        mode = fs.chat_mode(chat)
    except (RuntimeError, OSError, ValueError) as e:
        return f"cannot read the chat type ({type(e).__name__}), sending a DM"
    return "" if mode == "p2p" else "the original message is not in a 1:1 chat, sending a DM"


def read_back(fs, mid: str, origin: dict) -> str:
    """→ ok / missing / deleted / not-in-thread / error:<type>. Read-only, never raises (the message may be sent already; verify judges unknown)."""
    try:
        m = fs.get_message_raw(mid)
    except (RuntimeError, OSError, ValueError) as e:      # read-back failed ≠ not sent: record only, never raise (FeishuError is a RuntimeError)
        return f"error:{type(e).__name__}"
    if not m:
        return "missing"
    if m.get("deleted"):
        return "deleted"
    chat = origin.get("chat_id") or ""
    if chat and m.get("chat_id") and m["chat_id"] != chat:
        return "wrong-chat"
    tid = origin.get("thread_id") or ""
    if tid and m.get("thread_id"):            # both have a thread id: only an exact match counts (⛔ no parent / root fallback)
        return "ok" if m["thread_id"] == tid else "not-in-thread"
    anchors = {origin.get("message_id"), origin.get("root_id")} - {None, ""}
    return "ok" if anchors & {m.get("parent_id"), m.get("root_id")} else "not-in-thread"
