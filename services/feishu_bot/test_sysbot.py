# -*- coding: utf-8 -*-
"""Replies to the "Gideon System" bot: owner only, diagnosis with notification context, "fix" confirmation creates a backlog item for gideon-dev, result posted back to the thread.
Chinese strings are bot inputs / expected replies (Chinese by design)."""
from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B  # noqa: E402
from feishu_bot import gapwatch as W  # noqa: E402
from feishu_bot import listener as L  # noqa: E402
from feishu_bot import sysbot as SB  # noqa: E402
from feishu_bot.test_bot import FakeEx, FakeFs, FakeLlm  # noqa: E402
from gideon.config import Principal, registry  # noqa: E402

UNION = "on_alex"
ROOT = "om_root"
CTX = {ROOT: {"category": "netsec.risk", "expert": "gideon-hosts", "bot": "system", "to": "alex",
              "title": "发现新设备", "service": "home-network-monitor", "evidence": "10.0.1.99 未登记", "ts": 1}}


@pytest.fixture
def reg():
    r = registry()
    base = tuple(x for x in r.principals if x.kind != "feishu_system")
    return dataclasses.replace(r, principals=base + (Principal("feishu_system", UNION, "alex"),))


class FakeBacklog:
    def __init__(self):
        self.byid = {}

    def items(self):
        return list(self.byid.values())

    def add(self, title, **kw):
        it = SimpleNamespace(id=f"bl-{len(self.byid):08x}", title=title, status="open", evidence="", log=[], **kw)
        self.byid[it.id] = it
        return it

    def get(self, i):
        return self.byid[i]


@pytest.fixture(autouse=True)
def _no_real_review(monkeypatch):
    """Existing cases do not care about review: default review passes through, never a real model (review behaviour is covered by the level=high cases at the end)."""
    from gideon.agents.high import HighResult
    monkeypatch.setattr(SB, "default_refine", lambda task, draft: HighResult("approved", plan=draft, review="ok", reviewer="codex"))
    monkeypatch.setattr(SB, "plainify", lambda t, rewrite=None, **k: t.strip())   # existing cases do not care about the plain-language gate; real_plain cases cover it


@pytest.fixture
def real_plain(monkeypatch):
    """Enable the real plain-language gate; the rewrite function is a controllable fake (records the prompt), never a real model."""
    from feishu_bot import plain
    monkeypatch.setattr(SB, "plainify", plain.plainify)
    box = {"outs": [], "prompts": []}

    def fake():
        def rw(prompt):
            box["prompts"].append(prompt)
            return box["outs"].pop(0) if box["outs"] else ""
        return rw
    monkeypatch.setattr(SB, "default_plain_rewrite", fake)
    return box


@pytest.fixture
def dirs(tmp_path):
    shared = tmp_path
    (shared / "notify_ctx.json").write_text(json.dumps(CTX))
    st = L.system_state(shared)
    return st, shared


def ev(text, mid="om_1", union=UNION, root=ROOT):
    return {"message_id": mid, "chat_type": "p2p", "sender": "ou_sys_alex", "union_id": union, "msg_type": "text",
            "text": text, "thread_id": "omt_1", "root_id": root}


def run(e, reg, dirs, llm=None, bl=None, fs=None):
    st, shared = dirs
    fs = fs or FakeFs()
    bl = bl if bl is not None else FakeBacklog()
    tag = B.handle_event(e, fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: llm or FakeLlm(), state=st,
                         backlog_factory=lambda: bl, bot_id="system", shared=shared)
    return tag, fs, bl


def test_system_bot_unregistered_sender_never_reaches_model(reg, dirs):
    # reverting "union_id must be registered" → fails: anyone posting in a system thread could drive the assistant
    llm = FakeLlm()
    tag, fs, _ = run(ev("看一下", union="on_stranger"), reg, dirs, llm)
    assert tag == "unauthorized" and llm.seen == []
    assert "on_stranger" in (dirs[0] / "unknown_senders.jsonl").read_text()


def test_elsa_open_id_cannot_pass_as_system_principal(reg, dirs):
    # elsa's feishu principal and system's feishu_system never mix: system events use union_id only; an open_id registered under elsa is not accepted
    tag, *_ = run({**ev("看一下", union=""), "sender": "ou_example01"}, reg, dirs)
    assert tag == "unauthorized"


def test_reply_gets_notify_context_in_prompt(reg, dirs):
    # notify_ctx missing from the prompt → fails: the model would not know what the notification was about
    llm = FakeLlm({"content": "这是新设备告警"})
    tag, fs, _ = run(ev("这是怎么回事"), reg, dirs, llm)
    prompt = json.dumps(llm.seen[0], ensure_ascii=False)
    assert tag == "replied" and "10.0.1.99 未登记" in prompt and "gideon-hosts" in prompt and "home-network-monitor" in prompt
    assert fs.replies[0][1].startswith("这是新设备告警")


