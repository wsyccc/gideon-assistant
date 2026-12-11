# -*- coding: utf-8 -*-
"""Elsa must exhaust resources for any question (design doc: docs/design/answer-effort.md, "non-school domains").

Design decision: not just email -- for any question Elsa should use every means, choosing tools by the capability index.
Replays 5 real non-school question shapes (Tesla / idle sales / network device / recurring investment / home AC; the Gmail payment
follow-up lives in test_deepmail.py),
with result data taken from real read-only capability runs on the server (idle.list / invest.trades / ha.find_entities / netsec.status).
Fixtures reuse test_bot (fake model / executor / Feishu, no network). Questions and replies are Chinese by design."""
from __future__ import annotations

import dataclasses
import importlib
import json
import sys
from pathlib import Path

from gideon.config import Principal
from gideon.core.executor import Outcome
from gideon.core.store import Receipt
from gideon.gateway import exhaust as EXH

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

T = importlib.import_module("feishu_bot.test_bot")
B = importlib.import_module("feishu_bot.bot")
DA = importlib.import_module("feishu_bot.deepanswer")
FakeEx, ev, run, reg, call = T.FakeEx, T.ev, T.run, T.reg, T.call

# Real result shapes of each domain's read-only capabilities (from server runs, trimmed)
DATA = {
    "ha.find_entities": {"entities": [
        {"entity_id": "binary_sensor.tesla_located_at_home", "state": "on", "attributes": {"friendly_name": "Tesla Located at home"},
         "last_changed": "2026-11-15T18:15:56+00:00"},
        {"entity_id": "sensor.tesla_battery_level", "state": "80", "attributes": {"friendly_name": "Tesla Battery level"},
         "last_changed": "2026-11-15T22:01:10+00:00"},
        {"entity_id": "climate.bedroom", "state": "heat", "attributes": {"friendly_name": "Bedroom thermostat", "temperature": 21},
         "last_changed": "2026-11-15T20:00:00+00:00"}]},
    "ha.entity_state": {"entity_id": "sensor.tesla_battery_level", "state": "80", "last_changed": "2026-11-15T22:01:10+00:00"},
    "ha.presence": {"people": [{"entity_id": "person.alex", "state": "home"}]},
    "idle.list": {"items": [{"id": "idle-2a66cd4a", "name": "Sony WH-1000XM4 wireless noise-cancelling headphones",
                             "status": "drafted", "price_cad": 170}]},
    "invest.trades": {"group": "month", "summary": [{"key": "2026-11", "trades": 3, "currency": "CAD", "buy_amount": 1500.0,
                                                     "sell_amount": 0, "net_invested": 1500.0}]},
    "netsec.status": {"status": "REVIEW", "checked_utc": "2026-11-16T00:50:06+00:00",
                      "alerts": [{"kind": "udp_burst", "level": "REVIEW", "summary": "10.0.1.248 Windows-PC UDP 8900 to 208 hosts"}]},
    "hosts.reachability": {"machines": [{"machine": "friday", "ip": "10.0.1.9", "reachable": True}]},
    "home.overview": {"hosts": "ok"},
}

# (question, Qwen's first-turn "not sure" / ask-for-material without searching, tool that should be used, final reply)
CASES = (
    ("特斯拉现在在哪充电,充到多少了", "我不确定车现在在哪,你能截图发我看看吗?", "ha__find_entities",
     "车在家(HA binary_sensor.tesla_located_at_home = on),电量 80%(sensor.tesla_battery_level,11-15 22:01)。"),
    ("我那个 Sony 耳机卖了吗", "我不知道耳机卖没卖,你把 Marketplace 截图发我吧。", "idle__list",
     "还没卖:闲置登记里 Sony WH-1000XM4 状态是 drafted(广告草稿待你审),定价 170 加元。"),
    ("248 那台电脑是什么设备,为什么一直连外网", "不清楚 248 是什么设备,请把告警原文发给我。", "netsec__status",
     "10.0.1.248 是 Windows-PC;巡检 11-16 记录它 UDP 8900 连了 208 个主机,级别 REVIEW。"),
    ("这个月定投一共投了多少", "不确定,你可以把 ExampleBroker 的成交确认发我。", "invest__trades",
     "11 月定投 3 笔,共买入 1500.00 加元,净投入 1500.00。"),
    ("卧室空调现在开着吗", "我无法确认卧室空调状态。", "ha__find_entities",
     "开着:Bedroom thermostat 是 heat 模式,设定 21 度。"),
)


