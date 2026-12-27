# -*- coding: utf-8 -*-
"""School content cache, read side: cached answer challenged → force live lookup; group bound to a domain → prefetch
cache; freshness / offline hits are in tests/test_school_cache.py. Fixtures reuse test_bot (fake model / executor / Feishu).
Chinese strings are user inputs / model replies (by design)."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

T = importlib.import_module("feishu_bot.test_bot")
DA = importlib.import_module("feishu_bot.deepanswer")
FakeLlm, FakeEx, ev, run, reg, call = T.FakeLlm, T.FakeEx, T.ev, T.run, T.reg, T.call
from feishu_bot import bot as B  # noqa: E402


class LiveEx(FakeEx):
    """Live school queries return real-time results with receipts (exs ok / klasso refreshed); everything else as FakeEx."""
    refreshed = True

    def execute(self, cid, args, **kw):
        out = super().execute(cid, args, **kw)
        if cid in ("school.exs_search", "school.klasso_search"):
            from types import SimpleNamespace as N
            res = {"ok": True, "refreshed": self.refreshed}
            out.receipt = N(status="succeeded", result=res, replayed=False,
                            as_dict=lambda: {"status": "succeeded", "result": res})
        return out


def first_answer_from_cache(reg, tmp_path):
    """First question in a thread: model calls school__cache_search, answer comes from cache → bot records the thread."""
    llm = FakeLlm(call("school__cache_search", {"query": "book fair"}), {"content": "书展 11 月 5 日,来自 10月28日抓取的内容"})
    tag, fs, ex = run(ev("书展是什么时候"), reg, llm, tmp=tmp_path)
    assert tag == "replied" and [c[0] for c in ex.calls] == ["school.cache_search"]
    return json.loads((tmp_path / "cache_threads.json").read_text())


def test_cache_answer_recorded_per_thread(reg, tmp_path):
    # red if: agent doesn't report cache_used / bot doesn't record the thread → can't tell whether the next message challenges the cache
    rec = first_answer_from_cache(reg, tmp_path)
    assert "10月28日" in rec["om_root"]["answer"]


def test_challenge_semantic_forces_live_and_blocks_cache_tool(reg, tmp_path):
    # red if: judgment removed / after YES school.cache_search still really runs → second answer still cached; cache record not cleared after live lookup
    first_answer_from_cache(reg, tmp_path)
    llm = FakeLlm({"content": "YES"},                                         # semantic judgment (this sentence has no fixed 'wrong' keyword)
                  call("school__cache_search", {"query": "book fair"}),        # model still wants the cache → blocked by code
                  call("school__exs_search", {"query": "book fair"}),          # live lookup
                  {"content": "实时查到:书展改到 11 月 12 日"})
    tag, fs, ex = run(ev("我怎么看到老师说改时间了", mid="om_2"), reg, llm, ex=LiveEx(reg), tmp=tmp_path)
    assert tag == "replied" and "11 月 12 日" in fs.replies[-1][1]
    assert [c[0] for c in ex.calls if c[0] != "calendar.events"] == ["school.exs_search"]      # (school-schedule questions = code reads the calendar first for conflict detection) cache_search not executed, live lookup executed
    assert any("已跳过缓存" in str(m) for m in llm.seen[-1])                    # the model is told it was skipped
    assert "om_root" not in json.loads((tmp_path / "cache_threads.json").read_text())


def test_no_challenge_keeps_cache_path(reg, tmp_path):
    # red if: live lookup forced unconditionally (NO also bypasses the cache)
    first_answer_from_cache(reg, tmp_path)
    llm = FakeLlm({"content": "NO"}, call("school__cache_search", {"query": "book fair"}), {"content": "还是 11 月 5 日"})
    tag, fs, ex = run(ev("谢谢,那要带钱吗", mid="om_2"), reg, llm, tmp=tmp_path)
    assert [c[0] for c in ex.calls] == ["school.cache_search"]


def test_no_model_judgement_when_thread_has_no_cache_answer(reg, tmp_path):
    # red if: a model judgment on every message (threads without a cached answer shouldn't be judged)
    llm = FakeLlm({"content": "好"})
    run(ev("你好"), reg, llm, tmp=tmp_path)
    assert len(llm.seen) == 1


def test_bound_school_group_prefetches_cache_into_context(reg, tmp_path, monkeypatch):
    # red if: a group bound to the school domain @Elsa without cache prefetch (context-free messages can't match notices); unbound groups also prefetched
    monkeypatch.setattr(B.SCACHE, "group_domain", lambda cid, conf=None: "school" if cid == "oc_exs" else "")
    monkeypatch.setattr(B.SCACHE, "prefetch_block", lambda text, **kw: f"学校内容缓存:Book Fair 11月5日(问:{text})")
    llm = FakeLlm({"content": "不是强制的"})
    tag, fs, _ = run(ev("这个 Book Fair 不是强制参加的吧", chat_type="group", mention_ids=[], chat_id="oc_exs"), reg, llm, tmp=tmp_path)
    assert tag == "replied" and "Book Fair 11月5日" in str(llm.seen[0])
    assert "om_root" in json.loads((tmp_path / "cache_threads.json").read_text())      # prefetched = answer came from cache
    llm2 = FakeLlm({"content": "好"})
    run(ev("书展", mid="om_9", chat_type="group", mention_ids=[], chat_id="oc_other"), reg, llm2, tmp=tmp_path)
    assert "学校内容缓存" not in str(llm2.seen[0])
    assert "oc_other" in (tmp_path / "group_chats.jsonl").read_text()                  # unbound groups are logged so the owner can copy the chat_id


def test_challenge_without_live_lookup_is_not_accepted_and_record_kept(reg, tmp_path):
    # red if: judged 'cache wrong' but the model reuses the old answer without a live lookup and it's allowed, and the thread's cache record is cleared
    first_answer_from_cache(reg, tmp_path)
    llm = FakeLlm({"content": "YES"}, {"content": "还是 11 月 5 日"}, {"content": "真的还是 11 月 5 日"})
    tag, fs, ex = run(ev("我怎么看到老师说改时间了", mid="om_2"), reg, llm, tmp=tmp_path)
    assert tag == "replied" and "没能实时查" in fs.replies[-1][1] and "11 月 5 日" not in fs.replies[-1][1]
    assert [c[0] for c in ex.calls if c[0] != "calendar.events"] == []          # no tool executed this round (the first question's cache call was the previous round)
    assert "om_root" in json.loads((tmp_path / "cache_threads.json").read_text())
    assert any("必须先用 school__exs_search" in str(m) or "必须先实时查" in str(m) for m in llm.seen[-1])   # nudged once


def test_klasso_search_falling_back_to_old_cache_is_not_a_live_check(reg, tmp_path):
    # red if: klasso_search refresh failure / refresh=false falling back to old cache counts as 'verified live', the challenge is answered from stale cache and the record cleared
    first_answer_from_cache(reg, tmp_path)
    ex = LiveEx(reg)
    ex.refreshed = False
    llm = FakeLlm({"content": "YES"}, call("school__klasso_search", {"query": "book fair"}), {"content": "没变,还是 11 月 5 日"},
                  {"content": "没变,还是 11 月 5 日"})
    tag, fs, _ = run(ev("我怎么看到老师说改时间了", mid="om_2"), reg, llm, ex=ex, tmp=tmp_path)
    assert "没能实时查" in fs.replies[-1][1]
    assert "om_root" in json.loads((tmp_path / "cache_threads.json").read_text())


def test_deep_answer_built_on_cache_is_recorded(reg, tmp_path, monkeypatch):
    # Red if: the local tier did not use the cache but the deep answer did -> topic not noted, the next doubting message won't force a live lookup
    monkeypatch.setattr(B.SCACHE, "prefetch_block", lambda text, **kw: "")

    def deep(question, ctx, reply, calls, **k):
        out = DA.Answered("书展 11 月 5 日。")
        out.from_cache = True
        return out
    monkeypatch.setattr(B, "DEEP_AGENT", deep)
    llm = FakeLlm({"content": "不确定。"}, {"content": "不确定。"}, {"content": "不确定。"})
    tag, fs, ex = run(ev("书展是什么时候"), reg, llm, tmp=tmp_path)
    assert tag == "replied" and "11 月 5 日" in fs.replies[-1][1] and "school.cache_search" not in [c[0] for c in ex.calls]
    assert "om_root" in json.loads((tmp_path / "cache_threads.json").read_text())


def _cached_deep(question, ctx, reply, calls, **k):
    out = DA.Answered("书展 11 月 5 日。")
    out.from_cache = True
    return out


class _DownLlm:
    def chat(self, *a, **k):
        from gideon.gateway.llm import LLMUnavailable
        raise LLMUnavailable("down")


@pytest.mark.parametrize("client_fails", [False, True])
def test_local_model_down_deep_answer_from_cache_is_recorded(reg, tmp_path, monkeypatch, client_fails):
    # Red if: local model unavailable (while answering / client can't even be built) -> fallback deep answer from cache, topic not noted (the next doubt won't force live)
    monkeypatch.setattr(B.SCACHE, "prefetch_block", lambda text, **kw: "")
    monkeypatch.setattr(B, "DEEP_AGENT", _cached_deep)

    def factory():
        if client_fails:
            _DownLlm().chat()
        return _DownLlm()
    fs = T.FakeFs()
    B.handle_event(ev("学校书展是什么时候"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=factory, state=tmp_path)
    assert "11 月 5 日" in fs.replies[-1][1]
    assert "om_root" in json.loads((tmp_path / "cache_threads.json").read_text())


def test_cached_deep_answer_not_recorded_when_send_fails(reg, tmp_path, monkeypatch):
    # Red if: topic noted before the send -> an answer the parent never saw treated as "the previous reply"
    monkeypatch.setattr(B.SCACHE, "prefetch_block", lambda text, **kw: "")
    monkeypatch.setattr(B, "DEEP_AGENT", _cached_deep)

    class Broken(T.FakeFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            raise RuntimeError("feishu down")
    try:
        B.handle_event(ev("学校书展是什么时候"), fs=Broken(), reg=reg, executor=FakeEx(reg), llm_factory=_DownLlm, state=tmp_path)
    except RuntimeError:
        pass
    path = tmp_path / "cache_threads.json"
    assert not path.exists() or "om_root" not in json.loads(path.read_text())


def test_repeat_reask_drops_deep_cache_flag(monkeypatch):
    # Red if: after the cache deep answer is replaced by a live re-answer for repetition, the topic is still noted as cache
    from types import SimpleNamespace as N

    from feishu_bot import turnanswer as TA
    fresh = N(text="实时查到改到 11 月 12 日", calls=[], mail_unread=False, unsure=False, degraded="")
    turn = N(brief=None, course=None, system=False, held=[], llm_down=False, mail_fix=None, superseded=lambda: False,
             repeated=lambda t: t == "旧答案", text="旧答案", prompt_ctx="", base_llm=object(), turn_meta={},
             ask=lambda *a, **k: fresh, r=N(calls=[]), ev={"text": "书展呢"}, deep_found={"cache": True})
    TA.repeat_gate(turn)
    assert turn.text == fresh.text and not turn.deep_found.get("cache")
