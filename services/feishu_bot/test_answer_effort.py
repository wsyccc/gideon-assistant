# -*- coding: utf-8 -*-
"""Search fully before answering: Elsa must not reply "not sure / ask the school" without covering the sources; if still unsure after
pushback -> re-check via Codex -> Claude. Regression case (school chat): "does the teacher require a special costume tomorrow, is it mandatory?"
-- Elsa answered "unclear, check with the school" although a Klasso teacher post said Hero Day "Students are invited to dress as..." = encouraged, not mandatory.
Fixtures reuse test_bot (fake model / executor / Feishu, no network). Questions and replies are Chinese by design."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace as N

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

T = importlib.import_module("feishu_bot.test_bot")
FakeEx, ev, run, reg, call = T.FakeEx, T.ev, T.run, T.reg, T.call
B = importlib.import_module("feishu_bot.bot")
DA = importlib.import_module("feishu_bot.deepanswer")

Q = "明天老师是不是要求穿特殊服装啊 是不是强制的要求呢"
HERO = ("This Friday, November 13th, is Hero Day! Students are invited to dress as their favourite superhero, "
        "Biblical character, or essential helper.")
BAD = "今天是 EC Hero Day,是否必须穿特殊服装还没查清楚,建议向学校确认。"
GOOD = "不强制。据 11-09 Klasso Ms. Morgan:「Students are invited to dress as their favourite superhero」,invited = 鼓励自愿。"


class Llm(T.FakeLlm):
    """Like FakeLlm, but also records the tool names offered each turn."""

    def __init__(self, *turns):
        super().__init__(*turns)
        self.tools = []

    def chat(self, msgs, tools, **kw):
        self.tools.append([t["function"]["name"] for t in tools])
        return super().chat(msgs, tools, **kw)


class SchoolEx(FakeEx):
    """klasso_search for Hero Day returns the teacher's 11-09 quote; other school searches / calendar return nothing."""

    def execute(self, cid, args, **kw):
        out = super().execute(cid, args, **kw)
        if cid.startswith("school.") or cid == "calendar.events":
            q = str(args.get("query") or "").lower()
            hit = cid == "school.klasso_search" and "hero" in q
            res = {"ok": True, "refreshed": True,
                   "results": [{"source": "klasso", "date": "2026-11-09", "author": "Ms. Morgan", "text": HERO, "live": True}] if hit else []}
            if cid == "calendar.events":
                res = {"events": []}
            out.receipt = N(status="succeeded", result=res, replayed=False, as_dict=lambda: {"status": "succeeded", "result": res})
        return out


def _no_cache(monkeypatch):
    monkeypatch.setattr(B.SCACHE, "lookup", lambda params, **kw: {"ok": True, "stale": False, "results": []})


def test_unsure_without_searching_is_sent_back_and_real_case_gets_answered(reg, tmp_path, monkeypatch):
    # Red when: agent.handle's search-fully pushback is removed (or the bot does not pass exhaust) -> BAD sent to the parent as is (real incident)
    _no_cache(monkeypatch)
    llm = Llm({"content": BAD},
              call("school__klasso_search", {"query": "Hero Day"}),
              {"content": GOOD})
    tag, fs, ex = run(ev(Q), reg, llm, ex=SchoolEx(reg), tmp=tmp_path)
    assert tag == "replied" and "invited" in fs.replies[-1][1] and "向学校确认" not in fs.replies[-1][1]
    retry = str(llm.seen[1][-1]["content"])
    assert "还没查全" in retry and "school__klasso_search" in retry and "school__exs_search" in retry
    assert "dress up" in retry and "invited" in retry                       # English keywords given + the "invited = voluntary" reasoning requirement
    assert "school__klasso_search" in llm.tools[1] and "calendar__events" in llm.tools[1]   # On pushback the missing tools are added for the model


def test_retry_adds_missing_tools_toolpick_left_out(reg, tmp_path, monkeypatch):
    # Red when: missing tools are not added on pushback -> sources toolpick skipped (EXS / calendar) cannot be called
    from gideon.gateway import toolpick as TP
    _no_cache(monkeypatch)
    monkeypatch.setattr(TP, "pick", lambda reg, text: ["school.klasso_search"])
    llm = Llm({"content": BAD}, {"content": GOOD})
    run(ev(Q), reg, llm, ex=SchoolEx(reg), tmp=tmp_path)
    assert "school__exs_search" not in llm.tools[0] and "calendar__events" not in llm.tools[0]
    assert {"school__exs_search", "school__cache_search", "calendar__events"} <= set(llm.tools[1])


