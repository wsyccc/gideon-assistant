# -*- coding: utf-8 -*-
"""Marketplace publishing (design: docs/design/idle-publish.md): owner approves the draft -> push photos to the phone album ->
Muse reviews -> (Muse changes something / unclear -> owner decides on a card) -> Muse publishes -> read back link, title, price and compare with the final draft.

Division of labor: Muse acts (in the Meta AI app on the phone, addressed via `muse.chat`, replies read via `musechat.peek`); Gideon guards:
- Price / description changes (any field) always need an owner tap; Muse's edits are never adopted automatically; the floor price never goes into Muse's prompt.
- The publish instruction is sent once: stage=sent is written to the DB before asking Muse; unknown outcome / no link after the full wait -> unknown, the owner is told to check,
  and it is never resent (no duplicate listings). Only an explicit executor failed (not sent) retries with a new request_id.
- Muse can't do it (says CANNOT, no photos, copy can't be sent, review / publish repeatedly not sent) -> hand to the owner for manual publishing with the reason. Per the research
  (docs/design/muse.md: no personal FB publishing API; browser automation has risk-control / ToS risk) Gideon never publishes itself.
States: approved -> reviewing (sub-steps photos / review / await_alex / ready / manual) -> publishing (photos_sent / sent /
await_link / in_review / ready / unknown) -> listed. Muse replies "submitted to FB review" -> in_review: ask read-only every hour, listed only once a link is read. After ready, photos are first sent to Muse as chat attachments (Muse runs in the cloud and can't see the phone album); only after reading back N images
does it enter photos_sent and publishing is requested. Sub-steps and pending owner cards (notice, cleared only once sent) live in draft.publish; DB writes go through store.transition's rev gate.
Owner-facing cards, toasts and manual-publish reasons are Chinese by design; prompts to Muse are English (ASCII only)."""
from __future__ import annotations

import re
import tempfile
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from ..connectors.musechat import PhoneBusy, is_busy_msg
from ..core.executor import BeforeEffectError
from . import scrub as S
from . import sell as SELL
from .draft import card, md
from .store import Conflict, Store

MAX_TRIES = 4            # max explicit executor failures (not sent) before handing to the owner for manual publishing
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
WAITING = ("await_alex", "manual", "unknown", "done")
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
    """The item has no usable photos (Marketplace needs at least 1): hand to the owner for manual publishing."""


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


def publish_prompt(iid: str, c: dict, n: int) -> str:
    """Request publishing: photos reference the chat attachments sent with the previous message (never mention the phone album: Muse is in the cloud and can't see it, it replied CANNOT)."""
    return (f"Hi Muse, this is Gideon. Alex approved this listing (ref {iid}); please publish it on Facebook Marketplace "
            f"exactly as written, once only. Photos: use the {n} photo(s) I just sent in this chat for ref {iid}. Do not change "
            "the title, price or description and do not message any buyer. When it is "
            "published reply with: LINK: the listing url, " + ASK_ITEM_ID + "TITLE: the title as published, PRICE: the price as published, "
            "PHOTOS: the number of photos in the listing. "
            "If you cannot publish it, reply CANNOT: and the reason. LISTING: " + _listing(c))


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
        expected = publish_prompt(iid, copy, pub["photos"])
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
    acts += [_btn(it["id"], "pub_keep", "📄 用原稿发布", key), _btn(it["id"], "pub_manual", "✋ 我自己发", key)]
    els.append({"tag": "action", "actions": acts})
    return card(f"Muse 审稿:{it['name']}"[:60], "orange", els, subtitle=it["id"])


