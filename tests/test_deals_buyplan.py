# -*- coding: utf-8 -*-
"""Deals buy planning · stacking-plan checks and pricing (docs/design/deals-buy-plan.md)."""
from __future__ import annotations

import copy
from datetime import datetime, timezone

import pytest

from gideon import plainout
from gideon.deals import buyplan as BP
from gideon.deals import sources as S

NOW = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
VALS = {"pc-optimum": {"name": "PC Optimum 点", "cents": 0.1}, "aeroplan": {"name": "Aeroplan 点", "cents": 2.0}}
TAX = 0.12


def mats() -> list[BP.Material]:
    return [
        BP.Material(1, "prices", "Apple iPhone 17 Pro Max 256GB - Silver - Unlocked",
                    "Best Buy 加拿大站价格 · Apple iPhone 17 Pro Max 256GB:原价 $1,749.99,现价 $1,749.99(新机)",
                    "https://www.bestbuy.ca/en-ca/product/apple-iphone-17-pro-max-256gb", NOW.isoformat(), "price",
                    {"merchant": "Best Buy 加拿大站", "domain": "bestbuy.ca", "amount": 1749.99}),
        BP.Material(2, "portals", "Rakuten.ca · Best Buy 加拿大站", "Rakuten.ca:Best Buy 加拿大站(bestbuy.ca)现在返 2% 现金",
                    "https://www.rakuten.ca/bestbuy", NOW.isoformat(), "rate",
                    {"portal": "Rakuten.ca", "domain": "bestbuy.ca", "merchant": "Best Buy 加拿大站", "pct": 2.0, "general": 2.0, "pays": "cash"}),
        BP.Material(3, "registry", "Best Buy 礼品卡(加拿大)", "Best Buy 礼品卡(加拿大):BestBuy.ca 买商品都能用",
                    "https://www.bestbuy.ca/en-ca/help/gift-cards", "2026-12-01", "registry"),
        BP.Material(4, "rfd", "[Shoppers] Best Buy gift cards bonus",
                    "Get 5,000 PC Optimum points for every $50 spent on Best Buy gift cards, limit $500 per transaction",
                    "https://forums.redflagdeals.com/shoppers-best-buy-gc-1", "2026-11-28T18:00:00+00:00"),
        BP.Material(5, "registry", "Amex Offers(加拿大卡)", "Amex Offers:我读不到。去 Amex App → Offers 找 Best Buy,登记后再刷。曾有 spend $1,000 get $100",
                    "https://www.americanexpress.com/ca/en/benefits/amex-offers/amex-offers-faqs.html", "2026-12-01", "registry"),
        BP.Material(6, "prices", "Rogers Apple iPhone 17 Pro Max 256GB - Monthly Financing",
                    "Best Buy 加拿大站价格 · Rogers iPhone 17 Pro Max:原价 $53.00,现价 $53.00(运营商分期,价格是月供)",
                    "https://www.bestbuy.ca/en-ca/product/rogers-monthly", NOW.isoformat(), "lead", {"monthly": True, "amount": 53.0}),
    ]


def good() -> dict:
    return {"paths": [
        {"title": "Shoppers 买 Best Buy 礼品卡再下单", "merchant": "Best Buy 加拿大站", "pay": "giftcard",
         "layers": [{"kind": "base", "what": "256GB 新机标价", "amount": 1749.99, "ref": [1]},
                    {"kind": "loyalty", "what": "PC Optimum 每 $50 送 5,000 点", "points": 5000, "per": 50, "program": "pc-optimum",
                     "cap": 500, "ref": [4]},
                    {"kind": "portal", "what": "Rakuten 返 2%", "pct": 2, "ref": [2]}],
         "steps": ["先在 Shoppers 买 Best Buy 礼品卡〔4〕", "登录 Rakuten 再点进 Best Buy〔2〕", "用礼品卡下单〔1〕〔3〕"],
         "risks": ["积分活动是定向的,App 里没有就拿不到〔4〕"]},
        {"title": "直接刷卡 + 返利网", "merchant": "Best Buy 加拿大站", "pay": "card",
         "layers": [{"kind": "base", "what": "256GB 新机标价", "amount": 1749.99, "ref": [1]},
                    {"kind": "portal", "what": "Rakuten 返 2%", "pct": 2, "ref": [2]},
                    {"kind": "card_offer", "what": "Amex Offer 满额返", "amount": 100, "min_spend": 1000, "ref": [5],
                     "needs": "在 Amex App 的 Offers 里看有没有 Best Buy"}],
         "steps": ["登录 Rakuten 再点进 Best Buy〔2〕", "用登记了 offer 的 Amex 付〔5〕"], "risks": []}],
        "unsure": ["不知道 Alex 有没有 Amex 卡"]}


