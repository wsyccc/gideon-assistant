# -*- coding: utf-8 -*-
"""Deals knowledge base: extraction pipeline -- material numbering / code-side provenance check / enrichment / KB.put conversion / model chain / raw message store / inbox / thread collection / end-to-end ingest.
The DB is the throwaway PG from tests/pgtmp.py (connected as gideon_rw); model, fetch, search and DNS are all injected fakes -- no network, no real DB."""
from __future__ import annotations

import importlib.util
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon.agents.base import AgentResult, Attempt
from gideon.deals import catalog as C
from gideon.deals import extract as X
from gideon.deals import kb as K
from gideon.deals import raw as R
from gideon.dev import backlogdb as BD

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 25, 20, 0, tzinfo=timezone.utc)           # daytime 11-25 local
TODAY = date(2026, 11, 25)
spec = importlib.util.spec_from_file_location("deals_ingest", ROOT / "services" / "deals_kb" / "ingest.py")
IG = importlib.util.module_from_spec(spec)
spec.loader.exec_module(IG)
CAT = C.load()
HOST = "https://www.uscardforum.com"
OP = "主楼:Chase Sapphire Preferred 开卡奖励 100k 点,开卡 3 个月内消费 $4,000。申请链接 https://creditcards.chase.com/sapphire/preferred"
REPLIES = [(11, "ann", "<p>DP:昨天申请秒批,奖励在账单日后两周到账</p>"),
           (12, "bob", "<p>听说活动 12/31 截止,5/24 超了的别申</p>")]
OFFICIAL = "https://creditcards.chase.com/sapphire/preferred"


def trss(tid="42", op=OP, posts=REPLIES, title="Chase 蓝宝石 100k 开卡") -> bytes:
    """Real format of a card-forum thread RSS (same as deals_watch/test_digest.trss): channel description = opening post, items = latest replies."""
    items = ""
    for n, who, cooked in sorted(posts, key=lambda p: -p[0]):
        link = f"{HOST}/t/topic/{tid}/{n}"
        items += (f"<item><title>{title}</title><dc:creator><![CDATA[{who}]]></dc:creator>"
                  f"<description><![CDATA[\n{cooked}\n<p><a href=\"{link}\">阅读完整话题</a></p>\n]]></description>"
                  f"<link>{link}</link><pubDate>Tue, 24 Nov 2026 20:57:21 +0000</pubDate>"
                  f"<guid isPermaLink=\"false\">www.uscardforum.com-post-{tid}-{n}</guid></item>")
    return (f'<?xml version="1.0" encoding="UTF-8" ?><rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<channel><title>{title}</title><link>{HOST}/t/topic/{tid}</link>"
            f"<description>{op}</description>{items}</channel></rss>").encode()


def thread(tid="42", **kw) -> dict:
    return IG.W.read_topic(f"{HOST}/t/topic/{tid}", HOST + "/", lambda u: trss(tid, **kw))


def mats(tid="42", **kw) -> list[dict]:
    return X.cloud_safe(X.thread_materials(thread(tid, **kw), f"{HOST}/t/topic/{tid}"))


def good_offer(**kw) -> dict:
    o = {"node": "card-bonus/chase", "same_as": "", "merchant": "Chase", "title": "Chase Sapphire Preferred 开卡 100k 点",
         "content": "开卡 3 个月内消费 $4,000 拿 100k 点", "conditions": "5/24 超了的别申", "reward": "100k 点", "reward_cad": None,
         "start_day": "", "end_day": "2026-12-31", "regions": ["US"], "says_ended": False,
         "steps": {"apply": "官网申请", "link": OFFICIAL, "requirement": "开卡 3 个月内消费 $4,000", "time_limit": "",
                   "payout": "账单日后两周到账", "caveats": "5/24 超了的别申"},
         "src": {"merchant": [1], "title": [1], "content": [1], "conditions": [3], "reward": [1], "end_day": [3], "steps.apply": [1],
                 "steps.link": [1], "steps.requirement": [1], "steps.payout": [2], "steps.caveats": [3]}}
    o.update(kw)
    return o


def good(**kw) -> dict:
    d = {"offers": [good_offer()], "lookups": [OFFICIAL], "queries": [], "query": "Chase Sapphire Preferred 100k bonus terms"}
    d.update(kw)
    return d


PAGE = {"url": OFFICIAL, "title": "Sapphire Preferred", "kind": "page", "fetched_at": NOW.isoformat(),
        "text": "Earn 100,000 bonus points after you spend $4,000 on purchases in the first 3 months from account opening. Offer ends 12/31/2026."}
FILL = {"judged": [{"n": 4, "same": True, "why": "同一张卡的官方页"}],
        "fills": [{"i": 0, "field": "steps.time_limit", "value": "开户后前 3 个月内消费 $4,000", "src": [4]}]}


class Runner:
    """Fake runner: returns `outs` in order (dict = valid JSON; str = failure status for that tier) and records each tier/task called."""

    def __init__(self, *outs):
        self.outs, self.calls = list(outs), []

    def __call__(self, task, chain):
        self.calls.append((chain, task))
        out = self.outs.pop(0)
        if isinstance(out, str):
            return AgentResult(ok=False, attempts=[Attempt(chain[0], out, "x")])
        return AgentResult(ok=True, backend=chain[0], data=out, attempts=[Attempt(chain[0], "ok")])


def agent(*outs):
    r = Runner(*outs)
    return X.make_agent(run_agent_fn=r, log=lambda m: None), r


# ---------------------------------------------------------------- materials

def test_thread_materials_number_op_and_replies_with_permalinks():
    # Fails if: replies are not numbered / a post link is not a permalink (provenance would point at the whole thread) / numbering proceeds without the opening post
    m = mats()
    assert [x["n"] for x in m] == [1, 2, 3]
    assert m[0]["url"] == f"{HOST}/t/topic/42" and "Chase" in m[0]["text"]
    assert m[1]["url"] == f"{HOST}/t/topic/42/11" and "#11 楼 ann" in m[1]["label"]
    assert m[2]["url"] == f"{HOST}/t/topic/42/12"
    with pytest.raises(X.ExtractError):
        X.thread_materials({"op": "  ", "posts": []}, f"{HOST}/t/topic/1")


def test_thread_materials_keep_newest_replies_within_budget(monkeypatch):
    # Fails if: over budget it drops the newest replies (which often overturn the opening post) instead of the oldest
    monkeypatch.setattr(X, "MATERIAL_MAX", 400)
    th = {"op": "主楼" * 50, "link": f"{HOST}/t/topic/9", "posts": [{"n": i, "author": "a", "at": "", "text": f"第{i}楼" + "字" * 80}
                                                               for i in range(2, 8)]}
    m = X.thread_materials(th, th["link"])
    kept = [x["url"].rsplit("/", 1)[1] for x in m[1:]]
    assert kept and kept[-1] == "7" and "2" not in kept


def test_redact_members_consistent_codes_longest_first():
    # Fails if: one person gets inconsistent aliases / short names replaced first, splitting long names / alias table not reusable across messages
    t, tab = X.redact_members("张三丰说可以,张三说不行,张三丰又说了", ["张三", "张三丰"])
    assert "张三" not in t and t.count(tab["张三丰"]) == 2 and tab["张三"] != tab["张三丰"]
    t2, tab2 = X.redact_members("李四附和张三", ["李四", "张三"], tab)
    assert tab2["张三"] == tab["张三"] and "李四" not in t2


def test_page_text_strips_scripts_and_nav():
    # Fails if: script / style / nav text ends up in the material (page script text skews the model)
    title, text = X.page_text(b"<html><head><title>Offer &amp; Terms</title><style>.x{}</style></head><body><nav>Menu</nav>"
                              b"<script>var a='ends 1/1';</script><p>Offer ends 12/31/2026.</p><footer>c</footer></body></html>")
    assert title == "Offer & Terms" and "Offer ends 12/31/2026." in text and "Menu" not in text and "var a" not in text
    _, text = X.page_text("<table><tr><td>$100</td><td>30 days</td></tr></table>")      # cells stay separated: never "$10030 days"
    assert "$10030" not in text and G_money_vals(text) == [100.0]


def G_money_vals(t):
    from gideon.deals import gate as G
    return [x for _r, x, _u in G.money(t)]


def test_post_time_infers_year():
    # Fails if: a post time without a year is placed this year and lands in the future (new/old inverted)
    assert X.post_time("11-24 12:57", NOW).date() == date(2026, 11, 24)
    assert X.post_time("12-30 10:00", NOW).year == 2025
    assert X.post_time("坏的", NOW) is None


# ---------------------------------------------------------------- code-side check

def test_check_accepts_cited_fields():
    # Fails if: a valid extraction is rejected (amount/date inside the cited passage, link inside the material)
    assert X.check(good(), mats(), CAT, {}) is None


@pytest.mark.parametrize("change,why", [
    (lambda d: d["offers"][0].update(node="card-bonus/nope"), "不在目录"),
    (lambda d: d["offers"][0]["src"].pop("reward"), "src 里没给材料编号"),
    (lambda d: d["offers"][0]["src"].update(reward=[9]), "不存在的材料"),
    (lambda d: d["offers"][0]["src"].update(content=[2]), "金额「$4,000」"),            # amount is in [1], only [2] cited
    (lambda d: d["offers"][0].update(end_day="2026-12-30"), "日期 2026-12-30"),
    (lambda d: d["offers"][0]["src"].update(end_day=[1]), "日期 2026-12-31"),           # deadline is in [3], [1] cited
    (lambda d: d["offers"][0].update(same_as="O99"), "same_as"),
    (lambda d: d["offers"][0].update(regions=["CA", "UK"]), "regions 只认"),
    (lambda d: d.update(offers=[good_offer()] * 4), "最多 3"),
    (lambda d: d["offers"][0].update(reward_cad=150, src={**d["offers"][0]["src"], "reward_cad": [1]}), "美国的 offer reward_cad"),
    (lambda d: d["offers"][0].update(reward_cad=4000, regions=["CA"], src={**d["offers"][0]["src"], "reward_cad": [1]}),
     "要是 reward 原文里的那个加元金额"),                                                      # spend threshold $4,000 used as the reward
    (lambda d: d["offers"][0]["steps"].update(link="https://evil.example/apply"), "网址 https://evil.example/apply"),
    (lambda d: d["offers"][0]["steps"].update(link=OFFICIAL + " 推荐码 ABCD1234"), "码「ABCD1234」"),
    (lambda d: (d["offers"][0]["steps"].update(time_limit="2026-12-15 前"), d["offers"][0]["src"].update({"steps.time_limit": [3]})),
     "日期 2026-12-15"),
    (lambda d: (d["offers"][0].update(same_as="O7"), d.update(known_node="cashback/other")), "跟 node card-bonus/chase 不同"),
    (lambda d: d["offers"][0].update(end_day="2026-02-30"), "不是真日期"),
    (lambda d: d["offers"][0].update(title=""), "title 必填"),
    (lambda d: d["offers"][0]["steps"].update(extra="x"), "steps 只认"),
])
def test_check_rejects(change, why):
    # Fails if: any kind of fabrication / wrong provenance / bad format is not caught by the code check (drop a criterion and it fails)
    d = json.loads(json.dumps(good()))
    change(d)
    known = {"O7": {"node": d.pop("known_node"), "title": "别家的"}} if "known_node" in d else {}
    got = X.check(d, mats(), CAT, known)
    assert got and why in got, got


