# -*- coding: utf-8 -*-
"""Deal extraction graph: pre-read forwarded official-account articles -> extract -> search by source -> judge same thing and fill -> check conflicting claims -> wrap up.
Model / search / page read are all injected fakes (each fake model reply first passes the real code check), ⛔ no network. Replays use invented chat messages."""
from __future__ import annotations

import importlib.util
import json
from datetime import date
from pathlib import Path

from gideon.adapters import flowgraph as FG
from gideon.deals import catalog as C
from gideon.deals import exread as E
from gideon.deals import extract as X
from gideon.deals import extractflow as XF

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("deals_ingest_flow", ROOT / "services" / "deals_kb" / "ingest.py")
IG = importlib.util.module_from_spec(spec)
spec.loader.exec_module(IG)
FIX = ROOT / "tests" / "fixtures" / "deals_extsearch"
CAT = C.load()
TODAY = date(2026, 12, 21)
REG = E.load()
MP = ("https://mp.weixin.qq.com/s?__biz=MzAwMDAwMDAwMA==&mid=1000000002&idx=1&sn=00000000000000000000000000000002"
      "&mpshare=1&scene=1&srcid=00000x0000000000000000000&sharer_shareinfo=00000000")


class Script:
    """Fake model: returns preset JSON in order, each reply first passing the real code check (a bad one turns the test red, ⛔ never let through silently)."""

    def __init__(self, *outs):
        self.outs, self.prompts = list(outs), []

    def __call__(self, text, check, keys):
        self.prompts.append(text)
        out = self.outs.pop(0)
        if out is None:
            return None, "the model gave no result"
        assert check(out) is None, check(out)
        return out, "fake"


def chat(*texts, group="测试VIP群", who="群友A"):
    return {"group": group, "msgs": [{"n": i + 1, "svr": str(100 + i), "at": "2026-12-19T22:16:00+00:00", "who": who, "text": t,
                                      "own": t, "fwd": False, "url": f"wechat:{group}:{100 + i}"} for i, t in enumerate(texts)]}


def offer(**kw):
    o = {"node": "travel/other", "same_as": "", "merchant": "丽笙", "title": "丽笙免入住直升 VIP 会籍", "content": "无需入住即可直升丽笙 VIP",
         "conditions": "", "reward": "", "reward_cad": None, "start_day": "", "end_day": "", "regions": [], "says_ended": False,
         "steps": {}, "src": {"merchant": [1], "title": [1], "content": [1]}}
    o.update(kw)
    return o


def first(offers, **kw):
    return {"offers": offers, "lookups": [], "queries": [], "unsure": [], "doubts": [], "conflicts": [], **kw}


def article(path="mp_radisson_vip.html"):
    def read(url):
        a = E.mp_article((FIX / path).read_bytes())
        return {"url": url.split("#")[0], "title": a["title"], "text": a["text"], "author": a["author"], "images": len(a["images"]),
                "error": a["reason"] if not a["ok"] else ""}
    return read


def run(mats, agent, **kw):
    if "links" not in kw and mats and "raw" in mats[0]:
        kw["links"] = mats[0]["raw"]
    return XF.run(mats, agent=agent, cat=CAT, known={}, today=TODAY, registry=REG, log=lambda m: None, **kw)


# ---------------------------------------------------------------- only an official-account link in the group

def mats634():
    """Like ingest.process: build materials, find forwarded links in the unmasked text, then mask; links reach run via the material's raw key (test convenience, not a material field)."""
    raw = X.chat_materials(chat(f"〔链接〕一次都不用住了，直接升顶级酒店会籍:拿下丽笙VIP！ {MP}#rd"))
    links = E.share_links(raw, REG)
    assert links == [MP], links                      # full link before masking
    mats = X.cloud_safe(raw)
    assert MP not in mats[0]["text"]                  # long parameters are cut by masking, which is why links must be found before it
    mats[0]["raw"] = links
    return mats


