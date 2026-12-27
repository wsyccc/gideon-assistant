# -*- coding: utf-8 -*-
"""Marketplace publishing (design: docs/design/idle-listing.md, "Publishing"): owner approves the draft -> push photos to the phone album ->
Muse reviews -> (Muse changes something / unclear -> owner decides on a card) -> Muse publishes -> read back link, title, price and compare with the final draft.

Division of labor: Muse acts (in the Meta AI app on the phone, addressed via `muse.chat`, replies read via `musechat.peek`); Gideon guards:
- Price / description changes (any field) always need an owner tap; Muse's edits are never adopted automatically; the floor price never goes into Muse's prompt.
- The publish instruction is sent once: stage=sent is written to the DB before asking Muse; unknown outcome / no link after the full wait -> unknown, the owner is told to check,
  and it is never resent (no duplicate listings). Only an explicit executor failed (not sent) retries with a new request_id.
- Can't get it out (says CANNOT, no photos, copy can't be sent, review / publish repeatedly not sent) -> ⛔ never handed to the owner for manual publishing: parked for repair
  (repair), a fix item is filed, and once it is done publishing resumes from the resume point (publishrepair). Per the research (docs/design/muse.md: no personal FB publishing API;
  browser automation has risk-control / ToS risk) Gideon never publishes itself.
States: approved -> reviewing (sub-steps photos / review / await_alex / ready / repair) -> publishing (photos_sent / sent /
await_link / in_review / ready / repair / unknown) -> listed. Muse replies "submitted to FB review" -> in_review: ask read-only every hour, listed only once a link is read. After ready, photos are first sent to Muse as chat attachments (Muse runs in the cloud and can't see the phone album); only after reading back N images
does it enter photos_sent and publishing is requested. Publish answered CANNOT -> heal: models judge the cause tier by tier, one more attempt (publishheal). Sub-steps and pending owner cards (notice, cleared only once sent) live in draft.publish; DB writes go through store.transition's rev gate.
Owner-facing cards, toasts and manual-publish / repair reasons are Chinese by design; prompts to Muse are English (ASCII only)."""
from __future__ import annotations

import contextlib
import re
import secrets
import tempfile
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable, TypedDict, cast

from ..connectors.musechat import PhoneBusy, is_busy_msg
from ..core.executor import BeforeEffectError
from . import publishheal as H
from . import publishrepair as R
from . import scrub as S
from . import sell as SELL
from .draft import card, md
from .store import Conflict, Store

MAX_TRIES = 4            # max explicit executor failures (not sent) before parking for repair
FAST_POLLS = 4           # check every round for the first few rounds after publishing; then at least POLL_GAP apart (each check wakes and unlocks the phone)
POLL_GAP = timedelta(hours=1)
WAIT_MAX = timedelta(hours=24)   # max wait for the link after publishing: deadline without a link -> unknown, owner checks; never resend
REVIEW_GAP = timedelta(hours=1)  # submitted to FB review (in_review): how often to ask Muse for the link / status (each ask types and wakes the phone)
REVIEW_MAX = timedelta(hours=48)  # how long to wait for review: deadline without a link -> unknown, owner checks Your listings; never resend
MUSE_MAX = 1500          # = musechat.MAX_LEN (one-message limit)
NOT_RUN = ("failed", "rejected", "needs_clarification")   # these executor statuses = definitely nothing done (rejected before reaching the handler)
APPROVE_TRIES = 3        # max explicit executor failures / approval sheet not found when tapping, then a card asks the owner
PHONE_DIR = "/sdcard/Pictures"
TICK = ("approved", "reviewing", "publishing", "listed")
WAITING = ("await_alex", "repair", "unknown", "done")
PHONE_STAGES = ("photos", "review", "ready")   # these steps drive the phone: if the phone is unavailable, skip the whole round without counting (await_link checks the timeout in _await before probing)
# Muse's photo receipt: the whole reply starts with RECEIVED, e.g. "RECEIVED: 2" / "RECEIVED 1 PHOTO" (observed); "I have not received 2" doesn't count
RECEIVED_RE = re.compile(r"\W{0,4}RECEIVED\W{0,4}(\d+)\b", re.I)
LINK_RE = re.compile(r"https?://(?:www\.|m\.|web\.)?facebook\.com/marketplace/item/(\d+)", re.I)
KEYS = ("VERDICT", "TITLE", "PRICE", "DESCRIPTION", "REASON", "LINK", "PHOTOS", "CANNOT", "STATUS", "ITEM_ID")
# The Meta AI app turns links in replies into "Log into Facebook" preview cards, leaving LINK: empty in the text (observed; no URL in the UI tree either)
# -> also request ITEM_ID (the digits after /marketplace/item/; pure digits don't become cards) and Gideon builds the link itself
ITEM_ID_RE = re.compile(r"\W*(\d{6,20})\W*$")
ASK_ITEM_ID = "ITEM_ID: only the digits after /marketplace/item/ in that url (this chat app hides urls), "
# Muse says "submitted to Marketplace review, buyers can't see it yet" (observed: empty LINK + Status: submitted for Marketplace review)
# "will be / not yet submitted", "go under review" are future / negative and don't count
_NOT_YET = r"(?<!\bbe )(?<!\bnot )(?<!\byet )(?<!\bgo )(?<!\bgoes )"
_IN_REVIEW_RE = re.compile(r"\bIN[_ ]REVIEW\b|" + _NOT_YET + r"\bsubmitted\s+(?:it\s+)?for\s+(?:\w+\s+){0,2}review|" + _NOT_YET +
                           r"\b(?:under|pending|awaiting)\s+(?:\w+\s+){0,2}review|\bbeing\s+reviewed\b", re.I)
# The STATUS field is judged only by its first word (the prompt asks for LIVE / IN_REVIEW / REJECTED; "not rejected, still under review" isn't a rejection)
_STATUS_RE = re.compile(r"\W*(LIVE|PUBLISHED|ACTIVE|IN[_ ]REVIEW|PENDING|REJECTED|DECLINED|DENIED|REMOVED)\b", re.I)
# Without STATUS, only a perfect-tense "was / has been rejected" counts ("if it is rejected", "hasn't been rejected" don't)
_REJECTED_SAID_RE = re.compile(r"\b(?:was|has\s+been|got)\s+(?:rejected|declined|denied|removed)\b", re.I)
_KEY_RE = re.compile(r"(?<![A-Za-z])\**(" + "|".join(KEYS) + r")\**\s*:\s*\**", re.I)
_ASCII = {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-", "\u2026": "...",
          "\u00a0": " ", "\u00d7": "x", "\u2022": "-", "<": "(", ">": ")"}   # the app swallows <…> as tags from bubbles


class NoPhotos(Exception):
    """The item has no usable photos (Marketplace needs at least 1): park for repair."""


@dataclass
class Deps:
    """Real device: cli.publish_deps; tests inject fakes. chat -> (executor status, result, message); peek / push_photos raising
    BeforeEffectError = nothing done this time (retry next round); send_card -> message_id (empty = not confirmed sent);
    busy(now) -> why the phone can't be used now (check-in window / device.lock), empty = usable.
    send_photos(text, album, n, rid) -> like chat, but via muse.chat with album / photos, sending album images as chat attachments
    (result.photos_seen = image count read back in the bubble); required for publishing, unused by buyers / keepalive."""
    chat: Callable[[str, str], tuple[str, dict, str]]
    peek: Callable[[str, str], dict]
    push_photos: Callable[[dict], dict]
    send_card: Callable[[dict, str], str]
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    busy: Callable[[datetime], str] = lambda now: ""
    # archive(rid, body, meta) -> archive + read back success (Muse replies read by peek go into gideon.muse_turn); None = no archiving
    archive: Callable[[str, str, dict], bool] | None = None
    send_photos: Callable[[str, str, int, str], tuple[str, dict, str]] | None = None
    # approve(expect, rid) -> like chat: executor muse.approve verifies the on-screen approval sheet and taps allow / deny;
    # result.decision = allow / deny / skip (unrecognized, not tapped) / none (no sheet on screen). None = no auto-tap; a card asks the owner
    approve: Callable[[dict, str], tuple[str, dict, str]] | None = None
    # checkpoints(flow name) → context manager yielding a checkpointer: real = NAS PG (flowgraph.pg_checkpointer); tests inject an in-memory one
    checkpoints: Callable[[str], Any] = lambda flow: FG.pg_checkpointer(flow)
    # receipt(request_id) → status of this machine's executor receipt (succeeded / failed / unknown / running…), no receipt → None;
    # raises if unreadable. None (not wired) = unreadable (after an interrupted photo send, read the old receipt before choosing to resend with a new id or ask the owner)
    receipt: Callable[[str], str | None] | None = None
    # agent(task, chain=(tier,)) → single-tier model call, used to judge why publish answered CANNOT (publishheal); None = no self-healing, straight to the fallback
    agent: Callable[..., Any] | None = None
    # file_fix(order) → fix item id (dedupe then file); fix_status(id) → backlog status; update_card(message_id, card) replaces a sent card entirely
    #. None = not wired on this machine: parked items stay, no item filed, no resume, no old card changed
    file_fix: Callable[[dict], str] | None = None
    fix_status: Callable[[str], str] | None = None
    update_card: Callable[[str, dict], None] | None = None


# ---------------- copy (pure functions) ----------------

def ascii_text(t: str) -> str | None:
    """Muse accepts only printable ASCII (adb input text): replace common curly quotes / dashes, strip accents; anything else left -> None (can't send)."""
    t = "".join(_ASCII.get(c, c) for c in str(t or ""))
    t = "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))
    t = " ".join(t.split())
    return t if all(" " <= c <= "~" for c in t) and "%s" not in t else None


def copy_of(d: dict) -> dict:
    """Draft -> title / price / description (with pickup line) / category / condition to publish."""
    pickup = d.get("pickup_en") or S.pickup_line(d)
    return {"title": str(d.get("title", "")).strip(), "price_cad": d.get("price_cad"),
            "description": " ".join(x for x in (str(d.get("description_en", "")).strip(), pickup) if x),
            "category": str(d.get("category") or "Other"), "condition": str(d.get("condition") or "Used")}


def copy_problem(c: dict, *, draft: dict | None = None) -> str:
    """Whether the final draft can go to Muse: non-ASCII / privacy gate / no price. Empty = OK."""
    if not isinstance(c.get("price_cad"), (int, float)) or c["price_cad"] <= 0:
        return "没有价格"
    for k in ("title", "description", "category", "condition"):
        outbound = ascii_text(c.get(k, ""))
        if outbound is None:
            return f"{k} 有英文以外的字符,Muse 那边打不出来"
        if S.has_deal_pickup(outbound):
            return f"{k} 含成交地址，只能在同意约见后私发"
    d = draft or {}
    pickup = d.get("pickup_en") or S.pickup_line(d)
    description = str(c.get("description", ""))
    attached = description.endswith(pickup)
    fields = {"title": str(c.get("title", "")), "description_en": description.removesuffix(pickup).strip(),
              "pickup": pickup if attached else ""}
    for k, text in fields.items():
        approved_text = pickup if k == "pickup" else str(d.get(k, "")).strip()
        allowed = SELL.copy_allowed(d, k, text) if text == approved_text else set()
        if any(("缺失信息", S.literal(v)) not in allowed for v in S.missing_information(text)):
            return f"{k} 含缺失信息占位词"
        if hits := S.check(text, allowed=allowed):
            return "文案过不了隐私闸:" + "、".join(hits)
    if draft is not None and (pickup != S.pickup_line(d) or not attached):
        return "草稿取货句已过期或缺失，请出一张带新取货地点的草稿卡片再同意"
    return ""


def _money(v) -> str:
    return f"{float(v):g}"


def _listing(c: dict) -> str:
    return (f"TITLE: {ascii_text(c['title'])} PRICE: {_money(c['price_cad'])} CAD CATEGORY: {ascii_text(c['category'])} "
            f"CONDITION: {ascii_text(c['condition'])} DESCRIPTION: {ascii_text(c['description'])}")