def test_good_plan_passes_and_code_computes_every_layer():
    # Fails if: the final price uses the model's number / gift-card points per $50 aren't floored / points caps aren't applied
    # / cashback computed after tax / card offers needing confirmation enter the final price
    ms = mats()
    assert BP.check(good(), ms, VALS, "CA") is None
    plan = BP.make_plan(good(), ms, country="CA", tax_rate=TAX, vals=VALS)
    best = plan["paths"][0]
    assert best["title"] == "Shoppers 买 Best Buy 礼品卡再下单"
    assert best["list_total"] == 1959.99 and best["total"] == 1959.99
    loy = next(r for r in best["rows"] if r["kind"] == "loyalty")
    assert loy["saving"] == 50.0 and "每 $50.00 送 5,000 点 = 50,000 点" in loy["formula"] and "$500.00" in loy["formula"]
    portal = next(r for r in best["rows"] if r["kind"] == "portal")
    assert portal["saving"] == 35.0 and "税前 $1,749.99" in portal["formula"]
    assert best["final"] == 1874.99 and best["saved"] == 85.0
    alt = plan["paths"][1]
    offer = next(r for r in alt["rows"] if r["kind"] == "card_offer")
    assert offer["sure"] is False and alt["extra"] == 100.0 and alt["final"] == 1924.99  # card offers only go into "extra savings"


@pytest.mark.parametrize("patch,why", [
    (lambda d: d["paths"][0]["layers"][0].update(amount=1699.99), "现价"),  # invented list price (citing a merchant price requires equality)
    (lambda d: d["paths"][0]["layers"][2].update(pct=3), "找不到"),  # invented cashback rate
    (lambda d: d["paths"][0]["layers"][1].update(points=6000), "找不到"),  # invented points amount
    (lambda d: d["paths"][1]["layers"].append({"kind": "giftcard", "what": "礼品卡折扣", "pct": 2, "ref": [2]}), "pay = giftcard"),
    (lambda d: d["paths"][0]["layers"].append({"kind": "card_offer", "what": "Amex", "amount": 100, "ref": [5]}), "刷不到卡"),
    (lambda d: d["paths"][0]["layers"][1].update(program="mr-ca"), "估值表"),  # unvalued points
    (lambda d: d["paths"][0]["layers"].append({"kind": "base", "what": "再一个标价", "amount": 1749.99, "ref": [1]}), "恰好一层"),
    (lambda d: d["paths"][0]["steps"].append("最后确认一下"), "引〔n〕"),  # step without a source
    (lambda d: d["paths"][0]["steps"].append("去 https://bestbuy.ca 下单〔1〕"), "链接"),  # contains a link
    (lambda d: d["paths"][0]["layers"][2].update(ref=[9]), "材料编号"),  # cites non-existent material
    (lambda d: d["paths"][0]["layers"][0].update(amount=-5), "正数"),
    (lambda d: d["paths"][0]["layers"][0].update(amount=53, ref=[6]), "月供"),  # carrier instalment used as list price
    (lambda d: d.pop("unsure"), "键"),
    (lambda d: d["paths"][0].update(pay="cash"), "pay"),
])
def test_check_rejects_made_up_numbers_and_illegal_stacks(patch, why):
    # Fails if: numbers aren't source-checked / gift-card payment still gets the merchant card offer / unvalued points are
    # converted / two list prices / steps without sources / links
    d = copy.deepcopy(good())
    patch(d)
    got = BP.check(d, mats(), VALS, "CA")
    assert got and why in got


