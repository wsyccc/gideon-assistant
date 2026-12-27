# -*- coding: utf-8 -*-
"""Automatic questions from the Facebook "Marketplace Assistant" platform bot (doc docs/design/idle-keepalive-assistant.md).

The platform bot asks "Have you sold this item?" in Messenger; read as a buyer message it was marked OWNER and Alex got a
"needs your decision" card. It is a platform reminder (and in practice Marketplace's renewal channel: Your listings shows no expiry / Renew),
so Gideon answers from its own records: still for sale → reply "not sold yet" through Muse, done only when readback shows the question no longer pending; ask Alex only if records are unclear.

Only pure judging + registration here (called by the buyer side buyers._on_inbox, taken and answered by keepalive); ⛔ no import of buyers / keepalive (they import this file).
Registration writes draft.keepalive.assistant (NAS DB, with rev); sending / readback is in keepalive._assistant_step."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta

from . import publish as P
from .store import Conflict, Store

_BOT = re.compile(r"marketplace\s+assistant", re.I)
_SOLD_Q = re.compile(r"\bhave\s+you\s+sold\b|\b(?:did\s+you\s+sell|has\s+this\s+(?:item\s+)?(?:been\s+)?sold)\b", re.I)
# The platform's fixed sentence as a whole (recognised without sender): a real buyer quoting it plus an offer / other words ⛔ is not platform (offers and decision prompts must not be swallowed)
_FIXED = re.compile(r"\W*it\s+looks\s+like\s+you\s+listed\s+this\s+item\s+(?:over\s+)?[\w ]{1,20}?\s+ago\W+have\s+you\s+sold\s+this\s+item\W*",
                    re.I)
# The fixed acknowledgement the bot sends after being answered; only the exact whole sentence counts: no information, ⛔ not pushed to Alex
_AUTO_REPLY = re.compile(r"\s*(?:hi [^.!]{1,30}[.!]\s*)?we['’]re unable to respond to messages right now\.\s*if you have a question "
                         r"about facebook marketplace,? please visit our help cent(?:er|re)\.?\s*", re.I)
LIVE = ("todo", "sent", "claimed")     # in these states no new question is registered for the same item (owner / failed / unknown / done are handed to Alex or finished; later questions register as usual)
SEEN_KEEP = 20
SEEN_WINDOW = timedelta(days=7)        # same item and sentence registered once per 7 days (⛔ by processing day: rereading a message across days would trigger another external write)
CARD_WAIT = timedelta(hours=48)        # after asking Muse to answer it waits on an approval sheet: within this, check the sheet is still there before sending new words
MATCH_MIN = 0.8                        # minimum word-set overlap (real pair 0.875; an outside ad with one extra word, "… Black", 0.75, ⛔ must not bind)


def is_platform(r: dict) -> bool:
    """This "buyer message" is really from the platform bot: sender name contains Marketplace Assistant, or the whole text is the fixed sentence."""
    return bool(_BOT.search(str(r.get("buyer", "")))) or bool(_FIXED.fullmatch(str(r.get("said", "")).strip()))


def is_auto_reply(r: dict) -> bool:
    """The platform bot's fixed acknowledgement (sender is the bot and it is the whole sentence)."""
    return bool(_BOT.search(str(r.get("buyer", "")))) and bool(_AUTO_REPLY.fullmatch(str(r.get("said", ""))))


def kind(r: dict) -> str:
    """sold_prompt = "Have you sold this item?" (answerable from records); other platform messages are notices only, ⛔ no decision card, no auto-answer."""
    said = str(r.get("said", "")).strip()
    return "sold_prompt" if _FIXED.fullmatch(said) else "other"      # auto-answer only the exact fixed sentence (display names can be faked, ⛔ never release a write on them)


