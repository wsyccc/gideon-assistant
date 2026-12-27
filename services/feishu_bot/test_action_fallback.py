# -*- coding: utf-8 -*-
"""An unsupported action does not dead-end:
- A security alert thread: Alex says "那你能记住吗 写到白名单里啥的 这个就不再报了", routing picked an action it could not take →
  bot.py replied a fixed "this step could not be executed". Wanted: "add to whitelist" in an alert thread goes to a system plan (propose → review → reply "做" → backlog item);
  any action not offered / not taken by its branch falls back to chat or a plan; the log records the picked action.
- Scan bot.py and the node modules: every fixed model-blocked line to Alex must give a way out (which message to reply to / what to say), ⛔ no more dead ends.
Fake Feishu / executor / model / reviewer throughout, ⛔ no network."""
from __future__ import annotations

import ast
import dataclasses
import json
import re
from pathlib import Path

import pytest

from feishu_bot import bot as B
from feishu_bot import listener as L
from feishu_bot import sysbot as SB
from feishu_bot.test_bot import FakeEx, FakeFs, FakeLlm
from feishu_bot.test_sysbot import ROOT, UNION, FakeBacklog, ev, refiner
from gideon.agents.runner import AgentResult
from gideon.config import Principal, registry

LINE = "那你能记住吗 写到白名单里啥的 这个就不再报了"      # original phrasing
# Notification context of that alert (server notify_ctx.json shape, body shortened)
NETSEC = {ROOT: {"category": "netsec.minor", "expert": "gideon-hosts", "bot": "system", "to": "alex",
                 "title": "家庭网络需复核 (1)", "service": "", "evidence": "", "ts": 1797336474,
                 "evidence_paths": ["~/services/home-network-monitor/latest.json"],
                 "body": "结论:家里某台设备「出现新的对外监听端口」1 条,复查后仍定不了,不是已确认入侵。\n"
                         "发生了什么:远端端口 8780,仅绑定本机 Tailscale 地址,由 Python 进程监听。"}}
DEAD = re.compile(r"未能执行|没有可执行的对应操作")
PLAN = "结论:可以登记成预期监听。\n发生了什么:8780 是 server 的通知接收端。\n要你做什么:回「做」我就去登记。"


@pytest.fixture
def reg():
    """Register Alex's union_id in the system bot as a feishu_system identity (as test_sysbot)."""
    r = registry()
    base = tuple(x for x in r.principals if x.kind != "feishu_system")
    return dataclasses.replace(r, principals=base + (Principal("feishu_system", UNION, "alex"),))


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    """No real model for the review / plain-speech gate: pass by default (cases swap in their own refine)."""
    from gideon.agents.high import HighResult
    monkeypatch.setattr(SB, "default_refine", lambda task, draft: HighResult("approved", plan=draft, review="ok", reviewer="codex"))
    monkeypatch.setattr(SB, "plainify", lambda t, rewrite=None, **k: t.strip())


@pytest.fixture
def dirs(tmp_path):
    (tmp_path / "notify_ctx.json").write_text(json.dumps(NETSEC, ensure_ascii=False))
    return L.system_state(tmp_path), tmp_path


def route(monkeypatch, action):
    """The model picks action this turn; None = model unavailable (degraded, code keywords)."""
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=False) if action is None
                        else AgentResult(ok=True, data={"actions": [action]}))


def turn(e, reg, dirs, rf, bl, llm=None):
    st, shared = dirs
    fs = FakeFs()
    fs.parts_readback = lambda first, rest: ["ok"]      # "做" is allowed only once every part of the plan is read back delivered
    tag = B.handle_event(e, fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: llm or FakeLlm({"content": "初稿"}),
                         state=st, backlog_factory=lambda: bl, bot_id="system", shared=shared, refine=rf)
    return tag, fs


