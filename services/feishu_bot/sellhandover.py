# -*- coding: utf-8 -*-
"""A "photo + resale request" received in the system bot's direct chat -> handed to Elsa's resale flow (manual: docs/design/idle-chat-sell.md).

Images are fetched with the system app (the Elsa app cannot read this chat); listing creation / copy go through `sell.handle`, the preview goes to Alex's private chat via Elsa, one reply in the original thread.
When unsure, a fixed reply asks to send it to Elsa, ⛔ no handing to the chat model (it would call idle.register from the old entry and set the sale price to the original price). All code checks, no model.

Replay a missed message (read-only by default): `bin/gideon-python services/feishu_bot/sellhandover.py <message_id> [--real]`.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import fcntl
import hashlib
import sys
import tempfile
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from feishu_bot import bot as B, cardconfirm as CC, sysbot

from gideon.config import registry
from gideon.connectors.feishu import Feishu
from gideon.core import identity
from gideon.doctor import hook as DH
from gideon.idle import sell

#: Elsa client factory for sending previews (tests inject; None = the real one)
ELSA_FS = None

ASK_ELSA = "要代卖请把照片和那句话(卖多少加币)发到 Elsa 私聊;这边什么都没登记。"
#: resale wording with a photo inside a reply usually refers to the listing already open: ⛔ open another
DONE = "这件交给 Elsa 代卖了"
REPLIED = "改正在代卖的那件,请在 Elsa 私聊回复它的预览;要新开一件,把照片和那句话单独发到 Elsa 私聊。这边什么都没动。"


@contextlib.contextmanager
def _locked():
    """The live bot and the replay command are two processes: "check then create" by message id must be serialized across them."""
    with (B.state_dir() / "sell_handover.lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)      # closing the file unlocks
        yield


def _opened(store, mids: set[str]) -> str | None:
    """Read back after an error: which listing this message opened (photos stored); "" = none; None = unreadable."""
    try:
        for r in store.list():
            ch = (r.get("draft") or {}).get("chat") or {}
            if mids & set(ch.get("srcs") or ()) and ch.get("photos") and r["status"] != "withdrawn":
                return r["id"]
    except Exception:
        return None
    return ""


def _merged_into(store, mid: str) -> str:
    """Which listing this message was already merged into as an addition (recorded only in `chat.edit_mids`, invisible to the srcs check); "" = none."""
    for r in store.list():
        ch = (r.get("draft") or {}).get("chat") or {}
        if mid and mid in (ch.get("edit_mids") or ()) and r["status"] != "withdrawn":
            return r["id"]
    return ""


def takes(turn) -> bool:
    return bool(turn.system and not turn.group and turn.actor.id == CC.OWNER_ACTOR and turn.ev.get("images")
                and sell.mentions_selling(turn.ev.get("text") or ""))


def route(turn) -> str | None:
    """Node of the `feishu-turn` graph."""
    if not takes(turn):
        return None
    if turn.superseded():
        return "superseded"
    out = run(turn.ev, turn.fs, turn.idle_store, superseded=turn.superseded)
    if out is None:
        return "superseded"
    turn.say(out, raw=True)          # final reply assembled by code (listing id / where to reply), ⛔ through the rewrite outlet
    DH.turn_done(thread=turn.key, mid=turn.mid, actor=turn.actor.id, reply=out, path="sell-handover")
    return "sell-handover"


def run(ev: dict, system_fs, idle_store=None, *, superseded=None) -> str | None:
    """-> the text to reply in the system bot's original thread; None = voided by a newer message in the thread while queued, nothing done.
    A rerun of the same message is deduped by message id (`chat.srcs`), ⛔ no second listing."""
    if ev.get("root_id") or ev.get("parent_id"):
        return REPLIED
    text = str(ev.get("text") or "").strip()
    if not sell.is_new_listing(text):
        return ASK_ELSA
    why = sell.parse_price(text)[1]
    if why:
        return f"{why}。{ASK_ELSA}"
    try:
        ctx = B._sell_context((ELSA_FS or Feishu)(), idle_store)
    except Exception as e:
        print(f"feishu-bot: sell-handover cannot reach the item store {type(e).__name__}", file=sys.stderr)
        ctx = None
    if ctx is None:
        return f"读不到物品库,这件没开成。{ASK_ELSA}"
    try:
        with tempfile.TemporaryDirectory() as tmp, B._sell_turn(), _locked():
            if superseded and superseded():      # they added something while we waited for the lock: let the merged batch decide again
                return None
            # use a one-off inbox: images in Elsa's inbox belong to the Elsa app and the system app cannot fetch them
            ctx = dataclasses.replace(ctx, fetch=system_fs.message_resource, inbox=sell.Inbox(Path(tmp) / "inbox.json"))
            into = _merged_into(ctx.store, str(ev.get("message_id", "")))
            if into:
                return f"这条已经并进 {into} 了,没再开一件。"
            out = sell.handle(ctx, ev, who={"open_id": ""}, action="start")   # empty open_id = preview goes to Alex on the Elsa side
    except Exception as e:
        print(f"feishu-bot: sell-handover exception {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
        out = f"⛔ 转给 Elsa 代卖时出错了({type(e).__name__})。"
    if not out or out.startswith("⛔"):
        got = _opened(ctx.store, {str(m) for m in (ev.get("merged_ids") or [ev.get("message_id", "")]) if m})
        if got == "":
            return f"{out or '⛔ 这件没开成。'}\n请把照片和那句话发到 Elsa 私聊。"
        state = f"已经登记成 {got}" if got else "写没写进去我读不到"
        return f"{out or '⛔ 这步没走完。'}\n{state},先别重发照片(会开成两件);Elsa 私聊过一小时还没预览,再跟我说一声。"
    out = out.replace("完整预览在上面。", "完整预览发到 Elsa 私聊了。")
    return f"{DONE}:{out}\n改稿和「发吧」请在 Elsa 私聊里回复那条预览,这里不用再回。"


def main(argv: list[str] | None = None, *, fs=None, idle_store=None, reg=None) -> int:
    ap = argparse.ArgumentParser(description="Replay one resale message with photos from the system bot's direct chat (read-only by default)")
    ap.add_argument("message_id")
    ap.add_argument("--real", action="store_true", help="really create the listing, send the Elsa preview, reply in the original thread")
    a = ap.parse_args(argv)
    from feishu_bot import listener as L
    if fs is None:
        from gideon import notifycat
        from gideon.connectors.feishu import load_secret
        b = notifycat.load().bots["system"]
        fs = Feishu(app_id=b.app_id, secret_fn=lambda: load_secret(b.secret_name))
    raw = fs.get_message_raw(a.message_id, user_id_type="union_id")
    ev = L.item_to_event(raw) if raw else None
    if ev is None:
        print("cannot read this message (or the bot sent it itself)", file=sys.stderr)
        return 1
    try:                                       # replay only messages Alex sent
        actor = identity.actor_for_principal(reg or registry(), sysbot.SYSTEM_KIND, ev["sender"]).id
    except identity.IdentityError:
        actor = ""
    if actor != CC.OWNER_ACTOR:
        print("not sent by Alex, left alone", file=sys.stderr)
        return 1
    ev["chat_type"] = "p2p"          # the message API gives no chat type; the system bot joins no group, what it can read is direct chat
    listing = bool(ev["images"]) and sell.is_new_listing(ev["text"])
    print(f"{ev['message_id']}: {len(ev['images'])} images, resale={listing}, price={sell.parse_price(ev['text'])[0]}")
    if not a.real:
        print("(read-only; add --real to create the listing and send messages)")
        return 0
    if not listing:
        print("not a resale message with photos, left alone", file=sys.stderr)
        return 1
    out = run(ev, fs, idle_store)
    # the key includes the content: a failed receipt from last time ⛔ must not swallow this successful one (Feishu dedupes by key)
    fs.reply_text(a.message_id, out, key=f"{a.message_id}:handover:{hashlib.sha256(out.encode()).hexdigest()[:12]}", in_thread=True)
    print(out)
    return 0 if out.startswith(DONE) else 1


if __name__ == "__main__":
    sys.exit(main())