def _words(t: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", str(t).casefold()))


def match_loose(title: str, listed: list[dict], titles) -> str:
    """Titles in platform reminders differ slightly from ours ("Desk Lamp Holder" vs "Lamp Holder"): for each item take the candidate title with the highest word-set overlap,
    pick the single most similar item ≥MATCH_MIN; tie / none similar → empty (⛔ no guessing: however many are listed, the platform may ask about an ad Gideon does not manage). titles(it) → candidate titles of the item."""
    norm = lambda x: " ".join(re.findall(r"[a-z0-9-]+", str(x).casefold()))
    exact = [it["id"] for it in listed if any(norm(c) == norm(title) for c in titles(it)) and norm(title)]
    if len(exact) == 1:                      # an exactly equal title (word order too) wins: word sets would tie "A to B" and "B to A"
        return exact[0]
    t = _words(title)
    score: list[tuple[float, str]] = []
    for it in listed:
        best = max((len(t & w) / len(t | w) for w in (_words(c) for c in titles(it)) if t and w), default=0.0)
        score.append((best, it["id"]))
    score.sort(reverse=True)
    if score and score[0][0] >= MATCH_MIN and (len(score) == 1 or score[1][0] < score[0][0]):
        return score[0][1]
    return ""


def sig(item_id: str, said: str) -> str:
    return hashlib.sha256("|".join([item_id, " ".join(said.split()).casefold()]).encode()).hexdigest()[:16]


def note(store: Store, it: dict, r: dict, now: datetime) -> str:
    """Register one "Have you sold this item?" → draft.keepalive.assistant.pending (state=todo) + check_now (keepalive reads state at once).
    Same item and sentence registered once within SEEN_WINDOW (dup); the item still has an unhandled question → busy (caller keeps it in the digest, ⛔ no drop).
    Conflict: reread and retry 3 times, then raise (caller keeps it as an ordinary message)."""
    for _ in range(3):
        ka = dict((it.get("draft") or {}).get("keepalive") or {})
        a = dict(ka.get("assistant") or {})
        s = sig(it["id"], str(r.get("said", "")))
        old = a.get("seen")
        seen = {k: v for k, v in (old.items() if isinstance(old, dict) else ()) if now - datetime.fromisoformat(v) < SEEN_WINDOW}
        if s in seen:
            return "dup"
        if (a.get("pending") or {}).get("state") in LIVE:
            return "busy"
        a["pending"] = {"sig": s, "state": "todo", "tries": 0, "at": now.isoformat(), "said": str(r.get("said", ""))[:300],
                        "sender": str(r.get("buyer", ""))[:60]}
        a["seen"] = dict(sorted({**seen, s: now.isoformat()}.items(), key=lambda kv: kv[1])[-SEEN_KEEP:])
        ka.update(assistant=a, check_now=now.isoformat())
        try:
            store.transition(it["id"], "listed", expect="listed", expect_rev=it["rev"],
                             draft={**(it.get("draft") or {}), "keepalive": ka})
            return "noted"
        except Conflict:
            it = store.get(it["id"])
            if not it or it["status"] != "listed":
                raise
    raise Conflict(f"{it['id']}: registering the platform question conflicted 3 times")


def card_open(items: list[dict], deps, now: datetime) -> bool:
    """After asking Muse to answer it waits on an approval sheet → read-only look at the phone (peek, no typing or tapping): sheet still on screen = True, meanwhile ⛔ no new words to Muse
    (they cannot be sent and the text left in the input box blocks all later messages). Cannot look (phone busy) counts as still there. Sheet gone (expired / dismissed) = False."""
    for it in items:
        p = (((it.get("draft") or {}).get("keepalive") or {}).get("assistant") or {}).get("pending") or {}
        # unfinished ones (timeout / streaming / unmatched) may pop the sheet later, check them too
        # unknown (send result unclear) may also have popped a sheet
        if p.get("state") not in ("claimed", "unknown") or p.get("reply_status") == "done" or not p.get("sent_at"):
            continue
        if now - datetime.fromisoformat(p["sent_at"]) > CARD_WAIT:
            continue
        try:
            got = deps.peek(p.get("text") or p.get("said", ""), f"{p['rid']}-hold{now:%d%H%M}")
        except Exception:
            return True
        return got.get("status") == "approval"
    return False


def answer_prompt(it: dict, title: str, pending: dict) -> str:
    """Tell Muse to answer the platform from records: not sold yet. ⛔ Mark sold / delete / edit / relist / contact buyers; if the platform offers Renew / Keep, choose that."""
    said = (P.ascii_text(pending.get("said", "")) or "")[:200]
    return (f'Hi Muse, this is Gideon, answering for Alex. Facebook\'s own automated Marketplace Assistant (a platform message, '
            f'not a buyer) asked about Alex\'s listing (ref {it["id"]}, "{title}"): "{said}" Alex\'s records say this item is '
            "still for sale and NOT sold. Please answer it once in that Marketplace Assistant conversation: choose the option "
            "that says the item is not sold / still for sale (for example No or Still selling); if it also offers Renew or Keep "
            "listed, choose that. Do not mark the item sold, do not delete, edit or relist the listing, and do not message any "
            "buyer. When done reply ANSWERED: yes and CHOSE: the option you tapped. If you cannot, reply CANNOT: and the reason.")