def manual_card(it: dict, pub: dict, reason: str, *, unknown: bool = False) -> dict:
    c = pub.get("final") or pub.get("orig") or copy_of(it.get("draft") or {})
    head = ("⚠️ 发布结果不明:请到 Marketplace 的 Your listings 核对有没有发上去,⛔ Gideon 不会重发。" if unknown
            else "这条交你手动发布。")
    els = [md(f"{head}\n原因:{reason}"), md("**要发的内容**\n" + _show(c) + f"\n类别 {c['category']}  成色 {c['condition']}")]
    if pub.get("album"):
        els.append(md(f"图:MI 6 相册「{pub['album']}」{pub.get('photos', 0)} 张"))
    els += [md(f"草稿编号 {it['id']}"), {"tag": "action", "actions": [
        _btn(it["id"], "pub_listed", "✅ 已在 Marketplace 上" if unknown else "✅ 我已发布", pub["key"], "primary")]}]
    return card(f"闲置广告{'结果不明' if unknown else '手动发布'}:{it['name']}"[:60], "red" if unknown else "orange", els,
                subtitle=it["id"])


def allow_card(it: dict, pub: dict, reason: str, *, dup: bool = False) -> dict:
    """Sent only when Gideon couldn't tap the publish approval sheet itself (unrecognized / tap failed / unknown): explains why and asks the owner to check on the phone.
    dup = this publish was already allowed / the sheet may have been tapped away, and Muse shows another "create" sheet: never tell the owner "allow if it matches" (could duplicate the listing)."""
    how = ("⚠️ 可能重复上架:这次发布之前的审批单已经被点过,再允许可能发出第二条。请先到 Marketplace 的 Your listings 看有没有"
           "这条;已经有了就在手机上点**拒绝**,确认没有再点允许。" if dup else
           "请在手机上核对审批单与下面的定稿一致再点允许(不一致点拒绝)。批准后 Gideon 会读回链接核对。")
    return card(f"{'⚠️ ' if dup else ''}Muse 的发布审批要你看一眼:{it['name']}"[:60], "red" if dup else "blue",
                [md(f"Muse 准备发布这条广告、在 MI 6 的 Meta AI App 里等批准,Gideon 这次没替你点:{reason}\n{how}"),
                 md(_show(pub["final"])), md(f"草稿编号 {it['id']}")], subtitle=it["id"])


def approve_expect(it: dict, pub: dict) -> dict:
    """muse.approve expectations = the final draft sent to Muse (ASCII text, same as _listing): title / price / description / photo count."""
    c = pub["final"]
    out = {"kind": "publish", "title": ascii_text(c["title"]) or str(c["title"]), "price": _money(c["price_cad"]),
           "description": ascii_text(c.get("description", "")) or "", "ref": it["id"],
           "category": ascii_text(c.get("category", "")) or "", "condition": ascii_text(c.get("condition", "")) or ""}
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


# ---------------- step by step (the scheduled job calls tick every round) ----------------

def _save(store: Store, it: dict, to: str, pub: dict, *, notice: dict | None = None) -> dict:
    if notice is not None:
        pub = {**pub, "notice": notice}
    return store.transition(it["id"], to, expect=it["status"], expect_rev=it["rev"],
                            draft={**(it.get("draft") or {}), "publish": pub})


def _manual(store: Store, it: dict, pub: dict, reason: str) -> dict:
    pub = {**pub, "stage": "manual", "reason": reason}
    return _save(store, it, it["status"] if it["status"] != "approved" else "reviewing", pub,
                 notice={"key": f"idle-pub:{it['id']}:manual:{pub['key']}", "card": manual_card(it, pub, reason)})


def _unknown(store: Store, it: dict, pub: dict, reason: str) -> dict:
    pub = {**pub, "stage": "unknown", "reason": reason}
    return _save(store, it, it["status"], pub, notice={"key": f"idle-pub:{it['id']}:unknown:{pub['key']}",
                                                       "card": manual_card(it, pub, reason, unknown=True)})