def test_replay_634_forwarded_wechat_article_is_read_before_extraction():
    # Red if: an official-account article forwarded in the group isn't pre-read (pages empty, every field "未找到") / the article body isn't made a material for the first extraction / steps can't cite it /
    # the source isn't the article link / the extraction record lacks the pre-read result; compare field completion before and after
    mats = mats634()
    old = X.normalize(offer(steps={"requirement": "一次都不用住"}, src={"merchant": [1], "title": [1], "content": [1], "steps.requirement": [1]}))
    new_offer = offer(steps={"apply": "注册丽笙账号,再用 GHAPLATINUM 注册 Club Avolta 白金会籍并关联丽笙账号",
                             "link": "https://blog.example/club-avolta-plat", "requirement": "一次都不用住",
                             "payout": "关联成功后丽笙账户直接升级 VIP,有效期两年",
                             "caveats": "之前关联过 Club Avolta 和丽笙账户的,要先解绑再重新绑定"},
                      conditions="Club Avolta 白金会籍可匹配丽笙 VIP",
                      src={"merchant": [1], "title": [1], "content": [2], "conditions": [2], "steps.apply": [2], "steps.link": [2],
                           "steps.requirement": [1], "steps.payout": [2], "steps.caveats": [2]})
    ag = Script(first([new_offer]))
    rec = run(mats, ag, read_article=article())
    assert rec["ok"] and rec["reads"][0]["ok"] and rec["reads"][0]["title"].startswith("一次都不用住了") and rec["reads"][0]["images"] == 3
    assert [m["n"] for m in rec["materials"]] == [1, 2] and rec["materials"][1]["url"] == E.provenance_url(MP)
    assert "sharer_shareinfo" not in rec["materials"][1]["url"] and "srcid" not in rec["materials"][1]["url"]       # the sharer's info doesn't travel into the prompt with the source
    link_lines = [ln for ln in ag.prompts[0].splitlines() if ln.startswith("链接:https://mp.weixin.qq.com")]
    assert link_lines and all("sharer_shareinfo" not in ln and "srcid=" not in ln for ln in link_lines)      # the article material's "链接:" line carries no sharer parameters
    assert "GHAPLATINUM" in ag.prompts[0] and "转发的文章(示例旅客Blog)" in ag.prompts[0]
    o = rec["offers"][0]
    assert o["src"]["steps.apply"] == [2] and o["steps"]["link"] == "https://blog.example/club-avolta-plat"
    before, after = IG.field_fill({"offers": [old]}), IG.field_fill(rec)
    assert after["filled"] > before["filled"] and after["rate"] > before["rate"]
    offer_put, _src, _oid = X.to_put(o, {m["n"]: m["url"] for m in rec["materials"]}, {"url": "wechat:g:1", "title": "t"})
    assert offer_put["field_src"]["steps.apply"] == E.provenance_url(MP)            # source = article link (without sharer parameters), not the group message


def test_unreadable_article_records_reason_and_does_not_block_extraction():
    # Red if: an unreadable article is silently treated as absent (no reason recorded) / raising fails the whole extraction / the read exception is not caught
    mats = mats634()
    rec = run(mats, Script(first([offer()])), read_article=article("mp_unknown_error.html"))
    assert rec["ok"] and rec["reads"][0]["ok"] is False and "未知错误" in rec["reads"][0]["reason"] and len(rec["materials"]) == 1

    def boom(url):
        raise OSError("down")
    rec = run(mats634(), Script(first([offer()])), read_article=boom)
    assert rec["ok"] and "OSError" in rec["reads"][0]["reason"]
    rec = run(mats634(), Script(first([offer()])), read_article=None)            # no article reader: not read, no error
    assert rec["ok"] and rec["reads"] == []


