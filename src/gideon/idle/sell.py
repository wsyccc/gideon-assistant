# -*- coding: utf-8 -*-
"""One-message selling (design: docs/design/idle-chat-sell.md): the owner sends photos + one sentence in the Elsa DM
(e.g. "帮我把这个手机在 marketplace 上卖掉 卖 800 加币" — sell this phone on Marketplace for 800 CAD) -> register an item (status chatting), store photos locally on the server, write an English listing ->
send a **full preview** in the chat (title / price / full description / category / condition / pickup / photos in order / destination = everything Muse will publish, with a version number) ->
the owner comments in natural language -> revise -> send the full preview again, looping -> only an **explicit approval** ("发吧 / 没问题 / 可以发" …, go ahead / fine / can post) freezes that version and hands it to Muse.

All criteria are code:
- Approval (`classify`): the whole message must be an approval phrase; edit words / numbers = revision; "好 / 行 / 可以 / 嗯" (ok / fine / sure / mm) = vague -> ask back, never approval;
  approval is bound to a version: the latest preview must have been sent (message_id present) with an unchanged content fingerprint; replying to an old preview -> refused, pointing to the latest.
- Prices only from numbers stated in the owner's words (`parse_price`, extracted by code; a price the model gives during revision must appear in the comment text); no price -> the scheduled job researches one.
- Copy and pickup defaults are checked by code. Exceptions explicitly requested by the owner in a revision are verified against the original words and recorded.
- On approval draft.chat.approved records version + fingerprint; publish.start compares the fingerprint again and never publishes on mismatch.
- A Muse review with changes / unclear answer -> back to chatting with a new preview (Muse's changes written into the new version and highlighted); publishing only after the owner approves again (`back_to_chat`).

Chinese text in this module is product I/O by design: intent / price / approval parsers for the owner's Chinese messages,
replies and previews sent to the owner, and Chinese model prompts. Prompts and listing text for Muse / Marketplace are English.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..agents.runner import AgentTask, run_agent
from . import scrub as S
from .store import Conflict, IdleError, Store

OWNER = "alex"
MAX_PHOTOS = 10
INBOX_TTL = 30 * 60          # photos first, words later: how long photos wait in the inbox (seconds)
MAX_IMG_BYTES = 20_000_000
TITLE_MAX = 100
CATEGORIES = ("Electronics", "Cell Phones & Accessories", "Computers & Tablets", "Video Games & Consoles", "Cameras",
              "Home Goods", "Furniture", "Household Appliances", "Kitchen & Dining", "Tools", "Garden & Outdoor",
              "Toys & Games", "Baby & Kids", "Sporting Goods", "Bicycles", "Musical Instruments",
              "Clothing & Accessories", "Bags & Luggage", "Books, Movies & Music", "Office Supplies", "Pet Supplies",
              "Health & Beauty", "Auto Parts", "Other")
CONDITIONS = ("New", "Used - Like New", "Used - Good", "Used - Fair")
TARGET = "Facebook Marketplace(由 Muse 在 MI 6 的 Meta AI App 里发)"

# ---------------- code criteria (pure functions) ----------------

SELL_RE = re.compile(r"卖掉|卖了它|帮我卖|帮忙卖|代卖|出掉|上架|挂(?:到|上|在).{0,15}(?:marketplace|facebook|\bfb\b|脸书)|"
                     r"(?:发|放)到.{0,6}(?:marketplace|facebook|脸书)|(?:marketplace|facebook|脸书)\s*上?(?:卖|出)", re.I)
QUESTION_RE = re.compile(r"[??]\s*$|吗\s*$|没有?\s*$|了没|怎么样|多少钱|能卖多少|值多少")
_CUR_CAD = r"加币|加元|加幣|cad"                 # CAD stated explicitly
_CUR_AMBIG = r"刀|块|塊|dollars?|bucks"            # colloquial "刀 / 块" (bucks) / "dollars": treated as CAD only if no other currency is mentioned
_CUR_NO = r"人民币|rmb|美元|美金|usd|us\$"
# Between the floor keyword and the amount: after a colon / currency, whitespace or newlines are allowed ("底价：\nC$725"); otherwise at most 12 non-digit chars
# ("底价改成 C$10", floor to C$10; with only 4 it wasn't recognized and C$10 was taken as the public price), but never across commas / periods ("底价不变，标价改20块", floor unchanged, list price 20: 20 is the list price)
# or placeholder brackets (when masked twice, never skip past "[数额已隐藏]" (amount hidden) and eat the following public price). Parsing, routing masks and revision-prompt masks share this one definition.
_FLOOR_HEAD = r"(?:底价|最低|最少|不低于)(?:[:：]?\s*(?:c\$|ca\$|\$)?\s*|[^\d\n。;；,，、\[\]]{0,12}?)"
FLOOR_RE = re.compile(_FLOOR_HEAD + r"(\d+(?:\.\d+)?)", re.I)
_FLOOR_HIDE_RE = re.compile("(" + _FLOOR_HEAD + r")\d+(?:[,，]\d{3})*(?:\.\d+)?", re.I)
FLOOR_HIDDEN = "[数额已隐藏]"


def hide_floor(text: str) -> str:
    """Hide only the floor amount, keeping the "floor" intent ("底价10块" floor 10 -> "底价[数额已隐藏]块"); masking again is a no-op."""
    return _FLOOR_HIDE_RE.sub(lambda m: m.group(1) + FLOOR_HIDDEN, str(text or ""))
_CAD_RES = (           # CAD stated explicitly
    re.compile(r"(?:c\$|ca\$|cad\s*\$?)\s*(\d+(?:\.\d+)?)", re.I),
    re.compile(rf"(\d+(?:\.\d+)?)\s*(?:{_CUR_CAD})", re.I),
)
_PRICE_RES = (         # no currency (`$` / "卖 N" / "800 刀", sell N / 800 bucks): first exclude explicit non-CAD
    re.compile(rf"(\d+(?:\.\d+)?)\s*(?:{_CUR_AMBIG})", re.I),
    re.compile(r"(?<![a-z])\$\s*(\d+(?:\.\d+)?)(?!\s*(?:usd|us|美元|美金|rmb|人民币))", re.I),
    re.compile(r"(?:卖|价格?|价钱|标价|售价|要价)\s*(?:是|为|改成|改为|改到|改|定|到|成)?\s*(\d+(?:\.\d+)?)"
               r"(?!\s*(?:\d|张|个|年|月|日|号|g|gb|tb|寸|%|人民币|rmb|美元|美金|usd))", re.I),
    # "降到 780" / "改780" / "改成 780 吧" (drop to / change to / make it 780): a bare number right after a price-change verb (specs / serials / model suffixes still excluded)
    re.compile(r"(?:降到|降价到|涨到|调到|调成|改到|改成|改为|改|定为|定成)\s*(\d+(?:\.\d+)?)"
               r"(?!\s*(?:\d|\.|张|个|年|月|日|号|点|款|代|版|色|位|岁|天|周|小时|英寸|寸|行|句|段|字|条|项|处|遍|次|倍|折|%|人民币|rmb|美元|美金|usd|[a-z]))", re.I),
)
_INTENT_RES = (
    re.compile(r"(?:我觉得|我想|我倾向(?:于)?)\s*(?:卖|定)?\s*\$?\s*(\d+(?:\.\d+)?)"
               r"(?=\s*(?:$|[?？,，;；。!！]|加币|加元|CAD\b|刀|块|左右|上下|吧|就行))", re.I),
    re.compile(r"(?:^|[。；;!?？!！\n]|(?:价格?|标价|售价|卖)\s*)\s*\$?(\d+(?:\.\d+)?)"
               r"\s*(?:[?？]|左右|上下)(?![a-z\d])", re.I),
)
_RESEARCH_RE = re.compile(r"(?:看|查|调研|比较|参考)[^。！？!?]{0,20}(?:定价|价格|行情|能卖多少|能卖多贵|卖多少)", re.I)

# Prices in negated context ("不要改成 780", "别降到 780", "价格别改成 780 刀": don't make it / drop to / change the price to 780): carve the whole span out before extracting (never take 780 as the new price)
_NUM_CUR = (r"(?:c\$|ca\$|cad\s*\$?|\$)?\s*\d+(?:\.\d+)?"
            r"(?:\s*(?:加币|加元|加幣|cad|刀|块|塊|dollars?|bucks))?")
NEG_PRICE_RE = re.compile(   # "不要改成 780 或 800 加币" (don't make it 780 or C$800): carve out all coordinated numbers together (carving only the first would take 800 as the new price)
    r"(?:不要|不用|不必|无需|不需要|没必要|别|勿|不)(?:再|给我|帮我)?把?(?:价格?|价钱|标价|售价)?"
    rf"(?:\s*从\s*{_NUM_CUR}\s*)?"            # "不要把价格从 800 改成 780" (don't change the price from 800 to 780)
    r"(?:降价到|降到|涨到|调到|调成|改到|改成|改为|定为|定成|改|降|涨|调|定|卖|标|我觉得)?\s*"
    rf"{_NUM_CUR}(?:\s*(?:或者?|或是|还是|和|跟|、|/)\s*{_NUM_CUR})*", re.I)

APPROVE_RE = re.compile(
    r"^(?:(?:好的?|行|ok|okay|嗯+|可以)[啊呀吧了]?)?"
    r"(?:没问题(?:了|的)?(?:发吧|可以发了?|发出去吧?)?|发吧|发了吧|可以发(?:了|吧|布)?|发出去吧?|发布吧?|就这样发(?:吧|出去吧?)?|"
    r"同意(?:发布|发)?|确认发布|按这个发吧?|照这个发吧?|postit|goahead|lgtm)"
    r"(?:吧|了|啊|呀|哈|嗯)?$", re.I)
VAGUE_RE = re.compile(r"^(?:好|好的|好吧|行|行吧|嗯+|哦+|ok|okay|可以|可以吧|还行|不错|挺好|挺好的|差不多|差不多吧|看着可以|"
                      r"看起来不错|还可以|凑合|大概吧|应该行|应该可以|都行|随便|你看着办|就这样|就这样吧|👍|👌)$", re.I)
HOLD_RE = re.compile(r"先别发|别发|不要发|先不发|暂时不发|等等|等一下|等会|再想想|先等|hold", re.I)
CANCEL_RE = re.compile(r"不卖了|别卖了|取消代卖|撤销代卖|不用卖了|撤了吧|算了不卖", re.I)
EDIT_RE = re.compile(r"改|换|加|添|补|删|去掉|拿掉|别写|不要写|写上|标题|价格|价钱|描述|文案|照片|图|分类|类别|成色|取货|"
                     r"便宜|贵|降|涨|英文|简短|详细|title|price|description|photo|pick\s*up|底价|第.张|"
                     # numbers only next to price / currency words ("改价 780" price 780, "780 加币" C$780, "$780"); bare numbers (e.g. inside a forum name) never count as revisions
                     r"(?:价|元|加币|加元|加幣|刀|块|塊|\$|cad)\s*\d|\d\s*(?:元|加币|加元|加幣|刀|块|塊|cad|bucks?\b|dollars?\b)", re.I)
# Messages not replying to a preview count as selling feedback only when clearly addressing the item being finalized (`addressed`):
# other topics (deals / school / calendar …) always fall through to the normal Elsa flow; item id / name / pointer words / listing field names / short messages count as addressing it
OFFTOPIC_RE = re.compile(r"撸毛|羊毛|信用卡|商白|个白|白金卡|amex|美卡|星球|论坛|积分|里程|返现|报销|开卡|"
                         r"学校|放学|上学|老师|作业|校历|klasso|日历|日程|提醒我|课|假期|航班|机票|酒店|天气|股票|定投|基金|排期", re.I)
_THIS_RE = re.compile(r"这件|那件|这个东西|那个东西")                                          # refers to this item (also accepted for cancellation)
_POINTER_RE = re.compile(r"代卖|广告|预览|listing|marketplace", re.I)   # generic selling words: checked before topic words, but never accepted for cancellation ("撤掉车位广告", take down the parking-spot ad, names another item)
_FIELDS = r"(?:标题|描述|文案|底价|标价|售价|成色|取货)"
_FIELD_RE = re.compile(_FIELDS + r"|第.张", re.I)                       # listing field names: only after topic words
# Field name + edit verb ("标题里加一句适合学校用", add "good for school" to the title): editing this item, checked before topic words; questions ("学校通知的标题是什么", what is the school notice's title) don't count
_FIELD_EDIT_RE = re.compile(rf"{_FIELDS}[^。？?]{{0,6}}(?:改|加|删|换|写|去掉|缩短|简短)|(?:改|加|删|换|写|去掉)[^。？?]{{0,6}}{_FIELDS}")
ADDRESSED_MAX = 15       # short messages (after removing punctuation) up to this length ("发吧" go ahead, "改价 780 然后发吧" price 780 then post) address this item by default
_ASKISH_RE = re.compile(r"[?？]|吗|怎么|怎样|如何|什么|哪|为啥|为什么|能不能|有没有")
PHOTO_EDIT_RE = re.compile(r"照片|图|张|photo|pic", re.I)
ADD_PHOTO_RE = re.compile(r"(?:加|添|补|附)(?:上|进|进去)?.{0,6}(?:照片|图|张)", re.I)
_STRIP_RE = re.compile(r"[\s。!！.,，~～、;；:：?？\"'“”‘’()()【】\[\]…—\-]+")
#: Quote / question markers: "“发吧”" / "可以发布？" (may I post?) quote or ask, never the owner's own publish authorization; shared by the model path and the degraded path
QUOTE_OR_ASK = "\"'“”‘’「」『』《》?？"
_QUOTE_OR_ASK_RE = re.compile(f"[{re.escape(QUOTE_OR_ASK)}]")


def norm(text: str) -> str:
    return _STRIP_RE.sub("", str(text or "")).lower()


def is_sell_request(text: str) -> bool:
    """A selling request: has an action word like "卖掉 / 帮我卖 / 上架 / 挂到 marketplace …" (sell / list it) and isn't a question ("上架了吗" is it listed, "能卖多少" what will it fetch)."""
    t = str(text or "").strip()
    if re.search(r"(?:了吗|了没|已经.{0,20}[吗么]|能卖多少|值多少)[?？\s]*$", t):
        return False
    return bool(SELL_RE.search(t)) and (not QUESTION_RE.search(t) or
                                      (bool(re.search(r"[?？]\s*$", t)) and parse_price(t)[0] is not None))