def test_relative_dates_are_computed_by_code(reg, tmp_path, monkeypatch):
    # Red when: the system prompt lacks the code-computed "tomorrow = which date / weekday" -> the model called Friday's Hero Day "today" (real case)
    _no_cache(monkeypatch)
    llm = Llm({"content": GOOD})
    run(ev(Q), reg, llm, ex=SchoolEx(reg), tmp=tmp_path)
    sysmsg = llm.seen[0][0]["content"]
    assert "日期对照" in sysmsg and "明天 " in sysmsg


def test_still_unsure_after_retries_escalates_to_cloud(reg, tmp_path, monkeypatch):
    # Red when: still unsure after two pushbacks is sent as is (no Codex -> Claude escalation); or the escalated result does not replace the reply
    _no_cache(monkeypatch)
    seen = {}

    def deep(question, ctx, reply, calls, *, reg, read_fn, exclude, accept):
        seen.update(question=question, reply=reply, caps=[c["capability"] for c in calls], exclude=exclude, accept=accept)
        return "不强制(据 Klasso 11-09 Ms. Morgan:invited)。"
    monkeypatch.setattr(B, "DEEP_AGENT", deep)
    llm = Llm({"content": BAD},
              call("school__klasso_search", {"query": "特殊服装"}),
              {"content": BAD},
              {"content": BAD})
    tag, fs, _ = run(ev(Q), reg, llm, ex=SchoolEx(reg), tmp=tmp_path)
    assert fs.replies[-1][1].startswith("不强制") and seen["question"] == Q and seen["reply"] == BAD
    assert "school.klasso_search" in seen["caps"] and len(llm.seen) == 4      # Escalate only after exactly 2 pushbacks
    assert seen["exclude"] == () and seen["accept"] is not None              # School questions: escalated answers must pass the source-priority gate too
    assert seen["accept"]("今天没课。", DA.Deep("今天没课。")) is False         # "No class" without evidence -> not accepted


def test_escalation_failure_reports_what_was_searched(reg, tmp_path, monkeypatch):
    # Red when: if escalation also fails, a bare "not sure" is sent without saying what was searched
    _no_cache(monkeypatch)
    llm = Llm(call("school__klasso_search", {"query": "Hero Day costume"}),
              call("school__exs_search", {"query": "dress up"}),
              call("school__cache_search", {"query": "Hero Day"}),
              call("calendar__events", {"days": 2}),
              {"content": "老师没写是否必须,不确定。"})
    tag, fs, _ = run(ev(Q), reg, llm, ex=SchoolEx(reg), tmp=tmp_path)
    out = fs.replies[-1][1]
    assert "我已查过" in out and "Klasso 老师消息「Hero Day costume」" in out and "EXS 门户「dress up」" in out
    assert len(llm.seen) == 5                                               # Covered everything: no more pushback


def test_confident_answer_untouched(reg, tmp_path, monkeypatch):
    # Red when: a confident answer is still pushed back / escalated (wastes a round)
    _no_cache(monkeypatch)
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not escalate")))
    llm = Llm({"content": GOOD})
    tag, fs, _ = run(ev(Q), reg, llm, ex=SchoolEx(reg), tmp=tmp_path)
    assert tag == "replied" and len(llm.seen) == 1 and "invited" in fs.replies[-1][1]


# -------------------------------------------------------------- deepanswer.escalate (fake runner)

def _res(data, backend="codex", ok=True):
    return N(ok=ok, data=data, backend=backend, text=json.dumps(data, ensure_ascii=False))


