# -*- coding: utf-8 -*-
"""Graph of the consignment-sale chat (manual docs/design/idle-sell-graph.md; behaviour in idle-chat-sell.md).

Order and branches of `sell.handle` (keyword fallback path + applying the model path), `sell.model_turn` (the action the model chose),
photo removal, registration (`start`), draft edits (`_edit`), and writing copy / research / sending the preview (`_do_todo`) all live here:
a node = one read or one write, routing = named functions that only look at what nodes read back.
Regexes, texts and read / write functions stay in sell (nodes call them as `SL.<name>`). No checkpointer: draft state is in the DB (writes
always carry rev), one message runs in one pass; redelivery is recognised by message id (edit_mids / srcs), never by rerunning writes through the graph."""
from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import Any, TypedDict

from ..adapters import flowgraph as FG
from . import approvalflow as AF
from . import scrub as S
from . import sell as SL
from .store import Conflict, IdleError


def _app(state: type, entry: str, fns: tuple, *, name: str, ends: tuple = (), edges: tuple = (), branches: dict) -> Any:
    """ends = names of nodes that finish the run."""
    return FG.build(state, {f.__name__: f for f in fns}, entry=entry, name=name,
                    edges=[*edges, *((n, FG.END) for n in ends)], branches=branches)


# ================ one message (handle) ================

class HandleState(TypedDict, total=False):
    ctx: Any
    ev: dict
    who: dict
    action: str
    resolved: tuple
    text: str
    parts: list
    images: list
    sell: bool
    target: dict
    rows: list
    linked: int
    unreadable: bool
    mids: list
    repeated: bool
    spoken: bool
    skipped: list
    kind: str
    pics: list
    out: str


def _waiting(ctx) -> tuple[bool, bool]:
    """-> (inbox holds just-received photos, something is in drafting); unreadable DB counts as "yes" (conservative: never open a new one from the inbox)."""
    if not ctx.inbox.peek(SL.OWNER):
        return False, False
    try:
        return True, bool(SL.active(ctx.store))
    except Exception:
        return True, True


def intake(s: HandleState) -> dict:
    ev, action = s["ev"], s.get("action")
    text = str(ev.get("text") or "").strip()
    parts = [str(p).strip() for p in (ev.get("parts") or [text]) if str(p).strip()]
    if action is None:
        sell = SL.is_sell_request(text) or SL.fresh_listing(ev, SL.has_new_photos(ev, *_waiting(s["ctx"])))
    else:
        sell = action == "start"
    return {"text": text, "parts": parts, "images": list(ev.get("images") or []), "sell": sell}


def intake_gate(s: HandleState) -> str:
    if s["images"] and not s["sell"]:       #only images / images with other words: into the inbox first, wait for a sell message
        return "photos"
    return "sell" if s["sell"] else "turn"


def photo_target(s: HandleState) -> dict:
    ctx, ev, text, action = s["ctx"], s["ev"], s["text"], s.get("action")
    try:
        target, rows, linked = ((s.get("resolved") or SL.turn_target(ctx.store, ev))
                                if text and (SL.ADD_PHOTO_RE.search(text) if action is None else action == "add")
                                else (None, [], 0))
        if action is None and not linked and not all(SL.addressed(p, rows) for p in s["parts"]):
            target = None                #"add a photo to the school homework": not replying to a preview nor talking about this item -> never add it to the drafting one
    except Exception:  #DB unreadable: the photos still go into the inbox
        target = None
    return {"target": target}


def photo_gate(s: HandleState) -> str:
    target = s.get("target")
    return "add" if target is not None and target["status"] == "chatting" else "keep"


def add_photos(s: HandleState) -> dict:
    ctx, ev = s["ctx"], s["ev"]
    r = SL._add_photos(ctx, s["target"], s["images"], mids=list(ev.get("merged_ids") or [ev.get("message_id", "")]))
    if SL._failed(r):                   #not added: keep the photos in the inbox; saying "加上这几张" (add these) again is enough
        ctx.inbox.put(SL.OWNER, s["images"])
    return {"out": r}


def keep_photos(s: HandleState) -> dict:
    s["ctx"].inbox.put(SL.OWNER, s["images"])
    return {"out": "" if not s["text"] else None}      #images only get no text reply (just a reaction), so not every picture draws a sentence


def register(s: HandleState) -> dict:
    ctx, ev, text, images = s["ctx"], s["ev"], s["text"], s["images"]
    pics = ctx.inbox.peek(SL.OWNER)
    pics += [x for x in images if (x["mid"], x["key"]) not in {(p["mid"], p["key"]) for p in pics}]
    pics = pics[-SL.MAX_PHOTOS:]        #over the limit drop the oldest: old inbox photos must not push out the ones in this message
    try:                                 #go into start even without images: a rerun of a batch (photos already taken) must dedupe first, added words still edit the draft
        mids = list(ev.get("merged_ids") or [ev.get("message_id", "")])
        out = SL.start(ctx, text, pics, {**s["who"], "mids": mids, "parts": list(ev.get("parts") or [text])[-len(mids):],
                                         "replayed": bool(ev.get("replayed"))})
    except IdleError as e:
        out = f"⛔ {e}"
    return {"pics": pics, "out": out}


def after_register(s: HandleState) -> str:
    out = s["out"]
    if out == SL.NO_PHOTO:
        return "no_photo"
    if out.startswith(SL.DUP_MARK):         #redelivery / rerun: leave the inbox alone (don't add these images, don't clear photos sent since for another item)
        return "dup"
    return "refused" if out.startswith("⛔") else "started"


def asked_photo(s: HandleState) -> dict:
    return {}


def duplicate(s: HandleState) -> dict:
    return {"out": s["out"][len(SL.DUP_MARK):]}


def refused(s: HandleState) -> dict:       #not opened this time (bad price / download failed): photos stay in the inbox, say it again
    if s["images"]:
        s["ctx"].inbox.put(SL.OWNER, s["images"])
    return {}


def started(s: HandleState) -> dict:
    s["ctx"].inbox.take(SL.OWNER, s["pics"])
    return {}


def locate(s: HandleState) -> dict:
    try:
        target, rows, linked = s.get("resolved") or SL.turn_target(s["ctx"].store, s["ev"])
    except Exception as e:  #DB unreadable: non-selling messages must not be blocked, take the normal path
        print(f"idle-sell: failed to read items in drafting {type(e).__name__}")
        return {"unreadable": True}
    return {"target": target, "rows": rows, "linked": linked}


def locate_gate(s: HandleState) -> str:
    if s.get("unreadable"):
        return "unreadable"
    if s["linked"] == -1 and s.get("target") is not None:   #replying to the preview of an item no longer in drafting
        return "gone"
    return "found" if s["rows"] else "nothing"


def not_ours(s: HandleState) -> dict:      #unrelated to selling: normal path
    return {"out": None}


def gone(s: HandleState) -> dict:
    target = s["target"]
    if s.get("action") is None and SL.classify(s["text"]) == "other" and not s["images"]:
        return {"out": None}
    return {"out": f"你回复的是 {target['name']}({target['id']})的预览,那件现在是 {target['status']},不在定稿,没动它。"}


def dedupe(s: HandleState) -> dict:
    """Same comment redelivered (handled but cut off before marking it read): don't apply twice; in a batch mixed with handled messages, look only at new ones."""
    ev, parts, text, target = s["ev"], s["parts"], s["text"], s.get("target")
    mids = [str(m) for m in (ev.get("merged_ids") or [ev.get("message_id", "")]) if m]
    if target is not None and mids:
        done = SL._done(target["draft"]["chat"])
        if all(m in done for m in mids):
            return {"repeated": True}
        if len(mids) == len(parts) > 1:
            parts = [p for m, p in zip(mids, parts) if m not in done]
            text = parts[-1] if len(parts) == 1 else text
        mids = [m for m in mids if m not in done]
    return {"mids": mids, "parts": parts, "text": text}


