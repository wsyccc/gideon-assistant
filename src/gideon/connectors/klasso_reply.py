# -*- coding: utf-8 -*-
"""school.klasso_reply: reply to a teacher on Alex's behalf in the Klasso conversation that triggered a notification. Spec: docs/design/klasso-reply.md.

- Alex only (`ctx.actor`); the model entry point is allowed only when wrapped in ConfirmGate (Alex sees the exact text and
  answers "do it"; `gateway.agent.OWNER_CONFIRM_CAPS`). Code pins the target conversation from the notification record
  (Feishu `klassoreply.fill`); the model only writes the body.
- Drives the logged-in Klasso in the dedicated ego browser over the server -> friday CDP tunnel (same instance as klasso-watch; `cdp.owned_tab` opens its own tab).
- Before sending: read the conversation API (members / canReply / messages). Announcement conversations (canReply=false) are redirected
  to the existing 1:1 conversation with that teacher, or not sent at all; if I already sent the same text -> already_sent, no resend;
  clear the input box, type line by line, and click Send only when the box reads back as the exact text.
- Any error after clicking Send = unknown (recorded by the executor, never retried); verify reopens the conversation and succeeds only if my latest message equals the text.
"""
from __future__ import annotations

import contextlib
import html
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

from ..core.executor import BeforeEffectError

CAP = "school.klasso_reply"
OWNER_ACTOR = "alex"
CONV_RE = re.compile(r"conv\.[A-Za-z0-9]{10,40}")
PERSON_RE = re.compile(r"person\.[0-9a-f-]{36}")
CONV_URL = "https://app.klasso.example/c/"
API_RE = r"klasso\.example/ss2_gql"
MAX_BODY = 1500                    # same cap as Gmail replies: the longest valid draft can still be echoed to Alex in full (bot.MAX_ECHO)
MAX_DIRECT_PROBE = 5               # max candidate conversations opened when looking for a 1:1 for an announcement
READBACK_TRIES, READBACK_WAIT = 4, 5.0
SENT_SLACK = 120                   # readback: my latest message must be no earlier than this many seconds before clicking Send (clock skew)
CLEAR_POLLS = 6                    # after clearing, wait up to this many seconds for the draft to be saved as empty
DUP_WINDOW = 24 * 3600
# ^ Duplicate check only counts identical text I sent within this window (an older "Thank you!" does not block a new one);
#   the "outcome unknown" marker written before clicking Send also blocks for this long.
PRIOR_IDS_CAP = 200                # max ids of my pre-send messages kept in the result (the API's first page has ~20 anyway)
SLEEP = time.sleep
INPUT = "document.querySelector('[data-testid=\":msg-input-text\"]')"
SEND = "document.querySelector('[data-testid=\":msg-send-message\"]')"


# ---------------------------------------------------------------- pure functions

def norm(s: str) -> str:
    """For comparison: drop zero-width / non-breaking spaces and collapse whitespace (Klasso's stored line breaks may differ from the input box)."""
    s = (s or "").replace("​", "").replace("﻿", "").replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


def text_key(s: str) -> str:
    """Text comparison key (dedupe / readback): drop zero-width / NBSP, collapse whitespace within each line, drop blank lines, join with
    newlines. Line breaks must match (collapsing them to spaces would accept a different line split); blank-line count is ignored (Klasso inserts zero-width blank lines in paragraphs)."""
    s = (s or "").replace("\u200b", "").replace("\ufeff", "").replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(x for x in (re.sub(r"[ \t\f\v]+", " ", ln).strip() for ln in s.split("\n")) if x)


def norm_api(s: str, markup: str = "") -> str:
    """API content -> comparison key; non-PLAIN_TEXT (rich text) first turns break-like tags into newlines, strips tags, unescapes entities."""
    if markup and markup.upper() != "PLAIN_TEXT":
        s = re.sub(r"(?i)<br\s*/?>|</(p|div|li)>", "\n", s or "")
        s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return text_key(s)