def review_prompt(iid: str, c: dict) -> str:
    return (f"Hi Muse, this is Gideon. Alex approved the Facebook Marketplace listing below (ref {iid}). Please only "
            "review it now: do NOT publish, change anything or call any tools. Check the title, price and description "
            "for anything that would hurt the sale or break Marketplace rules. Reply in exactly this format. If it is "
            "fine: VERDICT: OK. If you suggest changes: VERDICT: CHANGES, then only the fields you would change "
            "(TITLE: ..., PRICE: number in CAD, DESCRIPTION: ...), then REASON: one sentence. LISTING: " + _listing(c))


def photos_prompt(iid: str, n: int) -> str:
    """The message sent with the photos (chat attachments): receive photos only, don't publish yet; the next message is the listing."""
    return (f"Hi Muse, this is Gideon. Attached are the {n} photo(s) for the Facebook Marketplace listing Alex approved "
            f"(ref {iid}). Please keep them for that listing and do NOT publish anything yet: I will send the listing "
            "details in my next message. Reply RECEIVED: and the number of photos you got.")


def publish_prompt(iid: str, c: dict, n: int, *, retry: bool = False, repairs: int = 0) -> str:
    """Request publishing: photos reference the chat attachments sent with the previous message (never mention the phone album: Muse is in the cloud and can't see it, it replied CANNOT)."""
    # retry: the one extra attempt after CANNOT. The instruction must differ from the previous text: peek finds "our message" by its text, ⛔ else it matches the old bubble and reads the old reply
    again = (f", resend {repairs}" if repairs else "") + (", second attempt" if retry else "")   # same for resumes after repair
    text = (f"Hi Muse, this is Gideon. Alex approved this listing (ref {iid}{again}); please publish it on Facebook Marketplace "
            f"exactly as written, once only. Photos: use the {n} photo(s) I just sent in this chat for ref {iid}. Do not change "
            "the title, price or description and do not message any buyer. When it is "
            "published reply with: LINK: the listing url, " + ASK_ITEM_ID + "TITLE: the title as published, PRICE: the price as published, "
            "PHOTOS: the number of photos in the listing. "
            "If you cannot publish it, reply CANNOT: and the reason. LISTING: " + _listing(c))
    if repairs and len(text) > MUSE_MAX:     # the resume marker must not push a draft that used to fit over the limit
        return publish_prompt(iid, c, n, retry=retry)
    return text


def owner_copy_allowed(text: str, request_id: str, *, store: Store | None = None) -> set[tuple[str, str]]:
    """Muse's general privacy gate adopts the exception only for review/publish text generated from the current final draft in the DB."""
    match = re.fullmatch(r"idle-(rv|pb)-(idle-[0-9a-f]{8})-(\d+)-(\d+)", request_id)
    if not match:
        return set()
    kind, iid, rev, seq = match.groups()
    if store is None:
        from .store import default_store
        store = default_store()
    it = store.get(iid) if store else None
    if not it:
        return set()
    draft = it.get("draft") or {}
    pub = draft.get("publish") or {}
    if not SELL.is_chat(it) or SELL.frozen_problem(it) or pub.get("key") != f"{iid}-{rev}" or str(pub.get("seq")) != seq:
        return set()
    if kind == "rv" and it["status"] == "reviewing" and pub.get("stage") == "review":
        copy = pub["orig"]
        expected = review_prompt(iid, copy)
    elif kind == "pb" and it["status"] == "publishing" and pub.get("stage") == "sent" and pub.get("rid") == request_id:
        copy = pub["final"]
        expected = publish_prompt(iid, copy, pub["photos"], retry=bool(pub.get("healed")), repairs=int(pub.get("repairs", 0)))
    else:
        return set()
    if copy != copy_of(draft) or copy_problem(copy, draft=draft) or text != " ".join(expected.split()):
        return set()
    return {(k, S.literal(v)) for k, v in S.findings(text)}


def fields(text: str) -> dict:
    """KEY: value pairs in a Muse reply (case-insensitive, markdown asterisks stripped; first occurrence of a key wins)."""
    out: dict = {}
    ms = list(_KEY_RE.finditer(text or ""))
    for i, m in enumerate(ms):
        k = m.group(1).upper()
        v = (text[m.end():ms[i + 1].start() if i + 1 < len(ms) else len(text)]).strip().strip("*").strip()
        out.setdefault(k, " ".join(v.split()).rstrip(" ;,"))
    return out


def price_of(v) -> float | None:
    m = re.search(r"\d[\d,]*(?:\.\d+)?", str(v or ""))
    return float(m.group().replace(",", "")) if m else None


def _same_text(a: str, b: str) -> bool:
    return " ".join(str(a or "").split()).casefold().rstrip(".") == " ".join(str(b or "").split()).casefold().rstrip(".")


def classify_review(reply: str, orig: dict, *, draft: dict | None = None) -> tuple[str, dict, list[str]]:
    """-> (ok / changes / unclear, changes {title, price_cad, description}, problems with the edit). Decided in code: unrecognized VERDICT = unclear (to the owner)."""
    f = fields(reply)
    verdict = (f.get("VERDICT", "").split() or [""])[0].upper().strip(".:")
    prop, probs = {}, []
    if f.get("TITLE") and not _same_text(f["TITLE"], orig["title"]):
        prop["title"] = f["TITLE"][:100]
    if f.get("PRICE"):
        p = price_of(f["PRICE"])
        if p is None or p <= 0:
            probs.append(f"Muse 给的价格认不出:{f['PRICE'][:40]}")
        elif round(p, 2) != round(float(orig["price_cad"]), 2):     # a one-cent difference is still a price change needing an owner tap
            prop["price_cad"] = p
    if f.get("DESCRIPTION") and not _same_text(f["DESCRIPTION"], orig["description"]):
        description = f["DESCRIPTION"]
        if draft is not None:
            pickup = S.pickup_line(draft)
            if not description.endswith(pickup):
                stem = pickup.removesuffix(".")
                previous = description.rstrip(".")
                if previous.casefold().endswith(stem.casefold()):
                    description = (previous[:-len(stem)].rstrip() + " " + pickup).strip()
                else:
                    description += " " + pickup
        if not _same_text(description, orig["description"]):
            prop["description"] = description
    for k in ("title", "description"):
        if k in prop and ascii_text(prop[k]) is None:
            probs.append(f"Muse 改的 {k} 有英文以外的字符")
    problem = copy_problem({**orig, **prop}, draft=draft)
    if prop and problem:
        probs.append("Muse 改稿不能用:" + problem)
    if verdict == "OK" and not prop and not probs:
        return "ok", {}, []
    if verdict in ("CHANGES", "OK") and (prop or probs):
        return "changes", prop, probs
    return "unclear", prop, probs + ([] if verdict else ["没认出 VERDICT"])


def check_listing(reply: str, final: dict, photos: int | None = None, *, link_field: bool = False) -> tuple[dict | None, list[str]]:
    """Publish reply -> (listing {url, item_id, title, price_cad, photos} or None, differences from the final draft). No link -> None.
    photos: number of images pushed to the album (if given, Muse's PHOTOS is checked: photo count must equal the last preview's).
    link_field: only links in the LINK: field count (when asking review status, other listings mentioned in the text don't count)."""
    f = fields(reply)
    m = LINK_RE.search(f.get("LINK", "") if link_field else (reply or "")) or ITEM_ID_RE.match(f.get("ITEM_ID", ""))
    if not m:
        return None, []
    listing = {"url": f"https://www.facebook.com/marketplace/item/{m.group(1)}/", "item_id": m.group(1),
               "title": f.get("TITLE", ""), "price_cad": price_of(f.get("PRICE")), "photos": price_of(f.get("PHOTOS"))}
    bad = []
    if not listing["title"]:
        bad.append("Muse 没回标题,核对不了")
    elif not _same_text(listing["title"], ascii_text(final["title"]) or final["title"]):
        bad.append(f"标题不一致:上架「{listing['title'][:80]}」≠ 定稿「{final['title'][:80]}」")
    if listing["price_cad"] is None:
        bad.append("Muse 没回价格,核对不了")
    elif round(listing["price_cad"], 2) != round(float(final["price_cad"]), 2):
        bad.append(f"价格不一致:上架 {_money(listing['price_cad'])} ≠ 定稿 {_money(final['price_cad'])}")
    if photos:
        if listing["photos"] is None:
            bad.append("Muse 没回照片数,核对不了")
        elif int(listing["photos"]) != int(photos):
            bad.append(f"照片数不一致:上架 {int(listing['photos'])} 张 ≠ 定稿 {int(photos)} 张")
    return listing, bad


def review_state(reply: str) -> str:
    """-> live (STATUS says live) / rejected (FB review failed) / review (submitted, in review) / empty (unrecognized). Decided in code; unrecognized -> keep waiting.
    With a STATUS field only its first word counts; otherwise the whole sentence."""
    status = fields(reply).get("STATUS")
    if status is not None:
        m = _STATUS_RE.match(status)
        word = m.group(1).upper().replace(" ", "_") if m else ""
        return {"LIVE": "live", "PUBLISHED": "live", "ACTIVE": "live", "IN_REVIEW": "review", "PENDING": "review",
                "REJECTED": "rejected", "DECLINED": "rejected", "DENIED": "rejected", "REMOVED": "rejected"}.get(word, "") \
            or ("review" if _IN_REVIEW_RE.search(status) else "")
    if _REJECTED_SAID_RE.search(reply or "") and not said_cannot(reply):   # "CANNOT: couldn't verify whether it was rejected" doesn't count
        return "rejected"
    if _IN_REVIEW_RE.search(reply or ""):
        return "review"
    return ""


def status_prompt(iid: str, c: dict) -> str:
    """Scheduled read-only status question during review (never asks to resend / edit / contact buyers). If the title fails the privacy gate it's omitted (ref only)."""
    title = ascii_text(c.get("title", "")) or ""
    named = f' ("{title}")' if title and not S.check(title) else ""
    return (f"Hi Muse, this is Gideon. Status check only for the Facebook Marketplace listing ref {iid}{named} that you "
            "submitted for review earlier: do NOT publish it again, relist, edit it or message anyone. Reply in exactly "
            "this format: STATUS: LIVE or IN_REVIEW or REJECTED, LINK: the listing url if it is live, " + ASK_ITEM_ID + "TITLE: the title "
            "as listed, PRICE: the price as listed, PHOTOS: the number of photos, REASON: one sentence if it was rejected.")


def said_cannot(reply: str) -> str:
    f = fields(reply)
    return f.get("CANNOT", "") or ("Muse 说做不了" if "CANNOT" in f else "")


# ---------------- cards ----------------

def _btn(iid: str, act: str, label: str, key: str, kind: str = "default") -> dict:
    return {"tag": "button", "type": kind, "text": {"tag": "plain_text", "content": label},
            "value": {"idle": iid, "act": act, "pk": key}}


def _show(c: dict) -> str:
    p = c.get("price_cad")
    price = f"C${_money(p)}" if isinstance(p, (int, float)) else "(没有价格)"   # drafts without a price must still produce a manual card
    return S.hide_deal_pickup(f"**{c.get('title', '')}**  **{price}**\n{c.get('description', '')}")