def dedupe_gate(s: HandleState) -> str:
    if s.get("repeated"):
        return "repeated"
    #not replying to a preview: only take messages about this item (deals / school / long questions are never draft edits)
    return "address" if s.get("action") is None and not s["linked"] else "read"


def repeated(s: HandleState) -> dict:
    return {"out": f"这条已经按你说的处理过了,现在是 v{s['target']['draft']['chat'].get('version')}。"}


def address(s: HandleState) -> dict:
    """Messages in a batch from other topics ("school registration fee C$80", "what time is school out tomorrow") must not be parsed with it; topic-less additions ("that number was USD") stay."""
    parts, rows = s["parts"], s["rows"]
    spoken = any(SL.addressed(p, rows) for p in parts)
    skipped = [i for i, p in enumerate(parts) if not SL.addressed(p, rows) and SL.OFFTOPIC_RE.search(p)]
    return {"spoken": spoken, "skipped": skipped}


def address_gate(s: HandleState) -> str:
    if not s["spoken"]:
        return "ignore"                      #normal path
    return "mixed" if s["skipped"] else "read"


def mixed(s: HandleState) -> dict:
    """Rerun only the messages about this item, and say in the reply which ones weren't handled."""
    parts, mids, drop = s["parts"], s["mids"], s["skipped"]
    keep = [i for i in range(len(parts)) if i not in drop]
    kept_mids = [mids[i] for i in keep] if len(mids) == len(parts) else mids
    out = SL.handle(s["ctx"], {**s["ev"], "text": "\n".join(parts[i] for i in keep), "parts": [parts[i] for i in keep],
                               "merged_ids": kept_mids}, who=s["who"], resolved=(s.get("target"), s["rows"], s["linked"]))
    if out is None:
        return {"out": None}
    skipped = "、".join(f"「{parts[i]}」" for i in drop)
    return {"out": f"{out}\n另外{skipped}不是代卖的事,这次没处理,请单独再说一次。"}


def read_kind(s: HandleState) -> dict:
    parts, text, action = s["parts"], s["text"], s.get("action")
    kinds = [SL.classify(p) for p in parts] if action is None else [action]
    if action is None and len(parts) > 1:     #fallback: a "发吧" (send it) in a batch can't approve changes not seen yet
        kind = "edit" if "edit" in kinds or "approve" in kinds and len(set(kinds)) > 1 else kinds[-1]
        if "edit" not in kinds and "approve" in kinds and any(SL._QUOTE_OR_ASK_RE.search(p) for p in parts):
            kind = "vague"      #a confirmation inside a batch with quotes / questions: just ask back, never call the model to edit
        text = ";".join(parts) if kind == "edit" else parts[-1]
    else:
        kind = kinds[0] if kinds else "other"
    return {"kind": kind, "text": text}


def kind_gate(s: HandleState) -> str:
    kind = s["kind"]
    if kind == "other":                       #anything replying to a preview is a comment
        return "comment" if s["linked"] and s.get("target") is not None else "chitchat"
    if s.get("target") is None:
        return "which"
    return kind if kind in ("cancel", "hold", "vague", "approve") else "edit"


def which_item(s: HandleState) -> dict:
    rows = s["rows"]
    ids = "、".join(f"{r['name']}({r['id']})" for r in rows)
    return {"out": f"现在有 {len(rows)} 件在定稿:{ids}。请直接回复对应那条预览说,免得弄混。"}


def comment(s: HandleState) -> dict:
    return {"out": SL._edit(s["ctx"], s["target"], s["text"], mids=s["mids"], replayed=bool(s["ev"].get("replayed")))}


def cancel(s: HandleState) -> dict:
    return {}


_ASK_TAIL_RE = re.compile(r"[吗么]\W*$")     #"不卖了吗" (not selling?) is a question even without a question mark
_SAY_CANCEL = "请明确说「不卖了」，我再撤掉整件。"


def cancel_gate(s: HandleState) -> str:
    """「台灯不卖了」 (not selling the lamp): without naming this item never withdraw the drafting one (withdrawn can't be undone)."""
    named = SL.CANCEL_RE.fullmatch(SL.norm(s["text"])) or SL._names_it(s["text"], s["rows"], strict=True)
    if s.get("action") is None and not s["linked"] and not named:
        return "unnamed"
    asked = SL._QUOTE_OR_ASK_RE.search(s["text"]) or _ASK_TAIL_RE.search(s["text"])
    return "asked" if s.get("action") is None and asked else "withdraw"


def ask_cancel(s: HandleState) -> dict:      #"不卖了？" is asking, not withdrawing
    return {"out": _SAY_CANCEL}


def withdraw(s: HandleState) -> dict:
    target = s["target"]
    try:
        s["ctx"].store.transition(target["id"], "withdrawn", expect="chatting", expect_rev=target["rev"])
    except Conflict:
        return {"out": "这件刚被处理过,没再动。"}
    return {"out": f"好,{target['name']}({target['id']})不卖了,已撤下,⛔ 不会交 Muse。"}


def hold(s: HandleState) -> dict:
    target = s["target"]
    v = target["draft"]["chat"].get("version")
    return {"out": f"好,先不发。{target['name']} 还在定稿(v{v}),随时说要改什么,或回「发吧」。"}


def vague(s: HandleState) -> dict:
    v = s["target"]["draft"]["chat"].get("version")
    return {"out": f"我得确认一下:是要按 v{v} 发出去吗?要发请回「发吧」或「没问题」;要改直接说改哪里。"}


def consent(s: HandleState) -> dict:
    return {}


def consent_gate(s: HandleState) -> str:
    if s["ev"].get("replayed"):
        return "replayed"
    ev = s["ev"]
    if not SL.publish_reply_matches(ev, s["target"], s["linked"], required=ev.get("require_preview_reply", False)):
        return "not_reply"
    return "approve"


def replayed(s: HandleState) -> dict:
    return {"out": "这条是重放的消息。请核对最新预览，再回「发吧」。"}


def not_reply(s: HandleState) -> dict:
    return {"out": "请直接回复最新预览确认发布。"}


def approved(s: HandleState) -> dict:
    try:
        return {"out": SL.approve(s["ctx"], s["target"], s["linked"], src=str(s["ev"].get("message_id") or ""))}
    except Conflict:
        return {"out": "这件刚被改过,没发。请看最新预览再回「发吧」。"}


def edit(s: HandleState) -> dict:
    #a named item ("change this one's title") that wasn't changed must be told; only short messages with no extractable change pass
    replied = bool(s["linked"]) or s.get("action") is not None or SL._names_it(s["text"], s["rows"])
    return {"out": SL._edit(s["ctx"], s["target"], s["text"], mids=s["mids"], replied=replied,
                            replayed=bool(s["ev"].get("replayed")))}