def _flush(store: Store, it: dict, deps: Deps) -> dict:
    """Pending owner card: cleared only once sent (message_id received); on failure kept for next round (same key; Feishu dedups by key)."""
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
    if bad:                                  # judge before persisting: items Muse can't take go approved -> reviewing/manual in one write
        return _manual(store, it, pub, f"草稿交不了 Muse:{bad}")
    return _save(store, it, "reviewing", pub)


def _failed_retry(store: Store, it: dict, pub: dict, stage: str, what: str, msg: str, *, counted: bool = True) -> dict:
    """Not sent: new request_id (seq+1) next round. counted=False (the failure was phone busy, grabbed after the pre-check) -> not counted."""
    tries = int(pub.get("tries", 0)) + (1 if counted else 0)
    pub = {**pub, "stage": stage, "tries": tries, "seq": int(pub.get("seq", 0)) + 1, "last_error": msg[:200]}
    if tries >= MAX_TRIES:
        return _manual(store, it, pub, f"{what}连续 {tries} 次没成:{msg[:120]}")
    return _save(store, it, it["status"], pub)


def _photos(store: Store, it: dict, pub: dict, deps: Deps) -> dict:
    try:
        got = deps.push_photos(it)
    except NoPhotos as e:
        return _manual(store, it, pub, f"没有可用的图(Marketplace 至少要 1 张):{e}")
    except PhoneBusy as e:                   # check-in window / phone held: phone untouched, not counted, retry next round
        print(f"{it['id']} photos not pushed this round: {e}")
        return it
    except BeforeEffectError as e:
        return _failed_retry(store, it, pub, "photos", "图推到手机", str(e))
    pub = {**pub, "stage": "review", "tries": 0, "album": got["album"], "photos": len(got["files"])}
    if SELL.is_chat(it) and ((it.get("draft") or {}).get("chat") or {}).get("muse_reviewed"):
        # Selling chat: Muse already reviewed once and the owner approved again after seeing its comments -> no second review (avoids endless review loops), publish directly
        pub = {**pub, "stage": "ready", "final": pub["orig"]}
    return _save(store, it, "reviewing", pub)


def _review(store: Store, it: dict, pub: dict, deps: Deps) -> dict:
    rid = f"idle-rv-{pub['key']}-{pub['seq']}"     # includes this approval's key: approving again after edits doesn't collide with old receipts
    status, res, msg = deps.chat(review_prompt(it["id"], pub["orig"]), rid)
    if status == "failed":                   # phone grabbed after the pre-check: the executor receipt carries the PhoneBusy tag -> not counted
        return _failed_retry(store, it, pub, "review", "交 Muse 审稿", msg, counted=not is_busy_msg(msg))
    if status != "succeeded":                # review isn't an outbound action, but whether it was sent is unknown: never resend; to the owner
        return _manual(store, it, pub, f"给 Muse 的审稿消息结果不明({status}:{msg[:80]}),没再发")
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
    text = publish_prompt(it["id"], final, int(pub.get("photos", 0)))
    if not bad and len(text) > MUSE_MAX:
        bad = f"广告太长({len(text)} 字符 > {MUSE_MAX}),一句话发不完"
    return text, bad


