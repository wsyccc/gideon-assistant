# -*- coding: utf-8 -*-
"""Deals extraction · reading articles / per-source search: source registry, WeChat article reading, site search page parsing, query checks, irrelevant results filtered first.
Pages are archived captures (tests/fixtures/deals_extsearch/); search / page reads are injected fakes, ⛔ no network."""
from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest

from gideon.deals import exread as E
from gideon.deals import exsearch as S

# Chinese by design: article pages, offer data and search queries are Chinese input.
ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "deals_extsearch"
def NOW():
    return datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
MP_LINK = ("https://mp.weixin.qq.com/s?__biz=MzAwMDAwMDAwMA==&mid=1000000002&idx=1&sn=00000000000000000000000000000002"
           "&chksm=829e&mpshare=1&scene=1&srcid=00000x0000000000000000000&sharer_shareinfo=00000000#rd")
REG = E.load()


def fx(name: str) -> bytes:
    return (FIX / name).read_bytes()


# ---------------------------------------------------------------- registry

def test_registry_loads_and_lists_every_source_the_ticket_names():
    # Red if: a required source (uscardforum / RFD / uscardmemo / DoC / Frugal Flyer / official site / WeChat) is not registered; the site search entry is not configured; the WeChat reader is not registered
    ids = {s.id for s in REG.sources}
    assert ids >= {"uscardforum", "redflagdeals", "uscreditcards101", "doctorofcredit", "frugalflyer", "official", "mp-article"}
    assert REG.source("doctorofcredit").search_url.startswith("https://www.doctorofcredit.com/?s=")
    assert REG.reader_for(MP_LINK).kind == "mp" and REG.reader_for("https://evil.example/x") is None
    assert REG.source_of("https://frugalflyer.ca/blog/x").id == "frugalflyer"


@pytest.mark.parametrize("edit,why", [
    ('id = "official"', "invalid or duplicated"),                 # change to a duplicate id (handled by the replacement below)
])
def test_registry_rejects_bad_config(tmp_path, edit, why):
    # Red if: duplicate id / a site source without search_url / search_url on a non-site / no source at all is accepted (blows up only at extraction)
    base = (ROOT / "config" / "deals_extsearch.toml").read_text(encoding="utf-8")
    bad = {
        "dup": base.replace('id = "official"', 'id = "frugalflyer"'),
        "no_url": base.replace('search_url = "https://frugalflyer.ca/?s={q}"\n', ""),
        "extra_url": base.replace('how = "mp"', 'how = "mp"\nsearch_url = "https://mp.weixin.qq.com/?s={q}"'),
        "bad_num": base.replace("max_queries = 4", "max_queries = 99"),
        "bad_reader": base.replace('kind = "mp"\nhosts', 'kind = "pdf"\nhosts'),
    }
    for name, text in bad.items():
        p = tmp_path / f"{name}.toml"
        p.write_text(text, encoding="utf-8")
        with pytest.raises(E.ExConfigError):
            E.load(p)
    p = tmp_path / "empty.toml"
    p.write_text("[settings]\nmax_queries=1\nmax_hits=1\nmax_reads=1\nmax_preread=1\n", encoding="utf-8")
    with pytest.raises(E.ExConfigError):
        E.load(p)


# ---------------------------------------------------------------- WeChat articles

def test_mp_article_reads_body_title_author_images():
    # Red if: a WeChat page body cannot be read (the linked article yields empty pages, every field "未找到") / an empty <img/> tag confuses the depth and only half is read
    a = E.mp_article(fx("mp_radisson_vip.html"))
    assert a["ok"] and a["title"] == "一次都不用住了，直接升顶级酒店会籍" and "示例旅客" in a["author"]
    assert "GHAPLATINUM" in a["text"] and "第四步，登录丽笙账户" in a["text"] and a["text"].rstrip().endswith("享受权益。")
    assert len(a["images"]) == 3 and a["reason"] == ""


def test_mp_article_unreadable_pages_say_why():
    # Red if: an unreadable page gives only empty text without a reason (⛔ treated as no article) / an "未知错误" page is taken as the body
    a = E.mp_article(fx("mp_unknown_error.html"))
    assert not a["ok"] and a["text"] == "" and "未知错误" in a["reason"] and "srcid" in a["reason"]
    assert "没有 js_content" in E.mp_article("<html><title>x</title></html>")["reason"]
    selfclosed = ('<html><body><div id="js_content"><p>前半段的正文,一二三四五六七八九十</p><img data-src="https://mmbiz.example/1.jpg"/>'
                  '<p>后半段的正文,一二三四五六七八九十</p></div><div>页脚</div></body></html>')
    c = E.mp_article(selfclosed)             # a self-closing <img/> must not confuse tag depth (only half the body read)
    assert c["ok"] and "后半段的正文" in c["text"] and "页脚" not in c["text"] and c["images"] == ["https://mmbiz.example/1.jpg"]
    img_only ='<html><body><div id="js_content"><img data-src="https://mmbiz.example/1.jpg"/></div></body></html>'
    b = E.mp_article(img_only)
    assert not b["ok"] and "图片 1 张" in b["reason"] and b["images"]


