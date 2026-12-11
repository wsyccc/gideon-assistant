# -*- coding: utf-8 -*-
"""feishu.recent_threads: read-only; reads recent threads and replies by bot / time window / keyword, to answer
"check whether Elsa's recent conversations went wrong".

- Data source = Lark API (chats the bot is in): chat ids come from messages the bot already handled (chat_id of the
  last few entries in seen.json, covering DMs) plus the list of groups the bot is in.
- Alex only (other actors are refused); read-only, sends nothing; each text is truncated and the total is capped so
  the model context is not flooded.
- Judging "off-topic answer / lost context" is left to the model reading the result; this only groups messages by
  thread and marks who spoke (human / bot).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from ..core.executor import BeforeEffectError
from .feishu import Feishu, FeishuError, parse_message

OWNER = "alex"
BOTS = ("elsa", "system")
SEEN_PROBE = 5          # how many trailing seen.json messages to probe for chat_id
MAX_THREADS = 20
MAX_TEXT = 300
MAX_MSGS_PER_THREAD = 12


def _state_dir(bot: str) -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    p = Path(base) / "feishu"
    return p / "system" if bot == "system" else p


def _fs(bot: str) -> Feishu:
    from .. import notifycat
    from ..notifyfeishu import default_fs_for
    return default_fs_for(notifycat.load().bots[bot])


def chat_ids(fs, bot: str, state: Path | None = None) -> list[str]:
    """Chats the bot is in: chat_id of the latest seen messages (DMs) + its group list."""
    out: list[str] = []
    try:
        seen = json.loads(((state or _state_dir(bot)) / "seen.json").read_text())
    except (OSError, ValueError):
        seen = []
    for mid in reversed(seen[-SEEN_PROBE:]):
        try:
            raw = fs.get_message_raw(mid) or {}
        except FeishuError:
            continue
        if raw.get("chat_id") and raw["chat_id"] not in out:
            out.append(raw["chat_id"])
    try:
        for c in fs.list_chats():
            if c not in out:
                out.append(c)
    except FeishuError:
        pass
    return out


def collect(fs, chats: list[str], *, since: float, keyword: str = "", limit_threads: int = MAX_THREADS) -> list[dict]:
    """Messages after `since` in each chat -> grouped by thread_id (a message without a thread is its own group), newest activity first."""
    groups: dict[str, list[dict]] = {}
    for cid in chats:
        for m in fs.chat_messages(cid, start=int(since), limit=100):
            p = parse_message(m)
            p["role"] = "bot" if p["from_bot"] else "human"
            p["text"] = p["text"][:MAX_TEXT]
            key = m.get("thread_id") or m.get("root_id") or p["id"]
            groups.setdefault(key, []).append(p)
    kw = keyword.strip().lower()
    threads = []
    for key, msgs in groups.items():
        msgs.sort(key=lambda x: int(x["ts"] or 0))
        if kw and not any(kw in x["text"].lower() for x in msgs):
            continue
        threads.append({"thread": key, "last_ts": int(msgs[-1]["ts"] or 0), "n": len(msgs),
                        "messages": [{"role": x["role"], "ts": x["ts"], "text": x["text"]} for x in msgs[-MAX_MSGS_PER_THREAD:]]})
    threads.sort(key=lambda t: t["last_ts"], reverse=True)
    return threads[:limit_threads]


def recent_threads(params, ctx, *, fs=None, now=time.time):
    if getattr(ctx, "actor", None) != OWNER:
        raise BeforeEffectError("Only Alex can read bot conversations")
    bot = str(params.get("bot") or "elsa").lower()
    if bot not in BOTS:
        raise BeforeEffectError(f"bot must be one of {'/'.join(BOTS)}")
    try:
        hours = float(params.get("hours") or 48)
    except (TypeError, ValueError):
        raise BeforeEffectError("hours must be a number") from None
    hours = min(max(hours, 1), 24 * 14)
    try:
        fs = fs or _fs(bot)
        chats = chat_ids(fs, bot)
        if not chats:
            raise BeforeEffectError("No chats found for this bot (seen is empty and it is in no group)")
        threads = collect(fs, chats, since=now() - hours * 3600, keyword=str(params.get("keyword") or ""))
    except FeishuError as e:
        raise BeforeEffectError(f"Lark read failed: {e}") from None
    return {"bot": bot, "hours": hours, "chats": len(chats), "threads": threads, "count": len(threads)}
