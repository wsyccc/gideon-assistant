# -*- coding: utf-8 -*-
"""muse.approve (design: docs/design/muse-approve.md): the approval sheet the Meta AI app shows when Muse wants to call a tool;
Gideon verifies it, taps "Allow" / "Deny" itself and reads back that the sheet is gone.

Rationale: the owner saying "发吧" (go ahead) on the preview already approves publishing; they shouldn't have to tap again on the phone.
Only the action Gideon itself asked Muse to do is tapped (caller supplies kind + expected content); all criteria are code (`judge`):
- kind=publish: the sheet is "create listing", and title / price (/ description / photo count, compared only if shown) equal the owner's final draft -> allow;
  any difference -> deny (the caller DMs the owner what didn't match).
- kind=renew: the sheet is "renew"; title / price, if present, must equal the registered item's -> allow; otherwise deny.
- kind=read: the sheet contains only view / read actions -> allow (read-only).
- kind=price: the sheet is "edit listing" changing only the price (the owner already agreed to the price cut in Lark): item title / link / id matches this item and
  "new price" = the agreed amount -> allow; mismatch -> deny (the caller may pass mismatch=skip to only hand it to the owner); any other field on the sheet -> skip.
- Unrecognized action / not the action the caller asked for / fields unreadable / more than one "Allow" on screen -> never tap (skip); the caller asks the owner.
- Never tap "Always allow" (permission stays ask-every-time).
Tap only after two consecutive identical reads of the sheet; after tapping (side effect happened) the sheet not read back as gone -> unknown, never re-tap. Phone gates as for muse.chat
(owner only, check-in windows, device.lock, screen off with read-back).

Skip / mismatch reasons and errors below are Chinese by design: they are relayed in owner-facing DMs. Field names and action words
match the Chinese (and English) app UI."""
from __future__ import annotations

import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from ..core.executor import BeforeEffectError
from ._remote import RemoteOutcomeUnknown
from . import musechat as MC

KINDS = ("publish", "renew", "read", "price")
ALLOW_RE = re.compile(r"^(允许(一次|本次)?|仅此一次|allow( once| for this task)?)$", re.I)
DENY_RE = re.compile(r"^(拒绝|不允许|deny|don'?t allow)$", re.I)
ALWAYS_RE = re.compile(r"^(始终允许|总是允许|allow always|always allow)$", re.I)
# Approval-sheet field labels -> keys. Two real samples: create listing (title / price / initial status / condition / category / location / delivery / description,
# with a "创建 Marketplace 交易帖" (create Marketplace listing) header line); edit listing (a plain-language Muse summary on top, then action / listing or item / link / current status /
# new price, tests/fixtures/muse_approval_edit_1207.xml). English UI synonyms included
FIELDS = {"操作": "action", "action": "action", "operation": "action",
          "交易帖或商品": "title", "listing or item": "title", "链接": "link", "link": "link",
          "当前状态": "state", "新价格": "new_price", "new price": "new_price",
          "标题": "title", "title": "title", "价格": "price", "price": "price", "描述": "description",
          "description": "description", "照片": "photos", "图片": "photos", "photos": "photos", "images": "photos",
          "类别": "category", "category": "category", "商品状况": "condition", "condition": "condition",
          "位置": "location", "location": "location", "投放方式": "delivery", "delivery method": "delivery",
          "初始状态": "state", "status": "state"}
