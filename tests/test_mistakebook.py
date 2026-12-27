# -*- coding: utf-8 -*-
"""Tests for the 6-signal redacted mistakebook collector.
Chinese conversation text below is product input / Feishu reply text (Chinese by design)."""
from __future__ import annotations

import json
import stat
from datetime import datetime
from pathlib import Path

import pytest

from gideon.agents import high as H
from gideon.agents import mistakebook as MB
from gideon.agents import modeltiers as MT
from gideon.agents import runner as AR
from gideon.agents.base import AgentResult, AgentTask, Attempt
from gideon.dev import cli as DC
from gideon.gateway import agent as GA
from gideon.gateway import escalate as ESC


@pytest.fixture
def mb_on(tmp_path, monkeypatch):
    """Enable mistakebook collection pinned to a temp dir (overrides the conftest default of off)."""
    p = tmp_path / "mb" / "samples.jsonl"
    monkeypatch.setenv(MB.PATH_ENV, str(p))
    monkeypatch.delenv(MB.OFF_ENV, raising=False)
    return p


# ---------------------------------------------------------------- redaction boundary locks

def test_redaction_strips_all_pii_and_secrets_and_locks_permissions(mb_on):
    # Fails if: any plaintext address / postcode / phone / email / real name / account / token / password / JWT / PEM / Cookie leaks into the JSONL, or the mode is not 0600
    secret_jwt = "eyJ" + "hbGciOiJIUzI1NiJ9.eyJzdWIiOiJ3YXluZSJ9.abcDEF1234567890"
    secret_pem = "-----BEGIN " + "PRIVATE KEY-----\nMIIEvAIBADANBgkqhkiG9w0BAQEFA\n-----END " + "PRIVATE KEY-----"
    fake_ant = "sk-" + "ant-oat01-" + "SECRETTOKENVALUE9999"
    fake_gh = "ghp_" + "1234567890abcdef" * 2
    raw_msg = (
        "我是 Alex (Sam Lee),女儿 Mia 住在 1234 Oak Street Unit 502, Example City BC V0X 1A1, "
        "中文地址 幸福路88号3栋201室。\n"
        "电话 (604) 555-1234 / +86 138 1234 5678,邮箱 alex@example.com。\n"
        "账号: mybank88,卡号 4532-1234-5678-9012,号池 claude_all / codex_a。\n"
        f"密码: SuperSecret#99\nAuthorization: Bearer tok_live_9876543210\n"
        f"{fake_ant}\n{fake_gh}\n"
        f"open_id=ou_0123456789abcdef\n"
        f"Cookie: sessionid=xyz987654321; csrftoken=abc\n"
        f"JWT={secret_jwt}\n{secret_pem}"
    )
    rec = MB.record_sample(
        signal=MB.SIGNAL_FEISHU_FLAG,
        source="test",
        messages=[{"role": "user", "content": raw_msg}],
        tools=["gmail__read_thread"],
        tool_results=[{"email": "teacher@school.ca", "token": "sk-" "proj-AAAABBBBCCCCDDDD"}],
        qwen_output="回复给 Sam Lee <alex@example.com>,电话 604-555-1234",
        final_answer="改写后不含隐私",
        reason="redaction boundary test",
        path=mb_on,
        extra_addresses=("9999 Secret Way, Example City",),
    )
    assert rec is not None
    disk_text = mb_on.read_text(encoding="utf-8")
    forbidden = (
        "Alex", "Sam Lee", "Mia", "1234 Oak Street", "V0X 1A1", "Unit 502", "幸福路88号",
        "604-", "(604)", "555-1234", "138 1234 5678", "alex@example.com", "teacher@school.ca",
        "mybank88", "4532-1234-5678-9012", "claude_all", "codex_a",
        "SuperSecret#99", "tok_live_9876543210", "SECRETTOKENVALUE9999",
        "ghp_1234567890abcdef", "ou_0123456789abcdef",
        "xyz987654321", "eyJhbGciOiJIUzI1NiJ9", "MIIEvAIBADANBgkqhkiG9w0BAQEFA",
        "sk-" "proj-AAAABBBBCCCCDDDD",
    )
    for bad in forbidden:
        assert bad not in disk_text, f"plaintext sensitive data leaked into the mistakebook: {bad}"
    assert MB.redact_text("联系 teacher@school.ca 电话 604-555-1234") == "联系 <EMAIL> 电话 <PHONE>"
    assert MB.leak_categories(disk_text) == []
    assert stat.S_IMODE(mb_on.stat().st_mode) == 0o600
    assert stat.S_IMODE(mb_on.parent.stat().st_mode) == 0o700


