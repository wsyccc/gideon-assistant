# -*- coding: utf-8 -*-
"""Exhaust-before-answering checks (gateway/exhaust.py): pure functions, no DB, no network.

Questions, replies and gap texts are Chinese by design (they mirror family conversations)."""
from __future__ import annotations

import json
from datetime import datetime

from gideon.gateway import exhaust as EXH

Q = "明天老师是不是要求穿特殊服装啊 是不是强制的要求呢"


def _file(path):
    return {"capability": EXH.FILE_TOOL, "args": json.dumps({"path": path}), "status": "ok"}


def c(cap, query=None, status="succeeded"):
    return {"capability": cap, "args": json.dumps({"query": query} if query else {}), "status": status}


def test_unsure_phrases_from_real_reply():
    # fails if: a real "not confirmed / check with the school" reply isn't detected, or a confident answer is flagged
    assert EXH.is_unsure("是否必须穿特殊服装还没查清楚,建议向学校确认。")
    for t in ("这个我不确定", "我不知道", "最好问一下老师", "以学校通知为准", "无法确认"):
        assert EXH.is_unsure(t), t
    assert not EXH.is_unsure("不强制。据 11-09 Klasso Ms. Morgan:invited = 鼓励自愿。")


def test_missing_lists_unsearched_sources_and_keyword_quality():
    # fails if: unchecked sources / missing English keywords / a single phrasing aren't named
    m = EXH.missing(Q, [c("school.klasso_search", "特殊服装")], school=True)
    assert any("EXS" in x for x in m) and any("学校内容缓存" in x for x in m) and any("家庭日历" in x for x in m)
    assert not any("Klasso" in x for x in m)
    assert any("英文" in x for x in m) and any("两种" in x for x in m)
    full = [c("school.klasso_search", "Hero Day"), c("school.exs_search", "dress up"), c("school.cache_search", "costume"),
            c("calendar.events")]
    assert EXH.missing(Q, full, school=True) == []


def test_pre_covered_and_rejected_calls():
    # fails if: a cache the bot already checked is still demanded, or calls rejected for invalid args count as checked
    calls = [c("school.klasso_search", "Hero Day"), c("school.exs_search", "dress up"), c("calendar.events"),
             c("school.cache_search", "x", status="rejected")]
    assert EXH.missing(Q, calls, school=True, pre_covered=("cache",)) == []
    assert any("学校内容缓存" in x for x in EXH.missing(Q, calls, school=True))


def test_non_school_needs_at_least_one_tool():
    # fails if: an unrecognized-domain question passes with no tool called, or a recognized domain (home devices) is bounced after calling its tool
    assert EXH.missing("这个周末去哪玩好", [], school=False) == ["一个工具都没调过"]
    assert EXH.missing("这个周末去哪玩好", [c("web.search", "x")], school=False) == []
    assert EXH.missing("家里温度多少", [c("ha.entity_state")], school=False) == []


def test_keywords_and_tools_to_add():
    # fails if: the bounce gives no English keyword suggestions / doesn't add missing tools
    kw = EXH.suggest_keywords(Q)
    assert "dress up" in kw and "costume" in kw and "invited" in kw
    assert "Hero Day" in EXH.suggest_keywords("Hero Day 要穿什么")
    assert set(EXH.tools_to_add(EXH.missing(Q, [], school=True))) == {
        "school.klasso_search", "school.exs_search", "school.cache_search", "calendar.events"}


def test_date_line_tomorrow_is_friday_hero_day():
    # fails if: "tomorrow" is off by one day (a real reply called tomorrow's Hero Day "today")
    line = EXH.date_line(datetime(2026, 11, 12, 20, 5))
    assert "今天 2026-11-12 星期四" in line and "明天 2026-11-13 星期五" in line


def test_searched_summary():
    # fails if: the fallback "what I checked" list misses / duplicates entries or includes unrelated capabilities
    # (gideon_list_all_capabilities is not a data source; ha.presence is a registered source, "who is home")
    s = EXH.searched_summary([c("school.klasso_search", "Hero Day"), c("calendar.events"), c("gideon_list_all_capabilities"),
                              c("school.klasso_search", "Hero Day")])
    assert s == "Klasso 老师消息「Hero Day」、家庭日历"


def test_asking_for_material_counts_as_unsure():
    # replay: the system bot replied "please send me the original alert about 248 and when it happened" = pushing work back to the owner;
    # if that doesn't count as unsure there's no bounce / escalation (same rule for Elsa) -> removing ASK_RE fails
    real = "要你做什么:请把那条关于 248 的原始告警内容和发生时间发给我。"
    assert EXH.is_unsure(real) and EXH.asks_material(real)
    for t in ("请提供一下告警的截图", "麻烦你发一下日志", "你把截图发过来我再看", "发我告警原文",
              "输入 netstat -ano 回车,把结果截图发我,我帮你锁定", "截图发我"):        # wording seen in a real test run
        assert EXH.asks_material(t), t
    # normal answers / confirmation questions are not requests for materials
    for t in ("248 是你的电脑「我的电脑」,在跑 ExpressVPN 测速", "要我设成几点的提醒?", "请告诉我要不要现在重启"):
        assert not EXH.asks_material(t), t