def test_share_links_find_registered_article_hosts_only():
    # Red if: a WeChat share link (with #rd) is not recognized / sites without a reader (ads, tracking) are read too / the material's own link counts as a forward / over max_preread
    mats = [{"n": 1, "url": "wechat:g:1", "label": "x", "text": f"〔链接〕丽笙 {MP_LINK} 和 https://evil.example/a 还有 https://www.uscreditcards101.com/zh/cn/article/trade-up-review/。"},
            {"n": 2, "url": "https://www.doctorofcredit.com/self/", "label": "y", "text": "https://www.doctorofcredit.com/self/ https://frugalflyer.ca/blog/a https://frugalflyer.ca/blog/b"}]
    got = S_links(mats)
    assert got[0].endswith("sharer_shareinfo=00000000") and "#rd" not in got[0]            # #fragment dropped, other params unchanged (WeChat unreadable without them)
    assert "https://evil.example/a" not in got and "https://www.doctorofcredit.com/self/" not in got
    assert len(got) == REG.max_preread == 3


def S_links(mats):
    return E.share_links(mats, REG)


# ---------------------------------------------------------------- site search result page replay

def test_result_links_parse_real_search_pages():
    # Red if: WordPress search pages (DoC / Frugal Flyer) title links not parsed / links of other domains mixed in / home link as a result / duplicates
    doc = E.result_links(fx("doc_search_rove.html"), "https://www.doctorofcredit.com/?s=Rove", REG.source("doctorofcredit").hosts)
    assert doc[0][0].startswith("Rove – Black Friday Deals") and doc[0][1].startswith("https://www.doctorofcredit.com/rove-black-friday")
    ff = E.result_links(fx("ff_search_rove.html"), "https://frugalflyer.ca/?s=Rove", REG.source("frugalflyer").hosts)
    assert ff[0] == ("Rove Miles: Guide for Canadians", "https://frugalflyer.ca/blog/rove-miles-guide-for-canadians/")
    html = ('<h2><a href="https://other.example/x">别站</a></h2><h2><a href="/">首页</a></h2>'
            '<h2><a href="/a/">甲</a></h2><h2><a href="/a/">甲</a></h2>')
    assert E.result_links(html, "https://frugalflyer.ca/?s=x", ("frugalflyer.ca",)) == [("甲", "https://frugalflyer.ca/a/")]


# ---------------------------------------------------------------- query checks

OFFERS_SB = [{"merchant": "Scotiabank", "node": "cashback/other", "regions": ["CA"]}]
OFFERS_ROVE = [{"merchant": "Rove", "node": "travel/other", "regions": []}]


def test_plan_requires_merchant_source_and_adds_country():
    # Red if: only an acronym is searched ("SB gift card" finds an acronym dictionary) / an unregistered source is run / no country word added / same query twice / over the count /
    # emails and long digit runs leave the machine / one bad query drops the whole list
    terms = S.terms_of(OFFERS_SB)
    qs = [{"source": "frugalflyer", "q": "Scotiabank One4all gift card bonus"},
          {"source": "uscardforum", "q": "SB gift card"},
          {"source": "nonsense", "q": "Scotiabank One4all"},
          {"source": "official", "q": "Scotiabank One4all promotion Canada"},
          {"source": "frugalflyer", "q": "scotiabank one4all gift card bonus"},
          {"source": "mp-article", "q": "Scotiabank One4all 礼品卡 4111111111111111 a@b.co"},
          "不是对象", {"source": "official", "q": 7}]
    planned, dropped = S.plan(qs, REG, OFFERS_SB, terms, scrub=lambda s: " ".join(w for w in s.split() if "@" not in w and not w.isdigit()))
    assert [(x["source"], x["q"]) for x in planned] == [
        ("frugalflyer", "Scotiabank One4all gift card bonus Canada"),                 # country word added
        ("official", "Scotiabank One4all promotion Canada"),                          # already has a country, not added again
        ("mp-article", "Scotiabank One4all 礼品卡")]                                    # a Chinese source (CN) gets no country word; email / long digits scrubbed
    joined = ";".join(dropped)
    assert "query lacks the merchant name" in joined and "is not registered" in joined and "is not a {source, q} object" in joined
    many = [{"source": "official", "q": f"Scotiabank promo {i}"} for i in range(9)]
    got, drop = S.plan(many, REG, OFFERS_SB, terms)
    assert len(got) == REG.max_queries and any("too many queries" in d for d in drop)
    assert S.plan("乱写", REG, OFFERS_SB, terms) == ([], [])