@pytest.mark.parametrize("word", ["修", "派", "修吧", "派给 gideon-dev", "请修一下", "修这个"])
def test_fix_word_creates_auto_backlog_with_evidence_and_skips_model(reg, dirs, word):
    # confirmation word not creating a backlog item / missing evidence / going through a model → fails
    llm = FakeLlm()
    tag, fs, bl = run(ev(word), reg, dirs, llm)
    assert tag == "fix-scheduled" and llm.seen == []
    [it] = bl.items()
    assert it.auto is True and it.expert == "gideon-dev" and it.kind == "bug"
    assert "10.0.1.99 未登记" in it.notes and f"通知话题 {ROOT}" in it.notes
    assert it.id in fs.replies[0][1]
    assert SB.load(dirs[1])[ROOT]["backlog_id"] == it.id


def test_fix_twice_does_not_create_second_backlog(reg, dirs):
    # removing the fixes.json dedup → fails: a repeated "fix" creates two backlog items
    _, _, bl = run(ev("修", mid="om_1"), reg, dirs)
    tag, fs, _ = run(ev("修", mid="om_2"), reg, dirs, bl=bl)
    assert len(bl.items()) == 1 and "已经排期" in fs.replies[0][1]


@pytest.mark.parametrize("text", ["修好了吗", "修之前先别动", "派给谁比较合适", "修复之前那个问题的话你先看看是不是路由器重启导致的"])
def test_question_starting_with_fix_char_goes_to_model(reg, dirs, text):
    # is_fix reverting to "starts with fix/dispatch" → fails: questions / descriptions would be taken as confirmations and auto-dispatched
    llm = FakeLlm({"content": "好的"})
    tag, _, bl = run(ev(text), reg, dirs, llm)
    assert tag == "replied" and bl.items() == []


def test_fix_in_non_notify_thread_builds_backlog_from_thread(reg, dirs):
    # formerly replied "no context found"; now the full thread text is used for the backlog item
    tag, fs, bl = run(ev("修", root="om_unknown"), reg, dirs)
    assert len(bl.items()) == 1 and "找不到" not in fs.replies[0][1]


def test_write_still_goes_through_confirm_gate(reg, dirs):
    # the system bot never bypasses ConfirmGate (removing it → write capability runs immediately → fails); confirmation words are executed by code as feishu_system
    args = {"title": "x", "date": "2026-11-06", "start": "09:00:00", "duration_min": 60, "force_new": False}
    call = {"content": "", "tool_calls": [{"id": "t1", "function": {"name": "calendar__create_event", "arguments": json.dumps(args)}}]}
    st, shared = dirs
    ex, fs = FakeEx(reg), FakeFs()
    kw = dict(fs=fs, reg=reg, executor=ex, state=st, bot_id="system", shared=shared, backlog_factory=FakeBacklog)
    tag = B.handle_event(ev("建个日程"), llm_factory=lambda: FakeLlm(call, {"content": "我打算建"}), **kw)
    assert tag == "replied-pending" and ex.calls == []
    tag = B.handle_event(ev("做", mid="om_2"), llm_factory=FakeLlm, **kw)
    assert tag == "confirmed" and ex.calls[0][0] == "calendar.create_event"
    assert ex.calls[0][2:4] == ("feishu_system", UNION)


def test_progress_reports_done_with_evidence_in_original_thread_once(dirs):
    # not replying in the original thread when done / replying twice → fails
    st, shared = dirs
    bl = FakeBacklog()
    fs = FakeFs()
    _, _, _ = run(ev("修"), registry_with(), dirs, bl=bl)
    it = bl.items()[0]
    assert SB.progress(shared, fs, bl) == [f"{it.id}:waiting:open"]
    it.status, it.evidence = "done", "测试 x;实测:server 上 ok"
    assert SB.progress(shared, fs, bl) == [f"{it.id}:notified:done"]
    assert fs.replies[0][0] == ROOT and "实测:server 上 ok" in fs.replies[0][1]
    assert SB.progress(shared, fs, bl) == [] and len(fs.replies) == 1


def test_progress_blocked_said_once_and_still_tracked(dirs):
    st, shared = dirs
    bl, fs = FakeBacklog(), FakeFs()
    run(ev("修"), registry_with(), dirs, bl=bl)
    it = bl.items()[0]
    it.status, it.log = "blocked", [{"text": "需要 Alex 开权限"}]
    SB.progress(shared, fs, bl)
    SB.progress(shared, fs, bl)
    assert len(fs.replies) == 1 and "需要 Alex 开权限" in fs.replies[0][1]
    assert SB.load(shared)[ROOT]["status"] == "scheduled"


def test_gapwatch_main_runs_fix_progress_even_without_gaps(reg, dirs):
    # if gapwatch returned early without gaps, "fix" backlog items would never be followed up
    st, shared = dirs
    bl, fs = FakeBacklog(), FakeFs()
    run(ev("修"), reg, dirs, bl=bl)
    it = bl.items()[0]
    it.status, it.evidence = "done", "实测:ok"
    assert W.main(["--real"], fs=None, sys_fs=fs, reg=reg, bl=bl, st=shared) == 0
    assert fs.replies and fs.replies[0][0] == ROOT


def registry_with():
    r = registry()
    return dataclasses.replace(r, principals=tuple(x for x in r.principals if x.kind != "feishu_system") +
                               (Principal("feishu_system", UNION, "alex"),))


def test_event_to_dict_carries_union_id():
    m = SimpleNamespace(message_id="om_1", chat_type="p2p", message_type="text", thread_id="", root_id="",
                        content=json.dumps({"text": "修"}))
    s = SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_x", union_id=UNION))
    assert L.event_to_dict(SimpleNamespace(event=SimpleNamespace(message=m, sender=s)))["union_id"] == UNION


