# -*- coding: utf-8 -*-
"""Flow graph DeliverFlow of the Feishu exit (design doc docs/design/notify-flow.md; send semantics in notify-feishu.md).

`notifyfeishu.deliver` is just a thin shell over this graph: pre-send checks → prepare (split / card / image upload) → plan recipient routes → per route
[dedicated chat / group thread / reply to the original thread / DM] → first message [card, rejected falls back to text / text+images] → continuations → route wrap-up (chat read-back / thread root registration / reply read-back)
→ all done or unknown outcome midway → verbatim read-back → urgent ping → notify_ctx registration → finish node.

- Every downgrade branch is a named edge: card explicitly rejected → `text`; reply rejected / original message unsuitable → `fallback` → DM; group not configured → DM planned from the start.
- Any unknown outcome (send / continuation error) ⛔ is never raised early: record `unknown`, stop sending to later recipients, but still do urgent / notify_ctx registration,
  then the finish node raises NotifyUnknown (a continuation failure raising at once used to skip urgent, the Bark copy and thread context for the delivered first message).
- Before a reply falls back to DM, check the 24 h same-text dedup for DMs again (caller provides `dm_dup`): the same recalled anchor with the same text twice ⛔ must not send two DMs.
- No checkpoints: one deliver is one executor call, replay protection is the executor receipt + Feishu uuid (same key deduped 1 h), ⛔ never re-run the graph to resend.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, TypedDict

from . import lark_cards, lark_long, notifycat, replyto
from . import notifyfeishu as NF
from .adapters import flowgraph as FG
from .connectors.feishu import FeishuError

FLOW = "notify-deliver"


@dataclass
class Leg:
    """One recipient route: chat (dedicated chat) / group (group thread) / thread (reply to the original) / dm."""
    kind: str
    target: Any = None
    via: str = ""                # DM via label: dm / dm(fallback) / dm(thread-fallback)
    note: str = ""               # recorded into the delivery's thread_error after sending
    rt: dict | None = None


@dataclass
class Spec:
    """How this route's first message is sent: card() sends the card (no card = None), text() sends text / text+images (verbatim relay = None)."""
    actor: str
    via: str
    key: str
    card: Callable | None
    text: Callable | None
    verbatim: bool = False


@dataclass
class Job:
    cat: notifycat.Category
    table: notifycat.Table
    title: str
    body: str
    rid: str
    reg: Any
    service: str = ""
    evidence: str = ""
    images: tuple = ()
    only: tuple = ()
    fs_for: Callable = NF.default_fs_for
    sdir: Path | None = None
    now: Callable | None = None
    mail: dict | None = None
    klasso: dict | None = None
    evidence_files: tuple = ()
    reply_to: dict | None = None
    sleep: Callable | None = None
    dm_dup: Callable | None = None
    # after prepare
    bot: Any = None
    tg: list = field(default_factory=list)
    text: str = ""
    ev_head: str = ""
    body0: str = ""
    first_part: str = ""
    m: int = 0
    shots: list = field(default_factory=list)
    fs: Any = None
    card: dict | None = None
    conts: list = field(default_factory=list)
    blocks: list = field(default_factory=list)
    # while running
    res: NF.Result = field(default_factory=NF.Result)
    legs: list = field(default_factory=list)
    leg: Leg | None = None
    cur: Spec | None = None
    leg_d: dict | None = None    # delivery of this route's first message (not sent = None)
    fb_why: str = ""
    group: dict = field(default_factory=dict)


class DState(TypedDict, total=False):
    job: Job
    before: str                  # reason it failed before sending (no side effect)
    rejected: bool               # before is a content / routing validation refusal (not Feishu being down: ⛔ no Bark fallback)
    unknown: str                 # reason the outcome is unknown (may have been sent)
    leg: str                     # route kind chosen by pick / done
    first: str                   # first message: sent / rejected / no_card / unknown / partial (unknown but the sent part is recorded) / before
    anchor: str                  # original message to reply to: ok / bad
    fb: str                      # dedup before falling back to DM: dup / send
    i: int


# ———— nodes ————

