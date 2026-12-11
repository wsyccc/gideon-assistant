# -*- coding: utf-8 -*-
"""System-bot investigation chain edge cases:
(1) Qwen's answer passed the exit gate, the owner asked for a cause and the reply says a fix is needed → escalate to the cloud to decide action=fix, then hand to the fixer;
(2) evidence counts only when an evidence tool succeeded and returned content (gap reports / ask-expert / empty search results do not);
(3) an Infinity timestamp in device hints (OverflowError) does not escape lookup, and a hint failure in the bot layer does not block the reply.
Chinese strings in tests are bot inputs / expected replies (Chinese by design)."""
from __future__ import annotations

import json

from feishu_bot import bot as B
from feishu_bot import lanhint
from feishu_bot import sysagent as SA
from feishu_bot import test_sysagent as TSA
from feishu_bot import test_sysbot as TS
from feishu_bot.test_bot import FakeLlm, call
from feishu_bot.test_sysagent import GOOD, _agent

reg = TS.reg          # reuse fixture
dirs = TS.dirs
_no_real_review = TS._no_real_review


def ok_exec(result):
    """Shape of an executor capability call (as recorded by agent.run_tc): status + result.receipt.result."""
    return {"capability": "web.search", "status": "succeeded", "result": {"status": "succeeded", "receipt": {"result": result}}}


def test_evidence_needs_real_read_with_content():
    # (2) gap reports / ask-expert / catalog browsing, searches with empty results, empty receipts and read-only tools that read nothing are not evidence; only content counts.
    # Reverting to "status ok / succeeded is enough" or removing the gap tool from META_TOOLS → fails
    assert not SA.has_evidence([{"capability": "report_capability_gap", "status": "recorded"}])
    assert not SA.has_evidence([{"capability": "report_capability_gap", "status": "ok", "has_content": True}])
    assert not SA.has_evidence([{"capability": "ask_expert", "status": "ok", "has_content": True}])
    assert not SA.has_evidence([ok_exec({"results": []}), ok_exec({}), ok_exec(None), ok_exec({"results": [], "query": "x"})])
    assert not SA.has_evidence([{"capability": "web.search", "status": "succeeded"}])          # no receipt = nothing read
    assert not SA.has_evidence([{"capability": "read_evidence_file", "status": "ok", "has_content": False}])
    assert not SA.has_evidence([{"capability": "read_evidence_file", "status": "ok"}])
    assert not SA.has_evidence([{"capability": "notify.owner_push", "status": "needs_clarification"}])
    assert SA.has_evidence([ok_exec({"results": [{"title": "UU 加速器 8900"}]})])
    assert SA.has_evidence([ok_exec({"up": True})])
    assert SA.has_evidence([{"capability": "read_evidence_file", "status": "ok", "has_content": True}])
    # a question that only got an empty search / a gap report → the exit gate must escalate
    assert SA.qwen_escalates("248 是哪台?", "是电脑", [ok_exec({"results": []}), {"capability": "report_capability_gap", "status": "recorded"}])
    assert not SA.qwen_escalates("248 是哪台?", "是电脑", [ok_exec({"rows": ["248 = 我的电脑"]})])


def test_agent_records_read_tool_content_flag(reg):
    # (2) the agent records has_content for read-only evidence tools: empty → False, content → True. Not recorded → system threads never count file reads as evidence (fails)
    from gideon.gateway import agent as AG
    from feishu_bot.test_bot import FakeEx
    llm = FakeLlm(call("read_evidence_file", {"path": "a"}), call("read_evidence_file", {"path": "b"}), {"content": "好"})
    tools = {"read_evidence_file": lambda a: {"status": "ok", "content": "LOG LINE" if a.get("path") == "a" else "  "}}
    r = AG.handle("看看日志", principal_kind="cli", principal_id="alex", message_id="m1", llm=llm, executor=FakeEx(reg),
                  read_tools=tools)
    assert [c.get("has_content") for c in r.calls if c["capability"] == "read_evidence_file"] == [True, False]


def test_qwen_answer_that_needs_fix_escalates_and_hands_to_fix_session(reg, dirs, monkeypatch):
    # (1) Qwen used tools, answered confidently and says "needs fixing", the owner asked for a cause → escalate; cloud decides fix → fixer creates a backlog item.
    # Removing the bot's qwen_needs_fix branch → fails (tag=replied, no fix started)
    seen = []
    ans = SA.parse(dict(GOOD, action="fix", fix_note="打卡第 3 步要先关弹窗"), "codex", check=TSA.CHK)
    monkeypatch.setattr(B, "SYS_AGENT", lambda ctx, ct, tt, q, **kw: seen.append(kw["tried"]) or ans)
    qwen = {"content": "结论:打卡脚本第 3 步失败了,要修。\n发生了什么:日志里第 3 步点到广告页。\n要你做什么:不用你做"}
    tag, fs, bl = TS.run(TS.ev("为啥今天打卡没成功"), reg, dirs, FakeLlm(call("hosts__reachability", {}), qwen))
    [it] = bl.items()
    assert tag == "agent-fix" and "先关弹窗" in it.notes and seen and SA.FIX_VERDICT in seen[0]