@functools.cache
def handle_graph() -> Any:
    ends = ("add_photos", "keep_photos", "asked_photo", "duplicate", "refused", "started", "not_ours", "gone", "repeated",
            "mixed", "which_item", "comment", "ask_cancel", "withdraw", "hold", "vague", "replayed", "not_reply", "approved", "edit")
    return _app(HandleState, "intake",
                (intake, photo_target, add_photos, keep_photos, register, asked_photo, duplicate, refused, started, locate,
                 not_ours, gone, dedupe, repeated, address, mixed, read_kind, which_item, comment, cancel, ask_cancel, withdraw,
                 hold, vague,
                 consent, replayed, not_reply, approved, edit),
                name="idle-sell", ends=ends,
                branches={"intake": (intake_gate, {"photos": "photo_target", "sell": "register", "turn": "locate"}),
                          "photo_target": (photo_gate, {"add": "add_photos", "keep": "keep_photos"}),
                          "register": (after_register, {"no_photo": "asked_photo", "dup": "duplicate", "refused": "refused",
                                                        "started": "started"}),
                          "locate": (locate_gate, {"unreadable": "not_ours", "gone": "gone", "nothing": "not_ours",
                                                   "found": "dedupe"}),
                          "dedupe": (dedupe_gate, {"repeated": "repeated", "address": "address", "read": "read_kind"}),
                          "address": (address_gate, {"ignore": "not_ours", "mixed": "mixed", "read": "read_kind"}),
                          "read_kind": (kind_gate, {"comment": "comment", "chitchat": "not_ours", "which": "which_item",
                                                    "cancel": "cancel", "hold": "hold", "vague": "vague",
                                                    "approve": "consent", "edit": "edit"}),
                          "cancel": (cancel_gate, {"unnamed": "not_ours", "asked": "ask_cancel", "withdraw": "withdraw"}),
                          "consent": (consent_gate, {"replayed": "replayed", "not_reply": "not_reply",
                                                     "approve": "approved"})})


def handle(ctx, ev: dict, *, who: dict, action: str | None = None, resolved=None) -> str | None:
    return AF.isolated(handle_graph(), {"ctx": ctx, "ev": ev, "who": who, "action": action, "resolved": resolved})


# ================ the action the model chose (model_turn) ================

class TurnState(TypedDict, total=False):
    ctx: Any
    ev: dict
    actions: tuple
    snapshot: dict
    cancelled: Any
    said: str
    parts: list
    who: dict
    has_photos: bool   #this message carries images or the inbox has just-received photos
    action: str
    resolved: tuple
    target: dict
    linked: int
    pics: list
    repeated: bool
    sealed: bool
    comment: str
    out: str


def turn_intake(s: TurnState) -> dict:
    ev = s["ev"]
    said = ev["text"]
    parts = [p.strip() for p in ev.get("parts") or [said] if p.strip()]
    if len(parts) > 1:
        said = "\n".join(parts)
        ev = {**ev, "text": said}
    has_photos = SL.has_new_photos(ev, *_waiting(s["ctx"]))
    return {"ev": ev, "said": said, "parts": parts, "who": {"open_id": ev["sender"]}, "has_photos": has_photos,
            "action": s["actions"][0].removeprefix("idle_")}


def turn_gate(s: TurnState) -> str:
    action = s["action"]
    if action == "inbox" and not s["ev"].get("images"):
        return "no_photo"
    if action == "start" and not (SL.is_sell_request(s["said"]) or SL.fresh_listing(s["ev"], s.get("has_photos"))):
        return "not_sell"
    return "register" if action in {"start", "inbox"} else "existing"


def no_photo(s: TurnState) -> dict:
    return {"out": "这条没收到照片，请重新附图。"}


def not_sell(s: TurnState) -> dict:
    if s["ev"].get("images"):
        s["ctx"].inbox.put(SL.OWNER, s["ev"]["images"])
    return {"out": "请明确说要代卖这件物品。我还没登记。"}


def turn_register(s: TurnState) -> dict:
    return {"out": SL.handle(s["ctx"], s["ev"], who=s["who"], action=s["action"]) or ""}


def turn_target(s: TurnState) -> dict:
    resolved = SL.turn_target(s["ctx"].store, s["ev"])
    target, _, linked = resolved
    return {"resolved": resolved, "target": target, "linked": linked}


def _any_version(s: TurnState) -> bool:
    """Exception when the current preview wasn't read: only changing the floor price (it isn't in the ad, so any version is the same)."""
    return s["actions"] == ("idle_edit",) and SL.floor_only(s["said"]) and s["linked"] in (
        -2, int(s["target"]["draft"]["chat"].get("version") or 0))


def target_gate(s: TurnState) -> str:
    target, snapshot, actions = s.get("target"), s["snapshot"], s["actions"]
    if not target or not snapshot:
        return "no_target"
    if (target["id"], target["rev"], target["status"]) != (snapshot["id"], snapshot["rev"], "chatting"):
        return "changed"
    if s["cancelled"]():
        return "cancelled"
    linked, action, images = s["linked"], s["action"], s["ev"].get("images")
    any_version = _any_version(s)
    if linked == -2 and actions != ("idle_hold",) and not any_version:
        return "unread"
    if images and action != "add":
        return "new_photos"
    if linked and linked != target["draft"]["chat"]["version"] and actions != ("idle_hold",) and not any_version:
        return "old_preview"
    if action in ("publish", "cancel"):
        return action
    if action == "add" and not SL.ADD_PHOTO_RE.search(s["said"]):
        return "add_unclear"
    if action == "add" and not images:
        return "add_from_inbox"
    if "idle_drop" in actions:          #no copy yet means no preview to match: go to the edit graph, code deletes directly
        return "edit" if "compose" in target["draft"]["chat"].get("todo", []) else "drop"
    return "edit" if "idle_edit" in actions else "passthrough"


def no_target(s: TurnState) -> dict:
    return {"out": "请回复要处理的那件物品的最新预览，当前没法确定是哪件。"}


def changed(s: TurnState) -> dict:
    return {"out": "这件物品的状态已变，请看最新预览再说一次。"}


def stopped(s: TurnState) -> dict:
    return {"out": ""}


def unread(s: TurnState) -> dict:          #the current preview wasn't read: don't treat it as "old preview"
    ctx, ev = s["ctx"], s["ev"]
    kept = ""
    if ev.get("images"):                             #attached photos go into the inbox first, never dropped (say "加上" (add) on the new preview to add them)
        ctx.inbox.put(SL.OWNER, ev["images"])
        kept = "这次附的照片我先存着,在新预览上说「加上这几张」再加。"
    if set(s["actions"]) - {"idle_publish", "idle_hold"}:     #came with a comment: say it was not executed, not just "resending"
        kept += "这条意见还没执行，请在新预览上再说一次。"
    if ev.get("replayed"):
        return {"out": "这条是重放的消息，你回复的预览也没读回。请核对最新预览。" + kept}
    return {"out": SL.resend_unread(ctx, s["target"], str(ev.get("message_id") or "")) + kept}


def new_photos(s: TurnState) -> dict:
    s["ctx"].inbox.put(SL.OWNER, s["ev"]["images"])
    return {"out": "这条还带了新照片。请指定要加哪些图，再确认新版。"}


def old_preview(s: TurnState) -> dict:
    return {"out": "你回复的是旧预览，请核对最新预览后再处理。"}


def publish_check(s: TurnState) -> dict:
    return {}


def publish_gate(s: TurnState) -> str:
    """Publishing only accepts authorisation for the current content from Alex's own message."""
    if s["ev"].get("replayed"):
        return "replayed"
    said = s["said"]
    if len(s["parts"]) != 1 or not SL.APPROVE_RE.fullmatch(SL.norm(said)) or SL._QUOTE_OR_ASK_RE.search(said):
        return "unclear"
    return "seal" if SL.publish_reply_matches(s["ev"], s["target"], s["linked"]) else "not_reply"


def turn_replayed(s: TurnState) -> dict:
    return {"out": "这条是重放的消息。请核对最新预览，再回「发吧」。"}


def publish_unclear(s: TurnState) -> dict:
    return {"out": "请明确说「发吧」，或直接回复最新预览告诉我要改哪里。"}