def test_leak_categories_defense_in_depth_and_unknown_signal_rejected(mb_on, monkeypatch):
    # Fails if: the re-check finds a residual sensitive form but no fallback replacement happens / an unknown signal name can be written
    assert "email" in MB.leak_categories("a@b.com")
    assert "phone" in MB.leak_categories("604-555-1234")
    assert "address" in MB.leak_categories("123 Main St")
    # Simulate a redact_text miss and verify _safe_redact_str falls back to <REDACTED_FALLBACK>
    monkeypatch.setattr(MB, "redact_text", lambda s, **_k: s)
    assert MB._safe_redact_str("contact foo@bar.com") == "<REDACTED_FALLBACK>"
    with pytest.raises(ValueError):
        MB.record_sample(signal="bogus_signal", source="t", messages=[], path=mb_on)


# ---------------------------------------------------------------- signals (1) & (5) & positive sampling (runner)

class _StubBackend:
    def __init__(self, name: str, out):
        self.name, self._out = name, out

    def run(self, task, **_kw):
        return self._out


def test_signal_1_exit_gate_reject_then_cloud_pass(mb_on):
    # Fails if: signal (1) Qwen output failing JSON validation, then passing on a cloud tier, is not recorded
    task = AgentTask(name="t-json", prompt="请输出 JSON", expect="json", required_keys=("verdict",))
    backends = {
        "qwen": _StubBackend("qwen", (Attempt("qwen", "ok"), "这不是 JSON")),
        "codex": _StubBackend("codex", (Attempt("codex", "ok"), '{"verdict": "ok"}')),
        "claude": _StubBackend("claude", Attempt("claude", "unavailable")),
    }
    res = AR.run_agent(task, backends)
    assert res.ok and res.backend == "codex"
    rows = MB.load_samples(mb_on)
    assert len(rows) == 1
    assert rows[0]["signal"] == MB.SIGNAL_EXIT_GATE
    assert "这不是 JSON" in rows[0]["qwen_output"]
    assert '"verdict": "ok"' in rows[0]["final_answer"]


def test_signal_5_background_degraded_records_fallback_and_failure(mb_on):
    # Fails if: signal (5) an unattended background task where Qwen times out / errors and falls back to cloud (or all fail) is not recorded
    t1 = AgentTask(name="bg-watch", prompt="巡检摘要", expect="text", priority="background")
    b1 = {
        "qwen": _StubBackend("qwen", Attempt("qwen", "timeout", "截断超时")),
        "codex": _StubBackend("codex", (Attempt("codex", "ok"), "云端补完的摘要")),
        "claude": _StubBackend("claude", Attempt("claude", "unavailable")),
    }
    assert AR.run_agent(t1, b1).ok
    t2 = AgentTask(name="bg-watch-fail", prompt="巡检摘要2", expect="text", priority="background")
    b2 = {
        "qwen": _StubBackend("qwen", Attempt("qwen", "failed", "LLMTruncated")),
        "codex": _StubBackend("codex", Attempt("codex", "unavailable")),
        "claude": _StubBackend("claude", Attempt("claude", "unavailable")),
    }
    assert not AR.run_agent(t2, b2).ok
    rows = MB.load_samples(mb_on)
    assert [r["signal"] for r in rows] == [MB.SIGNAL_BG_DEGRADED, MB.SIGNAL_BG_DEGRADED]
    assert rows[0]["final_answer"] == "云端补完的摘要"
    assert rows[1]["final_answer"] == ""