def test_qwen_fix_answer_kept_when_cloud_has_nothing(reg, dirs, monkeypatch):
    # (1) no passing cloud result → send Qwen's answer as is (⛔ not replaced by "root cause not pinned"); ordinary queries / "already recovered" do not escalate. Escalating unconditionally → fails
    seen = []
    monkeypatch.setattr(B, "SYS_AGENT", _agent(None, seen))
    qwen = {"content": "结论:打卡脚本第 3 步失败了,要修。\n发生了什么:日志里第 3 步点到广告页。\n要你做什么:不用你做"}
    tag, fs, _ = TS.run(TS.ev("为啥今天打卡没成功"), reg, dirs, FakeLlm(call("hosts__reachability", {}), qwen))
    assert seen and tag == "replied" and "第 3 步失败了" in fs.replies[-1][1]
    seen.clear()
    ok = {"content": "结论:昨晚备份失败一次,已重试成功。\n发生了什么:网络抖了一下。\n要你做什么:不用你做"}
    tag, _, _ = TS.run(TS.ev("为啥昨晚有备份告警", mid="om_2"), reg, dirs, FakeLlm(call("hosts__reachability", {}), ok))
    assert tag == "replied" and not seen
    assert SA.qwen_needs_fix("为什么挂了", "服务挂了,要修") and not SA.qwen_needs_fix("Rusty 在线吗", "服务挂了,要修")
    assert not SA.qwen_needs_fix("为什么", "之前挂了,已经恢复正常,不用修")
    # "recovered" elsewhere ⛔ must not mask another thing still broken; "cannot connect / unavailable" also means a fix is needed. Judging the whole text / missing words → fails
    assert SA.qwen_needs_fix("为什么", "A 已恢复正常,但 B 服务启动失败需要修复")
    assert SA.qwen_needs_fix("为什么", "服务 A 已恢复正常。服务 B 启动失败,需要修复")      # split on full stops
    assert SA.qwen_needs_fix("为啥", "结论:HA 无法连接 Nest。") and SA.qwen_needs_fix("为啥", "日历服务不可用")


def test_lookup_survives_infinity_timestamp(tmp_path):
    # (3) device table at = Infinity: int(inf) raises OverflowError; lookup must catch it and still return hints; Infinity flows in the report only drop that hint.
    # Removing ArithmeticError → fails
    st = tmp_path / "state"
    st.mkdir()
    (st / "devices.json").write_text('{"at": Infinity, "by_ip": {"10.0.1.248": {"name": "我的电脑"}}}')
    h = lanhint.lookup("248 怎么回事 10.0.1.248", home=tmp_path, now=1.0)
    assert ("10.0.1.248", "我的电脑") in h.names and "分钟前读的" not in h.text
    rp = tmp_path / "reports"
    rp.mkdir()
    row = {"router_connections": {"clients": [{"client_ip": "10.0.1.248", "top_external_ports": [{"port": 8900, "flows": "INF"}]}]}}
    (rp / "2026-11-13.jsonl").write_text(json.dumps(row).replace('"INF"', "Infinity") + "\n")
    assert lanhint.lookup("10.0.1.248", home=tmp_path, now=1.0) == lanhint.Hint()      # report flows = Infinity: drop the hint, ⛔ never raise


def test_bot_reply_survives_hint_overflow(reg, dirs, monkeypatch):
    # (3) bot layer: a hint raising OverflowError still replies (hint dropped). Removing ArithmeticError from the bot's except → fails (whole message errors)
    def boom(q):
        raise OverflowError("cannot convert float infinity to integer")
    monkeypatch.setattr(B, "LAN_HINT", boom)
    monkeypatch.setattr(B, "SYS_AGENT", _agent(None))
    tag, fs, _ = TS.run(TS.ev("10.0.1.248 在线吗"), reg, dirs,
                        FakeLlm(call("hosts__reachability", {}), {"content": "结论:在线。\n发生了什么:刚探测过。\n要你做什么:不用你做"}))
    assert tag == "replied" and "在线" in fs.replies[-1][1]