def test_listener_supervises_system_subprocess_and_restarts():
    # removing the restart loop → fails: one crash of the system subprocess would stop all owner replies
    calls, slept = [], []

    class P:
        returncode = 1

        def wait(self):
            return 1

    L.supervise("system", popen=lambda a: calls.append(a) or P(), sleep=slept.append, rounds=2)
    assert len(calls) == 2 and calls[0][-2:] == ["--bot", "system"] and slept == [3, 3]


def test_real_actors_register_system_alex_by_union_id():
    # missing actors.toml registration → fails: in production the owner would be treated as a stranger in system threads
    from gideon.core import identity
    r = registry()
    a = identity.actor_for_principal(r, "feishu_system", "on_example01")
    assert a.id == "alex" and a.can_invoke


# ---------------------------------------------------------------- level=high: reply only after review, execute only on "do it"

def refiner(verdict, plan="审过的方案", review="没问题", reviewer="codex", calls=None):
    from gideon.agents.high import HighResult

    def f(task, draft):
        if calls is not None:
            calls.append((task, draft))
        return HighResult(verdict, plan=plan, review=review, reviewer=reviewer, rounds=[{"round": 1}])
    return f


def run_hi(e, reg, dirs, rf, llm=None, bl=None, fs=None):
    st, shared = dirs
    fs, bl = fs or FakeFs(), bl if bl is not None else FakeBacklog()
    tag = B.handle_event(e, fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: llm or FakeLlm({"content": "初稿"}),
                         state=st, backlog_factory=lambda: bl, bot_id="system", shared=shared, refine=rf)
    return tag, fs, bl


def test_approved_plan_is_replied_with_review_conclusion_and_asks_for_do(reg, dirs):
    # reply lacks the reviewed plan / does not point at the confirm button → fails
    calls = []
    tag, fs, bl = run_hi(ev("怎么处理"), reg, dirs, refiner("approved", calls=calls))
    out = fs.replies[0][1]
    assert tag == "replied" and "审过的方案" in out and "审稿" not in out and SB.PLAN_CONFIRM in out and "回「做」" not in out
    assert calls[0][1].startswith("初稿") and calls[0][0].level == "high" and bl.items() == []   # may end with the "inferred from the thread" mark


def test_unapproved_plan_is_not_replied_as_plan_and_do_refused(reg, dirs):
    # a plan that failed review still offered / still executable → fails
    tag, fs, bl = run_hi(ev("怎么处理"), reg, dirs, refiner("unconverged", plan="草案", review="还有硬伤", reviewer="claude"))
    out = fs.replies[0][1]
    assert "草案" in out and "没把握" in out and "审稿" not in out and "还有硬伤" not in out and SB.PLAN_CONFIRM not in out   # plan still shown, just not executable directly
    tag, fs, bl = run_hi(ev("做", mid="om_2"), reg, dirs, refiner("approved"), bl=bl)
    assert tag == "do-scheduled" and bl.items() == [] and "没通过审稿" in fs.replies[0][1]


def test_reviewer_unavailable_is_not_passed(reg, dirs):
    tag, fs, _ = run_hi(ev("怎么处理"), reg, dirs, refiner("reviewer_unavailable", plan="草案", review="codex:unavailable"))
    assert "草案" in fs.replies[0][1] and "没核对过" in fs.replies[0][1] and "审稿" not in fs.replies[0][1] and SB.PLAN_CONFIRM not in fs.replies[0][1]


@pytest.mark.parametrize("q", ["这些软件都是团队仓库的吧,有哪些漏洞", "哪些是 dev-harness 或团队仓那边的"])
def test_factual_question_is_answered_directly_without_review(reg, dirs, q):
    # replay of two real swscan threads: plain Q&A skips review and never shows the "failed review" banner (old behaviour: review → 3 rounds without converging → answer suppressed → fails)
    calls = []
    tag, fs, bl = run_hi(ev(q), reg, dirs, refiner("unconverged", plan="x", review="pip show 未绑定解释器", calls=calls))
    # no evidence tool called → sent as is but marked "inferred from the thread" at the end, so compare only the start
    assert calls == [] and fs.replies[0][1].startswith("初稿") and "未通过审稿" not in fs.replies[0][1] and bl.items() == []


def test_plan_with_only_minor_comments_passes_and_adds_one_line(reg, dirs):
    from gideon.agents.high import HighResult
    rf = lambda task, draft: HighResult("approved", plan="方案", review="ok", reviewer="codex", rounds=[{"round": 1}], minor=3)
    _, fs, _ = run_hi(ev("怎么处理"), reg, dirs, rf)
    assert "小建议" not in fs.replies[0][1] and SB.PLAN_CONFIRM in fs.replies[0][1]   # minor review comments are not exposed


def test_review_prompt_blocks_only_on_three_cases_and_one_revise_round():
    from gideon.agents import high as H
    assert H.MAX_ROUNDS == 2 and all(k in H.REVIEW_PROMPT for k in ("结论事实上错", "破坏性", "硬规则", "minor"))