def _send_photos(store: Store, it: dict, pub: dict, deps: Deps) -> dict:
    """ready -> send album images to Muse as chat attachments (muse.chat with album / photos); only when the bubble reads back photos_seen == N and Muse's receipt
    RECEIVED == N does it enter photos_sent (Muse is in the cloud and can't see the phone album); the caller immediately requests publishing. failed -> new request_id
    next round (phone grabbed doesn't count); unknown / wrong count / Muse didn't confirm receipt -> owner checks; never resend (images would pile up in the chat)."""
    if deps.send_photos is None:
        raise RuntimeError("publishing Deps lack send_photos (photos must be sent before requesting publish)")
    _, bad = _publish_text(it, pub)
    if bad:
        return _manual(store, it, pub, bad)
    n, album = int(pub.get("photos") or 0), str(pub.get("album") or "")
    if n < 1 or not album:
        return _manual(store, it, pub, "没有推到手机上的图,发不了给 Muse")
    rid = f"idle-ph-{pub['key']}-{pub['seq']}"     # includes this approval's key + seq: a new id on failure avoids old receipts
    if pub.get("photos_rid") == rid:         # this id was used last time without recording a result (interrupted): the executor would replay the old receipt (images no longer "just sent") -> new id, resend, not counted
        pub = {**pub, "seq": int(pub.get("seq", 0)) + 1}
        rid = f"idle-ph-{pub['key']}-{pub['seq']}"
    pub = {**pub, "photos_rid": rid}
    it = _save(store, it, it["status"], pub)   # record the id before calling (persist first, like sent)
    status, res, msg = deps.send_photos(photos_prompt(it["id"], n), album, n, rid)
    if status == "failed":                   # not sent (incl. leftover attachments / unrecognized picker): new request_id; phone grabbed isn't counted
        return _failed_retry(store, it, pub, "ready", "把图发给 Muse", msg, counted=not is_busy_msg(msg))
    if status != "succeeded":
        return _manual(store, it, pub, f"给 Muse 发图的结果不明({status}:{msg[:80]}),没再发;请到 Meta AI App 里看那条消息")
    seen = res.get("photos_seen")
    if not isinstance(seen, int) or isinstance(seen, bool) or seen != n:
        return _manual(store, it, pub, f"给 Muse 发图后读回 {seen} 张 ≠ 推到手机的 {n} 张,没再发;请到 Meta AI App 里看那条消息")
    reply = str(res.get("reply", ""))
    pub = {**pub, "photos_seen": seen, "photos_reply": reply[:500]}
    got = RECEIVED_RE.match(reply) if res.get("reply_status") == "done" else None
    if said_cannot(reply) or not got or int(got.group(1)) != n:
        return _manual(store, it, pub, f"发图({n} 张)后 Muse 没确认收到 {n} 张,没叫发布:{reply[:120] or '(没回)'}")
    pub = {**pub, "stage": "photos_sent", "photos_at": deps.now().isoformat()}
    return _save(store, it, it["status"], pub)


def _other_publishing(store: Store, iid: str) -> str:
    """Another item has requested publishing and still waits for Muse / owner approval (sent / await_link) -> its id. Only one item publishes at a time:
    while Muse waits for approval the picker blocks attachments (wasting the next item's retries), and interleaved images / instructions would make "the images just sent" point wrong."""
    for other in store.list("publishing"):
        stage = ((other.get("draft") or {}).get("publish") or {}).get("stage")
        if other["id"] != iid and stage in ("sent", "await_link"):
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
        return _manual(store, it, pub, bad)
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
    # Reply can't be attributed to our message (unmatched: our message not found on screen) -> don't trust its link; peek again next round
    return _on_reply(store, it, pub, str(res.get("reply", "")) if rs in ("done", "approval") else "", rs == "approval", deps)


def _on_reply(store: Store, it: dict, pub: dict, reply: str, approval: bool, deps: Deps, *, own: bool = True) -> dict:
    state = review_state(reply) if not approval else ""     # still awaiting approval = not submitted; "will be submitted for review after approval" isn't in review
    listing, bad = check_listing(reply, pub["final"], pub.get("photos")) if state != "review" else (None, [])
    if listing:                              # has a link but says still in review: buyers can't see it yet; go to in_review and wait for it to say live
        pub = {**pub, "stage": "done", "listing": listing, "mismatch": bad, "last_reply": reply[:2000]}
        return _save(store, it, "listed", pub, notice={"key": f"idle-pub:{it['id']}:listed:{pub['rid']}",
                                                       "card": listed_card(it, pub)})
    if state == "rejected":
        return _rejected(store, it, pub, reply)
    why = said_cannot(reply)
    if why:                                  # Muse says explicitly it didn't publish: manual publishing (not unknown)
        return _manual(store, it, {**pub, "last_reply": reply[:2000]}, f"Muse 发不了:{why[:200]}")
    if state == "review":                    # submitted to FB review (empty LINK): tell the owner once, then ask Muse for status periodically; never resend, no more "waiting for your approval" cards
        pub = {**pub, "stage": "in_review", "last_reply": reply[:2000], "review_at": deps.now().isoformat()}
        return _save(store, it, "publishing", pub, notice={"key": f"idle-pub:{it['id']}:in_review:{pub['rid']}",
                                                           "card": review_card(it, pub)})
    pub = {**pub, "stage": "await_link", "last_reply": reply[:2000], "polls": int(pub.get("polls", 0))}
    if approval:                             # Muse awaits approval: Gideon verifies and taps itself
        return _approval(store, it, pub, deps, own=own)
    return _save(store, it, "publishing", pub)