def test_money_needs_currency_and_pct_needs_percent_sign():
    # Fails if: material with only "1749.99" (no $) counts as a list-price source; "2 倍" (2x) counts as 2%
    ms = mats()
    ms[0].text = "iPhone 17 Pro Max 256GB 1749.99"
    assert "找不到" in BP.check(good(), ms, VALS, "CA")
    ms = mats()
    ms[1].text = "Rakuten 2 倍积分"
    assert "找不到" in BP.check(good(), ms, VALS, "CA")


def test_card_offer_below_min_spend_and_promo_cap():
    # Fails if: card offers below the spend threshold still count / merchant discounts exceed their cap
    ms = mats()
    ms[0].text += ";现在 10% off,最多减 $100"
    d = good()
    d["paths"][1]["layers"][2]["min_spend"] = 5000
    d["paths"][1]["layers"][2]["what"] = "Amex Offer 满额返"
    ms[4].text += ";spend $5,000"
    d["paths"][0]["layers"].insert(1, {"kind": "promo", "what": "九折最多减 100", "pct": 10, "cap": 100, "ref": [1]})
    assert BP.check(d, ms, VALS, "CA") is None
    plan = BP.make_plan(d, ms, country="CA", tax_rate=TAX, vals=VALS)
    p0 = next(p for p in plan["paths"] if p["pay"] == "giftcard")
    assert p0["pretax"] == 1649.99 and "上限 $100.00" in next(r for r in p0["rows"] if r["kind"] == "promo")["formula"]
    p1 = next(p for p in plan["paths"] if p["pay"] == "card")
    assert next(r for r in p1["rows"] if r["kind"] == "card_offer")["saving"] == 0.0 and p1["extra"] == 0.0


def test_fallback_plan_uses_structured_price_and_best_cash_portal():
    # Fails if: no baseline path when all model tiers fail / the baseline invents layers like gift cards without sources /
    # a price is forced without merchant prices
    plan = BP.fallback_plan(mats(), country="CA", tax_rate=TAX, vals=VALS, why="模型没交回")
    assert plan["degraded"] and len(plan["paths"]) == 1
    p = plan["paths"][0]
    assert [r["kind"] for r in p["rows"]] == ["base", "portal"] and p["final"] == round(1959.99 - 35.0, 2)
    none = BP.fallback_plan([m for m in mats() if m.kind != "price"], country="CA", tax_rate=TAX, vals=VALS, why="x")
    assert none["paths"] == []
    # Regression: new devices come first even when refurbished is cheaper (the baseline once picked a $1,424.99 refurbished unit)
    refurb = BP.Material(7, "prices", "Refurbished (Good) - iPhone 17 Pro Max 256GB", "现价 $1,424.99(翻新)", "https://www.bestbuy.ca/r",
                         NOW.isoformat(), "price", {"merchant": "Best Buy 加拿大站", "domain": "bestbuy.ca", "amount": 1424.99, "cond": "翻新"})
    ms = mats()
    ms[0].data["cond"] = "新机"
    plan = BP.fallback_plan(ms + [refurb], country="CA", tax_rate=TAX, vals=VALS, why="x")
    assert plan["paths"][0]["base"] == 1749.99
    only = BP.fallback_plan([m for m in mats() if m.kind != "price"] + [refurb], country="CA", tax_rate=TAX, vals=VALS, why="x")
    assert only["paths"][0]["base"] == 1424.99 and "(翻新)" in only["paths"][0]["title"]


def table() -> S.Table:
    return S.parse({"source": [
        {"id": "kb-offer", "name": "撸毛知识库", "how": "库", "fits": ["list"], "freshness": "每天", "kind": "kb", "status": "connected", "searcher": "kb"},
        {"id": "rfd", "name": "RFD 论坛", "how": "feed", "fits": ["list"], "freshness": "实时", "kind": "live", "status": "connected", "searcher": "rfd"},
        {"id": "xiaohongshu", "name": "小红书", "how": "小号", "fits": ["method"], "freshness": "实时", "kind": "live", "status": "pending",
         "why": "小号还没登录", "ticket": "bl-535b0d42"}]})