def test_no_do_word_means_nothing_executes_and_do_schedules_once(reg, dirs):
    # creating a backlog item without "do it" / two items from one "do it" → fails
    _, _, bl = run_hi(ev("怎么处理"), reg, dirs, refiner("approved"))
    assert bl.items() == []
    tag, fs, _ = run_hi(ev("做", mid="om_2"), reg, dirs, refiner("approved"), bl=bl)
    [it] = bl.items()
    assert tag == "do-scheduled" and it.kind == "feature" and it.auto is True and "审过的方案" in it.notes and it.id in fs.replies[0][1]
    run_hi(ev("做", mid="om_3"), reg, dirs, refiner("approved"), bl=bl)
    assert len(bl.items()) == 1


@pytest.mark.parametrize(("leaks", "readback", "expected"), [(True, ["ok"], "awaiting_delivery"),
                                                              (False, ["missing"], "awaiting_delivery"),
                                                              (False, ["ok"], "approved")])
def test_model_plan_requires_reviewed_text_and_delivery(reg, dirs, monkeypatch, leaks, readback, expected):
    # when a fallback notice was sent or a short message was not read back, the returned id must not count as a delivered plan.
    from gideon.agents.runner import AgentResult
    from gideon.gateway import agent

    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": ["propose"]}))
    if leaks:
        monkeypatch.setattr(agent, "leaks_tool_call", lambda text: "可执行方案" in text)
    fs = FakeFs()
    fs.parts_readback = lambda first, rest: readback
    _, _, bl = run_hi(ev("怎么处理"), reg, dirs, refiner("approved", plan="可执行方案"), fs=fs)
    assert SB.load_ctx(dirs[1], ROOT) == CTX[ROOT]
    assert B._load(dirs[1] / SB.PLANS_FILE, {})[ROOT]["status"] == expected
    if expected == "approved":
        assert SB.plain.problem(fs.replies[-1][1]) is None and "可执行方案" in fs.replies[-1][1]
    assert bl.items() == []