def test_images_are_marked_unread_not_dropped():
    # Red if: an image message in the group counts as nothing / the record doesn't count unread images / the prompt doesn't tell the model "there is an image not read"
    mats = X.cloud_safe(X.chat_materials(chat("boa 存 3 个月给 1% 好像没啥用", "〔图片〕")))
    assert X.IMAGE_UNREAD in mats[1]["text"] and "〔图片〕" not in mats[1]["text"]
    ag = Script(first([offer(node="bank-bonus/other", merchant="Bank of America", title="美国银行存款奖励", content="存 3 个月给 1%",
                             regions=["US"], src={"merchant": [1], "title": [1], "content": [1]})]))
    rec = run(mats, ag)
    assert rec["unread_images"] == 1 and "内容没读到" in ag.prompts[0]


# ---------------------------------------------------------------- search by source + judge same thing

def sb_mats():
    return X.cloud_safe(X.chat_materials(chat("这周sb o4a 买100送 是even 吗？", "是every100", who="群友B")))


def sb_offer(**kw):
    kw.setdefault("src", {"merchant": [1], "title": [1], "content": [1, 2]})
    return offer(node="cashback/other", merchant="Scotiabank", title="Scotiabank One4all 礼品卡每买 100 有赠送",
                 content="这周 sb o4a 买100送,是 every100", regions=["CA"], **kw)


def site_enrich(pages_by_query, trace_sink=None):
    """The real make_enrich (search by source runs real code), only the network faked: web search / site search page / page read."""
    def search(q):
        return pages_by_query.get(q, {"results": []})

    def fetch_page(url, mb=None, ua=None):
        raise AssertionError(f"this path must not read pages:{url}")
    return IG.make_enrich(fetch_page=fetch_page, search=search, registry=REG, log=lambda m: None)


def test_replay_631_sb_is_scotiabank_and_search_results_are_judged_same_event():
    # Counter-example replay: in "sb One4all 礼品卡" sb means Scotiabank, not Swagbucks; code first filters out abbreviation dictionaries / other promos,
    # the model judges "same" for the rest one by one, and same = false ones may not be cited to fill fields
    res = {"results": [
        {"url": "https://www.wikihow.com/SB", "title": "SB meaning", "content": "SB acronym dictionary"},
        {"url": "https://www.uscreditcards101.com/zh/cn/article/scotia-one4all/", "title": "Scotiabank One4all 礼品卡买 100 送 10",
         "content": "Scotiabank One4all gift card: buy $100 get $10 bonus every purchase of $100 until 12/31/2026"},
        {"url": "https://www.uscreditcards101.com/zh/cn/article/scotia-old/", "title": "Scotiabank 2019 老活动", "content": "Scotiabank 2019 promo ended"}]}
    enrich = site_enrich({"site:www.uscreditcards101.com Scotiabank One4all gift card bonus Canada": res})
    q1 = first([sb_offer()], queries=[{"source": "uscreditcards101", "q": "Scotiabank One4all gift card bonus"},
                                      {"source": "uscardforum", "q": "SB gift card"}])
    fill = {"judged": [{"n": 3, "same": True, "why": "同一个 One4all 活动"}, {"n": 4, "same": False, "why": "2019 年老活动"}],
            "fills": [{"i": 0, "field": "end_day", "value": "2026-12-31", "src": [3]}], "verdicts": []}
    ag = Script(q1, fill)
    rec = run(sb_mats(), ag, enrich=enrich)
    assert rec["ok"] and rec["offers"][0]["end_day"] == "2026-12-31" and rec["offers"][0]["src"]["end_day"] == [3]
    assert [m["n"] for m in rec["materials"]] == [1, 2, 3, 4] and "uscreditcards101 · " in ag.prompts[1]
    assert "wikihow" not in ag.prompts[1]                                         # abbreviation dictionary filtered by code, never given to the model
    assert [d["n"] for d in rec["dropped"]] == [4] and rec["dropped"][0]["why"] == "2019 年老活动"
    tr = rec["queries"]
    assert any(t.get("source") == "uscreditcards101" and t["kept"] == 2 for t in tr) and any("lacks the merchant name" in t.get("dropped", "") for t in tr)
    assert "- uscreditcards101:" in ag.prompts[0] and "- doctorofcredit:" in ag.prompts[0]    # first extraction prompt carries the searchable source table (the model writes queries' source from it)
    assert "Scotiabank" in ag.prompts[0] and "判不准" in ag.prompts[0]          # the jargon table picks sb by context: Scotiabank, flagged doubtful if unsure


