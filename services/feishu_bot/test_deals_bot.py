# -*- coding: utf-8 -*-
"""Elsa answering deals questions: answers may only come from the deals knowledge base.
(1) the plain-language rewrite must also pass the deals gate; if the rewrite presents an expired offer as valid -> use the code-built KB answer; (2) Qwen unavailable -> answer from a code KB lookup, never a tool-less cloud fallback;
(3) "not sure" on a deals question must never escalate to Codex / Claude (the cloud has no KB). Fixtures reuse test_bot (fake model / executor / Feishu, no network)."""
from __future__ import annotations

import importlib

from feishu_bot import bot as B
from feishu_bot import fallback
from gideon import plainout
from gideon.core.executor import Outcome
from gideon.core.store import Receipt
from gideon.deals import gate as G
from gideon.deals import kb as K
from gideon.gateway.llm import LLMUnavailable

_tb = importlib.import_module("feishu_bot.test_bot")
FakeLlm, FakeEx, FakeFs, ev, call, reg = _tb.FakeLlm, _tb.FakeEx, _tb.FakeFs, _tb.ev, _tb.call, _tb.reg
URL = "https://forums.redflagdeals.com/rogers-iphone-1"
Q = "Rogers 有什么 iPhone offer"


def _view(ref, status, **kw):
    v = {"ref": ref, "node": "telecom/rogers", "title": "携号转网送 iPhone 16", "reward": "月供减 $20", "status": status,
         "start_day": None, "end_day": "2026-11-30", "seen_day": "2026-11-18", "first_day": "2026-11-18", "regions": ["CA"],
         "conditions": "", "ymmv": False, "match": True, "sources": [{"url": URL, "day": "2026-11-18"}]}
    v.update(kw)
    v["status_note"] = K.status_note(v)
    return v


RES = {"routed": "index", "today": "2026-11-20", "terms": ["iphone"], "nodes": [{"node": "telecom/rogers", "title": "电信 › Rogers"}],
       "offers": [_view("O12", "active")],
       "inactive": [_view("O7", "expired", title="黑五 iPhone 15 半价", reward="半价", end_day="2026-11-15",
                          sources=[{"url": "https://forums.redflagdeals.com/rogers-bf", "day": "2026-11-10"}])]}
RES["answer"] = G.render(RES)
#: passes the deals gate but is not three-part (the plain-language gate will rewrite it)
PLAIN_FAIL = f"〔O12〕携号转网送 iPhone 16(月供减 $20):截止 11月30日。\n〔O7〕黑五 iPhone 15 半价:11月15日已过期。\n细节:〔O12〕{URL}"
#: rewrite: valid three-part form, but recommends an expired offer as valid
BAD_REWRITE = ("结论:Rogers 有 iPhone 优惠。\n发生了什么:〔O7〕黑五 iPhone 15 半价,赶紧办。\n要你做什么:去门店办。")
#: rewrite: valid answer format (deals answers go through the answer gate too), but recommends the expired one as valid
BAD_ANSWER_REWRITE = "# Rogers iPhone 优惠\nRogers 有两条 iPhone 优惠。\n## 怎么办\n〔O7〕黑五 iPhone 15 半价,赶紧办。"
#: passes the deals gate but opens with a list (the answer gate wants a summary paragraph first; code cannot convert it → model rewrite)
LIST_FIRST = ("- 〔O12〕携号转网送 iPhone 16(月供减 $20):截止 11月30日。\n- 〔O7〕黑五 iPhone 15 半价:11月15日已过期。\n"
              "- Rogers 这边库里就这两条。\n- 想要我接着盯就说一声。\n- 别的运营商要查也可以说。\n来源:〔O12〕" + URL)
HEADS3 = ("结论:", "发生了什么:", "要你做什么:")


class DealsEx(FakeEx):
    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        if cid != G.CAP:
            return super().execute(cid, args, principal_kind=principal_kind, principal_id=principal_id, request_id=request_id)
        self.calls.append((cid, args, principal_kind, principal_id, request_id))
        rec = Receipt(request_id or "", cid, "read", args, principal_kind, principal_id, "succeeded", "", "", result=RES)
        return Outcome("succeeded", cid, "ok", receipt=rec)