def precheck(s: DState) -> dict:
    """Pre-send checks + split + compose body (no Feishu calls): verbatim command line too long / Alex-DM-only category routed wrong / missing recipients → before."""
    j = s["job"]
    cat, j.bot = j.cat, j.table.bots[j.cat.bot]
    if cat.verbatim and (long := [ln for ln in NF.command_lines(j.body) if len(ln) > NF.VERBATIM_LINE_MAX]):
        return {"before": f"{len(long)} command lines exceed {NF.VERBATIM_LINE_MAX} characters; splitting would cut them and they could not be delivered verbatim; put them in a script file and give the command",
                "rejected": True}
    if cat.id in notifycat.ALEX_DM_ONLY or j.evidence.startswith("face-enroll:"):
        bad = notifycat.alex_dm_only_problems(cat)   # check the very cat used for this send
        if bad:
            return {"before": f"{cat.id} may only DM Alex, bad routing: {', '.join(bad)}", "rejected": True}
        j.only = ("alex",)
    try:
        j.tg = [] if cat.chat_id else NF.targets_for(cat, j.bot, j.reg, j.only)
    except NF.NotifyBefore as e:
        return {"before": str(e)}
    # split long body (very long evidence is appended to the body and split with it)
    body_all, j.ev_head = (((j.body + "\n\n") if j.body else "") + f"证据:{j.evidence}", "") \
        if len(j.evidence) > NF.EV_INLINE else (j.body, j.evidence)
    head = len(NF.compose(cat, j.title, "", service=j.service, evidence=j.ev_head)) + sum(len(c) + 4 for _, c in j.images)
    parts = lark_long.split(body_all, limit=lark_long.PART_BODY - head, whole=lark_long.PART_CHARS - head)
    j.m, j.first_part = len(parts) - 1, parts[0]
    j.body0 = lark_long.with_more(parts[0], j.m) if j.m else parts[0]
    j.text = NF.compose(cat, j.title, j.body0, service=j.service, evidence=j.ev_head)
    j.shots = NF.snapshot_evidence(cat, j.evidence_files, j.sdir, j.now) if j.evidence_files else []
    j.conts = [(k, part) for k, part in enumerate(parts[1:], 1)]
    return {}


def prepare(s: DState) -> dict:
    """Get the Feishu client, upload images, build the first card and continuations; any failing step has sent nothing yet → before."""
    j = s["job"]
    cat, images = j.cat, j.images
    try:
        j.fs = j.fs_for(j.bot)
        # fetch the tenant token first: App Secret unreadable (NAS DB down) / token exchange failed = nothing sent yet → before (bark_fallback categories fall back to Bark on that);
        # otherwise it would only fail inside the first send and count as "unknown outcome"
        tok = getattr(j.fs, "token", None)
        if callable(tok):
            try:
                tok()
            except FeishuError:
                raise
            except Exception as e:  # broad catch is intentional: non-JSON token response or other surprises, still nothing sent
                return {"before": f"{j.bot.id} bot cannot send: token exchange error {type(e).__name__}"}
        keys = [j.fs.upload_image(Path(path).read_bytes(), Path(path).name) for path, _ in images]
        ikeys = [(k, c) for k, (_, c) in zip(keys, images)]
        card = lark_cards.verbatim_card(j.title, j.first_part, service=j.service, evidence=j.ev_head, images=ikeys,
                                        template="red" if cat.tier == "urgent" else "blue") if cat.verbatim else \
            lark_cards.card_for(cat.id, j.title, j.first_part, service=j.service, evidence=j.ev_head, images=ikeys)
        j.card = lark_cards.mark_more(card, j.m) if card and j.m else card
        # continuations use the generic layout: category layouts re-parse "label: content", dropping a segment head that is the half carried over from the previous part
        cont_card = lark_cards.verbatim_card if cat.verbatim else lark_cards.notice_card
        j.conts = [(f"{lark_long.cont_head(k, j.m)}\n{part}",
                    lark_cards.mark_part(cont_card(j.title, part, service=j.service), k, j.m) if j.card else None)
                   for k, part in j.conts]
        first = NF.compose(cat, j.title, j.body0, service=j.service, evidence=j.ev_head, with_title=False) if images else j.text
        j.blocks = [("text", first)]
        for i, (_, cap) in enumerate(images, 1):
            j.blocks += [("text", f"图{i}:{cap}"), ("img", keys[i - 1])]
    except (FeishuError, OSError, ValueError) as e:      # ValueError: image upload returned non-JSON (JSONDecodeError), no message sent either
        return {"before": f"{j.bot.id} bot cannot send: {e}"}
    return {}