def test_check_money_compares_units():
    # Fails if: only the number is compared -- "100 points" written as "$100" still passes
    m = [{"n": 1, "url": "u", "label": "主楼", "text": "开户送 100 积分"}]
    o = good_offer(title="开户奖励", reward="100 积分", content="开户送 $100", conditions="", end_day="", steps={},
                   src={"merchant": [1], "title": [1], "content": [1], "reward": [1]})
    assert "金额「$100」" in X.check({"offers": [o], "lookups": [], "query": ""}, m, CAT, {})
    o["content"] = "开户送 100 积分"
    assert X.check({"offers": [o], "lookups": [], "query": ""}, m, CAT, {}) is None


def test_bad_lookups_filtered_not_rejected_and_regions_normalized():
    # Fails if: invented links / the thread's own link get fetched / one bad lookup rejects the whole result (wastes model runs) / regions "us, ca" is rejected
    m = mats()
    d = good(lookups=["https://evil.example/x", f"{HOST}/t/topic/42", OFFICIAL, OFFICIAL], query="x" * 300)
    d["offers"][0]["regions"] = "us, ca"
    assert X.check(d, m, CAT, {}) is None
    assert X.good_lookups(d["lookups"], m) == [OFFICIAL]
    assert X.normalize(d["offers"][0])["regions"] == ["CA", "US"]
    asked = []
    ag, _ = agent(d)
    X.extract(m, agent=ag, cat=CAT, known={}, today=TODAY, enrich=lambda lk, q, offers: asked.append((lk, q)) or [])
    assert asked == [([OFFICIAL], "x" * 300)]           # passed to enrich as-is (redaction + truncation both happen in enrich; never truncate before redacting)


def test_date_check_reads_us_numeric_dates():
    # Fails if: "offer ends 01/27/27" / "12/31/2026" not recognized (deadline rejected, offer loses its deadline) / a different year still passes
    assert X.date_problem(date(2027, 1, 27), "offer ends 01/27/27") is None
    assert X.date_problem(date(2026, 12, 31), "valid through 12/31/2026.") is None
    assert X.date_problem(date(2026, 1, 27), "offer ends 01/27/27")
    assert X.date_problem(date(2027, 1, 27), "see https://x.example/01/27/27/a") is not None     # digits inside a URL do not count
    assert X.date_problem(date(2026, 12, 31), "Offer ends December 31st, 2026.") is None
    assert X.date_problem(date(2027, 12, 31), "Offer ends December 31, 2026.")                # year is explicit; must not match via a year-less month/day


def test_check_same_as_must_be_in_known_table():
    # Fails if: a model-supplied id from the DB that it was never shown still gets merged
    d = good()
    d["offers"][0]["same_as"] = "o7"
    assert X.check(d, mats(), CAT, {"O7": {"node": "card-bonus/chase", "title": "旧"}}) is None
    assert "same_as" in X.check(d, mats(), CAT, {"O8": {}})


def test_check_fills_only_missing_fields_and_new_materials():
    # Fails if: enrichment can change existing fields / cite old thread material / an amount not on the cited page passes
    offers = [X.normalize(good_offer())]
    gaps = {0: X.missing(offers[0])}
    assert gaps[0] == ["steps.time_limit"]
    new = X.page_materials([PAGE], 4)
    assert X.check_fills(FILL, offers, gaps, new) is None
    J4 = [{"n": 4, "same": True, "why": "同一张卡"}]
    bad = {"judged": J4, "fills": [{"i": 0, "field": "reward", "value": "100k 点", "src": [4]}]}
    assert "不是 i=0 缺的字段" in X.check_fills(bad, offers, gaps, new)
    bad = {"judged": J4, "fills": [{"i": 0, "field": "steps.time_limit", "value": "3 个月", "src": [1]}]}
    assert "判为同一件事" in X.check_fills(bad, offers, gaps, new)
    bad = {"judged": J4, "fills": [{"i": 0, "field": "steps.time_limit", "value": "3 个月内消费 $5,000", "src": [4]}]}
    assert "金额「$5,000」" in X.check_fills(bad, offers, gaps, new)


def test_check_fills_requires_same_event_judgement_for_every_new_material():
    # Red if: passes without judging piece by piece "is it the same thing" (a search for "SB" hitting a wikihow abbreviation page, "Rove" hitting a furniture store, still cited to fill fields) / cites a piece judged same=false /
    # one piece not judged / one piece judged twice
    offers = [X.normalize(good_offer())]
    gaps = {0: X.missing(offers[0])}
    new = X.page_materials([PAGE, {**PAGE, "url": "https://wikihow.example/sb", "title": "SB 缩写词典"}], 4)
    fill = {"i": 0, "field": "steps.time_limit", "value": "开户后前 3 个月内消费 $4,000", "src": [4]}
    ok = {"judged": [{"n": 4, "same": True, "why": "同一张卡"}, {"n": 5, "same": False, "why": "缩写词典"}], "fills": [fill]}
    assert X.check_fills(ok, offers, gaps, new) is None
    assert "judged 要是列表" in X.check_fills({"fills": [fill]}, offers, gaps, new)
    assert "judged 少了〔5〕" in X.check_fills({"judged": ok["judged"][:1], "fills": [fill]}, offers, gaps, new)
    dup = {"judged": [ok["judged"][0], ok["judged"][0], ok["judged"][1]], "fills": [fill]}
    assert "没判过的新材料编号" in X.check_fills(dup, offers, gaps, new)
    cites_bad = {"judged": ok["judged"], "fills": [{**fill, "src": [5]}]}
    assert "判为同一件事" in X.check_fills(cites_bad, offers, gaps, new)


def _conflict(**kw):
    return {"offer": 0, "field": "reward", "point": "两人说的奖励不一样",
            "claims": [{"n": 1, "says": "100k 点"}, {"n": 3, "says": "12/31 截止"}], **kw}


def test_conflicts_check_requires_verbatim_claims_and_distinct_values():
    # Red if: an invented "quote" not in the material makes a conflict / two identical claims count as a conflict / field not checkable / offer index out of range / point missing
    m, offers = mats(), [good_offer()]
    by_n = {x["n"]: x for x in m}
    assert X.conflicts_problem([_conflict()], offers, by_n) is None
    assert "里没有" in X.conflicts_problem([_conflict(claims=[{"n": 1, "says": "100k 点"}, {"n": 2, "says": "999 万点"}])], offers, by_n)
    assert "两个说法一样" in X.conflicts_problem([_conflict(claims=[{"n": 1, "says": "100k 点"}, {"n": 1, "says": "100k  点"}])], offers, by_n)
    assert "field 只能是" in X.conflicts_problem([_conflict(field="node")], offers, by_n)
    assert "offer 要是" in X.conflicts_problem([_conflict(offer=3)], offers, by_n)
    assert "point" in X.conflicts_problem([_conflict(point="")], offers, by_n)
    assert "至少要两个说法" in X.conflicts_problem([_conflict(claims=[{"n": 1, "says": "100k 点"}])], offers, by_n)
    d = good(conflicts=[_conflict()])
    assert X.check(d, m, CAT, {}) is None
    d = good(conflicts=[_conflict(point="")])
    assert "point" in X.check(d, m, CAT, {})


def test_unresolved_conflict_clears_field_and_writes_caveat_resolved_one_takes_verdict():
    # Red if: an unresolved conflict still stores one side's claim as true / caveats lack the point and each side's words / a verdict does not overwrite field and source /
    # a verdict cites a same=false piece / doubtful words not in caveats
    offers = [X.normalize(good_offer())]
    cs = X.clean_conflicts([_conflict()])
    out, recs = X.settle_conflicts(offers, cs, set(), ["sb:Scotiabank 还是 Swagbucks"])
    assert out[0]["reward"] == "" and out[0]["reward_cad"] is None and "reward" not in out[0]["src"]
    cav = out[0]["steps"]["caveats"]
    assert "待核实" in cav and "两人说的奖励不一样" in cav and "100k 点" in cav and "12/31 截止" in cav and "存疑" in cav and "Scotiabank" in cav
    assert recs[0]["resolved"] is False and offers[0]["reward"] == good_offer()["reward"]          # input not modified
    new = X.page_materials([PAGE], 4)
    verdict = {"judged": [{"n": 4, "same": True, "why": "官方页"}], "fills": [],
               "verdicts": [{"c": 0, "value": "消费 $4,000", "src": [4]}]}
    assert X.check_fills(verdict, offers, {}, new, conflicts=cs) is None
    out2, done = X.apply_verdicts(offers, cs, verdict["verdicts"])
    assert done == {0} and out2[0]["reward"] == "消费 $4,000" and out2[0]["src"]["reward"] == [4]
    out3, recs3 = X.settle_conflicts(out2, cs, done, [])
    assert out3[0]["reward"] == "消费 $4,000" and recs3[0]["resolved"] is True and "待核实" not in out3[0]["steps"].get("caveats", "")
    bad = {**verdict, "judged": [{"n": 4, "same": False, "why": "不相干"}]}
    assert "判为同一件事" in X.check_fills(bad, offers, {}, new, conflicts=cs)
    assert "c 要是矛盾表里的编号" in X.check_fills({**verdict, "verdicts": [{"c": 5, "value": "x", "src": [4]}]}, offers, {}, new, conflicts=cs)
    assert "金额「$5,000」" in X.check_fills({**verdict, "verdicts": [{"c": 0, "value": "$5,000", "src": [4]}]}, offers, {}, new, conflicts=cs)


# ---------------------------------------------------------------- to KB.put

def test_to_put_field_sources_and_not_found():
    # Fails if: field provenance is not the cited post's link / missing steps not marked "not found" / same_as not turned into offer_id
    o = X.normalize(good_offer(same_as="O7", conditions="", src={**good_offer()["src"]}))
    o["src"].pop("conditions", None)
    urls = {m["n"]: m["url"] for m in mats()}
    offer, source, oid = X.to_put(o, urls, {"url": f"{HOST}/t/topic/42", "title": "t", "posted_at": None, "fetched_at": NOW})
    assert oid == 7
    assert offer["field_src"]["steps.payout"] == f"{HOST}/t/topic/42/11"
    assert offer["field_src"]["end_day"] == f"{HOST}/t/topic/42/12"
    assert offer["steps"]["time_limit"] == K.NOT_FOUND and offer["field_src"]["steps.time_limit"] == K.NOT_FOUND
    assert offer["field_src"]["conditions"] == K.NOT_FOUND
    assert source["url"] == f"{HOST}/t/topic/42" and source["excerpt"] == o["content"]
    # source title uses the offer's own (a thread title like "X card expired" must not make KB.clean_source end other offers in the same thread)
    _, src2, _ = X.to_put(X.normalize(good_offer()), urls, {"url": "u", "title": "Old card offer expired", "posted_at": None,
                                                            "fetched_at": NOW})
    assert src2["title"] == "Chase Sapphire Preferred 开卡 100k 点" and not K.clean_source(src2)["says_ended"]


