# -*- coding: utf-8 -*-
"""Per-question tool picking: a school question -> tool set includes school.*, excludes tesla / wifi writes; no pick ->
fallback list-all, full set after it's called. Fake LLM, no network. Questions are Chinese family I/O by design."""
from __future__ import annotations

from pathlib import Path

from gideon import config as C
from gideon.gateway import agent, toolpick as TP
from tests.test_gateway import NOW, ScriptedLLM, call, make

ROOT = Path(__file__).resolve().parents[1]


def _names(llm, i=0):
    return set(llm.seen[i][1])


def test_school_question_picks_school_not_tesla_or_wifi():
    # Fails if: pick ignores domains / school keywords are lost / the full set is handed to the model
    reg = C.load(ROOT / "config")
    ids = TP.pick(reg, "明天学校有课吗?老师有没有说什么")
    assert ids and len(ids) <= TP.TOP_N
    assert any(i.startswith("school.") for i in ids)
    assert not any(i.startswith("tesla.") or i == "hosts.wifi_set_channel" for i in ids)


def test_muse_question_picks_muse_chat():
    # Fails if: toolpick.toml lacks a muse domain -> "tell Muse ..." only reaches the fallback
    ids = TP.pick(C.load(ROOT / "config"), "跟 Muse 说一下这个耳机先别降价")
    assert "muse.chat" in ids


def test_no_match_gives_empty_pick():
    # Fails if: no match falls back to the full set
    assert TP.pick(C.load(ROOT / "config"), "zzz qqq") == []


def test_handle_unmatched_has_list_all_fallback_then_expands(tmp_path):
    # Fails if: no list-all when nothing is picked / still no full set after list-all is called
    ex, _ = make(tmp_path)
    llm = ScriptedLLM([call(TP.LIST_ALL_TOOL, {}), {"content": "好的"}])
    agent.handle("zzz qqq", principal_kind="cli", principal_id="alex", message_id="m1", llm=llm, executor=ex, now=NOW)
    first, second = _names(llm, 0), _names(llm, 1)
    assert TP.LIST_ALL_TOOL in first and "t__read" not in first
    assert {"t__read", "t__write"} <= second


def test_handle_school_question_tool_set(tmp_path):
    reg = C.load(ROOT / "config")
    ex, _ = make(tmp_path)
    ex.reg = reg
    llm = ScriptedLLM([{"content": "没课"}])
    agent.handle("学校明天上课吗", principal_kind="cli", principal_id="alex", message_id="m2", llm=llm, executor=ex, now=NOW)
    n = _names(llm)
    assert any(x.startswith("school__") for x in n) and "tesla__status" not in n and "hosts__wifi_set_channel" not in n
    assert TP.LIST_ALL_TOOL in n


def test_replay_real_topics_pick_the_right_tools():
    # Fails if: three real-world topics pick an empty set / the wrong domain -> Elsa says "no tools available"
    reg = C.load(ROOT / "config")
    lib = TP.pick(reg, "明天是 library day 吗")
    assert any(i.startswith("school.") for i in lib)
    spk = TP.pick(reg, "让卧室谷歌说 该起床了")
    assert any(i.startswith(("ha.", "notify.")) for i in spk)
    dev = TP.pick(reg, "把按房间播报的实机验证推一下")
    assert any(i.startswith(("backlog.", "queue.", "dispatch.")) for i in dev)


def test_loop_limits_from_config_and_deadline_reports_progress(tmp_path, monkeypatch):
    # Fails if: step / time limits aren't read from config; past the deadline it keeps starting rounds or invents an answer
    assert agent.MAX_ROUNDS >= 8 and agent.DEADLINE_S > 0
    monkeypatch.setattr(agent, "DEADLINE_S", -1.0)
    ex, _ = make(tmp_path)
    llm = ScriptedLLM([call(TP.LIST_ALL_TOOL, {}), {"content": "不该走到这"}])
    r = agent.handle("zzz qqq", principal_kind="cli", principal_id="alex", message_id="m3", llm=llm, executor=ex, now=NOW)
    assert r.degraded == "deadline" and "不该走到这" not in r.text and len(llm.seen) == 1