def turn_not_reply(s: TurnState) -> dict:
    return {"out": "请直接回复最新预览确认发布。"}


def seal(s: TurnState) -> dict:
    cancelled_ = s["cancelled"]
    return {"sealed": bool(s["ev"].get("seal", lambda: not cancelled_())())}


def seal_gate(s: TurnState) -> str:
    return "sealed" if s["sealed"] else "lost"


def seal_lost(s: TurnState) -> dict:
    return {"out": ""}


def publish(s: TurnState) -> dict:
    return {"out": SL.approve(s["ctx"], s["target"], s["linked"])}


def cancel_check(s: TurnState) -> dict:
    return {}


def turn_cancel_gate(s: TurnState) -> str:
    said = s["said"]
    exact = SL.CANCEL_RE.fullmatch(SL.norm(said)) and not SL._QUOTE_OR_ASK_RE.search(said)     #quotes / questions never cancel
    return "confirmed" if exact else "unclear"


def cancel_unclear(s: TurnState) -> dict:
    return {"out": _SAY_CANCEL}


def passthrough(s: TurnState) -> dict:
    return {"out": SL.handle(s["ctx"], s["ev"], who=s["who"], action=s["action"], resolved=s["resolved"]) or ""}


def add_unclear(s: TurnState) -> dict:
    if s["ev"].get("images"):
        s["ctx"].inbox.put(SL.OWNER, s["ev"]["images"])
    return {"out": "请明确说要把照片加到这件物品。"}


def inbox_look(s: TurnState) -> dict:
    ev = s["ev"]
    mids = ev.get("merged_ids") or [ev["message_id"]]
    if set(mids) & SL._done(s["target"]["draft"]["chat"]):
        return {"repeated": True}
    return {"pics": s["ctx"].inbox.peek(SL.OWNER)}


def inbox_gate(s: TurnState) -> str:
    if s.get("repeated"):
        return "seen"
    return "add" if s["pics"] else "empty"


def add_seen(s: TurnState) -> dict:
    return {"out": "这条加图意见已有处理记录，请核对最新预览。"}


def add_empty(s: TurnState) -> dict:
    return {"out": "请把要加的照片附在这条意见上。"}


def add_inbox(s: TurnState) -> dict:
    ctx, ev = s["ctx"], s["ev"]
    out = SL._add_photos(ctx, s["target"], s["pics"], mids=ev.get("merged_ids") or [ev["message_id"]])
    if not SL._failed(out):
        ctx.inbox.take(SL.OWNER, s["pics"])
    return {"out": out}


def drop_prepare(s: TurnState) -> dict:
    """In a batch only one message may say which photos to delete (others like "don't send yet"), otherwise ask to put it in one."""
    ev, parts = s["ev"], s["parts"]
    if len(parts) > 1:
        edits = [SL._HOLD_CLAUSE.sub("", p) for p in parts if not SL.HOLD_RE.fullmatch(p)]
        if len(edits) != 1:
            return {"out": "请在最新预览上把要删的照片写在一条消息里。"}
        ev = {**ev, "text": edits[0]}
    return {"ev": ev}


def drop_gate(s: TurnState) -> str:
    return "split" if s.get("out") else "drop"


def drop_split(s: TurnState) -> dict:
    return {}


def turn_drop(s: TurnState) -> dict:
    return {"out": SL._model_drop(s["ctx"], s["ev"], s["target"], s["linked"], publish="idle_publish" in s["actions"],
                                  cancelled=s["cancelled"])}


def edit_prepare(s: TurnState) -> dict:
    return {"comment": SL._HOLD_CLAUSE.sub("", SL._PUBLISH_SUFFIX.sub("", s["said"]))}


def edit_gate(s: TurnState) -> str:
    comment_ = s["comment"]
    return "vague" if not comment_ or SL.VAGUE_RE.fullmatch(SL.norm(comment_)) else "edit"


def edit_vague(s: TurnState) -> dict:
    return {"out": "请直接说要改哪一项和改成什么。草稿没有改动。"}


def turn_edit(s: TurnState) -> dict:
    ev, comment_, actions = s["ev"], s["comment"], s["actions"]
    out = SL.handle(s["ctx"], {**ev, "text": comment_, "parts": [comment_]}, who=s["who"], action="edit",
                    resolved=s["resolved"]) or ""
    if "idle_publish" in actions:
        return {"out": out + " 价格或文案可能已变，请核对最新预览，再回「发吧」。"}
    return {"out": ("先保留草稿。 " if "idle_hold" in actions else "") + out}


@functools.cache
def turn_graph() -> Any:
    ends = ("no_photo", "not_sell", "turn_register", "no_target", "changed", "stopped", "unread", "new_photos",
            "old_preview", "turn_replayed", "publish_unclear", "turn_not_reply", "seal_lost", "publish", "cancel_unclear",
            "passthrough", "add_unclear", "add_seen", "add_empty", "add_inbox", "drop_split", "turn_drop", "edit_vague",
            "turn_edit")
    return _app(TurnState, "turn_intake",
                (turn_intake, no_photo, not_sell, turn_register, turn_target, no_target, changed, stopped, unread,
                 new_photos, old_preview, publish_check, turn_replayed, publish_unclear, turn_not_reply, seal, seal_lost,
                 publish, cancel_check, cancel_unclear, passthrough, add_unclear, inbox_look, add_seen, add_empty, add_inbox,
                 drop_prepare, drop_split, turn_drop, edit_prepare, edit_vague, turn_edit),
                name="idle-sell-model", ends=ends,
                branches={"turn_intake": (turn_gate, {"no_photo": "no_photo", "not_sell": "not_sell",
                                                      "register": "turn_register", "existing": "turn_target"}),
                          "turn_target": (target_gate, {"no_target": "no_target", "changed": "changed",
                                                        "cancelled": "stopped", "unread": "unread",
                                                        "new_photos": "new_photos", "old_preview": "old_preview",
                                                        "publish": "publish_check", "cancel": "cancel_check",
                                                        "add_unclear": "add_unclear", "add_from_inbox": "inbox_look",
                                                        "drop": "drop_prepare", "edit": "edit_prepare",
                                                        "passthrough": "passthrough"}),
                          "publish_check": (publish_gate, {"replayed": "turn_replayed", "unclear": "publish_unclear",
                                                           "not_reply": "turn_not_reply", "seal": "seal"}),
                          "seal": (seal_gate, {"sealed": "publish", "lost": "seal_lost"}),
                          "cancel_check": (turn_cancel_gate, {"confirmed": "passthrough", "unclear": "cancel_unclear"}),
                          "inbox_look": (inbox_gate, {"seen": "add_seen", "add": "add_inbox", "empty": "add_empty"}),
                          "drop_prepare": (drop_gate, {"split": "drop_split", "drop": "turn_drop"}),
                          "edit_prepare": (edit_gate, {"vague": "edit_vague", "edit": "turn_edit"})})


def model_turn(ctx, ev: dict, actions: tuple, snapshot: dict | None, *, cancelled) -> str:
    return AF.isolated(turn_graph(), {"ctx": ctx, "ev": ev, "actions": actions, "snapshot": snapshot,
                                      "cancelled": cancelled})


# ================ delete photos (explicit which ones; with "发吧" the new version must be read back before finalising) ================

class DropState(TypedDict, total=False):
    ctx: Any
    ev: dict
    target: dict
    linked: int
    publish: bool
    cancelled: Any
    drop: list
    consent: bool
    said: str
    confirm_now: bool
    unchanged: bool
    saved: dict
    sealed: bool
    out: str


def drop_look(s: DropState) -> dict:
    return {}