def _ask_allow(store: Store, it: dict, pub: dict, reason: str, *, dup: bool = False) -> dict:
    """Can't tap ourselves -> card asking the owner to check on the phone (once per publish; the possible-duplicate warning counts separately)."""
    pub = {**pub, "stage": "await_link"}
    flag = "dup_told" if dup else "allow_told"
    if pub.get(flag):
        return _save(store, it, "publishing", pub)
    pub[flag] = True
    return _save(store, it, "publishing", pub, notice={"key": f"idle-pub:{it['id']}:{'dup' if dup else 'allow'}:{pub['rid']}",
                                                       "card": allow_card(it, pub, reason, dup=dup)})


def _approval(store: Store, it: dict, pub: dict, deps: Deps, *, own: bool | None = None) -> dict:
    """Muse's publish approval sheet (the owner's "发吧" on the preview is the approval): muse.approve reads back the sheet's title / price (/ description /
    photo count) and taps allow only if all equal the final draft; otherwise taps deny and hands to the owner for manual publishing (stating the mismatch); unrecognized / tap failed -> card asks the owner.
    Each publish auto-allows only once (a second "create" sheet may be a duplicate listing; if the sheet was already gone when reading = maybe the owner tapped it, later
    sheets aren't auto-tapped either); persist approve.state=sent before tapping; crash in between / unknown -> never re-tap, card asks the owner.
    n = real failures (phone busy not counted); k = attempt number (new request_id each time: a failed receipt with the same id would be replayed).
    own = the sheet is reliably attributed to this publish message (in its reply / peek found our message); otherwise (sheet covers the chat) mismatches
    never tap deny (could be another flow's sheet), go to the owner. Retries keep the judgment from the first sighting."""
    ap = dict(pub.get("approve") or {})
    n, k, st = int(ap.get("n", 0)), int(ap.get("k", 0)), ap.get("state")
    if deps.approve is None:
        return _ask_allow(store, it, pub, "这台机器没接自动点审批")
    if st == "allowed":
        return _ask_allow(store, it, pub, "Gideon 已经替这次发布点过一次允许,Muse 又弹了审批单", dup=True)
    if st == "none":
        return _ask_allow(store, it, pub, "上次去点时审批单已经不在(可能你点过了),Muse 又弹了审批单", dup=True)
    if st in ("unknown", "asked", "sent"):
        return _save(store, it, "publishing", pub)   # card already sent / unknown: never tap again
    if n >= APPROVE_TRIES:
        return _ask_allow(store, it, {**pub, "approve": {**ap, "state": "asked"}},
                          f"连续 {n} 次没点成:{str(ap.get('last_error', ''))[:120]}")
    own = bool(ap.get("own", True)) if own is None else own
    rid = f"idle-ap-{pub['key']}-{pub['seq']}-{k}"
    pub = {**pub, "approve": {**ap, "state": "sent", "rid": rid, "n": n, "k": k + 1, "own": own}}
    it = _save(store, it, "publishing", pub)    # persist before tapping: a crash in between shows sent next round = unknown
    status, res, msg = deps.approve({**approve_expect(it, pub), **({} if own else {"mismatch": "skip"})}, rid)
    ap = pub["approve"]
    if status in NOT_RUN:                    # not tapped (phone busy not counted; capability not enabled / bad params also mean not tapped): keep todo, _await taps again next round
        busy = is_busy_msg(msg)
        ap = {**ap, "state": "todo", "n": n + (0 if busy else 1), "last_error": msg[:200]}
        return _save(store, it, "publishing", {**pub, "approve": ap})
    if status != "succeeded":
        return _ask_allow(store, it, {**pub, "approve": {**ap, "state": "unknown", "last_error": msg[:200]}},
                          f"Gideon 点了审批单但没读回结果({status}),⛔ 不会再点;请看一眼审批单还在不在")
    d, why = res.get("decision"), "；".join(str(r) for r in res.get("reasons") or [])
    ap = {**ap, "decision": d, "reasons": res.get("reasons") or [], "card": res.get("card")}
    if d == "allow":
        return _save(store, it, "publishing", {**pub, "approve": {**ap, "state": "allowed"}})
    if d == "deny":
        return _manual(store, it, {**pub, "approve": {**ap, "state": "denied"}},
                       f"Muse 的发布审批单与你定稿的预览对不上,Gideon 点了拒绝(没发出去):{why}")
    if d == "none":                          # no sheet on screen any more (maybe tapped by the owner): wait for the link; later sheets aren't auto-tapped
        return _save(store, it, "publishing", {**pub, "approve": {**ap, "state": "none"}})
    return _ask_allow(store, it, {**pub, "approve": {**ap, "state": "asked"}}, why or "认不出审批单")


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
                          "上一轮点审批单之后没记下结果(进程中断),⛔ 不会再点")
    if ap.get("state") == "todo":            # last round's tap didn't happen (phone busy / executor failed): tap again directly (muse.approve reads the screen itself)
        return _approval(store, it, {**pub, "polls": polls + 1, "last_poll": now.isoformat()}, deps)
    try:
        got = deps.peek(pub["sent_text"], f"idle-pk-{pub['key']}-{polls}")
    except BeforeEffectError as e:          # phone not driven (check-in window / held): check next round, not counted
        print(f"{it['id']} couldn't check Muse this round: {e}")
        return it
    pub = {**pub, "polls": polls + 1, "last_poll": now.isoformat()}
    if got.get("found") and got.get("status") != "streaming":
        return _on_reply(store, it, pub, str(got.get("reply", "")), got.get("status") == "approval", deps)
    if got.get("status") == "approval":      # the sheet covers the chat and our message isn't found: paragraphs aren't attributed; handle the approval only
        return _on_reply(store, it, pub, "", True, deps, own=False)
    return _save(store, it, "publishing", pub)