def test_judging_a_result_unrelated_blocks_citing_it():
    # Red if: fields filled from material the model judged unrelated are accepted (Rove -> the Rove Concepts furniture store)
    res = {"results": [{"url": "https://www.uscreditcards101.com/zh/cn/article/rove-chairs/", "title": "Rove 椅子评测",
                        "content": "Rove chair review ends 2026-12-30"}]}
    enrich = site_enrich({"site:www.uscreditcards101.com Rove JAL bonus US": res})
    off = offer(merchant="Rove", title="Rove 转 JAL 里程加赠", src={"merchant": [1], "title": [1]})
    bad_fill = {"judged": [{"n": 2, "same": False, "why": "家具"}], "fills": [{"i": 0, "field": "end_day", "value": "2026-12-30", "src": [2]}]}
    mats = X.cloud_safe(X.chat_materials(chat("Rove 又来JAL换分bonus了")))
    called = []

    def agent(text, check, keys):
        called.append(keys)
        if keys == X.KEYS:
            return first([off], queries=[{"source": "uscreditcards101", "q": "Rove JAL bonus"}]), "fake"
        assert check(bad_fill) and "判为同一件事" in check(bad_fill)                # citing a same=false one -> rejected
        ok = {"judged": bad_fill["judged"], "fills": []}
        assert check(ok) is None
        return ok, "fake"
    rec = run(mats, agent, enrich=enrich)
    assert rec["ok"] and rec["offers"][0]["end_day"] == "" and [d["n"] for d in rec["dropped"]] == [2] and len(called) == 2


def test_no_pages_found_skips_fill_and_keeps_first_result():
    # Red if: a second model call when the search finds nothing (wasted) / the whole entry dropped when the search fails
    ag = Script(first([sb_offer()], queries=[{"source": "official", "q": "Scotiabank One4all promotion"}]))
    rec = run(sb_mats(), ag, enrich=site_enrich({}))
    assert rec["ok"] and rec["pages"] == [] and len(ag.prompts) == 1 and rec["queries"][0]["kept"] == 0


# ---------------------------------------------------------------- conflicting claims

def boa_mats():
    return X.cloud_safe(X.chat_materials(chat("boa存3个月给1% 好像没啥用？还不如存X", "2个月，6% APY不错了", "fintech敢存100k也是勇敢", group="测试会员群1")))


def boa_first(**kw):
    o = offer(node="bank-bonus/other", merchant="Bank of America", title="美国银行存款奖励", content="存款拿奖励", regions=["US"],
              reward="1%", src={"merchant": [1], "title": [1], "content": [1], "reward": [1]})
    return first([o], conflicts=[{"offer": 0, "field": "reward", "point": "一人说存 3 个月给 1%,另一人说 2 个月 6% APY",
                                  "claims": [{"n": 1, "says": "boa存3个月给1%"}, {"n": 2, "says": "2个月，6% APY"}]}], **kw)


def test_replay_O647_unresolved_conflict_is_kept_as_pending_with_both_claims():
    # Red if: with two people disagreeing, one side ("1%") is written into the reward as true / the point and each side's words aren't in caveats / written as verified without searching
    ag = Script(boa_first())
    rec = run(boa_mats(), ag)                                               # no fill attached: can't check
    o = rec["offers"][0]
    assert rec["ok"] and o["reward"] == "" and "reward" not in o["src"]
    cav = o["steps"]["caveats"]
    assert "待核实" in cav and "存 3 个月给 1%" in cav and "boa存3个月给1%" in cav and "6% APY" in cav
    assert rec["conflicts"] == [{"field": "reward", "point": "一人说存 3 个月给 1%,另一人说 2 个月 6% APY", "resolved": False,
                                 "claims": [{"n": 1, "says": "boa存3个月给1%"}, {"n": 2, "says": "2个月，6% APY"}]}]
    put, _s, _ = X.to_put(o, {m["n"]: m["url"] for m in rec["materials"]}, {"url": "wechat:g:1", "title": "t"})
    assert put["reward"] == "" and put["field_src"]["reward"] == "未找到"