def drop_check(s: DropState) -> str:
    target, ev, chat = s["target"], s["ev"], s["target"]["draft"]["chat"]
    if s["linked"] and s["linked"] != chat["version"]:
        return "old"
    if not SL._shown(target):
        return "unshown"
    mids = ev.get("merged_ids") or [ev["message_id"]]
    return "seen" if set(mids) & SL._done(chat) else "parse"


def drop_old(s: DropState) -> dict:
    return {"out": "你回复的是旧预览，请在最新预览上指出要删的照片。"}


def drop_unshown(s: DropState) -> dict:
    return {"out": "最新预览还未确认送达，请等它发到后再选照片。"}


def drop_seen(s: DropState) -> dict:
    return {"out": "这条意见已有处理记录，请核对最新预览。"}


def drop_parse(s: DropState) -> dict:
    """Only complete, unquoted original words; numbering and publish authorisation are checked by code."""
    photos = s["target"]["draft"]["chat"]["photos"]
    said = SL._HOLD_CLAUSE.sub("", s["ev"]["text"].strip())
    match = SL._DROP_KEEP_REQUEST.fullmatch(said)
    suffix = SL._PUBLISH_SUFFIX.search(said)
    drop = SL.drop_only(said[:suffix.start()] if suffix else said, len(photos)) if not any(c in said for c in "?？") else None
    consent_ = bool(suffix and drop and not any(c in said for c in "\"'“”‘’「」『』《》"))
    if match:
        remove, keep = int(match["drop"]), int(match["keep"])
        if remove != keep and {remove, keep} == set(range(1, len(photos) + 1)) and (
            not match["reason"] or int(match["reason"]) == remove
        ):
            drop, consent_ = [remove], bool(match["publish"])
    return {"said": said, "drop": drop or [], "consent": consent_}


def drop_parsed(s: DropState) -> str:
    return "apply" if s["drop"] else "unclear"


def drop_unclear(s: DropState) -> dict:
    return {"out": "请按最新预览明确说要删哪几张，并至少留一张。照片没改。"}


def drop_apply(s: DropState) -> dict:
    ctx, ev, target, linked = s["ctx"], s["ev"], s["target"], s["linked"]
    draft = target["draft"]
    chat = draft["chat"]
    photos = chat["photos"]
    mids = ev.get("merged_ids") or [ev["message_id"]]
    remaining = [p for i, p in enumerate(photos, 1) if i not in s["drop"]]
    revised = {**draft, "images": [Path(p).name for p in remaining],
               "chat": SL._with_mids({**chat, "photos": remaining}, mids)}
    confirm_now = (s["publish"] and s["consent"] and s["said"] == ev["text"].strip() and linked == chat["version"]
                   and len(mids) == 1 and not ev.get("replayed") and SL.publish_reply_matches(ev, target, linked)
                   and not s["cancelled"]())
    saved = SL.send(ctx, SL._write(ctx.store, target, revised), verify=confirm_now)
    unchanged = SL._shown(saved) and SL.listing_of(draft) == {**SL.listing_of(saved["draft"]),
                                                             "photos": [Path(p).name for p in photos]}
    return {"confirm_now": bool(confirm_now), "saved": saved, "unchanged": bool(unchanged)}


def drop_applied(s: DropState) -> str:
    if not SL._shown(s["saved"]):
        return "unconfirmed"
    return "seal" if s["confirm_now"] and s["unchanged"] else "report"


def drop_unconfirmed(s: DropState) -> dict:
    return {"out": "照片已删，新预览还未确认送达。请等预览并重新确认发布。"}


def drop_seal(s: DropState) -> dict:
    ev, cancelled_ = s["ev"], s["cancelled"]
    sealed = ev.get("seal_preview", lambda _: ev.get("seal", lambda: not cancelled_())())
    return {"sealed": bool(sealed(s["saved"]["draft"]["chat"]["shown"]["mid"]))}


def drop_sealed(s: DropState) -> str:
    return "approve" if s["sealed"] else "report"


def _dropped(s: DropState) -> str:
    return f"照片已删，新预览是 v{s['saved']['draft']['chat']['version']}。"


def drop_approve(s: DropState) -> dict:
    saved = s["saved"]
    return {"out": _dropped(s) + SL.approve(s["ctx"], saved, saved["draft"]["chat"]["version"])}


def drop_report(s: DropState) -> dict:
    return {"out": _dropped(s) + ("请核对这版，再回「发吧」。" if s["publish"] else "草稿保留，等你确认。")}


@functools.cache
def drop_graph() -> Any:
    ends = ("drop_old", "drop_unshown", "drop_seen", "drop_unclear", "drop_unconfirmed", "drop_approve", "drop_report")
    return _app(DropState, "drop_look",
                (drop_look, drop_old, drop_unshown, drop_seen, drop_parse, drop_unclear, drop_apply, drop_unconfirmed,
                 drop_seal, drop_approve, drop_report),
                name="idle-sell-drop", ends=ends,
                branches={"drop_look": (drop_check, {"old": "drop_old", "unshown": "drop_unshown", "seen": "drop_seen",
                                                     "parse": "drop_parse"}),
                          "drop_parse": (drop_parsed, {"apply": "drop_apply", "unclear": "drop_unclear"}),
                          "drop_apply": (drop_applied, {"unconfirmed": "drop_unconfirmed", "seal": "drop_seal",
                                                        "report": "drop_report"}),
                          "drop_seal": (drop_sealed, {"approve": "drop_approve", "report": "drop_report"})})


def model_drop(ctx, ev: dict, target: dict, linked: int, *, publish: bool, cancelled) -> str:
    return AF.isolated(drop_graph(), {"ctx": ctx, "ev": ev, "target": target, "linked": linked, "publish": publish,
                                      "cancelled": cancelled})


# ================ register a new item (start) ================

class StartState(TypedDict, total=False):
    ctx: Any
    text: str
    images: list
    who: dict
    price: float
    why: str
    note: str
    compare: bool
    srcs: list
    it: dict
    n: int
    out: str


def price_read(s: StartState) -> dict:
    price, why, note, compare = SL._pricing_request(s["text"])
    return {"price": price, "why": why, "note": note, "compare": compare}


def price_gate(s: StartState) -> str:
    return "bad_price" if s["why"] else "ok"


def bad_price(s: StartState) -> dict:
    return {"out": f"⛔ {s['why']}。照片我先留着(30 分钟内),再说一句就行。"}


def known(s: StartState) -> dict:
    """Same message redelivered / batch rerun (merged batch contains old messages) / restarted because the reply didn't go out: never register twice."""
    srcs = [str(x) for x in (s["who"].get("mids") or ()) if x]
    out = SL._already_registered(s["ctx"], s["text"], s["images"], s["who"], srcs) if srcs else None
    return {"srcs": srcs, "out": out}


def known_gate(s: StartState) -> str:
    if s.get("out") is not None:
        return "registered"
    return "create" if s["images"] else "no_photo"


def already(s: StartState) -> dict:
    return {}


def need_photo(s: StartState) -> dict:
    return {"out": SL.NO_PHOTO}


def create(s: StartState) -> dict:
    ctx, text, images, who, price = s["ctx"], s["text"], s["images"], s["who"], s.get("price")
    floor = SL.parse_floor(text)
    draft = {"title": "", "price_cad": SL._price_val(price) if price else None, "description_en": "",
             "category": "Other", "condition": "Used - Good", **S.pickup_fields(),
             "images": [], "chat": {"owner": SL.OWNER, "open_id": who.get("open_id", ""), "srcs": s["srcs"],
                                    "photo_srcs": [f"{x['mid']}:{x['key']}" for x in images[:SL.MAX_PHOTOS]],
                                    "said": text[:500], "version": 0, "photos": [], "previews": [], "price_note": s["note"],
                                    "todo": ["compose"] + (["price"] if price is None or s["compare"] else []),
                                    "at": ctx.now().isoformat(timespec="seconds")}}
    return {"it": ctx.store.add(name="代卖物品", notes=f"Elsa 代卖:{text[:300]}", floor_cad=floor, status="chatting",
                                draft=draft)}


