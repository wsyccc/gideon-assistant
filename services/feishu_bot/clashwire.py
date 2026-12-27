# -*- coding: utf-8 -*-
"""Wiring of the course-clash decision card (manual: "wiring" in docs/design/course-clash-card.md): feishu-bot only forwards; all rules live in the business modules.

- Button: value with `courseclash` → `services.course_change.conflict.handle_action`; with `coursechg` / `courseundo`
  → `services.course_change.cards.handle_action` (same shape: synchronous read-only snapshot for the toast, job claims and continues).
  Executor calls run as whoever pressed the button.
- Thread text: quoting / replying to the clash card with a sentence → find that card's ask id among unfinished `course-clash` threads by thread-root message id
  (the thread's message_id = card message id = thread root) → `conflict.reply` (parse + code gate + resume the interrupt awaiting the decision;
  thread lock + consuming the interrupt: of text and button only the first counts). Not found / decision store unreadable → None, the message goes to chat.
- Who may decide: clash cards are in two places — the "Mia课程通知" group (sent by Elsa; `GROUP_ACTORS` only, registered group only) and
  the old system-bot DM (Alex only); which app sent a card is the thread's `delivery_bot` (missing = system), ⛔ no cross-app handling.
  `coursechg` / `courseundo` only in the system DM, Alex only. Identity comes only from the authenticated principal, ⛔ never from self-claims in the text."""
from __future__ import annotations

import logging
import re
import sys
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

log = logging.getLogger(__name__)

CLASH_KEY = "courseclash"
NOT_CLASH_MAX = 500
QUESTION_RE = re.compile(r"(?:[?？]|吗|么|呢)[\s。.!！~～]*$")      # a question in the group ("下周起停?") is not a decision
_not_clash: dict[tuple[str, str], None] = {}   # (app, thread root) checked and not a clash card (fixed once the card is sent, ⛔ no decision-store scan per message)
COURSE_KEYS = ("coursechg", "courseundo")
KEYS = (CLASH_KEY, *COURSE_KEYS)
OWNER = "alex"                          # cards in the system-bot DM accept only them
GROUP_ACTORS = ("alex", "sam")         # who may decide clash cards in the course group


def app_of(bot_id: str) -> str:
    """Bot → value of the decision thread's `delivery_bot`."""
    return "system" if bot_id == "system" else "elsa"


def course_chat_id() -> str:
    """The registered course group (same place cards are sent from: `conflict.GROUP_CATEGORY`); unreadable / unregistered / not Elsa's → "" (nothing accepted in groups)."""
    from gideon import notifycat
    from services.course_change import conflict as X
    try:
        cat = notifycat.load().categories.get(X.GROUP_CATEGORY)
    except notifycat.NotifyConfigError as e:
        log.warning("cannot read course group registration: %s", e)
        return ""
    return cat.chat_id if cat and cat.bot == "elsa" else ""


def reply_app(ev: dict, *, bot_id: str, actor_id: str) -> str:
    """Whether this reply may decide the clash card → app name ("elsa" / "system"); no → "". No @Elsa needed in the group (quoting the card already addresses it)."""
    group = ev.get("chat_type") == "group"
    if bot_id == "system":
        return "system" if not group and actor_id == OWNER else ""
    chat = str(ev.get("chat_id") or "")
    return "elsa" if group and actor_id in GROUP_ACTORS and chat and chat == course_chat_id() else ""


def _today() -> date:
    from services.course_change import conflict as X
    return datetime.now(X.TZ).date()


def key_of(value: dict) -> str:
    return next((k for k in KEYS if value.get(k)), "")


def _refuse(text: str) -> tuple[dict, None]:
    return {"toast": {"type": "error", "content": text}}, None


def handle_action(value: dict, *, bot_id: str, actor_id: str, chat_id: str, message_id: str, patch, event_id: str, run: Callable):
    """Button callback → (callback response, job or None). actor_id = authenticated clicker ("" = unregistered); chat_id = chat in the callback;
    run(ability, args, request_id) → executor Outcome (as the clicker). Out-of-group / strangers are blocked here (business modules only look at is_owner)."""
    app = app_of(bot_id)
    if value.get(CLASH_KEY):
        from services.course_change import conflict as X
        allowed = actor_id == OWNER
        if app == "elsa":
            if not chat_id or chat_id != course_chat_id():
                return _refuse("只能在「Mia课程通知」群的那张卡上定,这里没执行")
            if actor_id not in GROUP_ACTORS:
                return _refuse("无权限:只有 Alex / Sam 能定")
            allowed = True
        return X.handle_action(value, is_owner=allowed, message_id=message_id, patch=patch, event_id=event_id, run=run,
                               delivery=app, by=actor_id)
    if app != "system":
        return _refuse("这张卡要在「Gideon 系统」私信里点,这里没执行")
    from services.course_change import cards as CD
    return CD.handle_action(value, is_owner=actor_id == OWNER, message_id=message_id, patch=patch, event_id=event_id, run=run)