_THOUSANDS_RE = re.compile(r"(?<=\d)[,，](?=\d{3}(?!\d))")


def parse_floor(text: str) -> float | None:
    m = FLOOR_RE.search(_THOUSANDS_RE.sub("", text or ""))     # "底价 1,200" = 1200, never truncated to 1
    return float(m.group(1)) if m else None


def _price_text(text: str) -> str:
    return NEG_PRICE_RE.sub(" ", FLOOR_RE.sub(" ", str(text or "").replace(",", "")))


def _intent_prices(text: str):
    for rx in _INTENT_RES:
        for m in rx.finditer(text):
            if not re.match(r"\s*(?:左右|上下)?(?:的)?\s*(?:字符|个字|字数|字|寸|厘米|公分|张|号|characters?\b|letters?\b|inches\b|gb\b)",
                            text[m.end(1):], re.I):
                yield float(m[1])


def _pricing_request(text: str) -> tuple[float | None, str, str, bool]:
    price, why = parse_price(text)
    compare = bool(_RESEARCH_RE.search(text))
    intent = price is not None and (compare or price in _intent_prices(_price_text(text)))
    note = f"你的意向价 C${_money(price)}。原话：{text}" if intent else ""
    return price, why, note, compare


def parse_price(text: str) -> tuple[float | None, str]:
    """-> (list price CAD, problem). The floor span and negated prices ("不要改成 780", don't make it 780) are carved out first; only RMB / USD stated -> (None, problem) (listings are CAD only; never convert on the owner's behalf).
    No price -> (None, "")."""
    t = _price_text(text)
    noncad = re.search(_CUR_NO, t, re.I)     # another currency appears: bare `$` / "刀" / "块" / "卖 N" aren't accepted; ask for CAD
    for rxs in (_CAD_RES, () if noncad else _PRICE_RES):
        for rx in rxs:
            m = rx.search(t)
            if m:
                v = float(m.group(1))
                return (v, "") if v > 0 else (None, "价格要大于 0")
    if not noncad:
        v = next(_intent_prices(t), None)
        if v is not None:
            return (v, "") if v > 0 else (None, "价格要大于 0")
    if noncad and re.search(r"\d", t):
        return None, "价格写的不是加币,Marketplace 上按加币标价:请直接说卖多少加币"
    return None, ""


def _name_bits(name: str) -> set[str]:
    """Name fragments usable to recognize "talking about this item": adjacent Chinese character pairs ("夹式灯座" clip-on lamp holder -> "灯座" …), English words with >= 3 letters."""
    n = str(name or "").lower()
    bits = set(re.findall(r"[a-z][a-z0-9-]{2,}", n))
    for run in re.findall(r"[\u4e00-\u9fff]+", n):
        bits.update(run[i:i + 2] for i in range(len(run) - 1))
    return {b for b in bits if not OFFTOPIC_RE.search(b)}    # for an item like "学校书包" (school bag), the fragment "学校" (school) must not make every school message address it


def _names_it(text: str, rows: list[dict], *, strict: bool = False) -> bool:
    """Explicitly names this item: id / full name / name fragment / "this one"; strict=False also accepts generic selling words ("代卖 / 广告 / 预览" …, resale / ad / preview). Cancellation uses strict."""
    t = str(text or "")
    low = t.lower()
    return (any(r["id"].lower() in low or (str(r.get("name") or "").strip() and str(r["name"]).strip().lower() in low)
                or any(b in low for b in _name_bits(r.get("name") or "")) for r in rows)
            or bool(_THIS_RE.search(t)) or (not strict and bool(_POINTER_RE.search(t))))


def addressed(text: str, rows: list[dict]) -> bool:
    """Whether a message not replying to a preview addresses the item being finalized. Mentions id / name fragment / "this one" -> yes; another topic (deals / school / calendar …) -> no;
    listing field names -> yes; short messages up to ADDRESSED_MAX chars without punctuation ("发吧", "改价 780") -> yes,
    but short questions over 8 chars (like "明天学校放假吗", is school off tomorrow) don't count; everything else (long messages, long questions) -> no."""
    t = str(text or "")
    if _names_it(t, rows) or (_FIELD_EDIT_RE.search(t) and not _ASKISH_RE.search(t)):
        return True
    if OFFTOPIC_RE.search(t):
        return False
    if _FIELD_RE.search(t):
        return True
    n = len(norm(t))
    return n <= ADDRESSED_MAX and not (n > 8 and _ASKISH_RE.search(t))


def classify(text: str) -> str:
    """One owner message during finalization -> cancel / hold / approve / edit / vague / other. Order = priority:
    "改价 780 然后发吧" = edit (content changes; see the new preview first); "好 / 可以" (ok / sure) = vague (never approval)."""
    t = norm(text)
    if not t:
        return "other"
    if CANCEL_RE.search(t):
        return "cancel"
    if HOLD_RE.search(t):
        return "hold"
    if APPROVE_RE.match(t) or APPROVE_RE.match(_QUOTE_OR_ASK_RE.sub("", t)):
        # The degraded classifier strips quotes / question marks first: if the original has them it quotes or asks, so ask back once and never freeze the draft for Muse
        return "vague" if _QUOTE_OR_ASK_RE.search(str(text)) else "approve"
    if EDIT_RE.search(t) or _RESEARCH_RE.search(text) or parse_price(text) != (None, ""):   # "卖 800", "卖 0", "卖 800 美元" (sell for 800 / 0 / US$800)
        return "edit"
    if VAGUE_RE.match(t):
        return "vague"
    return "other"


def listing_of(d: dict) -> dict:
    """Draft -> everything Muse will publish (incl. pickup line) + photo order."""
    from .publish import copy_of
    return {**copy_of(d), "photos": [Path(p).name for p in ((d.get("chat") or {}).get("photos") or [])]}