def fetch_photos(s: StartState) -> dict:
    """Download photos -> write to DB; on download failure withdraw the entry (recorded as image download failed, the same sentence can retry) and raise."""
    ctx, it = s["ctx"], s["it"]
    try:
        photos = SL._download(ctx, s["images"], ctx.photo_root / it["id"])
    except IdleError:
        ctx.store.transition(it["id"], "withdrawn", expect="chatting", expect_rev=it["rev"],
                             draft={**it["draft"], "chat": {**it["draft"]["chat"], "download_failed": True}})
        raise
    d = {**it["draft"], "images": [Path(p).name for p in photos], "chat": {**it["draft"]["chat"], "photos": photos}}
    return {"it": SL._write(ctx.store, it, d), "n": len(photos)}


def fill(s: StartState) -> dict:
    return {"it": SL._do_todo(s["ctx"], s["it"])}


def filled(s: StartState) -> str:
    todo = s["it"]["draft"]["chat"]["todo"]
    if "compose" in todo:
        return "writing"
    if "price" in todo:
        return "pricing" if s.get("price") is not None else "no_price"
    return "shown" if SL._shown(s["it"]) else "unsent"


def _head(s: StartState) -> str:
    return f"收到,{s['n']} 张照片已存好,登记为 {s['it']['id']}。"


def tell_writing(s: StartState) -> dict:
    fail = s["it"]["draft"]["chat"].get("compose_fail") or {}
    if fail.get("parked"):
        where = "卡在哪单独发你了" if fail.get("mid") else f"卡在:{fail.get('why')}。回复说想怎么写,我再写"
        return {"out": _head(s) + f"英文文案没写出来,预览还发不了,{where}。"}
    return {"out": _head(s) + "英文文案这次没写出来,我稍后自动重写,写好发你完整预览。"}


def tell_pricing(s: StartState) -> dict:
    return {"out": _head(s) + f"先用你的意向价 C${SL._money(s['price'])}。我会查二手行情，把参考价放进完整预览。"}


def tell_no_price(s: StartState) -> dict:
    return {"out": _head(s) + "你没说价格,我去查同款二手行情定价,查好发你完整预览(也可以直接告诉我卖多少加币)。"}


def tell_shown(s: StartState) -> dict:
    return {"out": _head(s) + "完整预览在上面。"}


def tell_unsent(s: StartState) -> dict:
    return {"out": _head(s) + "预览这次没发出去,我稍后自动重发。"}


@functools.cache
def start_graph() -> Any:
    ends = ("bad_price", "already", "need_photo", "tell_writing", "tell_pricing", "tell_no_price", "tell_shown", "tell_unsent")
    return _app(StartState, "price_read",
                (price_read, bad_price, known, already, need_photo, create, fetch_photos, fill, tell_writing, tell_pricing,
                 tell_no_price, tell_shown, tell_unsent),
                name="idle-sell-start", ends=ends, edges=(("create", "fetch_photos"), ("fetch_photos", "fill")),
                branches={"price_read": (price_gate, {"bad_price": "bad_price", "ok": "known"}),
                          "known": (known_gate, {"registered": "already", "create": "create", "no_photo": "need_photo"}),
                          "fill": (filled, {"writing": "tell_writing", "pricing": "tell_pricing", "no_price": "tell_no_price",
                                            "shown": "tell_shown", "unsent": "tell_unsent"})})


def start(ctx, text: str, images: list[dict], who: dict) -> str:
    return AF.isolated(start_graph(), {"ctx": ctx, "text": text, "images": images, "who": who})


# ================ write copy / research price / send preview (_do_todo) ================

class TodoState(TypedDict, total=False):
    ctx: Any
    out: dict          #current item (replaced by the row read back after each write)
    failed: bool
    rejected: bool     #model wrote it but validation failed: rewrite with the reason
    tries: int         #attempts this round
    feedback: str      #notes for the next rewrite
    why: str           #why it wasn't written (for Alex)


def todo_look(s: TodoState) -> dict:
    return {}


def needs_compose(s: TodoState) -> str:
    ch = s["out"]["draft"]["chat"]
    if "compose" not in ch["todo"]:
        return "priced"
    return "parked" if (ch.get("compose_fail") or {}).get("parked") else "compose"   #parked ones wait for Alex to speak, not rewritten every round


def write_copy(s: TodoState) -> dict:
    ctx, it = s["ctx"], s["out"]
    d = it["draft"]
    ch = d["chat"]
    tries = s.get("tries", 0) + 1
    try:
        got = SL.compose(SL.said_for_copy(ch), ch["photos"], runner=ctx.runner, family_names=ctx.family_names,
                         feedback=s.get("feedback", ""))
    except SL.CopyRejected as e:
        ctx.log.append(f"compose attempt {tries}: {e}")
        return {"tries": tries, "rejected": True, "failed": tries >= SL.COMPOSE_TRIES, "feedback": e.hint, "why": str(e)}
    except IdleError as e:
        ctx.log.append(f"compose attempt {tries}: {e}")
        return {"tries": tries, "rejected": False, "failed": True, "why": str(e)}
    name = got.pop("name_zh") or it["name"]
    d = {**d, **got, "chat": {**{k: v for k, v in ch.items() if k != "compose_fail"},
                              "todo": [t for t in ch["todo"] if t != "compose"]}}
    return {"out": SL._write(ctx.store, it, d, name=name), "rejected": False, "failed": False}


def composed(s: TodoState) -> str:
    if s.get("failed"):
        return "failed"                                  #not written: keep the todo, don't go on to research / preview
    return "rewrite" if s.get("rejected") else "priced"


def note_failure(s: TodoState) -> dict:
    """Record consecutive failures in the DB. Validation blocked a whole round = park (retrying would likely do the same); model unavailable is temporary, the scheduled job retries."""
    ctx, it = s["ctx"], s["out"]
    d = it["draft"]
    old = d["chat"].get("compose_fail") or {}
    fail = {"n": old.get("n", 0) + s["tries"], "why": s["why"][:300],
            "parked": bool(s.get("rejected")) and s["tries"] >= SL.COMPOSE_TRIES,
            "at": old.get("at") or ctx.now().isoformat(timespec="seconds"), "mid": old.get("mid", ""),
            "told_parked": bool(old.get("told_parked"))}
    return {"out": SL._write(ctx.store, it, {**d, "chat": {**d["chat"], "compose_fail": fail}})}


def stuck_check(s: TodoState) -> str:
    fail = s["out"]["draft"]["chat"].get("compose_fail") or {}
    #say a stall only once; if we said "will keep retrying" and then parked, say the parking once more (never stop silently)
    due = fail.get("n", 0) >= SL.COMPOSE_TRIES and (not fail.get("mid") or fail.get("parked") and not fail.get("told_parked"))
    return "tell" if due and s["ctx"].tell is not None else "quiet"


def compose_parked(s: TodoState) -> dict:
    return {}