def test_escalate_runs_reads_and_verifies_quotes(reg):
    # Red when: code does not run reads / does not pass results to the model / runs write caps; invented quotes accepted as evidence
    runs, reads = [], []

    def fake_run(task, chain):
        runs.append((chain, task.prompt))
        if len(runs) == 1:
            return _res({"answer": "", "reads": [{"cap": "school.klasso_search", "params": {"query": "Hero Day"}},
                                                  {"cap": "gmail.send_reply", "params": {"to": "x"}}]})
        return _res({"answer": "不强制,老师用的是 invited(鼓励)。", "sure": True,
                     "evidence": [{"source": "Klasso", "date": "2026-11-09", "quote": "Students are invited to dress as their favourite superhero"},
                                  {"source": "Klasso", "date": "2026-11-09", "quote": "Costumes are mandatory for all students"}]})

    def read_fn(cap, params):
        reads.append(cap)
        return {"results": [{"text": HERO, "date": "2026-11-09"}]}
    out = DA.escalate(Q, "ctx", BAD, [], reg=reg, read_fn=read_fn, run=fake_run)
    assert reads == ["school.klasso_search", "school.exs_search", "school.cache_search"]      # Write caps never delegated; searches the model did not request are seeded by code
    assert "Hero Day" in runs[1][1] and runs[1][0] == ("codex",)
    assert "invited to dress" in out and "mandatory" not in out


def test_escalate_rejects_bare_unsure_and_falls_to_claude(reg):
    # Red when: Codex answering only "not sure" is accepted; or Claude is not tried after a failure
    def fake_run(task, chain):
        if chain[0] == "codex":
            return _res({"answer": "不确定,建议联系老师确认。", "sure": False, "evidence": []})
        return _res({"answer": "老师没写必须穿。", "sure": False, "missing": "没找到写明是否强制的原话",
                     "best_guess": "大概率自愿:学校这类主题日一般是 invited"}, backend="claude")
    out = DA.escalate(Q, "ctx", BAD, [], reg=reg, read_fn=None, run=fake_run)
    assert "查不到的:没找到写明是否强制的原话" in out and "最可能:大概率自愿" in out


def test_escalate_sure_without_verified_quote_needs_best_guess(reg):
    # Red when: sure=true with unverifiable quotes is accepted as confident
    def fake_run(task, chain):
        return _res({"answer": "必须穿。", "sure": True, "evidence": [{"source": "Klasso", "quote": "All students must wear costumes"}]},
                    backend=chain[0])
    assert DA.escalate(Q, "ctx", BAD, [], reg=reg, run=fake_run) is None


def test_escalate_all_fail_returns_none(reg):
    # Red when: all runners fail and an answer is invented / an exception breaks the reply
    assert DA.escalate(Q, "ctx", BAD, [], reg=reg, run=lambda t, chain: _res({}, ok=False)) is None


def test_reads_strip_unknown_params_and_seed_searches(reg):
    # Red when (real case): Codex invents a date_from param -> executor rejects all, nothing read; the model only searched the cache and nobody added Klasso
    caps = DA.read_caps(reg)
    got = DA.valid_reads([{"cap": "school.cache_search", "params": {"query": "Hero Day", "date_from": "2026-11-01", "since": "2026-11-01"}},
                          {"cap": "school.exs_search", "params": {"date_from": "x"}}], caps, Q, seed=True)
    assert ("school.cache_search", {"query": "Hero Day", "since": "2026-11-01"}) in got           # Invented param names dropped
    assert ("school.klasso_search", {"query": "Hero Day"}) in got and ("school.exs_search", {"query": "Hero Day"}) in got   # Missing required params dropped, then seeded
    assert "since" in DA.caps_text(caps) and "query(必填)" in DA.caps_text(caps)
    seeded = DA.valid_reads([], caps, Q, seed=True)
    assert {c for c, _ in seeded} == {"school.klasso_search", "school.exs_search", "school.cache_search"}
    assert "dress up" in seeded[0][1]["query"]


def test_vacuous_best_guess_rejected():
    # Red when (real case): a best guess of "not enough evidence to judge" counts as a best guess
    data = {"answer": "没查到原话。", "sure": False, "missing": "没原文", "best_guess": "暂时没有足够依据判断明天是否有特殊服装要求"}
    assert DA.parse(data, []) is None
    assert DA.parse({**data, "best_guess": "大概率自愿,主题日一般是 invited"}, []) is not None


