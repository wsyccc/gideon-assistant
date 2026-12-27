# -*- coding: utf-8 -*-
"""Elsa's investigate / file-backlog graphs: every conditional edge, whole-graph coverage, manual reconciliation, plus the regression lock for an authorisation fix made along the way.
Business rules (replay, late submit, risk words) are tested in test_elsainv.py, which goes through these two graphs via `EI.handle`. Fake executor / model, ⛔ no network."""
from __future__ import annotations

import importlib
from pathlib import Path

import pytest

from feishu_bot import bot as B
from feishu_bot import elsaflow as EF
from feishu_bot import elsainv as EI
from feishu_bot import sysagent as SA
from feishu_bot import test_elsainv as TE
from gideon.adapters import flowgraph as FG
from gideon.agents.base import AgentResult

_tb = importlib.import_module("feishu_bot.test_bot")
reg, world = TE.reg, TE.world          # reuse fixtures
ROOT, CTX = TE.ROOT, TE.CTX
DOC = Path(__file__).resolve().parents[2] / "docs" / "design" / "elsa-investigate-flow.md"


# ---------------------------------------------------------------- conditional edges

@pytest.mark.parametrize("src,state,want", [
    ("local_tier", {"answer": None}, "cloud_tier"),
    ("local_tier", {"answer": object()}, "void_check"),
    ("void_check", {"void": True, "answer": object()}, FG.END),
    ("void_check", {"void": False, "answer": None}, "tell_honest"),
    ("void_check", {"void": False, "answer": object()}, "evidence_gate"),
    ("evidence_gate", {"gate": "read_only"}, "reply_readonly"),
    ("evidence_gate", {"gate": "no_log"}, "reply_no_log"),
    ("evidence_gate", {"gate": "fileable"}, "file_ticket"),
])
def test_investigate_edges(src, state, want):
    # Change any routing function's return value / exit table → the matching row goes red
    assert FG.route(EF.investigate_app(), src, state) == want


@pytest.mark.parametrize("src,state,want", [
    ("find_record", {"found": "unsure"}, "told_unsure"),
    ("find_record", {"found": "requeue"}, "requeue_prepare"),
    ("find_record", {"found": "recorded"}, "already_recorded"),
    ("find_record", {"found": "match"}, "match_target"),
    ("requeue_prepare", {"mode": "requeue"}, "risk_gate"),
    ("requeue_prepare", {"mode": ""}, FG.END),
    ("match_target", {"found": "note"}, "add_note"),
    ("match_target", {"found": "add"}, "add_ticket"),
    ("match_target", {"found": "nothing"}, "nothing_to_file"),
    ("add_note", {"step": "gate"}, "risk_gate"),
    ("add_note", {"step": "record"}, "save_record"),
    ("add_ticket", {"step": "gate"}, "risk_gate"),
    ("add_ticket", {"step": "record"}, "save_record"),
    ("risk_gate", {"risk": "授权"}, "hold_for_auth"),
    ("risk_gate", {"risk": ""}, "enqueue"),
    ("hold_for_auth", {"mode": "requeue"}, FG.END),
    ("hold_for_auth", {"mode": "item"}, "save_record"),
    ("enqueue", {"mode": "requeue"}, "save_requeue"),
    ("enqueue", {"mode": "item"}, "save_record"),
])
def test_filing_edges(src, state, want):
    assert FG.route(EF.filing_app(), src, state) == want


# ---------------------------------------------------------------- run the whole graph, walking every edge

def _case(w, tmp, *, ex, cands=(), action="fix", lookup=None, root=ROOT, **extra):
    ans = SA.Answer("信在拉取前已被归档", "拉信时信已不在", [f"{w.log}「UID 28512:pushed」:被推了"], action=action,
                    fix_note=extra.pop("fix_note", "改 _fetch_raw"), extra=extra)
    return EF.Case(ans, root, TE.Q, CTX, list(cands), ex, "feishu", _tb.ALEX, tmp, lookup)