def test_conflict_resolved_by_official_page_takes_the_verified_value():
    # Red if: an official site / forum settles it but the conclusion is not used (entry stays unverified) / a verdict without a source / material judged unrelated is used
    page = {"results": [{"url": "https://www.bankofamerica.com/deposits/promo/", "title": "Bank of America deposit promotion",
                         "content": "Bank of America promo: earn 6% APY for 2 months on new deposits"}]}
    pages_text = {"https://www.bankofamerica.com/deposits/promo/":
                  "<html><title>BoA</title><body><p>Earn 6% APY for 2 months on new deposits.</p></body></html>"}
    enrich = IG.make_enrich(fetch_page=lambda u, mb=None, ua=None: pages_text[u].encode(), search=lambda q: page,
                            registry=REG, log=lambda m: None, resolver=lambda h: True)
    ag = Script(boa_first(queries=[{"source": "official", "q": "Bank of America deposit bonus"}]),
                {"judged": [{"n": 4, "same": True, "why": "官方活动页"}], "fills": [],
                 "verdicts": [{"c": 0, "value": "6% APY for 2 months", "src": [4]}]})
    rec = run(boa_mats(), ag, enrich=enrich)
    o = rec["offers"][0]
    assert rec["ok"] and o["reward"] == "6% APY for 2 months" and o["src"]["reward"] == [4]
    assert rec["conflicts"][0]["resolved"] is True and "待核实" not in o["steps"].get("caveats", "")
    assert rec["materials"][-1]["url"] == "https://www.bankofamerica.com/deposits/promo/"


def test_doubts_land_in_caveats():
    # Red if: the model's "term meaning unsure" is not recorded on the entry (flag it as doubtful, don't force a pick)
    ag = Script(first([sb_offer()], doubts=["sb:Scotiabank 还是 Swagbucks"]))
    rec = run(sb_mats(), ag)
    assert "存疑" in rec["offers"][0]["steps"]["caveats"] and "Swagbucks" in rec["offers"][0]["steps"]["caveats"] and rec["doubts"]


# ---------------------------------------------------------------- graph: every edge / path / the doc

def flow(agent, **kw):
    return XF.Flow(agent=agent, cat=CAT, known={}, today=TODAY, registry=REG, log=lambda m: None, **kw)


def test_routes_each_edge():
    # Red if: any routing exit changes without a test turning red
    f = XF.Flow
    for verdict, want in (("failed", "failed"), ("none", "none"), ("need", "need"), ("ready", "ready"), ("", "ready")):
        assert f.after_extract({"verdict": verdict}) == want
    assert f.after_search({"verdict": "found"}) == "found" and f.after_search({"verdict": "nothing"}) == "nothing"


def test_every_path_through_the_graph_and_doc_matches():
    # Red if: a conditional edge isn't covered by any path (missing_edges) / the flow diagram in the doc differs from the code
    mats = X.cloud_safe(X.chat_materials(chat("丽笙 VIP 免入住")))
    page = {"url": "https://www.scotiabank.com/p", "title": "t", "text": "Scotiabank bonus ends 12/31/2026", "kind": "page"}
    cases = [(Script(None), None),                                                                          # not extracted → failed
             (Script(first([])), None),                                                                      # not an offer → none
             (Script(first([offer()])), None),                                                               # missing fields but no fill → ready
             (Script(first([sb_offer(src={"merchant": [1], "title": [1], "content": [1]})])), lambda *a, **k: []),   # search finds nothing → nothing
             (Script(first([sb_offer(src={"merchant": [1], "title": [1], "content": [1]})]), {"judged": [{"n": 2, "same": True, "why": "y"}], "fills": []}),
              lambda *a, **k: [page])]
    walks = []
    for ag, en in cases:
        app = flow(ag, enrich=en, read_article=article()).build()
        _final, walk = FG.trace(app, {"mats": mats})
        walks.append(walk)
    assert [list(w) for w in walks] == [["preread", "extract"], ["preread", "extract"], ["preread", "extract", "settle"],
                                        ["preread", "extract", "search", "settle"], ["preread", "extract", "search", "fill", "settle"]]
    assert FG.missing_edges(app, walks) == []
    assert FG.doc_problem(app, ROOT / "docs" / "design" / "deals-extract-search.md", "deals-extract") is None