def test_second_read_round_when_model_asks_more(reg):
    # Red when: the model wants another search (new keywords) after round 1 but gets no second round
    runs, reads = [], []

    def fake_run(task, chain):
        runs.append(task.prompt)
        if len(runs) == 1:
            return _res({"answer": "", "reads": [{"cap": "school.klasso_search", "params": {"query": "costume"}}]})
        if len(runs) == 2:
            return _res({"answer": "", "reads": [{"cap": "school.klasso_search", "params": {"query": "Hero Day"}}]})
        return _res({"answer": "不强制。", "sure": True, "evidence": [{"source": "Klasso", "quote": "Students are invited to dress as"}]})

    def read_fn(cap, params):
        reads.append((cap, params["query"]))
        return {"results": [{"text": HERO}]} if "Hero" in params["query"] else {"results": []}
    out = DA.escalate(Q, "ctx", BAD, [], reg=reg, read_fn=read_fn, run=fake_run)
    assert ("school.klasso_search", "Hero Day") in reads and len(runs) == 3 and "invited to dress" in out
    assert "只剩这一轮" in runs[1] and "不要再写 reads" in runs[2]


def test_same_read_is_not_rerun_in_second_round(reg):
    # Red if: in round two the model asks for the very same read again and it is run again
    runs, reads = [], []
    ask = {"cap": "school.klasso_search", "params": {"query": "costume"}}

    def fake_run(task, chain):
        runs.append(task.prompt)
        return _res({"answer": "", "reads": [ask]}, backend=chain[0])
    DA.escalate(Q, "ctx", BAD, [], reg=reg, read_fn=lambda c, p: reads.append((c, p["query"])) or {"results": []}, run=fake_run,
                seed=())
    per_tier = [r for r in reads if r == ("school.klasso_search", "costume")]
    assert len(per_tier) == len([p for p in runs if "【系统已代跑" not in p])      # each tier runs only once


def test_corpus_only_successful_results_not_params_or_errors(reg):
    # Red when: the model quotes its own query / error text and it counts as verified evidence
    calls = [{"capability": "school.klasso_search", "args": '{"query": "costume is mandatory for everyone"}', "status": "failed",
              "result": {"status": "failed", "message": "costume is mandatory for everyone not fetched"}}]
    assert DA.pool_of(calls) == []

    def fake_run(task, chain):
        if "系统已代跑" not in task.prompt:
            return _res({"answer": "", "reads": [{"cap": "school.klasso_search", "params": {"query": "Costumes are mandatory for all"}}]})
        return _res({"answer": "必须穿。", "sure": True, "evidence": [{"source": "Klasso", "quote": "Costumes are mandatory for all"}]},
                    backend=chain[0])

    def read_fn(cap, params):
        raise RuntimeError(f"{params['query']} returned nothing")
    assert DA.escalate(Q, "ctx", BAD, calls, reg=reg, read_fn=read_fn, run=fake_run) is None


def test_exclude_cache_when_parent_challenged_it(reg):
    # Red when: the parent said the cache answer was wrong, but the escalation tier still searches / quotes the cache
    cache_call = {"capability": "school.cache_search", "args": "{}", "status": "succeeded",
                  "result": {"status": "succeeded", "receipt": {"result": {"results": [{"text": "Hero Day is cancelled this year"}]}}}}
    reads = []

    def fake_run(task, chain):
        if "系统已代跑" not in task.prompt:
            return _res({"answer": "", "reads": []})
        return _res({"answer": "取消了。", "sure": True, "evidence": [{"source": "缓存", "quote": "Hero Day is cancelled this year"}]},
                    backend=chain[0])
    out = DA.escalate(Q, "ctx", BAD, [cache_call], reg=reg, read_fn=lambda c, p: reads.append(c) or {"results": []},
                      run=fake_run, exclude=("school.cache_search",))
    assert "school.cache_search" not in reads and out is None


def test_accept_gate_rejects_and_falls_through(reg):
    # Red when: escalated answers failing the caller's exit gate (source priority) are still sent
    def fake_run(task, chain):
        return _res({"answer": "今天没课。", "sure": False, "missing": "x", "best_guess": "大概率放假"}, backend=chain[0])
    assert DA.escalate(Q, "ctx", BAD, [], reg=reg, run=fake_run, accept=lambda t, d: False) is None
    assert DA.escalate(Q, "ctx", BAD, [], reg=reg, run=fake_run, accept=lambda t, d: True) is not None


def test_seeds_survive_full_model_reads(reg):
    # Red when: a model filling MAX_READS crowds out the seeded Klasso / EXS searches
    caps = DA.read_caps(reg)
    many = [{"cap": "school.cache_search", "params": {"query": f"q{i}"}} for i in range(DA.MAX_READS)]
    got = DA.valid_reads(many, caps, Q, seed=True)
    assert len(got) == DA.MAX_READS and {"school.klasso_search", "school.exs_search"} <= {c for c, _ in got}