def compare_card(it: dict, pub: dict) -> dict:
    rv, orig = pub.get("review") or {}, pub["orig"]
    prop, key = rv.get("proposal") or {}, pub["key"]
    rows = []
    for k, label in (("title", "标题"), ("price_cad", "价格"), ("description", "描述")):
        if k in prop:
            o, n = (f"C${_money(orig[k])}", f"C${_money(prop[k])}") if k == "price_cad" else (orig[k], prop[k])
            rows.append(f"**{label}**\n原稿:{o}\nMuse:{n}")
    floor = (it.get("draft") or {}).get("floor_cad") if it.get("floor_cad") is None else it["floor_cad"]
    warn = list(rv.get("problems") or [])
    if "price_cad" in prop and floor is not None and prop["price_cad"] < float(floor):
        warn.append(f"Muse 建议价低于底价 C${_money(floor)}〔仅你可见〕")
    head = "Muse 建议这样改,你拍板(⛔ 不点不会采用):" if rv.get("verdict") == "changes" else \
        "Muse 的审稿意见没按格式回,原话在下面,你拍板:"
    els = [md(head), md(S.hide_deal_pickup("\n\n".join(rows)) or "(没有能直接采用的改动)")]
    if warn:
        els.append(md("\n".join("⚠️ " + w for w in warn)))
    els += [md("**Muse 原话**\n" + (S.hide_deal_pickup(str(rv.get("raw", "")))[:1200] or "(空)")), {"tag": "hr"},
            md("**原稿**\n" + _show(orig)), md(f"草稿编号 {it['id']}")]
    acts = []
    if prop and not rv.get("problems"):
        acts.append(_btn(it["id"], "pub_adopt", "✅ 用 Muse 改稿发布", key, "primary"))
    acts.append(_btn(it["id"], "pub_keep", "📄 用原稿发布", key))
    els.append({"tag": "action", "actions": acts})
    return card(f"Muse 审稿:{it['name']}"[:60], "orange", els, subtitle=it["id"])


def check_card(it: dict, pub: dict, reason: str) -> dict:
    """Unsure whether it went out: ask the owner to check (never resend). The only publish card that still needs their eyes."""
    c = pub.get("final") or pub.get("orig") or copy_of(it.get("draft") or {})
    els = [md(f"⚠️ 发布结果不明:请到 Marketplace 的 Your listings 核对有没有发上去,⛔ Gideon 不会重发。\n原因:{reason}"),
           md("**发的内容**\n" + _show(c) + f"\n类别 {c['category']}  成色 {c['condition']}")]
    if pub.get("album"):
        els.append(md(f"图:MI 6 相册「{pub['album']}」{pub.get('photos', 0)} 张"))
    els += [md(f"草稿编号 {it['id']}"), {"tag": "action", "actions": [
        _btn(it["id"], "pub_found", "✅ 已在 Marketplace 上", pub["key"], "primary")]}]
    return card(f"闲置广告结果不明:{it['name']}"[:60], "red", els, subtitle=it["id"])


def allow_card(it: dict, pub: dict, reason: str, *, dup: bool = False, other: bool = False) -> dict:
    """Sent only when Gideon couldn't tap the publish approval sheet itself (unrecognized / tap failed / outcome unknown): says why and asks the owner to check on the phone.
    dup = this publish was already allowed / the sheet may have been tapped away, and Muse shows "create" again: ⛔ don't tell the owner "allow if it matches" (following it could list twice).
    other = the sheet on screen isn't necessarily this publish: ⛔ don't tell them "reject if different"."""
    how = ("⚠️ 可能重复上架:这次发布之前的审批单已经被点过,再允许可能发出第二条。请先到 Marketplace 的 Your listings 看有没有"
           "这条;已经有了就在手机上点**拒绝**,确认没有再点允许。" if dup else
           "这张审批单不一定是这次发布的:和下面的定稿一致才点允许;不一致按它自己的事处理,⛔ 别只因为和本次定稿不同就点拒绝。"
           if other else "请在手机上核对审批单与下面的定稿一致再点允许(不一致点拒绝)。批准后 Gideon 会读回链接核对。")
    return card(f"{'⚠️ ' if dup else ''}Muse 的发布审批要你看一眼:{it['name']}"[:60], "red" if dup else "blue",
                [md(f"Muse 准备发布这条广告、在 MI 6 的 Meta AI App 里等批准,Gideon 这次没替你点:{reason}\n{how}"),
                 md(_show(pub["final"])), md(f"草稿编号 {it['id']}")], subtitle=it["id"])


#: Muse's approval sheet shows the broad Marketplace category, which shares no word with our category names (a real sheet: Baby & Kids shows family).
#: add only ones seen on the device; muse.approve compares "one side's words are a subset of the other's", so including the broad name in the expectation matches
SHEET_GROUP = {"Baby & Kids": "family"}


def approve_expect(it: dict, pub: dict) -> dict:
    """muse.approve expectations = the final draft sent to Muse (ASCII text, same as _listing): title / price / description / photo count."""
    c = pub["final"]
    out = {"kind": "publish", "title": ascii_text(c["title"]) or str(c["title"]), "price": _money(c["price_cad"]),
           "description": ascii_text(c.get("description", "")) or "", "ref": it["id"],
           "category": " ".join(filter(None, (ascii_text(c.get("category", "")), SHEET_GROUP.get(c.get("category"))))),
           "condition": ascii_text(c.get("condition", "")) or ""}
    if pub.get("photos"):
        out["photos"] = int(pub["photos"])
    return out