def _rejected(store: Store, it: dict, pub: dict, reply: str) -> dict:
    """FB review failed (not listed): hand to the owner for manual publishing, in plain words + Muse's reason."""
    why = fields(reply).get("REASON", "") or reply
    return _manual(store, it, {**pub, "last_reply": reply[:2000]}, f"Facebook 审核没通过,Muse 说:{why[:200]}")


def _in_review(store: Store, it: dict, pub: dict, deps: Deps) -> dict:
    """Submitted to FB review: every REVIEW_GAP ask Muse once, read-only, for the status (muse.chat, rq idle-st-<key>-<n>, id recorded before asking); link read ->
    check_listing -> listed card; explicitly rejected -> manual; anything else (still in review / incomplete / unrecognized / CANNOT check / ask failed)
    keeps waiting; REVIEW_MAX reached -> unknown. Never switch to manual (a late approval would duplicate the listing), never resend the publish instruction."""
    now = deps.now()
    last = pub.get("last_status_at") or pub["review_at"]   # just submitted: wait one interval before asking (review takes time)
    if now - datetime.fromisoformat(last) < REVIEW_GAP:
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
    n = int(pub.get("status_asks", 0))
    rid = f"idle-st-{pub['key']}-{n}"
    pub = {**pub, "status_asks": n + 1, "last_status_at": now.isoformat()}
    it = _save(store, it, "publishing", pub)   # record the id before asking: if interrupted, next round uses a new id instead of replaying an old receipt
    status, res, msg = deps.chat(status_prompt(it["id"], pub["final"]), rid)
    if status == "succeeded" and res.get("reply_status") == "approval" and not pub.get("status_approval_told"):
        pub = {**pub, "status_approval_told": True}   # asked only for status but got an approval sheet: Gideon never taps (unknown intent); tell the owner once
        return _save(store, it, "publishing", pub, notice={"key": f"idle-pub:{it['id']}:st-approval:{rid}",
                                                           "card": status_approval_card(it, pub, str(res.get("reply", "")))})
    reply = str(res.get("reply", "")) if status == "succeeded" and res.get("reply_status") == "done" else ""
    if not reply:                            # ask failed / incomplete / own message unrecognized: just a status question, no side effects; ask again next round
        print(f"{it['id']} no review status read from Muse this round ({status}/{res.get('reply_status')}): {msg[:120]}")
        return it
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