def test_quotes_only_match_items_and_source_date_come_from_item():
    # Red when: (1) program notes from a search miss count as quotes; (2) the model labels a calendar quote as Klasso with a made-up date and it is accepted
    res_miss = {"ok": True, "results": [], "instruction": "缓存里没有命中,请改用 school.klasso_search 实时查"}
    assert DA.items_of("school.cache_search", res_miss) == []
    pool = DA.items_of("calendar.events", {"events": [{"summary": "Hero Day dress up optional", "start": "2026-11-13T08:00"}]})
    d = DA.parse({"answer": "自愿。", "sure": True,
                  "evidence": [{"source": "Klasso", "date": "2026-11-09", "quote": "Hero Day dress up optional"},
                               {"source": "Klasso", "quote": "请改用 school.klasso_search 实时查"}]}, pool)
    assert d.evidence == [{"cap": "calendar.events", "source": "家庭日历", "date": "2026-11-13", "quote": "Hero Day dress up optional"}]


def test_bot_accept_needs_high_priority_quote(reg, tmp_path, monkeypatch):
    # Red when: a single line from calendar / web lets an escalated "no class" conclusion pass the source-priority gate
    _no_cache(monkeypatch)
    got = {}

    def deep(question, ctx, reply, calls, *, reg, read_fn, exclude, accept):
        got["accept"] = accept
        return None
    monkeypatch.setattr(B, "DEEP_AGENT", deep)
    run(ev("明天要上学吗"), reg, Llm({"content": "不确定"}, {"content": "不确定"}, {"content": "不确定"}), ex=SchoolEx(reg), tmp=tmp_path)
    cal = DA.Deep("据家庭日历,明天没课。", [{"cap": "calendar.events", "source": "家庭日历", "date": "", "quote": "x"}])
    see = DA.Deep("据 Klasso,明天没课。", [{"cap": "school.klasso_search", "source": "Klasso", "date": "", "quote": "x"}])
    assert got["accept"](DA.render(cal), cal) is False and got["accept"](DA.render(see), see) is True


def test_seeds_keep_model_read_of_same_source_even_if_late(reg):
    # Red when: the model's Klasso request is 9th and gets cut, and seeding thinks it is already present -> Klasso never searched
    caps = DA.read_caps(reg)
    many = [{"cap": "school.cache_search", "params": {"query": f"q{i}"}} for i in range(DA.MAX_READS)]
    many.append({"cap": "school.klasso_search", "params": {"query": "Hero Day"}})
    got = DA.valid_reads(many, caps, Q, seed=True)
    assert ("school.klasso_search", {"query": "Hero Day"}) in got and len(got) == DA.MAX_READS


def test_klasso_item_date_from_when():
    # Red when (real case): Klasso item dates live in `when` and the evidence has no date
    it = DA.items_of("school.klasso_search", {"results": [{"kind": "message", "when": "Nov 9, 11:38 AM", "snippet": HERO}]})
    assert it[0]["date"] == "Nov 9, 11:38 AM"



def test_escalation_answer_asking_for_material_rejected():
    # Escalated reply asking the parent for the teacher's notice screenshot = pushing work back; fails even with a best guess; removing this rule -> red
    bad = {"answer": "请把老师的通知截图发给我,我再帮你看", "sure": False, "missing": "没找到原话", "best_guess": "大概不强制"}
    assert DA.parse(bad, []) is None
    assert DA.parse(dict(bad, answer="最可能不强制:没找到明确原话"), []) is not None


def test_escalate_reports_answer_built_on_cache(reg):
    # Red if: a deep answer built on school cache entries does not tell the caller (a parent disputing it would not force live reads); or other sources are recorded as cache
    for cap, want in (("school.cache_search", True), ("school.klasso_search", False)):
        def fake_run(task, chain):
            return _res({"answer": "不强制。", "sure": True, "evidence": [{"quote": "Students are invited to dress as"}]},
                        backend=chain[0])
        calls = [{"capability": cap, "status": "succeeded",
                  "result": {"status": "succeeded", "receipt": {"result": {"results": [{"text": HERO}]}}}}]
        assert DA.escalate(Q, "ctx", BAD, calls, reg=reg, run=fake_run).from_cache is want, cap