def review_card(it: dict, pub: dict) -> dict:
    hours = int(REVIEW_MAX.total_seconds() // 3600)
    return card(f"已提交 Facebook 审核:{it['name']}"[:60], "blue",
                [md("Muse 已经把这条广告提交给 Facebook 审核了,审核通过前买家还看不到。你不用做什么:Gideon 每小时问一次 Muse,"
                    f"通过了就把链接发给你;被拒会告诉你原因;{hours} 小时还没过也会告诉你。"),
                 md(_show(pub["final"])), md(f"草稿编号 {it['id']}")], subtitle=it["id"])


def status_approval_card(it: dict, pub: dict, reply: str) -> dict:
    return card(f"Muse 查审核状态时要批准:{it['name']}"[:60], "orange",
                [md("Gideon 只叫 Muse 查这条广告审核过没过(⛔ 没叫它重发 / 改),它却在 MI 6 的 Meta AI App 里弹了审批单,Gideon 没点。"
                    "有空看一眼:是查看类的可以允许,要发布 / 改广告的点拒绝。Gideon 一小时后再问。"),
                 md("**Muse 原话**\n" + (S.hide_deal_pickup(reply)[:600] or "(空)")), md(f"草稿编号 {it['id']}")], subtitle=it["id"])


def listed_card(it: dict, pub: dict) -> dict:
    lst, bad = pub.get("listing") or {}, pub.get("mismatch") or []
    els = [md(f"**已上架** {lst.get('url', '')}\n上架标题:{lst.get('title', '')}\n上架价格:C${_money(lst['price_cad']) if lst.get('price_cad') is not None else '?'}")]
    if bad:
        els.append(md("⚠️ **与定稿不一致,请到广告里核对 / 改正**(Gideon 不会自己重发):\n" + "\n".join("· " + b for b in bad)))
    els.append(md(f"草稿编号 {it['id']}"))
    return card(f"{'⚠️ 上架内容不一致' if bad else '✅ 已上架'}:{it['name']}"[:60], "orange" if bad else "green", els,
                subtitle=it["id"])


# ---------------- the sub-steps (graph nodes call these; the scheduled job calls tick every round) ----------------

def _save(store: Store, it: dict, to: str, pub: dict, *, notice: dict | None = None) -> dict:
    if notice is not None:
        pub = {**pub, "notice": notice}
    return store.transition(it["id"], to, expect=it["status"], expect_rev=it["rev"],
                            draft={**(it.get("draft") or {}), "publish": pub})


def _healed(pub: dict, mid: str, reason: str) -> str:
    """For items auto-fixed once and still not through (not in review): the reason starts with a plain note of "what was tried"."""
    h = pub.get("healed") or {}
    return f"{H.DID[h['action']]}{mid}{reason}" if h and not h.get("ok") else reason


def _repair(store: Store, it: dict, pub: dict, reason: str, *, resume: str, what: str, auto: bool = True,
            own: bool = False, quote: str = "") -> dict:
    """Definitely not sent and code can't fix it → park for repair (the fix item and Elsa's line happen in _flush; if filing fails it retries next round).
    quote = the other side's (Muse / model) words: kept only in the item record, ⛔ never in the fix item (it is auto-dispatched to a dev session with write access)."""
    brief = _healed(pub, ",仍不行:", reason)
    pub = R.entered(pub, brief + quote, brief=brief, resume=resume, what=what, auto=auto, own=own)
    return _save(store, it, it["status"] if it["status"] != "approved" else "reviewing", pub)


def _bad_copy(store: Store, it: dict, pub: dict, bad: str, *, resume: str) -> dict:
    return _repair(store, it, pub, f"草稿交不了 Muse:{bad}", resume=resume, what="草稿交不了 Muse", own=True)


def _unknown(store: Store, it: dict, pub: dict, reason: str) -> dict:
    reason = _healed(pub, ",之后结果不明:", reason)
    pub = {**pub, "stage": "unknown", "reason": reason}
    return _save(store, it, it["status"], pub, notice={"key": f"idle-pub:{it['id']}:unknown:{pub['key']}",
                                                       "card": check_card(it, pub, reason)})


def _retire(store: Store, it: dict, deps: Deps) -> dict:
    """Replace the old manual-publish card entirely; if it can't be changed, keep it for next time (its buttons are rejected anyway, handle_action)."""
    pub = (it.get("draft") or {}).get("publish") or {}
    todo = list((pub.get("retire") or {}).get("mids") or [])
    if not todo or deps.update_card is None:
        return it
    left = []
    for mid in todo:
        try:
            deps.update_card(mid, R.retired_card(it, unsure=bool(pub["retire"].get("unsure"))))
        except Exception as e:  # broad catch on purpose — a failed card change doesn't block resuming
            print(f"⛔ {it['id']} old manual-publish card not changed: {type(e).__name__}: {str(e)[:120]}")
            left.append(mid)
    tries = int(pub["retire"].get("tries", 0)) + 1
    keep = {**pub["retire"], "mids": left, "tries": tries} if left and tries < MAX_TRIES else None
    return _save(store, it, it["status"], {**pub, "retire": keep})


def _file_repair(store: Store, it: dict, deps: Deps) -> dict:
    """Parked item without a fix item yet → dedupe and file, record the id and Elsa's line; if filing fails, try next round."""
    pub = (it.get("draft") or {}).get("publish") or {}
    if pub.get("stage") != "repair" or pub["repair"].get("gid") or deps.file_fix is None:
        return it
    try:
        gid = deps.file_fix(R.order(it, pub))
    except Exception as e:  # broad catch on purpose — backlog DB unreachable etc.: file next round
        print(f"⛔ {it['id']} fix item not filed: {type(e).__name__}: {str(e)[:160]}")
        return it
    pub = {**pub, "repair": {**pub["repair"], "gid": gid}}
    print(f"{it['id']} parked for repair ({pub['repair']['what']}), fix item {gid}")
    return _save(store, it, it["status"], pub, notice={"key": f"idle-pub:{it['id']}:repair:{pub['key']}:{pub['repairs']}",
                                                       "card": R.note_card(it, pub)})


def _settle(store: Store, it: dict, deps: Deps) -> dict:
    """Before advancing: old manual records go back to automatic; a parked item whose fix item is done → resume from the resume point. A DB change wakes the parked thread."""
    pub = (it.get("draft") or {}).get("publish") or {}
    if it["status"] not in ("reviewing", "publishing"):
        return it
    if pub.get("stage") == "manual":
        unsure, stage = R.revive_plan(pub)
        pub = {**pub, "retire": {"mids": R.retired_cards(pub), "unsure": unsure}}
        if unsure:
            return _unknown(store, it, {**pub, "notice": None},
                            f"原来记的是交你手动发,发没发出去说不准:{pub.get('reason', '')}")
        print(f"{it['id']} old manual-publish record back to automatic, resuming from {stage}")
        return _save(store, it, it["status"], R.resumed(pub, stage))
    if pub.get("stage") != "repair" or not pub["repair"].get("gid") or deps.fix_status is None or pub.get("notice"):
        return it                                   # that line is still unsent: send it first, ⛔ don't drop it while resuming
    gid = pub["repair"]["gid"]
    try:
        status = deps.fix_status(gid)
    except Exception as e:  # broad catch on purpose — item status unreadable: keep it parked
        print(f"⛔ {it['id']} cannot read fix item {gid}: {type(e).__name__}: {str(e)[:120]}")
        return it
    if status != "done":
        return it
    stage = pub["repair"]["from"]
    print(f"{it['id']} fix item {gid} is done, resuming from {stage}")
    return _save(store, it, it["status"], R.resumed(pub, stage))   # the copy is still the one the owner approved; changing it needs a new approval


def _flush(store: Store, it: dict, deps: Deps) -> dict:
    """Pending owner card: cleared only once sent (message_id received); on failure kept for next round (same key; Feishu dedups by key)."""
    it = _file_repair(store, _retire(store, it, deps), deps)
    pub = (it.get("draft") or {}).get("publish") or {}
    n = pub.get("notice")
    if not n:
        return it
    try:
        mid = deps.send_card(n["card"], n["key"])
    except Exception as e:  # couldn't send: state unchanged, resend next round
        print(f"⛔ {it['id']} card not sent: {type(e).__name__}: {e}")
        return it
    if not mid:
        return it
    pub = {**pub, "notice": None, "sent_cards": [*pub.get("sent_cards", []), {"key": n["key"], "message_id": mid}]}
    return _save(store, it, it["status"], pub)


def start(store: Store, it: dict) -> dict:
    d = it.get("draft") or {}
    pub = {"stage": "photos", "tries": 0, "seq": 0, "orig": copy_of(d), "key": f"{it['id']}-{it['rev']}"}
    bad = copy_problem(pub["orig"], draft=d) or (SELL.frozen_problem(it) if SELL.is_chat(it) else "")
    if d.get("pickup_en") and d["pickup_en"] != S.pickup_line(d):
        bad = "草稿取货句已过期，请出一张带新取货地点的草稿卡片再同意"
    if bad:                                  # judge before persisting: items Muse can't take go approved → reviewing/repair in one write
        return _bad_copy(store, it, pub, bad, resume="photos")
    return _save(store, it, "reviewing", pub)


def _failed_retry(store: Store, it: dict, pub: dict, stage: str, what: str, msg: str, *, counted: bool = True) -> dict:
    """Not sent: new request_id (seq+1) next round. counted=False (the failure was phone busy, grabbed after the pre-check) -> not counted."""
    tries = int(pub.get("tries", 0)) + (1 if counted else 0)
    pub = {**pub, "stage": stage, "tries": tries, "seq": int(pub.get("seq", 0)) + 1, "last_error": msg[:200]}
    if tries >= MAX_TRIES:
        return _repair(store, it, pub, f"{what}连续 {tries} 次没成:{msg[:400]}", resume=stage, what=f"{what}没成")
    return _save(store, it, it["status"], pub)


def _photos(store: Store, it: dict, pub: dict, deps: Deps) -> dict:
    try:
        got = deps.push_photos(it)
    except NoPhotos as e:
        return _repair(store, it, pub, f"没有可用的图(Marketplace 至少要 1 张):{e}", resume="photos", what="没有可用的图",
                       own=True)
    except PhoneBusy as e:                   # check-in window / phone held: phone untouched, not counted, retry next round
        print(f"{it['id']} photos not pushed this round: {e}")
        return it
    except BeforeEffectError as e:
        return _failed_retry(store, it, pub, "photos", "图推到手机", str(e))
    pub = {**pub, "stage": "review", "tries": 0, "album": got["album"], "photos": len(got["files"])}
    if SELL.is_chat(it) and ((it.get("draft") or {}).get("chat") or {}).get("muse_reviewed"):
        # Selling chat: Muse already reviewed once and the owner approved again after seeing its comments -> no second review (avoids endless review loops), publish directly
        pub = {**pub, "stage": "ready", "final": pub["orig"]}
    elif pub.get("final"):                   # resuming only re-pushes photos: reviewed and finalised ones aren't reviewed again
        pub = {**pub, "stage": "ready"}
    return _save(store, it, "reviewing", pub)


def _review(store: Store, it: dict, pub: dict, deps: Deps) -> dict:
    rid = f"idle-rv-{pub['key']}-{pub['seq']}"     # includes this approval's key: approving again after edits doesn't collide with old receipts
    status, res, msg = deps.chat(review_prompt(it["id"], pub["orig"]), rid)
    if status == "failed":                   # phone grabbed after the pre-check: the executor receipt carries the PhoneBusy tag -> not counted
        return _failed_retry(store, it, pub, "review", "交 Muse 审稿", msg, counted=not is_busy_msg(msg))
    if status != "succeeded":                # review isn't an outbound action, but whether it was sent is unknown: ⛔ no resend this round, park for repair
        return _repair(store, it, pub, f"给 Muse 的审稿消息结果不明({status}:{msg[:200]}),没再发", resume="review",
                       what="交 Muse 审稿没成")
    reply = str(res.get("reply", ""))
    verdict, prop, probs = classify_review(reply, pub["orig"], draft=it["draft"])
    if res.get("reply_status") != "done":    # incomplete / own message unrecognized: content may not be this review, so no "use edits" option
        verdict, prop = "unclear", {}
        probs = [f"Muse 的回复不完整或认不准是对这次的({res.get('reply_status')}),只给原话参考", *probs]
    review = {"rid": rid, "verdict": verdict, "proposal": prop, "problems": probs, "raw": reply[:3000]}
    if verdict == "ok":
        return _save(store, it, "reviewing", {**pub, "stage": "ready", "tries": 0, "review": review, "final": pub["orig"]})
    if SELL.is_chat(it):                     # selling chat: Muse's changes / unclear comments go back to the chat as a new preview; publishing only after the owner approves again (never auto-adopted)
        return store.transition(it["id"], "chatting", expect=it["status"], expect_rev=it["rev"],
                                draft=SELL.back_to_chat(it, review))
    pub = {**pub, "stage": "await_alex", "review": review}
    return _save(store, it, "reviewing", pub, notice={"key": f"idle-pub:{it['id']}:review:{rid}", "card": compare_card(it, pub)})


def _publish_text(it: dict, pub: dict) -> tuple[str, str]:
    """-> (publish instruction text, reason Muse can't take it). Checked before sending photos and before requesting publish: if the copy can't be sent, photos aren't sent first."""
    final = pub["final"]
    bad = copy_problem(final, draft=it["draft"]) or (SELL.frozen_problem(it) if SELL.is_chat(it) else "")
    text = publish_prompt(it["id"], final, int(pub.get("photos", 0)), retry=bool(pub.get("healed")),
                          repairs=int(pub.get("repairs", 0)))
    if not bad and len(text) > MUSE_MAX:
        bad = f"广告太长({len(text)} 字符 > {MUSE_MAX}),一句话发不完"
    return text, bad


def _send_photos(store: Store, it: dict, pub: dict, deps: Deps) -> dict:
    """ready → send album images to Muse as chat attachments (muse.chat with album / photos); only when the bubble reads back photos_seen == N and Muse's receipt
    RECEIVED == N does it enter photos_sent (Muse is in the cloud and can't see the phone album); the caller immediately requests publishing. failed → new request_id
    next round (phone grabbed doesn't count); unknown / wrong count / Muse didn't confirm receipt → park for repair, ⛔ no immediate resend (images would pile up in the chat)."""
    if deps.send_photos is None:
        raise RuntimeError("publishing Deps lack send_photos (photos must be sent before requesting publish)")
    _, bad = _publish_text(it, pub)
    if bad:
        return _bad_copy(store, it, pub, bad, resume="ready")
    n, album = int(pub.get("photos") or 0), str(pub.get("album") or "")
    stuck = partial(_repair, store, resume="ready", what="把图发给 Muse 没成")
    if n < 1 or not album:
        return _repair(store, it, pub, "没有推到手机上的图,发不了给 Muse", resume="photos", what="把图发给 Muse 没成")
    rid = f"idle-ph-{pub['key']}-{pub['seq']}"     # includes this approval's key + seq: a new id on failure avoids old receipts
    if pub.get("photos_rid") == rid:         # this id was used last time without recording a result (interrupted): read the old receipt first
        why = _photo_receipt_problem(deps, rid)
        if why:                              # a set of photos may already be out: ⛔ no resend this round (the chat would hold two), park for repair
            return stuck(it, pub, why)
        pub = {**pub, "seq": int(pub.get("seq", 0)) + 1}   # definitely not sent / sent but no longer "just sent" → new id, resend, not counted
        rid = f"idle-ph-{pub['key']}-{pub['seq']}"
    pub = {**pub, "photos_rid": rid}
    it = _save(store, it, it["status"], pub)   # record the id before calling (persist first, like sent)
    status, res, msg = deps.send_photos(photos_prompt(it["id"], n), album, n, rid)
    if status == "failed":                   # not sent (incl. leftover attachments / unrecognized picker): new request_id; phone grabbed isn't counted
        return _failed_retry(store, it, pub, "ready", "把图发给 Muse", msg, counted=not is_busy_msg(msg))
    if status != "succeeded":
        return stuck(it, pub, f"给 Muse 发图的结果不明({status}:{msg[:200]}),没再发")
    seen = res.get("photos_seen")
    if not isinstance(seen, int) or isinstance(seen, bool) or seen != n:
        return stuck(it, pub, f"给 Muse 发图后读回 {seen} 张 ≠ 推到手机的 {n} 张,没再发")
    reply = str(res.get("reply", ""))
    pub = {**pub, "photos_seen": seen, "photos_reply": reply[:500]}
    got = RECEIVED_RE.match(reply) if res.get("reply_status") == "done" else None
    if said_cannot(reply) or not got or int(got.group(1)) != n:
        return stuck(it, pub, f"发图({n} 张)后 Muse 没确认收到 {n} 张,没叫发布", quote=f":{reply[:200] or '(没回)'}")
    pub = {**pub, "stage": "photos_sent", "photos_at": deps.now().isoformat()}
    return _save(store, it, it["status"], pub)


def _photo_receipt_problem(deps: Deps, rid: str) -> str:
    """After an interrupted photo send, the old id's executor receipt → reason to park; empty = safe to resend with a new id. No receipt (executor never started) / failed kinds = definitely not sent;
    succeeded = sent but no longer "just sent" (other messages may have come in between) → resend too; unknown / running / unreadable = may be out → park."""
    try:
        st = deps.receipt(rid) if deps.receipt is not None else "读不了(这台没接收据)"
    except Exception as e:  # broad catch on purpose — receipt DB unreadable = don't know whether it was sent
        st = f"读不了({type(e).__name__})"
    if st is None or st in NOT_RUN or st == "succeeded":
        return ""
    return f"上次给 Muse 发图(请求 {rid})中断,执行器收据是 {st},可能已经发出一份图,⛔ 没再发"


def _other_publishing(store: Store, iid: str) -> str:
    """Another item has requested publishing and still waits for Muse / owner approval (sent / await_link) or is being judged for CANNOT (heal) → its id. Only one item publishes at a time:
    while Muse waits for approval the picker blocks attachments (wasting the next item's retries), and interleaved images / instructions would make "the images just sent" point wrong."""
    for other in store.list("publishing"):
        stage = ((other.get("draft") or {}).get("publish") or {}).get("stage")
        if other["id"] != iid and stage in ("sent", "await_link", "heal"):
            return other["id"]
    return ""


def _stale_photos(store: Store, it: dict, pub: dict) -> dict:
    """DB stuck at photos_sent = last time publishing wasn't requested right after sending photos (interrupted): another item may have sent images in the same chat meanwhile,
    so "use the N images I just sent" would point wrong -> back to ready, resend images with a new request_id, not counted."""
    return _save(store, it, it["status"], {**pub, "stage": "ready", "seq": int(pub.get("seq", 0)) + 1,
                                           "last_error": "发图后没紧接着叫发布,重发图"})


def _publish(store: Store, it: dict, pub: dict, deps: Deps) -> dict:
    text, bad = _publish_text(it, pub)
    if bad:
        return _bad_copy(store, it, pub, bad, resume="ready")
    rid = f"idle-pb-{pub['key']}-{pub['seq']}"
    # Persist first (stage=sent), then ask Muse: a crash in between shows sent next round and counts as unknown; never resend
    pub = {**pub, "stage": "sent", "rid": rid, "sent_text": text, "sent_at": deps.now().isoformat()}
    it = _save(store, it, "publishing", pub)
    status, res, msg = deps.chat(text, rid)
    if status == "failed":                   # executor explicitly didn't send: new request_id (phone grabbed not counted); back to ready to resend images too,
        return _failed_retry(store, it, pub, "ready", "叫 Muse 发布", msg, counted=not is_busy_msg(msg))   # so another item's images can't slip in between
    if status != "succeeded":
        return _unknown(store, it, pub, f"叫 Muse 发布的消息结果不明({status}:{msg[:80]})")
    rs = res.get("reply_status")
    # Reply can't be attributed to our message (unmatched: our message not found on screen) → don't trust its link; peek again next round
    return _on_reply(store, it, pub, str(res.get("reply", "")) if rs in ("done", "approval") else "", rs == "approval", deps,
                     complete=rs == "done" and not res.get("truncated"))


def _on_reply(store: Store, it: dict, pub: dict, reply: str, approval: bool, deps: Deps, *, own: bool = True,
              complete: bool = True) -> dict:
    state = review_state(reply) if not approval else ""     # still awaiting approval = not submitted; "will be submitted for review after approval" isn't in review
    if state == "rejected":                  # judge rejection first: a receipt carrying the original ad link isn't a listing either
        return _rejected(store, it, pub, reply)
    listing, bad = check_listing(reply, pub["final"], pub.get("photos")) if state != "review" else (None, [])
    if listing:                              # has a link but says still in review: buyers can't see it yet; go to in_review and wait for it to say live
        pub = {**pub, "stage": "done", "listing": listing, "mismatch": bad, "last_reply": reply[:2000]}
        return _save(store, it, "listed", pub, notice={"key": f"idle-pub:{it['id']}:listed:{pub['rid']}",
                                                       "card": listed_card(it, pub)})
    why = said_cannot(reply)
    if why:                                  # Muse says explicitly it can't: unsure whether it went out → unknown; definitely not sent → heal or park
        return _cannot(store, it, {**pub, "last_reply": reply[:2000]}, reply, why, maybe_sent=approval or bool(state),
                       complete=complete, deps=deps)
    if state == "review":                    # submitted to FB review (empty LINK): tell the owner once, then ask Muse for status periodically; ⛔ never resend, no more "waiting for your approval" cards
        pub = {**pub, "stage": "in_review", "last_reply": reply[:2000], "review_at": deps.now().isoformat()}
        if pub.get("healed"):                # the fix worked (Muse submitted for review): a later rejection etc. is unrelated to it
            pub["healed"] = {**pub["healed"], "ok": True}
        return _save(store, it, "publishing", pub, notice={"key": f"idle-pub:{it['id']}:in_review:{pub['rid']}",
                                                           "card": review_card(it, pub)})
    pub = {**pub, "stage": "await_link", "last_reply": reply[:2000], "polls": int(pub.get("polls", 0))}
    if approval:                             # Muse awaits approval: Gideon verifies and taps itself
        return _approval(store, it, pub, deps, own=own)
    return _save(store, it, "publishing", pub)


def _cannot(store: Store, it: dict, pub: dict, reply: str, why: str, *, maybe_sent: bool, complete: bool,
            deps: Deps) -> dict:
    """Publish answered CANNOT: only when the code gate (publishheal.blocked) lets it through and it hasn't been fixed yet does it go to heal for a model to judge the cause.
    Gate says it may already be out (an approval sheet appeared / the wording is unsure) or the reply wasn't read fully (the rest may hold a link / review status) → unknown, ⛔ no fix, ⛔ no resume after repair."""
    said = f"Muse 发不了:{why[:200]}"
    f = fields(reply)
    maybe = maybe_sent or "STATUS" in f or bool(LINK_RE.search(reply) or ITEM_ID_RE.match(f.get("ITEM_ID", "")))
    note = H.blocked(pub, reply, why, maybe_sent=maybe)
    if not complete:
        note = f"Muse 的回复没读全,没自动重试;{H.CHECK_LISTINGS}"
    if note:
        return _unknown(store, it, pub, f"{said}。{note}")
    if note is not None or pub.get("healed") or deps.agent is None:     # "" = the code gate did not pass it: ⛔ no self-heal resend
        vague = note is not None and not pub.get("healed")       # not stated as unsent: someone must check before resuming, ⛔ don't auto-dispatch the item
        return _repair(store, it, pub, "Muse 说发不了" + (",没明说没发出去(done 前先核对 Your listings)" if vague else ""),
                       quote=f":{why[:200]}", resume="ready", what="Muse 说发不了", auto=not vague)
    return _save(store, it, "publishing", {**pub, "stage": "heal", "cannot": why[:600]})


def _heal(store: Store, it: dict, pub: dict, deps: Deps) -> dict:
    """heal → the model only judges the cause (read-only, re-judging after an interrupt is fine); fixable → back to ready: resend photos, read back, send the same publish instruction (new request_id);
    otherwise park. healed is recorded and the id switched before acting; a later CANNOT won't come in a second time."""
    reply, why = str(pub.get("last_reply") or ""), str(pub.get("cannot") or "")
    action, tier, note = ("", "", "") if deps.agent is None else H.diagnose(H.scene_of(pub, reply, why), deps.agent)
    if not action:
        judged = f"自动判过:{S.hide_deal_pickup(note)}" if note else "自动判过,没有能安全补救的办法"
        return _repair(store, it, pub, "Muse 说发不了", quote=f":{why[:200]}。{judged}", resume="ready", what="Muse 说发不了")
    pub = {**pub, "healed": {"action": action, "by": tier, "at": deps.now().isoformat(), "cannot": why[:300]},
           "stage": "ready", "tries": 0, "seq": int(pub.get("seq", 0)) + 1,
           "last_reply": "", "polls": 0, "last_poll": None}
    print(f"{it['id']} Muse says it can't publish, {tier} judged it as {action}, trying once more")
    return _save(store, it, "publishing", pub)


def _ask_allow(store: Store, it: dict, pub: dict, reason: str, *, dup: bool = False, other: bool = False) -> dict:
    """Can't tap ourselves → card asking the owner to check on the phone (once per publish; the possible-duplicate warning counts separately)."""
    pub = {**pub, "stage": "await_link"}
    flag = "dup_told" if dup else "allow_told"
    if pub.get(flag):
        return _save(store, it, "publishing", pub)
    pub[flag] = True
    return _save(store, it, "publishing", pub, notice={"key": f"idle-pub:{it['id']}:{'dup' if dup else 'allow'}:{pub['rid']}",
                                                       "card": allow_card(it, pub, reason, dup=dup, other=other)})


def _approval(store: Store, it: dict, pub: dict, deps: Deps, *, own: bool | None = None) -> dict:
    """Muse's publish approval sheet (the owner's go-ahead on the preview is the approval): tap allow only when muse.approve reads back the sheet's title / price (/ description /
    photo count) equal to the final draft item by item; otherwise deny and park for repair (recording the mismatch); unrecognized / tap failed → card asking the owner.
    ⛔ Allow automatically only once per publish (a second "create" sheet may be a duplicate listing; a sheet already gone on read = the owner may have tapped it away, and
    later ones aren't tapped either); persist approve.state=sent before tapping; crash in between / unknown outcome → ⛔ no re-tap, card asking the owner to look.
    n = real failures (phone busy not counted); k = attempt number (new request_id each time: a failed receipt under the same id would be replayed).
    own = the sheet is reliably attributed to this publish's instruction (in its reply / peek found our message); unsure (the sheet covers the chat) → even on mismatch
    ⛔ don't tap deny (it may belong to another flow), hand to the owner. Retries keep the first judgment.
    Order and branches are the shared subgraph `approvalflow`; only this flow's hooks are here."""
    from . import approvalflow as AF
    return AF.run(_PublishSheet(store, it, pub, deps, own))


class _PublishSheet:
    """Sheet of the publish approval (the `approvalflow` module header lists the required methods)."""

    def __init__(self, store: Store, it: dict, pub: dict, deps: Deps, own: bool | None):
        self.store, self.it, self.pub, self.deps, self.own = store, it, pub, deps, own
        self.ap = dict(pub.get("approve") or {})
        self.n, self.k = int(self.ap.get("n", 0)), int(self.ap.get("k", 0))

    def guard(self) -> dict | None:
        store, it, pub, ap, n = self.store, self.it, self.pub, self.ap, self.n
        st = ap.get("state")
        if self.deps.approve is None:
            return _ask_allow(store, it, pub, "这台机器没接自动点审批")
        if st == "allowed":
            return _ask_allow(store, it, pub, "Gideon 已经替这次发布点过一次允许,Muse 又弹了审批单", dup=True)
        if st == "none":
            return _ask_allow(store, it, pub, "上次去点时审批单已经不在(可能你点过了),Muse 又弹了审批单", dup=True)
        if st in ("unknown", "asked", "sent"):
            return _save(store, it, "publishing", pub)   # card already sent / outcome unknown: ⛔ no re-tap
        if n >= APPROVE_TRIES:
            return _ask_allow(store, it, {**pub, "approve": {**ap, "state": "asked"}},      # retried: the screen may show another sheet
                              f"连续 {n} 次没点成:{str(ap.get('last_error', ''))[:120]}", other=True)
        return None

    def claim(self) -> tuple[dict, str]:
        ap, k = self.ap, self.k
        own = bool(ap.get("own", True)) if self.own is None else self.own
        if ap.get("state") == "todo":   # not tapped last time: the screen may now show another sheet; on mismatch only skip, ⛔ deny
            own = False
        rid = f"idle-ap-{self.pub['key']}-{self.pub['seq']}-{k}"
        self.pub = {**self.pub, "approve": {**ap, "state": "sent", "rid": rid, "n": self.n, "k": k + 1, "own": own}}
        self.it = _save(self.store, self.it, "publishing", self.pub)    # ⛔ persist before tapping: a crash in between leaves sent = outcome unknown
        self.ap = self.pub["approve"]
        return {**approve_expect(self.it, self.pub), **({} if own else {"mismatch": "skip"})}, rid

    def click(self, expect: dict, rid: str) -> tuple[str, dict, str]:
        return self.deps.approve(expect, rid)

    def _set(self, to: str, **ap) -> dict:
        return _save(self.store, self.it, "publishing", {**self.pub, "approve": {**self.ap, "state": to, **ap}})

    def _seen(self, res: dict) -> tuple[dict, str]:
        self.ap = {**self.ap, "decision": res.get("decision"), "reasons": res.get("reasons") or [], "card": res.get("card")}
        return self.ap, "；".join(str(r) for r in res.get("reasons") or [])

    def not_run(self, status: str, msg: str) -> dict:
        # not tapped (phone busy doesn't count; capability disabled / bad args also means not tapped): leave todo, _await taps next round
        return self._set("todo", n=self.n + (0 if is_busy_msg(msg) else 1), last_error=msg[:200])

    def unknown(self, status: str, msg: str) -> dict:
        return _ask_allow(self.store, self.it, {**self.pub, "approve": {**self.ap, "state": "unknown", "last_error": msg[:200]}},
                          f"Gideon 点了审批单但没读回结果({status}),⛔ 不会再点;请看一眼审批单还在不在",
                          other=self.ap.get("own") is False)

    def allow(self, res: dict) -> dict:
        self._seen(res)
        return self._set("allowed")

    def vanished(self, res: dict) -> dict:      # no sheet on screen any more (the owner may have tapped it): wait for the link, don't auto-tap a new one
        self._seen(res)
        return self._set("none")

    def deny(self, res: dict) -> dict:
        ap, why = self._seen(res)
        return _repair(self.store, self.it, {**self.pub, "approve": {**ap, "state": "denied"}},
                       "Muse 的发布审批单与你定稿的预览对不上,Gideon 点了拒绝(没发出去)", quote=f":{why}",
                       resume="ready", what="发布审批单和定稿对不上")

    def skip(self, res: dict) -> dict:
        ap, why = self._seen(res)
        return _ask_allow(self.store, self.it, {**self.pub, "approve": {**ap, "state": "asked"}}, why or "认不出审批单",
                          other=ap.get("own") is False)


def _await(store: Store, it: dict, pub: dict, deps: Deps) -> dict:
    prev = str(pub.get("last_reply") or "")
    if review_state(prev) == "review":       # an earlier reply already said "submitted for review" (the chat later scrolled away so peek can't find that message)
        return _on_reply(store, it, pub, prev, False, deps)   # -> in_review, without peek or touching the phone
    now = deps.now()
    sent = datetime.fromisoformat(pub["sent_at"])
    polls, last = int(pub.get("polls", 0)), pub.get("last_poll")
    if polls >= FAST_POLLS and last and now - datetime.fromisoformat(last) < POLL_GAP:
        return it
    if now - sent > WAIT_MAX:
        return _unknown(store, it, pub, f"叫 Muse 发布后 {int(WAIT_MAX.total_seconds() // 3600)} 小时没读到广告链接")
    why = deps.busy(now)                     # check the timeout first (even if the phone stays busy, the owner is told on time), then probe the phone
    if why:
        print(f"{it['id']} phone unavailable, didn't check Muse this round: {why}")
        return it
    ap = pub.get("approve") or {}
    if ap.get("state") == "sent":            # last round tapped the sheet without recording a result (crash): never re-tap
        return _ask_allow(store, it, {**pub, "approve": {**ap, "state": "unknown"}},
                          "上一轮点审批单之后没记下结果(进程中断),⛔ 不会再点", other=ap.get("own") is False)
    if ap.get("state") == "todo":            # not tapped last round (phone busy / executor failed): tap again directly (muse.approve reads the screen itself)
        return _approval(store, it, {**pub, "polls": polls + 1, "last_poll": now.isoformat()}, deps)
    try:
        got = deps.peek(pub["sent_text"], f"idle-pk-{pub['key']}-{polls}")
    except BeforeEffectError as e:          # phone not driven (check-in window / held): check next round, not counted
        print(f"{it['id']} couldn't check Muse this round: {e}")
        return it
    pub = {**pub, "polls": polls + 1, "last_poll": now.isoformat()}
    if got.get("found") and got.get("status") != "streaming":
        return _on_reply(store, it, pub, str(got.get("reply", "")), got.get("status") == "approval", deps,
                         complete=got.get("status") == "done" and not got.get("truncated"))
    if got.get("status") == "approval":      # the sheet covers the chat and our message isn't found: the paragraph doesn't belong to it, only handle the approval
        return _on_reply(store, it, pub, "", True, deps, own=False)
    return _save(store, it, "publishing", pub)


def _rejected(store: Store, it: dict, pub: dict, reply: str) -> dict:
    """FB review failed (not listed): park for repair; the fix item isn't auto-dispatched (someone must decide before resending as is), Elsa gives the plain reason."""
    why = fields(reply).get("REASON", "") or reply
    return _repair(store, it, {**pub, "last_reply": reply[:2000]}, "Facebook 审核没通过", quote=f",Muse 说:{why[:200]}",
                   resume="ready", what="Facebook 审核没通过", auto=False, own=True)


def _in_review(store: Store, it: dict, pub: dict, deps: Deps) -> dict:
    """Submitted to FB review: every REVIEW_GAP ask Muse for status, read-only (muse.chat, rq idle-st-<key>-<n>, record before asking); link read →
    check_listing → listed card; clearly rejected → park for repair; anything else (still in review / reply unfinished / unrecognized / CANNOT check / ask failed)
    keeps waiting, REVIEW_MAX → unknown. ⛔ Never park for repair (a late approval plus resume would list twice), ⛔ never resend the publish instruction.
    The last question went out but no complete reply was read (unfinished / awaiting approval) → record status_text, peek that message first next round (no gap wait, no new question)."""
    now = deps.now()
    pend = str(pub.get("status_text") or "")
    last = pub.get("last_status_at") or pub["review_at"]   # just submitted: wait one gap before asking (review takes time)
    if not pend and now - datetime.fromisoformat(last) < REVIEW_GAP:
        return it
    if now - datetime.fromisoformat(pub["review_at"]) > REVIEW_MAX:
        return _unknown(store, it, pub, f"提交 Facebook 审核后 {int(REVIEW_MAX.total_seconds() // 3600)} 小时还没读到广告链接")
    why = deps.busy(now)                     # check the timeout first (owner told on time even if the phone stays busy), then probe the phone
    if why:
        print(f"{it['id']} phone unavailable, didn't ask Muse for review status this round: {why}")
        return it
    if other := _other_publishing(store, it["id"]):   # another item awaits its publish reply: interjecting would stop its peek from reading a late reply
        print(f"{it['id']} waiting for {other} to read its publish reply; no review-status question this round")
        return it
    if pend:
        after, read = _status_peek(store, it, pub, deps, pend)
        apub = _pub(after)
        if read or after is it or apub.get("stage") != "in_review" or apub.get("status_text") \
                or now - datetime.fromisoformat(last) < REVIEW_GAP:
            return after                     # read it / still waiting for it / couldn't look / gap not reached: done for this round
        it, pub = after, apub                # that message is gone and the gap has passed: ask anew this round
    n = int(pub.get("status_asks", 0))
    rid = f"idle-st-{pub['key']}-{n}"
    pub = {**pub, "status_asks": n + 1, "last_status_at": now.isoformat()}
    it = _save(store, it, "publishing", pub)   # record before asking: after an interrupt the next round uses a new id and doesn't replay the old receipt
    text = status_prompt(it["id"], pub["final"])
    status, res, msg = deps.chat(text, rid)
    if status == "succeeded" and res.get("reply_status") == "approval" and not pub.get("status_approval_told"):
        pub = {**pub, "status_approval_told": True, "status_text": text, "status_peek_k": 0}   # asked only for status but got an approval sheet: Gideon ⛔ never taps, tell the owner once
        return _save(store, it, "publishing", pub, notice={"key": f"idle-pub:{it['id']}:st-approval:{rid}",
                                                           "card": status_approval_card(it, pub, str(res.get("reply", "")))})
    reply = str(res.get("reply", "")) if status == "succeeded" and res.get("reply_status") == "done" else ""
    if not reply:                            # ask failed / unfinished / our message not found: it's only a status question, no side effects
        print(f"{it['id']} no Muse review status read this round ({status}/{res.get('reply_status')}): {msg[:120]}")
        if status == "succeeded":            # the question went out (reply incomplete / awaiting approval): peek it next round, ⛔ not only ask again
            return _save(store, it, "publishing", {**pub, "status_text": text, "status_peek_k": 0})
        return it
    return _status_reply(store, it, pub, reply)


def _status_peek(store: Store, it: dict, pub: dict, deps: Deps, text: str) -> tuple[dict, bool]:
    """The last status question had no complete reply: read-only look at what came after it (no typing) → (item, whether a reply was read). Read → handle it (⛔ no new ask this round);
    still replying / awaiting approval → look again next round; not found / looked enough → clear it, ask anew after the gap."""
    n = int(pub.get("status_peek_k", 0))      # times this message has been looked at
    try:
        got = deps.peek(text, f"idle-sp-{pub['key']}-{int(pub.get('status_asks', 0))}-{n}")
    except BeforeEffectError as e:          # phone didn't move: look next round, not counted
        print(f"{it['id']} couldn't look at Muse's review status reply this round: {e}")
        return it, False
    pub = {**pub, "status_peek_k": n + 1}
    if got.get("found") and got.get("status") == "done" and str(got.get("reply", "")).strip():
        return _status_reply(store, it, {**pub, "status_text": None}, str(got["reply"])), True
    if got.get("found") and got.get("status") in ("streaming", "approval") and n + 1 < MAX_TRIES:
        return _save(store, it, "publishing", pub), False     # still replying / awaiting approval: look next round (at most MAX_TRIES times)
    return _save(store, it, "publishing", {**pub, "status_text": None}), False   # message not found / looked enough: ask anew after the gap


def _status_reply(store: Store, it: dict, pub: dict, reply: str) -> dict:
    """Complete status reply → listed / park for repair (rejected) / keep waiting."""
    pub = {**pub, "last_status_reply": reply[:2000]}
    state = review_state(reply)
    # Only links in the LINK field count, and STATUS must say live (or no STATUS and no mention of review / cannot): preview links during review or listings mentioned in CANNOT don't count
    # With STATUS it must be live (unrecognized values like DRAFT / UNKNOWN don't count); only without STATUS is the whole sentence checked for review / cannot
    linked = state == "live" or ("STATUS" not in fields(reply) and not state and not said_cannot(reply))
    listing, bad = check_listing(reply, pub["final"], pub.get("photos"), link_field=True) if linked else (None, [])
    if listing:
        pub = {**pub, "stage": "done", "listing": listing, "mismatch": bad, "last_reply": reply[:2000]}
        return _save(store, it, "listed", pub, notice={"key": f"idle-pub:{it['id']}:listed:{pub['rid']}",
                                                       "card": listed_card(it, pub)})
    if state == "rejected":
        return _rejected(store, it, pub, reply)
    return _save(store, it, "publishing", pub)


# ---------------- one round of advancing = one graph (design: docs/design/idle-publish-graph.md) ----------------
# One publish (key = item id + rev at approval) = one PG checkpoint thread `idle-publish:<key>`; the DB (draft.publish) stays the only source of truth:
# every node re-reads the DB on entry and acts on its sub-step; the checkpoint only records position. Each round (one scheduled wake) stops at park (interrupt)
# where it must wait for the next round; waiting for the owner's decision / check or a fix item stops at alex (interrupt; buttons and _settle only change the DB);
# the next round resumes into flush, which re-reads the DB. Published (listed and card sent) / superseded by a new approval / item left the publish flow → thread ends (cleanable).

FLOW = "idle-publish"
LAPS = 6                 # max DB reads per round while pushing forward (the old step loop cap): stops two steps bouncing so a round never ends
STAGE_WAY = {"photos": "photos", "review": "review", "ready": "ready", "photos_sent": "stale", "sent": "crashed",
             "await_link": "await_link", "in_review": "in_review", "heal": "heal"}


class _LazyFG:
    """langgraph is imported only when a publish actually advances (publish is imported by buyers / keepalive / sell / musechat; ⛔ don't slow them down)."""

    def __getattr__(self, name):
        from ..adapters import flowgraph
        return getattr(flowgraph, name)


FG: Any = _LazyFG()


class RoundState(TypedDict, total=False):
    """Flow fields only (they go into the PG checkpoint; ⛔ no copy / cards / replies: those are in the DB); flush writes facts after reading the DB, routes look only at these."""
    iid: str
    key: str             # this publish's key (= thread business id)
    laps: int            # DB reads this round
    present: bool        # item still in the publish flow (TICK)
    key_ok: bool         # this publish in the DB still has this thread's key (superseded by a new approval → False)
    status: str
    stage: str
    rev: int             # rev at read: recorded in the interrupt when stopping at alex; DB unchanged (same rev) → not woken next round (no checkpoint growth)
    notice: bool         # owner card not yet sent
    problem: str         # why the final draft can't go to Muse at photos / review
    busy: str            # why the phone can't be used for a phone sub-step
    queued: str          # at ready, id of another item being published (one at a time)
    photos_round: str    # round id that just sent photos: publish only accepts the same round (crash re-entry = photos no longer "just sent", back to ready and resend)
    acted: bool          # the stage node really acted this time (not = the DB is no longer at this step, back to flush)


def _pub(it: dict | None) -> dict:
    return ((it or {}).get("draft") or {}).get("publish") or {}


def _key_of(it: dict) -> str:
    """Which thread should own this item now: approved = a new approval (key uses the current rev, = the key start records); else draft.publish.key."""
    return f"{it['id']}-{it['rev']}" if it["status"] == "approved" else str(_pub(it).get("key") or "")


class Round:
    """Nodes of one wake (closing over store / deps / round id); each re-reads the DB first and does nothing if the DB has moved off this step."""

    def __init__(self, store: Store, deps: Deps, iid: str, key: str, rnd: str):
        self.store, self.deps, self.iid, self.key, self.rnd = store, deps, iid, key, rnd

    def _at(self, stage: str) -> tuple[dict | None, dict]:
        """→ (item, publish) only if the DB is still at this thread's step; else (None, {})."""
        it = self.store.get(self.iid)
        pub = _pub(it)
        if not it or _key_of(it) != self.key or (pub.get("stage") if it["status"] != "approved" else "approved") != stage:
            return None, {}
        return it, pub

    def _seen(self, it: dict | None) -> dict:
        pub = _pub(it)                       # parked but fix item not yet filed = the owner is still owed that line, next round
        owed = pub.get("stage") == "repair" and not (pub.get("repair") or {}).get("gid")
        return {"status": (it or {}).get("status", ""), "stage": pub.get("stage", ""), "notice": bool(pub.get("notice")) or owed,
                "rev": int((it or {}).get("rev") or 0),
                "present": bool(it and it["status"] in TICK), "key_ok": bool(it) and _key_of(it) == self.key}

    # ---- nodes ----
    def flush(self, s: RoundState) -> dict:
        """Read the DB + send pending cards (cleared only once sent), compute the facts routing needs."""
        laps = int(s.get("laps") or 0) + 1
        it = self.store.get(self.iid)
        if not it or it["status"] not in TICK or _key_of(it) != self.key:
            return {"laps": laps, **self._seen(it), "key_ok": False}
        it = _flush(self.store, it, self.deps)
        seen = self._seen(it)
        stage, problem, busy, queued = seen["stage"], "", "", ""
        if it["status"] != "approved" and not seen["notice"]:
            if stage in ("photos", "review"):
                problem = copy_problem(_pub(it).get("orig") or {}, draft=it["draft"])
            if stage in PHONE_STAGES and not problem:
                busy = self.deps.busy(self.deps.now())
                if busy:
                    print(f"{self.iid} phone unavailable, not advancing this round: {busy}")
            if stage == "ready" and not busy and (queued := _other_publishing(self.store, self.iid)):
                print(f"{self.iid} waiting for {queued} to finish (Muse publishes one at a time), not sending photos this round")
        return {"laps": laps, **seen, "problem": problem, "busy": busy, "queued": queued}

    def start(self, s: RoundState) -> dict:
        it, _ = self._at("approved")
        if it:                               # newly approved (incl. re-approved after edits): start over, the old publish record is void
            start(self.store, it)
        return {"acted": bool(it)}

    def rescue(self, s: RoundState) -> dict:
        it, pub = self._at(s.get("stage", ""))
        if it and (bad := copy_problem(pub.get("orig") or {}, draft=it["draft"])):
            _bad_copy(self.store, it, pub, bad, resume=s.get("stage", ""))
        return {"acted": bool(it)}

    def _stage_node(self, stage: str, fn: Callable) -> dict:
        it, pub = self._at(stage)
        if not it:
            return {"acted": False}
        after = fn(self.store, it, pub, self.deps)
        return {"acted": True, "stage": _pub(after).get("stage", ""), "status": after.get("status", "")}

    def photos(self, s: RoundState) -> dict:
        return self._stage_node("photos", _photos)

    def review(self, s: RoundState) -> dict:
        return self._stage_node("review", _review)

    def ready(self, s: RoundState) -> dict:
        """Send photos first (its own step): photos_sent only after reading back N; publishing is requested right after in the same round (nothing else gets in between)."""
        out = self._stage_node("ready", _send_photos)
        return {**out, "photos_round": self.rnd if out.get("stage") == "photos_sent" else ""}

    def publish(self, s: RoundState) -> dict:
        """Ask Muse to publish: only for photos just sent this round; crash re-entry (different round) / DB already sent → do nothing, back to flush (sent = outcome unknown)."""
        if s.get("photos_round") != self.rnd:
            return {"acted": False}
        return self._stage_node("photos_sent", _publish)

    def heal(self, s: RoundState) -> dict:
        return self._stage_node("heal", _heal)

    def stale(self, s: RoundState) -> dict:
        it, pub = self._at("photos_sent")    # photos sent last round but publishing not requested: they may not be "just sent", back to ready and resend
        if it:
            _stale_photos(self.store, it, pub)
        return {"acted": bool(it)}

    def crashed(self, s: RoundState) -> dict:
        it, pub = self._at("sent")           # asked Muse last round but recorded no result (crash): ⛔ no resend
        if it:
            _unknown(self.store, it, pub, "叫 Muse 发布之后没记下结果(进程中断)")
        return {"acted": bool(it)}

    def await_link(self, s: RoundState) -> dict:
        return self._stage_node("await_link", _await)

    def in_review(self, s: RoundState) -> dict:
        return self._stage_node("in_review", _in_review)

    def tell(self, s: RoundState) -> dict:
        """Acted this round: send the card just written (if it fails, next round); item gone / superseded → don't send, routing ends the thread."""
        it = self.store.get(self.iid)
        if it and it["status"] in TICK and _key_of(it) == self.key:
            it = _flush(self.store, it, self.deps)
        return self._seen(it)

    def park(self, s: RoundState) -> dict:
        """Done for this round: stop at the checkpoint, the next round (scheduled job) resumes into flush."""
        FG.interrupt({"iid": self.iid, "key": self.key, "wait": "round", "stage": s.get("stage", "")})
        return {"laps": 0, "photos_round": ""}

    def alex(self, s: RoundState) -> dict:
        """Wait for the owner: approve edits (await_alex) / check (unknown); fix item (repair) and unrecognized sub-steps also stop here until the DB changes. Cards are the existing ones
        (buttons only change the DB); the interrupt records the current rev, and only a DB change (tap / withdraw / re-approval) resumes into flush next round."""
        FG.interrupt({"iid": self.iid, "key": self.key, "wait": "alex", "stage": s.get("stage", ""), "rev": s.get("rev", 0)})
        return {"laps": 0, "photos_round": ""}

    # ---- routing (looks only at facts in the state) ----
    @staticmethod
    def pick(s: RoundState) -> str:
        if not s.get("present") or not s.get("key_ok"):
            return "gone"
        if int(s.get("laps") or 0) > LAPS:
            return "spent"
        if s.get("status") == "approved":
            return "start"
        if s.get("notice"):                  # owner card not sent yet: ⛔ don't push on (the next one would overwrite it), resend next round
            return "hold"
        stage = s.get("stage", "")
        if s.get("status") == "listed" or stage == "done":
            return "finished"
        if stage in WAITING[:3]:
            return "alex"
        if stage not in STAGE_WAY:           # unrecognized sub-step: wait for the DB to change (⛔ waking every round just writes checkpoints)
            return "odd"
        if s.get("problem"):
            return "rescue"
        if s.get("busy"):
            return "busy"
        if stage == "ready" and s.get("queued"):
            return "queued"
        return STAGE_WAY[stage]

    @staticmethod
    def _moved(s: RoundState, stage: str) -> str:
        """After photos / review: sub-step unchanged (failure counted / phone held / DB moved) → stop this round, ⛔ don't burn all retries in one round."""
        if not s.get("acted"):               # DB no longer at this step (crash resume / superseded): back to flush to re-judge
            return "moved"
        if s.get("status") not in TICK:      # consignment review had remarks → back to chat (chatting): flush ends the thread
            return "moved"
        return "stuck" if s.get("stage") == stage else "moved"

    @staticmethod
    def after_photos(s: RoundState) -> str:
        return Round._moved(s, "photos")

    @staticmethod
    def after_review(s: RoundState) -> str:
        return Round._moved(s, "review")

    @staticmethod
    def after_ready(s: RoundState) -> str:
        if not s.get("acted"):               # DB no longer at ready: back to flush to re-judge
            return "skipped"
        return "photos_sent" if s.get("stage") == "photos_sent" else "not_sent"

    @staticmethod
    def after_heal(s: RoundState) -> str:
        if not s.get("acted"):
            return "skipped"
        return "resend" if s.get("stage") == "ready" else "gave_up"

    @staticmethod
    def after_publish(s: RoundState) -> str:
        return "asked" if s.get("acted") else "skipped"

    @staticmethod
    def after_tell(s: RoundState) -> str:
        if not s.get("present") or not s.get("key_ok"):   # item left the publish flow / superseded: thread ends
            return "gone"
        if s.get("stage") == "heal" and not s.get("notice"):   # just read CANNOT: judge this round, ⛔ don't waste a scheduling period
            return "cannot"
        return "finished" if s.get("status") == "listed" and not s.get("notice") else "wait"

    def build(self, checkpointer: Any) -> Any:
        nodes = {n: getattr(self, n) for n in ("flush", "start", "rescue", "photos", "review", "ready", "publish", "stale",
                                                "crashed", "await_link", "in_review", "heal", "tell", "park", "alex")}
        return FG.build(RoundState, nodes, entry="flush", name=FLOW, checkpointer=checkpointer,
                        edges=[("start", "flush"), ("rescue", "flush"), ("stale", "flush"), ("crashed", "flush"),
                               ("await_link", "tell"), ("in_review", "tell"), ("park", "flush"), ("alex", "flush")],
                        branches={
                            "flush": (self.pick, {"gone": FG.END, "spent": "park", "start": "start", "hold": "park",
                                                  "finished": FG.END, "alex": "alex", "rescue": "rescue",
                                                  "busy": "park", "queued": "park", "odd": "alex", "photos": "photos",
                                                  "review": "review", "ready": "ready", "stale": "stale",
                                                  "crashed": "crashed", "await_link": "await_link",
                                                  "in_review": "in_review", "heal": "heal"}),
                            "photos": (self.after_photos, {"moved": "flush", "stuck": "park"}),
                            "review": (self.after_review, {"moved": "flush", "stuck": "park"}),
                            "ready": (self.after_ready, {"photos_sent": "publish", "not_sent": "tell", "skipped": "flush"}),
                            "publish": (self.after_publish, {"asked": "tell", "skipped": "flush"}),
                            "heal": (self.after_heal, {"resend": "flush", "gave_up": "tell", "skipped": "flush"}),
                            "tell": (self.after_tell, {"finished": FG.END, "gone": FG.END, "wait": "park",
                                                  "cannot": "flush"}),
                        })


def graph(checkpointer: Any = None, store: Store | None = None, deps: Deps | None = None) -> Any:
    """The compiled graph (for doc reconciliation / tests; real runs go through step)."""
    return Round(cast(Store, store), cast(Deps, deps), "idle-x", "idle-x-0", "r").build(checkpointer)


def _wake(store: Store, deps: Deps, cp: Any, iid: str, key: str, *, only_open: bool = False) -> Any:
    """Wake one thread: parked at park / alex → resume (value = round id); new thread / stopped midway → run_thread starts / continues it.
    only_open = only wrap up existing threads: none → None (⛔ no new thread just to wrap up); finished ones go to run_thread and come back as is (ran=False), fixing the registry."""
    rnd = secrets.token_hex(6)
    app = Round(store, deps, iid, key, rnd).build(cp)
    snap = app.get_state(FG.thread_config(FLOW, key))
    if snap.created_at is not None and snap.interrupts:
        held = snap.interrupts[0].value or {}
        if held.get("wait") == "alex" and (now := store.get(iid)) and now.get("rev") == held.get("rev"):
            return None                      # waiting for the owner and DB unchanged: ⛔ don't wake (each round writes checkpoints and a never-ending thread grows)
        return FG.run_thread(app, FLOW, key, resume=rnd)
    if only_open and snap.created_at is None:
        return None                          # no such thread: ⛔ none created just to wrap up (finished ones still go to run_thread, fixing any not recorded as done)
    return FG.run_thread(app, FLOW, key, {"iid": iid, "key": key, "laps": 0})


def step(store: Store, iid: str, deps: Deps, *, cp: Any = None) -> str:
    """Advance one item (until it must wait for a person / the next round) → current sub-step. Conflict (a button tapped at the same time) → skip this round (the thread stays at that node,
    re-enters it next round and re-reads the DB). cp = an open checkpointer (tick shares one per round); None → open deps.checkpoints(FLOW)."""
    it = store.get(iid)
    if not it or it["status"] not in TICK:
        return "skip"
    old, key = str(_pub(it).get("key") or ""), _key_of(it)
    try:
        it = _settle(store, it, deps)
        with (contextlib.nullcontext(cp) if cp is not None else deps.checkpoints(FLOW)) as saver:
            if old and old != key:           # a new approval superseded the old publish: if the old thread is parked, wake it so it ends (⛔ don't pile up interrupted)
                _wake(store, deps, saver, iid, old, only_open=True)
            run = _wake(store, deps, saver, iid, key, only_open=it["status"] == "listed") if key else None
            if run is None or not run.ran:   # no thread / long finished (e.g. a new card after listed): only send the card
                _flush(store, store.get(iid) or it, deps)
            _mark_closed(store, iid)
    except Conflict as e:
        print(f"{iid} state changed concurrently; skipping this round: {e}")
        return "conflict"
    it = store.get(iid) or it
    return _pub(it).get("stage") or it["status"]


def _mark_closed(store: Store, iid: str) -> None:
    """Items marked listed by the owner's "already on Marketplace" tap: thread woken to wrap up → mark closed so later rounds don't query checkpoints for it."""
    it = store.get(iid)
    pub = _pub(it)
    if it and it["status"] == "listed" and (pub.get("listing") or {}).get("manual") and not pub.get("closed") \
            and not pub.get("notice"):
        _save(store, it, "listed", {**pub, "closed": True})


def _needs_step(it: dict) -> bool:
    """listed ones are pushed only with a pending card, or when the thread still sits at alex after the owner's "already on Marketplace" tap (wake once to end it)."""
    if it["status"] != "listed":
        return True
    pub = _pub(it)
    return bool(pub.get("notice") or pub.get("retire")) or (bool((pub.get("listing") or {}).get("manual")) and not pub.get("closed"))


def tick(store: Store, deps: Deps) -> dict:
    """Advance approved / reviewing / publishing (+ listed needing wrap-up) one round each. No checkpoint connection if nothing to advance."""
    out: dict = {}
    need = any(_needs_step(it) for st in TICK for it in store.list(st))
    with contextlib.ExitStack() as stack:
        try:
            cp = stack.enter_context(deps.checkpoints(FLOW))    # one checkpoint connection pool per round
        except Exception as e:  # broad catch on purpose — checkpoint DB unreachable: no publishing this round (⛔ no fallback to running without checkpoints), buyers / keepalive still run
            if not need:                     # nothing to advance: only the parked-thread sweep is skipped, not an error
                return out
            print(f"⛔ publish checkpoint DB unreachable, not advancing this round: {type(e).__name__}: {str(e)[:160]}")
            for st in TICK:                  # pending cards (listed / manual / unknown) still go out: only advancing stops, ⛔ the owner must get them
                for it in store.list(st):
                    if _pub(it).get("notice"):
                        try:
                            _flush(store, it, deps)
                        except Exception as fe:  # broad catch on purpose — one unsendable card doesn't hold up others
                            print(f"⛔ {it['id']} card not sent: {type(fe).__name__}")
            return {"checkpoint": f"error:{type(e).__name__}"}
        for st in TICK:
            for it in store.list(st):        # re-list per status: an approved one saved as reviewing shows up again in a later list
                if it["id"] in out or not _needs_step(it):   # ⛔ don't push again what was pushed this round (two retries in one round)
                    continue
                try:
                    out[it["id"]] = step(store, it["id"], deps, cp=cp)
                except Exception as e:  # broad catch on purpose — one failure doesn't drag others, cause stays visible (UnknownWrite lands here too: read the DB first, ⛔ no rerun)
                    out[it["id"]] = f"error:{type(e).__name__}"
                    print(f"⛔ {it['id']} publish step failed: {type(e).__name__}: {e}")
        _sweep(store, deps, cp, set(out))
    return out


def _sweep(store: Store, deps: Deps, cp: Any, stepped: set) -> None:
    """Wake once every still-open thread not pushed this round (only_open): items that left the publish flow (withdrawn / sold / back to chat / deleted), were superseded by a new approval,
    or are listed but never reached END (crashed after sending the card) end themselves after flush reads the DB (⛔ never stuck interrupted and uncleanable);
    _wake doesn't wake ones waiting for the owner with an unchanged DB. Ones pushed this round and still owned are left alone."""
    try:
        open_ids = cp.open_threads(FLOW)
    except Exception as e:  # broad catch on purpose — a failed sweep only skips wrap-up this round, ⛔ doesn't affect results
        print(f"⛔ publish thread sweep failed this round: {type(e).__name__}: {str(e)[:120]}")
        return
    for tid in open_ids:
        key = tid.split(":", 1)[1]
        iid = key.rsplit("-", 1)[0]
        try:
            it = store.get(iid)
            if iid in stepped and it and it["status"] in TICK and _key_of(it) == key:
                continue
            _wake(store, deps, cp, iid, key, only_open=True)
        except Exception as e:  # broad catch on purpose — one failed wrap-up doesn't drag others
            print(f"⛔ {tid} wrap-up error: {type(e).__name__}: {str(e)[:120]}")


# ---------------- owner taps card buttons ----------------

PUB_ACTS = ("pub_adopt", "pub_keep", "pub_found")
RETIRED_ACTS = ("pub_manual", "pub_listed")   # manual-publish buttons on old cards: ⛔ no longer accepted


def _old_unknown_card(store: Store, iid: str) -> bool:
    """Result-unknown cards delivered before rollout also call their button pub_listed: accept it only when the item is unknown and never had a manual-publish card."""
    try:
        pub = _pub(store.get(iid))
    except Exception:  # broad catch on purpose — unreadable = treat as a void card
        return False
    return pub.get("stage") == "unknown" and not R.retired_cards(pub)


def handle_action(store: Store, value: dict, *, is_owner: bool) -> tuple[dict, dict | None]:
    """-> (toast, replacement card or None). Owner only; the card's pk must equal the current publish key and the sub-step must match (stale / repeat taps write nothing)."""
    iid, act, pk = str(value.get("idle", "")), str(value.get("act", "")), str(value.get("pk", ""))
    if not is_owner:
        return {"toast": {"type": "error", "content": "无权限:只有 Alex 能定广告怎么发"}}, None
    stale = {"toast": {"type": "info", "content": "这张卡片已处理过或已失效,不会重复操作"}}, None
    if act == "pub_listed" and value.get("pk") and _old_unknown_card(store, str(value.get("idle", ""))):
        act = "pub_found"
    if act in RETIRED_ACTS:
        return {"toast": {"type": "info", "content": "这张卡已作废:不再走手动发布,什么都没记"}}, None
    try:
        it = store.get(iid)
    except Exception as e:
        return {"toast": {"type": "error", "content": f"没读到:{type(e).__name__}"}}, None
    pub = ((it or {}).get("draft") or {}).get("publish") or {}
    if not it or pub.get("key") != pk:
        return stale
    stage = pub.get("stage")
    if act in ("pub_adopt", "pub_keep"):
        if it["status"] != "reviewing" or stage != "await_alex":
            return stale
        prop = (pub.get("review") or {}).get("proposal") or {}
        if act == "pub_adopt" and (not prop or (pub.get("review") or {}).get("problems")):
            return {"toast": {"type": "error", "content": "这份改稿不能直接采用"}}, None
        final = {**pub["orig"], **(prop if act == "pub_adopt" else {})}
        new = {**pub, "stage": "ready", "tries": 0, "final": final, "decided": act}
        done_card = card("已定稿,下一轮交 Muse 发布", "green",
                         [md(_show(final)), md(f"{'用 Muse 改稿' if act == 'pub_adopt' else '用原稿'}({iid})")])
        to = "reviewing"
    elif act == "pub_found":
        if stage != "unknown" or it["status"] not in ("reviewing", "publishing"):
            return stale
        new = {**pub, "stage": "done", "listing": {"manual": True}, "notice": None}
        done_card = card("✅ 已记为上架", "green", [md(f"{it['name']}({iid}):你确认已在 Marketplace 上")])
        to = "listed"
    else:
        return {"toast": {"type": "error", "content": "未知操作"}}, None
    try:
        store.transition(iid, to, expect=it["status"], expect_rev=it["rev"], draft={**it["draft"], "publish": new})
    except Conflict:
        return stale
    except Exception as e:
        return {"toast": {"type": "error", "content": f"没记成功:{type(e).__name__}"}}, None
    return {"toast": {"type": "success", "content": "已记录"}}, done_card


# ---------------- real-device dependencies ----------------

def push_photos(it: dict, ctx, *, fetch=None) -> dict:
    """NAS idle-folder images -> phone album "Gideon-<id>" (re-push overwrites same names; rerunnable); reads back that every file is in the folder.
    Phone gates as for muse.chat: check-in windows / device.lock leave the phone alone (BeforeEffectError)."""
    from ..connectors import musechat as MC
    from . import media as M
    names = list((it.get("draft") or {}).get("images") or [])
    chat_photos = list(((it.get("draft") or {}).get("chat") or {}).get("photos") or [])
    if SELL.is_chat(it):                     # selling chat: photos are local on the server (originals received by Elsa), never via the NAS
        if not chat_photos:
            raise NoPhotos("代卖对话里没有照片")
        missing = [p for p in chat_photos if not Path(p).is_file()]
        if missing:
            raise NoPhotos(f"本地照片不见了:{', '.join(Path(p).name for p in missing)}")
        def fetch(_folder, _names, _dest, limit=10):
            return chat_photos[:limit]
    elif not it.get("folder"):
        raise NoPhotos("登记时没给图片目录")
    if not names and not SELL.is_chat(it):
        try:
            names = M.list_media(it["folder"])["images"]
        except M.MediaError as e:
            raise BeforeEffectError(f"列不出图片目录:{e}") from None
    if not names and not SELL.is_chat(it):
        raise NoPhotos(f"{it['folder']} 里没有图")
    busy = MC.checkin_busy(ctx.now())
    if busy:
        raise PhoneBusy(f"{busy}前后不动手机")
    album = f"Gideon-{it['id']}"
    with tempfile.TemporaryDirectory(prefix="idle-pub-") as td, MC.DeviceLock():
        local = (fetch or M.fetch_images)(it["folder"], names, Path(td), limit=10)
        if not local:
            raise NoPhotos("图一张都没拉下来(超 8MB 或读不到)")
        a = MC.AdbPhone(ctx).a
        if not a.ok():
            tgt = a.wifi_target()
            if tgt:
                a._run("connect", tgt)
            if not a.ok():
                raise BeforeEffectError("手机不在线(adb 没有唯一在线设备)")
        d = f"{PHONE_DIR}/{album}"
        # First clear leftovers from last time (on retry the count / extensions may differ and old images would be sent to Muse as this time's), then create
        a.shell(f"content delete --uri content://media/external/images/media --where \"_data LIKE '%/{album}/%'\"")
        a.shell(f"rm -rf {d}; mkdir -p {d}")
        files = []
        for i, p in enumerate(local):
            name = f"{i + 1:02d}{Path(p).suffix.lower()}"
            rc, out = a._run("push", p, f"{d}/{name}")
            if rc != 0:
                raise BeforeEffectError(f"adb push 失败:{out[-120:]}")
            a.shell(f"am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d file://{d}/{name}")
            files.append(name)
        there = set(a.shell(f"ls -1 {d}").split())
        if set(files) != there:
            raise BeforeEffectError(f"推完读回手机目录少了:{sorted(set(files) - there)}")
    return {"album": album, "files": files}