def fingerprint(d: dict) -> str:
    """Fingerprint of what will be published (title / price / description / category / condition / photo order): recorded on approval, compared before publishing."""
    return hashlib.sha256(json.dumps(listing_of(d), ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def _money(v) -> str:
    return f"{float(v):g}"


def approve_problem(it: dict) -> str:
    """Whether this version can go to Muse (ignoring whether the preview was sent): empty = OK."""
    from .publish import copy_problem
    d = it.get("draft") or {}
    if (d.get("chat") or {}).get("todo"):
        return "文案 / 价格还没准备好"
    if not ((d.get("chat") or {}).get("photos")):
        return "没有照片(Marketplace 至少要 1 张)"
    if not str(d.get("title") or "").strip():
        return "还没有标题"
    if d.get("pickup_en") and d["pickup_en"] != S.pickup_line(d):
        return "取货配置已更新，请等新版预览"
    return copy_problem(listing_of(d), draft=d)


def preview_text(it: dict) -> str:
    """Full preview text (assembled by code, never passed through a model / rewriting outlet): lists everything Muse will publish, with a version number. Photos are attached afterwards in order."""
    d = it.get("draft") or {}
    c, ch = listing_of(d), d.get("chat") or {}
    price = f"C${_money(c['price_cad'])}" if isinstance(c.get("price_cad"), (int, float)) else "(还没定 —— 告诉我卖多少加币)"
    floor = it.get("floor_cad")
    v = ch.get("version", 1)
    lines = [f"【代卖预览 v{v}】{it['name']}({it['id']})",
             "下面就是 Muse 会发出去的全部内容:",
             f"发到:{TARGET}",
             f"标题:{c['title']}",
             f"价格:{price}",
             f"分类:{c['category']}",
             f"成色:{c['condition']}",
             f"取货:{d.get('pickup_en') or S.pickup_line(d)}",
             "描述(全文):", c["description"],
             f"照片:{len(c['photos'])} 张,按下面的顺序 1–{len(c['photos'])}",
             f"底价:{'C$' + _money(floor) if floor is not None else '未设'}〔仅你可见,不进广告、不告诉 Muse〕"]
    if ch.get("price_note"):
        lines.append(ch["price_note"])
    if (market := ch.get("price_research")) is not None:
        p, basis = market.get("price_cad"), market.get("basis", "")
        label = "调研建议价" if market.get("sets_price") else "调研参考价"
        lines.append((f"{label} C${_money(p)}" if p else "调研没有查到可信的参考价") + (f"（{basis}）" if basis else "。"))
    if ch.get("muse_note"):
        lines += ["", "Muse 审稿的意见(⛔ 还没发,你同意这一版才发):", ch["muse_note"]]
    problem = approve_problem(it)
    lines += ["", "要改直接说(如「价格改 780」「标题加上 128GB」「去掉第 2 张」);"
                  f"同意就回「发吧」或「没问题」,我才把 v{v} 交给 Muse 发。"
              + (f"\n⚠️ 现在还不能发:{problem}" if problem else "")]
    return S.hide_deal_pickup("\n".join(lines))


# ---------------- inbox (photos first) ----------------

@dataclass
class Inbox:
    """Photos first, words later: images the owner sends in the DM are recorded here first (state file, written by a single-threaded worker pool); the next selling message in the same DM takes them."""
    path: Path
    now: Callable[[], float] = time.time

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save(self, d: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def put(self, who: str, images: list[dict]) -> int:
        d = self._load()
        cut = self.now() - INBOX_TTL
        cur = [x for x in d.get(who, []) if x.get("ts", 0) >= cut]
        seen = {(x["mid"], x["key"]) for x in cur}
        cur += [{**x, "ts": self.now()} for x in images if (x["mid"], x["key"]) not in seen]
        d[who] = cur[-MAX_PHOTOS:]
        self._save(d)
        return len(d[who])

    def peek(self, who: str) -> list[dict]:
        cut = self.now() - INBOX_TTL
        return [x for x in self._load().get(who, []) if x.get("ts", 0) >= cut]

    def take(self, who: str) -> list[dict]:
        got = self.peek(who)
        d = self._load()
        if d.pop(who, None) is not None:
            self._save(d)
        return got


# ---------------- model writes / revises copy (via runner; output validated by code) ----------------

def _clean(d: dict, family_names: tuple[str, ...], *, comment="", old=None) -> dict | str:
    """Model output -> draft fields; invalid -> reason string."""
    from .publish import ascii_text
    out, overrides = {}, []
    for k in ("title", "description_en"):
        v = d.get(k) or (old or {}).get(k)
        if not isinstance(v, str) or not v.strip():
            return f"缺 {k}"
        if re.search(r"GIDEONPRIVATE\d+TOKEN", v, re.I):
            return f"{k} 的原文占位符无法恢复"
        a = ascii_text(v.strip())
        cleaned = a[:TITLE_MAX] if a is not None and k == "title" else a
        hits = [("缺失信息", value) for value in S.missing_information(v)]
        hits += S.findings(cleaned or v, family_names)
        found = _overrides(old or {}, k, hits, comment)
        if isinstance(found, str):
            return found
        overrides.extend(found)
        if a is None:
            return f"{k} 有英文以外的字符"
        out[k] = cleaned
    cat, cond = str(d.get("category") or ""), str(d.get("condition") or "")
    out["category"] = next((x for x in CATEGORIES if x.lower() == cat.strip().lower()), "Other")
    out["condition"] = next((x for x in CONDITIONS if x.lower() == cond.strip().lower()), "Used - Good")
    out["name_zh"] = str(d.get("name_zh") or "").strip()[:40]
    if old is not None:
        out["overrides"] = overrides
    return out


def compose(said: str, photos: list[str], *, runner=run_agent, family_names: tuple[str, ...] = ()) -> dict:
    """Photos + the owner's words -> {name_zh, title, description_en, category, condition}. Raises IdleError on failure (caller keeps it todo for the next round)."""
    prompt = (
        "你在帮 Alex 写一条 Facebook Marketplace(加拿大)二手出售广告。看附图,结合 Alex 的原话:\n"
        f"「{S.hide_deal_pickup(said, '')}」\n"
        '只输出 JSON:{"name_zh":"物品中文简称(≤12字)","title":"英文标题,≤90字符",'
        '"description_en":"简洁的英文广告正文",'
        f'"category":"从这些里选一个:{" / ".join(CATEGORIES)}","condition":"从这些里选一个:{" / ".join(CONDITIONS)}"}}。\n'
        + S.COPY_STYLE + " 不写价格(价格由系统填)、地址 / 电话 / 邮箱 / 人名 / 取货地点(取货句由系统加)。"
        "全部用英文半角字符(no emoji, no curly quotes)。")
    res = runner(AgentTask(name="idle-sell-compose", prompt=prompt, expect="json",
                           required_keys=("title", "description_en", "category", "condition"),
                           images=tuple(photos[:4]), timeout_sec=300, priority="interactive"))
    if not res.ok or not isinstance(res.data, dict):
        raise IdleError("文案没写出来(模型都不可用)")
    out = _clean(res.data, family_names)
    if isinstance(out, str):
        raise IdleError(out)
    return out


def _price_val(v: float):
    return int(v) if float(v) == int(float(v)) else round(float(v), 2)


PRICE_ONLY_RE = re.compile(r"^(?:价格|价钱|标价|售价|卖)?(?:我觉得|我想|改价|改成|改为|改到|调到|降到|涨到|定为|改|定|就)?"
                           r"(?:c\$|ca\$|\$)?\d+(?:\.\d+)?(?:加币|加元|刀|块|cad)?(?:左右|上下)?(?:吧|了|就行|就好)?$", re.I)
_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
DROP_RE = re.compile(r"(?:去掉|删掉|删除|删了|拿掉|不要)\s*第\s*([一二两三四五六七八九十\d]+)\s*张(?:照片|图)?")
_PICKUP_EDIT = re.compile(r"pick\s*up|取货|面交|自提", re.I)
_TITLE_EDIT = re.compile(r"标题|title", re.I)
_DESCRIPTION_EDIT = re.compile(r"描述|description|正文|文案|(?:写|注明|加|留).{0,6}(?:电话|邮箱|联系方式)", re.I)
_NEGATE_COPY = re.compile(r"不要|不能|不可|禁止|别写|别用|不写|不在|不是在|去掉|删|移除|do not|don't|remove|instead of|\bnot\b", re.I)
_TRAILING_NEGATION = re.compile(r"不要|不能|不可|禁止|别写|别用|不写|请勿|do not|don't|remove", re.I)
_STYLE_EDIT = re.compile(r"长一点|详细(?:一点|些)|不要太短|写长|多写|夸张(?:一点|些)")
_OTHER_EDIT = re.compile(r"标题|title|描述|description|分类|成色|价格|价钱|底价|照片|文案|电话|邮箱", re.I)


def _owner_literal(comment: str, field: str, value: str) -> bool:
    ask = {"pickup": _PICKUP_EDIT, "title": _TITLE_EDIT, "description_en": _DESCRIPTION_EDIT}[field]
    for clause in re.split(r"[;\n。；!?？！]", comment):
        if not S.contains(clause, value):
            continue
        before, after = S.literal(clause).split(S.literal(value), 1)
        if not ask.search(before):
            continue
        if field == "description_en" and _TITLE_EDIT.search(before):
            last_title = list(_TITLE_EDIT.finditer(before))[-1]
            if not _DESCRIPTION_EDIT.search(before, last_title.end()):
                continue
        if field == "title" and _DESCRIPTION_EDIT.search(before):
            last_desc = list(_DESCRIPTION_EDIT.finditer(before))[-1]
            if not _TITLE_EDIT.search(before, last_desc.end()):
                continue
        if (not _NEGATE_COPY.search(before) and not _TRAILING_NEGATION.search(after)
                and not re.search(r"举例|例如|买家说|他说|她说", before)):
            return True
    return False


def _overrides(d: dict, field: str, hits: list[tuple[str, str]], comment: str) -> list[dict] | str:
    """Allows equivalent evidence already in the field, or a new value explicitly requested by the owner this time and given verbatim."""
    saved = (d.get("chat") or {}).get("overrides") or []
    out = []
    for rule, value in dict.fromkeys(hits):
        if rule == S.DEAL_PICKUP:
            return "成交地址只在同意约见后私发给指定买家"
        prior = next((o for o in saved if o["field"] == field and o["rule"] == rule
                      and S.literal(o["value"]) == S.literal(value) and _owner_literal(o["said"], field, value)), None)
        if prior:
            out.append(prior)
        elif _owner_literal(comment, field, value):
            out.append({"field": field, "rule": rule, "value": value, "said": comment})
        else:
            return "文案含缺失信息占位词" if rule == "缺失信息" else f"{field} 没过隐私闸（{rule}没有出现在你的明确要求里）"
    return out


def copy_allowed(draft: dict, field: str, text: str) -> set[tuple[str, str]]:
    """Exceptions follow the original text of reviewed fields and can't carry over to fields Muse rewrote."""
    return {(o["rule"], S.literal(o["value"])) for o in (draft.get("chat") or {}).get("overrides", [])
            if o["field"] == field and _owner_literal(o["said"], field, o["value"]) and S.contains(text, o["value"])}


def _pickup_change(d: dict, comment: str, proposed="") -> dict:
    addr = proposed.strip() if isinstance(proposed, str) else ""
    if not addr:
        matches = list(S.PATTERNS["门牌街道"].finditer(comment))
        if len(matches) > 1 and not re.search(r"改[到成]|换[到成]|移到|\bto\b", comment[matches[-2].end():matches[-1].start()], re.I):
            raise IdleError("这次没改取货地点：请只写要换成的那个地址。")
        match = matches[-1] if matches else None
        if match:
            city = re.match(r"[\s,]+[a-zA-Z]+(?:[ -][a-zA-Z]+){0,2}", comment[match.end():])
            addr = match.group() + (city.group() if city else "")
    if not _owner_literal(comment, "pickup", addr):
        raise IdleError("这次没改取货地点：请在同一句写明要用的取货地址。")
    if not addr.isascii() or len(addr) > 160:
        raise IdleError("这次没改取货地点：请给我 160 字符以内的英文取货地址，方便 Muse 原样填写。")
    new = {**d}
    public = S.public_pickup()
    if S.same_address(addr, public) or S.same_address(addr, public.split(",", 1)[0]):
        new.pop("pickup_override", None)
        addr = public
    else:
        new["pickup_override"] = addr
    got = _overrides(d, "pickup", S.findings(addr), comment)
    if isinstance(got, str):
        raise IdleError(got)
    ch = new["chat"]
    kept = [o for o in ch.get("overrides", []) if o["field"] != "pickup"]
    return {**new, **S.pickup_fields(new), "chat": {**ch, "overrides": [*kept, *got]}}


def drop_only(comment: str, n: int) -> list[int] | None:
    """Photo-only removals like "去掉第 2 张" (drop photo 2) -> indexes to remove (parsed by code, no model); other requests in the message / index out of range -> None."""
    idx = [int(x) if x.isdigit() else _CN_NUM.get(x, 0) for x in DROP_RE.findall(comment or "")]
    rest = norm(DROP_RE.sub("", comment or "")).strip("和还再把也")
    if not idx or rest or not all(1 <= i <= n for i in idx) or len(set(idx)) >= n:
        return None
    return sorted(set(idx))


FLOOR_ONLY_RE = re.compile(
    r"(?:把)?(?:底价|最低价)(?:就|是|改成|改为|改到|调到|降到|涨到|设为|设成|设到|定为|定成|定在|设|定|改|调)?"
    r"(?:c\$|ca\$|\$)?\d+(?:\.\d+)?(?:加币|加元|刀|块|cad)?(?:吧|了|就行|就好|好了)?", re.I)
_ASK_RE = re.compile(r"[?？]|吗|么|呢")
_PRICE_WORD_RE = re.compile(r"价|卖|改|调|降|涨|定")
_NEG_NUM_RE = re.compile(r"[-−－负]\s*(?:c\$|ca\$|\$|cad)?\s*\d", re.I)


def _plain(t: str) -> bool:
    """Preconditions for a code fallback on the whole message: not a question, no quotes (quoting / reporting), no negative numbers, no other currency."""
    return not (_QUOTE_OR_ASK_RE.search(t) or _ASK_RE.search(t) or _NEG_NUM_RE.search(t) or re.search(_CUR_NO, t, re.I))


def _same_number(t: str, value: float | None) -> bool:
    """The message may contain only one number (thousands separators count as one), equal to what the parser actually extracts ("价格改成1，200加币", C$1，200 with a full-width comma, parses 200 -> no fallback);
    never let the check and the write see different numbers."""
    nums = re.findall(r"\d+(?:\.\d+)?", _THOUSANDS_RE.sub("", t))      # never use norm here: it also strips decimal points
    return value is not None and len(nums) == 1 and float(nums[0]) == float(value)


def floor_only(text: str) -> bool:
    """The message is only about the floor ("底价10块", "底价改成 10": floor 10): code changes the floor directly, never via model revision;
    questions / quotes / negatives / another currency / other requests / parsed number not matching the words -> False (left to the model and revise)."""
    t = str(text or "")
    return _plain(t) and bool(FLOOR_ONLY_RE.fullmatch(norm(t))) and _same_number(t, parse_floor(t))


def code_action(text: str, n_photos: int) -> str | None:
    """Revisions code can recognize reliably in a preview thread: floor-only / price-only -> idle_edit; delete photo N only -> idle_drop;
    anything else (questions, title / description edits, multiple intents) -> None, for the model. The bot uses this as a fallback only when the model chose no selling action."""
    t = str(text or "")
    if not _plain(t):
        return None
    if floor_only(t):
        return "idle_edit"
    if _PRICE_WORD_RE.search(t) and PRICE_ONLY_RE.match(norm(t)) and _same_number(t, parse_price(t)[0]):
        return "idle_edit"
    if drop_only(t, n_photos):
        return "idle_drop"
    return None


def _private_revision_values(d: dict, comment: str, family_names: tuple[str, ...]) -> dict[str, str]:
    """Keep literals as placeholders so the runner can rewrite the surrounding copy; code restores them before verification."""
    values = {v for _, v in S.findings(comment, family_names)}
    for key in ("title", "description_en"):
        values.update(v for _, v in S.findings(str(d.get(key) or ""), family_names))
    return {f"GIDEONPRIVATE{i}TOKEN": v for i, v in enumerate(sorted(values, key=lambda x: (-len(x), x)), 1)}


def revise(it: dict, comment: str, *, runner=run_agent, family_names: tuple[str, ...] = ()) -> tuple[dict, list[str]]:
    """Revise per the owner's comment -> (new draft, what changed). Price / photo order verified by code; photo-only removals are done by code directly; raises IdleError on failure (draft unchanged)."""
    d = it.get("draft") or {}
    photos = list((d.get("chat") or {}).get("photos") or [])
    cp0, _ = parse_price(comment)
    pickup = bool(_PICKUP_EDIT.search(comment))
    if pickup and not _OTHER_EDIT.search(comment) and S.PATTERNS["门牌街道"].search(comment):
        new = _pickup_change(d, comment)
        if cp0 is not None:
            new["price_cad"] = _price_val(cp0)
        return new, changes(d, new)
    if cp0 is not None and PRICE_ONLY_RE.match(norm(comment)):     # price-only: code changes it directly, no model (works even with no model available)
        new = {**d, "price_cad": _price_val(cp0)}
        return new, changes(d, new)
    drop = drop_only(comment, len(photos))
    if drop:
        keep = [p for i, p in enumerate(photos, 1) if i not in drop]
        new = {**d, "images": [Path(p).name for p in keep], "chat": {**(d.get("chat") or {}), "photos": keep}}
        return new, changes(d, new)
    values = _private_revision_values(d, comment, family_names)

    def mask(text: str) -> str:
        for token, value in values.items():
            text = text.replace(value, token)
        return S.hide_deal_pickup(hide_floor(text), "")       # the floor never enters revision prompts, which may degrade to cloud models

    prompt = (
        "你在改一条 Facebook Marketplace 二手广告(英文)。当前这一版:\n"
        f"title: {mask(str(d.get('title') or ''))}\nprice_cad: {d.get('price_cad')}\ncategory: {d.get('category')}\ncondition: {d.get('condition')}\n"
        f"description_en: {mask(str(d.get('description_en') or ''))}\n照片 {len(photos)} 张,顺序 1..{len(photos)}。\n"
        f"Alex 的意见:「{mask(comment)}」\n"
        '只输出 JSON:{"title":"","description_en":"","category":"","condition":"","pickup":null,"photos":[照片序号]或null}。'
        f"没被要求改的原样保留;category 从 {' / '.join(CATEGORIES)} 里选;condition 从 {' / '.join(CONDITIONS)} 里选;"
        "价格由系统按 Alex 原话处理,你不用管;photos 只在意见要删 / 调顺序时给新顺序(用原序号),否则 null。"
        "取货地点只有 Alex 点名改时才在 pickup 填他原话里的地址。"
        "Alex 本次明确要求的覆盖写进对应字段,即使碰到默认隐私或文案规则;例外值必须逐字来自他的意见,不要自己补。"
        "GIDEONPRIVATE 开头的占位符代表原文，按意见保留或删掉，保留时原样输出，不猜原文。"
        "文案用英文半角字符。默认要求：" + S.COPY_STYLE)
    res = runner(AgentTask(name="idle-sell-revise", prompt=prompt, expect="json",
                           required_keys=("title", "description_en"), timeout_sec=300, priority="interactive"))
    if not res.ok or not isinstance(res.data, dict):
        raise IdleError("这次没改成(模型都不可用),预览没变,可以再说一次")
    data = dict(res.data)
    for key in ("title", "description_en", "pickup"):
        if isinstance(data.get(key), str):
            for token, value in values.items():
                data[key] = data[key].replace(token, value)
    base = {k: d.get(k) for k in ("category", "condition")}
    out = _clean({**base, **{k: v for k, v in data.items() if k in ("title", "description_en", "category", "condition") and v}},
                 family_names, comment=comment, old=d)
    if isinstance(out, str):
        raise IdleError(f"改后的文案不能用({out}),预览没变")
    out.pop("name_zh", None)
    prior = d["chat"].get("overrides", [])
    overrides = [o for o in prior if o["field"] not in ("title", "description_en")] + out.pop("overrides")
    if (style := _STYLE_EDIT.search(comment)) and (out.get("description_en") != d.get("description_en")
                                                  or out.get("title") != d.get("title")):
        overrides.append({"field": "style", "rule": "默认简短文案", "value": style.group(), "said": comment})
    new = {**d, **out, "chat": {**d["chat"], "overrides": overrides}}
    if pickup:
        new = _pickup_change(new, comment, data.get("pickup"))
    cp, _ = parse_price(comment)
    if cp is not None:            # price only as extracted by code from the owner's words; never adopt the model's price ("标题加 128GB,价格别改", add 128GB to the title, keep the price, would become 128)
        new["price_cad"] = _price_val(cp)
    order = res.data.get("photos")
    if order is not None and PHOTO_EDIT_RE.search(comment):
        try:
            idx = [int(i) for i in order]
        except (TypeError, ValueError):
            idx = []
        if idx and len(set(idx)) == len(idx) and all(1 <= i <= len(photos) for i in idx):
            new["chat"] = {**(new.get("chat") or {}), "photos": [photos[i - 1] for i in idx]}
            new["images"] = [Path(p).name for p in new["chat"]["photos"]]
    return new, changes(d, new)


def changes(old: dict, new: dict) -> list[str]:
    a, b = listing_of(old), listing_of(new)
    names = {"title": "标题", "price_cad": "价格", "description": "描述", "category": "分类", "condition": "成色", "photos": "照片"}
    changed = [names[k] for k in names if a.get(k) != b.get(k)]
    if new.get("pickup_en") != old.get("pickup_en"):
        changed.append("取货地点")
        if new.get("description_en") == old.get("description_en") and "描述" in changed:
            changed.remove("描述")
    return changed


def _unapplied(text: str, changed: list[str], *, price_confirmed: bool) -> list[str]:
    requests = {"标题": r"标题|title", "描述": r"描述|description", "照片": r"照片|photos?",
                "分类": r"分类|类别|category", "成色": r"成色|condition"}
    missing = []
    for clause in re.split(r"[，,；;。]", text):
        if not _NEGATE_COPY.search(clause):
            missing.extend(field for field, pattern in requests.items()
                           if field not in changed and re.search(pattern, clause, re.I))
    if re.search(r"价格(?:改|换|调|定)|改价|降价|涨价", text) and not price_confirmed:
        missing.append("价格")
    return list(dict.fromkeys(missing))


# ---------------- chat entry (called by the bot) ----------------

@dataclass
class Ctx:
    """Bot / scheduled-job dependencies: store, photo download fetch(mid, key) -> bytes, preview sending send_preview(it) -> message_id, model runner,
    inbox, local photo root (server), research(it) -> (list price CAD or None, basis) (research when no price is given; research=None = left to the scheduled job)."""
    store: Store
    fetch: Callable[[str, str], bytes]
    send_preview: Callable[[dict], str]
    inbox: Inbox
    photo_root: Path
    runner: Callable = run_agent
    research: Callable | None = None
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    family_names: tuple[str, ...] = ()
    log: list = field(default_factory=list)
    send_verified_preview: Callable[[dict], str] | None = None


class PreviewUnverified(Exception):
    """Feishu returned an ID, but the exact preview could not be read back."""


def active(store: Store) -> list[dict]:
    return [it for it in store.list("chatting") if ((it.get("draft") or {}).get("chat") or {}).get("owner") == OWNER]


def _target(store: Store, link_ids: tuple[str, ...]) -> tuple[dict | None, list[dict], int]:
    """-> (item addressed, all items being finalized, version the reply points to or 0). Replying to a preview -> that item (no longer being finalized -> version -1;
    replying to the current version's unread preview -> -2: never authorizes, says "preview not read back" and resends via `resend_unread`; unread old versions still return their version = old preview);
    otherwise exactly one item being finalized -> it; several -> None."""
    rows = active(store)
    link_ids = tuple(x for x in link_ids if x)
    if link_ids:                              # the replied preview may belong to an item already finalized / withdrawn: never fall back to guessing another item
        hits = {}
        for it in store.list():
            ch = (it.get("draft") or {}).get("chat") or {}
            if ch.get("owner") != OWNER:
                continue
            for p in ch.get("previews") or []:
                if p.get("mid") and p["mid"] in link_ids:
                    version = int(p.get("v", 0))
                    if not p.get("verified", True) and version == int(ch.get("version", 0) or 0):
                        version = -2
                    hits[p["mid"]] = (it, rows, version if it["status"] == "chatting" else -1)
        for link in link_ids:
            if link in hits:
                return hits[link]
    if len(rows) == 1:
        return rows[0], rows, 0
    return None, rows, 0


def _ext(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ""


def _download(ctx: Ctx, images: list[dict], dest: Path) -> list[str]:
    """Feishu originals -> local dest/NN.ext on the server (never via the NAS). Numbering continues after the highest existing index in the directory (no collisions with files left by deletions / reordering /
    failed DB writes). Download failure / too large / not an image -> IdleError; everything downloaded this time is deleted (nothing registered / added)."""
    dest.mkdir(parents=True, exist_ok=True)
    used = [int(m.group(1)) for f in dest.iterdir() if (m := re.match(r"(\d+)\.", f.name))]
    out: list[str] = []
    try:
        for i, x in enumerate(images[:MAX_PHOTOS], max(used, default=0) + 1):
            try:
                data = ctx.fetch(x["mid"], x["key"])
            except Exception as e:  # network / API errors: report honestly
                raise IdleError(f"第 {i} 张照片没下载下来({type(e).__name__})") from None
            ext = _ext(data or b"")
            if not ext or len(data) > MAX_IMG_BYTES:
                raise IdleError(f"第 {i} 张不是能用的图片(格式认不出或超过 20MB)")
            p = dest / f"{i:02d}{ext}"
            if p.exists():
                raise IdleError(f"{p.name} 已存在,没覆盖")
            p.write_bytes(data)
            out.append(str(p))
    except IdleError:
        for p in out:
            Path(p).unlink(missing_ok=True)
        raise
    return out


NO_PHOTO = "要代卖的话把照片一起发来(至少 1 张),再说一句卖多少,我写好英文广告先给你看完整预览。"
DUP_MARK = "\u2063"         # prefix (invisible char) of replies for dedup hits: callers then never clear the inbox


def start(ctx: Ctx, text: str, images: list[dict], who: dict) -> str:
    """A new item: download photos -> register chatting -> write copy -> send preview (if priced). -> reply to the owner (the preview itself is sent separately)."""
    price, why, note, compare = _pricing_request(text)
    if why:
        return f"⛔ {why}。照片我先留着(30 分钟内),再说一句就行。"
    srcs = [str(x) for x in (who.get("mids") or ()) if x]
    if srcs:                                 # the same message redelivered / batch rerun (merged batches include old messages) / reply unsent then restart: never register another item
        for r in ctx.store.list():
            ch0 = (r.get("draft") or {}).get("chat") or {}
            if ch0.get("download_failed") or not set(ch0.get("srcs") or ()) & set(srcs):
                continue                     # photos failed to download last time and it was withdrawn: allow the same message to start over
            if r["status"] == "chatting" and not ch0.get("photos"):
                # Process died after registering but before photos were written to the DB: withdraw that one (as a download failure) and start over
                ctx.store.transition(r["id"], "withdrawn", expect="chatting", expect_rev=r["rev"],
                                     draft={**r["draft"], "chat": {**ch0, "download_failed": True}})
                continue
            new_mids = [m for m in srcs if m not in _done(ch0)]
            extra = [p for m, p in zip(who.get("mids") or (), who.get("parts") or ()) if m in new_mids and str(p).strip()]
            pics = [x for x in images if str(x.get("mid")) in new_mids]
            if (extra or pics) and r["status"] == "chatting":   # new words / photos brought in by a batch rerun: treat as revision / added photos, never drop them
                # The new message id is recorded in edit_mids in the same DB write as the change: failed / conflicting / interrupted revisions aren't recorded, so redelivery can redo them
                out = _rerun(ctx, r, ";".join(extra), pics, new_mids)
                if pics and _failed(out):    # new photos not added (download failure / too many / conflict): they go to the inbox; saying "加上这几张" (add these) adds them
                    ctx.inbox.put(OWNER, pics)
                return DUP_MARK + out
            return DUP_MARK + f"这句已经登记过了({r['name']},{r['id']},现在是 {r['status']}),没再登记。"
    if not images:
        return NO_PHOTO
    floor = parse_floor(text)
    draft = {"title": "", "price_cad": _price_val(price) if price else None, "description_en": "",
             "category": "Other", "condition": "Used - Good", **S.pickup_fields(),
             "images": [], "chat": {"owner": OWNER, "open_id": who.get("open_id", ""), "srcs": srcs,
                                    "photo_srcs": [f"{x['mid']}:{x['key']}" for x in images[:MAX_PHOTOS]], "said": text[:500], "version": 0,
                                    "photos": [], "previews": [], "price_note": note,
                                    "todo": ["compose"] + (["price"] if price is None or compare else []),
                                    "at": ctx.now().isoformat(timespec="seconds")}}
    it = ctx.store.add(name="代卖物品", notes=f"Elsa 代卖:{text[:300]}", floor_cad=floor, status="chatting", draft=draft)
    try:
        photos = _download(ctx, images, ctx.photo_root / it["id"])
    except IdleError:
        ctx.store.transition(it["id"], "withdrawn", expect="chatting", expect_rev=it["rev"],
                             draft={**it["draft"], "chat": {**it["draft"]["chat"], "download_failed": True}})
        raise
    d = {**it["draft"], "images": [Path(p).name for p in photos], "chat": {**it["draft"]["chat"], "photos": photos}}
    it = _write(ctx.store, it, d)
    it = _do_todo(ctx, it)
    ch = it["draft"]["chat"]
    head = f"收到,{len(photos)} 张照片已存好,登记为 {it['id']}。"
    if "compose" in ch["todo"]:
        return head + "英文文案这次没写出来,我稍后自动重写,写好发你完整预览。"
    if "price" in ch["todo"]:
        if price is not None:
            return head + f"先用你的意向价 C${_money(price)}。我会查二手行情，把参考价放进完整预览。"
        return head + "你没说价格,我去查同款二手行情定价,查好发你完整预览(也可以直接告诉我卖多少加币)。"
    return head + ("完整预览在上面。" if _shown(it) else "预览这次没发出去,我稍后自动重发。")


def _done(ch: dict) -> set[str]:
    """Message ids already handled for this item (the registration source + revisions / photo additions written to the DB): the same message redelivered never revises again."""
    return {str(x) for x in (*(ch.get("srcs") or ()), *(ch.get("edit_mids") or ())) if x}


def _failed(reply: str) -> bool:
    """The revision / photo addition wasn't written to the DB (starts with ⛔ or was changed concurrently): callers then don't record the message id or clear the inbox."""
    return reply.startswith("⛔") or reply.startswith("这件刚被")


def _rerun(ctx: Ctx, it: dict, text: str, pics: list[dict], mids: list[str]) -> str:
    """A batch rerun hit an existing item: add new photos first (deduplicated by photo_srcs), then revise per the new words; message ids are recorded only with the last successful write."""
    out = []
    if pics:
        r = _add_photos(ctx, it, pics, mids=() if text else mids)
        if _failed(r) or not text:
            return r
        out.append(r)
        it = ctx.store.get(it["id"]) or it
    out.append(_edit(ctx, it, text, mids=mids))
    return "\n".join(out)


def _with_mids(ch: dict, mids) -> dict:
    mids = [str(m) for m in mids or () if m and str(m) not in _done(ch)]
    return {**ch, "edit_mids": [*(ch.get("edit_mids") or ()), *mids]} if mids else ch


def _do_todo(ctx: Ctx, it: dict) -> dict:
    """Write copy (compose), research pricing (price, only if research is given), send preview; every DB write carries rev. Failures stay todo for the scheduled job."""
    d = it["draft"]
    ch = d["chat"]
    if "compose" in ch["todo"]:
        try:
            got = compose(ch.get("said", ""), ch["photos"], runner=ctx.runner, family_names=ctx.family_names)
        except IdleError as e:
            ctx.log.append(f"compose: {e}")
            return it
        name = got.pop("name_zh") or it["name"]
        d = {**d, **got, "chat": {**ch, "todo": [t for t in ch["todo"] if t != "compose"]}}
        it = _write(ctx.store, it, d, name=name)
        d, ch = it["draft"], it["draft"]["chat"]
    if "price" in ch["todo"] and ctx.research is not None:
        try:
            p, basis = ctx.research(it)
        except Exception as e:  # research failed: send the preview anyway with the price pending, asking the owner
            ctx.log.append(f"research: {type(e).__name__}: {e}")
            p, basis = None, ""
        market = {"price_cad": _price_val(p) if p else None, "basis": basis[:200],
                  "sets_price": d.get("price_cad") is None}
        d = {**d, "price_cad": d.get("price_cad") or market["price_cad"],
             "chat": {**ch, "todo": [t for t in ch["todo"] if t != "price"], "price_research": market,
                      "price_research_pending_preview": True}}
        it = _write(ctx.store, it, d)
        ch = it["draft"]["chat"]
    if not ch["todo"] and not _shown(it):
        it = send(ctx, it)
    return it


def _write(store: Store, it: dict, d: dict, *, name: str | None = None, refresh_pickup=True, **fields) -> dict:
    """Write a draft version (chatting -> chatting, rev gate). If what will be published changed: a version the owner has seen gets a new version number (preview resent, old approval void)."""
    if refresh_pickup:
        d = {**d, **S.pickup_fields(d)}
    ch = d.get("chat") or {}
    fp = fingerprint(d)
    if fp != ch.get("fp"):                   # a version the owner has seen was changed -> new version number; unsent versions are edited in place
        v = int(ch.get("version", 0) or 0)
        shown = any(p.get("v") == v and p.get("mid") for p in ch.get("previews") or ()) or (
            (ch.get("shown") or {}).get("version") == v and bool((ch.get("shown") or {}).get("mid"))
        )
        ch = {**ch, "version": v + 1 if shown or v == 0 else v, "fp": fp}
        d = {**d, "chat": ch}
    kw = {"name": name} if name and name != it["name"] else {}
    return store.transition(it["id"], "chatting", expect="chatting", expect_rev=it["rev"], draft=d, **kw, **fields)


def _shown(it: dict) -> bool:
    """Whether the latest version's preview was sent (version + content fingerprint match, with a message_id)."""
    ch = (it.get("draft") or {}).get("chat") or {}
    sh = ch.get("shown") or {}
    previews = ch.get("previews") or []
    return (not ch.get("price_research_pending_preview") and bool(sh.get("mid"))
            and sh.get("version") == ch.get("version") and sh.get("fp") == fingerprint(it["draft"])
            and not (previews and previews[-1].get("v") == sh["version"] and not previews[-1].get("verified", True)))


def send(ctx: Ctx, it: dict, *, verify=False, retry: str = "") -> dict:
    """Send the full preview; record shown only once a message_id is received (unsent = can't be approved; the scheduled job resends). retry = an already delivered copy of the same version doesn't count and a new one is needed
    (`resend_unread`, value = the owner's message id that triggered the resend): it goes into the send key so Feishu doesn't dedup back to the original message; the same message redelivered -> same key,
    deduplicated by Feishu, never an extra send."""
    ch = it["draft"]["chat"]
    if ch.get("fp") != fingerprint(it["draft"]) or it["draft"].get("pickup_en") != S.pickup_line(it["draft"]):
        it = _write(ctx.store, it, it["draft"])
        ch = it["draft"]["chat"]
    verified = True
    try:
        sender = ctx.send_verified_preview if verify else ctx.send_preview
        mid = (sender(it, retry=retry) if retry else sender(it)) if sender else ""
    except PreviewUnverified as e:
        mid, verified = str(e), False
    except Exception as e:
        ctx.log.append(f"preview: {type(e).__name__}: {e}")
        return it
    if not mid:
        return it
    v = int(ch.get("version", 0))
    previews = [p for p in ch.get("previews", []) if p.get("mid") != mid]
    ch = {**ch, "previews": [*previews, {"v": v, "mid": mid, "verified": verified}]}
    if verified:
        ch["shown"] = {"version": v, "fp": fingerprint(it["draft"]), "mid": mid}
        ch.pop("price_research_pending_preview", None)
    return _write(ctx.store, it, {**it["draft"], "chat": ch}, refresh_pickup=False)


def resend_unread(ctx: Ctx, it: dict, src: str) -> str:
    """The owner replied to an unread preview of the current version (`_target` returns -2): say honestly "preview not read back", never "old preview", never authorize.
    If the current version has a read-back copy -> point to it, no resend; otherwise resend one version with a new send key and read it back (`send(retry=src)`, src = the owner's message id,
    or the number of copies already sent for the version), and report the result honestly."""
    v = it["draft"]["chat"].get("version")
    if _shown(it):
        return f"你回复的这条预览没读回(没法确认你看到的就是 v{v})。v{v} 已重发并读回,请回复那条最新预览确认。"
    before = {p.get("mid") for p in it["draft"]["chat"].get("previews") or ()}
    n = sum(1 for p in it["draft"]["chat"].get("previews") or () if p.get("mid") and p.get("v") == v)
    saved = send(ctx, it, verify=True, retry=src or f"n{n}")
    nv = saved["draft"]["chat"].get("version")
    if _shown(saved):              # if pickup config changed before send, the version bumps: say so honestly, never "content unchanged"
        same = "已读回" if nv == v else f"已读回;取货等信息按最新配置更新成 v{nv}"
        return f"这条预览没读回,我重发一版 v{nv}({same})。请看新的那条,没问题回复它「发吧」。"
    later = "定时任务约一小时内自动再发一版"   # tick uses the original send key, so only after Feishu's dedup window (1 hour) is it a new message
    if {p.get("mid") for p in saved["draft"]["chat"].get("previews") or ()} - before:
        return f"这条预览没读回,我重发一版 v{nv},这版也没读回,先不能发。{later}。"
    return f"这条预览没读回,我重发一版 v{nv} 没发出去,先不能发。{later}。"


def approve(ctx: Ctx, it: dict, linked_v: int, *, src: str = "") -> str:
    v = int(it["draft"]["chat"].get("version", 0))
    if linked_v == -2:
        return resend_unread(ctx, it, src)
    if linked_v and linked_v != v:
        return f"你回复的是 v{linked_v} 的预览,最新是 v{v}。请看最新那条预览,没问题再回「发吧」。"
    if not _shown(it):
        return "最新这一版的预览还没发到你这儿,你看过才能发。我稍后自动重发预览。"
    prob = approve_problem(it)
    if prob:
        return f"v{v} 还不能发:{prob}。补上我再发新预览。"
    d = it["draft"]
    ch = {**d["chat"], "approved": {"version": v, "fp": fingerprint(d), "at": ctx.now().isoformat(timespec="seconds")}}
    row = ctx.store.transition(it["id"], "approved", expect="chatting", expect_rev=it["rev"], draft={**d, "chat": ch})
    return (f"好,按 v{v} 定稿({row['id']}),内容冻结,交给 Muse 发:先把 {len(ch['photos'])} 张照片推到 MI 6 相册,"
            + ("Muse 已经审过,直接发" if ch.get("muse_reviewed") else "Muse 先过一遍(它要改什么会回到这里问你)")
            + ",发好把 Marketplace 链接发你。")


def handle(ctx: Ctx, ev: dict, *, who: dict, action: str | None = None, resolved=None) -> str | None:
    """Bot entry (only called in the owner's DM). -> reply to the owner ("" = no reply); None = unrelated to selling, normal flow.
    ev:{message_id, text, parts?, images: [{mid, key}], root_id, thread_id, parent_id}。"""
    text = str(ev.get("text") or "").strip()
    parts = [str(p).strip() for p in (ev.get("parts") or [text]) if str(p).strip()]
    images = list(ev.get("images") or [])
    sell = is_sell_request(text) if action is None else action == "start"
    if images and not sell:                  # images only / images with other words: into the inbox first, waiting for a selling message
        try:
            target, rows, linked = ((resolved or turn_target(ctx.store, ev))
                                    if text and (ADD_PHOTO_RE.search(text) if action is None else action == "add") else (None, [], 0))
            if action is None and not linked and not all(addressed(p, rows) for p in parts):
                target = None                # "学校作业要加一张照片" (school homework needs a photo): not a preview reply and not about this item -> never added to the item being finalized
        except Exception:  # DB unreadable: photos still go to the inbox
            target = None
        if target is not None and target["status"] == "chatting":
            r = _add_photos(ctx, target, images, mids=list(ev.get("merged_ids") or [ev.get("message_id", "")]))
            if _failed(r):                   # not added: photos stay in the inbox; saying "加上这几张" (add these) adds them
                ctx.inbox.put(OWNER, images)
            return r
        ctx.inbox.put(OWNER, images)
        return "" if not text else None      # images only: no reply (just a reaction), to avoid replying to every image
    if sell:
        pics = ctx.inbox.peek(OWNER)
        pics += [x for x in images if (x["mid"], x["key"]) not in {(p["mid"], p["key"]) for p in pics}]
        try:                                 # without images also go through start first: batch reruns (photos already taken) must pass dedup; extra words still revise
            mids = list(ev.get("merged_ids") or [ev.get("message_id", "")])
            out = start(ctx, text, pics, {**who, "mids": mids, "parts": list(ev.get("parts") or [text])[-len(mids):]})
        except IdleError as e:
            out = f"⛔ {e}"
        if out == NO_PHOTO:
            return out
        if out.startswith(DUP_MARK):         # redelivery / rerun: never touch the inbox (don't release this time's images or clear photos sent later for other items)
            return out[len(DUP_MARK):]
        if out.startswith("⛔"):             # didn't start this time (bad price / download failure): photos stay in the inbox; one more message is enough
            if images:
                ctx.inbox.put(OWNER, images)
        else:
            ctx.inbox.take(OWNER)
        return out
    try:
        target, rows, linked_v = resolved or turn_target(ctx.store, ev)
    except Exception as e:  # DB unreadable: non-selling messages must not be blocked; normal flow
        print(f"idle-sell: failed to read items being finalized {type(e).__name__}")
        return None
    if linked_v == -1 and target is not None:   # replying to a preview of an item no longer being finalized
        if action is None and classify(text) == "other" and not images:
            return None
        return f"你回复的是 {target['name']}({target['id']})的预览,那件现在是 {target['status']},不在定稿,没动它。"
    if not rows:
        return None
    mids = [str(m) for m in (ev.get("merged_ids") or [ev.get("message_id", "")]) if m]
    if target is not None and mids:          # the same comment redelivered (processed but not yet marked read before a crash): never revise again
        done = _done(target["draft"]["chat"])
        if all(m in done for m in mids):
            return f"这条已经按你说的处理过了,现在是 v{target['draft']['chat'].get('version')}。"
        if len(mids) == len(parts) > 1:      # a batch mixes old processed messages: only look at the new ones
            parts = [p for m, p in zip(mids, parts) if m not in done]
            text = parts[-1] if len(parts) == 1 else text
        mids = [m for m in mids if m not in done]
    if action is None and not linked_v:      # not a preview reply: only messages addressing this item count (deals / school / long questions are never revisions)
        if not any(addressed(p, rows) for p in parts):
            return None                      # normal flow
        # Messages in the batch about other topics ("学校报名费 C$200" school fee, "明天学校几点放学" when school ends tomorrow) are never parsed along; supplements without topic words ("刚才那个数是美元", that number was USD) stay
        drop = [i for i, p in enumerate(parts) if not addressed(p, rows) and OFFTOPIC_RE.search(p)]
        if drop:
            keep = [i for i in range(len(parts)) if i not in drop]
            kept_mids = [mids[i] for i in keep] if len(mids) == len(parts) else mids
            out = handle(ctx, {**ev, "text": "\n".join(parts[i] for i in keep), "parts": [parts[i] for i in keep],
                               "merged_ids": kept_mids}, who=who, resolved=(target, rows, linked_v))
            if out is None:
                return None
            skipped = "、".join(f"「{parts[i]}」" for i in drop)
            return f"{out}\n另外{skipped}不是代卖的事,这次没处理,请单独再说一次。"
    kinds = [classify(p) for p in parts] if action is None else [action]
    if action is None and len(parts) > 1:     # degraded mode: a batched "发吧" can't approve changes not yet seen
        kind = "edit" if "edit" in kinds or "approve" in kinds and len(set(kinds)) > 1 else kinds[-1]
        text = ";".join(parts) if kind == "edit" else parts[-1]
    else:
        kind = kinds[0] if kinds else "other"
    if kind == "other":
        return _edit(ctx, target, text, mids=mids) if linked_v and target is not None else None   # words replying to a preview always count as feedback
    if target is None:
        ids = "、".join(f"{r['name']}({r['id']})" for r in rows)
        return f"现在有 {len(rows)} 件在定稿:{ids}。请直接回复对应那条预览说,免得弄混。"
    v = target["draft"]["chat"].get("version")
    if kind == "cancel":
        if action is None and not linked_v and not (CANCEL_RE.fullmatch(norm(text)) or _names_it(text, rows, strict=True)):
            return None                      # "车位不卖了" (not selling the parking spot): doesn't name this item, so never withdraw the item being finalized (withdrawn can't come back)
        try:
            ctx.store.transition(target["id"], "withdrawn", expect="chatting", expect_rev=target["rev"])
        except Conflict:
            return "这件刚被处理过,没再动。"
        return f"好,{target['name']}({target['id']})不卖了,已撤下,⛔ 不会交 Muse。"
    if kind == "hold":
        return f"好,先不发。{target['name']} 还在定稿(v{v}),随时说要改什么,或回「发吧」。"
    if kind == "vague":
        return f"我得确认一下:是要按 v{v} 发出去吗?要发请回「发吧」或「没问题」;要改直接说改哪里。"
    if kind == "approve":
        if ev.get("replayed"):
            return "这条是重放的消息。请核对最新预览，再回「发吧」。"
        if not publish_reply_matches(ev, target, linked_v, required=ev.get("require_preview_reply", False)):
            return "请直接回复最新预览确认发布。"
        try:
            return approve(ctx, target, linked_v, src=str(ev.get("message_id") or ""))
        except Conflict:
            return "这件刚被改过,没发。请看最新预览再回「发吧」。"
    # Messages naming this item ("这件的标题改一下", change this one's title) must say clearly when nothing changed; only short messages with no extractable edit fall through
    return _edit(ctx, target, text, mids=mids, replied=bool(linked_v) or action is not None or _names_it(text, rows))


def turn_target(store: Store, ev: dict) -> tuple[dict | None, list[dict], int]:
    # A direct reply wins over the topic root. A reply to an older preview must
    # not be upgraded to the latest version by another link in the same event.
    return _target(store, tuple(ev.get(k, "") for k in ("parent_id", "root_id", "thread_id")))


def publish_reply_matches(ev: dict, target: dict, linked: int, *, required=True) -> bool:
    anchor = ev.get("parent_id") or ev.get("root_id")
    if linked < 0:
        return True
    if not anchor:
        return not required
    ch = target["draft"]["chat"]
    if linked == ch.get("version"):
        return anchor == (ch.get("shown") or {}).get("mid")
    return any(p.get("mid") == anchor for p in ch.get("previews") or ())


# Only complete, unquoted original words are accepted. The model chooses photo removals; indexes and publish authorization are checked by code.
_DROP_KEEP_REQUEST = re.compile(
    r"照片\s*(?P<drop>\d+)\s*不要发[\s,，。]*就发照片\s*(?P<keep>\d+)\s*就行"
    r"(?:[\s,，。]*照片\s*(?P<reason>\d+)\s*有我的脚)?[\s,，。]*"
    r"(?P<publish>发吧)?[\s。!！]*"
)
_PUBLISH_SUFFIX = re.compile(r"[\s,，。]*(?:然后|再)\s*(?:发吧|发布吧|发出去吧)[\s。!！]*$")
_HOLD_CLAUSE = re.compile(r"(?:^\s*(?:先别发|先不发)[,，。]\s*|[,，。]\s*(?:先别发|先不发)[\s。!！]*$)")


def model_turn(ctx: Ctx, ev: dict, actions: tuple[str, ...], snapshot: dict | None, *, cancelled) -> str:
    """Execute the selling action chosen by the model. Publishing accepts only current content and authorization from this message by the owner."""
    said = ev["text"]
    parts = [p.strip() for p in ev.get("parts") or [said] if p.strip()]
    if len(parts) > 1:
        said = "\n".join(parts)
        ev = {**ev, "text": said}
    who = {"open_id": ev["sender"]}
    action = actions[0].removeprefix("idle_")
    if action == "inbox" and not ev.get("images"):
        return "这条没收到照片，请重新附图。"
    if action == "start" and not is_sell_request(said):
        if ev.get("images"):
            ctx.inbox.put(OWNER, ev["images"])
        return "请明确说要代卖这件物品。我还没登记。"
    if action in {"start", "inbox"}:
        return handle(ctx, ev, who=who, action=action) or ""
    resolved = turn_target(ctx.store, ev)
    target, _, linked = resolved
    if not target or not snapshot:
        return "请回复要处理的那件物品的最新预览，当前没法确定是哪件。"
    if (target["id"], target["rev"], target["status"]) != (snapshot["id"], snapshot["rev"], "chatting"):
        return "这件物品的状态已变，请看最新预览再说一次。"
    if cancelled():
        return ""
    # Current version's copy unread: never fall into the "old preview" branch below. Floor-only edits are the exception: the floor isn't in the listing, so any version works
    any_version = actions == ("idle_edit",) and floor_only(said) and linked in (-2, int(target["draft"]["chat"].get("version") or 0))
    if linked == -2 and actions != ("idle_hold",) and not any_version:
        kept = ""
        if ev.get("images"):                             # attached photos go to the inbox first, never dropped (add them by saying "加上" (add) on the new preview)
            ctx.inbox.put(OWNER, ev["images"])
            kept = "这次附的照片我先存着,在新预览上说「加上这几张」再加。"
        if ev.get("replayed"):
            return "这条是重放的消息，你回复的预览也没读回。请核对最新预览。" + kept
        return resend_unread(ctx, target, str(ev.get("message_id") or "")) + kept
    if ev.get("images") and action != "add":
        ctx.inbox.put(OWNER, ev["images"])
        return "这条还带了新照片。请指定要加哪些图，再确认新版。"
    if linked and linked != target["draft"]["chat"]["version"] and actions != ("idle_hold",) and not any_version:
        return "你回复的是旧预览，请核对最新预览后再处理。"
    if action == "publish":
        if ev.get("replayed"):
            return "这条是重放的消息。请核对最新预览，再回「发吧」。"
        if len(parts) != 1 or not APPROVE_RE.fullmatch(norm(said)) or _QUOTE_OR_ASK_RE.search(said):
            return "请明确说「发吧」，或直接回复最新预览告诉我要改哪里。"
        if not publish_reply_matches(ev, target, linked):
            return "请直接回复最新预览确认发布。"
        if not ev.get("seal", lambda: not cancelled())():
            return ""
        return approve(ctx, target, linked)
    if action == "cancel":
        if not CANCEL_RE.fullmatch(norm(said)) or any(c in said for c in "\"'“”‘’「」『』《》"):
            return "请明确说「不卖了」，我再撤掉整件。"
        return handle(ctx, ev, who=who, action="cancel", resolved=resolved) or ""
    if action == "add" and not ADD_PHOTO_RE.search(said):
        if ev.get("images"):
            ctx.inbox.put(OWNER, ev["images"])
        return "请明确说要把照片加到这件物品。"
    if action == "add" and not ev.get("images"):
        mids = ev.get("merged_ids") or [ev["message_id"]]
        if set(mids) & _done(target["draft"]["chat"]):
            return "这条加图意见已有处理记录，请核对最新预览。"
        pics = ctx.inbox.peek(OWNER)
        if not pics:
            return "请把要加的照片附在这条意见上。"
        out = _add_photos(ctx, target, pics, mids=mids)
        if not _failed(out):
            ctx.inbox.take(OWNER)
        return out
    if "idle_drop" in actions:
        if len(parts) > 1:
            edits = [_HOLD_CLAUSE.sub("", p) for p in parts if not HOLD_RE.fullmatch(p)]
            if len(edits) != 1:
                return "请在最新预览上把要删的照片写在一条消息里。"
            ev = {**ev, "text": edits[0]}
        return _model_drop(ctx, ev, target, linked, publish="idle_publish" in actions, cancelled=cancelled)
    if "idle_edit" in actions:
        comment = _HOLD_CLAUSE.sub("", _PUBLISH_SUFFIX.sub("", said))
        if not comment or VAGUE_RE.fullmatch(norm(comment)):
            return "请直接说要改哪一项和改成什么。草稿没有改动。"
        out = handle(ctx, {**ev, "text": comment, "parts": [comment]}, who=who, action="edit", resolved=resolved) or ""
        if "idle_publish" in actions:
            return out + " 价格或文案可能已变，请核对最新预览，再回「发吧」。"
        return ("先保留草稿。 " if "idle_hold" in actions else "") + out
    return handle(ctx, ev, who=who, action=action, resolved=resolved) or ""


def _model_drop(ctx: Ctx, ev: dict, target: dict, linked: int, *, publish: bool, cancelled) -> str:
    draft = target["draft"]
    chat = draft["chat"]
    photos = chat["photos"]
    if linked and linked != chat["version"]:
        return "你回复的是旧预览，请在最新预览上指出要删的照片。"
    if not _shown(target):
        return "最新预览还未确认送达，请等它发到后再选照片。"
    mids = ev.get("merged_ids") or [ev["message_id"]]
    if set(mids) & _done(chat):
        return "这条意见已有处理记录，请核对最新预览。"
    original = ev["text"].strip()
    said = _HOLD_CLAUSE.sub("", original)
    match = _DROP_KEEP_REQUEST.fullmatch(said)
    suffix = _PUBLISH_SUFFIX.search(said)
    drop = drop_only(said[:suffix.start()] if suffix else said, len(photos)) if not any(c in said for c in "?？") else None
    consent = bool(suffix and drop and not any(c in said for c in "\"'“”‘’「」『』《》"))
    if match:
        remove, keep = int(match["drop"]), int(match["keep"])
        if remove != keep and {remove, keep} == set(range(1, len(photos) + 1)) and (
            not match["reason"] or int(match["reason"]) == remove
        ):
            drop, consent = [remove], bool(match["publish"])
    if not drop:
        return "请按最新预览明确说要删哪几张，并至少留一张。照片没改。"
    remaining = [p for i, p in enumerate(photos, 1) if i not in drop]
    revised = {**draft, "images": [Path(p).name for p in remaining],
               "chat": _with_mids({**chat, "photos": remaining}, mids)}
    confirm_now = (publish and consent and said == original and linked == chat["version"] and len(mids) == 1
                   and not ev.get("replayed") and publish_reply_matches(ev, target, linked) and not cancelled())
    saved = send(ctx, _write(ctx.store, target, revised), verify=confirm_now)
    if not _shown(saved):
        return "照片已删，新预览还未确认送达。请等预览并重新确认发布。"
    out = f"照片已删，新预览是 v{saved['draft']['chat']['version']}。"
    unchanged = listing_of(draft) == {**listing_of(saved["draft"]), "photos": [Path(p).name for p in photos]}
    sealed = ev.get("seal_preview", lambda _: ev.get("seal", lambda: not cancelled())())
    if confirm_now and unchanged and sealed(saved["draft"]["chat"]["shown"]["mid"]):
        return out + approve(ctx, saved, saved["draft"]["chat"]["version"])
    return out + ("请核对这版，再回「发吧」。" if publish else "草稿保留，等你确认。")


def _edit(ctx: Ctx, it: dict, text: str, *, mids=(), replied: bool = True) -> str | None:
    """Revise per the comment; mids (this comment's message ids) are recorded in edit_mids in the same DB write as the change; not recorded unless written (redelivery can redo).
    replied=False (said directly, not replying to a preview) and no extractable change -> None, falling through to the normal flow, never replying "this comment wasn't applied"."""
    v0 = int(it["draft"]["chat"].get("version", 0))
    floor = parse_floor(text)
    pics = ctx.inbox.peek(OWNER) if ADD_PHOTO_RE.search(text) else []
    if pics:                                 # look first, take later: if not added (too many / download failure / conflict), photos stay in the inbox
        r = _add_photos(ctx, it, pics, mids=mids)
        if not _failed(r):
            ctx.inbox.take(OWNER)
        return r
    price, why, price_note, compare = _pricing_request(text)
    if why:
        return f"⛔ 这次没改价格：{why}。"
    pure_research = compare and price is None and not re.search(
        r"标题|title|描述|description|文案|照片|photos?|分类|成色|底价|价格改|改价|取货|pick\s*up", text, re.I)
    only_floor = floor is not None and floor_only(text)       # "底价10块" (floor 10): code changes it directly; never let model revision touch the copy along the way
    try:
        new, what = (it["draft"], []) if pure_research or only_floor else revise(it, text, runner=ctx.runner, family_names=ctx.family_names)
    except IdleError as e:
        return f"⛔ 这次没改成：{e}。等你补一句具体要怎么写，我再出预览。"
    if floor is not None and floor != it.get("floor_cad"):
        what.append("底价")
    missed = _unapplied(text, what, price_confirmed=price is not None or compare)
    if not what and not compare and not price_note:
        pickup_same = _PICKUP_EDIT.search(text) and not missed
        price_same = price is not None and price == new.get("price_cad") and not missed
        if pickup_same or price_same:
            try:
                if mids:
                    _write(ctx.store, it, {**new, "chat": _with_mids(new["chat"], mids)}, refresh_pickup=False)
            except Conflict:
                return "这件刚被别的操作改过，请看最新预览再说一次。"
            if pickup_same:
                return f"这件的取货地点已是 {S.pickup_line(new)} 请看 v{v0} 预览。"
            return f"这件 v{v0} 的标价已经是 C${_money(price)}。"
        if not replied:
            return None
        return f"这条意见还没落实：{text}。我没有提取到可写入的修改。请告诉我要替换哪个字段，以及想用的文字或数值。"
    ch = _with_mids({**new["chat"], "muse_note": ""}, mids)
    if price is not None:
        ch["price_note"] = price_note
        ch["todo"] = [t for t in ch.get("todo", []) if t != "price"]
    if compare:
        ch["todo"] = [*dict.fromkeys([*ch.get("todo", []), "price"])]
        ch.pop("price_research", None)
    rules = list(dict.fromkeys(o["rule"] for o in ch.get("overrides", []) if o["said"] == text))
    try:
        it = _write(ctx.store, it, {**new, "chat": ch}, **({"floor_cad": floor} if "底价" in what else {}))
    except Conflict:
        return "这件刚被别的操作改过,这次的意见没写进去,请再说一次。"
    try:
        if not it["draft"]["chat"].get("todo"):
            it = send(ctx, it)
    except Conflict:
        it = ctx.store.get(it["id"]) or it
    v = it["draft"]["chat"]["version"]
    tail = "新预览在上面,没问题回「发吧」。" if _shown(it) else "完整预览稍后发你。"
    if "price" in it["draft"]["chat"].get("todo", []):
        tail = "我会查二手行情，再发完整预览。"
    done = f"改好了（{'、'.join(what)}），现在是 v{v}。" if what else ""
    if what == ["底价"]:                      # the floor is only in the DB, not the listing: report the read-back value, version unchanged
        got = it.get("floor_cad")
        if got is None or round(float(got), 2) != round(float(floor), 2):     # the DB stores two decimals
            return f"底价没写进去(读回是 {got}),请再说一次。广告还是 v{v}。"
        done = f"底价改成 C${_money(got)}〔仅你可见,不进广告〕,广告还是 v{v}。"
    warning = f"这条碰到了规则（{'、'.join('隐私闸：' + r if r in S.PATTERNS or r == '家人名' else r for r in rules)}），按你说的改了。" if rules else ""
    pending = f"{'、'.join(missed)}还没落实，我没有得到对应的新值。请补一句要用的内容。" if missed else ""
    return done + warning + tail + pending


def _add_photos(ctx: Ctx, it: dict, images: list[dict], *, mids=()) -> str:
    d = it["draft"]
    old = list(d["chat"].get("photos") or [])
    seen = set(d["chat"].get("photo_srcs") or ())
    images = [x for x in images if f"{x['mid']}:{x['key']}" not in seen]   # same message redelivered / batch rerun: never add again
    if not images:
        return f"这几张已经加过了,现在 {len(old)} 张(v{d['chat'].get('version')})。"
    if len(old) + len(images) > MAX_PHOTOS:
        return f"⛔ 照片最多 {MAX_PHOTOS} 张,现在 {len(old)} 张,这次加不下 {len(images)} 张。"
    try:
        new = _download(ctx, images, ctx.photo_root / it["id"])
    except IdleError as e:
        return f"⛔ {e}"
    photos = old + new
    d = {**d, "images": [Path(p).name for p in photos],
         "chat": {**d["chat"], "photos": photos, "muse_note": "",
                  "photo_srcs": [*seen, *(f"{x['mid']}:{x['key']}" for x in images)]}}
    d["chat"] = _with_mids(d["chat"], mids)
    try:
        it = _write(ctx.store, it, d)
    except Conflict:
        return "这件刚被别的操作改过,照片没加上,请再发一次。"
    if not it["draft"]["chat"].get("todo"):
        it = send(ctx, it)
    return f"加上了 {len(new)} 张,现在 {len(photos)} 张(v{it['draft']['chat']['version']})。" + \
        ("新预览在上面。" if _shown(it) else "新预览稍后发你。")


# ---------------- scheduled job (called every idle-run round) ----------------

def tick(ctx: Ctx) -> dict:
    """For each item being finalized: write missing copy / research pricing / resend unsent previews. One failure doesn't block others."""
    out = {}
    for it in active(ctx.store):
        ch = it["draft"]["chat"]
        if not ch.get("todo") and _shown(it) and it["draft"].get("pickup_en") == S.pickup_line(it["draft"]):
            continue
        if not ch.get("photos"):             # just registered, photos still downloading (start is writing): never race it to write copy / bump versions; let start finish
            continue
        try:
            if not ch.get("todo") and it["draft"].get("pickup_en") != S.pickup_line(it["draft"]):
                it = _write(ctx.store, it, it["draft"])
            it = _do_todo(ctx, it)
            out[it["id"]] = "shown" if _shown(it) else "todo:" + ",".join(it["draft"]["chat"].get("todo") or ["preview"])
        except Conflict as e:
            out[it["id"]] = "conflict"
            print(f"{it['id']} draft changed concurrently; skipped this round: {e}")
        except Exception as e:
            out[it["id"]] = f"error:{type(e).__name__}"
            print(f"⛔ {it['id']} selling preview step failed: {type(e).__name__}: {e}")
    return out


# ---------------- publishing side (called by publish) ----------------

def is_chat(it: dict) -> bool:
    return bool(((it.get("draft") or {}).get("chat") or {}).get("owner"))


def frozen_problem(it: dict) -> str:
    """Check once more before handing to Muse: what will be published is the version the owner approved (fingerprints match). Empty = consistent."""
    ch = (it.get("draft") or {}).get("chat") or {}
    ap = ch.get("approved") or {}
    if not ap.get("fp"):
        return "没有 Alex 同意的版本记录"
    if ap["fp"] != fingerprint(it["draft"]):
        return f"要发的内容和你同意的 v{ap.get('version')} 对不上"
    return ""


def back_to_chat(it: dict, review: dict) -> dict:
    """Muse review not OK -> a new draft version (clean changes written in, problematic ones not adopted) + Muse's words; never auto-published, only after the owner approves the new version."""
    from .publish import ascii_text
    d = {k: v for k, v in (it.get("draft") or {}).items() if k != "publish"}
    prop = review.get("proposal") or {}
    took = []
    if review.get("verdict") == "changes" and not review.get("problems"):
        if "title" in prop:
            d["title"] = str(prop["title"])[:TITLE_MAX]
            took.append("标题")
        if "price_cad" in prop:
            d["price_cad"] = _price_val(prop["price_cad"])
            took.append(f"价格 C${_money(prop['price_cad'])}")
        if "description" in prop:
            desc = str(prop["description"]).removesuffix(d.get("pickup_en") or S.pickup_line(d)).strip()
            d["description_en"] = ascii_text(desc) or d.get("description_en", "")
            took.append("描述")
    floor = it.get("floor_cad")
    warn = ""
    if "price_cad" in prop and floor is not None and float(prop["price_cad"]) < float(floor):
        warn = f"⚠️ Muse 建议价低于你的底价 C${_money(floor)}。"
    raw = " ".join(str(review.get("raw", "")).split())[:600]
    note = ((f"Muse 建议改:{'、'.join(took)},已写进这一版,你同意才发。" if took
             else "Muse 的意见没按格式回 / 不能直接采用,这一版内容没变。") + warn
            + ("\n" + "\n".join("· " + p for p in review.get("problems") or []) if review.get("problems") else "")
            + f"\nMuse 原话:{raw or '(空)'}")
    # Only a recognizable Muse revision counts as reviewed (next approval publishes directly); incomplete / unattributable / malformed replies don't, so the next approval reviews again
    ch = {**d["chat"], "muse_reviewed": review.get("verdict") == "changes", "muse_note": note, "todo": [], "approved": None,
          "version": int(d["chat"].get("version", 0)) + 1}
    d = {**d, "chat": ch}
    d["chat"]["fp"] = fingerprint(d)
    return d


# ---------------- real-device dependencies ----------------

def photo_root() -> Path:
    """Photos stored locally on the server (state dir, never via the NAS): <state>/idle-photos/<item id>/01.jpg …"""
    from ..agents.base import state_dir
    return state_dir() / "idle-photos"


def inbox_path() -> Path:
    from ..agents.base import state_dir
    return state_dir() / "feishu" / "sell_inbox.json"


def readback_blocks(content: dict) -> list[tuple[str, str]]:
    """Feishu read-back post body -> the block shape used when sending (one block per line, `post_content`). Feishu auto-splits URLs in text into
    {tag: a, href, text} (one line read back as [text, a, text, a, text]) -> text / a in the same line
    are joined in order before comparing (comparing what the owner sees; a uses text). Only auto-detected links count: href = the displayed URL (also with a protocol prefix added by Feishu);
    missing / different href, or other elements in the line (@ / emoji / images mixed into text lines) -> left as-is, so the comparison fails; never treated as a successful read-back."""
    def autolink(e: dict) -> bool:
        text, href = str(e.get("text") or ""), str(e.get("href") or "")
        return bool(text) and (href == text or "://" not in text and href in (f"http://{text}", f"https://{text}"))

    out: list[tuple[str, str]] = []
    for line in content.get("content") or []:
        tags = [e.get("tag") for e in line or ()]
        if not tags:
            continue
        if all(t == "text" or t == "a" and autolink(e) for t, e in zip(tags, line)):
            out.append(("text", "".join(str(e.get("text") or "") for e in line)))
        elif tags == ["img"]:
            out.append(("img", str(line[0].get("image_key") or "")))
        else:
            out.append(("?", json.dumps(line, ensure_ascii=False, sort_keys=True)))
    return out


def preview_sender(fs, *, verify=False) -> Callable[..., str]:
    """-> send_preview(it, *, retry=""): an Elsa DM to the owner with text and images (full preview + photos in order). The key includes version + fingerprint + floor: resending the same version
    is deduplicated by Feishu, and a floor-only change (not in the listing, no version bump) still sends a new message. retry (`resend_unread`, the triggering message id) -> key
    gets `:r<message id>` so it isn't deduplicated back to the unread original (whose image keys came from an earlier upload and would never read back)."""
    def send_preview(it: dict, *, retry: str = "") -> str:
        d = it["draft"]
        ch = d["chat"]
        blocks = [("text", preview_text(it))]
        for i, p in enumerate(ch.get("photos") or [], 1):
            blocks += [("text", f"照片 {i}"), ("img", fs.upload_image(Path(p).read_bytes(), Path(p).name))]
        to = ch.get("open_id") or _alex_open_id()
        preview_hash = hashlib.sha256(blocks[0][1].encode()).hexdigest()[:16]
        title = S.hide_deal_pickup(f"代卖预览 v{ch.get('version')}:{it['name']}")[:100]
        key = f"idle-sell:{it['id']}:v{ch.get('version')}:{fingerprint(d)}:{preview_hash}" + (f":r{retry}" if retry else "")
        r = fs.send_post(to, title, blocks, key=key)
        mid = str(r.get("message_id") or "")
        if mid and verify:
            try:
                item = fs.get_message_raw(mid) or {}
                content = json.loads((item.get("body") or {}).get("content") or "{}")
                content = content.get("zh_cn", content)
                matches = (item.get("message_id") == mid and item.get("msg_type") == "post"
                           and not item.get("deleted") and content.get("title") == title
                           and readback_blocks(content) == blocks)
            except Exception:
                matches = False
            if not matches:
                raise PreviewUnverified(mid)
        return mid
    return send_preview


def _alex_open_id() -> str:
    from .. import notifycat, notifyfeishu as NF
    from ..config import registry
    table = notifycat.load()
    cat = table.categories["idle"]
    return NF.targets_for(cat, table.bots[cat.bot], registry(), only=(OWNER,))[0].receive_id


def research_price(it: dict) -> tuple[float | None, str]:
    """No price given: identify + search used-market prices for the same model + code verification -> (suggested list price, basis). No credible price -> (None, basis)."""
    from . import research as R
    d = it["draft"]
    ch = d["chat"]
    def research_text(text: str) -> str:
        text = S.hide_deal_pickup(text, " ")
        for _, value in sorted(S.findings(text), key=lambda hit: -len(hit[1])):
            text = text.replace(value, " ")
        return text.strip()

    name = f"{it['name']}(Alex 原话:{ch.get('said', '')};广告标题:{d.get('title', '')})"
    item = {**it, "name": research_text(name), "notes": research_text(it.get("notes") or ""),
            "condition": d.get("condition") or "", "floor_cad": None if d.get("price_cad") else it.get("floor_cad")}
    sug = R.investigate(item, list(ch.get("photos") or [])[:4])["suggestion"]
    return (sug["list_cad"], str(sug.get("basis", ""))) if sug.get("ok") else (None, str(sug.get("basis", "")))


def real_ctx(store: Store, fs, *, research: Callable | None = None) -> Ctx:
    return Ctx(store=store, fetch=lambda mid, key: fs.message_resource(mid, key), send_preview=preview_sender(fs, verify=True),
               inbox=Inbox(inbox_path()), photo_root=photo_root(), research=research,
               send_verified_preview=preview_sender(fs, verify=True))