# ---------------------------------------------------------------- ingest side: read articles / page cap / links before masking / replay command

class _Resp:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def geturl(self):
        return "https://mp.weixin.qq.com/s?x=1"

    def read(self, n):
        b = self.data[self.pos:self.pos + n]
        self.pos += len(b)
        return b


class _Op:
    def __init__(self, data):
        self.data = data

    def open(self, req, timeout):
        self.ua = req.get_header("User-agent")
        return _Resp(self.data)


def test_fetch_page_real_accepts_bigger_pages_only_when_asked():
    # Red if: an official-account page (~4MB) is rejected by the generic 2MB cap / the big cap becomes the default for all pages / the cap parameter has no effect
    big = b"x" * 3_000_000
    try:
        IG.fetch_page_real("https://mp.weixin.qq.com/s?x=1", "ua", opener=_Op(big))
        assert False, "the default cap should reject"
    except IG.W.FeedError:
        pass
    data, final = IG.fetch_page_real("https://mp.weixin.qq.com/s?x=1", "ua", opener=_Op(big), max_bytes=8_000_000)
    assert len(data) == 3_000_000 and final.startswith("https://mp.weixin.qq.com")


def test_read_article_uses_registered_reader_and_reports_reasons():
    # Red if: an official-account page goes through generic parsing (js_content unreadable) / no reason on failure / a crawler UA is used (body only given to desktop UA) / internal or unregistered sites are read /
    # the page read exception escapes
    seen = []

    def fetch(url, mb=None, ua=None):
        seen.append((url, mb, ua))
        if "boom" in url:
            raise OSError("reset")
        name = "mp_unknown_error.html" if "bad" in url else "mp_radisson_vip.html"
        return (FIX / name).read_bytes(), url
    ra = IG.make_read_article(fetch_page=fetch, registry=REG, log=lambda m: None, resolver=lambda h: h != "intranet.local")
    ok = ra("https://mp.weixin.qq.com/s?a=1&srcid=2")
    assert ok["text"].startswith("前几天写了丽笙") and ok["title"].startswith("一次都不用住了") and ok["error"] == "" and ok["images"] == 3
    assert seen[0] == ("https://mp.weixin.qq.com/s?a=1&srcid=2", 8_000_000, IG.READER_UA) and "Chrome" in IG.READER_UA
    assert "未知错误" in ra("https://mp.weixin.qq.com/s?bad=1")["error"]
    assert "OSError" in ra("https://mp.weixin.qq.com/s?boom=1")["error"]
    assert ra("https://evil.example/x")["error"] == "no reader registered for this site"
    art = IG.make_read_article(fetch_page=lambda u, mb=None, ua=None: (b"<html><title>T</title><p>Offer ends 12/31/2026</p></html>", u),
                               registry=REG, log=lambda m: None, resolver=lambda h: True)
    got = art("https://www.doctorofcredit.com/some-post/")
    assert got["title"] == "T" and "12/31/2026" in got["text"] and got["error"] == ""


def test_share_links_are_taken_before_scrubbing_the_url():
    # Red if: links are looked for in masked material (sn / long parameters cut) / looked for even with no article reader attached
    raw = X.chat_materials(chat(f"丽笙 {MP}#rd"))
    assert IG.share_links_of(raw, lambda u: {}) == [MP]
    assert MP not in X.cloud_safe(raw)[0]["text"]
    assert IG.share_links_of(raw, None) is None