def body_lines(body: str) -> list[str]:
    """Body -> lines (trailing whitespace and leading/trailing blank lines removed); the input box is typed and compared line by line."""
    lines = [ln.rstrip() for ln in (body or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def box_matches(box_text: str, body: str) -> bool:
    """Input box innerText matches the text line by line (tolerating only trailing whitespace, NBSP, leading/trailing blank lines)."""
    return body_lines((box_text or "").replace("\xa0", " ").replace("​", "")) == body_lines(body)


def check_params(params: dict) -> tuple[str, str, str, str]:
    conv = str(params.get("conv_id") or "").strip()
    body = str(params.get("body") or "")
    teacher = re.sub(r"\s+", " ", str(params.get("teacher") or "")).strip()
    tid = str(params.get("teacher_id") or "").strip()
    if not CONV_RE.fullmatch(conv):
        raise BeforeEffectError("conv_id 不是 Klasso 会话 id(形如 conv.01M…),回哪个会话认不准,没发")
    if not body_lines(body):
        raise BeforeEffectError("正文是空的,没发")
    if len(body) > MAX_BODY:
        raise BeforeEffectError(f"正文超过 {MAX_BODY} 字,没发")
    if tid and not PERSON_RE.fullmatch(tid):
        raise BeforeEffectError("teacher_id 格式不对(形如 person.<uuid>),没发")
    return conv, body, teacher, tid


def parse_bodies(bodies: list[dict]) -> dict:
    """The page's own ss2_gql responses -> {"me": my person id, "convs": {id: conversation}, "list": [list summaries]}.
    Conversation = {id, can_reply, author_id, owner_ids, members, people: {id: name}, messages: [{id, author_id, text, created}]}."""
    out: dict = {"me": "", "convs": {}, "list": []}
    for b in bodies:
        try:
            d = json.loads(b.get("body") or "").get("data") or {}
        except (ValueError, AttributeError, RecursionError):
            continue
        if not isinstance(d, dict):
            continue
        p = d.get("person")
        p = p.get("person") if isinstance(p, dict) else None
        if isinstance(p, dict) and "canInitiateConversations" in p and PERSON_RE.fullmatch(str(p.get("id") or "")):
            out["me"] = p["id"]
        c = d.get("conversation")
        c = c.get("conversation") if isinstance(c, dict) else None
        if isinstance(c, dict) and isinstance(c.get("id"), str):
            conv = _conv(c)
            if conv:
                out["convs"][conv["id"]] = conv
        cs = d.get("conversationsSearch")
        try:
            edges = cs["conversationsConnection"]["edges"] if isinstance(cs, dict) else []
        except (KeyError, TypeError):
            edges = []
        for e in edges if isinstance(edges, list) else []:
            x = e.get("conversation") if isinstance(e, dict) else None
            if isinstance(x, dict) and isinstance(x.get("id"), str):
                out["list"].append({"id": x["id"], "members": x.get("membersCount"), "author_id": str(x.get("authorId") or ""),
                                    "owner_ids": [str(i) for i in x.get("ownerIds") or []]})
    return out


def _conv(c: dict) -> dict | None:
    try:
        edges = c["messagesConnection"]["edges"]
    except (KeyError, TypeError):
        return None
    people = {}
    pc = c.get("peopleConnection") if isinstance(c.get("peopleConnection"), dict) else {}
    for e in pc.get("edges") or []:
        if isinstance(e, dict):
            person = e.get("person") if isinstance(e.get("person"), dict) else {}
            pid = str(e.get("personId") or person.get("id") or "")
            if pid:
                people[pid] = re.sub(r"\s+", " ", str(person.get("displayName") or "")).strip()
    msgs = []
    for e in edges if isinstance(edges, list) else []:
        m = e.get("message") if isinstance(e, dict) else None
        if isinstance(m, dict) and isinstance(m.get("id"), str) and not m.get("isRemoved"):
            msgs.append({"id": m["id"], "author_id": str(m.get("authorId") or ""), "created": str(m.get("createDate") or ""),
                         "text": norm_api(str(m.get("content") or ""), str(m.get("markupType") or ""))})
    msgs.sort(key=lambda x: x["created"])
    perm = c.get("permissions") if isinstance(c.get("permissions"), dict) else {}
    return {"id": c["id"], "can_reply": perm.get("canReply"), "author_id": str(c.get("authorId") or ""),
            "owner_ids": [str(i) for i in c.get("ownerIds") or []], "members": c.get("membersCount"),
            "people": people, "messages": msgs}


def teacher_of(conv: dict, me: str, teacher_id: str) -> str:
    """Teacher to reply to: a pinned teacher_id wins (if it is me, _resolve refuses; never silently switch people — the confirm card names the pinned person);
    otherwise announcement = its author, 1:1 = the other person; unidentifiable group chat = ""."""
    if teacher_id:
        return teacher_id
    if conv.get("can_reply") is False:
        return conv.get("author_id") or ""
    others = [p for p in conv.get("people") or {} if p != me]
    return others[0] if len(others) == 1 else ""


def is_direct(conv: dict, me: str, teacher: str) -> bool:
    """1:1 = can reply, API member count exactly 2 (member lists may be paged/truncated, so `people` alone can make a group look like two), members = {me, teacher}."""
    return conv.get("can_reply") is True and conv.get("members") == 2 and set(conv.get("people") or {}) == {me, teacher}


def direct_candidates(listing: list[dict], teacher: str) -> list[str]:
    """Conversations in the list that may be "me 1:1 with this teacher" (2 people, teacher is creator or owner); must be opened to verify members."""
    return [x["id"] for x in listing
            if x.get("members") == 2 and (teacher == x.get("author_id") or teacher in (x.get("owner_ids") or []))]


def mine(conv: dict, me: str) -> list[dict]:
    return [m for m in conv.get("messages") or [] if m["author_id"] == me]


def last_other_at(*convs: dict, me: str) -> float | None:
    """Timestamp of the latest message by someone else (the teacher) in these conversations; none / unreadable = None."""
    ts = [t for c in convs if c for m in c.get("messages") or [] if m["author_id"] != me and (t := _epoch(m["created"])) is not None]
    return max(ts) if ts else None


def already_sent(conv: dict, me: str, body: str, now: float, after: float | None = None) -> dict | None:
    """A message I sent in this conversation, after the teacher's latest message and within DUP_WINDOW, identical to the text (lost receipt / it did go out last time) -> that message; else None.
    after = teacher's latest timestamp (the later of trigger and target conversation: when an announcement is redirected to a 1:1, the new announcement lives elsewhere);
    if the teacher wrote again since, the same reply is a new one and is not blocked; unreadable timestamps also count (prefer not sending and letting Alex check over a double send)."""
    want = text_key(body)
    msgs = conv.get("messages") or []
    last_other = max((i for i, m in enumerate(msgs) if m["author_id"] != me), default=-1)
    hit = [m for m in msgs[last_other + 1:] if m["author_id"] == me and m["text"] == want
           and (_epoch(m["created"]) or now) >= now - DUP_WINDOW and (after is None or (_epoch(m["created"]) or now) > after)]
    return hit[-1] if hit else None


def _epoch(created: str) -> float | None:
    try:
        return datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ---------------------------------------------------------------- "outcome unknown" marker
# Before clicking Send, record (target conversation, text key, time); verify deletes it on readback. A leftover marker = Send was clicked but never confirmed (unknown / process died).
# The receipt store only blocks the same request_id; a second confirmation from Alex is a new request_id, and while the Klasso API has not yet shown the message, dedupe cannot catch it -> this marker does.

def pending_path() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "klasso_reply" / "pending.json"


def _pending_load() -> list[dict]:
    """Unreadable (bad JSON / wrong shape) -> raise ValueError; never treat it as "no marker" (prefer not sending)."""
    p = pending_path()
    if not p.exists():
        return []
    d = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(d, list) or not all(isinstance(x, dict) for x in d):
        raise ValueError("pending.json has the wrong shape")
    return d


def _pending_save(items: list[dict]) -> None:
    p = pending_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _newer_teacher(x: dict, after: float | None, conv: dict | None, me: str) -> bool:
    """A new teacher message after the marker = a new reply, not blocked; only if we can prove the teacher's message is later than the message our last Send produced. Unprovable -> block.
    Evidence compares Klasso createDate with Klasso createDate only: the message from the last Send already shows in the target conversation — sent by me, text = marker text key,
    not among my messages when the marker was written (`before_ids`), later than the teacher's latest at marker time (`other_at`, excludes older identical messages from paging); take the latest such. The teacher's latest must be later than it.
    Never compare only against the pre-send other_at: a teacher message between reading and clicking Send, or our own message delayed in the API, would both be later -> double send.
    Never convert via local clocks (skew between this host / gateway / message store cannot prove anything).
    Message not yet visible (not sent / API delay), other_at missing, or legacy markers without before_ids = unprovable -> block."""
    seen, before = x.get("other_at"), x.get("before_ids")
    if after is None or seen is None or not isinstance(before, list) or not conv or not me:
        return False
    old = set(before)
    sent = [t for m in mine(conv, me) if m["text"] == x.get("key") and m["id"] not in old
            and (t := _epoch(m["created"])) is not None and t > float(seen)]
    return bool(sent) and after > max(sent)


def pending_hit(conv_id: str, body: str, now: float, after: float | None = None, conv: dict | None = None,
                me: str = "") -> dict | None:
    """The marker for the same conversation and text, Send clicked within DUP_WINDOW and not confirmed by readback; not blocking if the last sent message is visible and the teacher wrote after it.
    conv = the freshly read target conversation (to find the last sent message), me = me."""
    key = text_key(body)
    hit = [x for x in _pending_load() if x.get("conv_id") == conv_id and x.get("key") == key
           and float(x.get("ts") or 0) >= now - DUP_WINDOW and not _newer_teacher(x, after, conv, me)]
    return hit[-1] if hit else None


def pending_mark(conv_id: str, body: str, now: float, request_id: str = "", other_at: float | None = None,
                 before_ids: list | None = None) -> None:
    """before_ids = ids of my existing messages in the target conversation when the marker was written (excluded when identifying "the message from the last Send" next time); None = not recorded, never provable."""
    items = [x for x in _pending_load() if float(x.get("ts") or 0) >= now - DUP_WINDOW]
    items.append({"conv_id": conv_id, "key": text_key(body), "ts": now, "request_id": request_id, "other_at": other_at,
                  "before_ids": list(before_ids) if before_ids is not None else None})
    _pending_save(items)


def pending_clear(conv_id: str, body: str, ts: float) -> None:
    """This Send was confirmed by readback -> delete only the marker written this time (same conversation, same text, ts = this sent_at);
    never delete all markers by conversation + text: checking an old message would also delete a later unknown-outcome marker. Failure to delete only over-blocks."""
    key = text_key(body)
    with contextlib.suppress(OSError, ValueError):
        items = _pending_load()
        keep = [x for x in items if not (x.get("conv_id") == conv_id and x.get("key") == key and float(x.get("ts") or 0) == ts)]
        if len(keep) != len(items):
            _pending_save(keep)


# ---------------------------------------------------------------- browser (real impl via friday CDP; tests inject a fake SESSION)

class Browser:
    """Page operations within one session; `pg` = the page object from owned_tab."""

    def __init__(self, pg):
        self.pg = pg
        self.last_clear = ""
        self.typed = False                 # typed into the box this run (only then do we clear it: never touch someone else's draft)

    def load(self, conv_id: str, wait: float = 7.0) -> dict:
        """Open the conversation page and capture the page's own API responses (Network domain, read only) -> parse_bodies result + href."""
        self.pg.navigate(CONV_URL + conv_id, 1)
        self.pg.net_pump(wait)
        out = parse_bodies(self.pg.net_bodies(API_RE, limit=120))
        if conv_id not in out["convs"]:                      # slow: wait a bit longer
            self.pg.net_pump(wait)
            more = parse_bodies(self.pg.net_bodies(API_RE, limit=120))
            out["convs"].update(more["convs"])
            out["me"] = out["me"] or more["me"]
            out["list"] = out["list"] or more["list"]
        out["href"] = self.pg.evaluate("location.href") or ""
        return out

    def box_label(self) -> str:
        return self.pg.evaluate(f"(()=>{{const e={INPUT}; return e ? (e.getAttribute('aria-label')||'') : ''}})()") or ""

    def box_text(self) -> str:
        return self.pg.evaluate(f"(()=>{{const e={INPUT}; return e ? e.innerText : ''}})()") or ""

    def clear(self) -> None:
        """Clear the input box (Klasso keeps drafts in localStorage, so opening a conversation may restore an old draft; select-all + delete leaves a <br> and Send stays enabled);
        React syncs via the input event."""
        # Also catch errors thrown by the page's own input listener (returns err:...); the caller checks box_text to decide whether it cleared
        r = self.pg.evaluate(f"(()=>{{const e={INPUT}; if(!e) return 'none'; e.innerHTML=''; "
                             f"try {{ e.dispatchEvent(new InputEvent('input', {{bubbles:true}})); }} catch (x) {{ return 'err:' + x; }} "
                             f"return 'ok'}})()")
        if r != "ok":
            self.last_clear = str(r)[:120]
        for _ in range(CLEAR_POLLS):                         # draft saving is debounced 1-2 s (measured): wait until it is saved empty, else the draft survives closing the tab
            SLEEP(1.0)
            if not self.draft():
                return

    def draft(self) -> str:
        """This conversation's draft in localStorage (`messaging:draftText:<me>:<conv>`; only in the friday browser, teachers cannot see it)."""
        return self.pg.evaluate("(()=>{const c=(location.pathname.match(/conv\\.[A-Za-z0-9]+/)||[''])[0]; if(!c) return '';"
                                "for (const k of Object.keys(localStorage)) { if (k.startsWith('messaging:draftText:') && k.endsWith(':'+c)) {"
                                "const v=localStorage.getItem(k)||''; return (v==='\"\"'||v==='\"<br>\"') ? '' : v; } } return ''})()") or ""

    def type(self, body: str) -> None:
        """Type line by line: Input.insertText (never key events — Enter may send), with execCommand insertLineBreak between lines."""
        self.typed = True
        self.pg.click(INPUT)
        for i, line in enumerate(body_lines(body)):
            if i:
                self.pg.evaluate("document.execCommand('insertLineBreak')")
            if line:
                self.pg.call("Input.insertText", text=line)
        SLEEP(0.5)

    def send_enabled(self) -> bool:
        return bool(self.pg.evaluate(f"(()=>{{const s={SEND}; return !!s && !s.disabled}})()"))

    def click_send(self) -> None:
        self.pg.click(SEND)


@contextlib.contextmanager
def _cdp_session():
    from .school_search import _klasso
    sw = _klasso()
    import cdp
    with cdp.tunnel(sw.FRIDAY_SSH, sw.CDP_PORT) as port:
        cdp.patrol(port, lambda *a: None)
        with cdp.owned_tab(port, "about:blank", task="klasso_reply") as pg:
            pg.net_enable()
            yield Browser(pg)


SESSION = _cdp_session


# ---------------------------------------------------------------- handler / verify

def _resolve(b, conv_id: str, teacher_id: str) -> tuple[dict, str, str, dict]:
    """-> (conversation to send in, me, teacher id, trigger conversation). All before clicking anything; every error is BeforeEffectError.
    Error texts below are relayed to Alex in Feishu, so they stay Chinese by design."""
    page = b.load(conv_id)
    href = page.get("href") or ""
    if "klasso.example" not in href or "/c/" not in href:
        raise BeforeEffectError(f"没停在 Klasso 会话页(href={href[:60]}),Klasso 登录可能失效,没发")
    src = page["convs"].get(conv_id)
    me = page.get("me") or ""
    if src is None:
        raise BeforeEffectError("没读到这条会话(接口没截到 / 会话不在了),没发")
    if not me:
        raise BeforeEffectError("认不出 Klasso 登录的是谁(接口里没有本人 person),没发")
    if teacher_id and teacher_id == me:
        raise BeforeEffectError("通知里钉的「老师」是你自己(那轮最新一条是你发的),认不准回哪位老师,没发")
    teacher = teacher_of(src, me, teacher_id)
    people = src.get("people") or {}
    can = src.get("can_reply")
    if can not in (True, False):
        raise BeforeEffectError("读不到这条会话能不能回复(接口形状变了),没发")
    if can is True and teacher and teacher not in people:
        raise BeforeEffectError("钉的老师不在这条会话里,没发")
    if can is True and teacher and is_direct(src, me, teacher):     # 1:1: send in this conversation
        return src, me, teacher, src
    kind = "公告" if can is False else f"群聊({len(people)} 人)"
    if not teacher:
        raise BeforeEffectError(f"这是{kind},认不出要回的是哪位老师,没发")
    # Announcement (Klasso only allows "Privately reply") / group chat (would reach other parents/teachers while the confirm card names only the teacher):
    # send only to an existing 1:1 conversation with this teacher (never create a conversation on Alex's behalf)
    for cid in direct_candidates(page.get("list") or [], teacher)[:MAX_DIRECT_PROBE]:
        dc = b.load(cid)["convs"].get(cid)
        if dc and is_direct(dc, me, teacher):
            return dc, me, teacher, src
    name = people.get(teacher) or "老师"
    raise BeforeEffectError(f"这是{kind},只回 {name} 一个人要发在你们的一对一会话里,Klasso 里没找到和 {name} 的一对一会话,"
                            "没发 —— 请 Alex 在 Klasso 里点那条消息的「Privately reply」自己发")


def _prepare(b, conv_id: str, body: str, teacher_name: str, teacher_id: str) -> tuple[dict, dict | None]:
    """All steps before clicking Send -> (result skeleton, previously sent message / None). On return the box holds exactly the text (untouched when already_sent)."""
    dest, me, teacher, src = _resolve(b, conv_id, teacher_id)
    people = dest.get("people") or {}
    name = people.get(teacher, "") if teacher else ""
    if teacher_name and teacher and teacher == teacher_id and name and norm(name) != norm(teacher_name):
        raise BeforeEffectError(f"钉的老师名字({teacher_name})和会话里的({people[teacher]})对不上,没发")
    if teacher_name and teacher and teacher != teacher_id and norm(name) != norm(teacher_name):
        # No valid pinned teacher_id, recipient inferred from the conversation (announcement = creator, maybe not this announcement's teacher): names must match
        raise BeforeEffectError(f"通知里的老师是 {teacher_name},按会话推断出的收件人是 {name or '(读不到名字)'},对不上,没发")
    out = {"conv_id": dest["id"], "source_conv": conv_id, "teacher": name, "teacher_id": teacher,
           "members": len(people), "via_direct": dest["id"] != conv_id,
           # readback only accepts messages outside these (if Send did nothing, do not mistake an older identical reply for this one)
           "before_ids": [m["id"] for m in mine(dest, me)][-PRIOR_IDS_CAP:]}
    now, after = time.time(), last_other_at(src, dest, me=me)
    out["other_at"] = after                                # teacher's latest (Klasso clock), stored in the marker to detect "teacher wrote again" next time
    prior = already_sent(dest, me, body, now, after)
    if prior is not None:                                  # already visible in Klasso = read back, so the marker does not block
        return out, prior
    try:
        pend = pending_hit(dest["id"], body, now, after, dest, me)
    except (OSError, ValueError) as e:
        raise BeforeEffectError(f"读不了上次的发送记录({type(e).__name__}),为防发两遍没发") from None
    if pend is not None:
        ago = max(0, int((now - float(pend.get("ts") or 0)) // 60))
        raise BeforeEffectError(f"{ago} 分钟前在同一会话点过 Send 发同样的原文,结果不明(Klasso 里还没看到),为防发两遍这次没发 —— "
                                "请 Alex 先去 Klasso 看那条发出去没有;没发出去就自己在 Klasso 发,或换个说法再让我发")
    label = norm(b.box_label())
    if not label:
        raise BeforeEffectError("会话页上没有输入框(可能不允许回复),没发")
    if len(people) == 2 and name and norm(name) not in label:
        raise BeforeEffectError(f"输入框写的是「{label[:60]}」,不是发给 {name},没发")
    old = text_key(b.box_text())
    if old and old != text_key(body):                      # someone else's draft (never clear it for Alex: cleared drafts cannot be recovered)
        raise BeforeEffectError("输入框里有一段没发的草稿(不是这次的原文),没动它、没发 —— 请在 friday 的 Klasso 里先处理那段草稿")
    if not old:                                            # box already holds exactly this text (leftover from last time): do not clear or retype, use it
        b.clear()
        if text_key(b.box_text()):
            raise BeforeEffectError("输入框清不空,没发")
        b.type(body)
    if not box_matches(b.box_text(), body):
        if getattr(b, "typed", False):
            b.clear()
        raise BeforeEffectError("输入框里的字和原文对不上(这次输入的已清掉),没发")
    if not b.send_enabled():
        if getattr(b, "typed", False):
            b.clear()
        raise BeforeEffectError("Send 按钮不可点(这次输入的已清掉),没发")
    return out, None


def send_reply(params: dict, ctx) -> dict:
    if ctx.actor != OWNER_ACTOR:
        raise BeforeEffectError("Klasso 回老师只能由 Alex 确认后发(这次不是 Alex,没发)")
    conv_id, body, teacher_name, teacher_id = check_params(params)
    try:
        cm = SESSION()
        b = cm.__enter__()
    except (OSError, RuntimeError, ValueError) as e:
        raise BeforeEffectError(f"连不上 friday 上的 Klasso 浏览器:{type(e).__name__}") from None
    try:
        try:
            out, prior = _prepare(b, conv_id, body, teacher_name, teacher_id)
        except BeforeEffectError:
            raise
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as e:
            with contextlib.suppress(Exception):
                if getattr(b, "typed", False):
                    b.clear()
            raise BeforeEffectError(f"发前操作 Klasso 页面出错:{type(e).__name__}: {str(e)[:120]}") from None
        if prior is not None:                              # it did go out last time (lost receipt / sent manually): do not resend
            return {**out, "already_sent": True, "message_id": prior["id"], "sent_at": _epoch(prior["created"]) or 0}
        sent_at = time.time()
        try:                                               # write the "outcome unknown" marker before clicking (deleted on readback); cannot write = do not click
            pending_mark(out["conv_id"], body, sent_at, str(getattr(ctx, "request_id", "") or ""), out.get("other_at"),
                         out.get("before_ids"))
        except (OSError, ValueError) as e:
            with contextlib.suppress(Exception):
                if getattr(b, "typed", False):
                    b.clear()
            raise BeforeEffectError(f"记不了发送记录({type(e).__name__}),为防发两遍没发") from None
        b.click_send()                                     # from here on any error = unknown (recorded by the executor), never retried
        SLEEP(2.0)
        return {**out, "already_sent": False, "sent_at": sent_at}
    finally:
        with contextlib.suppress(Exception):               # failing to close the tab does not change the result (Send was or was not clicked)
            cm.__exit__(None, None, None)


def verify(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Readback: reopen the conversation; my latest message = the text and no earlier than SENT_SLACK seconds before Send (already_sent accepts that message)."""
    conv_id = str(result.get("conv_id") or "")
    if not CONV_RE.fullmatch(conv_id):
        return False, {"error": "result has no conversation id"}
    want = text_key(str(params.get("body") or ""))
    since = float(result.get("sent_at") or 0) - SENT_SLACK
    last: dict = {}
    with SESSION() as b:
        for i in range(READBACK_TRIES):
            page = b.load(conv_id)
            conv = page["convs"].get(conv_id)
            me = page.get("me") or ""
            my = mine(conv, me) if conv and me else []
            if result.get("already_sent"):                 # found before sending: accept that message if still present and matching
                my = [m for m in my if m["id"] == result.get("message_id")]
            else:                                          # Send clicked this run: accept only messages that did not exist before
                before = set(result.get("before_ids") or [])
                my = [m for m in my if m["id"] not in before]
            if my:
                m = my[-1]
                last = {"message_id": m["id"], "created": m["created"], "text": m["text"][:200]}
                ts = _epoch(m["created"])
                if m["text"] == want and (result.get("already_sent") or (ts is not None and ts >= since)):
                    if not result.get("already_sent"):     # already_sent wrote no marker; never delete another run's marker based on an old message
                        pending_clear(conv_id, str(params.get("body") or ""), float(result.get("sent_at") or 0))
                    return True, {"conv_id": conv_id, "message_id": m["id"], "created": m["created"], "match": True}
            if i < READBACK_TRIES - 1:
                SLEEP(READBACK_WAIT)
    return False, {"conv_id": conv_id, "error": "my latest message in the conversation is not this text", **({"last_mine": last} if last else {})}


def pin(args: dict) -> tuple[dict | None, str]:
    """Called before Feishu ConfirmGate suspends (bot.PIN_HOOKS): validate params first, do not suspend if invalid (no browser connection; suspending must be fast)."""
    try:
        conv, body, teacher, tid = check_params(args)
    except BeforeEffectError as e:
        return None, str(e)
    return {"conv_id": conv, "body": body, **({"teacher": teacher} if teacher else {}),
            **({"teacher_id": tid} if tid else {})}, ""


def rehearse(params: dict) -> dict:
    """Live rehearsal (never clicks Send): run every pre-send step (read conversation, identify teacher, find 1:1 for announcements, dedupe, clear, type, read box back = text),
    then clear the box. For live testing and debugging: `bin/gideon-python -m gideon.connectors.klasso_reply rehearse <conv_id> <body>`."""
    conv_id, body, teacher_name, teacher_id = check_params(params)
    with SESSION() as b:
        try:
            out, prior = _prepare(b, conv_id, body, teacher_name, teacher_id)
        finally:
            if getattr(b, "typed", False):
                b.clear()
        left, draft = b.box_text(), b.draft()
    return {**out, "would_send": prior is None, "already_sent": prior is not None, "box_after_clear": left, "draft_after_clear": draft}


def readback(conv_id: str, message_id: str, body: str) -> tuple[bool, dict]:
    """Read-only check of the readback path: run verify treating an existing message of mine as an already_sent result."""
    return verify({"body": body}, {"conv_id": conv_id, "already_sent": True, "message_id": message_id}, None)


def main(argv=None) -> int:
    import sys
    a = list(sys.argv[1:] if argv is None else argv)
    if len(a) >= 3 and a[0] == "rehearse":
        r = rehearse({"conv_id": a[1], "body": a[2], **({"teacher_id": a[3]} if len(a) > 3 else {})})
    elif len(a) == 4 and a[0] == "readback":
        r = readback(a[1], a[2], a[3])
    else:
        print("usage: rehearse <conv_id> <body> [teacher_id] | readback <conv_id> <message_id> <text>")
        return 2
    print(json.dumps(r, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