# sys_fix / sys_do: the branch only knows the "修" / "做" confirm words, cannot take this line → used to land in the dead end;
# sys_cancel: no plan to cancel in the thread, not among available actions → used to answer "no executable action";
# dialogue / diagnose: answer one line, no plan; None: model unavailable, code keywords must still recognise a plan request
@pytest.mark.parametrize("picked", ["sys_fix", "sys_do", "sys_cancel", "coord_status", "dialogue", "diagnose", None])
def test_whitelist_line_in_netsec_topic_gets_reviewed_plan_then_do_schedules(reg, dirs, monkeypatch, capsys, picked):
    # Restoring the bot.py fallback to "这一步未能执行" / fixed line for unoffered actions / whitelist not rerouted to propose / is_plan_question not knowing whitelist → red
    if picked == "coord_status":   # the coordinator branch would answer itself; make it "not take" to see the fallback
        monkeypatch.setattr(B.coordbot, "handle", lambda *a, **k: None)
    route(monkeypatch, picked)
    calls, bl, llm = [], FakeBacklog(), FakeLlm({"content": "初稿"})
    tag, fs = turn(ev(LINE), reg, dirs, refiner("approved", plan=PLAN, calls=calls), bl, llm)
    out = "\n".join(r[1] for r in fs.replies)
    assert tag == "replied", out
    assert not DEAD.search(out) and "登记成预期监听" in out and SB.PLAN_CONFIRM in out and "回「做」" not in out   # the model's "reply 做" in the plan is removed
    # Both reviewer and answering model get the system's way (edit expected_listeners, sync the deployed copy)
    assert calls and "expected_listeners" in calls[0][0].prompt and "运行副本" in calls[0][0].prompt
    assert "expected_listeners" in json.dumps(llm.seen, ensure_ascii=False)
    assert B._load(dirs[1] / SB.PLANS_FILE, {})[ROOT]["status"] == "approved" and bl.items() == []
    log = capsys.readouterr().out
    assert "selected actions" in log and (picked is None or picked in log)       # the log carries the action name
    # A line without the bot tag would be read by a reviewer as received by Elsa → red
    assert any(x.startswith("feishu-bot[system]: ") and "selected actions" in x for x in log.splitlines())
    # Alex replies "做" → backlog item (plan text into item notes)
    route(monkeypatch, "sys_do")
    tag, fs = turn(ev("做", mid="om_2"), reg, dirs, refiner("approved", plan=PLAN), bl)
    [it] = bl.items()
    assert tag == "do-scheduled" and it.id in fs.replies[-1][1] and "登记成预期监听" in it.notes


def test_unsupported_action_outside_whitelist_falls_back_to_dialogue_not_dead_line(reg, dirs, monkeypatch, capsys):
    # Not a plan request + an action the branch cannot take → fall back to chat and answer; restoring the dead end → red
    route(monkeypatch, "sys_fix")
    tag, fs = turn(ev("这个端口是谁开的"), reg, dirs, refiner("approved"), FakeBacklog(), FakeLlm({"content": "是通知接收端在听。"}))
    out = "\n".join(r[1] for r in fs.replies)
    assert tag == "replied" and "通知接收端" in out and not DEAD.search(out)
    assert B._load(dirs[1] / SB.PLANS_FILE, {}).get(ROOT, {}).get("status") != "approved"   # pure Q&A: no plan review, no plan left that "做" could confirm
    assert "action sys_fix not possible here, falling back to dialogue" in capsys.readouterr().out


def test_fallen_action_is_told_to_model_as_not_executed(reg, dirs, monkeypatch):
    # On fallback the model does not know the step did not run and may answer "cancelled / confirmed" → prompt lacks the "not executed" note → red
    route(monkeypatch, "sys_cancel")             # no plan in the thread; sys_cancel is not an available action
    llm = FakeLlm({"content": "现在没有待取消的方案。"})
    tag, _ = turn(ev("取消吧"), reg, dirs, refiner("approved"), FakeBacklog(), llm)
    seen = json.dumps(llm.seen, ensure_ascii=False)
    assert tag == "replied" and "sys_cancel" in seen and "没执行" in seen


def test_fallen_note_names_only_unoffered_actions(reg, dirs, monkeypatch):
    # Only one of two actions unoffered: the prompt also calls the offered diagnose "unsuccessful" → red
    from feishu_bot import modelturn
    monkeypatch.setattr(modelturn, "IDLE_COMBINATIONS", {*modelturn.IDLE_COMBINATIONS, ("diagnose", "sys_cancel")})
    monkeypatch.setattr(B, "TURN_RUNNER", lambda task: AgentResult(ok=True, data={"actions": ["diagnose", "sys_cancel"]}))
    llm = FakeLlm({"content": "现在没有待取消的方案。"})
    turn(ev("取消吧"), reg, dirs, refiner("approved"), FakeBacklog(), llm)
    seen = json.dumps(llm.seen, ensure_ascii=False)
    assert "按「sys_cancel」处理没有成功" in seen