# ---------------------------------------------------------------- model chain

def test_agent_codex_then_claude_default_tier_no_qwen_tools_none():
    # Fails if: Qwen tried first (chain is Codex -> agy -> Claude) / codex.default tier not used / tools enabled / no fallback to the next tier when Codex fails
    ag, r = agent("unavailable", "unavailable", good())
    data, note = ag(X.prompt(mats(), CAT, {}, TODAY), lambda d: X.check(d, mats(), CAT, {}), X.KEYS)
    assert data == good() and note.startswith("claude")
    assert [c[0] for c in r.calls] == [("codex",), ("agy",), ("claude",)]
    assert all(t.tier == "default" and t.tools == "none" and t.priority == "background" for _c, t in r.calls)


def test_agent_retries_same_tier_with_reason_then_next_tier():
    # Fails if: check rejection reason not fed back to the model / same tier retries forever / both tiers failing counts as success
    bad = good()
    bad["offers"][0]["src"]["content"] = [2]
    ag, r = agent(bad, good())
    data, note = ag(X.prompt(mats(), CAT, {}, TODAY), lambda d: X.check(d, mats(), CAT, {}), X.KEYS)
    assert data == good() and "第 2 次" in note and "之前:codex:不合格" in note
    assert "被代码核对打回" in r.calls[1][1].prompt and "$4,000" in r.calls[1][1].prompt
    ag, r = agent(*[bad] * (3 * X.TIER_TRIES))
    data, note = ag(X.prompt(mats(), CAT, {}, TODAY), lambda d: X.check(d, mats(), CAT, {}), X.KEYS)
    assert data is None and len(r.calls) == 3 * X.TIER_TRIES and "不合格" in note


def test_agent_skips_claude_when_prompt_too_big(monkeypatch):
    # Fails if: claude still invoked past the single-argument size limit (E2BIG; fallback cannot start and burns quota)
    monkeypatch.setattr(X, "PROMPT_MAX_BYTES", 100)
    ag, r = agent("timeout", "timeout")              # codex / agy both time out (agy's own single-argument limit is judged in agy.py)
    data, note = ag("x" * 200, lambda d: None, X.KEYS)
    assert data is None and len(r.calls) == 2 and "超过命令行单参数" in note


def test_agent_scrubs_prompt_for_cloud():
    # Fails if: token-shaped strings in the prompt are sent to the cloud as-is
    ag, r = agent(good())
    tok = "abcdefghijklmnopqrstuvwxyz" + "0123456789"          # built at runtime (a token shape in source would trip test_no_secrets)
    ag("看这个 Bearer " + tok + " " + X.RETRY_AT, lambda d: None, X.KEYS)
    assert "abcdefghijklmnopqrstuvwxyz0123456789" not in r.calls[0][1].prompt


def test_extract_fills_gaps_from_pages():
    # Fails if: missing fields not enriched / enriched field provenance not the new material / web search wasted when nothing is missing
    ag, r = agent(good(), FILL)
    asked = []

    def enrich(lookups, query, offers):
        asked.append((lookups, query))
        return [PAGE]
    rec = X.extract(mats(), agent=ag, cat=CAT, known={}, today=TODAY, enrich=enrich)
    assert rec["ok"] and asked == [([OFFICIAL], "Chase Sapphire Preferred 100k bonus terms")]
    o = rec["offers"][0]
    assert o["steps"]["time_limit"] == "开户后前 3 个月内消费 $4,000" and o["src"]["steps.time_limit"] == [4]
    assert {"n": 4, "url": OFFICIAL} == {k: rec["materials"][-1][k] for k in ("n", "url")}
    full = good()
    full["offers"][0]["steps"]["time_limit"] = "3 个月内"
    full["offers"][0]["src"]["steps.time_limit"] = [1]
    ag, r = agent(full)
    asked.clear()
    rec = X.extract(mats(), agent=ag, cat=CAT, known={}, today=TODAY, enrich=enrich)
    assert rec["ok"] and not asked and len(r.calls) == 1


def test_extract_skips_enrich_for_ended_offers():
    # Fails if: an offer the source says has ended still spends web quota on enrichment
    d = good()
    d["offers"][0]["says_ended"] = True
    ag, r = agent(d)
    asked = []
    rec = X.extract(mats(), agent=ag, cat=CAT, known={}, today=TODAY, enrich=lambda *a: asked.append(a) or [PAGE])
    assert rec["ok"] and not asked and len(r.calls) == 1


def test_extract_enrich_failure_still_ok_and_agent_failure_not_ok():
    # Fails if: an enrichment error drops the whole offer / both model tiers failing counts as extracted
    ag, _ = agent(good())

    def boom(*a):
        raise OSError("down")
    rec = X.extract(mats(), agent=ag, cat=CAT, known={}, today=TODAY, enrich=boom, log=lambda m: None)
    assert rec["ok"] and rec["offers"][0]["steps"].get("time_limit") is None and rec["pages"] == []
    ag, _ = agent("unavailable", "unavailable", "unavailable")      # all three tiers (codex -> agy -> claude) fail
    rec = X.extract(mats(), agent=ag, cat=CAT, known={}, today=TODAY)
    assert not rec["ok"] and rec["why"]


# ---------------------------------------------------------------- enrichment only reaches public https

@pytest.mark.parametrize("url,ok", [
    ("https://creditcards.chase.com/x", True), ("http://chase.com/x", False), ("https://10.0.0.5/x", False),
    ("https://localhost/x", False), ("https://nas.local/x", False), ("https://u:p@chase.com/x", False),
    ("https://chase.com:8443/x", False), ("https://[::1]/x", False)])
def test_safe_link(url, ok):
    # Fails if: following thread links can reach http / private IP / localhost / non-default port
    assert IG.safe_link(url, resolver=lambda h: True) is ok


def test_safe_link_rejects_host_resolving_private():
    # Fails if: a public-looking domain resolving to a private address passes
    assert IG.safe_link("https://evil.example/x", resolver=lambda h: False) is False


def test_enrich_reads_lookups_scrubs_query_and_reads_official_result():
    # Fails if: emails / long digit runs in the query leave the host / unsafe links fetched / official sites in search results not read / snippets unbounded
    fetched, queries = [], []

    def fetch_page(u):
        fetched.append(u)
        return b"<p>Offer ends 12/31/2026. Spend $4,000.</p>"

    def search(q):
        queries.append(q)
        return {"results": [{"url": "https://www.chase.com/terms", "title": "Terms", "content": "c"},
                            {"url": "https://blog.example/a", "title": "A", "content": "Chase earn 100k"},
                            {"url": "http://x.example/b", "title": "B", "content": "z"}]}
    en = IG.make_enrich(fetch_page=fetch_page, search=search, log=lambda m: None, resolver=lambda h: True, now=lambda: NOW)
    pages = en([OFFICIAL, "http://bad.example/x"], "Chase SPG bonus alex@example.com 123456789", [{"merchant": "Chase"}])
    assert fetched == [OFFICIAL, "https://www.chase.com/terms"]
    assert queries and "@" not in queries[0] and "123456789" not in queries[0]
    assert [p["kind"] for p in pages] == ["page", "page", "search"] and pages[2]["url"] == "https://blog.example/a"


def test_enrich_page_budget_counts_failed_reads():
    # Fails if: failed page reads do not count toward the quota (timeouts/empty pages could issue far more than MAX_PAGES reads per round)
    fetched = []

    def fetch_page(u):
        fetched.append(u)
        raise OSError("timeout")
    lk = [f"https://a{i}.example/t" for i in range(IG.MAX_PAGES)]
    en = IG.make_enrich(fetch_page=fetch_page, search=lambda q: {"results": [{"url": "https://www.chase.com/terms", "title": "Chase",
                                                                              "content": "Chase terms"}]},
                        log=lambda m: None, resolver=lambda h: True, now=lambda: NOW)
    pages = en(lk, "Chase bonus", [{"merchant": "Chase"}])
    assert fetched == lk and [p["kind"] for p in pages] == ["search"]


def test_enrich_drops_search_results_not_about_the_merchant():
    # Fails if: irrelevant search hits (e.g. "American Express Delta" returning aa.com / American Eagle) are used as material
    def search(q):
        return {"results": [{"url": "https://www.aa.com/", "title": "American Airlines", "content": "low fares"},
                            {"url": "https://www.ae.com/", "title": "American Eagle", "content": "jeans"},
                            {"url": "https://dc.example/a", "title": "Amex Delta offers", "content": "up to 90k"},
                            {"url": "https://dc.example/b", "title": "Card news", "content": "运通 新卡"}]}
    en = IG.make_enrich(fetch_page=lambda u: b"", search=search, log=lambda m: None, resolver=lambda h: True, now=lambda: NOW,
                        aliases=lambda node: CAT.node(node).aliases if CAT.node(node) else ())
    pages = en([], "Amex Delta Reserve 150k", [{"merchant": "American Express", "node": "card-bonus/amex"}])
    assert [p["url"] for p in pages] == ["https://dc.example/a", "https://dc.example/b"]


def test_enrich_caps_query_words_and_matches_merchant_without_region_tail():
    # Fails if: the model's 15-word query is searched as-is (search drifts) / "Michael Kors Canada" matched as a whole string, dropping results that mention "Michael Kors"
    queries = []

    def search(q):
        queries.append(q)
        return {"results": [{"url": "https://mk.example/a", "title": "Michael Kors Black Friday", "content": "25% off"},
                            {"url": "https://x.example/b", "title": "Canada deals", "content": "sale"}]}
    en = IG.make_enrich(fetch_page=lambda u: b"", search=search, log=lambda m: None, resolver=lambda h: True, now=lambda: NOW)
    pages = en([], " ".join(f"w{i}" for i in range(15)), [{"merchant": "Michael Kors Canada"}])
    assert queries == [" ".join(f"w{i}" for i in range(IG.MAX_QUERY_WORDS))]
    assert [p["url"] for p in pages] == ["https://mk.example/a"]
    assert IG.merchant_terms("American Express") == {"american express"}