EXTRA = {"portals": "返利网比价", "prices": "商家价格", "registry": "礼品卡和卡 offer 登记"}
RES = {"kb-offer": {"status": "ok", "note": "没有相关的有效条目"}, "rfd": {"status": "ok", "note": "收录的 3 帖"},
       "xiaohongshu": {"status": "pending", "why": "小号还没登录"}, "portals": {"status": "ok"}, "prices": {"status": "ok"},
       "registry": {"status": "ok"}}


def render(plan, ms):
    return BP.render(label="iPhone 17 Pro Max · 加拿大 · 256GB", item="iPhone 17 Pro Max", country="CA", plan=plan, mats=ms, table=table(),
                     results=RES, extra_names=EXTRA, tax={"label": "按 BC 省 GST 5% + PST 7% 算税"}, vals=VALS, now=NOW,
                     card_offers=[{"name": "Amex Offers(加拿大卡)", "where": "Amex App → Offers 找商家 → Register your Card"}],
                     track_line="追踪用:商品 iPhone 17 Pro Max;国家 加拿大;容量 256GB;预算 不限;渠道 不限")


def test_render_is_plain_names_every_source_and_dates_every_cite():
    # Fails if: DM over 8 lines / conclusion over 80 chars / unconnected sources not named / source lines missing link or
    # date / conclusion price differs from the computed one / card offers don't say where to look
    ms = mats()
    plan = BP.make_plan(good(), ms, country="CA", tax_rate=TAX, vals=VALS)
    text = render(plan, ms)
    assert plainout.problem(text) is None and len(text.splitlines()) <= plainout.MAX_LINES
    assert BP.problem(text, plan, ms, table(), RES, EXTRA) is None
    head = text.splitlines()[0]
    assert "$1,874.99" in head and "省 $85.00" in head
    assert "小红书(小号还没登录)" in text and "返利网比价" in text and "Register your Card" in text
    assert "PC Optimum 点 按 0.1 分 / 点" in text and "追踪用:" in text
    assert BP.problem(text.replace("$1,874.99", "$1,800.00", 1), plan, ms, table(), RES, EXTRA)
    assert "没点名" in BP.problem(text.replace("小红书(小号还没登录)", ""), plan, ms, table(), RES, EXTRA)
    bad = text.replace("(https://forums.redflagdeals.com/shoppers-best-buy-gc-1)", "")
    assert "〔4〕" in BP.problem(bad, plan, ms, table(), RES, EXTRA)


def test_linkless_material_named_with_source_and_date():
    # Regression: chat / mail material has no link; once cited, its source line was an empty "()" and the exit check rejected
    # the summary for "[9] has no link";
    # fails if: link-less material gets "()" / ids cited in "uncertain" are missing from source lines / linked material
    # passes without its link
    ms = mats()
    ms.append(BP.Material(7, "wechat", "郑老师VIP群 群友A 11-29 21:40", "Best Buy 礼品卡 Shoppers 有 20 倍", "", "2026-11-29T21:40:00-08:00"))
    d = good()
    d["unsure"] = ["群里说 Shoppers 有 20 倍积分,没核实〔7〕"]
    plan = BP.make_plan(d, ms, country="CA", tax_rate=TAX, vals=VALS)
    text = render(plan, ms)
    assert "〔7〕郑老师VIP群 群友A 11-29 21:40(微信群 · 11月29日)" in text.replace("wechat", "微信群") or "〔7〕郑老师VIP群" in text
    assert "()" not in text and BP.problem(text, plan, ms, table(), RES, EXTRA) is None


def test_render_degraded_and_empty_say_so():
    # Fails if: the baseline path poses as a summarised stacking plan / a path is invented without prices
    ms = mats()
    plan = BP.fallback_plan(ms, country="CA", tax_rate=TAX, vals=VALS, why="模型没交回合格的结果")
    text = render(plan, ms)
    assert "还没整理出叠加方案" in text.splitlines()[0] and plainout.problem(text) is None
    empty = render({"paths": [], "degraded": True, "why": "没读到"}, ms)
    assert "没找到能算到手价的路径" in empty and plainout.problem(empty) is None