def test_fix_root_cause_with_dont_report_is_not_whitelisted(reg, dirs, monkeypatch):
    # "修一下,以后别再报了" = fix the root cause: treated as whitelisting (prompt carries the expected_listeners way) → hides the alert → red
    route(monkeypatch, "sys_fix")
    llm = FakeLlm({"content": "初稿"})
    turn(ev("修一下,以后别再报了"), reg, dirs, refiner("approved", plan=PLAN), FakeBacklog(), llm)
    assert "expected_listeners" not in json.dumps(llm.seen, ensure_ascii=False)


def test_fix_word_still_goes_to_fix_lane(reg, dirs, monkeypatch):
    # The fallback must not swallow normal routing: "修" still goes to the fix (files an item); the whitelist rewrite only touches whitelist wording → stealing the route → red
    route(monkeypatch, "sys_fix")
    bl = FakeBacklog()
    tag, _ = turn(ev("修"), reg, dirs, refiner("approved"), bl)
    assert tag == "fix-scheduled" and len(bl.items()) == 1


@pytest.mark.parametrize(("text", "want"), [
    (LINE, True), ("加到白名单", True), ("加白吧", True), ("以后别再报这个了", True), ("这个不要再提醒了", True), ("忽略这条吧", True),
    ("写进基线", True), ("记住它 以后别报了", True),
    # questions / negations / unrelated "记住" "基线" "推"
    ("这个端口是谁开的", False), ("是我的哪个机器 ip 地址是啥", False), ("报了几次", False),
    ("这个端口在白名单里吗", False), ("为什么加了白名单还在报？", False), ("别加白名单,先查原因", False),
    ("你记住了吗", False), ("基线是多少", False), ("以后不推荐这么做", False), ("它已经不再报了", False),
    # round 2: negations / statements
    ("这个不加白名单,先查进程", False), ("别加白", False), ("不用加白", False), ("别忽略这个", False),
    ("我已经加到白名单了", False), ("修好之后应该就不再报了", False), ("已经报了三次了 加到白名单吧", True),
    # round 3: statements / wants the root cause fixed
    ("重启后就不再报了", False), ("现在不再告警了", False), ("已不再报", False), ("不用再提醒我修了,我自己处理", False),
    ("修一下,以后别再报了", False), ("这个不用修,加到白名单", True),
    # re-review: errors / how-to / "white noise"
    ("修一下让它别再报错", False), ("怎么让它别再报错", False), ("增加白噪音", False), ("再加白色的", False),
    ("又收到基线变化的告警", False), ("收到白名单端口的通知", False), ("加进白名单的端口还在报", False), ("收进白名单吧", True)])
def test_whitelist_request_judgment(text, want):
    # The rule misses "记住 / 白名单 / 别再报", or treats a question / negation / unrelated line as a baseline change (forced plan + 900 s review) → red
    assert SB.is_whitelist_request(text) is want
    assert B.wants_sys_plan(text) is (want or bool(SB.PLAN_RE.search(text)))


@pytest.mark.parametrize("picked", ["sys_fix", None])
@pytest.mark.parametrize("status", ["approved", "scheduled"])
def test_whitelist_line_does_not_overwrite_live_plan(reg, dirs, monkeypatch, status, picked):
    # A plan awaiting "做" / already filed exists and "加白名单" is forced to propose → review overwrites plans.json (old "做" voided / scheduled lost) → red
    plan = {"status": status, "plan": "旧方案", "src_mid": "om_0", "reply_mid": "om_r0", "reply_mids": ["om_r0"], "shown_ts": 1.0,
            **({"backlog_id": "bl-00000001"} if status == "scheduled" else {})}
    (dirs[1] / SB.PLANS_FILE).write_text(json.dumps({ROOT: plan}, ensure_ascii=False))
    route(monkeypatch, picked)          # None = model unavailable (degraded) must not overwrite either
    calls = []
    tag, fs = turn(ev(LINE), reg, dirs, refiner("approved", plan=PLAN, calls=calls), FakeBacklog(), FakeLlm({"content": "旧方案还在等你回「做」。"}))
    assert tag == "replied" and calls == [] and not DEAD.search("\n".join(r[1] for r in fs.replies))
    assert B._load(dirs[1] / SB.PLANS_FILE, {})[ROOT] == plan