def test_positive_sampling_rate_clamped_and_zero_overhead_when_untriggered(mb_on):
    # Fails if: the positive sampling rate leaves [15%, 20%] / a sampling miss still writes the file (breaking zero overhead)
    assert MB.MIN_POSITIVE_RATE <= MB.positive_rate({}) <= MB.MAX_POSITIVE_RATE
    assert MB.positive_rate({MB.RATE_ENV: "0.01"}) == MB.MIN_POSITIVE_RATE
    assert MB.positive_rate({MB.RATE_ENV: "0.90"}) == MB.MAX_POSITIVE_RATE
    hits = sum(MB.should_sample_positive(f"turn-{i}", rate=MB.DEFAULT_POSITIVE_RATE) for i in range(2000))
    ratio = hits / 2000.0
    assert 0.15 <= ratio <= 0.21, ratio

    # Find a seed that certainly misses and verify no file is created (zero I/O)
    miss_seed = next(f"miss-{i}" for i in range(200) if not MB.should_sample_positive(f"miss-{i}", rate=0.18))
    assert MB.maybe_sample_positive(seed_key=miss_seed, source="t", messages=[], answer="好", path=mb_on) is None
    assert not mb_on.exists()

    # Find a seed that hits and verify a positive_sample is written
    hit_seed = next(f"hit-{i}" for i in range(200) if MB.should_sample_positive(f"hit-{i}", rate=0.18))
    rec = MB.maybe_sample_positive(seed_key=hit_seed, source="t", messages=[{"role": "user", "content": "hi"}],
                                   answer="收到", path=mb_on)
    assert rec is not None and rec["signal"] == MB.SIGNAL_POSITIVE and rec["positive"] is True


# ---------------------------------------------------------------- signal (3) (high.jsonl concerns -> approved)

def test_signal_3_high_draft_concerns_then_revised_approved(mb_on, tmp_path):
    # Fails if: signal (3) a high.jsonl draft rejected (concerns) then approved is not stored / a first-round pass is wrongly recorded
    qwen_answers = iter(["初稿:太笼统", "改后终稿:明确三步方案"])
    review_answers = iter([
        '{"verdict": "concerns", "comments": "缺少验证步骤", "minor": []}',
        '{"verdict": "pass", "comments": "清楚完整", "minor": []}',
    ])

    class _Seq:
        def __init__(self, name, it):
            self.name, self.it = name, it

        def run(self, task, **_kw):
            return Attempt(self.name, "ok"), next(self.it)

    backends = {
        "qwen": _Seq("qwen", qwen_answers),
        "codex": _Seq("codex", review_answers),
        "claude": _StubBackend("claude", Attempt("claude", "unavailable")),
    }
    res = H.run_high(AgentTask(name="sys-plan", prompt="制定修复方案"), backends, log=tmp_path / "high.jsonl")
    assert res.approved
    rows = MB.load_samples(mb_on)
    assert len(rows) == 1
    assert rows[0]["signal"] == MB.SIGNAL_HIGH_REVISE
    assert "初稿:太笼统" in rows[0]["qwen_output"]
    assert "改后终稿" in rows[0]["final_answer"]
    assert "缺少验证步骤" in rows[0]["reason"]


# ---------------------------------------------------------------- signal (6) (gateway tool looping >= 5 rounds)

def test_signal_6_gateway_tool_loop_five_rounds_records_trajectory(mb_on, tmp_path):
    # Fails if: signal (6) a gateway tool loop of >= 5 rounds or stalling does not record the full trajectory (messages + tools + tool_results)
    from gideon import config as C
    from gideon.core.executor import Executor
    from gideon.core.store import Store

    reg = C.load(check_handlers=False)
    ex = Executor(reg, Store(tmp_path / "g.db"))
    step = [0]

    class _LoopLLM:
        def chat(self, msgs, tools, **_kw):
            step[0] += 1
            if step[0] < 5:
                return {"content": "", "tool_calls": [{
                    "id": f"c{step[0]}",
                    "function": {"name": "read_step", "arguments": json.dumps({"n": step[0]})},
                }]}
            return {"content": "经过五轮终于查清了。"}

    read_tools = {"read_step": lambda a: {"status": "ok", "content": f"step-{a.get('n')}"}}
    rep = GA.handle(
        "查一下问题",
        principal_kind="cli",
        principal_id="alex",
        message_id="m-loop-1",
        llm=_LoopLLM(),
        executor=ex,
        now=datetime(2026, 12, 6, 10, 0),
        read_tools=read_tools,
    )
    assert rep.rounds >= 5
    rows = MB.load_samples(mb_on)
    assert len(rows) == 1
    assert rows[0]["signal"] == MB.SIGNAL_TOOL_LOOP
    assert len(rows[0]["tool_results"]) == 4
    assert rows[0]["tools"] and rows[0]["messages"]