def test_prompt_has_materials_and_valuations_but_no_links():
    # Fails if: the prompt hands material links (mailbox message links) to the model / no valuation table / JSON-only not required
    p = BP.prompt("iPhone 17 Pro Max · 加拿大 · 256GB", "加拿大", mats(), VALS, {"label": "BC 12%"}, NOW)
    assert "〔4〕" in p and "5,000 PC Optimum points" in p and "pc-optimum=0.1" in p and "只输出一个 JSON 对象" in p
    assert "https://" not in p.split("材料:", 1)[1]


def test_signature_and_summary():
    # Fails if: the summary doesn't store the cheapest path / the signature only looks at path names (a rephrase looks like
    # a new tactic)
    plan = BP.make_plan(good(), mats(), country="CA", tax_rate=TAX, vals=VALS)
    s = BP.summary(plan)
    assert s["best"]["final"] == 1874.99 and s["alts"][0]["final"] == 1924.99 and not s["degraded"]
    # signature = layer kind + source (model wording would make a rephrase look like a new tactic)
    assert "loyalty:https://forums.redflagdeals.com/shoppers-best-buy-gc-1" in s["sig"] and all(x.split(":")[0] != "base" for x in s["sig"])
    d = good()
    d["paths"][0]["layers"][1]["what"] = "Shoppers 积分活动(换个说法)"
    assert BP.summary(BP.make_plan(d, mats(), country="CA", tax_rate=TAX, vals=VALS))["sig"] == s["sig"]


# ---------------------------------------------------------------- regression locks from code review

def test_round1_targeted_duplicate_monthly_program_and_points_cap():
    # Fails if: points promos marked targeted in the material enter the final price in full / the same discount from one
    # source filled twice yields a negative price / citing one non-instalment item makes an instalment the list price /
    # program as an array raises TypeError / points cashback isn't capped
    ms = mats()
    ms[3].text += ", targeted offer in the app"
    plan = BP.make_plan(good(), ms, country="CA", tax_rate=TAX, vals=VALS)
    p0 = next(p for p in plan["paths"] if p["pay"] == "giftcard")
    loy = next(r for r in p0["rows"] if r["kind"] == "loyalty")
    assert loy["sure"] is False and "定向" in loy["needs"] and p0["final"] == 1924.99 and p0["extra"] == 50.0
    d = good()
    promo = {"kind": "promo", "what": "九折", "pct": 10, "ref": [1]}
    ms2 = mats()
    ms2[0].text += ";10% off"
    d["paths"][0]["layers"][1:1] = [dict(promo), dict(promo)]
    assert "一模一样" in BP.check(d, ms2, VALS, "CA")
    d = good()
    d["paths"][0]["layers"][0]["ref"] = [1, 6]
    assert "月供" in BP.check(d, mats(), VALS, "CA")
    d = good()
    d["paths"][0]["layers"][1]["program"] = ["pc-optimum"]
    assert "字符串" in BP.check(d, mats(), VALS, "CA")
    ms3 = mats()
    ms3[1].text += ";Aeroplan 2 points per $1, max $10"
    d = good()
    d["paths"][1]["layers"][1] = {"kind": "portal", "what": "Aeroplan 每元 2 点", "per_dollar": 2, "program": "aeroplan", "cap": 10, "ref": [2]}
    assert BP.check(d, ms3, VALS, "CA") is None
    alt = next(p for p in BP.make_plan(d, ms3, country="CA", tax_rate=TAX, vals=VALS)["paths"] if p["pay"] == "card")
    assert next(r for r in alt["rows"] if r["kind"] == "portal")["saving"] == 10.0