# Action classification: with an "action" (操作) field only its value counts (the plain-language summary is Muse's own text and is never used); otherwise "loose" text (neither field name nor value,
# e.g. the "创建 Marketplace 交易帖" header in the create sample)
ACTIONS = {
    "relist": re.compile(r"重新上架|重新发布|relist|re-list", re.I),     # renewal instructions explicitly forbid relisting: separate class, never counted as renew
    "create": re.compile(r"创建|新建|发布交易|上架|create|post (a |an )?(new )?listing|publish|new listing", re.I),
    "renew": re.compile(r"续期|续订|\brenew", re.I),
    "edit": re.compile(r"编辑|修改|更改|改价|更新|\bedit|\bupdate|\bchange", re.I),
    "delete": re.compile(r"删除|移除|下架|标记|\bdelete|\bremove|mark as", re.I),
    "send": re.compile(r"发送|回复|消息给|\bsend\b|\breply\b|\bmessage\b", re.I),
    "deal": re.compile(r"接受|同意|确认|报价|付款|支付|购买|\baccept|\bconfirm|\boffer|\bpay|\bbuy|\bpurchase", re.I),
    "read": re.compile(r"查看|读取|获取|搜索|查询|列出|\bview\b|\bread\b|\bget\b|\bsearch\b|\bcheck\b|\blook up\b", re.I),
}
WRITES = ("relist", "create", "renew", "edit", "delete", "send", "deal")
# An action chaining a second thing ("view the listing and accept the offer"): can't be judged reliably, never allowed by keyword
COMPOUND_RE = re.compile(r"并|和|及|然后|同时|以及|[,，、;；&+]|\band\b|\bthen\b|\bplus\b", re.I)
# Read-only actions must be exactly "view [Marketplace] [listing / ad] [status / details / expiry]" (whitelist; e.g. "view listing then archive" is not)
# A kind=price sheet may only carry these fields (edit sample: action / listing or item / link / current status / new price); anything extra (description / category /
# "price" …) = not only a price change, or unclear which is the new price: ⛔ tap
PRICE_FIELDS = frozenset({"action", "title", "link", "state", "new_price"})
READ_ONLY_RE = re.compile(r"^(查看|读取|获取|搜索|查询|列出|view|read|get|search|check|look up|list)\s*(marketplace\s*)?"
                          r"(交易帖|商品|广告|listings?|items?)?\s*(的?(状态|详情|到期(时间|日)?|信息|价格)|status|details|expiry)?$",
                          re.I)
# Marker of a Meta AI approval popup (both real samples show "Muse / 需要批准" (needs approval) at the top): an "Allow" without it is not Muse's approval sheet
MARKER_RE = MC.APPROVAL_MARK
NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
# Prices accept only the whole string "[CA$ / C$ / $]number[ CAD / 加元 (CAD)]"; other currencies, negatives, ranges, extra text -> unreadable (counted as mismatch)
PRICE_RE = re.compile(r"^(?:CA\$|C\$|\$)?\s*(\d{1,3}(?:,\d{3})+|\d+)(\.\d{1,2})?\s*(?:CAD|加元|加币)?$", re.I)
REF_RE = re.compile(r"idle-[0-9a-f]{8}")
READBACK_WAIT = 15        # max seconds after tapping to read back that the sheet is gone
CONTINUE_WAIT = 30        # max extra seconds after allowing to see Muse continue (generating / new chat content)
_Q = {"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", " ": " "}


@dataclass
class Card:
    allow_xy: tuple[int, int]
    deny_xy: tuple[int, int] | None
    fields: dict = field(default_factory=dict)       # key -> original text on the sheet
    loose: list[str] = field(default_factory=list)   # text outside fields (headers etc.)
    photos_shown: int | None = None                  # photo count visible on the sheet; not shown = None
    actions: list[str] = field(default_factory=list)

    compound: bool = False                           # the action sentence chains more than one thing
    refs: list[str] = field(default_factory=list)    # item ids mentioned on the sheet (idle-xxxxxxxx)

    @property
    def content(self) -> tuple:
        """Content (no coordinates): the post-tap "is it still this sheet" check compares content only (moved position != gone)."""
        return (tuple(sorted(self.fields.items())), tuple(self.loose), self.photos_shown)

    @property
    def sig(self) -> tuple:
        return (self.allow_xy, self.deny_xy, *self.content)

    def brief(self) -> dict:
        return {"fields": {k: v[:200] for k, v in self.fields.items()}, "loose": [t[:80] for t in self.loose[:8]],
                "photos_shown": self.photos_shown, "actions": self.actions}


