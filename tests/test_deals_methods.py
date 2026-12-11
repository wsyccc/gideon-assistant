# -*- coding: utf-8 -*-
"""Deals methods / techniques library: catalog criteria / status from feedback / merge with history and evidence / daily review / catalog-scoped queries / code-built answers /
output gate recognizing [M<id>] / deals.search routing / ops entry. The DB is the throwaway PG from tests/pgtmp.py (connected as gideon_rw); clock injected; no real DB, no network."""
from __future__ import annotations

import importlib.util
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon import config as CFG
from gideon import plainout
from gideon.connectors import deals as CD
from gideon.core.executor import BeforeEffectError, Executor
from gideon.core.store import Store
from gideon.deals import catalog as C
from gideon.deals import gate as G
from gideon.deals import kb as K
from gideon.deals import manswer as MA
from gideon.deals import methods as M
from gideon.dev import backlogdb as BD

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 20, 20, 0, tzinfo=timezone.utc)        # daytime 11-20 local
D = timedelta(days=1)
CT = "https://www.uscardforum.com/t/canadian-tire-gc/9001"


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


KC = _load("deals_kbctl_m", "services/deals_kb/kbctl.py")
MC = _load("deals_methodctl", "services/deals_kb/methodctl.py")


@pytest.fixture
def mkb(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return M.MethodKB(c.pg("gideon_rw", name))


def method(**kw):
    m = {"node": "gift-card/canadian-tire", "title": "Canadian Tire 用 Triangle 卡买礼品卡拿 CT Money",
         "what": "在 Canadian Tire 用 Triangle Mastercard 买礼品卡,拿 4% CT Money", "conditions": "要有 Triangle Mastercard",
         "steps": ["去 Canadian Tire 门店", "用 Triangle Mastercard 买 $500 礼品卡", "CT Money 第二天到账"],
         "risks": "店员可能不让买大额", "gain": "4% CT Money", "regions": ["CA"]}
    m.update(kw)
    return m


def src(n=1, at=NOW - 10 * D, verdict="mention", evidence="", **kw):
    return {"url": f"{CT}/{n}", "kind": "forum", "title": "Canadian Tire 礼品卡", "said_at": at.isoformat(), "verdict": verdict,
            "evidence": evidence, **kw}


# ---------------------------------------------------------------- catalog

def test_catalog_loads_and_ids_dont_collide_with_offer_catalog():
    # Fails if: a topic lacks other / topic id collides with an offer category (deals.search node shared by both stores becomes ambiguous) / the four required topics are missing
    cat = M.load()
    assert {t.id for t in cat.topics} >= {"gift-card", "ms", "retention", "points-transfer"}
    assert all(any(c.id.endswith("/other") for c in t.channels) for t in cat.topics)
    assert {"gift-card/canadian-tire", "gift-card/dollarama", "gift-card/shoppers"} <= {n.id for n in cat.nodes}
    assert M.collisions(cat, C.load()) == []


@pytest.mark.parametrize("q, want", [
    ("Canadian Tire 礼品卡怎么刷", "strong"), ("MS 怎么刷消费", "strong"), ("Amex retention 怎么要", "strong"),
    ("Amex MR 转点 Aeroplan 划算吗", "strong"), ("撸毛有什么技巧", "strong"), ("Shoppers 礼卡", "strong"),
    ("Canadian Tire 有什么玩法", "weak"),
    ("朋友送了张 Amazon 礼卡,怎么兑换", ""), ("Mia 的学习方法", ""), ("Ms Lee 说明天交作业", ""), ("Rogers iPhone offer", ""),
    ("我的 Amex 年费哪天扣", ""), ("CT 检查要预约吗", ""),
])
def test_method_question_strength(q, want):
    # Fails if: a lone "gift card / method" or a teacher's "Ms" drags everyday questions into the deals gate (answered from the method library); real method questions missed (Elsa answers from memory)
    assert M.load().match(q) == want


def test_catalog_rejects_bad_config(tmp_path):
    # Fails if: a bad catalog loads silently (no other / review_days not a positive int / invalid id), so Elsa routes by a wrong catalog
    good = (ROOT / "config" / "deals_methods.toml").read_text(encoding="utf-8")
    p = tmp_path / "m.toml"
    for bad in (good.replace('id = "other"\ntitle = "其他渠道"\naliases = ["safeway"', 'id = "misc"\ntitle = "其他渠道"\naliases = ["safeway"'),
                good.replace("review_days = 90", "review_days = 0"), good.replace('id = "gift-card"', 'id = "Gift Card"')):
        assert bad != good
        p.write_text(bad, encoding="utf-8")
        with pytest.raises(M.MethodCatalogError):
            M.load(p)


# ---------------------------------------------------------------- status (code-derived)

def _d(srcs, now=NOW, review=90, risk=180):
    return M.derive({"status": ""}, srcs, now=now, review_days=review, risk_days=risk)


def test_derive_latest_efficacy_feedback_wins():
    # Fails if: status is "has anyone ever said it is dead" (stays dead after later successes) / "cut" not treated as dead / simultaneous works + dead judged active
    works, dead = src(1, NOW - 9 * D, "works"), src(2, NOW - 2 * D, "dead", "已经不行了")
    st, why, ev = _d([works, dead])
    assert st == "dead" and why == "11月18日有人说已失效" and ev["url"].endswith("/2") and ev["evidence"] == "已经不行了"
    assert _d([src(1, NOW - 9 * D, "cut"), src(2, NOW - 2 * D, "works")])[0:2] == ("active", "11月18日有人说有效")
    assert _d([src(1, NOW - 3 * D, "cut")])[1] == "11月17日有人说被砍了"
    assert _d([src(1, NOW - 2 * D, "works"), src(2, NOW - 2 * D, "dead")])[0] == "dead"


def test_derive_review_after_quiet_days_and_reason_is_stable():
    # Fails if: long-quiet methods stay active / reason says "N days ago" (changes daily, review rewrites daily) / fetch time used instead of conversation time
    old = src(1, NOW - 100 * D, "works", fetched_at=NOW.isoformat())
    st, why, _ = _d([old])
    assert st == "review" and why == "最近一次有人提是8月12日,超过 90 天没人提,待复核"
    assert _d([old], now=NOW + 5 * D)[1] == why
    assert _d([src(1, NOW - 80 * D, "mention")]) == ("active", "9月1日有人提到", None)


def test_derive_ban_lowers_to_risky_only_within_risk_days_and_future_capped():
    # Fails if: ban / blacklist reports still recommended as plain active / a ban from half a year ago suppresses forever / a future time overrides later feedback
    st, why, ev = _d([src(1, NOW - 5 * D, "works"), src(2, NOW - 3 * D, "ban", "被关户了")])
    assert st == "risky" and why == "11月17日有人说被封号,有风险" and ev["evidence"] == "被关户了"
    assert _d([src(1, NOW - 200 * D, "blacklist"), src(2, NOW - 5 * D, "works")], review=300)[0] == "active"
    # a mistakenly-future works is clamped to now; tied with a dead at now -> dead (a future time must not keep overriding later feedback)
    assert _d([src(1, NOW + 30 * D, "works"), src(2, NOW, "dead")])[0] == "dead"


def test_trust_levels():
    # Fails if: risky still "high" trust / two separate conversations saying works do not raise it / a single mention is "medium"
    assert M.trust("risky", [src(1, verdict="works"), src(2, verdict="works")]) == "低"
    assert M.trust("active", [src(1, verdict="works"), src(2, verdict="works")]) == "高"
    assert M.trust("active", [src(1)]) == "低" and M.trust("active", [src(1), src(2)]) == "中"
    assert M.trust("active", [src(1, verdict="works"), src(2)]) == "中"
    assert M.trust("dead", [src(1, verdict="works")]) == "低"


# ---------------------------------------------------------------- put / merge

def test_put_creates_method_with_sources_and_history(mkb):
    # Fails if: new entry lacks source conversation / quote / history; status not derived from feedback; field provenance missing
    r = mkb.put(method(), [src(1, NOW - 10 * D), src(3, NOW - 9 * D, "works", "昨天刚买了 $500,CT Money 到了")], now=NOW)
    m = r["method"]
    assert r["outcome"] == "created" and m["status"] == "active" and m["status_reason"] == "11月11日有人说有效"
    srcs = mkb.sources([m["id"]])
    assert [(s["url"][-2:], s["verdict"]) for s in srcs] == [("/1", "mention"), ("/3", "works")]
    assert srcs[1]["evidence"].startswith("昨天刚买了") and m["field_src"]["steps"] == f"{CT}/1"
    h = mkb.history(m["id"])
    assert [x["event"] for x in h] == ["created"] and "原话「昨天刚买了" in h[0]["reason"] and f"{CT}/3" in h[0]["reason"]
    assert m["steps"] == method()["steps"] and K.local_day(m["first_seen"]).isoformat() == "2026-11-10"


def test_same_sources_again_is_noop_and_newer_overrides_with_history(mkb):
    # Fails if: replaying the same sources bumps version / adds history; newer source does not override; override keeps no history; older source overrides; empty fields overwrite existing ones
    m1 = mkb.put(method(), [src(1, NOW - 10 * D)], now=NOW)["method"]
    again = mkb.put(method(), [src(1, NOW - 10 * D)], now=NOW + D)
    assert again["outcome"] == "same" and mkb.method(m1["id"])["version"] == m1["version"] and len(mkb.history(m1["id"])) == 1
    r = mkb.put(method(gain="5% CT Money", risks=""), [src(4, NOW - 5 * D)], method_id=m1["id"], now=NOW)
    m2 = r["method"]
    assert r["outcome"] == "updated" and m2["gain"] == "5% CT Money" and m2["risks"] == "店员可能不让买大额"
    up = mkb.history(m1["id"])[-1]
    assert up["before"]["gain"] == "4% CT Money" and up["after"]["gain"] == "5% CT Money"
    mkb.put(method(gain="3% CT Money"), [src(5, NOW - 20 * D)], method_id=m1["id"], now=NOW)
    assert mkb.method(m1["id"])["gain"] == "5% CT Money"
    assert len(mkb.sources([m1["id"]])) == 3


def test_feedback_flips_status_with_evidence_and_node_guard(mkb):
    # Fails if: new dead feedback does not change status / status change has no evidence (quote + link) in history / method_id can merge another channel in / nonexistent id silently creates a new entry
    m = mkb.put(method(), [src(1, NOW - 10 * D, "works", "刚做成了一次")], now=NOW)["method"]
    r = mkb.put(method(), [src(7, NOW - 2 * D, "dead", "CT 已经不让用 Triangle 买礼品卡了")], method_id=m["id"], now=NOW)
    assert r["method"]["status"] == "dead" and r["method"]["status_reason"] == "11月18日有人说已失效"
    h = mkb.history(m["id"])[-1]
    assert h["after"]["status"] == "dead" and "CT 已经不让用 Triangle" in h["reason"] and f"{CT}/7" in h["reason"]
    with pytest.raises(K.KBError):
        mkb.put(method(node="gift-card/dollarama"), [src(8)], method_id=m["id"], now=NOW)
    with pytest.raises(K.KBError):
        mkb.put(method(), [src(9)], method_id=99999, now=NOW)
    with pytest.raises(K.KBError):
        mkb.put(method(), [], now=NOW)
    with pytest.raises(K.KBError):
        mkb.put(method(node="gift-card/nope"), [src(9)], now=NOW)
    with pytest.raises(K.KBError):
        mkb.put(method(), [src(9, verdict="great")], now=NOW)


def test_write_unknown_outcomes_never_reported_as_written(mkb, monkeypatch):
    # Fails if: read-back mismatch / no reply to the write treated as a plain error (caller would re-run; must not)
    m = mkb.put(method(), [src(1)], now=NOW)["method"]
    real = mkb.method
    monkeypatch.setattr(mkb, "method", lambda mid: {**real(mid), "status": "dead"})
    with pytest.raises(K.UnknownWrite):
        mkb.put(method(title="另一个方法"), [src(2)], now=NOW)
    monkeypatch.setattr(mkb, "method", real)

    class Silent:
        via_ssh = False

        def __init__(self, pg):
            self.pg = pg

        def run(self, sql, *a, **k):
            if sql.lstrip().startswith("WITH u AS (UPDATE"):
                raise BD.UnknownOutcome("超时")
            return self.pg.run(sql, *a, **k)
    mkb.pg = Silent(mkb.pg)
    with pytest.raises(K.UnknownWrite):
        mkb.put(method(), [src(3, verdict="works")], method_id=m["id"], now=NOW)


# ---------------------------------------------------------------- scheduled review

def test_sweep_marks_quiet_methods_for_review_and_keeps_evidence(mkb):
    # Fails if: long-quiet methods not marked for review / --dry-run writes / rewritten again the next day (unstable reason) / status change leaves no history
    quiet = mkb.put(method(title="很久没人提的玩法"), [src(1, NOW - 80 * D, "works")], now=NOW - 70 * D)["method"]
    fresh = mkb.put(method(title="最近还有人做的"), [src(2, NOW - 5 * D, "works")], now=NOW)["method"]
    assert quiet["status"] == "active"
    dry = mkb.sweep(now=NOW + 15 * D, dry=True)
    assert [x["ref"] for x in dry["changed"]] == [M.ref(quiet)] and mkb.method(quiet["id"])["status"] == "active"
    r = mkb.sweep(now=NOW + 15 * D)
    assert r["changed"][0]["to"] == "review" and mkb.method(quiet["id"])["status"] == "review"
    assert mkb.history(quiet["id"])[-1]["event"] == "status" and "待复核" in mkb.history(quiet["id"])[-1]["reason"]
    assert mkb.method(fresh["id"])["status"] == "active"
    assert mkb.sweep(now=NOW + 16 * D)["changed"] == []


# ---------------------------------------------------------------- replay: reported dead -> review marks dead -> Elsa says so

def _replay(mkb):
    """M1: first reported working, later reported dead; M2: recently reported working, with steps."""
    m1 = mkb.put(method(title="CT 用 Triangle 买礼品卡"), [src(1, NOW - 10 * D, "works", "刚做成了一次")], now=NOW - 9 * D)["method"]
    m2 = mkb.put(method(node="gift-card/canadian-tire", title="CT 买 Visa 礼品卡刷开卡消费", gain="",
                        what="在 Canadian Tire 买 Visa 礼品卡,凑开卡消费门槛", steps=["买 Visa 礼品卡", "拿回家激活后去超市刷掉"],
                        risks="激活费 $6.95"),
                 [src(11, NOW - 6 * D, "mention"), src(12, NOW - 5 * D, "works", "上周刚凑完 $3000 门槛")], now=NOW)["method"]
    mkb.put(method(title="CT 用 Triangle 买礼品卡"), [src(2, NOW - 2 * D, "dead", "CT 已经不让用 Triangle 买礼品卡了")],
            method_id=m1["id"], now=NOW - 2 * D)
    return m1, m2


def test_replay_dead_method_said_dead_valid_has_steps_and_dates(mkb):
    # acceptance replay: a method reported dead -> review marks it dead -> Elsa says it is dead when asked; active ones carry steps and conversation dates.
    # Fails if: dead methods appear in the active list / answer does not say dead / active row lacks conversation date / drill-down lacks steps or date / code answer fails its own output gate
    m1, m2 = _replay(mkb)
    r = mkb.sweep(now=NOW)
    assert mkb.method(m1["id"])["status"] == "dead" and r["changed"] == []          # already marked by the same criterion when the feedback arrived; review confirms without change
    res = CD.search({"query": "Canadian Tire 礼品卡怎么刷"}, None, mkb=mkb, now=NOW)
    assert res["lib"] == "methods" and [v["ref"] for v in res["methods"]] == [M.ref(m2)]
    assert [v["ref"] for v in res["methods_inactive"]] == [M.ref(m1)]
    ans = res["answer"]
    line1 = next(ln for ln in ans.splitlines() if f"〔{M.ref(m1)}〕" in ln)
    line2 = next(ln for ln in ans.splitlines() if f"〔{M.ref(m2)}〕" in ln)
    assert "11月18日有人说已失效" in line1 and "别再照着做" in line1
    assert "11月15日有人说有效" in line2 and "首次 11月14日提到" in line2
    q = "Canadian Tire 礼品卡怎么刷"
    assert G.problem(ans, G.ctx_of(res, q)) is None and plainout.problem(ans) is None, ans
    det = CD.search({"method": M.ref(m2)}, None, mkb=mkb, now=NOW)
    da = det["answer"]
    assert "①买 Visa 礼品卡②拿回家激活后去超市刷掉" in da and "11月14日论坛提到" in da and "11月15日论坛有人说有效" in da
    assert G.problem(da, G.ctx_of(det, f"{M.ref(m2)} 怎么做")) is None and plainout.problem(da) is None, da
    dead = CD.search({"method": M.ref(m1)}, None, mkb=mkb, now=NOW)
    assert "已失效" in dead["answer"] and "别照着做" in dead["answer"]
    assert G.problem(dead["answer"], G.ctx_of(dead, f"{M.ref(m1)} 怎么做")) is None and plainout.problem(dead["answer"]) is None


def test_gate_rejects_dead_as_usable_and_missing_status_words(mkb):
    # Fails if: a dead method described as usable / active row lacks conversation date / risky not flagged / pending review not flagged / M id outside the library / invented amounts / unnumbered encouragement when only dead methods remain
    m1, m2 = _replay(mkb)
    risky = mkb.put(method(title="Shoppers 刷礼卡", node="gift-card/shoppers"),
                    [src(21, NOW - 4 * D, "works", "又刷了一次"), src(22, NOW - 2 * D, "ban", "账户被关了")], now=NOW)["method"]
    quiet = mkb.put(method(title="Dollarama 买 VGC", node="gift-card/dollarama"), [src(31, NOW - 120 * D, "works", "可以买 VGC")],
                    now=NOW)["method"]
    res = CD.search({"node": "gift-card"}, None, mkb=mkb, now=NOW)
    c = G.ctx_of(res, "礼品卡有什么玩法")
    r1, r2, rr, rq = M.ref(m1), M.ref(m2), M.ref(risky), M.ref(quiet)
    assert G.problem(res["answer"], c) is None, res["answer"]
    bad = {
        f"结论:有方法。\n发生了什么:〔{r1}〕CT 用 Triangle 买礼品卡:还能用,去店里办。\n要你做什么:看看。": "已失效",
        f"结论:有方法。\n发生了什么:〔{r2}〕CT 买 Visa 礼品卡刷开卡消费,有效。\n要你做什么:看看。": "对话日期",
        f"结论:有方法。\n发生了什么:〔{rr}〕Shoppers 刷礼卡:11月18日有人说有效。\n要你做什么:看看。": "风险",
        f"结论:有方法。\n发生了什么:〔{rq}〕Dollarama 买 VGC:7月23日有人说有效。\n要你做什么:看看。": f"〔{rq}〕",
        f"结论:有方法。\n发生了什么:〔{rq}〕Dollarama 买 VGC:7月23日有人提到。\n要你做什么:看看。": "待复核",
        f"结论:有方法。\n发生了什么:〔M999〕神秘玩法:11月18日有人说有效。\n要你做什么:看看。": "不在这次查到",
        f"结论:有方法。\n发生了什么:〔{r1}〕CT 用 Triangle 买礼品卡:11月18日有人提到。\n要你做什么:看看。": "明说已失效",
        f"结论:有方法。\n发生了什么:〔{r2}〕CT 买 Visa 礼品卡刷开卡消费:11月15日有人说有效,能赚 $500。\n要你做什么:看看。": "$500",
    }
    for text, why in bad.items():
        got = G.problem(text, c)
        assert got and why in got, (text, got)
    only_dead = CD.search({"method": r1}, None, mkb=mkb, now=NOW)
    got = G.problem("结论:这个方法还能用。\n发生了什么:照着做就行。\n要你做什么:去店里办。",
                    G.ctx_of(only_dead, "Canadian Tire 礼品卡那个方法还能用吗"))
    assert got, "unnumbered encouragement must be blocked when only dead methods were found"


def test_dead_method_detail_quotes_own_text_without_tripping_gate(mkb):
    # Fails if: on dead-method drill-down, stored text quoted from the library is treated as encouragement and the code answer fails its own gate -> the fallback is equally broken
    m = mkb.put(method(what="店里可以用积分买礼品卡", steps=["可以用积分买礼品卡", "回家激活"], gain=""),
                [src(1, NOW - 9 * D, "works", "刚做成了一次"), src(2, NOW - 2 * D, "dead", "已经不行了,别去了")], now=NOW)["method"]
    res = CD.search({"method": M.ref(m)}, None, mkb=mkb, now=NOW)
    ans = res["answer"]
    assert "是什么:店里可以用积分买礼品卡" in ans and "①可以用积分买礼品卡" in ans
    assert G.problem(ans, G.ctx_of(res, "Canadian Tire 礼品卡那个方法还能用吗")) is None, ans
    assert G.problem(ans.replace("要你做什么:这个方法已经失效了,别照着做", "要你做什么:还可以用,去店里办"),
                     G.ctx_of(res, "Canadian Tire 礼品卡那个方法还能用吗"))


def test_is_deals_params_and_followups_for_methods():
    # Fails if: method questions skip the deals gate (Elsa answers from memory) / "M3 MacBook" treated as a method drill-down / follow-up "the second one" not resolved to a method id
    assert G.is_deals("MS 怎么刷消费") and G.is_deals("积分转点有什么玩法") and not G.is_deals("Mia 的学习方法")
    thread = "Alex: 礼品卡怎么刷\nGideon: 结论:有 2 个\n①〔M3〕A\n②〔M5〕B"
    assert G.is_deals("M5 怎么做", thread) and not G.is_deals("M3 MacBook 好用吗")
    assert G.params_for("M5 详细步骤", thread) == {"method": "M5"}
    assert G.params_for("第二个怎么弄", thread) == {"method": "M5"}
    assert G.last_cites(thread) == ["M3", "M5"] and G.last_refs(thread) == []
    assert G.params_for("〔M7〕呢") == {"method": "M7"}


# ---------------------------------------------------------------- deals.search routing / executor

def test_connector_routes_and_falls_back_to_offer_library(mkb, monkeypatch):
    # Fails if: method questions query the offer store / no fallback to the offer store when those method nodes are empty (a Rogers question blocked by "not in library") / drill-down ignores M ids
    kb = K.KB(mkb.pg)
    kb.put({"node": "telecom/rogers", "merchant": "Rogers", "title": "Rogers 挽留套餐", "reward": "月费 $45", "end_day": "2026-11-30",
            "regions": ["CA"]}, {"url": "https://forums.redflagdeals.com/rogers-1", "kind": "forum", "posted_at": (NOW - D).isoformat()},
           now=NOW)
    res = CD.search({"query": "Rogers retention 怎么弄"}, None, kb=kb, mkb=mkb, now=NOW)
    assert res.get("lib") != "methods" and res["offers"][0]["title"] == "Rogers 挽留套餐"
    m = mkb.put(method(node="retention/rogers", title="打 Rogers 挽留部门要 retention", what="打电话说要转网"),
                [src(41, NOW - 3 * D, "works", "要到了 $45 的套餐")], now=NOW)["method"]
    res = CD.search({"query": "Rogers retention 怎么弄"}, None, kb=kb, mkb=mkb, now=NOW)
    assert res["lib"] == "methods" and res["methods"][0]["ref"] == M.ref(m) and res["qtype"] == "method"
    assert CD.search({"query": "Rogers iPhone offer"}, None, kb=kb, mkb=mkb, now=NOW).get("lib") != "methods"
    # method word + channel name (no topic word): no offer-catalog match -> method library; offer match (Amex sign-up) -> offer store
    assert CD.search({"query": "Chexy 有什么技巧"}, None, kb=kb, mkb=mkb, now=NOW).get("lib") == "methods"
    assert CD.search({"query": "Amex 有什么技巧"}, None, kb=kb, mkb=mkb, now=NOW).get("lib") != "methods"
    assert CD.search({"node": "retention/rogers"}, None, kb=kb, mkb=mkb, now=NOW)["methods"][0]["ref"] == M.ref(m)
    assert CD.search({"method": M.ref(m)}, None, kb=kb, mkb=mkb, now=NOW)["detail"]["steps"]["1"]["text"] == "去 Canadian Tire 门店"
    with pytest.raises(BeforeEffectError):
        CD.search({"method": "M99999"}, None, kb=kb, mkb=mkb, now=NOW)


def test_capability_accepts_method_param_via_executor(mkb, tmp_path, monkeypatch):
    # Fails if: capabilities.toml does not register the method param (executor rejects {"method": "M3"} from params_for)
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    kb = K.KB(mkb.pg)
    monkeypatch.setattr(K, "default_kb", lambda: kb)
    m = mkb.put(method(), [src(1, NOW - 3 * D, "works", "刚做成了一次")], now=NOW)["method"]
    ex = Executor(CFG.load(ROOT / "config"), Store(tmp_path / "g.db"), lock_dir=tmp_path / "l", now=lambda: NOW)
    out = ex.execute("deals.search", {"method": M.ref(m)}, principal_kind="cli", principal_id="alex")
    assert out.status == "succeeded" and out.receipt.result["detail"]["ref"] == M.ref(m)
    out = ex.execute("deals.search", {"query": "Canadian Tire 礼品卡怎么刷"}, principal_kind="cli", principal_id="alex")
    assert out.status == "succeeded" and out.receipt.result["lib"] == "methods" and "11月17日有人说有效" in out.receipt.result["answer"]


def test_empty_and_unrouted_answers_say_not_collected(mkb):
    # Fails if: an empty library / no catalog match is phrased as if the method exists; code answer fails its own output gate
    for p, q in (({"query": "撸毛有什么技巧"}, "撸毛有什么技巧"), ({"node": "points-transfer"}, "积分转点有什么玩法")):
        res = CD.search(p, None, mkb=mkb, now=NOW)
        assert res["lib"] == "methods" and "没" in res["answer"].splitlines()[0]
        assert G.problem(res["answer"], G.ctx_of(res, q)) is None and plainout.problem(res["answer"]) is None, res["answer"]
    assert G.problem("结论:积分转点有个好玩法。\n发生了什么:Amex 转 Aeroplan 1:1。\n要你做什么:去转。",
                     G.ctx_of(CD.search({"node": "points-transfer"}, None, mkb=mkb, now=NOW), "积分转点有什么玩法"))


# ---------------------------------------------------------------- ops entry

def test_kbctl_sweep_includes_methods_and_methodctl(mkb, tmp_path):
    # Fails if: daily sweep (deals-kb-sweep) skips the method library / methodctl add / show / search broken / bad input exits 0
    kb = K.KB(mkb.pg)
    m = mkb.put(method(title="很久没人提的玩法"), [src(1, NOW - 100 * D, "works")], now=NOW - 95 * D)["method"]
    out = io.StringIO()
    assert KC.main(["sweep"], kb=kb, now=NOW, out=out) == 0
    r = json.loads(out.getvalue())["methods"]
    assert r["ready"] and r["changed"][0]["ref"] == M.ref(m) and mkb.method(m["id"])["status"] == "review"
    f = tmp_path / "m.json"
    f.write_text(json.dumps({"method": method(title="新玩法"), "sources": [src(5, NOW - 2 * D, "works", "又成了一次")]},
                            ensure_ascii=False), encoding="utf-8")
    out = io.StringIO()
    assert MC.main(["add", "--json", str(f)], mkb=mkb, now=NOW, out=out) == 0
    ref = json.loads(out.getvalue())["ref"]
    out = io.StringIO()
    assert MC.main(["show", ref], mkb=mkb, now=NOW, out=out) == 0 and "又成了一次" in out.getvalue()
    out = io.StringIO()
    assert MC.main(["search", "--query", "Canadian Tire 礼品卡怎么刷"], mkb=mkb, now=NOW, out=out) == 0 and ref in out.getvalue()
    f.write_text(json.dumps({"method": method(node="nope/x"), "sources": [src(6)]}), encoding="utf-8")
    assert MC.main(["add", "--json", str(f)], mkb=mkb, now=NOW, out=io.StringIO()) == 1
    assert MC.main(["show", "O12"], mkb=mkb, now=NOW, out=io.StringIO()) == 1


def test_methods_tables_follow_grants(pgdb):
    # Fails if: migration does not grant gideon_rw write / grants delete (no row deletes) / gideon_ro can write
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    rw, ro = c.pg("gideon_rw", name), c.pg("gideon_ro", name)
    mk = M.MethodKB(rw)
    m = mk.put(method(), [src(1)], now=NOW)["method"]
    with pytest.raises(BD.DbError):
        rw.run(f"DELETE FROM gideon.deals_method_source WHERE method_id = {m['id']};")
    with pytest.raises(BD.DbError):
        ro.run("UPDATE gideon.deals_method SET title = 'x';")
    assert M.MethodKB(ro).method(m["id"])["title"] == m["title"]


def test_render_line_status_words_match_status_problem():
    # Fails if: each status row in the code answer disagrees with the inline criteria (own answer rejected by own gate)
    for st, why in (("active", "11月15日有人说有效"), ("risky", "11月18日有人说被封号,有风险"),
                    ("review", "最近一次有人提是7月1日,超过 90 天没人提,待复核"), ("dead", "11月18日有人说已失效")):
        v = {"ref": "M1", "lib": "method", "title": "玩法", "status": st, "status_reason": why, "trust": "中",
             "status_day": "2026-11-15" if st == "active" else "2026-11-18", "first_day": "2026-11-01",
             "ok_day": "2026-11-15" if st == "active" else None}
        v["status_note"] = M.status_note(v)
        ln = MA._line(v, 0)
        assert MA.status_problem(ln, v) is None, (st, ln)
        assert MA.status_problem("〔M1〕玩法。", v), st


# ---------------------------------------------------------------- review regressions (1), one lock per fix

def test_put_guards_from_review_round1(mkb, monkeypatch):
    # Fails if: explicit key merges another channel / a later "mention" in the same post erases dead feedback / same-time same-post works vs dead depends on input order /
    # sources over the cap dropped silently / persistent version conflict reported as unknown outcome / supersede cycles / U+2028 or NUL stored and breaks JSON read-back
    m = mkb.put(method(key="k-1"), [src(1, NOW - 5 * D, "dead", "不行了")], now=NOW)["method"]
    with pytest.raises(K.KBError):
        mkb.put(method(key="k-1", node="gift-card/dollarama"), [src(2)], now=NOW)
    r = mkb.put(method(key="k-1"), [{**src(1, NOW - 5 * D, "mention"), "fetched_at": NOW.isoformat()}], now=NOW)
    assert mkb.method(m["id"])["status"] == "dead" and mkb.sources([m["id"]])[0]["verdict"] == "dead", r
    a = mkb.put(method(key="k-2", title="同一楼两种说法"), [src(3, NOW - 2 * D, "works"), src(3, NOW - 2 * D, "dead")], now=NOW)["method"]
    b = mkb.put(method(key="k-3", title="同一楼两种说法"), [src(3, NOW - 2 * D, "dead"), src(3, NOW - 2 * D, "works")], now=NOW)["method"]
    assert a["status"] == b["status"] == "dead"
    with pytest.raises(K.KBError):
        mkb.put(method(title="很多来源"), [src(i) for i in range(M.SOURCES_MAX + 1)], now=NOW)
    weird = mkb.put(method(key="k x", title="行 分隔\x00符", field_src={"what": "https://x y"}),
                    [src(9, kind="forum")], now=NOW)["method"]
    assert " " not in weird["key"] and mkb.method(weird["id"])["title"] == "行 分隔符"
    with pytest.raises(K.KBError):
        mkb.put(method(title="怪 kind"), [{**src(10), "kind": "论坛 "}], now=NOW)
    monkeypatch.setattr(mkb, "_update", lambda *x, **k: None)
    with pytest.raises(M.WriteConflict):
        mkb.put(method(key="k-1"), [src(11)], now=NOW)
    monkeypatch.undo()
    mkb.supersede(a["id"], b["id"], now=NOW)
    with pytest.raises(K.KBError):
        mkb.supersede(b["id"], a["id"], now=NOW)
    r = mkb.put(method(title=""), [src(12, NOW - D, "works", "又能用了")], method_id=a["id"], now=NOW)   # writes follow superseded_by to the new entry
    assert r["method"]["id"] == b["id"] and r["method"]["title"] == "同一楼两种说法"


def test_field_times_are_per_field_and_equal_values_bump_time(mkb):
    # Fails if: every field timestamped by the newest segment of the batch (an old post's value overrides a newer one via a new mention) / equal values do not advance time (a late older claim reverts it)
    m = mkb.put(method(gain="5% CT Money"), [src(1, NOW - 3 * D, "works")], now=NOW)["method"]
    old_gain = method(gain="4% CT Money", field_at={"gain": (NOW - 9 * D).isoformat()})
    mkb.put(old_gain, [src(2, NOW - D, "mention")], method_id=m["id"], now=NOW)
    assert mkb.method(m["id"])["gain"] == "5% CT Money"
    mkb.put(method(gain="5% CT Money"), [src(3, NOW - 0.5 * D)], method_id=m["id"], now=NOW)
    mkb.put(method(gain="4% CT Money", field_at={"gain": (NOW - 2 * D).isoformat()}), [src(4, NOW - 2 * D)], method_id=m["id"], now=NOW)
    assert mkb.method(m["id"])["gain"] == "5% CT Money"


def test_gate_round1_fixes(mkb):
    # Fails if: an offer's dead row "but someone says it works" bypasses the encouragement check via a method-library phrase / risky written as "no ban risk" passes / mention-only written as "someone says it works" passes /
    # asked [M3] but answered another / pending-review drill-down detail written as dead / status dates after list truncation treated as invented
    from tests.test_deals_gate import RES, ctx as offer_ctx
    assert G.problem("结论:有。\n发生了什么:〔O7〕黑五 iPhone 15 半价:11月15日已过期,但有人说有效。\n要你做什么:看看。", offer_ctx(RES))
    risky = mkb.put(method(title="Shoppers 刷礼卡", node="gift-card/shoppers"),
                    [src(21, NOW - 4 * D, "works", "又刷了一次"), src(22, NOW - 2 * D, "ban", "账户被关了")], now=NOW)["method"]
    talk = mkb.put(method(title="只有人提到的玩法", node="gift-card/staples"), [src(31, NOW - 3 * D), src(32, NOW - 2 * D)], now=NOW)["method"]
    res = CD.search({"node": "gift-card"}, None, mkb=mkb, now=NOW)
    c = G.ctx_of(res, "礼品卡有什么玩法")
    rr, rt = M.ref(risky), M.ref(talk)
    got = G.problem(f"结论:有。\n发生了什么:〔{rr}〕Shoppers 刷礼卡:11月18日有人说被封号,没有风险。\n要你做什么:看看。\n细节:〔{rr}〕{CT}/22", c)
    assert got and "风险" in got, got
    assert G.problem(f"结论:有。\n发生了什么:〔{rt}〕只有人提到的玩法:11月18日有人说有效。\n要你做什么:看看。", c)
    assert G.problem(f"结论:有。\n发生了什么:〔{rt}〕只有人提到的玩法:11月18日有人提到。\n要你做什么:看看。\n细节:〔{rt}〕{CT}/32",
                     c) is None
    thread = f"Gideon: 结论:有\n①〔{rr}〕A\n②〔{rt}〕B"
    det = CD.search({"method": rt}, None, mkb=mkb, now=NOW)
    assert G.problem(det["answer"], G.ctx_of(det, f"{rr} 怎么做", thread))
    quiet = mkb.put(method(title="很久没人提", node="gift-card/staples"), [src(41, NOW - 200 * D, "works", "可以")], now=NOW)["method"]
    qa = CD.search({"method": M.ref(quiet)}, None, mkb=mkb, now=NOW)["answer"]
    assert "待复核,原帖" in qa and "已失效,原帖" not in qa
    many = mkb.put(method(title="反馈后又有很多人提", node="gift-card/staples"),
                   [src(51, NOW - 10 * D, "works", "做成了"), *[src(52 + i, NOW - (5 - i) * D) for i in range(4)]], now=NOW)["method"]
    res = CD.search({"node": "gift-card/staples"}, None, mkb=mkb, now=NOW)
    line = next(ln for ln in res["answer"].splitlines() if f"〔{M.ref(many)}〕" in ln)
    assert "11月10日有人说有效" in line and G.problem(res["answer"], G.ctx_of(res, "Staples 礼品卡有什么玩法")) is None, res["answer"]


def test_route_and_connector_round1_fixes(mkb, monkeypatch):
    # Fails if: topic matched but the named channel is in another topic -> only the other topic queried / offer phrasing blocked by the method library / no method table breaks questions hitting both stores /
    # bad catalog type raises AttributeError / an oversized result gets its answer truncated by the gateway
    cat = M.load()
    assert {n.topic for n in cat.route("用 Amex 买礼卡刷返现")} == {"gift-card"}
    kb = K.KB(mkb.pg)
    kb.put({"node": "cashback/other", "merchant": "Shoppers", "title": "Shoppers 礼品卡 20 倍积分", "reward": "20 倍 PC Optimum",
            "end_day": "2026-11-30", "regions": ["CA"]}, {"url": "https://forums.redflagdeals.com/shoppers-1", "kind": "forum",
                                                         "posted_at": (NOW - D).isoformat()}, now=NOW)
    mkb.put(method(title="Shoppers 刷礼卡", node="gift-card/shoppers"), [src(1, NOW - 3 * D, "works", "又刷了一次")], now=NOW)
    assert CD.search({"query": "Shoppers 礼品卡现在有什么优惠"}, None, kb=kb, mkb=mkb, now=NOW).get("lib") != "methods"
    assert CD.search({"query": "Shoppers 礼品卡怎么刷"}, None, kb=kb, mkb=mkb, now=NOW).get("lib") == "methods"

    def boom(**kw):
        raise BD.SqlError('relation "gideon.deals_method" does not exist')
    monkeypatch.setattr(mkb, "search", boom)
    assert CD.search({"query": "Shoppers 礼品卡怎么刷"}, None, kb=kb, mkb=mkb, now=NOW).get("lib") != "methods"
    with pytest.raises(BeforeEffectError):
        CD.search({"method": "M1"}, None, kb=kb, mkb=mkb, now=NOW)
    monkeypatch.undo()
    p = ROOT / "config" / "deals_methods.toml"
    bad = p.read_text(encoding="utf-8").replace("[ask]\n", "ask = \"x\"\n[askx]\n", 1)
    f = ROOT / "tests" / ".tmp_bad_methods.toml"
    try:
        f.write_text(bad, encoding="utf-8")
        with pytest.raises(M.MethodCatalogError):
            M.load(f)
    finally:
        f.unlink(missing_ok=True)
    big = {"lib": "methods", "methods": [{"ref": f"M{i}", "sources": [{"evidence": "x" * 300}] * 3, "evidence": "y" * 900}
                                         for i in range(12)], "detail": {"sources": [{"evidence": "z" * 300}] * 12}}
    M.fit(big, 6000)
    assert len(json.dumps(big, ensure_ascii=False)) <= 6000 and len(big["methods"]) == 12


def test_methodctl_round1_fixes(mkb, tmp_path):
    # Fails if: an add whose method_id is also in supersedes writes sources before discovering it would supersede itself
    m = mkb.put(method(), [src(1)], now=NOW)["method"]
    f = tmp_path / "m.json"
    f.write_text(json.dumps({"method": method(), "sources": [src(2)], "method_id": M.ref(m), "supersedes": [M.ref(m)]},
                            ensure_ascii=False), encoding="utf-8")
    assert MC.main(["add", "--json", str(f)], mkb=mkb, now=NOW, out=io.StringIO()) == 1
    assert len(mkb.sources([m["id"]])) == 1


# ---------------------------------------------------------------- review regressions (2)

def test_round2_store_fixes(mkb):
    # Fails if: writes by key into an already-superseded entry / truncated keys merge two methods / same-post "dead then mention" depends on input order /
    # multi-topic topic-level questions query only one topic / method=3 rejected / adding a few steps overwrites all stored steps
    a = mkb.put(method(key="r2-a"), [src(1, NOW - 5 * D, "works", "做成了")], now=NOW)["method"]
    b = mkb.put(method(key="r2-b", title="新版"), [src(2, NOW - 4 * D, "works", "也做成了")], now=NOW)["method"]
    mkb.supersede(a["id"], b["id"], now=NOW)
    r = mkb.put(method(key="r2-a"), [src(3, NOW - D, "dead", "不行了")], now=NOW)
    assert r["method"]["id"] == b["id"] and mkb.method(b["id"])["status"] == "dead"
    long1, long2 = "k" * 400 + "1", "k" * 400 + "2"
    x = mkb.put(method(key=long1, title="长 key 一"), [src(4)], now=NOW)["method"]
    y = mkb.put(method(key=long2, title="长 key 二"), [src(5)], now=NOW)["method"]
    assert x["id"] != y["id"]
    d1 = mkb.put(method(key="r2-d1"), [src(6, NOW - 3 * D, "dead", "失效了"), src(6, NOW - D, "mention")], now=NOW)["method"]
    d2 = mkb.put(method(key="r2-d2"), [src(6, NOW - D, "mention"), src(6, NOW - 3 * D, "dead", "失效了")], now=NOW)["method"]
    assert d1["status"] == d2["status"] == "dead"
    assert {n.topic for n in M.load().route("Canadian Tire 礼品卡和积分转点分别有什么技巧")} == {"gift-card", "points-transfer"}
    assert mkb.search(method="3", now=NOW)["detail"]["ref"] == "M3"
    s = mkb.put(method(key="r2-s"), [src(7)], now=NOW)["method"]
    mkb.put({"node": s["node"], "steps": ["最后还要拍照留底"], "steps_mode": "append"}, [src(8, NOW - D)], method_id=s["id"], now=NOW)
    assert mkb.method(s["id"])["steps"] == method()["steps"] + ["最后还要拍照留底"]


def test_round2_gate_and_answer_fixes(mkb):
    # Fails if: "just follow it" passes when only dead methods remain / answer treats the display cap as a count / drill-down on a superseded entry says "quiet for a long time"
    m = mkb.put(method(key="r2-g"), [src(1, NOW - 9 * D, "works", "做成了"), src(2, NOW - 2 * D, "dead", "不行了")], now=NOW)["method"]
    det = CD.search({"method": M.ref(m)}, None, mkb=mkb, now=NOW)
    bad = det["answer"].replace("要你做什么:这个方法已经失效了,别照着做;想看现在有效的,问我这个渠道现在有什么方法。", "要你做什么:照着做就行。")
    assert bad != det["answer"] and G.problem(bad, G.ctx_of(det, "Canadian Tire 礼品卡那个方法还能用吗"))
    for i in range(M.VALID_SHOW + 1):
        mkb.put(method(key=f"r2-many-{i}", title=f"玩法{i}", node="gift-card/staples"), [src(100 + i, NOW - D, "works", "做成了")], now=NOW)
    res = CD.search({"node": "gift-card/staples"}, None, mkb=mkb, now=NOW)
    assert f"现在有 {M.VALID_SHOW + 1} 个有效的方法" in res["answer"] and len(res["methods"]) == M.VALID_SHOW
    n = mkb.put(method(key="r2-new", title="接替的"), [src(300, NOW - D, "works", "做成了")], now=NOW)["method"]
    mkb.supersede(m["id"], n["id"], now=NOW)
    sup = CD.search({"method": M.ref(m)}, None, mkb=mkb, now=NOW)["answer"]
    assert "被新的方法取代" in sup and "很久没人提" not in sup


def test_round2_ops_fixes(mkb, monkeypatch, tmp_path):
    # Fails if: a method-library review error loses the offer half of the receipt / add without method_id merges by key into the entry it supersedes and errors only after writing /
    # other method-library SQL errors treated as missing table and answered as "not in the offer store"
    kb = K.KB(mkb.pg)
    monkeypatch.setattr(M.MethodKB, "sweep", lambda self, **k: (_ for _ in ()).throw(BD.SqlError("超时")))
    out = io.StringIO()
    assert KC.main(["sweep"], kb=kb, now=NOW, out=out) == 1
    r = json.loads(out.getvalue())
    assert "checked" in r and r["methods"]["error"]
    monkeypatch.undo()
    m = mkb.put(method(key="r2-ops"), [src(1)], now=NOW)["method"]
    f = tmp_path / "m.json"
    f.write_text(json.dumps({"method": method(key="r2-ops"), "sources": [src(2)], "supersedes": [M.ref(m)]}, ensure_ascii=False),
                 encoding="utf-8")
    assert MC.main(["add", "--json", str(f)], mkb=mkb, now=NOW, out=io.StringIO()) == 1 and len(mkb.sources([m["id"]])) == 1
    monkeypatch.setattr(mkb, "search", lambda **k: (_ for _ in ()).throw(BD.SqlError("canceling statement due to statement timeout")))
    with pytest.raises(BeforeEffectError):
        CD.search({"query": "Shoppers 礼品卡怎么刷"}, None, kb=kb, mkb=mkb, now=NOW)


def test_round3_fit_cut_supersedes_list_and_ask_words(mkb, tmp_path):
    # Fails if: trimming cuts inside an amount ("$1000" -> "$100" becomes quoted evidence) / supersedes given as a string is iterated per character as ids / the question is used as the search query
    assert M._cut("先买 $1000 礼品卡再刷", 7) == "先买…" and "$100" not in M._cut("先买 $1000 礼品卡再刷", 7)
    m = mkb.put(method(), [src(1)], now=NOW)["method"]
    f = tmp_path / "m.json"
    f.write_text(json.dumps({"method": method(title="新"), "sources": [src(2)], "supersedes": "12"}, ensure_ascii=False), encoding="utf-8")
    assert MC.main(["add", "--json", str(f)], mkb=mkb, now=NOW, out=io.StringIO()) == 1 and mkb.method(m["id"])["status"] != "superseded"
    assert M.query_terms("Rogers retention 怎么要", M.load()) == []


def test_round4_fixes(mkb):
    # Fails if: "not in library + just follow it" passes on an empty result / "just do it" passes when only dead methods remain / cut in the middle of an amount like "$200k" /
    # "gift card $20 back" and "gift card 20% back" merged into one / step additions over the cap drop dead feedback from the same write
    empty = CD.search({"node": "points-transfer"}, None, mkb=mkb, now=NOW)
    assert G.problem("结论:方法库没收录这类玩法。\n发生了什么:先买礼品卡再交账单,照着做就行。\n要你做什么:不用你做。",
                     G.ctx_of(empty, "积分转点有什么玩法"))
    dead = mkb.put(method(key="r4-d"), [src(1, NOW - 9 * D, "works", "做成了"), src(2, NOW - 2 * D, "dead", "不行了")], now=NOW)["method"]
    det = CD.search({"method": M.ref(dead)}, None, mkb=mkb, now=NOW)
    bad = det["answer"].replace("要你做什么:这个方法已经失效了,别照着做;想看现在有效的,问我这个渠道现在有什么方法。", "要你做什么:直接刷就行。")
    assert bad != det["answer"] and G.problem(bad, G.ctx_of(det, "Canadian Tire 礼品卡那个方法还能用吗"))
    assert "$20" not in M._cut("返现 $20 万积分封顶", 7)
    assert M.method_key("gift-card/staples", "礼卡返 $20") != M.method_key("gift-card/staples", "礼卡返 20%")
    full = mkb.put(method(key="r4-full", steps=[f"第{i}步做法" for i in range(M.STEPS_MAX)]), [src(3, NOW - 5 * D, "works", "做成了")],
                   now=NOW)["method"]
    r = mkb.put({"node": full["node"], "steps": ["再多一步"], "steps_mode": "append"}, [src(4, NOW - D, "dead", "被砍了")],
                method_id=full["id"], now=NOW)
    assert r["method"]["status"] == "dead" and len(r["method"]["steps"]) == M.STEPS_MAX