def test_filing_graph_covers_every_edge(world, tmp_path):
    # One edge not drawn / a branch never reachable → missing_edges non-empty
    app, paths = EF.filing_app(), []

    def go(case):
        final, path = FG.trace(app, {"c": case})
        paths.append(path)
        return final["result"], path

    d = tmp_path / "rec"
    d.mkdir()
    ex = TE.BlEx(status={"queue.add": ["failed"]})
    (iid, said), path = go(_case(world, d, ex=ex))
    assert path == ["find_record", "match_target", "add_ticket", "risk_gate", "enqueue", "save_record"] and "再说一次" in said
    old = TE.item(iid, "gmail-watch 空邮件", notes=f"{EI.TAG} {ROOT}")
    (_, said), path = go(_case(world, d, ex=ex, cands=[old], action="none"))
    assert path == ["find_record", "requeue_prepare"] and "判不用修" in said
    (_, said), path = go(_case(world, d, ex=ex, cands=[old], acceptance="要花钱订阅"))
    assert path == ["find_record", "requeue_prepare", "risk_gate", "hold_for_auth"] and ex.caps() == ["backlog.add", "queue.add"]
    (_, said), path = go(_case(world, d, ex=ex, cands=[old]))
    assert path[-2:] == ["enqueue", "save_requeue"] and "已交派活器" in said
    _, path = go(_case(world, d, ex=ex, cands=[old]))
    assert path == ["find_record", "already_recorded"]

    for name, status, extra, want in (
            ("unsure", {"backlog.add": "unknown"}, {}, ["add_ticket", "save_record"]),
            ("risky", None, {"fix_note": "要重新 OAuth 授权"}, ["add_ticket", "risk_gate", "hold_for_auth", "save_record"])):
        d = tmp_path / name
        d.mkdir()
        _, path = go(_case(world, d, ex=TE.BlEx(status=status), **extra))
        assert path[2:] == want
    mine = TE.item("bl-0000aaaa", "gmail-watch 空邮件", notes=f"{EI.TAG} om_other")
    for name, cands, extra, want in (
            ("note_gate", [mine], {}, ["add_note", "risk_gate", "enqueue", "save_record"]),
            ("note_only", [TE.item("bl-0000bbbb", "gmail-watch 空邮件")], {"existing": "bl-0000bbbb"}, ["add_note", "save_record"]),
            ("nothing", [], {"action": "none"}, ["nothing_to_file"])):
        d = tmp_path / name
        d.mkdir()
        _, path = go(_case(world, d, ex=TE.BlEx(), cands=cands, root="om_other", **extra))
        assert path[2:] == want, name
    d = tmp_path / "noid"
    d.mkdir()
    (d / EI.FILE).write_text('{"om_root": {"status": "unknown", "id": ""}}')
    _, path = go(_case(world, d, ex=TE.BlEx()))
    assert path == ["find_record", "told_unsure"]
    assert FG.missing_edges(app, paths) == []


def _inquiry(world, reg, tmp, *, qwen, inv=None, cancelled=None, allow=True, ex=None):
    return EF.Inquiry(world.ctx, TE.Q, ROOT, "话题", reg, None, ex or TE.BlEx(), "feishu", _tb.ALEX, TE.Bl(), tmp,
                      run=TE.runner(qwen, []), investigate=inv or (lambda *a, **k: None), root_dirs=world.dirs,
                      services=[world.svc], now=TE.NOW, cancelled=cancelled, allow_backlog=allow)


def test_investigate_graph_covers_every_edge(world, reg, tmp_path):
    # Likewise: cloud tier, voided, read-only, missing log evidence, once each
    app, paths = EF.investigate_app(), []

    def go(**kw):
        d = tmp_path / str(len(paths))
        d.mkdir()
        final, path = FG.trace(app, {"q": _inquiry(world, reg, d, **kw)})
        paths.append(path)
        return final, path

    code_only = [f"{world.imap}「return b\"\"」:空串"]
    final, path = go(qwen=TE.good(world))
    assert path == ["gather", "local_tier", "void_check", "evidence_gate", "file_ticket"] and "bl-00000001" in final["reply"]
    final, path = go(qwen=None)
    assert path == ["gather", "local_tier", "cloud_tier", "void_check", "tell_honest"] and "不编根因" in final["reply"]
    final, path = go(qwen=TE.good(world), cancelled=lambda: True)
    assert path[-1] == "void_check" and final["reply"] is None
    _, path = go(qwen=TE.good(world), allow=False)
    assert path[-1] == "reply_readonly"
    _, path = go(qwen=None, inv=lambda *a, **k: SA.Answer("x", "y", code_only, action="fix", fix_note="改"))
    assert path[-1] == "reply_no_log"
    assert FG.missing_edges(app, paths) == []


