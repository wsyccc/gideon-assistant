# -*- coding: utf-8 -*-
"""The system bot repair flow graph `sys-fix`: per conditional edge, whole-graph coverage, doc check, verified quotes not truncated.
Reply wording and ticket criteria are tested in test_sysbot*.py / test_askcard*.py, which go through this graph via `sysbot.run_fix`. No real model."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from feishu_bot import bot as B
from feishu_bot import fixflow as FF
from feishu_bot import fixsession as FX
from feishu_bot import sysagent as SA
from feishu_bot import sysbot as SB
from feishu_bot import test_askcard_followups as TF
from feishu_bot import test_sysbot as TS
from feishu_bot.evcheck import PROOF_MARK, keep_proof
from gideon.adapters import flowgraph as FG

DOC = Path(__file__).resolve().parents[2] / "docs" / "design" / "sysbot-fix-flow.md"
QUOTE = "/var/log/watch.log「UID 28512:pushed 空邮件」:被推了"
reg, bl, pick, _no_real_models = TF.reg, TF.bl, TF.pick, TF._no_real_models      # reuse the button-card fixtures


@pytest.mark.parametrize("src,state,want", [
    ("read_context", {"ctx": None}, FG.END),
    ("read_context", {"ctx": {"title": "t"}}, "dedupe"),
    ("dedupe", {"step": "done"}, FG.END),
    ("dedupe", {"step": "session"}, "send_ack"),
    ("dedupe", {"step": "file"}, "file_ticket"),
    ("send_ack", {"step": "superseded"}, FG.END),
    ("send_ack", {"step": "go"}, "fix_session"),
    ("fix_session", {"fx": SimpleNamespace(status="fixed")}, "direct_reply"),
    ("fix_session", {"fx": SimpleNamespace(status="need_alex")}, "direct_reply"),
    ("fix_session", {"fx": SimpleNamespace(status="need_code")}, "file_ticket"),
    ("fix_session", {"fx": SimpleNamespace(status="unresolved")}, "file_ticket"),
    ("fix_session", {"fx": None}, "file_ticket"),
    ("file_ticket", {"step": "replied"}, FG.END),
    ("file_ticket", {"step": "filed"}, "receipt"),
])
def test_fix_edges(src, state, want):
    # changing any routing function's return value / exit table -> the matching row fails
    assert FG.route(FF.app(), src, state) == want


def test_fix_graph_covers_every_edge(tmp_path):
    # one edge not drawn / a branch never taken -> fail
    app, paths = FF.app(), []

    def go(name, *, root="om_x", bl=None, **kw):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        bl = bl if bl is not None else TS.FakeBacklog()
        final, path = FG.trace(app, {"r": FF.Repair(d, root, "om_m", "修", lambda: bl, **kw)})
        paths.append(path)
        return final["reply"], path

    thread = {"thread_fn": lambda: "Alex: codex 改成 terra"}
    reply, path = go("empty")
    assert path == ["read_context"] and "没读到" in reply
    reply, path = go("plain", **thread)
    assert path == ["read_context", "dedupe", "file_ticket", "receipt"] and "bl-00000000" in reply
    _, path = go("plain", **thread)
    assert path == ["read_context", "dedupe"]
    reply, path = go("stale", fixer=lambda *a: pytest.fail("作废了不能起"), ack=lambda t: None, cancelled=lambda: True, **thread)
    assert path == ["read_context", "dedupe", "send_ack"] and reply == ""
    _, path = go("fixed", fixer=lambda *a: FX.Fix("fixed", "修好了", evidence="读回"), **thread)
    assert path == ["read_context", "dedupe", "send_ack", "fix_session", "direct_reply"]
    _, path = go("code", fixer=lambda *a: FX.Fix("need_code", "要改代码", code_change="改"), **thread)
    assert path[-3:] == ["fix_session", "file_ticket", "receipt"]
    reply, path = go("gone", cancelled=lambda: True, **thread)
    assert path[-1] == "file_ticket" and reply == ""
    assert FG.missing_edges(app, paths) == []


def test_docs_show_current_graph():
    assert FG.doc_problem(FF.app(), DOC, FF.FIX) is None


# ---------------------------------------------------------------- also fixed: quote truncation

def _long_note(n: int) -> str:
    return "诊断很长。" * n + f"\n{PROOF_MARK}(原句代码核过在文件 / 结果里):{QUOTE}"


def test_keep_proof_budget():
    # fits: returned as is; too long: cut the diagnosis, keep the quote section at the end; no quote section: plain prefix cut
    short = _long_note(5)
    assert keep_proof(short, 1500) == short
    cut = keep_proof(_long_note(600), 800)
    assert len(cut) <= 800 and cut.startswith("诊断很长") and cut.endswith(QUOTE)
    assert keep_proof("甲" * 30, 10) == "甲" * 10
    assert len(keep_proof("甲\n" + PROOF_MARK + "乙" * 500, 90)) <= 90


def test_keep_proof_again_keeps_the_change_and_the_quote():
    # cut once on the card (1500), cut again when filing (note): the change and the quote both survive. Moving the quote section to the head -> the second prefix cut loses the change -> fail
    note = "改过滤条件:跳过空邮件。" + "诊断很长。" * 400 + f"\n{PROOF_MARK}(原句代码核过):" + ";".join([QUOTE] * 40)
    twice = keep_proof(keep_proof(note, 1500), 790)
    assert len(twice) <= 790 and twice.startswith("改过滤条件:跳过空邮件。") and QUOTE in twice


def test_keep_proof_keeps_one_long_quote_whole():
    # long path + 400-char quote: keep the whole quote even beyond half the budget. A fixed 2/3 or half share for the quote section -> fail
    quote = "「内层」" + "证" * 394                     # the quote itself contains 」: ending at the first 」 -> fragment -> fail
    entry = "/repo/" + "d" * 150 + f".py「{quote}」:说明"
    cut = keep_proof("诊断很长。" * 400 + f"\n{PROOF_MARK}(原句代码核过在文件 / 结果里):{entry};另一条「x」:y", 790)
    assert len(cut) <= 790 and f"{quote}」" in cut and cut.startswith("诊断很长")


@pytest.mark.parametrize("repeat", [320, 600])
def test_long_finding_keeps_verified_quote_for_fixer_and_ticket(tmp_path, repeat):
    # overlong fix_note (quote appended at the end): both the finding given to the fix program and the backlog note must still hold the verified quote.
    # fixflow back to finding[:1500] / finding[:800] -> fail
    note = SA._s(_long_note(repeat), 4000).replace(f" {PROOF_MARK}", f"\n{PROOF_MARK}")
    seen, bl = [], TS.FakeBacklog()

    def fixer(ctx, thread, said):
        seen.append(said)
        return FX.Fix("need_code", "要改代码", code_change="改过滤")
    SB.run_fix(tmp_path, "om_x", "om_m", "修", lambda: bl, fixer=fixer, finding=note, thread_fn=lambda: "Alex: 推错了")
    [it] = bl.items()
    assert QUOTE in seen[0] and QUOTE in it.notes


def test_card_for_long_diagnosis_keeps_verified_quote(reg, tmp_path, bl, pick, monkeypatch):
    # investigation judged "fix", button card path (turnfallback): this card text = all the fix program gets after the tap; the quote must survive truncation. Back to [:1500] -> fail
    ans = SA.Answer("打卡脚本认错页面", "弹窗挡住了标题", action="fix", fix_note=_long_note(400))
    monkeypatch.setattr(B, "SYS_AGENT", lambda *a, **k: ans)
    pick["action"] = "diagnose"
    fs = TF.Fs()
    TF.say(reg, tmp_path, fs, bl, "你帮我看看为啥", "om_1", answer="无法判断,请把告警原文发给我")
    [(_, card)] = fs.cards
    assert "UID 28512:pushed" in TF.whole(card)
