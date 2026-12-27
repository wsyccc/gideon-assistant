# -*- coding: utf-8 -*-
"""Portal comparison: "which portal pays most at walmart.ca now" -> deals.search reads each registered portal's page for
that merchant (country by domain),
ranks in code and composes the reply in code (plain-language gate + exit check). Parsers are fed real captured pages
(trimmed, tests/fixtures/deals_portals/);
page fetching is always a fake (network sealed); the cache uses the throwaway PG from tests/pgtmp.py with the real
migration 0027. Each comment states what change would make it fail."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon import plainout
from gideon.connectors import deals as CD
from gideon.deals import gate as G
from gideon.deals import kb as K
from gideon.deals import portalread as R
from gideon.deals import portals as P
from gideon.dev import backlogdb as BD

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "deals_portals"
NOW = datetime(2026, 11, 29, 20, 15, tzinfo=timezone.utc)  # the day the requirement was raised
# Chinese by design: questions, merchant labels and answers are family-facing.
Q_CA = "walmart.ca 现在哪个返利最高"  # acceptance wording
Q_US = "amazon.com 呢"
W_CA = R.Merchant("walmart.ca", "Walmart 加拿大站", "CA", ("walmart",))
W_US = R.Merchant("walmart.com", "Walmart 美国站", "US", ("walmart",))
A_CA = R.Merchant("amazon.ca", "Amazon 加拿大站", "CA", ("amazon",))
A_US = R.Merchant("amazon.com", "Amazon 美国站", "US", ("amazon",))

#: Fake fetch: registry-derived merchant page URL -> real page fixture; 404 / 410 as the real sites return them; any other
#: URL = blocked (403)
PAGES = {
    "https://www.rakuten.ca/walmart": "rakuten_ca_walmart", "https://www.rakuten.ca/amazon": "rakuten_ca_amazon",
    "https://capitaloneshopping.com/s/walmart.ca/coupon": "c1s_walmart_ca",
    "https://capitaloneshopping.com/s/walmart.com/coupon": "c1s_walmart_com",
    "https://capitaloneshopping.com/s/amazon.com/coupon": "c1s_amazon_com",
    "https://www.greatcanadianrebates.ca/details/walmart.ca/": "gcr_walmart_ca",
    "https://www.greatcanadianrebates.ca/details/Amazon.ca/": "gcr_amazon_ca",
    "https://www.rakuten.com/walmart.com": "rakuten_us_walmart",
    "https://www.cashbackmonitor.com/cashback-store/walmart/": "cbm_walmart",
    "https://www.cashbackmonitor.com/cashback-store/amazon/": "cbm_amazon",
}
GONE = {"https://www.rakuten.com/amazon.com": 404, "https://capitaloneshopping.com/s/amazon.ca/coupon": 410}


def page(name: str) -> str:
    return (FIX / f"{name}.html").read_text(encoding="utf-8")


class Fetch:
    """Fake fetch: records URLs read; fail = these URLs raise ReadError."""
    def __init__(self, fail: dict | None = None):
        self.urls, self.fail = [], fail or {}

    def __call__(self, url, max_kb, timeout):
        self.urls.append(url)
        if url in self.fail:
            raise R.ReadError(self.fail[url])
        if url in GONE:
            return GONE[url], b"", url
        if url not in PAGES:
            raise R.ReadError("HTTP 403")
        return 200, page(PAGES[url]).encode("utf-8"), url


class Ctx:
    def __init__(self, actor="alex", principal="feishu:ou_alex"):
        self.actor, self.principal = actor, principal

    def now(self):
        return NOW


@pytest.fixture(scope="module")
def reg():
    return P.load()


def row(res: dict, pid: str, i: int = 0) -> dict:
    return next(r for r in res["targets"][i]["rows"] if r["portal"] == pid)


# ---------------------------------------------------------------- registry

def test_registry_lists_required_portals_and_bluepoint_is_marked_unconfirmed(reg):
    # Fails if: a portal named in acceptance is missing; the owner's "bluepoint" isn't registered as awaiting confirmation;
    # unconnected portals lack the reason shown in replies
    ids = {p.id for p in reg.portals}
    assert {"rakuten-ca", "rakuten-us", "c1s", "aeroplan-estore", "topcashback", "blue-rewards", "gcr", "swagbucks-ca",
            "swagbucks-us", "cashbackmonitor"} <= ids
    blue = reg.portal("blue-rewards")
    assert "bluepoint" in blue.note and "确认" in blue.note
    for p in reg.portals:
        assert p.how and p.login
        if not p.connected:
            assert p.why and len(p.why) <= P.WHY_MAX
    assert {p.id for p in reg.portals if p.kind == "card"} >= {"rbc-offers", "td-offers", "amex-offers", "chase-offers"}


def _raw() -> dict:
    import tomllib
    return tomllib.loads(P.PATH.read_text(encoding="utf-8"))


def _no_us_reader(raw: dict) -> None:
    """No US portal with a directly readable page remains (Rakuten.com set unconnected, Capital One Shopping CA only;
    aggregators don't count)."""
    for p in raw["portal"]:
        if p["id"] == "rakuten-us":
            p.update(status="pending", why="test")
        if p["id"] == "c1s":
            p["markets"] = ["CA"]


@pytest.mark.parametrize("breaks,why", [
    (lambda r: r["portal"][0].update(parser="nope"), "parser"),
    (lambda r: r["portal"][0].update(page="https://www.rakuten.ca/shop/deal/{slug}"), "redirect"),
    (lambda r: r["portal"].append(dict(r["portal"][0])), "unique"),
    (lambda r: next(p for p in r["portal"] if p["status"] == "pending").pop("why"), "why"),
    (lambda r: next(p for p in r["portal"] if p["status"] == "via").update(via="rakuten-ca"), "aggregator"),
    (lambda r: next(p for p in r["portal"] if p["pays"] == "points").update(points="nope"), "points"),
    (lambda r: r["merchant"].append({"domain": "walmart.ca", "name": "x", "country": "CA"}), "unique"),
    (lambda r: r["merchant"][0].update(slugs={"nope": "x"}), "slugs"),
    (lambda r: r["stack"].pop("US"), "stack"),
    (lambda r: _no_us_reader(r), "US: no directly readable"),
])
def test_registry_validation_rejects_bad_entries(breaks, why):
    # Fails if: a broken registry (missing parser / activation-link page / duplicate id / pending without reason / via to a
    # non-aggregator / unvalued points /
    # duplicate merchant domain / slugs to unknown portals / stacking hint missing a country / a country with no directly
    # readable portal) still loads - replies would treat badly registered portals as checked
    raw = _raw()
    breaks(raw)
    with pytest.raises(P.PortalError, match=why):
        P.parse(raw)


# ---------------------------------------------------------------- question recognition: country by domain

@pytest.mark.parametrize("q,domains,both", [
    (Q_CA, ["walmart.ca"], False),
    ("amazon.com 现在哪家返利网最高", ["amazon.com"], False),
    ("去 walmart 消费哪个返利网最高", ["walmart.ca", "walmart.com"], True),
    ("去美国 walmart 消费哪个返现网站最高", ["walmart.com"], False),
    ("加拿大的亚马逊哪个返利网最高", ["amazon.ca"], False),
    ("https://www.walmart.ca现在哪个返利高", ["walmart.ca"], False),
    ("bestbuy.ca 和 bestbuy.com 哪个返利网高", ["bestbuy.ca", "bestbuy.com"], False),
    ("sephora.ca 哪个返利网最高", ["sephora.ca"], False),
])
def test_targets_split_ca_and_us_by_domain(reg, q, domains, both):
    # Fails if: walmart.ca and walmart.com are treated as one; just "walmart" isn't listed per country; "美国" (US) still checks
    # the Canadian site;
    # a domain glued to Chinese ("walmart.ca现在" = walmart.ca now) isn't recognised; unlisted domains (sephora.ca) can't be asked / get the
    # wrong country
    ask = P.targets(q, reg)
    assert [m.domain for m in ask.merchants] == domains and ask.both is both
    for m in ask.merchants:
        assert m.country == ("CA" if m.domain.endswith(".ca") else "US")


@pytest.mark.parametrize("q,want", [
    (Q_CA, True), ("amazon.com 呢", True), ("哪个返利网最好", True), ("去 walmart 消费哪个返利网最高", True),
    ("Rakuten 现在有什么 offer", False), ("walmart 返现", False), ("klasso.com 打不开", False), ("Amex 新户奖励多少", False),
    ("明天学校放假吗", False),
])
def test_wanted_only_portal_comparisons(reg, q, want):
    # Fails if: offer-KB questions ("Rakuten 有什么 offer", "walmart 返现", "Amex 新户奖励" = Rakuten offers, walmart
    # cashback, Amex new-member bonus) are pulled into comparison;
    # "amazon.com 呢" / "哪个返利网最好" (and amazon.com? / which portal is best) aren't recognised; a family question containing a URL (klasso.com) counts as comparison
    assert P.wanted(q, reg) is want


def test_followup_in_thread_after_comparison(reg):
    # Fails if: right after a comparison, "amazon.com 呢" / "那美国站呢 walmart" (and amazon.com? / then walmart's US site?) aren't follow-ups; they count in threads
    # without a comparison;
    # unrelated questions ("amazon 送货要多久" = how long does amazon take to deliver) count as follow-ups; the code-side lookup doesn't expand them into a full question
    thread = f"Gideon: 结论:walmart.ca 现在去 Rakuten.ca 最划算 …{P.MARK}…"
    assert P.followup("amazon.com 呢", thread, reg) and P.followup("那 walmart 美国站呢", thread, reg)
    assert not P.followup("amazon.com 呢", "Gideon: 结论:Rogers 有 2 个 offer", reg)
    assert not P.followup("amazon 送货要多久", thread, reg)
    assert G.is_deals("amazon.com 呢", thread) and G.is_deals(Q_CA)
    assert P.wanted(G.params_for("那 walmart 美国站呢", thread)["query"], reg)


# ---------------------------------------------------------------- parsing (real page fixtures)

def test_parse_rakuten_ca_boosted_walmart_with_categories_and_exclusions():
    # Fails if: a boosted "was 1%, now up to 10%" yields only one number / picks numbers elsewhere on the page (Dyson 15%,
    # footer 12%) / 99% inside scripts;
    # the per-category table or Special Conditions aren't read
    r = R.parse_rakuten_ca(page("rakuten_ca_walmart"), W_CA)
    assert r["state"] == "ok" and r["rate"]["pct"] == 10 and r["rate"]["upto"] and r["was"]["pct"] == 1
    cats = {c["name"]: c["pct"] for c in r["cats"]}
    assert cats["Appliances"] == 10 and cats["Toys"] == 1
    assert "Grocery" in r["excluded"] and r["new_user"] is None


def test_parse_rakuten_ca_amazon_fixed_amount_category():
    # Fails if: a fixed "Music Unlimited $6" is read as 6%; the Amazon.ca page isn't matched to amazon.ca
    r = R.parse_rakuten_ca(page("rakuten_ca_amazon"), A_CA)
    assert r["state"] == "ok" and r["rate"]["pct"] == 1
    mu = next(c for c in r["cats"] if c["name"] == "Music Unlimited")
    assert mu.get("amount") == 6 and "pct" not in mu


def test_parse_rakuten_us_no_cash_back_and_plain_rate():
    # Fails if: Rakuten.com's No Cash Back (Walmart) is read as a reward; Target's 1% isn't read
    assert R.parse_rakuten_us(page("rakuten_us_walmart"), W_US)["state"] == "none"
    t = R.parse_rakuten_us(page("rakuten_us_target"), R.Merchant("target.com", "Target", "US", ("target",)))
    assert t["state"] == "ok" and t["rate"]["pct"] == 1


def test_parse_c1s_keeps_ca_and_us_pages_apart():
    # Fails if: Capital One Shopping's walmart.com page (3%) is used as walmart.ca's rate (or vice versa);
    # a page without "Get X% back" (Amazon) is treated as not read / rewarded; the per-category table isn't read
    ca = R.parse_c1s(page("c1s_walmart_ca"), W_CA, "https://capitaloneshopping.com/s/walmart.ca/coupon")
    us = R.parse_c1s(page("c1s_walmart_com"), W_US, "https://capitaloneshopping.com/s/walmart.com/coupon")
    assert ca["state"] == "ok" and ca["rate"]["pct"] == 0.75 and ca["rate"]["upto"]
    assert {c["name"]: c["pct"] for c in ca["cats"]} == {"Gifts & Holiday, Toys, Pets": 0.75, "Everything else": 0.25}
    assert us["state"] == "ok" and us["rate"]["pct"] == 3 and "groceries" in us["excluded"]
    wrong = R.parse_c1s(page("c1s_walmart_com"), W_CA, "https://capitaloneshopping.com/s/walmart.com/coupon")
    assert wrong["state"] == "failed"
    assert R.parse_c1s(page("c1s_amazon_com"), A_US, "https://capitaloneshopping.com/s/amazon.com/coupon")["state"] == "none"


def test_parse_gcr_rates_exclusions_and_generic_page():
    # Fails if: GCR categories with a blank number (Groceries...) aren't treated as no reward; boost notes (CBB) become
    # excluded categories or crash the parser; Amazon.ca's 0.0% counts as a reward;
    # the generic page for unknown merchants is taken as this merchant
    w = R.parse_gcr(page("gcr_walmart_ca"), W_CA)
    assert w["state"] == "ok" and w["rate"]["pct"] == 0.5
    assert "Groceries" in w["excluded"] and "CBB" not in w["excluded"]
    assert R.parse_gcr(page("gcr_amazon_ca"), A_CA)["state"] == "none"
    assert R.parse_gcr(page("gcr_generic"), W_CA)["state"] == "notfound"


def test_parse_cashbackmonitor_quotes():
    # Fails if: "2% (9%*)" isn't split into 2% + up to 9% in some categories; miles / $0 count as cash rates
    q = R.parse_cashbackmonitor(page("cbm_walmart"), W_US)["quotes"]
    assert q[0] == {"portal": "Top Cashback", "text": "2% (9%*)", "pct": 2.0, "top_pct": 9.0}
    assert all("mi" not in x["text"] for x in q)
    assert [x["portal"] for x in R.parse_cashbackmonitor(page("cbm_amazon"), A_US)["quotes"]] == ["Price.com", "RebatesMe"]


def test_parsers_refuse_other_merchant_pages():
    # Fails if: a portal redirecting walmart to another merchant's page (merchant name mismatch) still yields a rate
    assert R.parse_rakuten_ca(page("rakuten_ca_walmart"), A_CA)["state"] == "failed"
    assert R.parse_gcr(page("gcr_walmart_ca"), A_CA)["state"] == "failed"
    assert R.parse_rakuten_us(page("rakuten_us_walmart"), A_US)["state"] == "failed"


# ---------------------------------------------------------------- comparison, ranking, points conversion

def test_compare_walmart_ca_ranks_and_never_reads_us_portals(reg):
    # Fails if: walmart.ca reads US portals (Rakuten.com / cashbackmonitor) or walmart.com pages; ranking isn't by realised
    # value;
    # points portals lack a valuation; login-gated ones (Aeroplan eStore / Blue Rewards) aren't named
    f = Fetch()
    res = P.compare(Q_CA, reg, now=NOW, fetch=f)
    assert not any("rakuten.com" in u or "cashbackmonitor" in u or "walmart.com" in u for u in f.urls)
    t = res["targets"][0]
    assert t["ranked"] == ["rakuten-ca", "c1s", "gcr"] and t["best"] == "rakuten-ca" and t["best_cash"] == "rakuten-ca"
    c1s = row(res, "c1s")
    assert c1s["pays"] == "points" and c1s["value_pct"] == 0.75 and "1 分" in c1s["valuation"]
    assert {r["portal"] for r in t["rows"] if r["status"] == "pending"} >= {"aeroplan-estore", "blue-rewards"}
    assert all(r["portal"] not in ("rbc-offers", "td-offers", "amex-offers") for r in t["rows"])  # card-linked offers are stacking


def test_points_valuation_changes_ranking(reg):
    # Fails if: points are compared at face value (must multiply by the registry valuation); changing a valuation doesn't
    # change the ranking
    import dataclasses
    pts = dict(reg.points)
    pts["c1s"] = dataclasses.replace(pts["c1s"], cents=20.0)  # assume 1 point = 20 cents: 0.75% -> ~15%, ranked above Rakuten.ca
    r2 = dataclasses.replace(reg, points=pts)
    res = P.compare(Q_CA, r2, now=NOW, fetch=Fetch())
    t = res["targets"][0]
    assert t["best"] == "c1s" and t["best_cash"] == "rakuten-ca" and row(res, "c1s")["value_pct"] == 15
    ans = P.render(res)
    assert "折约 15%" in ans and "现金最高是 Rakuten.ca 10%" in ans


def test_rank_cash_before_points_on_tie():
    # Fails if: at equal realised value points rank before cash; unread rates / relays enter the ranking
    rows = [{"portal": "a", "pays": "points", "status": "connected", "state": "ok", "value_pct": 2, "base_value_pct": 1},
            {"portal": "b", "pays": "cash", "status": "connected", "state": "ok", "value_pct": 2, "base_value_pct": 1},
            {"portal": "c", "pays": "cash", "status": "via", "state": "ok", "value_pct": 9},  # relays aren't ranked even with a rate
            {"portal": "d", "pays": "cash", "status": "connected", "state": "failed", "value_pct": None}]
    assert [r["portal"] for r in P.rank(rows)] == ["b", "a"]


def test_compare_amazon_com_names_misses_and_quotes_aggregator_separately(reg):
    # Fails if: Rakuten.com 404 (not on Rakuten) counts as not read rather than "not listed"; aggregator relays enter the
    # ranking / become the conclusion;
    # a portal blocked (403) isn't named and a rate is invented anyway
    res = P.compare("amazon.com 哪个返利网最高", reg, now=NOW, fetch=Fetch())
    t = res["targets"][0]
    assert t["best"] == "" and row(res, "rakuten-us")["state"] == "notfound" and row(res, "c1s")["state"] == "none"
    ans = P.render(res)
    assert "都没给出返利" in ans and "Price.com 15%" in ans and "不进排名" in ans
    assert P.problem(ans, res) is None and plainout.problem(ans) is None


def test_failed_portal_is_named_not_invented(reg):
    # Fails if: a portal timing out / blocked isn't named in the reply (silently dropped) or its rate is still written
    f = Fetch(fail={"https://www.greatcanadianrebates.ca/details/walmart.ca/": "timed out"})
    res = P.compare(Q_CA, reg, now=NOW, fetch=f)
    ans = P.render(res)
    assert row(res, "gcr")["state"] == "failed" and "没读成:Great Canadian Rebates(这次读页超时)" in ans
    assert "0.5%" not in ans and P.problem(ans, res) is None


def test_non_owner_entry_uses_cache_only(reg):
    # Fails if: public MCP / other askers also read portals live (only direct owner asks read live)
    f = Fetch()
    res = P.compare(Q_CA, reg, now=NOW, fetch=f, live=False)
    assert f.urls == [] and row(res, "rakuten-ca")["why"] == "这个入口只查库里已有的"
    assert not P.live_ok("sam", "feishu:ou_sam") and not P.live_ok("alex", "mcp:muse") and P.live_ok("alex", "feishu:x")
    for ctx in (Ctx("sam", "feishu:ou_sam"), Ctx("alex", "mcp:muse")):  # the connector layer also decides by entry point
        f2 = Fetch()
        out = CD.search({"query": Q_CA}, ctx, kb=None, now=NOW, fetch=f2)
        assert f2.urls == [] and out["qtype"] == "portal" and "这个入口只查库里已有的" in out["answer"]
    f3 = Fetch()
    CD.search({"query": Q_CA}, Ctx(), kb=None, now=NOW, fetch=f3)
    assert len(f3.urls) == 3


# ---------------------------------------------------------------- reply + exit check

def test_render_walmart_ca_answer_passes_plain_and_gate(reg):
    # Fails if: the code reply exceeds 8 lines / the conclusion 80 chars / carries technical identifiers (fails the
    # plain-language gate); items lack portal name / cash or points / excluded categories /
    # new-user-only / check time; links not on the detail line; conclusion doesn't say Rakuten.ca is best; stacking mixed into
    # ranking; doesn't say only .ca rates were used
    res = P.compare(Q_CA, reg, now=NOW, fetch=Fetch())
    ans = P.render(res)
    assert plainout.problem(ans) is None, ans
    assert P.problem(ans, res) is None, ans
    lines = ans.splitlines()
    assert lines[0].startswith("结论:walmart.ca 现在去 Rakuten.ca 最划算") and "10%" in lines[0]
    assert "不拿 walmart.com 的" in ans and P.MARK in ans
    first = next(ln for ln in lines if "① Rakuten.ca" in ln)
    assert "现金" in first and "原来 1%" in first and "不返:" in first and "没写新用户专享" in first and "13:15 查" in first
    assert "② Capital One Shopping(积分,按 1 分 / 点折" in ans
    assert "Blue Rewards Shops(要登录才看得到;你说的 bluepoint 我推定是它" in ans
    assert lines[-1].startswith("细节:") and "https://www.rakuten.ca/walmart" in lines[-1]
    assert sum(1 for ln in lines if "https://" in ln) == 1
    assert "叠加另算、不进排名" in next(ln for ln in lines if ln.startswith("要你做什么"))


def test_render_both_countries_when_unspecified(reg):
    # Fails if: just "walmart" lists one country only / both countries' rates are ranked together; the US site doesn't relay
    # TopCashback (registered name) via the aggregator
    res = P.compare("去 walmart 消费哪个返利网最高", reg, now=NOW, fetch=Fetch())
    ans = P.render(res)
    assert plainout.problem(ans) is None and P.problem(ans, res) is None, ans
    assert "两国分开列" in ans and "加拿大站 walmart.ca:① Rakuten.ca" in ans and "美国站 walmart.com:① Capital One Shopping" in ans
    assert "TopCashback 2%(部分品类最高 9%)" in ans


@pytest.mark.parametrize("bad,why", [
    (lambda a: a.replace("最高 10%", "最高 12%", 1), "12"),
    (lambda a: a.replace("Rakuten.ca 最划算", "Great Canadian Rebates 最划算", 1), "结论"),
    (lambda a: a + "\n另外 Rakuten.com 给 walmart 5%", "别国站"),
    (lambda a: a.replace("https://www.rakuten.ca/walmart", "https://www.rakuten.ca/walmart-offer"), "链接"),
    (lambda a: a.replace("Blue Rewards Shops(", "积分站(", 1), "Blue Rewards Shops"),
    (lambda a: a + "\n我已经帮你激活了 Rakuten.ca", "激活"),
    (lambda a: a.replace("walmart.ca", "walmart"), "walmart.ca"),
])
def test_gate_rejects_bad_rewrites(reg, bad, why):
    # Fails if: a rewrite invents rates / the conclusion names someone other than first place / answers .ca with US portals
    # / swaps links for unread pages / misses unconnected portals /
    # claims to activate for the owner / doesn't say which country's site was checked - and the exit check passes it
    res = P.compare(Q_CA, reg, now=NOW, fetch=Fetch())
    res["answer"] = P.render(res)
    why_got = P.problem(bad(res["answer"]), res)
    assert why_got and why in why_got, why_got


def test_unresolved_merchant_asks_which_site(reg):
    # Fails if: rates are quoted without recognising the site; the code reply doesn't ask for .ca / .com
    res = P.compare("哪个返利网最好", reg, now=NOW, fetch=Fetch())
    ans = P.render(res)
    assert res["targets"] == [] and "带上网址" in ans and plainout.problem(ans) is None
    assert P.problem(ans, res) is None and P.problem(ans + "\nRakuten.ca 有 10%", res) is not None


# ---------------------------------------------------------------- wiring: deals.search + deals gate

def test_deals_search_routes_portal_question_without_kb(reg):
    # Fails if: a comparison question goes to the offer KB (failing entirely when the DB is down) / starts a live search;
    # answer isn't the comparison reply; the result exceeds the tool limit
    res = CD.search({"query": Q_CA}, Ctx(), kb=None, now=NOW, fetch=Fetch())
    assert res["qtype"] == "portal" and "live" not in res and res["answer"].startswith("结论:walmart.ca 现在去 Rakuten.ca")
    assert res["rules"] == P.RULES
    from gideon.gateway.slim import TOOL_LIMIT
    assert len(json.dumps(res, ensure_ascii=False, default=str)) <= TOOL_LIMIT - K.TOOL_WRAP_MARGIN


def test_gate_uses_portal_check_and_falls_back_to_code_answer():
    # Fails if: the deals gate checks comparison replies with offer-KB criteria (rejecting the code reply for lacking [O<n>]);
    # model-invented rates pass; the fallback isn't the comparison reply
    res = CD.search({"query": Q_CA}, Ctx(), kb=None, now=NOW, fetch=Fetch())
    ctx = G.ctx_of(res, Q_CA)
    assert G.problem(res["answer"], ctx) is None
    lie = "结论:walmart.ca 去 Rakuten.ca 有 15% 返现。\n发生了什么:我查了。\n要你做什么:去办。"
    assert G.problem(lie, ctx) is not None
    assert G.fallback(ctx) == res["answer"]
    follow = CD.search({"query": "amazon.com 呢"}, Ctx(), kb=None, now=NOW, fetch=Fetch())
    fctx = G.context("amazon.com 呢", [{"capability": G.CAP, "status": "succeeded",
                                         "result": {"status": "succeeded", "receipt": {"result": follow}}}], thread="")
    assert G.problem(follow["answer"], fctx) is None and G.problem(lie, fctx) is not None


def test_fit_drops_row_text_before_answer(reg):
    # Fails if: slimming the result drops answer / ranking / links; after dropping source text the exit check rejects a
    # verbatim copy of the answer
    res = CD.search({"query": "去 walmart 消费哪个返利网最高"}, Ctx(), kb=None, now=NOW, fetch=Fetch())
    small = P.fit(json.loads(json.dumps(res)), 2000)
    assert small["answer"] == res["answer"] and all("excluded" not in r for t in small["portal"]["targets"] for r in t["rows"])
    assert P.problem(res["answer"], small["portal"]) is None


# ---------------------------------------------------------------- cache (throwaway PG, real migration 0027)

@pytest.fixture
def cache(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return R.Cache(c.pg("gideon_rw", name))


def test_cache_fresh_reuse_then_refetch_when_stale(reg, cache):
    # Fails if: readings aren't stored; a repeat ask within two hours reads live again; stale rows aren't re-read; failed
    # reads are cached and block the next live read;
    # walmart.com's cache is used to answer walmart.ca
    f1 = Fetch(fail={"https://www.greatcanadianrebates.ca/details/walmart.ca/": "HTTP 403"})
    P.compare(Q_CA, reg, now=NOW, fetch=f1, cache=cache)
    assert len(f1.urls) == 3
    f2 = Fetch()
    res = P.compare(Q_CA, reg, now=NOW + timedelta(minutes=30), fetch=f2, cache=cache)
    assert f2.urls == ["https://www.greatcanadianrebates.ca/details/walmart.ca/"]  # only re-read the ones that failed last time
    assert row(res, "rakuten-ca")["cached"] and row(res, "rakuten-ca")["value_pct"] == 10
    assert "30 分钟前查的" in P.render(res)
    f3 = Fetch()
    P.compare(Q_CA, reg, now=NOW + timedelta(minutes=reg.fresh_minutes + 31), fetch=f3, cache=cache)
    assert len(f3.urls) == 3
    f4 = Fetch()
    P.compare("walmart.com 哪个返利网最高", reg, now=NOW + timedelta(minutes=31), fetch=f4, cache=cache)
    assert "https://capitaloneshopping.com/s/walmart.com/coupon" in f4.urls


def test_cache_errors_do_not_break_comparison(reg):
    # Fails if: an unreachable DB / failed write fails the whole comparison (the cache is incidental)
    class Boom:
        def fresh(self, *a, **k):
            raise BD.Unreachable("ssh 255")

        def save(self, rows):
            raise BD.UnknownOutcome("no response")
    res = P.compare(Q_CA, reg, now=NOW, fetch=Fetch(), cache=Boom())
    assert res["targets"][0]["best"] == "rakuten-ca"


def test_fetch_real_refuses_click_links_and_cross_host():
    # Fails if: the fetcher can read portal redirect / activation links (a read counts as a click) or non-https
    for u in ("https://www.greatcanadianrebates.ca/shop/deal/16781/", "http://www.rakuten.ca/walmart"):
        with pytest.raises(R.ReadError):
            R.fetch_real(u, ua="x")


@pytest.mark.parametrize("newurl,want", [
    ("https://www.rakuten.com/shop/walmart", "follow"),  # rakuten.com/walmart.com redirects same-site to /shop/walmart
    ("http://www.rakuten.com/404", "gone"),  # unknown merchants 302 to an http /404
    ("https://www.rakuten.com/not-found?x=1", "gone"),
    ("http://www.rakuten.com/shop/walmart", "rejected"),
    ("https://evil.example/shop/walmart", "rejected"),
    ("https://www.rakuten.com/r/walmart?eeid=1", "rejected"),
    ("https://www.rakuten.com/click/walmart", "rejected"),
])
def test_redirect_verdict(newurl, want):
    # Fails if: Rakuten.com redirecting to /404 counts as not read (reply says "not read" instead of "not listed"); follows
    # other sites / http / click-activation links
    v = R.redirect_verdict("www.rakuten.com", newurl)
    assert v == want if want in ("follow", "gone") else want in v


# ---------------------------------------------------------------- regression locks from code review (round 1)

def test_percent_encoded_click_links_refused():
    # Fails if: activation links with percent-encoded paths (%2F, %72) can be followed / read
    assert "rejected" in R.redirect_verdict("www.rakuten.com", "https://www.rakuten.com/%72/walmart")
    assert "rejected" in R.redirect_verdict("www.greatcanadianrebates.ca", "https://www.greatcanadianrebates.ca/shop%2Fdeal%2F16781/")
    with pytest.raises(R.ReadError):
        R.fetch_real("https://www.greatcanadianrebates.ca/shop%2Fdeal%2F16781/", ua="x")


def test_c1s_url_domain_wins_over_body_mentions():
    # Fails if: with the URL already /s/walmart.com/ and walmart.ca mentioned elsewhere, the US 3% is used as walmart.ca's rate
    body = page("c1s_walmart_com").replace("</body>", "<div>Also see walmart.ca deals</div></body>")
    assert R.parse_c1s(body, W_CA, "https://capitaloneshopping.com/s/walmart.com/coupon")["state"] == "failed"
    assert R.parse_c1s(body, W_US, "https://capitaloneshopping.com/s/walmart.com/coupon")["state"] == "ok"


def test_unrecognised_rate_sections_are_failed_not_cached_as_none():
    # Fails if: a C1S rewards block without a recognisable sentence / an unrecognised GCR rate block is cached as "no reward";
    # one GCR category saying cash back not available
    # overrides the merchant's positive rate as no reward
    c1s = page("c1s_walmart_ca").replace("Get up to 0.75% back on purchases when you shop on Walmart Canada.", "Earn rewards here.")
    assert R.parse_c1s(c1s, W_CA, "https://capitaloneshopping.com/s/walmart.ca/coupon")["state"] == "failed"
    gcr = page("gcr_walmart_ca")
    bad = gcr.replace("<div>0.5%</div>", "<div>soon</div>", 1)
    assert R.parse_gcr(bad, W_CA)["state"] == "failed"
    na = gcr.replace("Everything not listed below.", "Everything not listed below. Cash back not available on gift cards")
    assert R.parse_gcr(na, W_CA)["state"] == "ok"


def test_merchant_name_matched_as_whole_word():
    # Fails if: querying mart.ca matches Walmart's page (names compared as substrings)
    mart = R.Merchant("mart.ca", "Mart", "CA", ("mart",))
    assert R.parse_rakuten_ca(page("rakuten_ca_walmart"), mart)["state"] == "failed"
    assert R.parse_rakuten_ca(page("rakuten_ca_walmart"), W_CA)["state"] == "ok"


def test_meta_description_with_apostrophe():
    # Fails if: the apostrophe in "Macy's" inside double quotes ends the attribute, losing all aggregator rates and caching
    # no reward
    html = ('<html><head><title>Macy\'s Cashback (5%) Comparison by CashbackMonitor</title>'
            '<meta name="description" content="Macy\'s Cashback Comparison by Cash Back Monitor: Top Cashback(5% (12%*)), BeFrugal(4%), ..."/>'
            '</head><body></body></html>')
    r = R.parse_cashbackmonitor(html, R.Merchant("macys.com", "Macy's", "US", ("macy's", "macys")))
    assert r["state"] == "ok" and [q["portal"] for q in r["quotes"]] == ["Top Cashback", "BeFrugal"]


def _rk_us(title_rate: str, body: list[str]) -> str:
    divs = "".join(f"<div>{x}</div>" for x in ["Target Coupons, Promo Codes & Cash Back", "Here's how much you'll earn", *body])
    return (f"<html><head><title>Target Coupons, Promo Codes &amp; {title_rate} - November 2026 | Rakuten</title></head>"
            f"<body>{divs}</body></html>")


def test_rakuten_us_body_rate_wins_and_conflicts_fail():
    # Fails if: a title saying No Cash Back skips the body (which has a reward); a title "Up to" overrides the body's main
    # rate; conflicting sources are picked arbitrarily
    T = R.Merchant("target.com", "Target", "US", ("target",))
    assert R.parse_rakuten_us(_rk_us("Up to 6% Cash Back", ["4% Cash Back"]), T)["rate"]["pct"] == 4
    assert R.parse_rakuten_us(_rk_us("No Cash Back", ["2% Cash Back"]), T)["state"] == "failed"
    assert R.parse_rakuten_us(_rk_us("No Cash Back", ["No Cash Back"]), T)["state"] == "none"


def test_fixed_main_amount_is_listed_not_called_none(reg):
    # Fails if: portals whose main rate is fixed ($5 Cash Back) are answered as "page says no reward"; fixed amounts enter
    # the % ranking
    T = R.Merchant("target.com", "Target", "US", ("target",))
    rd = R.parse_rakuten_us(_rk_us("$5 Cash Back", ["$5 Cash Back"]), T)
    assert rd["state"] == "ok" and rd["rate"]["amount"] == 5
    row_ = P._row(reg.portal("rakuten-us"), {**rd, "url": "https://www.rakuten.com/target.com", "fetched_at": NOW.isoformat()}, reg)
    assert row_["state"] == "ok" and row_["fixed_main"] == "$5" and P.rank([row_]) == []
    t = {"rows": [row_], "domain": "target.com"}
    assert "固定额(不折 %,不进排名):Rakuten.com「$5 Cash Back」" in P._fixed_line(t) and P._none_line(t) == ""
    assert "只有固定额" in P._concl({**t, "best": ""}, {})  # never say "no portal pays"


def test_top_categories_beyond_three_not_called_lowest(reg):
    # Fails if: listing only 3 top-tier categories calls unlisted ones (Clothing & Accessories also 10%) "其余 1%" (others 1%)
    ans = P.render(P.compare(Q_CA, reg, now=NOW, fetch=Fetch()))
    first = next(ln for ln in ans.splitlines() if "① Rakuten.ca" in ln)
    assert "等 7 个,最低 1%" in first and "其余 1%" not in first


def test_dual_answer_swap_and_links_rejected(reg):
    # Fails if: swapping the Canadian and US winners passes when listed separately; template links from unread rows / links
    # thrown in when the site wasn't recognised pass
    res = P.compare("去 walmart 消费哪个返利网最高", reg, now=NOW, fetch=Fetch(fail={
        "https://www.greatcanadianrebates.ca/details/walmart.ca/": "HTTP 403"}))
    res["answer"] = P.render(res)
    assert P.problem(res["answer"], res) is None, res["answer"]
    lines = res["answer"].splitlines()
    swapped = "结论:你没说哪国,两国分开列:walmart.ca 去 Capital One Shopping,walmart.com 去 Rakuten.ca。"
    assert "walmart.ca" in (P.problem("\n".join([swapped] + lines[1:]), res) or "")
    assert "不返:" in res["answer"].split("美国站 walmart.com:")[0]  # excluded categories included even with two countries
    tmpl = res["answer"] + "\n细节:Great Canadian Rebates https://www.greatcanadianrebates.ca/details/walmart.ca/"
    assert "链接" in (P.problem(tmpl, res) or "")
    none = P.compare("哪个返利网最好", reg, now=NOW, fetch=Fetch())
    assert P.problem(P.render(none) + "\n细节:https://www.rakuten.ca/walmart", none) is not None


def test_dual_answer_without_any_winner_says_nothing_to_do(reg):
    # Fails if: neither site has a winner but the reply still says "order via the top portal"
    res = P.compare("去 walmart 消费哪个返利网最高", reg, now=NOW, fetch=Fetch(), live=False)
    ans = P.render(res)
    assert "要你做什么:不用你做" in ans and "排第一的" not in ans and P.problem(ans, res) is None


def test_domain_suffixes_and_country_without_registered_site(reg):
    # Fails if: amazon.com.mx is cut to amazon.com and the US site is checked; "加拿大 Target" (Target Canada) falls back to target.com
    assert P.domains_in("amazon.com.mx 哪个返利网最高") == []
    assert P.targets("加拿大 Target 哪个返利网最高", reg).merchants == []


def test_registry_type_errors_become_portal_error():
    # Fails if: registry type errors like max_kb as a string raise raw ValueError (the connector / deals gate only catch
    # PortalError, so offer lookups break)
    raw = _raw()
    raw["portal"][0]["max_kb"] = "large"
    with pytest.raises(P.PortalError):
        P.parse(raw)


def test_gate_checks_result_matches_question_site():
    # Fails if: asking walmart.ca while the model compared walmart.com passes the gate and the fallback substitutes the
    # walmart.com reply; a comparison question that only queried the offer KB passes
    wrong = CD.search({"query": "walmart.com 哪个返利网最高"}, Ctx(), kb=None, now=NOW, fetch=Fetch())
    call = [{"capability": G.CAP, "status": "succeeded", "result": {"status": "succeeded", "receipt": {"result": wrong}}}]
    ctx = G.context(Q_CA, call)
    why = G.problem(wrong["answer"], ctx)
    assert why and "walmart.ca" in why
    assert G.fallback(ctx) == P.FAIL_TEXT and G.problem(P.FAIL_TEXT, ctx) is None
    kbres = {"offers": [], "inactive": [], "nodes": [], "routed": "none", "today": "2026-11-29"}
    kctx = G.context(Q_CA, [{"capability": G.CAP, "status": "succeeded", "result": {"status": "succeeded", "receipt": {"result": kbres}}}])
    assert "返利网比价" in (G.problem("结论:库里没收录。\n发生了什么:没有。\n要你做什么:不用你做。", kctx) or "")
    assert G.fallback(kctx) == P.FAIL_TEXT


def test_gate_ignores_incidental_portal_call_on_family_question():
    # Fails if: a school / family question where the model also compared portals, with a reply not about cashback, is
    # rejected by the comparison checks
    res = CD.search({"query": Q_CA}, Ctx(), kb=None, now=NOW, fetch=Fetch())
    call = [{"capability": G.CAP, "status": "succeeded", "result": {"status": "succeeded", "receipt": {"result": res}}}]
    ctx = G.context("明天学校几点放学", call)
    assert G.problem("结论:明天 2:30 放学。\n发生了什么:校历写的。\n要你做什么:不用你做。", ctx) is None


def test_params_for_prefers_portal_over_offer_ref():
    # Fails if: "o2.com 哪个返利网最高" (which portal pays most for o2.com) is looked up as a drill-down into O2
    assert G.params_for("o2.com 哪个返利网最高") == {"query": "o2.com 哪个返利网最高"}


def test_connector_portal_branch_survives_broken_kb_config(monkeypatch):
    # Fails if: a broken DB config (default_kb raises) fails the whole comparison (the cache is incidental)
    def boom():
        raise RuntimeError("conf broken")
    monkeypatch.setattr(K, "default_kb", boom)
    res = CD.search({"query": Q_CA}, Ctx(), now=NOW, fetch=Fetch())
    assert res["qtype"] == "portal" and res["portal"]["targets"][0]["best"] == "rakuten-ca"


def test_fit_keeps_answer_when_rows_still_too_big(reg):
    # Fails if: still over the limit after dropping condition text it is returned as is (the gateway would cut the answer);
    # relay details aren't dropped
    res = CD.search({"query": "去 walmart 消费哪个返利网最高"}, Ctx(), kb=None, now=NOW, fetch=Fetch())
    import json as _j
    floor = _j.loads(_j.dumps(res))  # size after dropping every droppable field = the minimum fit can reach
    for t in floor["portal"]["targets"]:
        t.pop("via", None)
        for r in t["rows"]:
            for k in P.FIT_DROP:
                r.pop(k, None)
    limit = len(_j.dumps(floor, ensure_ascii=False)) + 10
    small = P.fit(_j.loads(_j.dumps(res)), limit)
    assert len(_j.dumps(small, ensure_ascii=False)) <= limit and small["answer"] == res["answer"]
    assert all("via" not in t for t in small["portal"]["targets"])


# ---------------------------------------------------------------- regression locks from code review (round 2)

def test_sibling_domain_page_not_accepted():
    # Fails if: GCR redirecting to a details page titled "Amazon.com" is read as amazon.ca via the TLD-less name, using the US rate
    p = page("gcr_amazon_ca").replace("Amazon.ca", "Amazon.com")
    assert R.parse_gcr(p, A_CA)["state"] == "failed"


def test_c1s_non_store_page_is_failed():
    # Fails if: a captcha / generic error page (200) at the right URL is cached as "no reward" for two hours
    p = "<html><head><title>Just a moment...</title></head><body><div>Checking your browser</div></body></html>"
    assert R.parse_c1s(p, W_CA, "https://capitaloneshopping.com/s/walmart.ca/coupon")["state"] == "failed"


def test_gcr_zero_headline_with_positive_categories():
    # Fails if: a 0% main rate with positive category rates in the conditions marks the whole merchant as no reward
    p = page("gcr_walmart_ca").replace("<div>0.5%</div>", "<div>0.0%</div>", 1)
    r = R.parse_gcr(p, W_CA)
    assert r["state"] == "ok" and r["rate"]["pct"] == 0.5 and r["rate"]["upto"]


def test_cashbackmonitor_meta_order_fixed_quotes_and_missing_meta():
    # Fails if: meta with content before name isn't read; fixed-only ($5) quotes are dropped; an unreadable description is
    # cached as "no cash back listed"
    M = R.Merchant("target.com", "Target", "US", ("target",))
    html = ('<html><head><title>Target Cashback (5%) Comparison by CashbackMonitor</title>'
            '<meta content="Target Cashback Comparison by Cash Back Monitor: Foo($5), Bar(3%), ..." name="description"></head></html>')
    q = R.parse_cashbackmonitor(html, M)["quotes"]
    assert q[0] == {"portal": "Foo", "text": "$5", "amount": 5.0} and q[1]["pct"] == 3
    bare = '<html><head><title>Target Cashback Comparison by CashbackMonitor</title></head></html>'
    assert R.parse_cashbackmonitor(bare, M)["state"] == "failed"


def test_cache_ignores_future_rows_and_stale_urls(reg, cache):
    # Fails if: "future" rows written during a clock rollback keep overriding later readings; readings from the old URL are
    # reused after the registry changed the page name
    rd = {"rate": {"text": "9% Cash Back", "pct": 9.0, "upto": False}}
    cache.save([{"portal": "rakuten-ca", "merchant": "walmart.ca", "country": "CA", "url": "https://www.rakuten.ca/walmart",
                 "state": "ok", "fetched_at": (NOW + timedelta(days=1)).isoformat(), "reading": rd},
                {"portal": "gcr", "merchant": "walmart.ca", "country": "CA", "url": "https://www.greatcanadianrebates.ca/details/old/",
                 "state": "ok", "fetched_at": NOW.isoformat(), "reading": rd}])
    f = Fetch()
    res = P.compare(Q_CA, reg, now=NOW + timedelta(minutes=1), fetch=f, cache=cache)
    assert "https://www.rakuten.ca/walmart" in f.urls and "https://www.greatcanadianrebates.ca/details/walmart.ca/" in f.urls
    assert row(res, "rakuten-ca")["value_pct"] == 10 and not row(res, "gcr")["cached"]


def test_exhausted_budget_starts_no_new_requests(reg):
    # Fails if: with two countries, the first merchant uses up the whole time budget and the second still starts requests
    f = Fetch()
    out = P.read_rates(W_US, [p for p in reg.for_country("US") if p.connected], reg, now=NOW, fetch=f, budget_s=0)
    assert f.urls == [] and all(v["why"] == "这次读页超时" for v in out.values())


def test_portal_site_in_question_is_not_a_merchant(reg):
    # Fails if: "walmart.ca 在 Rakuten.ca 哪个返利网更高" (which portal pays more for walmart.ca, Rakuten.ca?) treats rakuten.ca as a merchant to compare
    assert [m.domain for m in P.targets("walmart.ca 在 Rakuten.ca 哪个返利网更高", reg).merchants] == ["walmart.ca"]


def test_gate_round2_rules(reg):
    # Fails if: "加拿大 Target" (Target Canada) passes with target.com's comparison; the model returning the "not compared" template skips
    # re-querying; item lines attribute other portals' rates;
    # uppercase HTTPS links bypass the allow-list; an offer question that found [O<n>] this turn and also compared portals is
    # overridden by comparison checks / fallback
    tgt = CD.search({"query": "target.com 哪个返利网最高"}, Ctx(), kb=None, now=NOW, fetch=Fetch())
    call = [{"capability": G.CAP, "status": "succeeded", "result": {"status": "succeeded", "receipt": {"result": tgt}}}]
    assert "没认出" in (G.problem(tgt["answer"], G.context("加拿大 Target 哪个返利网最高", call)) or "")
    good = CD.search({"query": Q_CA}, Ctx(), kb=None, now=NOW, fetch=Fetch())
    gcall = [{"capability": G.CAP, "status": "succeeded", "result": {"status": "succeeded", "receipt": {"result": good}}}]
    gctx = G.context(Q_CA, gcall)
    assert G.problem(P.FAIL_TEXT, gctx) is not None
    pr = good["portal"]
    swap = good["answer"].replace("③ Great Canadian Rebates(现金:最高 0.5%", "③ Great Canadian Rebates(现金:最高 10%")
    assert "Great Canadian Rebates" in (P.problem(swap, pr) or "")
    assert "链接" in (P.problem(good["answer"] + "\n细节:HTTPS://evil.example/x", pr) or "")
    o = {"ref": "O12", "status": "active", "title": "Amex 开卡 60k", "end_day": "2026-12-31", "sources": []}
    kb_res = {"offers": [o], "inactive": [], "nodes": [], "today": "2026-11-29"}
    both = [{"capability": G.CAP, "status": "succeeded", "result": {"status": "succeeded", "receipt": {"result": kb_res}}}] + gcall
    octx = G.context("Amex 开卡奖励多少", both)
    assert "O12" in G.fallback(octx) and P.MARK not in G.fallback(octx)


def test_connector_round2(monkeypatch, reg):
    # Fails if: with a broken registry, explicit comparison questions fall into the offer KB; "哪个返利网最高" (which portal pays most) after char 200
    # isn't recognised
    monkeypatch.setattr(P, "load", lambda path=P.PATH: (_ for _ in ()).throw(P.PortalError("broken")))
    from gideon.core.executor import BeforeEffectError
    with pytest.raises(BeforeEffectError):
        CD.search({"query": Q_CA}, Ctx(), kb=None, now=NOW, fetch=Fetch())
    monkeypatch.undo()
    long_q = "walmart.ca " + "我想买点东西," * 30 + "现在哪个返利网最高"
    assert CD.search({"query": long_q}, Ctx(), kb=None, now=NOW, fetch=Fetch())["qtype"] == "portal"


def test_registry_inf_max_kb():
    # Fails if: max_kb = inf (valid TOML) leaks OverflowError
    raw = _raw()
    raw["portal"][0]["max_kb"] = float("inf")
    with pytest.raises(P.PortalError):
        P.parse(raw)


def test_dual_conclusion_keeps_both_champions_and_upto(reg):
    # Fails if: the two-country conclusion drops the second site's winner; "最高 10%" (up to 10%) becomes an unconditional 10%; with only
    # cache misses it still says "read 3 pages"
    ans = P.render(P.compare("去 walmart 消费哪个返利网最高", reg, now=NOW, fetch=Fetch()))
    concl = ans.splitlines()[0]
    assert "Rakuten.ca" in concl and "Capital One Shopping" in concl and len(concl) <= 80
    cold = P.render(P.compare(Q_CA, reg, now=NOW, fetch=Fetch(), live=False))
    assert "一个返利网的页面都没读到" in cold and "读了 3 个" not in cold


def test_answer_exit_draft_passes_portal_check(reg):
    # Red if: with the "结论:" section name dropped on the Q&A exit, the comparison check finds no conclusion line → correct answers get rejected;
    # a title / first paragraph naming the second-placed one is still blocked
    res = P.compare(Q_CA, reg, now=NOW, fetch=Fetch())
    out = plainout.answer_template(P.render(res))
    assert "结论:" not in out and P.problem(out, res) is None, (out, P.problem(out, res))
    best = row(res, res["targets"][0]["best"])["name"]
    other = row(res, "gcr")["name"]
    bad = out.replace(best, "@@").replace(other, best).replace("@@", other)
    assert P.problem(bad, res)