@pytest.mark.parametrize("app,name", [(EF.investigate_app, EF.INVESTIGATE), (EF.filing_app, EF.FILING)])
def test_docs_show_current_graph(app, name):
    # Graph changed but manual not → red
    assert FG.doc_problem(app(), DOC, name) is None


# ---------------------------------------------------------------- fixed along the way: conditional / show-me-first wording does not authorise filing

HELD = ["先查根因，等我看过，再写排期",            # bl-ad51b7a0
        "先查根因,我看完再写排期",
        "先查根因，给我过目，写排期",
        "先查根因，若确认是代码问题，写排期",      # bl-6839feb2
        "先查根因，确认是代码问题后，写排期",
        "先查根因，需要改代码，就写排期",
        "先查根因，是代码问题的话，写排期",
        "查一下根因，看结果，写排期",
          "先查根因，需要改代码然后就写排期",        # never authorised; do not loosen
        "看看是不是代码问题然后就写排期",
        "研究根因，如有必要，写排期",
        "研究根因，有没有必要，然后写排期",
        "先查根因，仅在查出代码有问题时，写排期",
        "查一下根因，发现是代码问题时，写排期",
        "先查根因，只在复现得出来的情况下写，写排期",
        "先查根因，让我决定，写排期"]


@pytest.mark.parametrize("text", HELD)
def test_deferred_or_conditional_request_is_not_authorization(text):
    # Changing _CONDITIONAL_FILE back to recognising only 如果 / 假如 / 倘若 / 点头 → red
    assert not EI.authorizes_backlog(text)


@pytest.mark.parametrize("text", ["写排期", "研究一下根因然后写排期", "查根因,然后写排期吧", "帮我看一下根因，写排期",
                                  "查清楚根因，再写排期", "查一下，然后再写排期", "这个是代码问题，写排期",
                                  "这次有必要排查根因，然后写排期", "查一下，非常有必要，写排期",
                                  "我看过日志了，请写排期", "推送总是超时，写排期", "卡了两个小时，写排期"])
def test_plain_request_still_authorizes(text):
    # An over-tight rule (treating 帮我看一下 / 然后 as conditions) → red
    assert EI.authorizes_backlog(text)


@pytest.mark.parametrize("text", ["先查根因，等我看过，再写排期", "先查根因，若确认是代码问题，写排期"])
def test_bot_does_not_file_held_request(reg, tmp_path, monkeypatch, text):
    # Normal entry: neither path writes the backlog: model picks investigate_file → only a button; routing model down → read-only investigation (allow_backlog=False).
    # Putting the authorisation rule back to the root cause → red (files as soon as investigation ends)
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": ["investigate_file"]}))
    monkeypatch.setattr(B, "ELSA_INV", lambda *a, **k: pytest.fail("没授权不能进建单调查"))
    B._save(tmp_path / "notify_ctx.json", {"om_root": {"title": "测试告警"}})
    tag, fs, ex = _tb.run(_tb.ev(text), reg, _tb.FakeLlm(), tmp=tmp_path)
    assert tag == "model-blocked" and "没有建单" in fs.replies[-1][1] and ex.calls == []
    allowed = []
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=False))
    monkeypatch.setattr(B, "ELSA_INV", lambda *a, allow_backlog, **k: allowed.append(allow_backlog) or "调查结论")
    _tb.run(dict(_tb.ev(text), message_id="om_held_2"), reg, _tb.FakeLlm(), tmp=tmp_path)
    assert allowed == [False]