def plan(s: DState) -> dict:
    """Plan recipient routes: dedicated chat sends only there; group-thread categories send to the group (Alex's copy) + DM the others, no group configured → DM all (fallback=dm);
    DM to Alex with a valid source thread → reply in the original thread."""
    j = s["job"]
    cat, bot = j.cat, j.bot
    if cat.chat_id:
        j.legs = [Leg("chat")]
        return {"i": 0}
    to_group = cat.feishu_to == "group"
    if to_group and bot.group_chat_id and (not j.only or "alex" in j.only):
        j.legs, dm_t = [Leg("group")], [t for t in j.tg if t.actor != "alex"]
    else:
        if to_group:
            j.res.fallback = "dm"     # no group configured: fall back to DM, don't drop silently
        j.legs, dm_t = [], list(j.tg)
    rt, rt_why = NF.thread_target(j.reply_to, cat, bot, j.images)
    for t in dm_t:
        if rt and t.actor == "alex":
            j.legs.append(Leg("thread", t, rt=rt))
        else:
            j.legs.append(Leg("dm", t, "dm(fallback)" if j.res.fallback else "dm",
                              note=rt_why if (rt_why and t.actor == "alex") else ""))
    return {"i": 0}


def pick(s: DState) -> dict:
    """Take the next route; all done → done."""
    j, i = s["job"], s.get("i", 0)
    j.leg_d, j.cur = None, None
    if i >= len(j.legs):
        return {"leg": "done"}
    j.leg = j.legs[i]
    return {"leg": j.leg.kind, "i": i + 1}


def chat(s: DState) -> dict:
    """Dedicated chat: one new message into cat.chat_id (card first, rejected falls back to text+images / text)."""
    j = s["job"]
    key, cid, fs = f"{j.rid}:chat", j.cat.chat_id, j.fs
    text = (lambda: fs.send_post(cid, j.title, j.blocks, key=key, id_type="chat_id")) if j.images else \
           (lambda: fs.send_text(cid, j.text, key=key, id_type="chat_id"))
    card = (lambda: fs.send_card(cid, j.card, key=key, id_type="chat_id")) if j.card else None
    j.cur = Spec("chat", "chat", key, card, text)
    return {}


def group(s: DState) -> dict:
    """Group thread: an existing root for the thread → reply under it; else post a new message prefixed 〔话题〕 (registered as the thread root afterwards, see post)."""
    j = s["job"]
    fs, bot, cat, key = j.fs, j.bot, j.cat, f"{j.rid}:group"
    tpath = j.sdir / "notify_threads.json"
    threads = NF._load(tpath, {})
    tkey = f"{bot.id}:{cat.thread}"
    root = threads.get(tkey, "")
    j.group = {"tpath": tpath, "threads": threads, "tkey": tkey, "root": root}
    if root and (j.card or not j.images):
        card = (lambda: fs.reply_card(root, j.card, key=key)) if j.card else None
        j.cur = Spec("group", "group-reply", key, card, lambda: fs.reply_text(root, j.text, key=key))
        return {}
    cid = bot.group_chat_id
    text = (lambda: fs.send_post(cid, j.title, j.blocks, key=key, id_type="chat_id")) if j.images else \
           (lambda: fs.send_text(cid, f"〔话题:{cat.thread}〕\n" + j.text, key=key, id_type="chat_id"))
    card = (lambda: fs.send_card(cid, j.card, key=key, id_type="chat_id")) if j.card else None
    j.cur = Spec("group", "group", key, card, text)
    return {}


def dm(s: DState) -> dict:
    """DM: card first, rejected falls back to text / text+images; verbatim relay sends only the verbatim card (rejected ⛔ no text fallback)."""
    j = s["job"]
    t, fs = j.leg.target, j.fs
    key = f"{j.rid}:{t.actor}"
    j.leg_d = None
    card = (lambda: fs.send_card(t.receive_id, j.card, key=key, id_type=t.id_type)) if j.card else None
    if j.cat.verbatim:
        text = None
    elif j.images:
        def text():
            return fs.send_post(t.receive_id, j.title, j.blocks, key=key, id_type=t.id_type)
    else:
        def text():
            return fs.send_text(t.receive_id, j.text, key=key, id_type=t.id_type)
    j.cur = Spec(t.actor, j.leg.via or "dm", key, card, text, verbatim=j.cat.verbatim)
    return {}