def tell_stuck(s: TodoState) -> dict:
    ctx, it = s["ctx"], s["out"]
    d = it["draft"]
    fail = d["chat"]["compose_fail"]
    then = ("我先不自动重试了。回复这条说说想怎么写(或直接回「重写」),我再写。" if fail["parked"]
            else "我会接着自动重试,写好就发你完整预览。")
    try:          #deliberately at-least-once: Feishu dedupes the same key within 1h (like previews); a reminder to Alex is better repeated than silently lost
        mid = ctx.tell(it, f"「{it['name']}」({it['id']})的英文广告连续 {fail['n']} 次没写出来,预览还发不了。"
                           f"卡在:{fail['why']}。{then}")
    except Exception as e:  #not sent: don't record, next round
        ctx.log.append(f"tell: {type(e).__name__}: {e}")
        return {}
    if not mid:
        return {}
    told = {**fail, "mid": mid, "told_parked": fail["parked"]}
    notes = [*(d["chat"].get("note_mids") or []), {"mid": mid, "v": int(d["chat"].get("version", 0) or 0)}]
    return {"out": SL._write(ctx.store, it, {**d, "chat": {**d["chat"], "compose_fail": told, "note_mids": notes}})}


def price_check(s: TodoState) -> dict:
    return {}


def needs_price(s: TodoState) -> str:
    return "research" if "price" in s["out"]["draft"]["chat"]["todo"] and s["ctx"].research is not None else "show"


def market(s: TodoState) -> dict:
    ctx, it = s["ctx"], s["out"]
    d = it["draft"]
    ch = d["chat"]
    try:
        p, basis = ctx.research(it)
    except Exception as e:  #research failed: send the preview anyway with price TBD and ask Alex
        ctx.log.append(f"research: {type(e).__name__}: {e}")
        p, basis = None, ""
    found = {"price_cad": SL._price_val(p) if p else None, "basis": basis[:200], "sets_price": d.get("price_cad") is None}
    d = {**d, "price_cad": d.get("price_cad") or found["price_cad"],
         "chat": {**ch, "todo": [t for t in ch["todo"] if t != "price"], "price_research": found,
                  "price_research_pending_preview": True}}
    return {"out": SL._write(ctx.store, it, d)}


def show_check(s: TodoState) -> dict:
    return {}


def needs_show(s: TodoState) -> str:
    it = s["out"]
    return "send" if not it["draft"]["chat"]["todo"] and not SL._shown(it) else "done"


def show(s: TodoState) -> dict:
    return {"out": SL.send(s["ctx"], s["out"])}


@functools.cache
def todo_graph() -> Any:
    return _app(TodoState, "todo_look",
                (todo_look, write_copy, note_failure, compose_parked, tell_stuck, price_check, market, show_check, show),
                name="idle-sell-todo", ends=("show", "tell_stuck"), edges=(("market", "show_check"),),
                branches={"todo_look": (needs_compose, {"compose": "write_copy", "parked": "compose_parked",
                                                        "priced": "price_check"}),
                          "write_copy": (composed, {"rewrite": "write_copy", "failed": "note_failure",
                                                    "priced": "price_check"}),
                          "note_failure": (stuck_check, {"tell": "tell_stuck", "quiet": FG.END}),
                          "compose_parked": (stuck_check, {"tell": "tell_stuck", "quiet": FG.END}),
                          "price_check": (needs_price, {"research": "market", "show": "show_check"}),
                          "show_check": (needs_show, {"send": "show", "done": FG.END})})


def do_todo(ctx, it: dict) -> dict:
    return AF.isolated(todo_graph(), {"ctx": ctx, "out": it})


# ================ edit the draft per comments (_edit) ================

class EditState(TypedDict, total=False):
    ctx: Any
    it: dict
    text: str
    mids: list
    replied: bool
    v0: int
    floor: float
    replayed: bool
    floor_held: bool
    pics: list
    price: float
    why: str
    price_note: str
    compare: bool
    new: dict
    what: list
    missed: list
    rules: list
    error: str
    conflict: bool
    out: str


def edit_look(s: EditState) -> dict:
    it, text = s["it"], s["text"]
    pics = s["ctx"].inbox.peek(SL.OWNER) if SL.ADD_PHOTO_RE.search(text) else []
    floor = SL.parse_floor(text)
    held = bool(s.get("replayed")) and floor is not None     #an old replayed floor price must not overwrite a later one
    return {"v0": int(it["draft"]["chat"].get("version", 0)), "floor": None if held else floor, "floor_held": held,
            "pics": pics}


def has_pics(s: EditState) -> str:
    if s["floor_held"] and SL.floor_only(s["text"]):
        return "old_floor"
    return "photos" if s["pics"] else "words"


def old_floor(s: EditState) -> dict:
    return {"out": "这条是重放的消息，底价没改。要改请在最新预览上再说一次。"}


def edit_add(s: EditState) -> dict:          #look before taking: not added (too many / download failed / conflict) leaves the photos in the inbox
    ctx = s["ctx"]
    r = SL._add_photos(ctx, s["it"], s["pics"], mids=s.get("mids") or ())
    if not SL._failed(r):
        ctx.inbox.take(SL.OWNER, s["pics"])
    return {"out": r}


def edit_price(s: EditState) -> dict:
    price, why, price_note, compare = SL._pricing_request(s["text"])
    return {"price": price, "why": why, "price_note": price_note, "compare": compare}


def edit_price_gate(s: EditState) -> str:
    if s["why"]:
        return "bad_price"
    ch = s["it"]["draft"]["chat"]
    if "compose" in ch.get("todo", []) and not SL.revise_without_copy(s["text"], len(ch.get("photos") or [])):
        return "recompose"
    return "revise"


def recompose(s: EditState) -> dict:
    """What Alex says before the copy exists: price / floor written as usual, the rest recorded as notes; clear the stall record and write again right away."""
    ctx, it, text, price, floor = s["ctx"], s["it"], s["text"], s.get("price"), s.get("floor")
    if SL.DROP_RE.search(text):          #photo deletion mixed with other words: code can't separate them, never preview with photos that should go; leave the whole message unhandled and unrecorded
        return {"out": "删照片请单独说一条(如「删掉第 2 张」),别的话另发。这条我没处理。"}
    d = it["draft"]
    ch = SL._with_mids({k: v for k, v in d["chat"].items() if k != "compose_fail"}, s.get("mids") or ())
    if price is not None:
        d = {**d, "price_cad": SL._price_val(price)}
        ch["price_note"] = s["price_note"]
        ch["todo"] = [t for t in ch["todo"] if t != "price"]
    if s["compare"]:                                   #"check second-hand prices": recorded as research todo, like in edits
        ch["todo"] = [*dict.fromkeys([*ch["todo"], "price"])]
        ch.pop("price_research", None)
    kept = ""
    if SL._PICKUP_EDIT.search(text) and S.PATTERNS["门牌街道"].search(text):      #pickup location can only be written by code, the model can't
        try:
            moved = SL._pickup_change({**d, "chat": ch}, text)
            d, ch = moved, moved["chat"]
        except IdleError as e:
            kept = f"{e} "
    if not (SL.floor_only(text) or SL.PRICE_ONLY_RE.match(SL.norm(text))):
        ch["copy_hints"] = [*ch.get("copy_hints", []), text[:300]][-5:]
    try:
        it = SL._write(ctx.store, it, {**d, "chat": ch}, **({"floor_cad": floor} if floor is not None else {}))
        it = SL._do_todo(ctx, it)
    except Conflict:
        return {"out": "这件刚被别的操作改过,请再说一次。"}
    noted = ("价格记下了。" if price is not None else "") + ("底价记下了。" if floor is not None else "") + kept
    left = it["draft"]["chat"]
    if "compose" not in left.get("todo", []):
        return {"out": noted + ("文案写好了,完整预览在上面。" if SL._shown(it) else "文案写好了,完整预览稍后发你。")}
    return {"out": noted + f"文案这次还是没写出来({(left.get('compose_fail') or {}).get('why') or '原因没记下'}),预览还发不了。"}