def test_round1_fallback_general_rate_exclusions_and_channels():
    # Fails if: the baseline deducts the top-category portal rate / deducts despite the portal excluding Apple / "official
    # store, new only" gets a refurbished unit
    ms = mats()
    ms[1].data.update(pct=8.0, general=None, upto=True)  # only "最高 8%" (up to 8%): the baseline must not deduct it
    p = BP.fallback_plan(ms, country="CA", tax_rate=TAX, vals=VALS, why="x")["paths"][0]
    assert [r["kind"] for r in p["rows"]] == ["base"]
    ms[1].data.update(pct=1.0, general=1.0, upto=False)
    p = BP.fallback_plan(ms, country="CA", tax_rate=TAX, vals=VALS, why="x")["paths"][0]
    assert next(r for r in p["rows"] if r["kind"] == "portal")["saving"] == 17.5
    ms[1].data["new_user"] = True  # new users only: the baseline must not deduct it
    assert [r["kind"] for r in BP.fallback_plan(ms, country="CA", tax_rate=TAX, vals=VALS, why="x")["paths"][0]["rows"]] == ["base"]
    ms[1].data["new_user"] = False
    ms[1].data["excluded"] = "Apple products, gift cards"
    assert [r["kind"] for r in BP.fallback_plan(ms, country="CA", tax_rate=TAX, vals=VALS, why="x")["paths"][0]["rows"]] == ["base"]
    refurb = BP.Material(7, "prices", "Refurbished iPhone 17 Pro Max 256GB", "现价 $1,424.99(翻新)", "https://www.bestbuy.ca/r",
                         NOW.isoformat(), "price", {"merchant": "Best Buy 加拿大站", "domain": "bestbuy.ca", "amount": 1424.99, "cond": "翻新"})
    only = [m for m in mats() if m.kind != "price"] + [refurb]
    assert BP.fallback_plan(only, country="CA", tax_rate=TAX, vals=VALS, why="x", channels=("官网",))["paths"] == []
    assert BP.fallback_plan(only, country="CA", tax_rate=TAX, vals=VALS, why="x", channels=("开箱 / 翻新",))["paths"][0]["base"] == 1424.99
    pr = BP.prompt("x", "加拿大", mats(), VALS, {"label": "BC"}, NOW, budget="2,000 以内", channels=("官网",))
    assert "预算:2,000 以内;能接受的渠道:官网" in pr


def test_round2_base_must_equal_price_portal_limits_and_dedupe_types():
    # Fails if: citing a merchant price but using the original price / the $50 gift-card threshold used as list price / a
    # portal layer with a category-limited "up to X%" or an Apple-excluding rate enters the final price in full /
    # ref as an int, [1] and [1, 1] as two layers / fixed discounts not capped / list prices requiring membership ranked in
    # "cheapest now"
    d = good()
    d["paths"][0]["layers"][0]["amount"] = 50
    ms = mats()
    ms[0].text += ";$50"
    assert "现价" in BP.check(d, ms, VALS, "CA")
    ms = mats()
    ms[1].data.update(upto=True, general=1.0)
    assert "只限部分品类" in BP.check(good(), ms, VALS, "CA")
    ms = mats()
    ms[1].data["excluded"] = "Apple products"
    assert "排除" in BP.check(good(), ms, VALS, "CA")
    d = good()
    d["paths"][0]["layers"][2]["needs"] = "Rakuten 可能排除 Apple"
    d["paths"][1]["layers"][1]["needs"] = "Rakuten 可能排除 Apple"
    assert BP.check(d, ms, VALS, "CA") is None  # in needs = needs confirmation, excluded from the final price
    d = good()
    d["paths"][0]["layers"][2]["ref"] = 2
    assert "ref" in BP.check(d, mats(), VALS, "CA")
    d = good()
    d["paths"][0]["layers"].append({**d["paths"][0]["layers"][2], "ref": [2, 2]})
    assert "portal 只能有一层" in BP.check(d, mats(), VALS, "CA")
    ms = mats()
    ms[0].text += ";$50 off, max $20"
    d = good()
    d["paths"][1]["layers"].insert(1, {"kind": "promo", "what": "减 50 封顶 20", "amount": 50, "cap": 20, "ref": [1]})
    assert BP.check(d, ms, VALS, "CA") is None
    alt = next(p for p in BP.make_plan(d, ms, country="CA", tax_rate=TAX, vals=VALS)["paths"] if p["pay"] == "card")
    assert alt["pretax"] == 1729.99
    d = good()
    d["paths"][1]["layers"][0]["needs"] = "要 Costco 会员"
    plan = BP.make_plan(d, mats(), country="CA", tax_rate=TAX, vals=VALS)
    assert plan["paths"][0]["pay"] == "giftcard" and plan["paths"][-1]["rows"][0]["sure"] is False
