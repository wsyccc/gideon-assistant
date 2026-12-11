# -*- coding: utf-8 -*-
"""Deals buy planning · material, stacking-plan checks, pricing and the DM (design docs/design/deals-buy-plan.md).

- `Material`: one numbered item [n] per piece of material (source id, title, body, link, date; merchant prices / portal
  rates carry structured fields for the fallback path);
- `prompt`: the model prompt (numbered material, points valuation table, tax assumptions), asking for one JSON (`KEYS`);
- `check`: verify the returned plan layer by layer - numbers appear in the cited material, valid combinations, points have a
  valuation, steps cite [n], no links / paths;
- `compute`: code computes the final price (never the model's price), keeping a formula per layer; layers the owner must
  confirm (card offers / sign-up bonuses / anything with needs) are listed separately as "extra savings";
- `make_plan` / `fallback_plan`: rank "cheapest now" + alternatives; if all model tiers fail, build a baseline path from
  structured material;
- `render` / `problem`: DM body (three plain-language sections + <= 5 detail lines) and pre-push checks; `summary` /
  `signature` for job records and tracking comparisons.
The prompt, check reasons (fed back into the Chinese prompt) and DM text are Chinese by design.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .. import plainout
from . import gate as G
from . import sources as S

KEYS = ("paths", "unsure")
KINDS = ("base", "promo", "giftcard", "loyalty", "portal", "card_earn", "card_offer", "signup", "other")
UNSURE_KINDS = ("card_offer", "signup", "other")  # owner must check / new card / confirm: excluded from the final price
NUM_FIELDS = ("amount", "pct", "cap", "min_spend", "points", "per", "per_dollar")
MONEY_FIELDS = ("amount", "cap", "min_spend")
MAX_PATHS, MAX_LAYERS, MAX_STEPS, MAX_RISKS, MAX_UNSURE = 3, 8, 6, 4, 4
TITLE_MAX, WHAT_MAX, STEP_MAX, NEEDS_MAX, RISK_MAX, MERCHANT_MAX = 40, 60, 140, 80, 120, 30
HEAD_MAX = 80  # conclusion sentence cap (plainout: conclusion <= 80 chars)
MATERIAL_MAX = 24_000  # total material (chars); fits a local model's context too
MATERIAL_ONE_MAX = 1_600
CUR_UNITS = {"CA": {"CAD"}, "US": {"USD"}, "CN": {"CNY"}}
SYMBOL = {"CA": "$", "US": "US$", "CN": "¥"}
CITE_RE = re.compile(r"〔\s*(\d{1,3})\s*〕")
URLISH_RE = re.compile(r"https?://|www\.|\b[a-z0-9-]+\.(?:com|ca|cn|net|org)\b", re.I)
NUM_RE = re.compile(r"(?<![\d.])\d(?:[\d,]*\d)?(?:\.\d+)?")
NUMS = "①②③④⑤⑥"
WORD_RE = re.compile(r"[\W_]+")


@dataclass
class Material:
    n: int
    source: str  # source id (from the source table, or portals / prices / registry)
    title: str
    text: str
    url: str
    when: str = ""  # ISO time (posted / read)
    kind: str = "lead"          # lead / price / rate / registry
    data: dict = field(default_factory=dict)   # price: merchant / amount / regular / cond;rate: portal / merchant / pct / pays

    def blob(self) -> str:
        return f"{self.title}\n{self.text}"


def number(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
        return None
    return float(v)


def _plain_nums(text: str) -> set[float]:
    out = set()
    for m in NUM_RE.finditer(G.URL_RE.sub(" ", text or "")):
        try:
            out.add(round(float(m.group(0).replace(",", "")), 2))
        except ValueError:
            pass
    return out


def _in_text(field_: str, x: float, text: str, country: str) -> bool:
    """Is this number in the material text: amounts need a currency (overlapping this country's currency), percentages
    need %, points / multipliers / per-dollar values match by number."""
    if field_ in MONEY_FIELDS:
        cur = CUR_UNITS.get(country, {"CAD", "USD", "CNY"})
        return any(abs(v - x) < 0.006 and (u & cur) for _, v, u in G.money(text))
    if field_ == "pct":
        return any(abs(v - x) < 0.006 and "pct" in u for _, v, u in G.money(text)) or \
            bool(re.search(rf"(?<![\d.]){re.escape(_fmt_num(x))}\s*(?:percent|个百分点|% ?)", text, re.I))
    return any(abs(v - x) < 0.006 for v in _plain_nums(text))


def _fmt_num(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else f"{x:g}"


# ---------------------------------------------------------------- prompt (Chinese by design: the model writes Chinese for the owner)

PROMPT = """你是撸毛高手,帮 Alex 找「{label}」现在能操作的最便宜买法。下面是代码按各来源查好的材料,每条编号〔n〕。
要求:
1. 只用材料里的事实;每个数字(标价、百分比、上限、门槛、积分、倍数)都必须原样出现在你引的那条材料里,⛔ 凭记忆补数字或手段。
2. 设计 1–3 条路径,每条:在哪下单(merchant)、怎么付(pay:card = 直接刷卡;giftcard = 先买礼品卡再用礼品卡付)、
   逐层叠加(layers)、照着做的步骤(steps,1–6 步,每步末尾引〔n〕,写清先买什么礼品卡在哪买、用哪张卡、走哪个返利网、激活哪个 offer、在哪下单)、风险(risks,每条引〔n〕)。
3. 层 kind 只能是:base(标价,税前,恰好一层,amount)、promo(商家减价:pct 或 amount,可 cap / min_spend)、
   giftcard(买礼品卡的折扣 pct,可 cap,只在 pay=giftcard)、loyalty(买礼品卡时店家送的积分:points + per 表示每 per 元送 points 点,或 per_dollar;program;可 cap;只在 pay=giftcard)、
   portal(返利网:pct 现金,或 per_dollar + program)、card_earn(刷卡积分:per_dollar + program)、
   card_offer(信用卡 offer,如 Amex Offers:amount 或 pct + cap,可 min_spend;at = merchant 表示在下单的商家刷卡,只在 pay=card;at = giftcard_store 表示在买礼品卡的店刷卡)、
   signup(开新卡奖励:amount 或 points + program,min_spend)、other(以旧换新 / 价保等:amount)。
   每层:what(≤60 字白话)、ref(引的材料编号列表)、数值字段只填用到的、needs(要 Alex 自己看 / 做的事,如「在 Amex App 的 Offers 里看有没有 Best Buy」,可空)。
4. program 只能用下面估值表里的 id;没有估值的积分不要算进去,写进 unsure。
5. 读不到的东西(Amex Offers 是否被定向、Alex 手上有哪些卡)写进 needs 或 unsure,⛔ 假设他有。
6. ⛔ 写链接 / 网址;⛔ 自己算到手价(代码会算)。
国家:{country};税:{tax};{wallet}
预算:{budget};能接受的渠道:{channels}(不在里面的渠道 ⛔ 推荐;超预算的路径在 risks 里写明超了)
积分估值(分 / 点):{vals}
{jargon}
材料:
{materials}

只输出一个 JSON 对象,键:paths、unsure。形如
{{"paths":[{{"title":"Best Buy 下单 + 返利网","merchant":"Best Buy 加拿大站","pay":"card","layers":[{{"kind":"base","what":"256GB 新机标价","amount":1749.99,"ref":[2]}},{{"kind":"portal","what":"返利网 2%","pct":2,"ref":[5]}}],"steps":["先登录返利网点进 Best Buy〔5〕","在 Best Buy 下单〔2〕"],"risks":["返利可能排除手机〔5〕"]}}],"unsure":["不知道 Alex 有没有 Amex 卡"]}}
"""


def material_block(mats: list[Material], now: datetime) -> str:
    out, used = [], 0
    for m in mats:
        body = " ".join((m.text or "").split())[:MATERIAL_ONE_MAX]
        line = f"〔{m.n}〕[{m.source} · {day(m.when, now) or '日期不明'}] {m.title}\n{body}"
        if used + len(line) > MATERIAL_MAX:
            break
        out.append(line)
        used += len(line)
    return "\n\n".join(out)


def vals_line(vals: dict) -> str:
    return ";".join(f"{k}={v['cents']:g}({v['name']})" for k, v in sorted(vals.items()))


def prompt(label: str, country: str, mats: list[Material], vals: dict, tax: dict, now: datetime, *, jargon: str = "",
           wallet: tuple[str, ...] = (), budget: str = "", channels: tuple[str, ...] = ()) -> str:
    w = f"Alex 手上的卡:{'、'.join(wallet)}" if wallet else "不知道 Alex 手上有哪些卡(按「如果你有 X 卡」写进 needs)"
    return PROMPT.format(label=label, country=country, tax=tax.get("label") or tax.get("note") or "不算",
                         wallet=w, vals=vals_line(vals), jargon=jargon or "", materials=material_block(mats, now),
                         budget=budget or "不限", channels="、".join(channels) or "不限")


# ---------------------------------------------------------------- checks (reasons are fed back into the Chinese prompt)

def _refs(v, ns: set[int]) -> list[int] | None:
    if not isinstance(v, list) or not v or not all(isinstance(x, int) and not isinstance(x, bool) for x in v):
        return None
    return v if all(x in ns for x in v) else None


def _text_ok(s, cap: int) -> bool:
    return isinstance(s, str) and 0 < len(s.strip()) <= cap and not URLISH_RE.search(s) and not plainout.JARGON_RE.search(s)


def _layer_problem(i: int, ly: dict, pay: str, mats: dict[int, Material], vals: dict, country: str) -> str | None:
    w = f"第 {i + 1} 层"
    if not isinstance(ly, dict):
        return f"{w} 不是对象"
    kind = ly.get("kind")
    if kind not in KINDS:
        return f"{w} kind 不认识:{kind!r}"
    if not _text_ok(ly.get("what"), WHAT_MAX):
        return f"{w}({kind})what 要 1–{WHAT_MAX} 字白话、不带链接"
    refs = _refs(ly.get("ref"), set(mats))
    if refs is None:
        return f"{w}({kind})ref 要是给你的材料编号列表"
    if ly.get("needs") not in (None, "") and not _text_ok(ly.get("needs"), NEEDS_MAX):
        return f"{w}({kind})needs 太长或带链接"
    nums = {}
    for f in NUM_FIELDS:
        if ly.get(f) is None:
            continue
        x = number(ly.get(f))
        if x is None:
            return f"{w}({kind}){f} 要是正数"
        nums[f] = x
    if nums.get("pct", 0) > 100:
        return f"{w}({kind})pct 超过 100"
    prog = ly.get("program")
    if prog is not None and not isinstance(prog, str):
        return f"{w}({kind})program 要是估值表里的一个 id(字符串)"
    need = {"base": ("amount",), "giftcard": ("pct",), "card_earn": ("per_dollar",), "other": ("amount",)}.get(kind, ())
    for f in need:
        if f not in nums:
            return f"{w}({kind})缺 {f}"
    if kind == "promo" and ("pct" in nums) == ("amount" in nums):
        return f"{w}(promo)pct 和 amount 只能填一个"
    if kind == "loyalty" and not (("points" in nums and "per" in nums) or "per_dollar" in nums):
        return f"{w}(loyalty)要 points + per 或 per_dollar"
    if kind == "portal" and not ("pct" in nums or "per_dollar" in nums):
        return f"{w}(portal)要 pct 或 per_dollar"
    if kind == "card_offer" and not ("amount" in nums or ("pct" in nums and "cap" in nums)):
        return f"{w}(card_offer)要 amount,或 pct + cap"
    if kind == "signup" and not ("amount" in nums or "points" in nums):
        return f"{w}(signup)要 amount 或 points"
    points_based = kind in ("loyalty", "card_earn") or (kind == "portal" and "per_dollar" in nums) or \
        (kind == "signup" and "points" in nums and "amount" not in nums)
    if points_based and prog not in vals:
        return f"{w}({kind})program {prog!r} 不在估值表里(没估值的积分写进 unsure)"
    if kind in ("giftcard", "loyalty") and pay != "giftcard":
        return f"{w}({kind})只在 pay = giftcard(用礼品卡付)的路径里"
    at = ly.get("at") or "merchant"
    if kind == "card_offer" and at not in ("merchant", "giftcard_store"):
        return f"{w}(card_offer)at 只能是 merchant / giftcard_store"
    if kind == "card_offer" and at == "merchant" and pay != "card":
        return f"{w}(card_offer)在下单商家的卡 offer 只在 pay = card(用礼品卡付就刷不到卡)"
    if kind == "card_offer" and at == "giftcard_store" and pay != "giftcard":
        return f"{w}(card_offer)at = giftcard_store 只在 pay = giftcard"
    if kind == "base" and any(mats[n].data.get("monthly") for n in refs):  # citing one other item alongside doesn't help either
        return f"{w}(base)引的是运营商分期的月供,不是一次付清的标价"
    prices = [mats[n].data.get("amount") for n in refs if mats[n].kind == "price"]
    if kind == "base" and prices and not any(abs(float(a) - nums.get("amount", -1)) < 0.006 for a in prices if number(a)):
        return f"{w}(base)引了商家价,标价要等于那条的现价(⛔ 原价 / 别的金额)"
    if kind == "portal" and "pct" in nums and not (ly.get("needs") or "").strip():
        for n in refs:  # cashback limited to some categories / excluding this product / new users only: never count in full
            d = mats[n].data
            if mats[n].kind == "rate" and (EXCLUDED_RE.search(str(d.get("excluded") or "")) or d.get("new_user")
                                          or (d.get("upto") and abs(nums["pct"] - float(d.get("general") or -1)) >= 0.006)):
                return f"{w}(portal)引的费率只限部分品类 / 排除了这类商品 / 新用户限定:用通用费率,拿不准写进 needs"
    blob = "\n".join(mats[n].blob() for n in refs)
    for f, x in nums.items():
        if not _in_text(f, x, blob, country):
            return f"{w}({kind}){f} = {_fmt_num(x)} 在引的材料〔{'〕〔'.join(map(str, refs))}〕里找不到" + (
                "(金额要带货币符号 / 单位)" if f in MONEY_FIELDS else "(百分比要带 %)" if f == "pct" else "")
    return None


def check(data, mats: list[Material], vals: dict, country: str) -> str | None:
    """Returned JSON valid -> None; invalid -> plain reason (fed into the prompt for a same-tier retry)."""
    if not isinstance(data, dict) or set(KEYS) - set(data):
        return f"要一个 JSON 对象,键:{'、'.join(KEYS)}"
    by = {m.n: m for m in mats}
    paths = data.get("paths")
    if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_PATHS:
        return f"paths 要 1–{MAX_PATHS} 条"
    un = data.get("unsure")
    if not isinstance(un, list) or len(un) > MAX_UNSURE or not all(_text_ok(u, RISK_MAX) for u in un):
        return f"unsure 要 ≤{MAX_UNSURE} 条白话(不带链接)"
    for k, p in enumerate(paths):
        w = f"第 {k + 1} 条路径"
        if not isinstance(p, dict):
            return f"{w} 不是对象"
        if not _text_ok(p.get("title"), TITLE_MAX) or not _text_ok(p.get("merchant"), MERCHANT_MAX):
            return f"{w} title(≤{TITLE_MAX} 字)/ merchant(≤{MERCHANT_MAX} 字)要白话、不带链接"
        pay = p.get("pay")
        if pay not in ("card", "giftcard"):
            return f"{w} pay 只能是 card / giftcard"
        layers = p.get("layers")
        if not isinstance(layers, list) or not 1 <= len(layers) <= MAX_LAYERS:
            return f"{w} layers 要 1–{MAX_LAYERS} 层"
        if sum(1 for ly in layers if isinstance(ly, dict) and ly.get("kind") == "base") != 1:
            return f"{w} 要恰好一层 base(标价)"
        for kind in ("portal", "card_earn", "giftcard"):
            if sum(1 for ly in layers if isinstance(ly, dict) and ly.get("kind") == kind) > 1:
                return f"{w} {kind} 只能有一层"
        for i, ly in enumerate(layers):
            why = _layer_problem(i, ly, pay, by, vals, country)
            if why:
                return f"{w}:{why}"
        seen = set()
        for ly in layers:  # two layers with the same source and number = double counting (could yield a negative price; compared after type checks)
            sig = (ly["kind"], tuple(sorted(set(ly["ref"]))), tuple(number(ly.get(f)) for f in NUM_FIELDS))
            if sig in seen:
                return f"{w} 有两层一模一样(同一出处同样的数字),只能算一次"
            seen.add(sig)
        steps = p.get("steps")
        if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
            return f"{w} steps 要 1–{MAX_STEPS} 步"
        for j, s in enumerate(steps):
            if not _text_ok(s, STEP_MAX) or not CITE_RE.search(s):
                return f"{w} 第 {j + 1} 步要 ≤{STEP_MAX} 字、末尾引〔n〕、不带链接 / 路径"
            if any(int(x) not in by for x in CITE_RE.findall(s)):
                return f"{w} 第 {j + 1} 步引了不存在的材料编号"
        risks = p.get("risks") or []
        if not isinstance(risks, list) or len(risks) > MAX_RISKS:
            return f"{w} risks 要 ≤{MAX_RISKS} 条"
        for s in risks:
            if not _text_ok(s, RISK_MAX) or not CITE_RE.search(s) or any(int(x) not in by for x in CITE_RE.findall(s)):
                return f"{w} 风险每条要 ≤{RISK_MAX} 字、引给你的〔n〕、不带链接"
    return None


# ---------------------------------------------------------------- pricing

def money(x: float, country: str) -> str:
    return f"{SYMBOL.get(country, '$')}{x:,.2f}"


def _pts(x: float) -> str:
    return f"{x:,.0f}"


def compute(path: dict, *, country: str, tax_rate: float, vals: dict) -> dict:
    """One checked path -> computed result (final price, after-tax list total, saved, extra savings needing confirmation,
    per-layer rows with formulas)."""
    layers = [ly for ly in path["layers"] if isinstance(ly, dict)]
    pay = path["pay"]
    def m(x: float) -> str:
        return money(x, country)
    base = next(ly for ly in layers if ly["kind"] == "base")
    B = round(float(base["amount"]), 2)
    rows = [{"kind": "base", "what": base["what"], "ref": base["ref"], "saving": 0.0, "sure": not (base.get("needs") or "").strip(),
             "formula": f"标价 {m(B)}", "needs": base.get("needs") or ""}]
    def sure(ly: dict) -> bool:
        return ly["kind"] not in UNSURE_KINDS and not (ly.get("needs") or "").strip() and not ly.get("targeted")
    B1 = B
    for ly in (x for x in layers if x["kind"] == "promo"):
        if ly.get("min_spend") and B < float(ly["min_spend"]):
            s, f = 0.0, f"没到门槛 {m(float(ly['min_spend']))},不算"
        elif ly.get("pct") is not None:
            raw = B * float(ly["pct"]) / 100
            s = round(min(raw, float(ly["cap"])) if ly.get("cap") else raw, 2)
            f = f"{m(B)} × {_fmt_num(float(ly['pct']))}% = {m(raw)}" + (f",上限 {m(float(ly['cap']))}" if ly.get("cap") and raw > float(ly["cap"]) else "")
        else:
            amt = float(ly["amount"])
            s = round(min(amt, float(ly["cap"])) if ly.get("cap") else amt, 2)
            f = f"减 {m(amt)}" + (f",上限 {m(float(ly['cap']))}" if ly.get("cap") and amt > float(ly["cap"]) else "")
        rows.append({"kind": "promo", "what": ly["what"], "ref": ly["ref"], "saving": s, "sure": sure(ly), "formula": f,
                     "needs": ly.get("needs") or ""})
        if sure(ly):
            B1 = round(max(B1 - s, 0.0), 2)
    T0 = round(B * (1 + tax_rate), 2)
    T = round(B1 * (1 + tax_rate), 2)
    gc = next((x for x in layers if x["kind"] == "giftcard"), None)
    gc_save = 0.0
    if gc is not None:
        cov = min(T, float(gc["cap"])) if gc.get("cap") else T
        gc_save = round(cov * float(gc["pct"]) / 100, 2)
        rows.append({"kind": "giftcard", "what": gc["what"], "ref": gc["ref"], "saving": gc_save, "sure": sure(gc),
                     "formula": f"{m(cov)} 礼品卡 × {_fmt_num(float(gc['pct']))}% = {m(gc_save)}", "needs": gc.get("needs") or ""})
    gc_cost = round(T - (gc_save if gc is not None and sure(gc) else 0.0), 2)
    charged = gc_cost if pay == "giftcard" else T
    for ly in layers:
        k = ly["kind"]
        if k in ("base", "promo", "giftcard"):
            continue
        v = vals.get(ly.get("program") or "", {})
        cents = float(v.get("cents") or 0)
        f, s = "", 0.0
        if k == "loyalty":
            elig = min(T, float(ly["cap"])) if ly.get("cap") else T
            if ly.get("points") is not None and ly.get("per") is not None:
                pts = math.floor(elig / float(ly["per"])) * float(ly["points"])
                f = f"{m(elig)} 每 {m(float(ly['per']))} 送 {_pts(float(ly['points']))} 点 = {_pts(pts)} 点"
            else:
                pts = elig * float(ly["per_dollar"])
                f = f"{m(elig)} × {_fmt_num(float(ly['per_dollar']))} 点 / 元 = {_pts(pts)} 点"
            s = round(pts * cents / 100, 2)
            f += f" × {cents:g} 分 = {m(s)}"
        elif k == "portal":
            if ly.get("pct") is not None:
                raw = B1 * float(ly["pct"]) / 100
                s = round(min(raw, float(ly["cap"])) if ly.get("cap") else raw, 2)
                f = f"税前 {m(B1)} × {_fmt_num(float(ly['pct']))}% = {m(raw)}" + (
                    f",上限 {m(float(ly['cap']))}" if ly.get("cap") and raw > float(ly["cap"]) else "")
            else:
                pts = B1 * float(ly["per_dollar"])
                raw = pts * cents / 100
                s = round(min(raw, float(ly["cap"])) if ly.get("cap") else raw, 2)  # points cashback is capped too
                f = f"税前 {m(B1)} × {_fmt_num(float(ly['per_dollar']))} 点 / 元 = {_pts(pts)} 点 × {cents:g} 分 = {m(raw)}" + (
                    f",上限 {m(float(ly['cap']))}" if ly.get("cap") and raw > float(ly["cap"]) else "")
        elif k == "card_earn":
            pts = charged * float(ly["per_dollar"])
            s = round(pts * cents / 100, 2)
            f = f"卡上实付 {m(charged)} × {_fmt_num(float(ly['per_dollar']))} 点 / 元 = {_pts(pts)} 点 × {cents:g} 分 = {m(s)}"
        elif k == "card_offer":
            spent = T if (ly.get("at") or "merchant") == "merchant" else gc_cost
            if ly.get("min_spend") and spent < float(ly["min_spend"]):
                s, f = 0.0, f"刷 {m(spent)} 没到门槛 {m(float(ly['min_spend']))},不算"
            elif ly.get("amount") is not None:
                s, f = round(float(ly["amount"]), 2), f"返 {m(float(ly['amount']))}"
            else:
                raw = spent * float(ly["pct"]) / 100
                s = round(min(raw, float(ly["cap"])), 2)
                f = f"{m(spent)} × {_fmt_num(float(ly['pct']))}% = {m(raw)},上限 {m(float(ly['cap']))}"
        elif k == "signup":
            if ly.get("amount") is not None:
                s, f = round(float(ly["amount"]), 2), f"奖励 {m(float(ly['amount']))}"
            else:
                s = round(float(ly["points"]) * cents / 100, 2)
                f = f"{_pts(float(ly['points']))} 点 × {cents:g} 分 = {m(s)}"
            if ly.get("min_spend"):
                f += f"(要刷满 {m(float(ly['min_spend']))})"
        elif k == "other":
            s, f = round(float(ly["amount"]), 2), f"省 {m(float(ly['amount']))}"
        rows.append({"kind": k, "what": ly["what"], "ref": ly["ref"], "saving": s, "sure": sure(ly), "formula": f,
                     "needs": ly.get("needs") or "", **({"program": ly.get("program")} if ly.get("program") else {})})
    later = sum(r["saving"] for r in rows if r["sure"] and r["kind"] not in ("base", "promo"))
    final = round(max(T - later, 0.0), 2)
    extra = round(sum(r["saving"] for r in rows if not r["sure"]), 2)
    saved = round(T0 - final, 2)
    return {"title": path["title"], "merchant": path["merchant"], "pay": pay, "steps": list(path["steps"]),
            "risks": list(path.get("risks") or []), "base": B, "pretax": B1, "list_total": T0, "total": T, "final": final,
            "saved": saved, "pct": round(saved / T0 * 100, 1) if T0 else 0.0, "extra": extra, "rows": rows,
            "refs": sorted({n for r in rows for n in r["ref"]})}


def _srcs(c: dict, by: dict) -> None:
    """Record each row's source identity (the signature uses it; baseline and summarised plans agree, so the same cashback
    computed differently isn't mistaken for a new tactic)."""
    for r in c["rows"]:
        r["srcs"] = sorted({(by[n].url or f"{by[n].source}:{by[n].title}") for n in r["ref"] if n in by})


def channel_ok(merchant: str, channels: tuple[str, ...]) -> bool:
    """This merchant is within the accepted channels (不限 = any; "官网" (official store) excludes retailers like Best Buy)."""
    chs = [c for c in channels or () if c not in ("不限", "开箱 / 翻新", "海淘 / 代购")]
    if not channels or "不限" in channels or not chs:
        return True
    low = (merchant or "").lower()
    return any(c.lower().split(" ")[0] in low for c in chs if c != "官网")


EXCLUDED_RE = re.compile(r"(?i)apple|iphone|ipad|mac\b|phone|cell|mobile|手机|电子|electronics")
TARGETED_RE = re.compile(r"(?i)targeted|\bYMMV\b|定向|不一定有|offer in (?:the )?app|load(?:ed)? (?:the )?offer|看有没有")


def make_plan(data: dict, mats: list[Material], *, country: str, tax_rate: float, vals: dict) -> dict:
    """Checked JSON -> plan (sorted by final price; first = cheapest now). Layers whose cited material says "targeted" are
    excluded from the final price (relying only on the model's needs field let targeted promos count in full)."""
    by = {m.n: m for m in mats}
    paths = []
    for p in data["paths"]:
        p = {**p, "layers": [{**ly, "targeted": ly.get("kind") != "base" and any(TARGETED_RE.search(by[n].blob()) for n in ly["ref"] if n in by)}
                             for ly in p["layers"]]}
        c = compute(p, country=country, tax_rate=tax_rate, vals=vals)
        _srcs(c, by)
        for r in c["rows"]:
            if any(ly.get("targeted") and ly["what"] == r["what"] for ly in p["layers"]) and not r.get("needs"):
                r["needs"] = "材料说是定向的,要在 App 里看你有没有"
        paths.append(c)
    paths.sort(key=lambda x: (not x["rows"][0]["sure"], x["final"], len(x["steps"])))
    return {"paths": paths, "unsure": list(data.get("unsure") or []), "degraded": False, "why": ""}


def refurb_ok(channels: tuple[str, ...]) -> bool:
    """Any channel, or refurbished / open-box explicitly accepted."""
    return not channels or "不限" in channels or any("翻新" in c or "开箱" in c for c in channels)


def fallback_plan(mats: list[Material], *, country: str, tax_rate: float, vals: dict, why: str,
                  channels: tuple[str, ...] = ()) -> dict:
    """Model produced nothing: code builds a baseline path from structured material (lowest merchant price + that merchant's
    highest cash portal), all cited; no merchant price -> no path."""
    prices = [m for m in mats if m.kind == "price" and number(m.data.get("amount"))
              and (refurb_ok(channels) or str(m.data.get("cond") or "新机").startswith("新机"))  # no refurbished unless the owner accepted it
              and channel_ok(str(m.data.get("merchant") or ""), channels)]  # "official store only" must not get Best Buy
    if not prices:
        return {"paths": [], "unsure": [], "degraded": True, "why": why}
    new = [m for m in prices if str(m.data.get("cond") or "新机").startswith("新机")]
    p = min(new or prices, key=lambda m: m.data["amount"])  # new devices first; open-box / refurbished only when no new one exists
    merch = str(p.data.get("merchant") or "")
    cond = str(p.data.get("cond") or "")
    # generic rate only (base_pct, never the top-category tier); exclusions mentioning phones / Apple are not deducted
    rates = [m for m in mats if m.kind == "rate" and m.data.get("pays") == "cash" and number(m.data.get("general"))
             and m.data.get("domain") == p.data.get("domain") and not EXCLUDED_RE.search(str(m.data.get("excluded") or ""))
             and not m.data.get("new_user")]
    layers = [{"kind": "base", "what": str(p.data.get("name") or p.title)[:WHAT_MAX], "amount": p.data["amount"], "ref": [p.n]}]
    steps = [f"在 {merch} 下单〔{p.n}〕"]
    if rates:
        r = max(rates, key=lambda m: m.data["general"])
        layers.append({"kind": "portal", "what": f"{r.data.get('portal')} 通用返 {_fmt_num(r.data['general'])}%", "pct": r.data["general"], "ref": [r.n]})
        steps.insert(0, f"先登录 {r.data.get('portal')} 再点进 {merch}〔{r.n}〕")
    path = {"title": f"{merch} 直接买" + (f"({cond})" if cond and cond != "新机" else "") + (" + 返利网" if rates else ""),
            "merchant": merch, "pay": "card", "layers": layers,
            "steps": steps, "risks": []}
    c = compute(path, country=country, tax_rate=tax_rate, vals=vals)
    _srcs(c, {m.n: m for m in mats})
    return {"paths": [c], "unsure": [], "degraded": True, "why": why}


# ---------------------------------------------------------------- DM (owner-facing, Chinese by design)

def day(iso: str, now: datetime) -> str:
    """ISO time -> household-time-zone date like "12月1日" (Dec 1; year added across years); date-only values (registry check dates)
    stay that day - never treat them as UTC midnight and shift to the previous day."""
    from ..timeutil import home_tz
    s = str(iso or "")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        y, mo, d = (int(x) for x in s.split("-"))
        return f"{mo}月{d}日" if y == now.astimezone(home_tz()).year else f"{y}年{mo}月{d}日"
    try:
        t = datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return ""
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    lt, n = t.astimezone(home_tz()), now.astimezone(home_tz())
    return f"{lt.month}月{lt.day}日" if lt.year == n.year else f"{lt.year}年{lt.month}月{lt.day}日"


def _cite(refs) -> str:
    return "".join(f"〔{n}〕" for n in refs)


def _clip(s: str, cap: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= cap else s[:cap - 1] + "…"


def render(*, label: str, item: str, country: str, plan: dict, mats: list[Material], table: S.Table | None, results: dict,
           extra_names: dict, tax: dict, vals: dict, now: datetime, card_offers: list[dict], track_line: str,
           note: str = "", track: str = "") -> str:
    """DM body: conclusion / what happened / what you need to do + <= 5 detail lines (how computed, risks and things to
    check, alternatives, sources, tracking)."""
    def m(x: float) -> str:
        return money(x, country)
    by = {x.n: x for x in mats}
    cov = coverage(table, results, extra_names)
    ro = "我只读,不替你下单、不激活 offer、不买礼品卡"
    paths = plan.get("paths") or []
    if not paths:
        return "\n".join([f"结论:「{_clip(label, 40)}」这次没找到能算到手价的路径",
                          f"发生了什么:{cov}。没读到这件商品的标价{(',' + plan.get('why')) if plan.get('why') else ''}",
                          "要你做什么:过一阵再问我一次;或者告诉我你看中的商家,我按那家查",
                          f"细节:{track_line}"])
    best = paths[0]
    saved = f"(省 {m(best['saved'])})" if best["saved"] > 0 else ""
    head = ""
    for cap in (24, 16, 10, 6):  # conclusion sentence <= 80 chars (plain-language gate): shorten the path name until it fits
        head = f"结论:{_clip(item, 24)}现在最便宜到手约 {m(best['final'])}{saved}:{_clip(best['title'], cap)}"
        if len(head) - len("结论:") <= HEAD_MAX:
            break
    if plan.get("degraded"):
        head = f"结论:{_clip(item, 24)}还没整理出叠加方案,保底路径到手约 {m(best['final'])}"
    happened = (f"发生了什么:{cov}。到手价是代码按每层出处算的(含税标价 {m(best['list_total'])},{tax.get('label') or tax.get('note') or '没算税'})"
                + (f";{note}" if note else "") + ";论坛 / 群里的说法还没核实")
    if plan.get("degraded"):
        happened += f";这次没整理成叠加方案:{plan.get('why') or '模型没交回合格的结果'}"
    steps = " ".join(f"{NUMS[i]} {_clip(s, STEP_MAX)}" for i, s in enumerate(best["steps"][:len(NUMS)]))
    todo = f"要你做什么:照这样办:{steps};{ro}"
    rows = best["rows"]
    calc = "细节:怎么算:" + ";".join(f"{r['what']}:{r['formula']}{_cite(r['ref'])}" + ("" if r["sure"] else "(要你确认,没算进到手价)")
                                      for r in rows) + f";到手约 {m(best['final'])}"
    if best["extra"] > 0:
        calc += f";要你确认的那几项都拿到再省 {m(best['extra'])}"
    used = {r.get("program") for p in paths for r in p["rows"] if r.get("program")}
    if used:
        calc += ";估值:" + "、".join(f"{vals[u]['name']} 按 {vals[u]['cents']:g} 分 / 点" for u in sorted(used) if u in vals)
    look = [r["needs"] for r in rows if r.get("needs")]
    offers = [f"{o['name']}:{o['where']}" for o in card_offers]
    risk = "细节:风险和要你自己看的:" + ";".join([*(_clip(s, RISK_MAX) for s in best["risks"]),
                                              *(f"要你看:{_clip(x, NEEDS_MAX)}" for x in look),
                                              *(f"卡 offer 我读不到,去 {o}" for o in offers[:2]),
                                              *(f"拿不准:{_clip(u, RISK_MAX)}" for u in plan.get("unsure") or [])] or ["没有特别的风险记录"])
    alts = paths[1:3]
    alt = "细节:备选:" + (";".join(f"{i + 1}. {_clip(p['title'], 30)},到手约 {m(p['final'])}(贵 {m(p['final'] - best['final'])})"
                                  f"{_cite(p['refs'][:3])}" for i, p in enumerate(alts)) if alts else "这次只算出这一条")
    said = [s for p in paths for s in p["steps"] + p["risks"]] + list(plan.get("unsure") or [])
    cited = sorted({n for p in paths for n in p["refs"]} | {int(x) for s in said for x in CITE_RE.findall(s)})
    # chats / mail have no links: write source name + date (no empty parentheses); write links where present
    src = "细节:来源:" + ";".join(f"〔{n}〕{_clip(by[n].title, 40)}" + (f"({by[n].url})" if by[n].url else "")
                                 + f"({source_name(by[n].source, table, extra_names)} · {day(by[n].when, now) or '日期不明'})"
                                 for n in cited if n in by)
    tail = f"细节:{track_line}" + (f";这是追踪〔{track}〕的推送,不想再收,在这条下面回「取消」,我挂起后你再回「做」就停" if track else "")
    return "\n".join([head, happened, todo, calc, risk, alt, src, tail])


def source_name(sid: str, table: S.Table | None, extra_names: dict) -> str:
    s = table.get(sid) if table else None
    return s.name if s else extra_names.get(sid, sid)


def coverage(table: S.Table | None, results: dict, extra_names: dict) -> str:
    """Owner-facing coverage line: every source in the table + this feature's extra lookups, all named."""
    done, skip = [], []
    for s in (table.sources if table else ()):
        r = results.get(s.id) or {}
        st = r.get("status")
        if st == "ok":
            done.append(s.name + (f"({r['note']})" if r.get("note") else ""))
        else:
            skip.append(f"{s.name}({r.get('why') or s.why or '这次没查成'})")
    for sid, name in extra_names.items():
        r = results.get(sid) or {}
        if r.get("status") == "ok":
            done.append(name + (f"({r['note']})" if r.get("note") else ""))
        else:
            skip.append(f"{name}({r.get('why') or '这次没查成'})")
    return "按撸毛来源总表和比价查了:" + ("、".join(done) or "都没查成") + (f";没查:{'、'.join(skip)}" if skip else "")


def problem(text: str, plan: dict, mats: list[Material], table: S.Table | None, results: dict, extra_names: dict) -> str | None:
    """Pre-push checks: plain language; every source named; every [n] has a link and date in the source line; the final
    price in the conclusion = the computed one."""
    why = plainout.problem(text)
    if why:
        return why
    names = [s.name for s in (table.sources if table else ())] + list(extra_names.values())
    miss = [n for n in names if n not in text]
    if miss:
        return f"没点名的来源:{'、'.join(miss)}"
    src = next((ln for ln in text.splitlines() if ln.startswith("细节:来源:")), "")
    by = {m.n: m for m in mats}
    body = "\n".join(ln for ln in text.splitlines() if not ln.startswith("细节:来源:"))
    for n in {int(x) for x in CITE_RE.findall(body)}:
        link = r"\(https?://[^)]+\)" if by.get(n) is None or by[n].url else ""  # material with a link must carry it; chats / mail have none
        if not re.search(rf"〔{n}〕[^;]*{link}[^;]*(?:月\d|日期不明)", src):
            return f"〔{n}〕在来源行里没有链接或日期"
    paths = plan.get("paths") or []
    if paths:
        head = text.splitlines()[0]
        want = money(paths[0]["final"], "CA").lstrip("$")
        if want not in head:
            return "结论里的到手价跟代码算的对不上"
    return None


def summary(plan: dict) -> dict:
    """Summary stored in job records / tracking subscriptions: the cheapest path (name, final price, savings), alternatives,
    tactic signature."""
    paths = plan.get("paths") or []
    best = paths[0] if paths else None
    return {"best": ({"title": best["title"], "final": best["final"], "saved": best["saved"], "pct": best["pct"],
                      "extra": best["extra"]} if best else None),
            "alts": [{"title": p["title"], "final": p["final"]} for p in paths[1:3]],
            "degraded": bool(plan.get("degraded")), "sig": signature(plan)}


def signature(plan: dict, mats: list[Material] | None = None) -> list[str]:
    """Tactic signature (tracking's "new tactic" test): kind + plain name of each layer of each path, deduped and sorted."""
    out = set()
    for p in plan.get("paths") or []:
        for r in p["rows"]:
            if r["kind"] != "base":  # by layer kind + source (not the model's wording, which would make a rephrase look like a new tactic)
                for s in r.get("srcs") or [WORD_RE.sub("", r["what"].lower())[:24]]:
                    out.add(f"{r['kind']}:{s}")
    return sorted(out)