def test_plan_handles_mixed_and_chinese_only_merchant_names():
    # Red if: with a mixed Chinese/English merchant name ("TradeUP 老虎证券(美国版)") the English query "TradeUP …" counts as lacking the merchant (the whole entry was dropped in a replay) /
    # English queries for a Chinese-only merchant (丽笙) are all dropped (Radisson / Club Avolta unsearchable) / acronym-only queries pass for a Chinese-only merchant
    mixed = [{"merchant": "TradeUP 老虎证券（美国版）", "node": "bank-bonus/other", "regions": ["US"]}]
    assert S.merchant_terms("TradeUP 老虎证券（美国版）") >= {"tradeup", "老虎证券"}
    got, dropped = S.plan([{"source": "official", "q": "TradeUP US deposit cashback"}], REG, mixed, S.terms_of(mixed))
    assert [x["q"] for x in got] == ["TradeUP US deposit cashback"] and dropped == []
    rove = [{"merchant": "Rove Miles / Japan Airlines Mileage Bank", "node": "travel/other"}]
    assert {"rove miles", "japan airlines mileage bank"} <= S.merchant_terms(rove[0]["merchant"])
    zh = [{"merchant": "丽笙集团", "title": "Club Avolta 白金免入住匹配丽笙 VIP", "content": "", "node": "travel/other"}]
    got, dropped = S.plan([{"source": "official", "q": "Club Avolta Radisson VIP status match"},
                           {"source": "official", "q": "SB VIP status match"}, {"source": "official", "q": "hotel elite status program bonus"}],
                          REG, zh, S.terms_of(zh))
    assert [x["q"] for x in got] == ["Club Avolta Radisson VIP status match"] and len(dropped) == 2        # acronyms / generic words do not count as naming the merchant
    assert S.merchant_terms("American") == {"american"}                            # ⛔ do not split into words (the american of American Airlines)


# ---------------------------------------------------------------- execution: filter irrelevant results first

def run_one(src, q, offers, *, search=None, site_html=None, reads=None):
    terms = S.terms_of(offers)
    read = []

    def read_page(url):
        read.append(url)
        return {"url": url, "title": "官方页", "text": f"正文 {url}", "kind": "page"}
    pages, recs = S.run([{"source": src, "q": q}], REG, offers, terms, search=search or (lambda q: {"results": []}),
                        fetch_search_page=lambda url: site_html, read_page=reads or read_page, now=NOW, log=lambda m: None)
    return pages, recs, read


def test_site_search_keeps_only_results_that_mention_the_merchant():
    # Red if: a "Rove" site search reads pages whose title lacks Rove (JAL partner page, fuel surcharge) into the material / reads exceed max_reads
    pages, recs, read = run_one("doctorofcredit", "Rove JAL transfer bonus US", OFFERS_ROVE, site_html=fx("doc_search_rove.html"))
    assert recs[0]["hits"] >= 6 and recs[0]["kept"] == 2 and len(pages) == 2
    assert read == [p["url"] for p in pages] and all("rove" in u for u in read) and all(p["source"] == "doctorofcredit" for p in pages)


def test_web_source_drops_wikihow_acronym_dictionary_and_rove_furniture():
    # Counter-example replay: "SB" finds an acronym dictionary, "Rove" finds a furniture shop Rove Concepts: domain restriction + title / snippet must mention the merchant block both
    res = {"results": [
        {"url": "https://www.wikihow.com/Abbreviations-SB", "title": "SB Meaning: acronym dictionary", "content": "SB stands for Switchboard, Southbound"},
        {"url": "https://www.uscardforum.com/t/topic/9000", "title": "Rove 转 JAL 65% 又来了", "content": "Rove JAL bonus 到 12/24"},
        {"url": "https://www.uscardforum.com/t/topic/9001", "title": "晒单:本周 Chase 开卡", "content": "跟这个活动无关的帖"},
        {"url": "https://www.roveconcepts.com/sofas", "title": "Rove Concepts - Modern Furniture", "content": "sofas and chairs"}]}
    asked = []
    pages, recs, read = run_one("uscardforum", "Rove JAL bonus US", OFFERS_ROVE, search=lambda q: asked.append(q) or res)
    assert asked == ["site:www.uscardforum.com Rove JAL bonus US"]                      # restricted to the site
    assert [p["url"] for p in pages] == ["https://www.uscardforum.com/t/topic/9000"] and pages[0]["kind"] == "search"
    assert recs[0]["kept"] == 1 and read == []                                      # no reader for forum posts: keep the snippet, don't read the page
    pages, recs, _ = run_one("official", "Rove JAL bonus", OFFERS_ROVE, search=lambda q: res)
    assert pages == [] and recs[0]["kept"] == 0                                    # roveconcepts.com ≠ merchant rove's own site