# ---------------------------------------------------------------- per-domain exhaustion (config/answer_sources.toml)
#: Real question shapes from 5 non-school domains
DOMAIN_CASES = (
    ("特斯拉现在在哪充电,充到多少了", "tesla", {"ha.find_entities", "ha.entity_state"}),
    ("我那个 Sony 耳机卖了吗", "idle", {"idle.list"}),
    ("248 那台电脑是什么设备,为什么一直连外网", "hosts", {"netsec.status", "hosts.reachability", "home.overview"}),
    ("这个月定投一共投了多少", "invest", {"invest.trades"}),
    ("卧室空调现在开着吗", "ha", {"ha.find_entities", "ha.entity_state", "ha.presence"}),
)


def test_domain_questions_name_their_tools_until_one_is_called():
    # fails if: a non-school domain passes with only unrelated tools; the bounce doesn't name / add the domain tools; or it bounces after the domain tool was called
    for q, dom, caps in DOMAIN_CASES:
        assert dom in [d.id for d in EXH.domains_for(q)], q
        gaps = EXH.missing(q, [c("web.search", "x")], school=False)
        assert gaps and set(EXH.tools_to_add(gaps)) == caps, (q, gaps)
        assert all(cap.replace(".", "__") in EXH.retry_text(q, gaps) for cap in caps)
        assert EXH.missing(q, [c(sorted(caps)[0])], school=False) == [], q
        assert set(EXH.seed_caps(q)) == caps


def test_category_names_domain_and_evidence_file_counts():
    # fails if: the root notification category (tesla.charge) doesn't resolve a domain -> keyword-less questions ("what about now") degrade to "any tool";
    # or reading the notification evidence file (with a file tool) doesn't count -> pointless bounce
    gaps = EXH.missing("现在呢", [c("web.search", "x")], school=False, category="tesla.charge")
    assert set(EXH.tools_to_add(gaps)) == {"ha.find_entities", "ha.entity_state"}
    ev_path = "~/.local/state/gideon/tesla-charge/state.json"
    ok = [_file(ev_path)]
    assert EXH.missing("现在呢", ok, school=False, category="tesla.charge", files=(ev_path,)) == []
    assert EXH.missing("现在呢", ok, school=False, category="tesla.charge", files=None) != []      # no file tool
    # reading a different allowlisted file (audit latest.json) must not count as checking Tesla
    other = [_file("~/services/home-network-monitor/latest.json")]
    assert EXH.missing("现在呢", other, school=False, category="tesla.charge", files=(ev_path,)) != []
    assert EXH.category_caps("tesla.charge") == ("ha.find_entities", "ha.entity_state")
    assert set(EXH.category_caps("klasso")) >= {"school.klasso_search", "calendar.events"} and EXH.category_caps("") == ()


def test_unknown_question_seeds_nothing_and_school_keeps_old_rules():
    # fails if: unrecognized questions still search Klasso (e.g. "which card was charged"), or school is resolved from keywords
    assert EXH.seed_caps("扣了哪张卡多少钱") == ()
    assert EXH.seed_caps("明天上课吗") == ()                      # school only via the bot's school flag / school notification categories
    assert EXH.seed_caps("明天上课吗", school=True) == EXH.SEARCH_CAPS
    assert [s[2] for s in EXH.SCHOOL_SOURCES] == ["school.klasso_search", "school.exs_search", "school.cache_search", "calendar.events"]


def test_registered_sources_are_enabled_read_capabilities():
    # fails if: config/answer_sources.toml registers a nonexistent / disabled / write capability -- the bounce would name a tool the model can't call
    from gideon.config import load
    reg = load(check_handlers=False)
    ok = {x.id for x in reg.capabilities if x.enabled and x.kind == "read"}
    for d in EXH.load_domains():
        assert d.need in ("all", "any") and d.sources, d.id
        for _, _, cap in d.sources:
            assert cap in ok, (d.id, cap)


def test_asking_where_he_saw_it_is_pushing_back_and_device_file_counts():
    # fails if (replay): "tell me where you saw .248" isn't push-back -> sent to the owner without escalation;
    # or reading the device-name file (network domain files) still counts as not checking the network domain -> pointless bounce
    assert EXH.pushes_back("要你做什么:告诉我你是在哪看到 .248 的(路由器后台?某条提醒?)")
    assert not EXH.pushes_back("告诉我一声就行")
    ok = [_file("~/services/home-network-monitor/state/devices.json")]
    q = "248 那台电脑是什么设备"
    assert EXH.missing(q, ok, school=False, files=()) == [] and EXH.missing(q, ok, school=False) != []
    assert EXH.missing(q, [_file("~/.local/state/gideon/swscan/fleet.json")], school=False, files=()) != []
    assert any(f.endswith("state/devices.json") for f in EXH.domain_files(q))


def test_failed_domain_read_does_not_count():
    # fails if: a failed invest.trades read (DB unavailable) counts as checking investments -> unsure reply not bounced
    q = "这个月定投一共投了多少"
    assert EXH.missing(q, [c("invest.trades", status="failed")], school=False) != []
    assert EXH.missing(q, [c("invest.trades")], school=False) == []