def _run(tmp_path, reg, llm_factory, q=Q):
    fs, ex = FakeFs(), DealsEx(reg)
    tag = B.handle_event(ev(q), fs=fs, reg=reg, executor=ex, llm_factory=llm_factory, state=tmp_path)
    return tag, fs, ex


def test_plain_rewrite_must_keep_deals_facts(reg, tmp_path, monkeypatch):
    # Red if: bot.say does not hand the deals gate to the answer-gate rewrite (check) -> the rewrite recommends expired O7 as valid and it is sent to Alex as-is;
    # or deals answers go back to the three-section exit (no templated replies)
    monkeypatch.delenv("GIDEON_PLAIN", raising=False)
    monkeypatch.setattr(plainout, "default_rewrite", lambda: (lambda prompt: BAD_ANSWER_REWRITE))
    llm = FakeLlm(call(G.TOOL, {"query": "Rogers iPhone"}), {"content": LIST_FIRST})
    tag, fs, ex = _run(tmp_path, reg, lambda: llm)
    out = fs.replies[-1][1]
    assert tag == "replied" and out != RES["answer"]
    assert "赶紧办" not in out and "11月15日已过期" in out and URL in out
    assert not any(h in out for h in HEADS3)


def test_deals_answer_uses_answer_exit_not_three_sections(reg, tmp_path, monkeypatch):
    # Red if: deals answers still take the three-section exit (answer = not deals in bot.say), wrapping the model's direct answer in the 「结论 / 发生了什么 / 要你做什么」 template
    monkeypatch.delenv("GIDEON_PLAIN", raising=False)
    monkeypatch.setattr(plainout, "default_rewrite", lambda: (lambda prompt: BAD_REWRITE))
    llm = FakeLlm(call(G.TOOL, {"query": "Rogers iPhone"}), {"content": PLAIN_FAIL})
    tag, fs, ex = _run(tmp_path, reg, lambda: llm)
    out = fs.replies[-1][1]
    assert tag == "replied" and not any(h in out for h in HEADS3) and "细节:" not in out
    assert out.startswith("# ") and f"来源:〔O12〕{URL}" in out and "11月15日已过期" in out


def test_qwen_down_answers_from_kb_not_cloud(reg, tmp_path, monkeypatch):
    # Fails if: with Qwen unavailable, deals questions go to the tool-less cloud_answer (no KB in the cloud; offers answered from memory)
    monkeypatch.setattr(fallback, "cloud_answer", lambda *a, **k: "云端:Rogers 现在送 iPhone 17,截止 12月31日")

    def down():
        raise LLMUnavailable("qwen down")
    tag, fs, ex = _run(tmp_path, reg, down)
    assert tag == "fallback-deals" and fs.replies[-1][1] == RES["answer"]
    assert [c[1] for c in ex.calls if c[0] == G.CAP] == [{"query": Q}]


def test_qwen_busy_mid_answer_also_uses_kb(reg, tmp_path, monkeypatch):
    # Fails if: the path that hits a rate limit mid-answer (LLMUnavailable) still uses cloud_answer
    monkeypatch.setattr(fallback, "cloud_answer", lambda *a, **k: "云端:编的 offer")

    class Busy:
        def chat(self, *a, **k):
            raise LLMUnavailable("rate limited")
    tag, fs, _ = _run(tmp_path, reg, lambda: Busy())
    assert tag == "fallback-deals" and fs.replies[-1][1] == RES["answer"]


def test_kb_down_says_so_instead_of_guessing(reg, tmp_path, monkeypatch):
    # Fails if: when the KB is also unavailable it falls back to the cloud answering from memory
    monkeypatch.setattr(fallback, "cloud_answer", lambda *a, **k: "云端:编的 offer")

    class Down(DealsEx):
        def execute(self, cid, args, **kw):
            if cid == G.CAP:
                return Outcome("failed", cid, "没连上群晖 gideon 库")
            return super().execute(cid, args, **kw)

    def down():
        raise LLMUnavailable("qwen down")
    fs = FakeFs()
    tag = B.handle_event(ev(Q), fs=fs, reg=reg, executor=Down(reg), llm_factory=down, state=tmp_path)
    assert tag == "fallback-deals" and fs.replies[-1][1] == G.FAIL_TEXT