def _run_cap(run: Callable) -> Callable[[str, dict, str], dict]:
    """Executor Outcome → the {status, message, replayed} the clash card wants (same as the part in conflict.handle_action)."""
    def run_cap(cap: str, params: dict, rid: str) -> dict:
        out = run(cap, params, rid)
        rec = getattr(out, "receipt", None)
        return {"status": out.status, "message": str(getattr(out, "message", ""))[:300], "replayed": bool(getattr(rec, "replayed", False))}
    return run_cap


def find_ask(root_id: str, hooks: Any, app_name: str = "system") -> tuple[str, dict]:
    """Thread-root message id → (ask id of the clash card awaiting a decision, thread state); only cards sent by app `app_name` (missing field = old system card).
    Not a clash card / finished → ("", {}); some card has no message id recorded yet (just sent)
    → ("", {"_any_thread_without_mid": True}) (not accepted this time, and ⛔ not remembered as "not a clash card"). Read-only (decision store errors are raised to the caller)."""
    from gideon import decidegraph as DG
    from services.course_change import conflict as X
    unsure = False
    with X.checkpoints() as cp:
        app = X.build_card_graph(hooks, cp)
        for tid in cp.open_threads(X.CLASH_FLOW):
            ask = tid.partition(":")[2]
            _snap, cur = DG.peek(app, X.CLASH_FLOW, ask)
            if ask and cur.get("message_id") == root_id and (cur.get("delivery_bot") or "system") == app_name:
                return ask, cur
            unsure = unsure or not cur.get("message_id")
    return "", ({"_any_thread_without_mid": True} if unsure else {})


def try_reply(ev: dict, *, run: Callable, patch: Callable | None = None, today: date | None = None, parse=None,
              hooks: Any = None, cancelled: Callable[[], bool] = lambda: False, app_name: str = "system", by: str = "") -> str | None:
    """Text in a clash-card thread → the reply to them; not the clash card's business → None (goes to chat). The caller has verified person and chat with `reply_app`.
    None when: not the thread of a clash card awaiting a decision / decision store unreadable / the model cannot tell which choice (e.g. "why is there a clash", left to chat) /
    a new message arrived while parsing (this turn is void). Parsing happens outside the decision-store connection (the model may take a minute or two, ⛔ do not hold it)."""
    # In groups only a reply targeting this card counts (typing directly in the card's thread too): quoting someone else's line in the thread saying "下周起停" is not a decision;
    # every message of a merged burst must reply to this card and none may be a question. The system DM thread has only Alex and the bot, so the thread root suffices
    text = str(ev.get("text") or "").strip()
    if app_name == "elsa":
        root = str(ev.get("parent_id") or "")
        if any(str(t) != root for t in ev.get("part_reply_to") or ()) \
                or any(QUESTION_RE.search(str(t)) for t in ev.get("parts") or [text]):
            return None
    else:
        root = str(ev.get("root_id") or ev.get("parent_id") or "")
    if not root or not text or (app_name, root) in _not_clash:
        return None
    from services.course_change import conflict as X
    try:
        h = hooks or X.real_hooks(run_cap=_run_cap(run), patcher=patch, sender=False)
        ask, cur = find_ask(root, h, app_name)
    except Exception as e:  # broad catch on purpose — decision store / config unreadable: treat as not a clash card, the message goes to chat (⛔ do not block this turn)
        log.warning("clash card lookup by thread failed %s: %s", root, type(e).__name__)
        print(f"feishu-bot: clash card lookup by thread failed {root}: {type(e).__name__}", file=sys.stderr)
        return None
    if not ask:
        # Between sending a group card and recording its message id the thread is not yet in the unfinished list: do not remember "not a clash card" for groups (quote replies are rare there; check each time)
        if app_name == "system" and not cur.get("_any_thread_without_mid"):
            _not_clash[(app_name, root)] = None
            while len(_not_clash) > NOT_CLASH_MAX:
                _not_clash.pop(next(iter(_not_clash)))
        return None
    day = today or _today()
    try:
        data = (parse or X.parse_reply_real)(text, cur.get("batch") or {}, day)
    except Exception as e:  # broad catch on purpose — parsing failed: leave it to chat, buttons still work
        log.warning("clash card %s reply parsing failed: %s", ask, type(e).__name__)
        data = None
    if not isinstance(data, dict) or not str(data.get("choice") or ""):
        return None
    if cancelled():
        return None
    try:
        _ok, msg = X.reply(ask, text, hooks=h, today=day, parse=lambda *_a: data, event=f"msg:{ev.get('message_id') or ''}", by=by)
    except Exception as e:  # broad catch on purpose — may be after claiming / editing the calendar: outcome unknown, ⛔ do not say it was not executed
        log.warning("clash card %s reply handling failed: %s", ask, type(e).__name__)
        return (f"这句处理到一半出错了({type(e).__name__}),日历可能已经改了也可能没改;"
                "先别再点按钮,看一眼卡片和日历,我核对后告诉你。")
    if not _ok and app_name == "elsa" and "处理" not in msg:
        msg += "\n(要再说一次请引用那张卡,或点卡上的按钮。)"
    return msg