def anchor(s: DState) -> dict:
    """Before replying, check the original: not sent by Alex in a 1:1 chat with this bot → ⛔ no reply (could land in a group / elsewhere), DM instead."""
    j = s["job"]
    t, rt = j.leg.target, j.leg.rt
    why = replyto.check_anchor(j.fs, rt, t.receive_id if t.id_type == "open_id" else (j.bot.alex_open_id or ""))
    j.fb_why = why or ""
    return {"anchor": "bad" if why else "ok"}


def thread(s: DState) -> dict:
    """Reply under Alex's question: THREAD_TRIES attempts at the same target; every one explicitly rejected → rejected (DM instead);
    one possibly sent → unknown."""
    j = s["job"]
    t, rt = j.leg.target, j.leg.rt
    key = f"{j.rid}:{t.actor}:thread"
    j.cur = Spec(t.actor, "thread", key, None, None)
    try:
        r = _thread_send(j, rt["message_id"], key)
    except _ThreadRejected as e:
        j.fb_why = f"reply to the original thread rejected by Feishu (tried {NF.THREAD_TRIES} times): {str(e.err)[:160]}"
        return {"first": "rejected"}
    except FeishuError as e:
        return _unknown(j, e)
    return _took(j, r)


def fallback(s: DState) -> dict:
    """Reply failed → DM Alex. First check the same-text dedup for DMs again: already DMed the same text → don't send, record deduped."""
    j = s["job"]
    t, why = j.leg.target, j.fb_why
    try:
        hit = j.dm_dup(t.actor) if j.dm_dup else None
    except Exception:  # broad catch is intentional -- receipt DB unreadable for dedup = treat as not found and DM anyway (⛔ an exception must not escape the graph and skip urgent / registration)
        hit = None
    if hit:
        j.res.deduped = {**hit, "to": t.actor, "thread_error": why}
        return {"fb": "dup"}
    j.leg = Leg("dm", t, "dm(thread-fallback)", note=why)
    return {"fb": "send"}


def card(s: DState) -> dict:
    """First card. Explicitly rejected (not sent) → rejected, fall back to text; verbatim relay rejected: nothing sent at all yet → before, else unknown outcome."""
    j = s["job"]
    sp = j.cur
    if sp.card is None:
        return {"first": "no_card"}
    try:
        r = sp.card()
    except FeishuError as e:
        if not getattr(e, "api", False):
            return _unknown(j, e)
        if not sp.verbatim:
            return {"first": "rejected"}
        if not j.res.deliveries:
            return {"first": "before", "before": f"Feishu rejected the verbatim card (not sent): {e}"}
        return _unknown(j, e)
    return _took(j, r)


def text(s: DState) -> dict:
    """First text / text+images (no card, or the card was rejected)."""
    j = s["job"]
    try:
        r = j.cur.text()
    except FeishuError as e:
        return _unknown(j, e)
    return _took(j, r)


def conts(s: DState) -> dict:
    """Send the remaining parts in the thread of this recipient's message; keys use their own namespace (⛔ no uuid clash with the connector's inner splitting). Failure = unknown outcome, ⛔ don't raise early."""
    j = s["job"]
    d = j.leg_d
    if not j.conts or d is None:
        return {}
    mid = d["message_id"]
    try:
        t = j.fs.thread_parts(mid, j.conts, key=f"{j.cur.key}:body")
    except FeishuError as e:
        sent = list((getattr(e, "partial", None) or {}).get("parts") or [mid])
        d["parts"] = list(d.get("parts") or [mid]) + sent[1:]
        return {"unknown": f"{j.cur.actor} continuation send outcome unknown: {e}"}
    d["parts"] = list(d.get("parts") or [mid]) + list(t["parts"][1:])
    d["parts_readback"] = list(d.get("parts_readback") or t["readback"][:1]) + list(t["readback"][1:])
    return {}


def post(s: DState) -> dict:
    """Wrap up this route (whenever the first message went out, even if unknown): dedicated chat read back by id to check the chat; a new group thread registers its root;
    replies are read back by id to check they are in the thread; DMs record thread_error."""
    j = s["job"]
    d, leg = j.leg_d, j.leg
    if d is None:
        return {}
    if leg.kind == "chat":
        d["chat_id"] = j.cat.chat_id
        d["readback"] = NF.read_back_in_chat(j.fs, d["message_id"], j.cat.chat_id)
    elif leg.kind == "group" and not j.group.get("root") and d.get("message_id"):
        j.group["threads"][j.group["tkey"]] = d["message_id"]
        NF._save(j.group["tpath"], j.group["threads"])
    elif leg.kind == "thread":
        d["reply_to"] = leg.rt["message_id"]
        d["readback"] = replyto.read_back(j.fs, d["message_id"], leg.rt)
    elif leg.note:
        d["thread_error"] = leg.note
    return {}