def test_unsure_deals_answer_is_not_escalated(reg, tmp_path, monkeypatch):
    # Fails if: a "not sure" deals answer escalates to Codex -> Claude as usual (the cloud would answer stale offers from the web / memory)
    called = []
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: called.append(1) or "云端:编的 offer")
    llm = FakeLlm(call(G.TOOL, {"query": "Rogers iPhone"}), {"content": "我不确定,建议去官网看看"}, *[{"content": "还是不确定"}] * G.RETRIES)
    tag, fs, _ = _run(tmp_path, reg, lambda: llm)
    # the fallback is ⛔ not the whole offer list but "nothing in the store verified to answer directly" + the single most relevant one (with deadline + source)
    assert called == [] and fs.replies[-1][1] == G.direct_fallback(G.ctx_of(RES, Q)) != RES["answer"]


def test_non_deals_question_still_uses_cloud_when_qwen_down(reg, tmp_path, monkeypatch):
    # Fails if: the deals fallback also takes over everyday questions
    monkeypatch.setattr(fallback, "cloud_answer", lambda *a, **k: "明天下午 3 点。")

    def down():
        raise LLMUnavailable("qwen down")
    tag, fs, ex = _run(tmp_path, reg, down, q="明天几点接 Mia")
    assert fs.replies[-1][1] == "明天下午 3 点。" and not [c for c in ex.calls if c[0] == G.CAP]


def test_bot_hands_question_to_gate_even_if_model_never_searches(reg, tmp_path):
    # Fails if: bot does not pass the original question to the agent (deals_question) -> the model never queries the KB and a from-memory offer is sent to the user
    guess = "Rogers 现在 iPhone 16 携号转网月供减 $40,截止 12月31日。"
    llm = FakeLlm(*[{"content": guess}] * (G.RETRIES + 1))
    tag, fs, ex = _run(tmp_path, reg, lambda: llm)
    assert fs.replies[-1][1] == G.direct_fallback(G.ctx_of(RES, Q)) and "$40" not in fs.replies[-1][1]
    assert [c[1] for c in ex.calls if c[0] == G.CAP] == [{"query": Q}]


def test_followup_with_offer_ref_when_qwen_down_drills_down(reg, tmp_path, monkeypatch):
    # Fails if: with Qwen unavailable, follow-ups like "detailed steps for O12" are not recognized as deals questions and go to the tool-less cloud, which invents steps
    monkeypatch.setattr(fallback, "cloud_answer", lambda *a, **k: "云端:编的步骤")

    def down():
        raise LLMUnavailable("qwen down")
    tag, fs, ex = _run(tmp_path, reg, down, q="O12 的详细步骤")
    assert tag == "fallback-deals" and [c[1] for c in ex.calls if c[0] == G.CAP] == [{"offer": "O12"}]


def test_followup_in_deals_thread_when_qwen_down(reg, tmp_path, monkeypatch):
    # Fails if: the previous message in the thread was a deals answer (citing [O12]) and the follow-up "how do I apply for that" goes to the cloud when Qwen is unavailable
    monkeypatch.setattr(fallback, "cloud_answer", lambda *a, **k: "云端:编的步骤")
    fs = FakeFs(thread=[{"id": "om_0", "from_bot": True, "text": RES["answer"]}])

    def down():
        raise LLMUnavailable("qwen down")
    ex = DealsEx(reg)
    tag = B.handle_event(ev("那个怎么申请"), fs=fs, reg=reg, executor=ex, llm_factory=down, state=tmp_path)
    assert tag == "fallback-deals" and [c[0] for c in ex.calls] == [G.CAP]


def _qwen_down_followup(reg, tmp_path, monkeypatch, q, answer):
    monkeypatch.setattr(fallback, "cloud_answer", lambda *a, **k: "云端:编的步骤")
    fs = FakeFs(thread=[{"id": "om_0", "from_bot": True, "text": answer}, {"id": "om_1", "from_bot": False, "text": q, "sender": _tb.ALEX}])

    def down():
        raise LLMUnavailable("qwen down")
    ex = DealsEx(reg)
    tmp_path.mkdir()
    tag = B.handle_event(ev(q), fs=fs, reg=reg, executor=ex, llm_factory=down, state=tmp_path)
    out = fs.replies[-1][1]
    assert tag == "fallback-deals"
    # the fake executor returns RES whatever the arguments: if the code answer equals the previous one in the thread ⛔ do not paste it again, otherwise it is still the code-built answer
    assert (out != RES["answer"] and G.DIRECT_HEAD in out) if answer == RES["answer"] else out == RES["answer"]
    return [c[1] for c in ex.calls if c[0] == G.CAP]