def test_system_plan_confirmation_targets_the_verified_text_recovery(reg, dirs, monkeypatch):
    # Recovering the full plan while still bound to the card id missing a section gets the re-send confirm rejected.
    from gideon.agents.runner import AgentResult

    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": ["propose"]}))

    class RecoveredReply(FakeFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            return {**super().reply_text(mid, text, key=key, in_thread=in_thread),
                    "body_message_ids": ["om_recovered"], "readback": ["ok"]}

    review = refiner("approved", plan="可执行方案")
    _, _, bl = run_hi(ev("怎么处理"), reg, dirs, review, fs=RecoveredReply())
    plan = B._load(dirs[1] / SB.PLANS_FILE, {})[ROOT]
    assert plan["reply_mids"] == ["om_recovered"]
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": ["sys_do"]}))
    tag, _, _ = run_hi({**ev("做", mid="om_2"), "parent_id": "om_recovered"}, reg, dirs, review, bl=bl)
    assert tag == "do-scheduled" and len(bl.items()) == 1


def test_model_cannot_treat_reply_to_coordinator_as_notification_repair(reg, dirs, monkeypatch):
    # with the wrong fix tool selected, "fix" in reply to a coordinator plan must not dispatch the thread-root notification.
    from gideon.agents.runner import AgentResult

    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": ["sys_fix"]}))
    tag, fs, bl = run_hi({**ev("修"), "parent_id": "om_coord"}, reg, dirs, refiner("approved"))
    assert tag == "model-blocked" and "没有启动修复" in fs.replies[-1][1]
    assert bl.items() == []


@pytest.mark.parametrize("text", ["做不做得到", "怎么做", "做之前先看看路由器日志"])
def test_do_question_is_not_do_word(reg, dirs, text):
    tag, _, bl = run_hi(ev(text), reg, dirs, refiner("approved"))
    assert tag == "replied" and bl.items() == []


def test_do_without_any_plan_creates_nothing(reg, dirs):
    tag, fs, bl = run_hi(ev("做"), reg, dirs, refiner("approved"))
    assert bl.items() == [] and "没有审过的方案" in fs.replies[0][1]


def test_family_content_goes_through_normal_review_not_local_only(reg, dirs):
    # family content is no longer special: tasks have no sensitive field and plans go through review (Qwen→Codex→Claude); restoring the local_only exception → fails
    calls = []
    tag, fs, _ = run_hi(ev("Mia 的体重怎么办"), reg, dirs, refiner("approved", plan="审过的方案", calls=calls))
    assert not hasattr(calls[0][0], "sensitive") and "审过的方案" in fs.replies[0][1]


def test_pending_write_skips_review_and_still_needs_confirm(reg, dirs):
    # replies with a pending write confirmation skip review and still need confirmation → fails if review takes over the confirmation flow
    args = {"title": "x", "date": "2026-11-06", "start": "09:00:00", "duration_min": 60, "force_new": False}
    call = {"content": "", "tool_calls": [{"id": "t1", "function": {"name": "calendar__create_event", "arguments": json.dumps(args)}}]}
    calls = []
    tag, fs, _ = run_hi(ev("建个日程"), reg, dirs, refiner("approved", calls=calls), llm=FakeLlm(call, {"content": "我打算建"}))
    assert tag == "replied-pending" and calls == []

# ---- read before judging + escalate on follow-up: evidence files / read-only commands, no gap report without trying, follow-ups escalate; fake models / files only ----
def call(name, args):
    return {"content": "", "tool_calls": [{"id": "t1", "function": {"name": name, "arguments": json.dumps(args)}}]}


FLEET = {"ts": 1, "hosts": {"rusty": {"findings": [
    {"where": "/Users/rusty/Work/acme/acme-backend/.venv", "pkg_label": "black==23.9.1", "severity": "critical"},
    {"where": "/Users/rusty/Work/acme/acme-backend/.venv", "pkg_label": "pip==1.0", "severity": "high"}]},
    "server": {"findings": [{"where": "/home/alex/.pyenv/versions/3.15.0", "pkg_label": "cpython:python==3.15.0", "severity": "high"}]}}}


@pytest.fixture
def env(tmp_path, monkeypatch, reg):
    fleet = tmp_path / "swscan" / "fleet.json"
    fleet.parent.mkdir()
    fleet.write_text(json.dumps(FLEET))
    secret = tmp_path / "secret.txt"
    secret.write_text("TOKEN=abc")
    ctx = {ROOT: {**CTX[ROOT], "category": "swscan.risk", "title": "软件巡检", "evidence_paths": [str(fleet)]}}
    (tmp_path / "notify_ctx.json").write_text(json.dumps(ctx))
    return tmp_path, fleet, secret


def drun(env, text, llm, fs=None, mid="om_1"):
    tmp, *_ = env
    fs = fs or FakeFs()
    tag = B.handle_event(ev(text, mid=mid), fs=fs, reg=_reg(), executor=FakeEx(_reg()),
                         llm_factory=lambda: llm, state=L.system_state(tmp), backlog_factory=FakeBacklog, bot_id="system", shared=tmp)
    return tag, fs


def _reg():
    import dataclasses

    from gideon.config import Principal, registry
    r = registry()
    return dataclasses.replace(r, principals=tuple(x for x in r.principals if x.kind != "feishu_system") + (Principal("feishu_system", UNION, "alex"),))


@pytest.fixture(autouse=True)
def _approve(monkeypatch):
    from feishu_bot import sysbot as SB
    from gideon.agents.high import HighResult
    monkeypatch.setattr(SB, "default_refine", lambda task, draft: HighResult("approved", plan=draft, review="ok", reviewer="codex"))


def test_swscan_question_reads_fleet_json_instead_of_gap(env):
    # removing read_tools / evidence_paths: the model cannot get fleet.json and falls back to a "can't do that yet" gap → fails
    tmp, fleet, _ = env
    llm = FakeLlm(call("read_evidence_file", {"path": str(fleet)}),
                  {"content": "acme acme-backend ×2 是团队仓库;pyenv 解释器不是团队仓库"})
    tag, fs = drun(env, "哪些是团队仓库哪些不是", llm)
    tool_msg = [m for m in llm.seen[1] if m["role"] == "tool"][0]["content"]
    assert "acme/acme-backend" in tool_msg and ".pyenv" in tool_msg
    assert "团队仓库" in fs.replies[0][1] and "还不会" not in fs.replies[0][1]
    assert not (tmp / "gaps.json").exists()


def test_ctx_block_lists_evidence_paths(env):
    from feishu_bot import sysbot as SB
    assert str(env[1]) in SB.ctx_block(SB.load_ctx(env[0], ROOT))


def test_read_file_whitelist_rejects_outside_and_traversal(env):
    from gideon.gateway import readtools
    _, fleet, secret = env
    assert readtools.read_file(str(secret), [str(fleet)])["status"] == "rejected"
    assert readtools.read_file(str(fleet.parent / ".." / "secret.txt"), [str(fleet)])["status"] == "rejected"
    assert readtools.read_file("/etc/passwd", [str(fleet)])["status"] == "rejected"
    link = fleet.parent / "lnk"
    link.symlink_to(secret)
    assert readtools.read_file(str(link), [str(fleet.parent)])["status"] == "rejected"   # symlinks pointing outside the allowlist are refused too


def test_read_file_truncates_and_summarises(env, monkeypatch):
    from gideon.gateway import readtools
    _, fleet, _ = env
    r = readtools.read_file(str(fleet), [str(fleet)])
    assert r["status"] == "ok" and r["summary"]["hosts"] == "dict[2]"
    monkeypatch.setattr(readtools, "MAX_BYTES", 50)
    r = readtools.read_file(str(fleet), [str(fleet)])
    assert "truncated" in r["truncated"] and len(r["content"]) <= 50


@pytest.mark.parametrize("name,args", [("rm", ""), ("status", "; rm -rf /"), ("backlog_list", "--drop"), ("knowledge_recall", "a | b")])
def test_run_cmd_rejects_non_whitelist(name, args):
    from gideon.gateway import readtools
    assert readtools.run_cmd(name, args, runner=lambda *a, **k: pytest.fail("不该执行"))["status"] == "rejected"


def test_run_cmd_runs_whitelisted_without_shell():
    from gideon.gateway import readtools
    seen = []
    from types import SimpleNamespace

    def fake(argv, **kw):
        seen.append((argv, kw))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")
    r = readtools.run_cmd("knowledge_recall", "swscan --expert gideon-dev", runner=fake)
    assert r["status"] == "ok" and seen[0][0][-5:] == ["knowledge", "recall", "swscan", "--expert", "gideon-dev"] and "shell" not in seen[0][1]


def test_gap_without_trying_is_bounced_once_then_model_reads(env):
    # removing the "read before judging" rejection → the first "can't do that yet" becomes a gap → fails
    tmp, fleet, _ = env
    llm = FakeLlm({"content": "这个我还不会,没有 fleet.json"},
                  call("read_evidence_file", {"path": str(fleet)}), {"content": "按环境:团队仓库 acme-backend"})
    tag, fs = drun(env, "哪些是团队仓库", llm)
    assert "团队仓库" in fs.replies[0][1] and not (tmp / "gaps.json").exists()


def test_gap_accepted_after_actual_attempt(env):
    # after actually reading files and still lacking a capability → a gap may be recorded (gaps are not banned outright)
    tmp, fleet, _ = env
    llm = FakeLlm(call("read_evidence_file", {"path": str(fleet)}), {"content": "这个我还不会:要看路由器抓包"})
    tag, fs = drun(env, "看抓包", llm)
    assert (tmp / "gaps.json").exists() or any((tmp / "system").glob("gaps*")) or "还不会" in fs.replies[0][1]


@pytest.mark.parametrize("text,prior_u,prior_b,why", [
    ("不是吧,你应该直接看 fleet.json", [], [], "pushback"),
    ("哪些是团队仓库哪些不是", ["这些都是团队仓库的吧 哪些不是团队仓库 列清楚"], [], "repeat"),
    ("那 rusty 上的呢", [], ["这个我还不会…"], "after-gap"),
    ("好的谢谢", ["看下状态"], ["一切正常"], ""),
])
def test_should_escalate(text, prior_u, prior_b, why):
    from gideon.gateway import escalate
    # broken criterion (never / always escalate) → fails
    assert escalate.should_escalate(text, prior_u, prior_b) == why


def test_followup_in_thread_escalates_to_xhigh(env):
    # repeated follow-up not escalating → fails: model stays on the normal tier
    efforts = []

    class L2(FakeLlm):
        def chat(self, msgs, tools, **kw):
            efforts.append(kw.get("effort"))
            return super().chat(msgs, tools)
    thread = [{"id": ROOT, "from_bot": True, "text": "swscan 通知", "sender": "", "ts": ""},
              {"id": "om_0", "from_bot": False, "text": "这些都是团队仓库吧 哪些不是 列清楚", "sender": "w", "ts": ""},
              {"id": "om_b", "from_bot": True, "text": "这个我还不会…", "sender": "", "ts": ""}]
    drun(env, "哪些是团队仓库哪些不是 列清楚", L2({"content": "好"}), fs=FakeFs(thread))
    assert efforts == ["xhigh"]
    efforts.clear()
    drun(env, "谢谢", L2({"content": "好"}), fs=FakeFs([thread[0]]), mid="om_2")
    assert efforts == ["medium"]          # thinking on by default
    efforts.clear()
    drun(env, "现在几点", L2({"content": "好"}), fs=FakeFs([thread[0]]), mid="om_3")
    assert efforts == ["medium"]          # instant read-only questions use medium too (thinking is never off; fails if decide goes back to off)


def test_notify_deliver_records_evidence_paths():
    from gideon import notifycat
    assert notifycat.get("swscan.risk").evidence_paths == ("~/.local/state/gideon/swscan/fleet.json",)


def test_revise_failed_shows_last_plan_not_no_plan(env, monkeypatch):
    # treating revise_failed as "no plan" → fails: the evidence-based draft is swallowed and the owner only sees "ask later"
    from feishu_bot import sysbot as SB
    from gideon.agents.high import HighResult
    monkeypatch.setattr(SB, "default_refine", lambda t, d: HighResult("revise_failed", plan=d, review="归属口径要分开", reviewer="codex"))
    tag, fs = drun(env, "怎么处理团队仓库的漏洞", FakeLlm({"content": "团队仓库 acme-backend ×2;pyenv 解释器非团队"}))
    out = fs.replies[0][1]
    assert "acme-backend" in out and "归属口径要分开" not in out and "审稿" not in out and "没把握" in out


# ---- notification body in notify_ctx, evidence registered for all system categories, upstream read-only probes, netsec.risk replay ----
def test_every_system_category_registers_evidence_paths():
    # missing registration → fails: a new system category without evidence_paths makes the model say "no evidence" again
    from gideon import notifycat
    exempt = {"klasso", "exs", "gmail", "gmail.child", "gmail.course", "school", "calendar.issue", "onboard", "usage.dashboard",
              "face.enroll", "gmail.private", "mycity"}   # conversation / family categories without machine evidence (face.enroll: the collage contains the child's face, ⛔ not readable by thread diagnosis;
              # gmail.private: bodies are the owner's bills / token links, ⛔ not readable by thread diagnosis;
              # mycity: the child's community-class reminders sent by Elsa, like klasso / exs / school)
    missing = [c.id for c in notifycat.load().categories.values() if c.id not in exempt and not c.evidence_paths]
    assert missing == []


def test_mycity_ops_evidence_paths_cover_watch_log_and_state():
    # removing mycity.ops evidence_paths or one entry → fails (login failures / format changes need watch.log and state.json)
    from gideon import notifycat
    p = notifycat.get("mycity.ops").evidence_paths
    assert any(x.endswith("/mycity/watch.log") for x in p) and any(x.endswith("/mycity/state.json") for x in p)
    assert notifycat.get("mycity").kind == "life"   # family-content categories use the exemption above, no evidence registered


def test_netsec_evidence_paths_cover_latest_cache_reports():
    # removing the netsec.* registration → fails
    from gideon import notifycat
    for cid in ("netsec.risk", "netsec.minor"):
        p = notifycat.get(cid).evidence_paths
        assert any(x.endswith("latest.json") for x in p) and any(x.endswith("/cache") for x in p) and any(x.endswith("/reports") for x in p)


def test_ctx_body_is_scrubbed_and_truncated():
    # _ctx_body without scrub / truncation → fails
    from gideon import notifyfeishu as NF
    out = NF._ctx_body("威胁名单过期 " + "x" * 5000)
    assert len(out) <= NF.CTX_BODY_MAX and out.startswith("威胁名单过期")
    assert "abcdefghijklmnopqrstuvwxyz123456" not in NF._ctx_body("api_key=abcdefghijklmnopqrstuvwxyz123456")


class _Hdr(dict):
    pass


class _Op:
    def __init__(self):
        self.methods = []

    def open(self, req, timeout=0):
        self.methods.append(req.get_method())

        class R:
            status = 200
            headers = _Hdr({"last-modified": "Wed, 28 Oct 2026 02:00:00 GMT"})
        return R()


def test_probe_upstream_head_only_public_https():
    # allowing http / LAN / credentials, or switching to GET → fails
    from gideon.gateway import readtools as RT
    op = _Op()
    r = RT.probe_url("https://www.spamhaus.org/drop/drop_v4.json", opener=op, resolver=lambda h: True)
    assert r["http_status"] == 200 and "28 Oct" in r["headers"]["last-modified"] and op.methods == ["HEAD"]
    assert RT.probe_url("http://x.org/a", opener=op, resolver=lambda h: True)["status"] == "rejected"
    assert RT.probe_url("https://u:p@x.org/a", opener=op, resolver=lambda h: True)["status"] == "rejected"
    assert RT.probe_url("https://127.0.0.1/a", opener=op)["status"] == "rejected"   # loopback is never probed


def test_netsec_risk_replay_cites_threat_feed_and_upstream_late(tmp_path, monkeypatch):
    # replay of a "threat feed stale" notification + owner "do it for me": old behaviour (no body in ctx / no evidence_paths / no probe tool) → no evidence → fails
    from gideon.gateway import readtools as RT
    mon = tmp_path / "hnm"
    (mon / "cache").mkdir(parents=True)
    (mon / "latest.json").write_text(json.dumps({"threat_feed": {"ok": False, "source_url": "https://www.spamhaus.org/drop/drop_v4.json",
                                                                 "age_hours": 81.2, "update_interval_hours": 24}}))
    (mon / "cache" / "dl.json").write_text(json.dumps({"downloaded_utc": "2026-10-25T07:00:00+00:00"}))
    ctx = {ROOT: {**CTX[ROOT], "category": "netsec.risk", "title": "威胁名单过期", "body": "Spamhaus DROP 已 81 小时未更新(阈值 24h)",
                  "evidence_paths": [str(mon / "latest.json"), str(mon / "cache")]}}
    (tmp_path / "notify_ctx.json").write_text(json.dumps(ctx))
    real = RT.probe_url
    monkeypatch.setattr(RT, "probe_url", lambda url, **k: real(url, opener=_Op(), resolver=lambda h: True))
    llm = FakeLlm(call("read_evidence_file", {"path": str(mon / "latest.json")}),
                  call("read_evidence_file", {"path": str(mon / "cache" / "dl.json")}),
                  call("probe_upstream", {"url": "https://www.spamhaus.org/drop/drop_v4.json"}),
                  {"content": "核实:latest.json threat_feed age_hours=81.2,cache 下载记录 10-25;上游 Last-Modified 10-28 才发布 → 上游晚发布致过期,非拉取坏了。重拉方案:回「做」后重拉并复查。"})
    tag, fs = drun((tmp_path, None, None), "你帮我做啊", llm)
    assert "81 小时未更新" in json.dumps(llm.seen[0], ensure_ascii=False)
    tools = [m["content"] for m in llm.seen[-1] if m["role"] == "tool"]
    assert any("age_hours" in t for t in tools) and any("2026-10-25" in t for t in tools) and any("last-modified" in t for t in tools)
    assert "上游晚发布" in fs.replies[0][1] and "threat_feed" in fs.replies[0][1]


def test_big_json_keeps_every_top_level_key(tmp_path):
    # a large json clipped to the first 24000 chars → later keys (threat_feed at line 1974 of latest.json) unreachable → fails (hit in practice)
    from gideon.gateway import readtools as RT
    f = tmp_path / "latest.json"
    f.write_text(json.dumps({"samples": ["x" * 100] * 1000, "threat_feed": {"age_hours": 81.2}}))
    r = RT.read_file(str(f), [str(f)])
    assert "threat_feed" in r["content"] and "81.2" in r["content"]


# ---------------------------------------------------------------- plain-language gate (replies must be understandable by a non-technical owner)

GOOD = ("结论:不是大问题,坏 IP 黑名单晚更新了一天,已经自己恢复。\n"
        "发生了什么:上游 81 小时才发一次新名单,我们 24 小时拉一次,所以显示「过期」。\n"
        "要你做什么:不用你做。\n"
        "细节:威胁名单 spamhaus_drop,最近一次拉取 06:00。")
TECH = ("【未通过审稿】Qwen 最后一版方案:GHSA-xxxx-1234 影响 /home/alex/pyenv/lib/site.py,见 refresh_feed() 的 PYSEC-2024-1 条目。"
        "审稿原话:未绑定解释器,建议重跑 pip show。")


@pytest.mark.parametrize("q,draft", [("威胁名单过期了怎么处理", "# netsec.risk\n" + TECH),
                                     ("swscan 团队仓库的漏洞怎么修", TECH * 2)])
def test_technical_reply_is_rewritten_to_three_plain_sections(reg, dirs, real_plain, q, draft):
    # replay of two real threads (netsec threat feed / swscan team repo): old behaviour = paste technical text + the "failed review" banner to the owner → fails;
    # new behaviour = three parts, ≤8 lines, no internal-process words, no ids / paths / function names in the conclusion
    from feishu_bot import plain
    real_plain["outs"].append(GOOD)
    tag, fs, _ = run_hi(ev(q), reg, dirs, refiner("unconverged", plan=draft, review="未绑定解释器,建议重跑 pip show", reviewer="claude"))
    out = fs.replies[0][1]
    assert real_plain["prompts"] and "上一版的问题" in real_plain["prompts"][0]
    assert len([x for x in out.splitlines() if x.strip()]) <= 8
    secs, _d = plain.split(out)
    assert secs["结论"] and secs["发生了什么"] and secs["要你做什么"]
    for bad in ("审稿", "Qwen", "最后一版", "GHSA", "PYSEC", "/home/", "refresh_feed()"):
        assert bad not in out
    assert "没把握" in out        # even a failed review is described in plain words


def test_rewrite_failing_falls_back_to_plain_template_never_raw_text(reg, dirs, real_plain):
    # all rewrites fail / model unavailable → code template from the original answer, never the raw technical text (removing the fallback → fails);
    # ⛔ no "withheld / ask me again" placeholder either; real content from the original answer is required (reverting to FALLBACK → fails)
    real_plain["outs"] += [TECH, "还是一大段没分段的话"]
    _, fs, _ = run_hi(ev("威胁名单过期了怎么处理"), reg, dirs, refiner("approved", plan=TECH))
    out = fs.replies[0][1]
    assert out.startswith("结论:") and "GHSA" not in out and "审稿" not in out
    assert "先不贴" not in out and "再问我一次" not in out and "解释器" in out


def test_already_plain_reply_is_not_rewritten(reg, dirs, real_plain):
    # a passing reply must not burn another model call (rewriting passing replies → fails)
    _, fs, _ = run_hi(ev("威胁名单过期了怎么处理"), reg, dirs, refiner("approved", plan=GOOD))
    assert real_plain["prompts"] == [] and "不用你做" in fs.replies[0][1]


def test_plain_problem_rules():
    from feishu_bot import plain
    assert plain.problem(GOOD) is None
    assert "三段" in plain.problem("结论:好\n发生了什么:x")                   # missing section
    assert "技术标识" in plain.problem(GOOD.replace("不是大问题", "GHSA-1234 不是大问题"))   # id in the conclusion
    assert "内部过程" in plain.problem(GOOD.replace("不用你做。", "不用你做,审稿过了。"))
    assert "太长" in plain.problem(GOOD + "\n" + "\n".join("多一行" for _ in range(6)))
    assert plain.problem(GOOD.replace("细节:威胁名单 spamhaus_drop", "细节:见 /home/x/a.py 的 f()")) is None   # technical identifiers allowed in the details line


# ---- threads started by the owner (no notify_ctx): "fix" still creates a backlog item instead of "no context found"
def test_fix_in_alex_topic_uses_gap_by_thread(tmp_path):
    (tmp_path / "gaps.json").write_text(json.dumps({"gaps": {"cg-597c1de8": {
        "id": "cg-597c1de8", "missing": "改 codex 模型", "original": "codex 用哪个模型,改成 gpt-6.1 terra",
        "thread": "om_alex_root", "message_id": "om_alex_root"}}}))
    bl = FakeBacklog()
    out = SB.handle_fix(tmp_path, "om_alex_root", "om_2", "alex", "修", lambda: bl)
    [it] = bl.items()
    assert it.id in out and "找不到" not in out
    assert "cg-597c1de8" in it.notes and it.auto is True


def test_fix_in_alex_topic_without_gap_uses_thread_text(tmp_path):
    bl = FakeBacklog()
    out = SB.handle_fix(tmp_path, "om_x", "om_2", "alex", "修", lambda: bl, thread_fn=lambda: "Alex: codex 改成 gpt-6.1 terra")
    [it] = bl.items()
    assert it.id in out and "gpt-6.1 terra" in it.notes
    assert "没读到" in SB.handle_fix(tmp_path, "om_y", "om_3", "alex", "修", lambda: bl)