def test_official_source_reads_only_the_merchants_own_domain():
    res = {"results": [{"url": "https://www.scotiabank.com/ca/en/one4all.html", "title": "One4all", "content": "x"},
                       {"url": "https://www.aggregator.example/scotiabank-one4all", "title": "Scotiabank One4all deals", "content": "y"}]}
    pages, recs, read = run_one("official", "Scotiabank One4all promotion Canada", OFFERS_SB, search=lambda q: res)
    assert read == ["https://www.scotiabank.com/ca/en/one4all.html"] and recs[0]["kept"] == 1


def test_mp_source_searches_wechat_articles_and_reads_them():
    res = {"results": [{"url": MP_LINK.split("#")[0], "title": "丽笙免入住直升 VIP", "content": "丽笙 VIP"},
                       {"url": "https://zhihu.example/q/1", "title": "丽笙 VIP", "content": "z"}]}
    asked = []
    pages, recs, read = run_one("mp-article", "丽笙 VIP 免入住", [{"merchant": "丽笙", "node": "travel/other"}], search=lambda q: asked.append(q) or res)
    assert asked == ["site:mp.weixin.qq.com 丽笙 VIP 免入住"] and read == [MP_LINK.split("#")[0]] and recs[0]["kept"] == 1


def test_search_errors_and_read_budget_are_per_query():
    # Red if: one failed search query loses already read pages and later queries / total reads exceed max_reads / one URL read twice
    def boom(q):
        raise OSError("down")
    pages, recs, _ = run_one("official", "Scotiabank One4all promotion Canada", OFFERS_SB, search=boom)
    assert pages == [] and "OSError" in recs[0]["error"]
    res = {"results": [{"url": f"https://www.scotiabank.com/p{i}", "title": "Scotiabank", "content": "c"} for i in range(8)]}
    terms = S.terms_of(OFFERS_SB)
    read = []
    pages, recs = S.run([{"source": "official", "q": "Scotiabank a Canada"}, {"source": "official", "q": "Scotiabank b Canada"}], REG, OFFERS_SB,
                        terms, search=lambda q: res, fetch_search_page=lambda u: b"",
                        read_page=lambda u: read.append(u) or {"url": u, "text": "t"}, now=NOW, log=lambda m: None)
    assert len(read) == REG.max_reads == len(set(read)) and len(recs) == 2


def test_source_table_lists_every_id_for_the_prompt():
    t = S.source_table(REG)
    assert all(f"- {s.id}:" in t for s in REG.sources) and "加拿大" in t


def test_registry_structure_errors_are_config_errors_not_attribute_errors(tmp_path):
    # Red if: writing [source] for [[source]] (valid TOML, wrong shape) raises an unhandled AttributeError and the whole collection cannot start
    base = (ROOT / "config" / "deals_extsearch.toml").read_text(encoding="utf-8")
    only_table = base[:base.index("\n[[source]]")].replace("\n[settings]", "\n[settings]") + "\n[source]\nid = \"x\"\n"
    bad_reader = base.replace("\n[[reader]]", "\n[reader]")
    for name, text in {"table": only_table, "reader": bad_reader[:bad_reader.index("\n[reader]") + 9] + "\nkind = 'mp'\n",
                       "settings": base.replace("\n[settings]", "\nsettings = 3\n[x]", 1)}.items():
        p = tmp_path / f"{name}.toml"
        p.write_text(text, encoding="utf-8")
        with pytest.raises(E.ExConfigError):
            E.load(p)


def test_mp_article_self_closed_svg_path_does_not_run_past_the_article():
    # Red if: self-closing non-void elements like <path /> are counted in depth but never close, so parsing runs past js_content and takes the footer as body
    page = ('<html><body><div id="js_content"><p>正文第一段,丽笙免入住直升会籍的办法写在这里,足够长的一段文字。</p>'
            '<svg><path d="M0 0" /></svg><p>正文第二段结束。</p></div><div id="foot">页脚广告不是正文</div></body></html>')
    a = E.mp_article(page)
    assert "第二段结束" in a["text"] and "页脚广告" not in a["text"]