def test_followup_when_qwen_down_drills_into_thread_offer_ref(reg, tmp_path, monkeypatch):
    # Fails if: deals_down calls params_for with only the current question, not the thread context -> "the link for the second one" /
    # "how do I apply for that" searches the catalog for that sentence (finds nothing, says "not in library") instead of drilling into the [O<id>] in the previous answer
    assert _qwen_down_followup(reg, tmp_path / "a", monkeypatch, "第二个的链接", RES["answer"]) == [{"offer": "O7"}]
    one = "结论:有 1 个 offer。\n发生了什么:①〔O12〕携号转网送 iPhone 16(月供减 $20):截止 11月30日。"
    assert _qwen_down_followup(reg, tmp_path / "b", monkeypatch, "那个怎么申请", one) == [{"offer": "O12"}]
    # two candidates and no ordinal given: do not guess, search by the question; if the question names an id itself, drill into it regardless of the thread
    assert _qwen_down_followup(reg, tmp_path / "c", monkeypatch, "那个怎么申请", RES["answer"]) == [{"query": "那个怎么申请"}]
    assert _qwen_down_followup(reg, tmp_path / "d", monkeypatch, "O7 的链接", one) == [{"offer": "O7"}]


def test_stray_search_escalation_accept_also_checks_deals(reg, tmp_path, monkeypatch):
    # Fails if: in a school question the model incidentally called deals.search and said "not sure" -> when the bot escalates to Codex -> Claude,
    # the escalated draft is only checked for source priority and smuggled out-of-store offers ([O99], an invented deadline) are accepted and sent; the check must use the full render (including quoted evidence)
    from types import SimpleNamespace as N
    DA = importlib.import_module("feishu_bot.deepanswer")
    monkeypatch.setattr(B.SCACHE, "lookup", lambda params, **kw: {"ok": True, "stale": False, "results": []})

    class SchoolDealsEx(DealsEx):
        def execute(self, cid, args, **kw):
            out = super().execute(cid, args, **kw)
            if cid.startswith("school.") or cid == "calendar.events":
                res = {"events": []} if cid == "calendar.events" else {"ok": True, "results": []}
                out.receipt = N(status="succeeded", result=res, replayed=False, as_dict=lambda: {"status": "succeeded", "result": res})
            return out
    got = {}

    def deep(question, ctx, reply, calls, *, reg, read_fn, exclude, accept, **kw):
        got["accept"] = accept
        return None
    monkeypatch.setattr(B, "DEEP_AGENT", deep)
    llm = FakeLlm(call(G.TOOL, {"query": "上学"}), *[{"content": "不确定,已去查"}] * 4)
    fs = FakeFs()
    B.handle_event(ev("明天要上学吗"), fs=fs, reg=reg, executor=SchoolDealsEx(reg), llm_factory=lambda: llm, state=tmp_path)
    see = [{"cap": "school.klasso_search", "source": "Klasso", "date": "", "quote": "x"}]
    bad = DA.Deep("据 Klasso,明天照常上学;另外〔O99〕Rogers 送 iPhone,截止 12月31日。", see)
    good = DA.Deep("据 Klasso,明天照常上学。", see)
    assert got["accept"](DA.render(good), good) is True and got["accept"](DA.render(bad), bad) is False
    # the evidence line is the teacher's own words, containing "bonus" and dates; must not be mistaken for an offer invented by the escalation tier and reject the correct school answer
    quoted = DA.Deep("据 Klasso,明天照常上学。", [{"cap": "school.klasso_search", "source": "Klasso", "date": "2026-11-09",
                                                  "quote": "Book Fair on Friday: bonus reading points for every book"}])
    assert got["accept"](DA.render(quoted), quoted) is True