# ---------------- parsing (pure functions; tests feed XML directly) ----------------

def _label(n) -> str:
    return (n.get("text") or n.get("content-desc") or "").strip()


def _tap_box(n, parents: dict) -> str:
    """Text nodes are often not tappable (the tappable one is the parent) -> bounds of self or the nearest tappable ancestor; the full-screen container doesn't count."""
    while n is not None:
        if n.get("clickable") == "true":
            b = MC._box(n.get("bounds", ""))
            return n.get("bounds", "") if b and (b[2] - b[0]) * (b[3] - b[1]) < 1080 * 1200 else ""
        n = parents.get(n)
    return ""


def _is_button_word(t: str) -> bool:
    return bool(ALLOW_RE.match(t) or DENY_RE.match(t) or ALWAYS_RE.match(t))


def find_card(xml: str) -> tuple[Card | None, str]:
    """Approval sheet on screen -> (Card, ""); none -> (None, ""); present but unrecognizable -> (None, reason)."""
    try:
        root = ET.fromstring(xml[xml.find("<"):xml.rfind(">") + 1] if "<" in xml else "")
    except ET.ParseError:
        return None, "界面读不出"
    parents = {c: p for p in root.iter() for c in p}
    in_msg = {d for n in root.iter("node") if n.get("resource-id", "").startswith(
        ("hatch-message-user", "hatch-message-assistant")) for d in n.iter("node")}
    nodes = [n for n in root.iter("node") if n not in in_msg]     # "Allow" options inside chat bubbles are not approval sheets
    allows = [n for n in nodes if ALLOW_RE.match(_label(n))]
    denies = [n for n in nodes if DENY_RE.match(_label(n))]
    if not allows:
        return None, ""
    if not any(MARKER_RE.match(_label(n)) for n in nodes):
        return None, "屏上有「允许」但没有「需要批准」标记,不像 Muse 的审批单"
    if any(n.get("package") and n.get("package") != MC.PKG for n in allows):
        return None, "「允许」不在 Meta AI App 里"
    allow_boxes = {_tap_box(n, parents) for n in allows} - {""}
    if len(allow_boxes) != 1:
        return None, (f"屏上有 {len(allow_boxes)} 个可点的「允许」,认不准点哪个" if allow_boxes
                      else "「允许」没有可点的控件")
    deny_boxes = {_tap_box(n, parents) for n in denies} - {""}
    if len(deny_boxes) > 1:
        return None, "屏上有多个「拒绝」,认不准是哪张审批单"
    always_boxes = {_tap_box(n, parents) for n in nodes if ALWAYS_RE.match(_label(n))} - {""}
    allow_box = next(iter(allow_boxes))
    if allow_box in deny_boxes | always_boxes:   # shared tappable control: unclear which one a tap would hit
        return None, "「允许」和「拒绝 / 始终允许」是同一个可点控件,认不准"
    allow = allows[0]

    def texts_of(c) -> list:
        return [d for d in c.iter("node") if d not in in_msg and (d.get("text") or "").strip()
                and not _is_button_word(d.get("text").strip())]
    # Sheet scope: walk up from "Allow" to the first ancestor that also contains "Deny" and >= 3 other text segments; none = whole screen (outside bubbles)
    box, cur = None, parents.get(allow)
    while cur is not None and cur is not root:
        inner = set(cur.iter("node"))
        if any(d.get("resource-id", "").startswith("hatch-") for d in inner):
            break                                # walked up into the chat page itself (real sheet containers have no hatch-* nodes)
        if (not denies or any(d in inner for d in denies)) and len(texts_of(cur)) >= 3:
            box = cur
            break
        cur = parents.get(cur)
    if box is None:                              # never assemble fields from the whole screen: titles / prices elsewhere would be taken as this sheet's
        return None, "找不到审批单的范围(按钮和内容不在同一个容器里)"
    order = {n: i for i, n in enumerate(root.iter("node"))}
    texts = [d.get("text").strip() for d in texts_of(box) if order[d] < order[allow]]   # content precedes the buttons (in the samples the buttons are followed by "Messages / Muse / needs approval")
    card = Card(MC._center(_tap_box(allow, parents)), MC._center(next(iter(deny_boxes))) if deny_boxes else None)
    i = 0
    while i < len(texts):
        key = FIELDS.get(texts[i].casefold())
        if key and i + 1 < len(texts) and key not in card.fields and not FIELDS.get(texts[i + 1].casefold()):
            card.fields[key] = texts[i + 1]
            i += 2
            continue
        card.loose.append(texts[i])
        i += 1
    imgs = sum(1 for d in box.iter("node") if d not in in_msg and MC.IMAGE_DESC.match(d.get("content-desc", "").strip()))
    if "photos" in card.fields:
        m = NUM_RE.search(card.fields["photos"])
        card.photos_shown = int(m.group().replace(",", "")) if m else None
    elif imgs:
        card.photos_shown = imgs
    basis = [card.fields["action"]] if "action" in card.fields else card.loose
    hits = [t for t in basis if any(rx.search(t) for rx in ACTIONS.values())]
    card.actions = sorted({a for t in hits for a, rx in ACTIONS.items() if rx.search(t)})
    card.compound = any(COMPOUND_RE.search(t) for t in hits)
    card.refs = sorted({r for t in texts for r in REF_RE.findall(t)})
    return card, ""