def test_safe_redirect_allows_public_cross_host_rejects_unsafe():
    # Fails if: every cross-host redirect from an official page is refused (delta.com -> americanexpress.com unreadable) / redirects to http or private hosts are followed
    import urllib.request
    h = IG.SafeRedirect(resolver=lambda host: host != "intranet.example")
    req = urllib.request.Request("https://www.delta.com/reserve150")
    got = h.redirect_request(req, None, 302, "Found", {}, "https://apply.americanexpress.com/x")
    assert got.full_url == "https://apply.americanexpress.com/x"
    for bad in ("http://apply.americanexpress.com/x", "https://intranet.example/x", "https://10.0.1.5/x"):
        with pytest.raises(IG.W.FeedError):
            h.redirect_request(req, None, 302, "Found", {}, bad)


def test_redirect_body_not_read_and_peer_must_be_public():
    # Fails if: redirect response bodies are read in full (memory exhaustion) / a private peer address (DNS rebinding) is still read
    import urllib.request

    class Fp:
        def read(self, *a):
            raise AssertionError("跳转正文不该读")

        def close(self):
            self.closed = True

    class Parent:
        def open(self, req, timeout=None):
            return ("opened", req.full_url)
    h = IG.SafeRedirect(resolver=lambda host: True)
    h.parent = Parent()
    req = urllib.request.Request("https://www.delta.com/reserve150")
    req.timeout = 20                                     # set by opener.open
    fp = Fp()
    for code in (301, 302, 307):
        got = getattr(h, f"http_error_{code}")(req, fp, code, "Found", {"location": "https://apply.americanexpress.com/x"})
        assert got == ("opened", "https://apply.americanexpress.com/x") and fp.closed

    class Sock:
        def __init__(self, ip):
            self.ip = ip

        def getpeername(self):
            return (self.ip, 443)
    assert IG.peer_ok(Sock("142.250.1.1")) and not IG.peer_ok(Sock("10.0.0.5")) and not IG.peer_ok(Sock("127.0.0.1"))
    assert not IG.peer_ok(Sock("fe80::1%eth0")) and not IG.peer_ok(object())


def test_public_https_connection_rejects_private_peer_before_tls(monkeypatch):
    # Fails if: the connection layer does not check the peer / checks only after TLS handshake (public at safe_link time, DNS switched to private at connect)
    import socket

    class Sock:
        def __init__(self, ip):
            self.ip, self.closed = ip, False

        def getpeername(self):
            return (self.ip, 443)

        def close(self):
            self.closed = True
    for ip, ok in (("10.0.0.5", False), ("142.250.1.1", True)):
        made = []
        monkeypatch.setattr(socket, "create_connection", lambda *a, ip=ip, **k: made.append(Sock(ip)) or made[-1])
        conn = IG._PublicHTTPSConnection("www.chase.com")
        if ok:
            assert conn._create_connection(("www.chase.com", 443)) is made[0] and not made[0].closed
        else:
            with pytest.raises(IG.W.FeedError):
                conn._create_connection(("www.chase.com", 443))
            assert made[0].closed


class _Resp:
    def __init__(self, data, final=OFFICIAL, chunk=4):
        self.data, self.final, self.chunk, self.pos = data, final, chunk, 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def geturl(self):
        return self.final

    def read(self, n):
        b = self.data[self.pos:self.pos + min(n, self.chunk)]
        self.pos += len(b)
        return b


class _Op:
    def __init__(self, resp=None, exc=None):
        self.resp, self.exc = resp, exc

    def open(self, req, timeout):
        if self.exc:
            raise self.exc
        return self.resp


def test_fetch_page_real_caps_size_time_and_returns_final_url():
    # Fails if: huge pages read whole / slow-drip pages read forever (holding the ingest lock) / network errors abort the whole enrichment / post-redirect URL not returned (provenance records the wrong site)
    got = IG.fetch_page_real("https://www.delta.com/reserve150", "ua",
                             opener=_Op(_Resp(b"<p>ok</p>", final="https://apply.americanexpress.com/x")))
    assert got == (b"<p>ok</p>", "https://apply.americanexpress.com/x")
    with pytest.raises(IG.W.FeedError):
        IG.fetch_page_real(OFFICIAL, "ua", opener=_Op(_Resp(b"x" * (IG.W.MAX_BYTES + 5), chunk=1 << 20)))
    t = iter(range(0, 10_000, 10))
    with pytest.raises(IG.W.FeedError, match="exceeded"):
        IG.fetch_page_real(OFFICIAL, "ua", opener=_Op(_Resp(b"x" * 1000, chunk=1)), clock=lambda: next(t))
    with pytest.raises(IG.W.FeedError):
        IG.fetch_page_real(OFFICIAL, "ua", opener=_Op(exc=OSError("reset")))
    en = IG.make_enrich(fetch_page=lambda u: (b"<p>Offer ends 12/31/2026</p>", "https://apply.americanexpress.com/x"),
                        search=lambda q: {}, log=lambda m: None, resolver=lambda h: True, now=lambda: NOW)
    assert [p["url"] for p in en(["https://www.delta.com/reserve150"], "", [])] == ["https://apply.americanexpress.com/x"]


# ---------------------------------------------------------------- inbox

def test_inbox_put_take_return_survives_crash(tmp_path):
    # Fails if: items lost when the process exits after taking them / one bad line blocks the inbox / returned items lost
    box = tmp_path / "kb-inbox.jsonl"
    assert R.inbox_put(box, "uscardforum-wanka", [{"id": "a", "title": "A", "link": f"{HOST}/t/topic/1"},
                                                 {"id": "", "title": "坏", "link": "x"}], feed=HOST + "/", now=1.0) == 1
    with box.open("a") as f:
        f.write("{坏的一行\n")
    got = R.inbox_take(box)
    assert [e["id"] for e in got] == ["a"] and not box.exists()
    R.inbox_put(box, "uscardforum-wanka", [{"id": "b", "title": "B", "link": f"{HOST}/t/topic/2"}], feed=HOST + "/", now=2.0)
    got = R.inbox_take(box)                              # previous run did not return (exited midway): items in .taking are merged back
    assert sorted(e["id"] for e in got) == ["a", "b"]
    R.inbox_return(box, [got[0]])
    assert [e["id"] for e in R.inbox_take(box)] == [got[0]["id"]]


def test_inbox_half_line_does_not_swallow_next_entry_and_u2028_safe(tmp_path):
    # Fails if: new entries appended directly after a half-written line (lost along with it) / U+2028 in a title breaks a line
    box = tmp_path / "kb-inbox.jsonl"
    box.write_text('{"source": "s", "id": "half', encoding="utf-8")
    R.inbox_put(box, "uscardforum-wanka", [{"id": "c", "title": "A\u2028B", "link": f"{HOST}/t/topic/3"}], feed=HOST + "/", now=1.0)
    got = R.inbox_take(box)
    assert [(e["id"], e["title"]) for e in got] == [("c", "A\u2028B")]
    # a raw (unescaped) U+2028 written by another writer still reads (splitlines would split there)
    R.inbox_return(box, [])
    box.write_text(json.dumps({"source": "s", "id": "d", "title": "X\u2028Y", "link": "https://x/1"}, ensure_ascii=False) + "\n",
                   encoding="utf-8")
    assert [e["id"] for e in R.inbox_take(box)] == ["d"]


# ---------------------------------------------------------------- store (throwaway PG)