def test_whitelist_hint_picks_netsec_listener_registry():
    # A security alert lacks the expected_listeners / deployed-copy way, or another category gets the security way → red
    hint = SB.whitelist_hint(NETSEC[ROOT])
    assert "expected_listeners" in hint and "~/services/home-network-monitor/config.json" in hint and "按钮卡上确认" in hint
    other = SB.whitelist_hint({"category": "hosts.disk"})
    assert "expected_listeners" not in other and "按钮卡上确认" in other


def _say_text(call: ast.Call) -> str:
    if not call.args:
        return ""
    a = call.args[0]
    parts = [a] if isinstance(a, ast.Constant) else list(getattr(a, "values", ()))
    if isinstance(a, ast.IfExp):
        parts = [a.body, a.orelse]
    return "".join(str(p.value) for p in parts if isinstance(p, ast.Constant))


def _is_say(node) -> bool:
    if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
        return False
    f = node.value.func
    return (f.id if isinstance(f, ast.Name) else getattr(f, "attr", "")) == "say"      # say(…) / turn.say(…)


EXIT = re.compile(r"回复|请.{0,8}(核对|说|回|点)|说「|要撤请说")


def test_bot_has_no_dead_end_fixed_lines_to_alex():
    # Scan bot.py and the per-turn node modules: a fixed line with no way out ("could not be executed / no executable action") in say(), or a model-blocked preceded by a line
    # not telling Alex the next step (which to reply to / what to say) → red. Putting the fixed line back makes it red
    here = Path(B.__file__).parent
    blocked = 0
    for path in (Path(B.__file__), *sorted(here.glob("turn*.py"))):
        tree = ast.parse(path.read_text())
        says = [n.value for n in ast.walk(tree) if _is_say(n)]
        assert [t for t in map(_say_text, says) if DEAD.search(t)] == [], path.name
        for node in ast.walk(tree):
            for field in ("body", "orelse", "finalbody"):
                stmts = getattr(node, field, None)
                if not isinstance(stmts, list):
                    continue
                for i, s in enumerate(stmts):
                    if isinstance(s, ast.Return) and isinstance(s.value, ast.Constant) and s.value.value == "model-blocked":
                        blocked += 1
                        prev = stmts[i - 1] if i else None
                        assert prev is not None and _is_say(prev), f"{path.name}:{s.lineno} no reply to Alex before model-blocked"
                        text = _say_text(prev.value)
                        assert EXIT.search(text), f"{path.name}:{s.lineno} fixed line gives no way out: {text}"
    assert blocked >= 5          # the scan really reaches these branches (renamed / empty scan → red)


@pytest.mark.parametrize(("picked", "kept"), [("idle_publish", False), ("dialogue", True)])
def test_fallen_dialogue_does_not_take_images_into_sell_inbox(monkeypatch, tmp_path, picked, kept):
    # An unoffered action (idle_publish with nothing on sale) falls back to chat and the attached image ⛔ must not be quietly saved to the resale inbox (model-blocked had no side effects) → red;
    # one the model picked as chat anyway keeps collecting images (control)
    from feishu_bot import test_bot as TB
    from feishu_bot.test_idle_sell_bot import Store
    from gideon.idle import sell as SELL

    r = registry()
    reg_ = dataclasses.replace(r, principals=(*(x for x in r.principals if x.kind != "feishu"), Principal("feishu", TB.ALEX, "alex")))
    monkeypatch.setattr(B, "SELL_CTX", lambda st, fs: SELL.Ctx(
        store=st, fetch=lambda m, k: b"", send_preview=lambda it: "", inbox=SELL.Inbox(tmp_path / "inbox.json"),
        photo_root=tmp_path / "p"))
    route(monkeypatch, picked)
    e = TB.ev("这个是什么", msg_type="post", images=[{"mid": "om_1", "key": "img_1"}])
    tag = B.handle_event(e, fs=TB.FakeFs(), reg=reg_, executor=TB.FakeEx(reg_), llm_factory=lambda: FakeLlm({"content": "是一张图。"}),
                   state=tmp_path, idle_store=Store())
    assert tag == "replied" and bool(SELL.Inbox(tmp_path / "inbox.json").peek("alex")) is kept, tag