def step(store: Store, iid: str, deps: Deps) -> str:
    """Advance one item (until it waits for a person / the next round) -> current sub-step. Conflict (buttons tapped concurrently) -> skip this round."""
    it = store.get(iid)
    if not it or it["status"] not in TICK:
        return "skip"
    try:
        for _ in range(6):
            it = _flush(store, it, deps)
            pub = (it.get("draft") or {}).get("publish") or {}
            stage = pub.get("stage", "")
            if it["status"] == "approved":   # newly approved (incl. re-approved after edits): start over; the old publish record is void
                it = start(store, it)
                continue
            if pub.get("notice"):            # an owner card is still unsent: don't advance (the next card would replace it); resend next round
                print(f"{iid} card not sent yet; not advancing this round")
                return stage or it["status"]
            if it["status"] == "listed" or stage in WAITING:
                return stage or it["status"]
            if stage in ("photos", "review") and (bad := copy_problem(pub.get("orig") or {}, draft=it["draft"])):
                it = _manual(store, it, pub, f"草稿交不了 Muse:{bad}")
                continue
            if stage in PHONE_STAGES:
                why = deps.busy(deps.now())
                if why:                      # phone unavailable: skip the whole round, not counted, retry next round
                    print(f"{iid} phone unavailable; not advancing this round: {why}")
                    return stage
            if stage == "photos":
                it = _photos(store, it, pub, deps)
                if (((it.get("draft") or {}).get("publish") or {}).get("stage")) == "photos":
                    return "photos"          # photos not pushed (failure counted / phone held): stop this round; never burn retries within one round
            elif stage == "review":
                it = _review(store, it, pub, deps)
                if (((it.get("draft") or {}).get("publish") or {}).get("stage")) == "review":
                    return "review"          # review message not sent (counted): stop this round, retry next round
            elif stage == "ready":           # send photos first (a separate step): enter photos_sent only after reading back N, then request publishing immediately (nothing may interject)
                if other := _other_publishing(store, iid):
                    print(f"{iid} waiting for {other} to finish (Muse publishes one item at a time); no photos this round")
                    return "ready"
                it = _send_photos(store, it, pub, deps)
                pub = (it.get("draft") or {}).get("publish") or {}
                if pub.get("stage") != "photos_sent":
                    return _flush_stage(store, it, deps)   # not sent (counted / phone grabbed) or handed to the owner: stop this round; never retry within one round
                return _flush_stage(store, _publish(store, it, pub, deps), deps)   # publishing and link reading take one round each
            elif stage == "photos_sent":     # last round sent photos but publishing wasn't requested: the images may no longer be "just sent"; back to ready to resend
                it = _stale_photos(store, it, pub)
            elif stage == "sent":            # last round asked Muse but recorded no result (crash): never resend
                it = _unknown(store, it, pub, "叫 Muse 发布之后没记下结果(进程中断)")
            elif stage == "await_link":
                return _flush_stage(store, _await(store, it, pub, deps), deps)
            elif stage == "in_review":       # submitted to FB review: periodically ask Muse for status and read the link (never resend)
                return _flush_stage(store, _in_review(store, it, pub, deps), deps)
            else:
                return stage or "?"
        return ((it.get("draft") or {}).get("publish") or {}).get("stage", "?")
    except Conflict as e:
        print(f"{iid} state changed concurrently; skipping this round: {e}")
        return "conflict"