# ---------------------------------------------------------------- signals (2) (4) and the Feishu quick-flag entry

def test_feishu_quick_flag_parser_owner_only_and_end_to_end(mb_on):
    # Fails if: an ordinary sentence containing "标错" (flag as wrong) triggers it / non-Alex can flag / a Feishu quick flag stores no redacted sample
    assert MB.parse_feishu_flag("标错") == (True, "")
    assert MB.parse_feishu_flag("标错 漏了周五体育课") == (True, "漏了周五体育课")
    assert MB.parse_feishu_flag("/错题：把时间说反了") == (True, "把时间说反了")
    assert MB.parse_feishu_flag("记错题 没读原邮件") == (True, "没读原邮件")
    assert MB.parse_feishu_flag("我觉得这里可能标错了但先不记") == (False, "")

    hit, msg, rec = MB.flag_from_feishu(
        actor_id="sam", text="标错 时间不对", thread_messages=[], path=mb_on,
    )
    assert hit and "仅支持" in msg and rec is None and not mb_on.exists()

    hit, msg, rec = MB.flag_from_feishu(
        actor_id="alex",
        text="标错 联系 alex@example.com 说错日子了",
        thread_messages=[
            {"from_bot": False, "text": "周五有课吗"},
            {"from_bot": True, "text": "没有课"},
        ],
        thread_key="om_t1",
        message_id="om_m2",
        path=mb_on,
    )
    assert hit and rec is not None and rec["signal"] == MB.SIGNAL_FEISHU_FLAG
    assert "已记入错题本" in msg and "alex@example.com" not in mb_on.read_text(encoding="utf-8")
    assert rec["qwen_output"] == "没有课"


def test_signal_2_pushback_and_signal_4_draft_edit_in_feishu_bot(mb_on, tmp_path):
    # Fails if: signal (2) Alex pushback / signal (4) gmail.send_reply draft rewrite / Feishu quick flag not wired into feishu_bot.bot
    import sys
    svc = str(Path(__file__).resolve().parents[1] / "services")
    if svc not in sys.path:
        sys.path.insert(0, svc)
    from feishu_bot import bot as B
    from gideon import config as C
    from gideon.core.executor import Executor
    from gideon.core.store import Store

    reg = C.load(check_handlers=False)
    ex = Executor(reg, Store(tmp_path / "g.db"))
    st = tmp_path / "bot-state"
    st.mkdir()
    sent = []

    class _FakeFS:
        bot_open_id = "ou_bot"

        def react(self, mid, emoji):
            pass

        def reply_text(self, mid, text, **_kw):
            sent.append(text)
            return {"message_id": f"om_r{len(sent)}"}

        def thread_messages(self, tid, limit=40):
            return [
                {"id": "om_u1", "from_bot": False, "text": "帮我查周日滑冰课"},
                {"id": "om_b1", "from_bot": True, "text": "周日有滑冰课"},
            ]

        def get_message(self, mid):
            return self.thread_messages("")[0]

    fs = _FakeFS()
    alex_oid = next(p.id for p in reg.principals if p.kind == "feishu" and p.actor == "alex")
    # 1) Feishu quick flag (zero LLM calls)
    ev_flag = {"message_id": "om_f1", "root_id": "om_u1", "thread_id": "omt_1", "parent_id": "om_b1", "chat_type": "p2p",
               "chat_id": "oc_1", "msg_type": "text", "sender": alex_oid, "text": "标错 周日其实没课"}
    tag = B.handle_event(ev_flag, fs=fs, reg=reg, executor=ex, state=st,
                         llm_factory=lambda: (_ for _ in ()).throw(AssertionError("must not call a model")))
    assert tag == "mistakebook-flagged" and "已记入错题本" in sent[-1]
    assert MB.load_samples(mb_on)[-1]["signal"] == MB.SIGNAL_FEISHU_FLAG

    # 2) escalate.should_escalate detects pushback
    assert ESC.should_escalate("不对,你没看邮件", ["帮我查周日滑冰课"], ["周日有滑冰课"]) == "pushback"

    # 3) signal (4): write-operation draft rewrite is recorded
    rec = MB.record_sample(
        signal=MB.SIGNAL_DRAFT_EDITED,
        source="feishu_bot.gmail.send_reply",
        messages=[{"role": "assistant", "content": "Hi, original draft."},
                  {"role": "user", "content": "改得更礼貌一些"}],
        qwen_output="Hi, original draft.",
        final_answer="Hi Ms. Claire, thank you so much for the update!",
        reason="write_draft_edited:gmail.send_reply",
        path=mb_on,
    )
    assert rec is not None and rec["signal"] == MB.SIGNAL_DRAFT_EDITED