def close(s: DState) -> dict:
    """Where finished routes (or a stop on unknown outcome) converge."""
    return {}


def readback(s: DState) -> dict:
    """Verbatim relay: read back the first message + each continuation by id and check every command line of the whole body is intact."""
    j = s["job"]
    for d in j.res.deliveries:
        d["readback"] = NF.read_back_verbatim(j.fs, d.get("parts") or [d["message_id"]], j.body)
    return {}


def urgent(s: DState) -> dict:
    """Urgent ping (urgent DM categories): only the messages with a message_id; failures are logged, not a send failure."""
    j = s["job"]
    j.res.urgent = NF._urgent(j.fs, j.res.deliveries, j.tg)
    return {}


def record(s: DState) -> dict:
    """Register thread context in notify_ctx (so Alex's replies in the thread can be acted on): unknown outcomes also register the delivered messages."""
    j = s["job"]
    NF._record(j.sdir, j.res, j.cat, j.bot, j.title, j.service, j.evidence, j.now, j.body, j.mail, j.klasso, j.shots)
    return {}


def finish(s: DState) -> dict:
    """Single finish: before / unknown / normal all arrive here; the shell raises NotifyBefore / NotifyUnknown by state or returns the Result."""
    return {}


# ———— routing ————

def after_precheck(s: DState) -> str:
    return "before" if s.get("before") else "ok"


def after_prepare(s: DState) -> str:
    return "before" if s.get("before") else "ok"


def after_pick(s: DState) -> str:
    return s["leg"]


def after_anchor(s: DState) -> str:
    return s["anchor"]


def after_thread(s: DState) -> str:
    return s["first"]


def after_fallback(s: DState) -> str:
    return s["fb"]


def after_card(s: DState) -> str:
    return s["first"]


def after_text(s: DState) -> str:
    return s["first"]


def after_post(s: DState) -> str:
    return "stop" if s.get("unknown") else "next"


def _wants_urgent(j: Job) -> bool:
    return not j.cat.chat_id and j.cat.feishu_to == "dm" and j.cat.tier == "urgent"


def after_close(s: DState) -> str:
    j = s["job"]
    if j.cat.verbatim and not j.cat.chat_id and not s.get("unknown"):
        return "verbatim"
    return "urgent" if _wants_urgent(j) else "record"


def after_readback(s: DState) -> str:
    return "urgent" if _wants_urgent(s["job"]) else "record"


# ———— helpers ————

class _ThreadRejected(Exception):
    """Replying to the original thread was explicitly rejected every time (not sent): safe to fall back to DM."""

    def __init__(self, err):
        super().__init__(str(err))
        self.err = err


def _took(j: Job, r: dict) -> dict:
    """First message sent: record the delivery (with each part if the connector split it); no message_id returned = unknown outcome."""
    sp = j.cur
    mid = (r or {}).get("message_id", "")
    if not mid:
        return {"first": "unknown", "unknown": f"{sp.actor} send returned no message_id"}
    d = {"to": sp.actor, "via": sp.via, "message_id": mid, "thread_id": r.get("thread_id", "")}
    if r.get("parts"):
        d["parts"], d["parts_readback"] = list(r["parts"]), list(r.get("readback") or [])
    j.res.deliveries.append(d)
    j.leg_d = d
    return {"first": "sent"}


def _unknown(j: Job, e: FeishuError) -> dict:
    """First message outcome unknown: the connector's inner splitting already sent part → partial (go to post for wrap-up, ⛔ no continuations); else unknown."""
    why = _partial(j, e, "send outcome unknown")
    return {"first": "partial" if j.leg_d is not None else "unknown", "unknown": why}


def _partial(j: Job, e: FeishuError, what: str) -> str:
    """Error in the send step (may have been sent): the first message and parts already sent by the connector's splitting also go into the delivered list."""
    got = list((getattr(e, "partial", None) or {}).get("parts") or [])
    if got:
        d = {"to": j.cur.actor, "via": j.cur.via, "message_id": got[0], "thread_id": "", "parts": got}
        j.res.deliveries.append(d)
        j.leg_d = d
    return f"{j.cur.actor} {what}:{e}"