def _flush_stage(store: Store, it: dict, deps: Deps) -> str:
    it = _flush(store, it, deps)
    return ((it.get("draft") or {}).get("publish") or {}).get("stage", "?")


def tick(store: Store, deps: Deps) -> dict:
    out = {}
    for st in TICK:
        for it in store.list(st):
            if it["id"] in out:              # this approved item was already advanced this round (listed again after becoming reviewing): advancing again would waste retries
                continue
            pub = (it.get("draft") or {}).get("publish") or {}
            if st == "listed" and not pub.get("notice"):
                continue
            try:
                out[it["id"]] = step(store, it["id"], deps)
            except Exception as e:  # one failure doesn't block others; the reason is visible (UnknownWrite lands here too: read the DB first, never rerun)
                out[it["id"]] = f"error:{type(e).__name__}"
                print(f"⛔ {it['id']} publish step failed: {type(e).__name__}: {e}")
    return out


# ---------------- owner taps card buttons ----------------

PUB_ACTS = ("pub_adopt", "pub_keep", "pub_manual", "pub_listed")


def handle_action(store: Store, value: dict, *, is_owner: bool) -> tuple[dict, dict | None]:
    """-> (toast, replacement card or None). Owner only; the card's pk must equal the current publish key and the sub-step must match (stale / repeat taps write nothing)."""
    iid, act, pk = str(value.get("idle", "")), str(value.get("act", "")), str(value.get("pk", ""))
    if not is_owner:
        return {"toast": {"type": "error", "content": "无权限:只有 Alex 能定广告怎么发"}}, None
    stale = {"toast": {"type": "info", "content": "这张卡片已处理过或已失效,不会重复操作"}}, None
    try:
        it = store.get(iid)
    except Exception as e:
        return {"toast": {"type": "error", "content": f"没读到:{type(e).__name__}"}}, None
    pub = ((it or {}).get("draft") or {}).get("publish") or {}
    if not it or pub.get("key") != pk:
        return stale
    stage = pub.get("stage")
    if act in ("pub_adopt", "pub_keep", "pub_manual"):
        if it["status"] != "reviewing" or stage != "await_alex":
            return stale
        prop = (pub.get("review") or {}).get("proposal") or {}
        if act == "pub_adopt" and (not prop or (pub.get("review") or {}).get("problems")):
            return {"toast": {"type": "error", "content": "这份改稿不能直接采用"}}, None
        if act == "pub_manual":
            new = {**pub, "stage": "manual", "reason": "Alex 选择自己发"}
            done_card = manual_card(it, new, "你选择自己发")
        else:
            final = {**pub["orig"], **(prop if act == "pub_adopt" else {})}
            new = {**pub, "stage": "ready", "tries": 0, "final": final, "decided": act}
            done_card = card("已定稿,下一轮交 Muse 发布", "green",
                             [md(_show(final)), md(f"{'用 Muse 改稿' if act == 'pub_adopt' else '用原稿'}({iid})")])
        to = "reviewing"
    elif act == "pub_listed":
        if stage not in ("manual", "unknown") or it["status"] not in ("approved", "reviewing", "publishing"):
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