def edit_bad_price(s: EditState) -> dict:
    return {"out": f"⛔ 这次没改价格：{s['why']}。"}


def revise_draft(s: EditState) -> dict:
    ctx, it, text, floor, price = s["ctx"], s["it"], s["text"], s.get("floor"), s.get("price")
    pure_research = s["compare"] and price is None and not re.search(
        r"标题|title|描述|description|文案|照片|photos?|分类|成色|底价|价格改|改价|取货|pick\s*up", text, SL.re.I)
    only_floor = floor is not None and SL.floor_only(text)       #"底价10块" (floor 10): code changes it directly, so a model edit can't touch the copy
    try:
        new, what = ((it["draft"], []) if pure_research or only_floor
                     else SL.revise(it, text, runner=ctx.runner, family_names=ctx.family_names))
    except IdleError as e:
        return {"error": str(e)}
    if floor is not None and floor != it.get("floor_cad"):
        what.append("底价")
    missed = SL._unapplied(text, what, price_confirmed=price is not None or s["compare"])
    return {"new": new, "what": what, "missed": missed}


def revised(s: EditState) -> str:
    if s.get("error") is not None:
        return "failed"
    return "unchanged" if not s["what"] and not s["compare"] and not s["price_note"] else "changed"


def revise_failed(s: EditState) -> dict:
    return {"out": f"⛔ 这次没改成：{s['error']}。等你补一句具体要怎么写，我再出预览。"}


def unchanged(s: EditState) -> dict:
    return {}


def _same(s: EditState) -> tuple[bool, bool]:
    pickup = bool(SL._PICKUP_EDIT.search(s["text"])) and not s["missed"]
    price = s.get("price") is not None and s["price"] == s["new"].get("price_cad") and not s["missed"]
    return pickup, price


def why_unchanged(s: EditState) -> str:
    if any(_same(s)):
        return "already"
    return "unapplied" if s["replied"] else "ignore"


def confirm_same(s: EditState) -> dict:
    ctx, it, new = s["ctx"], s["it"], s["new"]
    try:
        if s.get("mids"):
            SL._write(ctx.store, it, {**new, "chat": SL._with_mids(new["chat"], s["mids"])}, refresh_pickup=False)
    except Conflict:
        return {"out": "这件刚被别的操作改过，请看最新预览再说一次。"}
    if _same(s)[0]:
        return {"out": f"这件的取货地点已是 {S.pickup_line(new)} 请看 v{s['v0']} 预览。"}
    return {"out": f"这件 v{s['v0']} 的标价已经是 C${SL._money(s['price'])}。"}


def not_edit(s: EditState) -> dict:
    return {"out": None}


def unapplied(s: EditState) -> dict:
    return {"out": f"这条意见还没落实：{s['text']}。我没有提取到可写入的修改。请告诉我要替换哪个字段，以及想用的文字或数值。"}


def write_edit(s: EditState) -> dict:
    ctx, it, new, price = s["ctx"], s["it"], s["new"], s.get("price")
    ch = SL._with_mids({**new["chat"], "muse_note": ""}, s.get("mids") or ())
    ch.pop("compose_fail", None)                        #photos / pickup changed: retry the stalled copy
    if price is not None:
        ch["price_note"] = s["price_note"]
        ch["todo"] = [t for t in ch.get("todo", []) if t != "price"]
    if s["compare"]:
        ch["todo"] = [*dict.fromkeys([*ch.get("todo", []), "price"])]
        ch.pop("price_research", None)
    rules = list(dict.fromkeys(o["rule"] for o in ch.get("overrides", []) if o["said"] == s["text"]))
    try:
        it = SL._write(ctx.store, it, {**new, "chat": ch}, **({"floor_cad": s["floor"]} if "底价" in s["what"] else {}))
    except Conflict:
        return {"conflict": True}
    return {"it": it, "rules": rules}


def written(s: EditState) -> str:
    return "conflict" if s.get("conflict") else "send"


def edit_conflict(s: EditState) -> dict:
    return {"out": "这件刚被别的操作改过,这次的意见没写进去,请再说一次。"}


def send_edit(s: EditState) -> dict:
    ctx, it = s["ctx"], s["it"]
    try:
        if not it["draft"]["chat"].get("todo"):
            it = SL.send(ctx, it)
    except Conflict:
        it = ctx.store.get(it["id"]) or it
    return {"it": it}


def edit_report(s: EditState) -> dict:
    it, what, floor, rules = s["it"], s["what"], s.get("floor"), s["rules"]
    v = it["draft"]["chat"]["version"]
    tail = "新预览在上面,没问题回「发吧」。" if SL._shown(it) else "完整预览稍后发你。"
    if "price" in it["draft"]["chat"].get("todo", []):
        tail = "我会查二手行情，再发完整预览。"
    done = f"改好了（{'、'.join(what)}），现在是 v{v}。" if what else ""
    if what == ["底价"]:                      #floor price only goes into the DB, not the ad: report the value read back, version unchanged
        got = it.get("floor_cad")
        if got is None or round(float(got), 2) != round(float(floor), 2):     #stored with two decimals
            return {"out": f"底价没写进去(读回是 {got}),请再说一次。广告还是 v{v}。"}
        done = f"底价改成 C${SL._money(got)}〔仅你可见,不进广告〕,广告还是 v{v}。"
    warning = (f"这条碰到了规则（{'、'.join('隐私闸：' + r if r in S.PATTERNS or r == '家人名' else r for r in rules)}），按你说的改了。"
               if rules else "")
    pending = f"{'、'.join(s['missed'])}还没落实，我没有得到对应的新值。请补一句要用的内容。" if s["missed"] else ""
    return {"out": done + warning + tail + pending}


@functools.cache
def edit_graph() -> Any:
    ends = ("old_floor", "edit_add", "edit_bad_price", "recompose", "revise_failed", "confirm_same", "not_edit", "unapplied",
            "edit_conflict", "edit_report")
    return _app(EditState, "edit_look",
                (edit_look, old_floor, edit_add, edit_price, edit_bad_price, recompose, revise_draft, revise_failed, unchanged,
                 confirm_same, not_edit, unapplied, write_edit, edit_conflict, send_edit, edit_report),
                name="idle-sell-edit", ends=ends, edges=(("send_edit", "edit_report"),),
                branches={"edit_look": (has_pics, {"old_floor": "old_floor", "photos": "edit_add", "words": "edit_price"}),
                          "edit_price": (edit_price_gate, {"bad_price": "edit_bad_price", "recompose": "recompose",
                                                           "revise": "revise_draft"}),
                          "revise_draft": (revised, {"failed": "revise_failed", "unchanged": "unchanged",
                                                     "changed": "write_edit"}),
                          "unchanged": (why_unchanged, {"already": "confirm_same", "ignore": "not_edit",
                                                        "unapplied": "unapplied"}),
                          "write_edit": (written, {"conflict": "edit_conflict", "send": "send_edit"})})


def edit_draft(ctx, it: dict, text: str, *, mids=(), replied: bool = True, replayed: bool = False) -> str | None:
    out = AF.isolated(edit_graph(), {"ctx": ctx, "it": it, "text": text, "mids": mids, "replied": replied,
                                     "replayed": replayed})
    mixed_floor = replayed and SL.parse_floor(text) is not None and not SL.floor_only(text)
    if out is not None and mixed_floor:          #do the edit (or reply as before) and say the floor part wasn't changed
        out += "这条是重放的消息，底价没动；要改请再说一次。"
    return out