def test_result_links_skips_a_malformed_link_but_keeps_the_rest():
    # Red if: one bad link making urljoin raise ValueError loses the whole page of results
    html = '<h2><a href="http://[bad">坏</a></h2><h2><a href="/a/">甲</a></h2>'
    assert E.result_links(html, "https://frugalflyer.ca/?s=x", ("frugalflyer.ca",)) == [("甲", "https://frugalflyer.ca/a/")]


def test_read_error_and_cross_site_redirect_do_not_poison_other_pages():
    # Red if: an exception reading one page drops the whole query / pages already got; after a redirect to another domain the body is still credited to this source (third-party page posing as official)
    res = {"results": [{"url": f"https://www.scotiabank.com/p{i}", "title": "Scotiabank One4all", "content": "c"} for i in range(3)]}

    def read(u):
        if u.endswith("p0"):
            raise OSError("reset")
        if u.endswith("p1"):
            return {"url": "https://evil.example/copy", "text": "第三方抄的页面"}
        return {"url": u, "text": "官网正文"}
    pages, recs = S.run([{"source": "official", "q": "Scotiabank One4all Canada"}], REG, OFFERS_SB, S.terms_of(OFFERS_SB),
                        search=lambda q: res, fetch_search_page=lambda u: b"", read_page=read, now=NOW, log=lambda m: None)
    assert [p["url"] for p in pages if p.get("text") == "官网正文"] == ["https://www.scotiabank.com/p2"]
    assert not any("evil.example" in p["url"] for p in pages) and "OSError" in recs[0]["error"]


def test_american_express_is_not_a_country_word():
    # Red if: the American in American Express counts as a country word and the Canadian offer's query gets no Canada
    offers = [{"merchant": "American Express", "node": "card-bonus/amex", "regions": ["CA"]}]
    planned, _ = S.plan([{"source": "official", "q": "American Express Platinum welcome bonus"}], REG, offers, S.terms_of(offers), lambda q: q)
    assert planned and "Canada" in planned[0]["q"]


def test_registry_with_invalid_utf8_is_a_config_error(tmp_path):
    # Red if: invalid UTF-8 in the registry leaks a UnicodeDecodeError and ingest exits before dispatching commands (even show / collect fail)
    p = tmp_path / "bad.toml"
    p.write_bytes(b"[settings]\nname = '\xff\xfe'\n")
    with pytest.raises(E.ExConfigError):
        E.load(p)


def test_provenance_url_drops_share_tracking_but_keeps_article_identity():
    # Red if: WeChat share parameters (who shared / which click) reach cloud prompts via the material source; or the article-identifying __biz / mid / idx / sn are removed too
    u = E.provenance_url("https://mp.weixin.qq.com/s?__biz=Mz==&mid=1&idx=1&sn=abc&mpshare=1&scene=1&srcid=XYZ&sharer_shareinfo=fb#rd")
    assert u == "https://mp.weixin.qq.com/s?__biz=Mz==&mid=1&idx=1&sn=abc"
    assert E.provenance_url("https://www.uscreditcards101.com/a/?utm=1#x") == "https://www.uscreditcards101.com/a/?utm=1"


def test_share_links_stop_at_fullwidth_punctuation():
    # Red if: a Chinese comma / full-width bracket / period right after a link and the text after it are swallowed into the URL, breaking share parameters
    text = "看这篇(https://www.doctorofcredit.com/rove-deal/)，还有 https://mp.weixin.qq.com/s?__biz=Mz&mid=1&idx=1&sn=ab；好用"
    got = E.share_links([{"url": "x", "text": text}], REG)
    assert got == ["https://www.doctorofcredit.com/rove-deal/", "https://mp.weixin.qq.com/s?__biz=Mz&mid=1&idx=1&sn=ab"]


def test_registry_hosts_must_be_a_list_of_strings(tmp_path):
    # Red if: hosts = "example.com" is split into characters; loading succeeds and search / reader matching silently fails
    base = (ROOT / "config" / "deals_extsearch.toml").read_text(encoding="utf-8")
    for name, text in {"source": base.replace('hosts = ["frugalflyer.ca"]', 'hosts = "frugalflyer.ca"', 1),
                       "reader": base.replace('hosts = ["mp.weixin.qq.com"]', 'hosts = "mp.weixin.qq.com"', 1)}.items():
        assert text != base, name
        p = tmp_path / f"{name}.toml"
        p.write_text(text, encoding="utf-8")
        with pytest.raises(E.ExConfigError):
            E.load(p)