def _thread_send(j: Job, anchor_mid: str, key: str) -> dict:
    """Reply retries: card possibly sent (network error) → retry only the same card (same uuid), ⛔ no switch to text; card explicitly rejected → send text instead;
    text send timed out / partly sent → ⛔ no retry, report unknown; every attempt explicitly rejected → _ThreadRejected."""
    fs = j.fs
    fmt = ["card" if j.card else "text"]
    unsure: list = []
    final: list = []

    def once():
        if fmt[0] == "card":
            try:
                return fs.reply_card(anchor_mid, j.card, key=key, in_thread=True)
            except FeishuError as e:
                if not getattr(e, "api", False):
                    unsure.append(e)
                    raise
                if unsure:
                    raise
                fmt[0] = "text"
        try:
            return fs.reply_text(anchor_mid, j.text, key=key, in_thread=True)
        except FeishuError as e:
            if not getattr(e, "api", False):
                final.append(e)
            raise

    errs: list = []
    for i in range(NF.THREAD_TRIES):
        if i:
            j.sleep(NF.THREAD_RETRY_S)
        try:
            return once()
        except FeishuError as e:
            if getattr(e, "partial", None) or final:
                raise
            errs.append(e)
    if all(getattr(e, "api", False) for e in errs):
        raise _ThreadRejected(errs[-1])
    raise next(e for e in reversed(errs) if not getattr(e, "api", False))


NODES = {"precheck": precheck, "prepare": prepare, "plan": plan, "pick": pick, "chat": chat, "group": group, "dm": dm,
         "anchor": anchor, "thread": thread, "fallback": fallback, "card": card, "text": text, "conts": conts,
         "post": post, "close": close, "readback": readback, "urgent": urgent, "record": record, "finish": finish}


def build_app():
    return FG.build(DState, NODES, entry="precheck", name=FLOW,
                    edges=[("plan", "pick"), ("chat", "card"), ("group", "card"), ("dm", "card"), ("conts", "post"),
                           ("urgent", "record"), ("record", "finish"), ("finish", FG.END)],
                    branches={
                        "precheck": (after_precheck, {"ok": "prepare", "before": "finish"}),
                        "prepare": (after_prepare, {"ok": "plan", "before": "finish"}),
                        "pick": (after_pick, {"chat": "chat", "group": "group", "thread": "anchor", "dm": "dm",
                                              "done": "close"}),
                        "anchor": (after_anchor, {"ok": "thread", "bad": "fallback"}),
                        "thread": (after_thread, {"sent": "conts", "rejected": "fallback", "unknown": "close",
                                                  "partial": "post"}),
                        "fallback": (after_fallback, {"dup": "pick", "send": "dm"}),
                        "card": (after_card, {"sent": "conts", "rejected": "text", "no_card": "text",
                                              "unknown": "close", "partial": "post", "before": "finish"}),
                        "text": (after_text, {"sent": "conts", "unknown": "close", "partial": "post"}),
                        "post": (after_post, {"next": "pick", "stop": "close"}),
                        "close": (after_close, {"verbatim": "readback", "urgent": "urgent", "record": "record"}),
                        "readback": (after_readback, {"urgent": "urgent", "record": "record"}),
                    })


_APP: list = []


def app():
    """The compiled graph (compiled once per process)."""
    if not _APP:
        _APP.append(build_app())
    return _APP[0]


def run(job: Job) -> NF.Result:
    """Run the graph → Result; failure before sending raises NotifyBefore (no side effect), unknown outcome raises NotifyUnknown (with the delivered list, ⛔ caller must not re-run)."""
    try:
        final = app().invoke({"job": job}, {"recursion_limit": 200})
    except Exception as e:  # broad catch is intentional: a surprise during a verbatim alert (e.g. Feishu returning non-JSON 200) keeps the delivered list and reports unknown
        if not (job.cat.verbatim and job.cat.bark_fallback):
            raise
        raise NF.NotifyUnknown(f"Feishu exit error {type(e).__name__}", list(job.res.deliveries)) from None
    if final.get("before"):
        raise (NF.NotifyRejected if final.get("rejected") else NF.NotifyBefore)(final["before"])
    if final.get("unknown"):
        raise NF.NotifyUnknown(final["unknown"], list(job.res.deliveries))
    return job.res