class Llm(T.FakeLlm):
    def __init__(self, *turns):
        super().__init__(*turns)
        self.tools = []

    def chat(self, msgs, tools, **kw):
        self.tools.append([t["function"]["name"] for t in tools])
        return super().chat(msgs, tools, **kw)


class DomainEx(FakeEx):
    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        self.calls.append((cid, args, principal_kind, principal_id, request_id))
        res = DATA.get(cid, {"results": []})
        rec = Receipt(request_id or "", cid, "read", args, principal_kind, principal_id, "succeeded", "", "", result=res)
        return Outcome("succeeded", cid, "ok", receipt=rec)


def test_replay_five_domains_sent_back_until_domain_tool_is_called(reg, tmp_path, monkeypatch):
    # Red when: Qwen answers a non-school question with "not sure" / asks for material without querying the domain -> sent to the owner as is
    # (old behaviour: any tool call counted and the domain tool was never named); pushback does not add the domain tool; material requests sent without escalation
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: (_ for _ in ()).throw(AssertionError("found it, must not escalate")))
    for i, (q, bad, tool, good) in enumerate(CASES):
        d = tmp_path / str(i)
        d.mkdir()
        llm = Llm(call("web__search", {"query": q}), {"content": bad}, call(tool, {"query": "tesla"} if tool == "ha__find_entities" else {}),
                  {"content": good})
        tag, fs, ex = run(ev(q), reg, llm, ex=DomainEx(reg), tmp=d)
        retry = str(llm.seen[2][-1]["content"])
        assert "还没查全" in retry and tool in retry and "不许向家长要材料" in retry, (q, retry)
        assert tool in llm.tools[2], q                                      # On pushback the domain tool is in the tool list (whether or not toolpick chose it)
        assert tag == "replied" and fs.replies[-1][1] == good, q
        assert tool.replace("__", ".", 1) in [c[0] for c in ex.calls], q
        assert not EXH.pushes_back(fs.replies[-1][1])


def test_unrelated_tool_does_not_count_for_domain(reg, tmp_path, monkeypatch):
    # Red when: the coverage check falls back to "any tool call counts" -> web search + "not sure" is not pushed back and goes straight to escalation / sending
    seen = {}
    monkeypatch.setattr(B, "DEEP_AGENT", lambda q, ctx, reply, calls, **k: seen.update(k, calls=calls) or None)
    llm = Llm(call("web__search", {"query": "x"}), {"content": "不确定"}, {"content": "不确定"}, {"content": "不确定"})
    run(ev("我那个 Sony 耳机卖了吗"), reg, llm, ex=DomainEx(reg), tmp=tmp_path)
    assert len(llm.seen) == 4 and "idle__list" in str(llm.seen[2][-1]["content"])      # Both pushbacks name idle__list
    assert seen["seed"] == ("idle.list",)                                               # Escalation tier seeds a read of the idle registry by domain


# -------------------------------------------------------------- thread root is a notification: full notify_ctx + tool preselection by category

TESLA_CTX = {"category": "tesla.charge", "expert": "gideon-ha", "bot": "elsa", "to": "ou_alex", "title": "Tesla 该充电了",
             "service": "tesla-charge-remind", "evidence": "电量 18%,预计明早不够上班", "ts": 1794778354,
             "evidence_paths": ["~/.local/state/gideon/tesla-charge/state.json"], "body": "结论:车电量 18%,今晚记得插枪。",
             "future_field": "新字段 X"}


def _thread(tmp_path, ctx):
    (tmp_path / "notify_ctx.json").write_text(json.dumps({"om_root": ctx}))