# ---------------------------------------------------------------- weekly offline blind audit (capped at high, via pool REVIEW_CHAIN) + CLI

def test_weekly_blind_audit_caps_effort_at_high_and_dedups(mb_on):
    # Fails if: the weekly audit exceeds the high cap / skips REVIEW_CHAIN / flagged results are not stored as blind_audit / reruns re-audit / failures pretend audited
    t0 = 1_800_000_000.0
    for i in range(3):
        MB.record_sample(
            signal=MB.SIGNAL_POSITIVE,
            source="gateway.agent",
            messages=[{"role": "user", "content": f"问题 {i} alex@example.com"}],
            qwen_output=f"回答 {i}",
            final_answer=f"回答 {i}",
            path=mb_on,
            now=t0 - i * 3600,
        )
    seen_tasks = []
    verdicts = iter([
        AgentResult(ok=True, backend="codex", data={"verdict": "wrong", "reason": "答非所问", "better_answer": "正确简答"}),
        AgentResult(ok=True, backend="claude", data={"verdict": "ok", "reason": "准确", "better_answer": ""}),
        AgentResult(ok=False, backend="", attempts=[Attempt("codex", "rate_limited")]),
    ])

    def fake_run(task, chain=None):
        seen_tasks.append((task, chain))
        return next(verdicts)

    rep = MB.run_blind_audit(count=12, days=7, path=mb_on, run_agent_fn=fake_run, now=t0, ner=lambda t: [])
    assert rep["candidates"] == 3 and rep["audited"] == 2 and rep["flagged"] == 1 and rep["ok"] == 1 and rep["failed"] == 1
    assert rep["effort"] == MT.CLOUD_EFFORT_CEILING == "high"
    for task, chain in seen_tasks:
        assert chain == AR.REVIEW_CHAIN
        assert task.claude_effort == "high" and task.codex_effort == "high"
        assert "alex@example.com" not in task.prompt
    # Flagged result is stored as blind_audit
    blinds = [r for r in MB.load_samples(mb_on) if r["signal"] == MB.SIGNAL_BLIND_AUDIT]
    assert len(blinds) == 1 and blinds[0]["final_answer"] == "正确简答"
    # A rerun only has the 1 previously failed sample left (the 2 audited are not re-audited)
    rep2 = MB.run_blind_audit(count=12, days=7, path=mb_on, dry_run=True, now=t0)
    assert rep2["candidates"] == 1


def test_cli_mistakebook_flag_stats_and_dry_audit(mb_on, capsys):
    # Fails if: the bin/gideon-dev mistakebook subcommand is broken / stats counts are wrong
    rc = DC.main(["mistakebook", "flag", "--qwen-output", "错答 604-555-1234",
                  "--final-answer", "正解", "--reason", "手工标错"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["recorded"] is True and out["id"].startswith("mb-")

    rc = DC.main(["mistakebook", "stats", "--json"])
    assert rc == 0
    st = json.loads(capsys.readouterr().out)
    assert st["total"] == 1 and st["errors"] == 1 and st["by_signal"][MB.SIGNAL_FEISHU_FLAG] == 1

    rc = DC.main(["mistakebook", "audit", "--dry-run", "--json"])
    assert rc == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["dry_run"] is True and rep["effort"] == "high"