def absent(xml: str) -> bool:
    """No approval sheet on screen any more: no "Allow / Deny / Always allow" text outside bubbles and no "needs approval" (需要批准) marker (post-tap read-back; moving / scrolling doesn't count as gone)."""
    try:
        root = ET.fromstring(xml[xml.find("<"):xml.rfind(">") + 1] if "<" in xml else "")
    except ET.ParseError:
        return False
    in_msg = {d for n in root.iter("node") if n.get("resource-id", "").startswith(
        ("hatch-message-user", "hatch-message-assistant")) for d in n.iter("node")}
    return not any(_is_button_word(_label(n)) or MARKER_RE.match(_label(n)) for n in root.iter("node") if n not in in_msg)


def _norm(t: str) -> str:
    t = unicodedata.normalize("NFKC", "".join(_Q.get(c, c) for c in str(t or "")))
    return " ".join(t.split())


def price_of(t: str) -> float | None:
    """"15 CAD" / "CA$15" / "$1,200.00" / "15" -> number; other currencies, negatives, ranges, extra text -> None (counted as mismatch)."""
    m = PRICE_RE.match(_norm(t))
    return float(m.group(1).replace(",", "") + (m.group(2) or "")) if m else None


def _tokens(t: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", _norm(t).casefold()))


def _same_word(a: str, b: str) -> bool:
    """Condition: compare letters and digits only ("Used - Good" = "used good")."""
    return "".join(sorted(_tokens(a))) == "".join(sorted(_tokens(b))) and bool(_tokens(a))


def _same_category(shown: str, want: str) -> bool:
    """Category: Muse maps to Marketplace category names (e.g. Home Goods -> home) -> equal if one side's words are a subset of the other's."""
    a, b = _tokens(shown), _tokens(want)
    return bool(a and b) and (a <= b or b <= a)


def judge(card: Card, expect: dict) -> tuple[str, list[str]]:
    """-> ("allow", []) / ("deny", mismatches) / ("skip", [reasons]). expect: kind + title / price / description / photos."""
    kind = expect.get("kind")
    acts = set(card.actions)
    writes = acts & set(WRITES)
    if card.compound:
        return "skip", ["审批单的动作串了不止一件事,认不准"]
    if expect.get("ref") and card.refs and card.refs != [expect["ref"]]:
        return "skip", [f"审批单写的是 {'/'.join(card.refs)},不是 {expect['ref']}"]
    if kind == "read":
        if writes:
            return "skip", [f"审批单是写动作({'/'.join(sorted(writes))}),不是 Gideon 叫的只读查询"]
        basis = [card.fields["action"]] if "action" in card.fields else []
        if acts == {"read"} and basis and all(READ_ONLY_RE.match(_norm(t)) for t in basis):
            return "allow", []
        return "skip", ["认不准审批单只是查看(要有「操作」且整句只是查看)"]
    want = {"publish": "create", "renew": "renew", "price": "edit"}.get(str(kind))
    if want is None:
        return "skip", [f"不认识的 kind {kind!r}"]
    if writes != {want}:
        what = "/".join(sorted(writes)) or "认不出"
        return "skip", [f"审批单的动作是 {what},不是 Gideon 叫的{ {'create': '发布', 'renew': '续期'}.get(want, '改价')}"]
    f, bad = card.fields, []
    if kind == "price":
        if not ("action" in f and "title" in f and "new_price" in f):    # the action comes only from the "操作" (action) field (the plain summary is Muse's own text)
            return "skip", ["改价审批单上读不到操作 / 是哪条广告(标题)/ 新价格"]
        extra = sorted(set(f) - PRICE_FIELDS)
        if extra:
            return "skip", [f"改价审批单上还有别的字段({'/'.join(extra)}),认不准是不是只改价"]
        if len(card.loose) > 1:      # the samples' only loose text is Muse's plain summary on top; more may be unrecognised fields ("new title" …)
            return "skip", [f"改价审批单上有认不出的内容({' / '.join(t[:30] for t in card.loose[1:4])}),认不准是不是只改价"]
        same_link = bool(f.get("link") and expect.get("link")) and \
            _norm(f["link"]).rstrip("/") == _norm(expect["link"]).rstrip("/")
        same_title = bool(expect.get("title")) and _norm(f["title"]) == _norm(expect["title"])
        if not (same_link or same_title or (f.get("link") and expect.get("link"))):
            # which listing is unclear: links compare only when both sides have one, else only the title; neither checks out: ⛔ allow another listing with the same amount
            return "skip", ["改价审批单上认不准是哪条广告(没有可比的链接,标题也对不上)"]
        got = price_of(f["new_price"])
        if got is None or round(got, 2) != round(float(expect["price"]), 2):
            bad.append(f"新价格:审批单「{f['new_price'][:40]}」≠ Alex 同意的 C${float(expect['price']):g}")
    if kind == "publish" and not ("title" in f and "price" in f):
        return "skip", ["审批单上读不到标题 / 价格"]
    if kind == "renew" and "title" not in f:
        return "skip", ["续期审批单上读不到是哪条广告(标题)"]
    if "description" in f and f["description"].rstrip().endswith(("…", "...")):
        return "skip", ["审批单上的描述显示不全,核对不了"]
    if "link" in f and expect.get("link") and _norm(f["link"]).rstrip("/") != _norm(expect["link"]).rstrip("/"):
        bad.append(f"链接:审批单「{f['link'][:80]}」≠ 这条广告「{str(expect['link'])[:80]}」")
    # price change: a sheet link (Marketplace item id) matching this one identifies the item, a different title doesn't count (seen on the device: after listing, the title was rewritten to
    # "White Clip-On Desk Lamp …" while the stored final draft kept the old title); without a link the title identifies it
    same_link = bool("link" in f and expect.get("link")) and not any(b.startswith("链接") for b in bad)
    if "title" in f and expect.get("title") and _norm(f["title"]) != _norm(expect["title"]) \
            and not (kind == "price" and same_link):
        bad.append(f"标题:审批单「{f['title'][:80]}」≠ 定稿「{str(expect['title'])[:80]}」")
    if "price" in f and expect.get("price") not in (None, ""):
        got = price_of(f["price"])
        if got is None or round(got, 2) != round(float(expect["price"]), 2):
            bad.append(f"价格:审批单「{f['price'][:40]}」≠ 定稿 C${float(expect['price']):g}")
    if "description" in f and expect.get("description") and _norm(f["description"]) != _norm(expect["description"]):
        bad.append("描述:审批单上的描述与定稿不同")
    if "category" in f and expect.get("category") and not _same_category(f["category"], expect["category"]):
        bad.append(f"类别:审批单「{f['category'][:40]}」≠ 定稿「{str(expect['category'])[:40]}」")
    if "condition" in f and expect.get("condition") and not _same_word(f["condition"], expect["condition"]):
        bad.append(f"成色:审批单「{f['condition'][:40]}」≠ 定稿「{str(expect['condition'])[:40]}」")
    if card.photos_shown is not None and expect.get("photos") not in (None, "", 0):
        if card.photos_shown != int(expect["photos"]):
            bad.append(f"图数:审批单 {card.photos_shown} 张 ≠ 定稿 {int(expect['photos'])} 张")
    if bad and expect.get("mismatch") == "skip":    # caller can't tell whether this sheet belongs to its message (sheet covers the chat): never tap deny on mismatch either
        return "skip", bad + ["对不上,调用方要求只交 Alex 看,没点拒绝"]
    return ("deny", bad) if bad else ("allow", [])


# ---------------- capability ----------------

def _expect(params: dict) -> dict:
    kind = str(params.get("kind") or "")
    if kind not in KINDS:
        raise BeforeEffectError(f"kind 只能是 {' / '.join(KINDS)}")
    if kind == "publish" and not (str(params.get("title") or "").strip() and str(params.get("price") or "").strip()):
        raise BeforeEffectError("核对发布审批单要给定稿的 title 和 price")
    if kind == "renew" and not str(params.get("title") or "").strip():
        raise BeforeEffectError("核对续期审批单要给已登记物品的 title")
    if kind == "price" and not ((str(params.get("title") or "").strip() or str(params.get("link") or "").strip())
                                and str(params.get("price") or "").strip()):
        raise BeforeEffectError("核对改价审批单要给这条广告的 title 或 link,和 Alex 同意的 price")
    out = {"kind": kind}
    for k in ("title", "price", "description", "photos", "ref", "category", "condition", "link", "mismatch"):
        if params.get(k) not in (None, ""):
            out[k] = params[k]
    if "price" in out:
        try:
            out["price"] = float(str(out["price"]).replace(",", ""))
        except ValueError:
            raise BeforeEffectError(f"price 不是数:{out['price']!r}") from None
    return out


def approve(params: dict, ctx) -> dict:
    """-> {"decision": allow / deny / skip / none, "reasons", "card", "gone", "continued"}.
    allow / deny = tapped (sheet read back as gone); skip = sheet present but never tapped (reasons in reasons); none = no sheet on screen (nothing tapped)."""
    if ctx.actor != "alex":
        raise BeforeEffectError("muse.approve 只认 Alex(点了 Muse 就会替他在 Marketplace 动手)")
    expect = _expect(params)
    busy = (getattr(ctx, "muse_busy", None) or MC.checkin_busy)(ctx.now())
    if busy:
        raise MC.PhoneBusy(f"{busy}前后不动手机,审批单这次没看")
    sleep = getattr(ctx, "muse_sleep", None) or time.sleep
    with getattr(ctx, "muse_lock", None) or MC.DeviceLock():
        phone = getattr(ctx, "muse_phone", None) or MC.AdbPhone(ctx)
        try:
            out = _decide(phone, expect, sleep)
        except BaseException:
            MC._finish(phone, ctx)
            raise
        if not MC._finish(phone, ctx):
            out["screen_off"] = False
        return out


def _look(phone) -> tuple[MC.Screen, Card | None, str, bool]:
    xml = phone.dump()
    card, why = find_card(xml)
    return MC.parse(xml), card, why, absent(xml)


def _decide(phone, expect: dict, sleep) -> dict:
    try:                                        # any surprise before tapping = not tapped (failed)
        phone.wake()
        phone.open()
        prev: tuple | None = None
        s, card, why = MC.Screen(), None, ""
        for _ in range(max(2, MC.OPEN_WAIT // MC.POLL)):
            sleep(MC.POLL)
            s, card, why, _ = _look(phone)
            sig = ("why", why) if why else card.sig if card else ("none", s.chat)
            if prev == sig and (card or why or s.chat):    # judge only after two identical consecutive reads (animation settled)
                break
            prev = sig
        else:
            raise BeforeEffectError("Meta AI App 的界面一直没稳下来,审批单这次没看(没点)")
    except BeforeEffectError:
        raise
    except Exception as e:
        raise BeforeEffectError(f"读审批单出错,没点:{type(e).__name__}: {e}") from None
    if why:
        return {"decision": "skip", "reasons": [why], "card": None, "gone": False, "continued": False}
    if card is None:
        return {"decision": "none", "reasons": ["屏上没有审批单"], "card": None, "gone": True, "continued": False}
    decision, reasons = judge(card, expect)
    base = {"decision": decision, "reasons": reasons, "card": card.brief()}
    if decision == "skip":
        return {**base, "gone": False, "continued": False}
    xy = card.allow_xy if decision == "allow" else card.deny_xy
    if not xy:
        return {**base, "decision": "skip", "reasons": reasons + ["审批单上找不到可点的「拒绝」,没点"],
                "gone": False, "continued": False}
    word = "允许" if decision == "allow" else "拒绝"
    try:
        phone.tap(*xy)
    except Exception as e:                      # the tap itself errored: unknown whether it landed
        raise RemoteOutcomeUnknown(f"点「{word}」时出错:{type(e).__name__}: {e},结果不明,⛔ 不重点") from None
    # -- from here on it has been tapped: any surprise is unknown, never re-tap --
    try:
        gone, continued, misses, seen = False, False, 0, None
        for _ in range(max(1, (READBACK_WAIT + CONTINUE_WAIT) // MC.POLL)):
            sleep(MC.POLL)
            s2, _c, _w, off = _look(phone)
            if not gone:                         # (1) two screens in a row without the sheet's buttons / marker (content change, scrolling, moving don't count as gone)
                misses = misses + 1 if (s2.chat and off) else 0
                if misses < 2:
                    continue
                gone = True
                if decision == "deny":
                    break
            muse = {m.text for m in s2.msgs if m.role == "muse"}
            # (2) Muse continues: generating, or the last message is new Muse text absent from the screen where the sheet vanished (old messages scrolling out / in don't count)
            if s2.streaming or (seen is not None and s2.msgs and s2.msgs[-1].role == "muse"
                                and s2.msgs[-1].text not in seen):
                continued = True
                break
            seen = muse if seen is None else seen
        if gone:
            return {**base, "gone": True, "continued": continued}
    except Exception as e:
        raise RemoteOutcomeUnknown(f"已点「{word}」,之后读屏出错:{type(e).__name__}: {e},结果不明,⛔ 不重点") from None
    raise RemoteOutcomeUnknown(f"已点「{word}」,{READBACK_WAIT + CONTINUE_WAIT} 秒内没读回审批单消失,结果不明,⛔ 不重点")


def verify(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Tapped (allow / deny): read back that the sheet is gone; allow also needs Muse to continue (generating / new chat content). Not tapped (skip / none): no side effects."""
    d = result.get("decision")
    detail = {"decision": d, "gone": result.get("gone"), "continued": result.get("continued")}
    if d in ("skip", "none"):
        return True, detail
    ok = bool(result.get("gone")) and (d == "deny" or bool(result.get("continued")))
    return ok, detail