def test_field_fill_counts_wanted_fields():
    # Red if: field completion (conditions / reward / end date / six steps) is computed wrong and the replay before/after don't match
    full = X.normalize(offer(conditions="c", reward="r", end_day="2026-12-31",
                             steps={k: "v" for k in ("apply", "link", "requirement", "time_limit", "payout", "caveats")},
                             src={}))
    got = IG.field_fill({"offers": [full, X.normalize(offer())]})
    assert got["wanted"] == 18 and got["filled"] == 9 and got["rate"] == 0.5 and IG.field_fill({})["rate"] is None


def test_replay_command_shows_before_after_without_writing(capsys):
    # Red if: the replay command writes the DB / changes row state (display only); no before/after completion and pre-read / query / dropped records shown
    import io
    from types import SimpleNamespace

    class Store:
        def get(self, rid):
            return {"id": rid, "status": "done", "meta": {"chat": chat(f"〔链接〕丽笙 {MP}#rd")}, "url": "wechat:g:1", "title": "t",
                    "result": {"offers": [X.normalize(offer(steps={"requirement": "一次都不用住"}))]}}

        def update(self, *a, **k):
            raise AssertionError("replay must not write the DB")
    kb = SimpleNamespace(cat=CAT, offers=lambda where="": [])
    new = offer(steps={"apply": "注册丽笙账号,再用 GHAPLATINUM 注册 Club Avolta 白金会籍并关联丽笙账号", "requirement": "一次都不用住"},
                src={"merchant": [1], "title": [1], "content": [1], "steps.apply": [2], "steps.requirement": [1]})
    out = io.StringIO()
    rc = IG._replay(Store(), 634, kb=kb, agent=Script(first([new])), enrich=None, read_article=article(), now=IG.datetime(2026, 12, 21, tzinfo=IG.timezone.utc),
                    out=out)
    got = json.loads(out.getvalue())
    assert rc == 0 and got["before"]["fill"]["filled"] == 1 and got["after"]["fill"]["filled"] == 2
    assert got["after"]["reads"][0]["ok"] and got["after"]["unread_images"] == 0


def test_replay_does_not_queue_unknown_jargon_but_real_runs_do(monkeypatch):
    # Red if: replay (display only) writes model-flagged new terms into the shared lookup queue, affecting the scheduled lookup; a real run fails to record them
    seen = []
    monkeypatch.setattr(XF.J, "note_safe", lambda words, text, **kw: seen.append(list(words)) or {"queued": len(words)})
    mats = X.cloud_safe(X.chat_materials(chat("sb One4all 礼品卡,每买 100 送 10")))
    out = XF.run(mats, agent=Script(first([offer()], unsure=["sb"])), cat=CAT, known={}, today=TODAY, registry=REG, log=lambda m: None,
                 note_jargon=False)
    assert out["ok"] and seen == [] and "jargon" not in out
    out = XF.run(mats, agent=Script(first([offer()], unsure=["sb"])), cat=CAT, known={}, today=TODAY, registry=REG, log=lambda m: None)
    assert seen == [["sb"]] and out["jargon"] == {"queued": 1}


def test_without_registry_search_falls_back_to_the_first_query_text():
    # Red if: with the source registry unreadable the prompt only asks for queries, and no old query is left for the per-item search fallback
    got = {}

    def enrich(lookups, query, offers, **kw):
        got.update(query=query, kw=kw)
        return []
    mats = X.cloud_safe(X.chat_materials(chat("丽笙免入住直升")))
    flow = XF.Flow(agent=Script(first([offer()], queries=[{"source": "official", "q": "Radisson VIP upgrade"}])), cat=CAT, known={}, today=TODAY,
                   enrich=enrich, registry=None, log=lambda m: None)
    flow.build().invoke({"mats": mats})
    assert got["query"] == "Radisson VIP upgrade" and "queries" not in got["kw"]