@pytest.fixture
def dbs(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    pg = c.pg("gideon_rw", name)
    return K.KB(pg), R.RawStore(pg)


def add_thread(store, tid="42", **kw):
    th = thread(tid, **kw)
    row, _ = store.add(source_id="uscardforum-wanka", kind="forum", item_key=tid, url=f"{HOST}/t/topic/{tid}", title=th["title"],
                       body="x", meta={"thread": th}, posted_at=NOW - timedelta(days=1), fetched_at=NOW)
    return row


def test_raw_store_dedupes_and_versioned_update(dbs):
    # Fails if: same thread collected twice / status change not read back / a stale version can overwrite a fresh write / NUL bytes block a row
    _, store = dbs
    r1, new1 = store.add(source_id="s", kind="forum", item_key="1", url="https://x/1", body="a\x00b", fetched_at=NOW)
    r2, new2 = store.add(source_id="s", kind="forum", item_key="1", url="https://x/1", body="changed", fetched_at=NOW)
    assert new1 and not new2 and r2["id"] == r1["id"] and r2["body"] == "ab" and r1["status"] == "new"
    got = store.update(r1, status="failed", tries=1, note="n\x00")
    assert got["status"] == "failed" and got["version"] == 2 and got["note"] == "n"
    with pytest.raises(R.RawConflict):
        store.update(r1, status="done")
    assert [r["id"] for r in store.todo(5, max_tries=3)] == [r1["id"]]
    assert store.todo(5, max_tries=1) == []
    # long keys: two with a shared prefix are distinct; U+2028 round-trips
    a, na = store.add(source_id="s", kind="feed", item_key="k" * 400 + "A", url="https://x/a", title="t\u2028x", fetched_at=NOW)
    b, nb = store.add(source_id="s", kind="feed", item_key="k" * 400 + "B", url="https://x/b", fetched_at=NOW)
    assert na and nb and a["id"] != b["id"] and len(a["item_key"]) <= R.KEY_MAX and a["title"] == "t x"
    assert store.by_key("s", "k" * 400 + "A")["id"] == a["id"]


def test_process_end_to_end_puts_offer_with_steps_sources_and_not_found(dbs):
    # Fails if: not stored via KB.put / field provenance lost / missing steps not "not found" / enrichment sources not archived to NAS / row status not done
    kb, store = dbs
    row = add_thread(store)
    ag, r = agent(good(), FILL)
    got = IG.process(row, kb=kb, store=store, agent=ag, enrich=lambda *a: [PAGE], now=NOW, max_tries=3, log=lambda m: None)
    assert got["status"] == "done" and len(got["offer_refs"]) == 1
    o = kb.offer(int(got["offer_refs"][0][1:]))
    assert o["node"] == "card-bonus/chase" and o["end_day"] == "2026-12-31" and o["status"] == "active"
    assert o["steps"]["time_limit"] == "开户后前 3 个月内消费 $4,000" and o["field_src"]["steps.time_limit"] == OFFICIAL
    assert o["field_src"]["steps.payout"] == f"{HOST}/t/topic/42/11"
    assert [s["url"] for s in kb.sources([o["id"]])] == [f"{HOST}/t/topic/42"]
    assert got["enrich"][0]["url"] == OFFICIAL and got["result"]["offers"][0]["src"]["end_day"] == [3]
    assert "Chase" in r.calls[0][1].prompt and "card-bonus/chase" in r.calls[0][1].prompt
    # fields enrichment could not fill are "not found"
    row2 = add_thread(store, "43")
    ag, _ = agent(good(offers=[good_offer(title="Chase 另一张卡 100k", src={**good_offer()["src"]})]))
    got2 = IG.process(row2, kb=kb, store=store, agent=ag, enrich=lambda *a: [], now=NOW, max_tries=3, log=lambda m: None)
    o2 = kb.offer(int(got2["offer_refs"][0][1:]))
    assert o2["steps"]["time_limit"] == K.NOT_FOUND and o2["field_src"]["steps.time_limit"] == K.NOT_FOUND


def test_second_source_same_as_merges_into_existing_offer(dbs):
    # Fails if: a second source for the same offer creates a new entry (multi-source dedup broken) / existing entries not shown to the model
    kb, store = dbs
    ag, _ = agent(good(), FILL)
    first = IG.process(add_thread(store), kb=kb, store=store, agent=ag, enrich=lambda *a: [PAGE], now=NOW, max_tries=3,
                       log=lambda m: None)
    ref = first["offer_refs"][0]
    d = good()
    d["offers"][0].update(same_as=ref, title="CSP 100k 又一帖")
    ag, r = agent(d)
    second = IG.process(add_thread(store, "44"), kb=kb, store=store, agent=ag, enrich=lambda *a: [], now=NOW + timedelta(hours=1),
                        max_tries=3, log=lambda m: None)
    assert second["offer_refs"] == [ref] and len(kb.offers()) == 1
    assert f"{ref} · card-bonus/chase" in r.calls[0][1].prompt
    assert sorted(s["url"] for s in kb.sources([int(ref[1:])])) == [f"{HOST}/t/topic/42", f"{HOST}/t/topic/44"]


def test_process_failure_counts_tries_then_gives_up_and_skips_non_offers(dbs):
    # Fails if: done recorded without a successful extraction / unbounded retries / non-offer threads re-extracted forever
    kb, store = dbs
    row = add_thread(store)
    ag, _ = agent("unavailable", "unavailable", "unavailable")
    got = IG.process(row, kb=kb, store=store, agent=ag, enrich=None, now=NOW, max_tries=2, log=lambda m: None)
    assert got["status"] == "failed" and got["tries"] == 1 and not kb.offers()
    ag, _ = agent("unavailable", "unavailable", "unavailable")
    got = IG.process(got, kb=kb, store=store, agent=ag, enrich=None, now=NOW, max_tries=2, log=lambda m: None)
    assert got["status"] == "gave_up" and store.todo(5, 2) == []
    ag, _ = agent(good(offers=[], lookups=[], query=""))
    got = IG.process(add_thread(store, "45"), kb=kb, store=store, agent=ag, enrich=None, now=NOW, max_tries=2, log=lambda m: None)
    assert got["status"] == "skipped"


def test_extracted_row_reputs_without_calling_model_and_unknown_not_retried(dbs, monkeypatch):
    # Fails if: after a DB error mid-ingest the next round calls the model again (rephrasing creates a duplicate) / outcome-unknown rows get re-run
    kb, store = dbs
    row = add_thread(store)
    ag, _ = agent(good(), FILL)
    real_put = kb.put
    monkeypatch.setattr(kb, "put", lambda *a, **k: (_ for _ in ()).throw(BD.Unreachable("down")))
    with pytest.raises(BD.Unreachable):
        IG.process(row, kb=kb, store=store, agent=ag, enrich=lambda *a: [PAGE], now=NOW, max_tries=3, log=lambda m: None)
    row = store.get(row["id"])
    assert row["status"] == "extracted" and not kb.offers()
    monkeypatch.setattr(kb, "put", real_put)
    ag2, r2 = agent()
    got = IG.process(row, kb=kb, store=store, agent=ag2, enrich=None, now=NOW, max_tries=3, log=lambda m: None)
    assert got["status"] == "done" and not r2.calls and len(kb.offers()) == 1
    row3 = add_thread(store, "46")
    ag, _ = agent(good(offers=[good_offer(title="另一条")]))
    monkeypatch.setattr(kb, "put", lambda *a, **k: (_ for _ in ()).throw(K.UnknownWrite("?")))
    got = IG.process(row3, kb=kb, store=store, agent=ag, enrich=None, now=NOW, max_tries=3, log=lambda m: None)
    assert got["status"] == "unknown" and all(r["id"] != row3["id"] for r in store.todo(10, 3))


def test_row_marked_unknown_before_puts_so_crash_mid_put_is_not_replayed(dbs, monkeypatch):
    # Fails if: process killed mid-ingest (or the outcome record also failed), row stays extracted and the next round redoes an outcome-unknown write
    kb, store = dbs
    row = add_thread(store)
    ag, _ = agent(good(), FILL)
    seen = []

    def killed(*a, **k):
        seen.append(store.get(row["id"])["status"])
        raise KeyboardInterrupt                         # simulate the process being killed inside KB.put
    monkeypatch.setattr(kb, "put", killed)
    with pytest.raises(KeyboardInterrupt):
        IG.process(row, kb=kb, store=store, agent=ag, enrich=lambda *a: [PAGE], now=NOW, max_tries=3, log=lambda m: None)
    assert seen == ["unknown"] and store.get(row["id"])["status"] == "unknown" and store.todo(10, 3) == []


def test_offers_without_same_as_get_distinct_stable_keys(dbs):
    # Fails if: two same-named promotions in two threads (model says distinct) are merged by node + merchant + title and overwrite each other
    kb, store = dbs
    for tid in ("42", "47"):
        ag, _ = agent(good(), FILL)
        IG.process(add_thread(store, tid), kb=kb, store=store, agent=ag, enrich=lambda *a: [PAGE], now=NOW, max_tries=3,
                   log=lambda m: None)
    assert len(kb.offers()) == 2 and len({o["key"] for o in kb.offers()}) == 2


def test_kb_error_skips_that_offer_keeps_others(dbs):
    # Fails if: one offer rejected by the KB (e.g. contradictory dates after merge) blocks the whole message
    kb, store = dbs
    d = good(offers=[good_offer(node="card-bonus/chase"), good_offer(title="第二条", node="card-bonus/chase")])
    ag, _ = agent(d)
    calls = []
    real_put = kb.put

    def put(offer, source, **k):
        calls.append(offer["title"])
        if offer["title"] == "第二条":
            raise K.KBError("合并后开始日晚于截止日")
        return real_put(offer, source, **k)
    kb.put = put
    got = IG.process(add_thread(store), kb=kb, store=store, agent=ag, enrich=None, now=NOW, max_tries=3, log=lambda m: None)
    assert got["status"] == "done" and len(got["offer_refs"]) == 1 and "第二条" in got["note"]


# ---------------------------------------------------------------- collect

def test_collect_inbox_reads_thread_and_retries_failed_reads(dbs):
    # Fails if: a hot thread that cannot be read is dropped / unreadable threads retried forever / collected threads re-read / unregistered sources collected
    _, store = dbs
    entries = [{"source": "uscardforum-wanka", "id": "g42", "title": "A", "link": f"{HOST}/t/topic/42", "feed": HOST + "/", "tries": 0},
               {"source": "uscardforum-wanka", "id": "g43", "title": "B", "link": f"{HOST}/t/topic/43", "feed": HOST + "/", "tries": 0},
               {"source": "uscardforum-wanka", "id": "g44", "title": "C", "link": f"{HOST}/t/topic/44", "feed": HOST + "/",
                "tries": IG.MAX_READ_TRIES - 1},
               {"source": "other", "id": "g45", "title": "D", "link": f"{HOST}/t/topic/45", "feed": HOST + "/", "tries": 0}]

    def fetch(u):
        if "/42.rss" in u:
            return trss("42")
        raise IG.W.FeedError("挑战页", "http")
    n, back = IG.collect_inbox(store, entries, ["uscardforum-wanka"], fetch=fetch, now=NOW, sleep=lambda s: None, log=lambda m: None)
    assert n == 1 and [e["id"] for e in back] == ["g43"] and back[0]["tries"] == 1
    row = store.by_key("uscardforum-wanka", "42")
    assert row["meta"]["thread"]["op"].startswith("主楼") and "#11 ann" in row["body"]
    assert row["posted_at"].startswith("2026-11-24")     # pubDate of the newest reply (with year)
    n, back = IG.collect_inbox(store, entries[:1], ["uscardforum-wanka"], fetch=lambda u: 1 / 0, now=NOW, sleep=lambda s: None,
                               log=lambda m: None)
    assert n == 0 and back == []                         # already-collected threads are not re-read (fetch would raise)


def test_collect_inbox_op_less_thread_retried_and_malformed_link_dropped(dbs):
    # Fails if: a thread with only replies (no opening post) is collected (never extractable) / one malformed link aborts the round
    _, store = dbs
    entries = [{"source": "uscardforum-wanka", "id": "g1", "title": "坏", "link": "https://[www.uscardforum.com/t/topic/1",
                "feed": HOST + "/", "tries": 0},
               {"source": "uscardforum-wanka", "id": "g50", "title": "没主楼", "link": f"{HOST}/t/topic/50", "feed": HOST + "/", "tries": 0},
               {"source": "uscardforum-wanka", "id": "g42", "title": "好", "link": f"{HOST}/t/topic/42", "feed": HOST + "/", "tries": 0}]

    def fetch(u):
        return trss("50", op="") if "/50.rss" in u else trss("42")
    n, back = IG.collect_inbox(store, entries, ["uscardforum-wanka"], fetch=fetch, now=NOW, sleep=lambda s: None, log=lambda m: None)
    assert n == 1 and [e["id"] for e in back] == ["g50"] and store.by_key("uscardforum-wanka", "50") is None


RFD = """<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/">
<entry><author><name><![CDATA[alice]]></name></author><published>2026-11-24T20:10:57-05:00</published>
<id>https://forums.redflagdeals.com/viewtopic.php?t=101&amp;p=1#p1</id>
<link href="https://forums.redflagdeals.com/viewtopic.php?t=101&amp;p=1#p1"/>
<title type="html"><![CDATA[[Rogers] iPhone 17 port-in $0 down]]></title>
<media:content url="https://e.dam-img.rfdcontent.com/x.jpg" medium="image" type="image/jpeg"/>
<link rel="enclosure" type="image/jpeg" href="https://e.dam-img.rfdcontent.com/x.jpg"/>
<content type="html"><![CDATA[Port in to Rogers and get $20/mo off.<p>Statistics: Posted by alice — Nov 24th</p><hr />]]></content></entry>
<entry><author><name>bob</name></author><published>2026-11-24T19:00:00-05:00</published>
<id>https://forums.redflagdeals.com/viewtopic.php?t=102&amp;p=2#p2</id>
<link href="https://forums.redflagdeals.com/viewtopic.php?t=102&amp;p=2#p2"/>
<title type="html"><![CDATA[[Amazon.ca] Dewalt table saw $358]]></title>
<content type="html"><![CDATA[On sale.]]></content></entry></feed>""".encode()


def test_collect_feed_keyword_hits_only_dedupes_and_strips_template(dbs):
    # Fails if: site-wide product deals collected / same thread collected twice / RFD template footer in the text / crash when the feed is unreachable
    _, store = dbs
    src = {"id": "rfd-hotdeals", "url": "https://forums.redflagdeals.com/feed/forum/9", "keywords": ["Rogers", "TD"]}
    assert IG.collect_feed(store, src, fetch=lambda u: RFD, now=NOW, log=lambda m: None) == 1
    row = store.by_key("rfd-hotdeals", "101")
    assert row["url"].endswith("t=101&p=1#p1") and "Port in to Rogers" in row["meta"]["entry"]["text"]
    assert "Statistics" not in row["meta"]["entry"]["text"] and store.by_key("rfd-hotdeals", "102") is None
    assert IG.collect_feed(store, src, fetch=lambda u: RFD, now=NOW, log=lambda m: None) == 0

    def down(u):
        raise IG.W.FeedError("403", "http")
    assert IG.collect_feed(store, src, fetch=down, now=NOW, log=lambda m: None) == 0
    m = IG.materials_of(row)
    assert m[0]["url"] == row["url"] and "Port in to Rogers" in m[0]["text"]


def test_run_collects_inbox_and_feed_then_processes_and_returns_unread(dbs, tmp_path):
    # Fails if: unreadable inbox threads dropped after one round / more than max_per_run extracted per round / no extraction after collecting
    kb, store = dbs
    box = tmp_path / "kb-inbox.jsonl"
    R.inbox_put(box, "uscardforum-wanka", [{"id": "g42", "title": "A", "link": f"{HOST}/t/topic/42"},
                                           {"id": "g43", "title": "B", "link": f"{HOST}/t/topic/43"}], feed=HOST + "/", now=1.0)

    def fetch(u):
        if "/42.rss" in u:
            return trss("42")
        if "redflagdeals" in u:
            return RFD
        raise IG.W.FeedError("挑战页", "http")
    cfg = {"max_per_run": 1, "max_tries": 3, "heat_sources": ["uscardforum-wanka"],
           "feeds": [{"id": "rfd-hotdeals", "url": "https://forums.redflagdeals.com/feed/forum/9", "keywords": ["Rogers"]}]}
    ag, r = agent(good(), FILL)
    res = IG.run(kb=kb, store=store, cfg=cfg, agent=ag, enrich=lambda *a: [PAGE], fetch=fetch, inbox=box, now=NOW,
                 sleep=lambda s: None, log=lambda m: None)
    assert res["collected"] == 2 and len(res["processed"]) == 1 and res["processed"][0]["status"] == "done"
    assert [e["id"] for e in R.inbox_take(box)] == ["g43"]


def test_cli_collect_and_run_and_show(dbs, tmp_path, monkeypatch):
    # Fails if: collect subcommand (no --max) crashes / run does not extract / show lacks text and status /
    # main does not wire slang lookup into run (production entry missed the hook) / collect also does lookups
    import io
    kb, store = dbs
    resolved = []
    monkeypatch.setattr(IG.J, "make_resolver", lambda **kw: (lambda s: resolved.append(s) or {"outcome": "fake", "asked": []}))
    box = tmp_path / "kb-inbox.jsonl"

    def fetch(u):
        return RFD if "redflagdeals" in u else trss("42")
    out = io.StringIO()
    assert IG.main(["collect"], kb=kb, store=store, fetch=fetch, inbox=box, now=NOW, sleep=lambda s: None, out=out) == 0
    assert json.loads(out.getvalue())["collected"] == 1 and store.by_key("rfd-hotdeals", "101")["status"] == "new"
    rogers = {"offers": [{"node": "telecom/rogers", "same_as": "", "merchant": "Rogers", "title": "Rogers 携号转网月费减 $20",
                          "content": "携号转网每月减 $20/mo", "conditions": "", "reward": "", "reward_cad": None, "start_day": "",
                          "end_day": "", "regions": ["CA"], "says_ended": False, "steps": {"apply": "携号转网到 Rogers"},
                          "src": {"merchant": [1], "title": [1], "content": [1], "steps.apply": [1]}}], "lookups": [], "queries": [], "query": ""}
    ag, _ = agent(rogers)
    pages = []

    def page_agent(text, check, deadline=None):
        # rewrite node summaries at the end of the round: main must wire the summary model into run (real runner in tests)
        ref = re.search(r'"ref": "(O\d+)"', text.split("<<<条目", 1)[1]).group(1)
        d = {"plays": [{"name": "携号转网", "refs": [ref], "gain": "每月减 $20", "how": "携号转网到 Rogers", "risks": "只有一个来源",
                        "conflicts": []}], "overview": ""}
        pages.append(check(d))
        return d, "codex", "codex 综述", True
    out = io.StringIO()
    asked = []

    def method_agent(text, check, keys, deadline=None):
        # final step distils methods into the method library: main must wire the method model into run too (real runner in tests)
        asked.append(keys)
        return {"methods": []}, "codex 提炼"
    assert IG.main(["run", "--max", "1"], kb=kb, store=store, agent=ag, fetch=fetch, enrich=lambda *a: [], inbox=box, now=NOW,
                   sleep=lambda s: None, out=out, page_agent=page_agent, method_agent=method_agent) == 0
    row = store.by_key("rfd-hotdeals", "101")
    assert row["status"] == "done" and kb.offer(int(row["offer_refs"][0][1:]))["node"] == "telecom/rogers"
    res = json.loads(out.getvalue())
    assert res["jargon"] == {"outcome": "fake", "asked": []} and len(resolved) == 1 and 0 < resolved[0] <= IG.J.RESOLVE_MAX_S
    assert pages == [None] and res["node_pages"]["written"] == [{"node": "telecom/rogers", "by": "codex"}]
    # only Rogers mentioned (a retention channel name), no method keyword -> filtered by code, method model not called, recorded skipped
    # (Fails if: run does not wire method distillation / main omits method_agent / a lone channel name sends every phone-plan thread to Codex)
    assert asked == [] and res["methods"]["processed"] == [{"id": row["id"], "status": "skipped", "methods": []}]
    out = io.StringIO()
    assert IG.main(["show", str(row["id"])], kb=kb, store=store, inbox=box, out=out) == 0
    assert '"status": "done"' in out.getvalue() and "Port in to Rogers" in out.getvalue()
    for bad in ("0", "-1", "x"):                         # --max 0 / negative rejected before collecting (never fall back to the default and call the model)
        with pytest.raises(SystemExit):
            IG.main(["run", "--max", bad], kb=kb, store=store, inbox=box, out=io.StringIO())


def test_deals_kb_ingest_service_registered_on_server_after_watch():
    # Fails if: scheduled task deals-kb-ingest not registered / not on server / command is not ingest.py run / same minute as deals-watch (misses this round's inbox)
    from gideon.dev import deploy as D
    sv = {s.id: s for s in D.load_services(ROOT)}
    ing, watch = sv["deals-kb-ingest"], sv["deals-watch"]
    assert ing.host == "server" and ing.owner == "gideon-deals" and ing.kind == "cron"
    assert ing.command.endswith("services/deals_kb/ingest.py run")
    assert ing.follows == "deals-watch" and ing.follow_min > 0          # offset follows deals-watch a few minutes later


def test_load_config_real_and_validation(tmp_path):
    # Fails if: a named source not in deals.toml / wrong kind still collected / real config unreadable
    cfg = IG.load_config()
    assert cfg["heat_sources"] == ["uscardforum-wanka"] and cfg["feeds"][0]["id"] == "rfd-hotdeals"
    assert "Rogers" in cfg["feeds"][0]["keywords"] and "Amex" in cfg["feeds"][0]["keywords"]
    p = tmp_path / "x.toml"
    p.write_text('[extract]\nmax_per_run = 3\nmax_tries = 3\nheat_sources = ["rfd-hotdeals"]\n', encoding="utf-8")
    with pytest.raises(IG.ConfigError):
        IG.load_config(p)
    p.write_text('[extract]\nmax_per_run = 0\nmax_tries = 3\n', encoding="utf-8")
    with pytest.raises(IG.ConfigError):
        IG.load_config(p)


# ---------------------------------------------------------------- offers classified from Hotmail

MAIL = {"from": "RBC Royal Bank", "from_addr": "offers@email.rbc.com", "sent_at": 1_795_000_000.0,
        "text": "RBC 开户送 $300 开户存 $1000 满 90 天送 $300 〔链接〕 Offer ends Jan 31, 2027"}


def test_mail_sources_config_real_and_validation(tmp_path):
    # Fails if: real config does not register Hotmail in mail_sources (classified offers dropped from the inbox) / a non-mailbox source still collected
    assert IG.load_config()["mail_sources"] == []
    p = tmp_path / "x.toml"
    p.write_text('[extract]\nmax_per_run = 3\nmax_tries = 3\nmail_sources = ["rfd-hotdeals"]\n', encoding="utf-8")
    with pytest.raises(IG.ConfigError):
        IG.load_config(p)


def test_inbox_put_carries_mail_content_privately(tmp_path):
    # Fails if: email body not carried into the inbox (ingest has no content) / email without body collected (unextractable) / inbox file readable by other accounts
    box = tmp_path / "kb-inbox.jsonl"
    n = R.inbox_put(box, "hotmail-alt", [{"id": "<a@x>", "title": "RBC", "link": "email:hotmail-alt:ab", "mail": MAIL},
                                            {"id": "<b@x>", "title": "空", "link": "email:hotmail-alt:cd",
                                             "mail": {**MAIL, "text": " "}}], feed="imaps://x", now=1.0)
    assert n == 1 and box.stat().st_mode & 0o777 == 0o600
    got = R.inbox_take(box)
    assert got[0]["mail"]["text"] == MAIL["text"] and got[0]["mail"]["sent_at"] == MAIL["sent_at"]


def test_collect_inbox_stores_mail_without_fetching_and_drops_unregistered(dbs):
    # Fails if: email entries trigger a thread fetch (fetch would raise) / stored kind is not email (source trust wrong) / send time lost / material not numbered /
    #          mailboxes not registered in mail_sources still collected
    _, store = dbs
    entries = [{"source": "hotmail-alt", "id": "<a@x>", "title": "RBC 开户送 $300", "link": "https://view.rbc.com/m/1",
                "feed": "imaps://x", "tries": 0, "mail": MAIL},
               {"source": "other-mail", "id": "<b@x>", "title": "B", "link": "email:other-mail:cd", "feed": "imaps://x",
                "tries": 0, "mail": MAIL}]
    n, back = IG.collect_inbox(store, entries, ["uscardforum-wanka"], fetch=lambda u: 1 / 0, now=NOW, sleep=lambda s: None,
                               log=lambda m: None, mail_sources=["hotmail-alt"])
    assert n == 1 and back == [] and store.by_key("other-mail", "<b@x>") is None
    row = store.by_key("hotmail-alt", "<a@x>")
    assert row["kind"] == "email" and row["url"] == "https://view.rbc.com/m/1" and row["posted_at"].startswith("2026-11-18")
    assert "mail" not in row["meta"]["inbox"]
    mats = IG.materials_of(row)
    assert len(mats) == 1 and mats[0]["label"].startswith("邮件(发件人 RBC Royal Bank)") and "满 90 天送 $300" in mats[0]["text"]
    assert IG.SOURCE_KIND[row["kind"]] == "email"
    n, _ = IG.collect_inbox(store, entries[:1], [], fetch=lambda u: 1 / 0, now=NOW, sleep=lambda s: None, log=lambda m: None,
                            mail_sources=["hotmail-alt"])
    assert n == 0                                        # already-collected items are not re-collected


def test_mail_entry_store_failure_retried_and_existing_queue_tightened(tmp_path, monkeypatch):
    # Fails if: an email hit by a pre-store failure (DB subprocess OSError) is dropped as a bad entry forever / an existing 0644 inbox stays 0644 after appending email bodies
    box = tmp_path / "kb-inbox.jsonl"
    box.write_text("", encoding="utf-8")
    box.chmod(0o644)
    R.inbox_put(box, "hotmail-alt", [{"id": "<a@x>", "title": "RBC", "link": "email:hotmail-alt:ab", "mail": MAIL}],
                feed="imaps://x", now=1.0)
    assert box.stat().st_mode & 0o777 == 0o600

    class Boom:
        def by_key(self, *a):
            return None

        def add(self, **kw):
            raise OSError("Too many open files")
    e = {"source": "hotmail-alt", "id": "<a@x>", "title": "RBC", "link": "email:hotmail-alt:ab", "tries": 0, "mail": MAIL}
    n, back = IG.collect_inbox(Boom(), [e], [], fetch=lambda u: 1 / 0, now=NOW, sleep=lambda s: None, log=lambda m: None,
                               mail_sources=["hotmail-alt"])
    assert n == 0 and [b["tries"] for b in back] == [1]
    n, back = IG.collect_inbox(Boom(), [{**e, "tries": IG.MAX_READ_TRIES - 1}], [], fetch=lambda u: 1 / 0, now=NOW,
                               sleep=lambda s: None, log=lambda m: None, mail_sources=["hotmail-alt"])
    assert back == []


# ---------------------------------------------------------------- review regressions

def test_round2_check_rejects_http_link_dup_same_as_far_year_points_and_usd_reward_cad():
    # Fails if: any of these is not rejected: invented http:// apply link / two offers sharing one same_as / "5/24 rule" backing a 2099 deadline / "100k points" changed to "200k" /
    #          a "US$100" reward recorded as CAD via a "C$100" threshold
    m = mats()

    def bad(change, known=None, today=TODAY, mm=None):
        d = json.loads(json.dumps(good()))
        change(d)
        return X.check(d, mm or m, CAT, known or {}, today)
    assert "网址 http://evil.example" in bad(lambda d: d["offers"][0]["steps"].update(link="http://evil.example/apply"))
    k = {"O7": {"node": "card-bonus/chase", "title": "旧"}}
    assert "同一个编号" in bad(lambda d: d.update(offers=[good_offer(same_as="O7"), good_offer(same_as="o7", title="另一条")]), k)
    assert "日期 2099-05-24" in bad(lambda d: d["offers"][0].update(end_day="2099-05-24"))
    assert bad(lambda d: d["offers"][0].update(end_day="2027-05-24")) is None                   # accepted within a year either side (5/24 has no year)
    assert "积分「200000」" in bad(lambda d: d["offers"][0].update(reward="200k 点"))
    mm = [{"n": 1, "url": "u", "label": "主楼", "text": "Open account with C$100 deposit, get US$100 bonus"}]
    o = good_offer(reward="US$100 bonus", reward_cad=100, regions=["CA"], content="", conditions="", end_day="", steps={},
                   src={"merchant": [1], "title": [1], "reward": [1], "reward_cad": [1]})
    assert "加元金额" in X.check({"offers": [o], "lookups": [], "query": ""}, mm, CAT, {}, TODAY)


def test_judged_source_not_reflagged_by_keyword_scan_and_line_separators_stripped():
    # Fails if: after the model judged it active, KB keyword-scans a summary ("old referral link expired") and expires a live offer / NEL (\\x85) stored (psql splitlines breaks read-back)
    o = X.normalize(good_offer(content="旧推荐链接已失效,仍可官网申请\x85新入口"))
    assert "\x85" not in o["content"]
    _, src, _ = X.to_put(o, {}, {"url": "u", "title": "t", "posted_at": None, "fetched_at": NOW, "source_id": "s", "item_key": "1"})
    assert K.clean_source(src)["says_ended"] is False
    assert K.clean_source({**src, "judged": False})["says_ended"] is True          # not model-judged: keyword scan as before
    assert R._nul("a\x85b") == "a b"


def test_page_text_keeps_https_hrefs():
    # Fails if: the apply URL behind an official page's "Apply now" button (only in href) is not in the material and ends up "not found"
    _, text = X.page_text('<p><a href="https://apply.example.com/go?x=1">Apply now</a> <a href="javascript:x()">no</a></p>')
    assert "Apply now (https://apply.example.com/go?x=1)" in text and "javascript" not in text


def test_inbox_dedupes_copies_after_crash(tmp_path):
    # Fails if: process exits after append but before deleting the old file, and the next round reads the same thread several times (duplicate reads, stale retry counts)
    box = tmp_path / "kb-inbox.jsonl"
    taking = box.with_name(box.name + ".taking")
    taking.write_text(json.dumps({"source": "s", "id": "a", "link": "https://x/1", "tries": 2}) + "\n", encoding="utf-8")
    box.write_text(json.dumps({"source": "s", "id": "a", "link": "https://x/1", "tries": 0}) + "\n", encoding="utf-8")
    got = R.inbox_take(box)
    assert len(got) == 1 and got[0]["tries"] == 2


def test_raw_store_accepts_naive_times_and_feed_bad_links(dbs):
    # Fails if: a timezone-less post time in the feed / a malformed link raises and aborts the round
    _, store = dbs
    row, new = store.add(source_id="s", kind="feed", item_key="n1", url="https://x/1", posted_at=datetime(2026, 11, 24, 10, 0),
                         fetched_at=NOW)
    assert new and row["posted_at"].startswith("2026-11-24")
    bad = RFD.replace(b'<link href="https://forums.redflagdeals.com/viewtopic.php?t=101&amp;p=1#p1"/>',
                      b'<link href="https://[forums.redflagdeals.com/viewtopic.php?t=101"/>')
    src = {"id": "rfd-hotdeals", "url": "https://forums.redflagdeals.com/feed/forum/9", "keywords": ["Rogers"]}
    assert IG.collect_feed(store, src, fetch=lambda u: bad, now=NOW, log=lambda m: None) in (0, 1)


def test_enrich_skips_malformed_search_result_link_keeps_pages():
    # Fails if: one malformed search-result link raises ValueError and loses pages already read
    en = IG.make_enrich(fetch_page=lambda u: b"<p>Offer ends 12/31/2026</p>",
                        search=lambda q: {"results": [{"url": "https://[bad/x", "title": "Chase", "content": "Chase"},
                                                      {"url": "https://ok.example/a", "title": "Chase", "content": "Chase 100k"}]},
                        log=lambda m: None, resolver=lambda h: True, now=lambda: NOW)
    pages = en([OFFICIAL], "Chase bonus", [{"merchant": "Chase"}])
    assert [p["url"] for p in pages] == [OFFICIAL, "https://ok.example/a"]


def test_known_for_includes_every_named_merchant_node(dbs):
    # Fails if: a multi-category thread only gets existing entries for nodes whose category keyword matched, so other named merchants' offers get no id and are duplicated
    kb, _ = dbs
    a = kb.put({"node": "card-bonus/amex", "title": "Amex 金卡 60k", "merchant": "Amex"}, {"url": "https://x/a", "fetched_at": NOW},
               now=NOW)["offer"]
    b = kb.put({"node": "bank-bonus/td", "title": "TD 开户 $400", "merchant": "TD"}, {"url": "https://x/b", "fetched_at": NOW},
               now=NOW)["offer"]
    m = [{"n": 1, "url": "u", "label": "主楼", "text": "TD 开户奖励 $400,顺便说一下 Amex 金卡"}]
    got = IG.known_for(kb, m)
    assert K.ref(a) in got and K.ref(b) in got


def test_all_offers_rejected_marks_failed_not_done(dbs, monkeypatch):
    # Fails if: all extracted offers rejected by the KB and nothing stored, yet done is recorded (neither the scheduled task nor extract --write touches it again)
    kb, store = dbs
    ag, _ = agent(good())
    monkeypatch.setattr(kb, "put", lambda *a, **k: (_ for _ in ()).throw(K.KBError("合并后日期对不上")))
    got = IG.process(add_thread(store), kb=kb, store=store, agent=ag, enrich=None, now=NOW, max_tries=3, log=lambda m: None)
    assert got["status"] == "failed" and got["offer_refs"] == [] and "none of the extracted offers were stored" in got["note"]


# ---------------------------------------------------------------- WeChat group conversation block (iPad backup route)

CHAT = {"group": "示例VIP群", "first_id": 5, "last_id": 7, "msgs": [
    {"n": 5, "svr": "905", "at": "2026-11-25T18:00:00+00:00", "who": "群友A", "mine": False, "text": "CT 礼卡 8 折", "own": "CT 礼卡 8 折",
     "url": "wechat:示例VIP群:905"},
    {"n": 6, "svr": "", "at": "2026-11-25T18:05:00+00:00", "who": "群友B", "mine": False, "text": "  ", "own": "", "url": ""},
    {"n": 7, "svr": "907", "at": "2026-11-25T18:10:00+00:00", "who": "本号", "mine": True,
     "text": "还能用", "own": "还能用", "url": "wechat:示例VIP群:907",
     "q": {"who": "群友A", "text": "CT 礼卡 8 折", "svr": "905", "at": "2026-11-25T18:00:00+00:00", "url": "wechat:示例VIP群:905"}}]}


def test_chat_materials_one_per_message_with_wechat_source():
    # Fails if: WeChat block yields no material (ingest gave_up) / empty messages take ids / provenance not wechat:<group>:<msg id> / labels lack speaker alias / local time
    mats = X.chat_materials(CHAT)
    assert [m["n"] for m in mats] == [1, 2] and [m["url"] for m in mats] == ["wechat:示例VIP群:905", "wechat:示例VIP群:907"]
    from gideon.timeutil import home_tz
    local = datetime(2026, 11, 25, 18, 0, tzinfo=timezone.utc).astimezone(home_tz()).strftime("%m-%d %H:%M")
    assert mats[0]["label"] == f"微信群「示例VIP群」群友A({local})" and mats[1]["own"] == "还能用"
    assert mats[1]["label"].endswith("(回复〔1〕)")                 # the quoted message is in this block: point to it, do not copy it again
    rows = {"meta": {"chat": CHAT}, "url": "wechat:示例VIP群:907", "kind": "wechat"}
    assert [m["text"] for m in IG.materials_of(rows)] == [m["text"] for m in mats]
    with pytest.raises(X.ExtractError):
        X.chat_materials({"group": "g", "msgs": [{"n": 1, "text": " "}]})


def test_chat_materials_keep_newest_within_budget():
    # Fails if: a long chat is packed from the oldest and the newest (often overturning earlier ones) is dropped
    big = {"group": "g", "msgs": [{"n": i, "at": "2026-11-25T18:00:00+00:00", "who": "群友A", "text": f"第{i}条 " + "x" * 3000,
                                    "url": f"wechat:g:{i}"} for i in range(1, 10)]}
    mats = X.chat_materials(big)
    assert mats[-1]["url"] == "wechat:g:9" and "wechat:g:1" not in {m["url"] for m in mats}
    assert sum(len(m["text"]) for m in mats) <= X.MATERIAL_MAX
    # labels/provenance count toward the budget: 120 short messages + long message ids must not exceed the limit
    many = {"group": "示例VIP群", "msgs": [{"n": i, "at": "2026-11-25T18:00:00+00:00", "who": "群友A", "text": "y" * 60,
                                              "url": f"wechat:示例VIP群:{10 ** 18 + i}"} for i in range(120)]}
    assert sum(len(m["text"]) + len(m["label"]) + len(m["url"]) for m in X.chat_materials(many)) <= X.MATERIAL_MAX


def test_chat_materials_quote_outside_chunk_gets_own_segment_and_time():
    # Fails if: a quoted old message is merged into the reply (borrowing the reply's newer time as evidence) / forwarded content treated as the sender's own words
    chat = {"group": "g", "msgs": [
        {"n": 1, "svr": "11", "at": "2026-11-25T18:00:00+00:00", "who": "群友B", "text": "还能用吗", "own": "还能用吗", "url": "wechat:g:11",
         "q": {"who": "群友A", "text": "Amex 5x 返现", "svr": "3", "at": "2026-10-01T18:00:00+00:00", "url": "wechat:g:3"}},
        {"n": 2, "svr": "12", "at": "2026-11-25T18:05:00+00:00", "who": "群友C", "text": "〔聊天记录〕甲: 做成了", "own": "",
         "fwd": True, "url": "wechat:g:12"}]}
    mats = X.chat_materials(chat)
    assert [m["url"] for m in mats] == ["wechat:g:3", "wechat:g:11", "wechat:g:12"]
    assert mats[0]["at"] == "2026-10-01T18:00:00+00:00" and mats[0]["text"] == "Amex 5x 返现" and "被下一段引用" in mats[0]["label"]
    assert mats[1]["text"] == "还能用吗" and "Amex" not in mats[1]["text"]
    assert mats[2]["fwd"] and mats[2]["own"] == "" and "转来的内容" in mats[2]["label"]


def test_put_all_wechat_source_kind():
    # Fails if: an offer from a WeChat group is recorded as source forum (trust / source category wrong)
    assert IG.SOURCE_KIND.get("wechat") == "wechat" and IG.SOURCE_KIND.get("forum", "forum") == "forum"


def test_chat_materials_reply_target_trimmed_keeps_quote():
    # Fails if: after the quoted in-block message is trimmed by budget, the reply keeps a dangling "reply" label (model cannot tell what it answers)
    msgs = [{"n": 1, "svr": "1", "at": "2026-11-25T18:00:00+00:00", "who": "群友A", "text": "老规则 " + "z" * 9000, "url": "wechat:g:1"},
            {"n": 2, "svr": "2", "at": "2026-11-25T19:00:00+00:00", "who": "群友B", "text": "x" * 7500, "url": "wechat:g:2"},
            {"n": 3, "svr": "3", "at": "2026-11-25T20:00:00+00:00", "who": "群友C", "text": "还能用吗", "url": "wechat:g:3",
             "q": {"who": "群友A", "text": "老规则 摘要", "svr": "1", "at": "2026-11-25T18:00:00+00:00", "url": "wechat:g:1"}}]
    mats = X.chat_materials({"group": "g", "msgs": msgs})
    assert "wechat:g:3" in {m["url"] for m in mats} and any(m["text"] == "老规则 摘要" for m in mats)
    assert sum(len(m["text"]) + len(m["label"]) + len(m["url"]) for m in mats) <= X.MATERIAL_MAX


def test_judged_same_is_per_offer_page_for_a_cannot_fill_b():
    # Red if: a page judged the same thing as A can fill B's fields / settle B's conflicts (mixing events and countries); with several offers, same without i passes
    a = X.normalize(good_offer(steps={"apply": "官网申请", "link": OFFICIAL, "requirement": "开卡 3 个月内消费 $4,000",
                                        "payout": "账单日后两周到账", "caveats": "5/24 超了的别申"}))
    b = X.normalize(good_offer(merchant="Amex", title="Amex Gold 开卡奖励"))
    offers, gaps = [a, b], {0: ["steps.time_limit"], 1: ["steps.time_limit"]}
    new = X.page_materials([PAGE], 4)
    fill = {"i": 1, "field": "steps.time_limit", "value": "3 个月", "src": [4]}
    only_a = {"judged": [{"n": 4, "same": True, "why": "A 的官方页", "i": [0]}], "fills": [fill]}
    assert "判为同一件事" in X.check_fills(only_a, offers, gaps, new)
    no_i = {"judged": [{"n": 4, "same": True, "why": "同一张卡"}], "fills": [fill]}
    assert "要写 i" in X.check_fills(no_i, offers, gaps, new)
    both = {"judged": [{"n": 4, "same": True, "why": "两条都是", "i": [0, 1]}], "fills": [fill]}
    assert X.check_fills(both, offers, gaps, new) is None
    # with a single offer i may be omitted
    assert X.check_fills({"judged": [{"n": 4, "same": True, "why": "同一张卡"}], "fills": []}, [a], {0: ["steps.time_limit"]}, new) is None
    # conflict verdicts are checked by that offer's i too
    cs = X.clean_conflicts([_conflict(offer=1)])
    v = {"judged": [{"n": 4, "same": True, "why": "A 的官方页", "i": [0]}], "fills": [],
         "verdicts": [{"c": 0, "value": "消费 $4,000", "src": [4]}]}
    assert "判为同一件事" in X.check_fills(v, offers, {}, new, conflicts=cs)


def test_conflict_cannot_blank_required_title_or_merchant():
    # Red if: the model reports title / merchant as a conflicting field, settling clears a required field and KB.put rejects the whole entry
    assert "title" not in X.CONFLICT_FIELDS and "merchant" not in X.CONFLICT_FIELDS
    assert "field 只能是" in X.conflicts_problem([_conflict(field="title")], [X.normalize(good_offer())],
                                                    {1: {"n": 1, "text": "100k 点"}, 3: {"n": 3, "text": "12/31 截止"}})


def test_verdict_date_before_start_and_reward_cad_and_caveat_truncation():
    # Red if: end_day earlier than start_day after a verdict still passes / old reward_cad and source remain after a reward verdict / a new warning is swallowed by 1200 chars of old notes
    o = X.normalize(good_offer(start_day="2026-12-20", end_day="2027-01-31", reward="C$200", reward_cad=200))
    new = X.page_materials([{**PAGE, "text": "Offer ends 12/01/2026. Earn C$300 bonus."}], 4)
    cs = X.clean_conflicts([_conflict(field="end_day")])
    j = [{"n": 4, "same": True, "why": "官方页"}]
    bad = {"judged": j, "fills": [], "verdicts": [{"c": 0, "value": "2026-12-01", "src": [4]}]}
    assert "晚于 end_day" in X.check_fills(bad, [o], {}, new, conflicts=cs)
    cs2 = X.clean_conflicts([_conflict(field="reward")])
    out, done = X.apply_verdicts([o], cs2, [{"c": 0, "value": "C$300", "src": [4]}])
    assert out[0]["reward"] == "C$300" and out[0]["reward_cad"] is None and "reward_cad" not in out[0]["src"] and done == {0}
    long_old = X.normalize(good_offer())
    long_old["steps"]["caveats"] = "旧" * 1200
    res, _ = X.settle_conflicts([long_old], X.clean_conflicts([_conflict()]), set(), [])
    assert res[0]["steps"]["caveats"].startswith("⚠待核实") and len(res[0]["steps"]["caveats"]) <= X.STEP_CAP


def test_quoted_images_are_marked_unread_too():
    # Red if: an image quoted from outside the block still has q.text "〔图片〕" and the prompt does not show it was unread
    chat = {"group": "g", "msgs": [{"n": 1, "who": "阿甲", "at": NOW.isoformat(), "text": "看这个", "svr": "9",
                                      "q": {"who": "阿乙", "text": "〔图片〕", "svr": "5", "at": NOW.isoformat()}}]}
    mats = X.chat_materials(chat)
    assert all(X.IMAGE_MARK not in m["text"] for m in mats) and any(X.IMAGE_UNREAD in m["text"] for m in mats)


def test_fills_and_verdicts_together_cannot_invert_the_date_span():
    # Red if: fills add end_day and verdicts change start_day, each passing against the old other end, together start_day is after end_day and KB.put rejects the entry
    o = X.normalize(good_offer(start_day="2026-12-01", end_day=""))
    o["src"].pop("end_day", None)
    new = X.page_materials([{**PAGE, "text": "Starts 12/20/2026. Offer ends 12/10/2026."}], 4)
    cs = X.clean_conflicts([_conflict(field="start_day")])
    gaps = {0: ["end_day"]}
    data = {"judged": [{"n": 4, "same": True, "why": "官方页"}],
            "fills": [{"i": 0, "field": "end_day", "value": "2026-12-10", "src": [4]}],
            "verdicts": [{"c": 0, "value": "2026-12-20", "src": [4]}]}
    assert "合起来" in X.check_fills(data, [o], gaps, new, conflicts=cs)
    ok = {**data, "verdicts": []}
    assert X.check_fills(ok, [o], gaps, new) is None


def test_caveats_is_not_a_conflict_field():
    # Red if: the model reports caveats as a conflicting field and clearing it also deletes the to-be-verified warning just written
    assert "steps.caveats" not in X.CONFLICT_FIELDS


def test_same_field_conflict_may_only_be_reported_once():
    # Red if: two conflicts on the same field of one offer: an unsettled one clears the other's verified value; with both settled the later overwrites the earlier
    a, b = _conflict(), _conflict(point="又一个矛盾")
    by_n = {1: {"n": 1, "text": "100k 点"}, 3: {"n": 3, "text": "12/31 截止"}}
    assert X.conflicts_problem([a], [X.normalize(good_offer())], by_n) is None
    assert "只许报一次" in X.conflicts_problem([a, b], [X.normalize(good_offer())], by_n)