def test_notify_thread_prompt_has_every_ctx_field_and_domain_tools(reg, tmp_path):
    # Red when: the Elsa thread prompt only carries title / category / body (old behaviour), losing source expert / service / evidence / evidence files / push time / new fields;
    # HA tools not preselected by notification category (tesla.charge) -> a keyword-less question ("现在呢", "what about now") misses them; owner gets no evidence-file tool
    _thread(tmp_path, TESLA_CTX)
    llm = Llm({"content": "车在家,电量 80%。"})
    run(ev("现在呢"), reg, llm, ex=DomainEx(reg), tmp=tmp_path)
    prompt = json.dumps(llm.seen[0], ensure_ascii=False)
    for k, v in TESLA_CTX.items():
        if k == "ts":
            assert "推送时间:2026-11-15" in prompt or "推送时间:2026-11-16" in prompt
        elif k == "evidence_paths":
            assert v[0] in prompt
        else:
            assert str(v).split("\n")[0] in prompt, k
    assert {"ha__find_entities", "ha__entity_state", "read_evidence_file"} <= set(llm.tools[0])
    assert "run_readonly" not in llm.tools[0] and "probe_upstream" not in llm.tools[0]   # Elsa only gets evidence-file reading, no dev commands / network probes


def test_elsa_ctx_block_lists_every_field():
    # Red when: newly added notify_ctx fields (no plain-language name registered) do not reach the prompt
    out = B.elsa_ctx_block(TESLA_CTX)
    for k in ("expert", "service", "evidence", "bot", "to", "future_field"):
        assert str(TESLA_CTX[k]) in out, k
    assert "read_evidence_file" not in out                                  # No file tool -> do not name it
    assert "read_evidence_file" in B.elsa_ctx_block(TESLA_CTX, file_tool=True)


def test_sam_gets_no_evidence_files(reg, tmp_path):
    # Red when: evidence files (state files / logs) are not readable for the spouse's questions too
    reg = dataclasses.replace(reg, principals=reg.principals + (Principal("feishu", "ou_sam", "sam"),))
    _thread(tmp_path, TESLA_CTX)
    llm = Llm({"content": "车在家。"})
    run(ev("现在呢", sender="ou_sam"), reg, llm, ex=DomainEx(reg), tmp=tmp_path)
    assert "read_evidence_file" not in llm.tools[0] and "ha__find_entities" in llm.tools[0]


IDLE_CTX = {"category": "idle", "expert": "gideon-dev", "bot": "elsa", "title": "买家回复", "service": "idle-run",
            "ts": 1794778354, "evidence_paths": [], "body": "结论:有人问能不能便宜点。"}


def test_category_alone_preselects_tools_and_drives_send_back(reg, tmp_path, monkeypatch):
    # Red when: the thread-root notification category (idle) does not preselect domain tools (no keywords in question or notice, toolpick misses idle.list);
    # category not in the coverage check -> "现在呢" with only a web search + "not sure" never names idle__list
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: None)
    _thread(tmp_path, IDLE_CTX)
    llm = Llm(call("web__search", {"query": "x"}), {"content": "不确定"}, {"content": "还是不确定"}, {"content": "不确定"})
    run(ev("现在呢"), reg, llm, ex=DomainEx(reg), tmp=tmp_path)
    assert "idle__list" in llm.tools[0]
    assert "idle__list" in str(llm.seen[2][-1]["content"])


def test_network_device_question_gets_device_table_for_alex_only(reg, tmp_path):
    # Red when (real replay): for "what device is 248" Elsa can only call netsec.status (no device names) and ends up asking the owner where they saw .248;
    # the device name table (state/devices.json) is only in audit data files -> owner's questions get read_evidence_file with the file named; spouse's do not
    llm = Llm({"content": "10.0.1.248 是「我的电脑」。"})
    run(ev("248 那台电脑是什么设备"), reg, llm, ex=DomainEx(reg), tmp=tmp_path)
    assert "read_evidence_file" in llm.tools[0]
    assert "state/devices.json" in json.dumps(llm.seen[0], ensure_ascii=False)
    reg2 = dataclasses.replace(reg, principals=reg.principals + (Principal("feishu", "ou_sam", "sam"),))
    llm2 = Llm({"content": "好"})
    d = tmp_path / "sam"
    d.mkdir()
    run(ev("248 那台电脑是什么设备", sender="ou_sam"), reg2, llm2, ex=DomainEx(reg2), tmp=d)
    assert "read_evidence_file" not in llm2.tools[0]