def test_known_offers_are_found_again_after_the_article_is_read():
    # Red if: a merchant appearing only in the pre-read article isn't in known (computed before pre-read) -> the model lacks the existing id and duplicates the entry
    seen = []

    def known_fn(mats):
        seen.append(len(mats))
        return {"O9": {"id": "O9", "merchant": "丽笙", "title": "已有那条"}} if any("丽笙" in m["text"] for m in mats) else {}
    mats = mats634()
    agent = Script(first([offer()]))
    flow = XF.Flow(agent=agent, cat=CAT, known={}, today=TODAY, registry=REG, read_article=article(), links=mats[0]["raw"],
                   known_fn=known_fn, log=lambda m: None)
    flow.build().invoke({"mats": mats})
    assert seen and flow.known and "O9" in flow.known and "O9" in agent.prompts[0]


def test_judged_why_with_lone_surrogate_and_line_separator_is_storable():
    # Red if: lone surrogates / U+2028 from the model JSON get into rec.dropped.why and blow up UTF-8 encoding or split lines on readback
    mats = X.cloud_safe(X.chat_materials(chat("Scotiabank One4all 礼品卡每买 100 送 10 到 12/31")))
    o = offer(merchant="Scotiabank", title="Scotiabank One4all", regions=["CA"])
    page = {"url": "https://www.scotiabank.com/a", "title": "t", "text": "Scotiabank promo", "kind": "page", "fetched_at": "2026-12-21T00:00:00+00:00",
            "source": "official"}
    fill = {"judged": [{"n": 2, "same": False, "why": "不相干\ud83d\u2028换行", "i": []}], "fills": [], "verdicts": []}
    out = XF.run(mats, agent=Script(first([o]), fill), cat=CAT, known={}, today=TODAY, registry=REG, log=lambda m: None,
                 enrich=lambda lookups, q, offers, **kw: [page])
    why = out["dropped"][0]["why"]
    assert why.encode("utf-8") and "\u2028" not in why and "\ud83d" not in why
    assert out["pages"][0]["url"] == page["url"]


def test_article_already_read_is_not_numbered_again_as_new_evidence():
    # Red if: a pre-read article is fetched again by search / lookups and renumbered, and the model takes it as new evidence for a verdict
    mats = mats634()
    page = {"url": MP, "title": "丽笙", "text": "同一篇文章", "kind": "page", "fetched_at": "2026-12-21T00:00:00+00:00", "source": "mp-article"}
    o = offer(merchant="丽笙")
    out = XF.run(mats, agent=Script(first([o], queries=[{"source": "mp-article", "q": "丽笙 免入住 VIP"}])), cat=CAT, known={}, today=TODAY,
                 registry=REG, read_article=article(), links=mats[0]["raw"], log=lambda m: None,
                 enrich=lambda lookups, q, offers, **kw: [page])
    assert out["pages"] == [] and out["dropped"] == [] and out["fill_note"] == ""


def test_all_forwarded_articles_unread_is_a_failure_to_retry_not_no_offer():
    # Red if: only a share link, pre-read fails transiently, the model returns no offers for lack of text and it is recorded skipped (not an offer), never re-read
    mats = mats634()

    def broken(url):
        return {"url": url, "error": "page read failed: TimeoutError: timed out"}
    rec = run(mats, Script(first([])), read_article=broken)
    assert rec["ok"] is False and "没读到" in rec["why"] and "timed out" in rec["why"]
    ok = run(mats, Script(first([])), read_article=article())       # read, really no offer → only then skipped
    assert ok["ok"] is True and ok["offers"] == []


def test_model_json_strings_lose_lone_surrogates_everywhere():
    # Red if: lone surrogates in doubts / conflicts.point etc. are stored as is (UTF-8 error aborts the round), only judged.why was cleaned
    got = X.clean_json({"doubts": ["sb\ud83d?"], "conflicts": [{"point": "a\u2028b", "claims": [{"says": "x\ud800"}]}], "n": 3})
    assert got == {"doubts": ["sb?"], "conflicts": [{"point": "a b", "claims": [{"says": "x"}]}], "n": 3}
    json.dumps(got, ensure_ascii=False).encode("utf-8")
