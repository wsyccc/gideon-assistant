# -*- coding: utf-8 -*-
"""System bot fix session: owner replies "修" ("fix") → a session fixes it itself → three-part reply in the thread; code change needed / not fixed → fall back to the backlog.

Chinese strings below are user-facing inputs/replies (by design)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B  # noqa: E402
from feishu_bot import egotool as EG  # noqa: E402
from feishu_bot import fixsession as FX  # noqa: E402
from feishu_bot import sysbot as SB  # noqa: E402
from feishu_bot.test_bot import FakeEx, FakeFs, FakeLlm  # noqa: E402
from feishu_bot.test_sysbot import ROOT, FakeBacklog, dirs, ev, reg  # noqa: E402,F401


def go(reg, dirs, fixer, text="修", bl=None):
    st, shared = dirs
    fs, bl = FakeFs(), bl if bl is not None else FakeBacklog()
    tag = B.handle_event(ev(text), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=lambda: FakeLlm(), state=st,
                         backlog_factory=lambda: bl, bot_id="system", shared=shared, fixer=fixer)
    return tag, fs, bl


class FakePage:
    """Fake ego page: the card-callback switch starts off and turns on only when clicked."""
    def __init__(self):
        self.on, self.closed = False, False

    def navigate(self, url, settle=0):
        self.url = url

    def evaluate(self, expr):
        return "卡片回调 " + ("已开启" if self.on else "未开启")

    def click(self, sel):
        self.on = True


def test_replay_8e25ab06_fix_session_clicks_in_ego_and_reports_three_parts(reg, dirs):
    # "修" doesn't start a session / session doesn't really run ego steps / reports fixed without read-back → red
    page, calls = FakePage(), []

    def fixer(ctx, thread, alex):
        calls.append(alex)
        out = EG.run_steps(page, [{"open": "https://open.larksuite.com/app"}, {"text": True}, {"click": "document.querySelector('x')"},
                                  {"text": True}])
        assert out["ok"] and "未开启" in out["results"][1]["text"] and "已开启" in out["results"][3]["text"]
        return FX.Fix("fixed", "卡片回调已开启", "后台里的回调开关原来是关的,我点开了", evidence="页面读回:卡片回调 已开启")

    tag, fs, bl = go(reg, dirs, fixer)
    texts = [r[1] for r in fs.replies]
    assert tag == "fix-scheduled" and calls == ["修"] and page.on and bl.items() == []
    assert any(t == SB.ACK for t in texts)                               # acks first (fixed short sentence, not rewritten)
    last = texts[-1]
    assert last.startswith("结论:卡片回调已开启") and "发生了什么:" in last and "要你做什么:不用你做" in last
    assert SB.load(dirs[1])[ROOT]["status"] == "fixed"


def test_fixed_twice_does_not_rerun_session(reg, dirs):
    # drop the fixed-dedup → red: a repeated "修" starts another session
    n = []
    fixer = lambda *a: n.append(1) or FX.Fix("fixed", "好了", evidence="读回ok")  # noqa: E731
    go(reg, dirs, fixer)
    _, fs, _ = go(reg, dirs, fixer, text="修")
    assert len(n) == 1


def test_need_code_falls_back_to_backlog_with_session_conclusion(reg, dirs):
    # need_code doesn't file a backlog item / item loses the session conclusion → red
    fixer = lambda *a: FX.Fix("need_code", "是 handler 少了判断", code_change="在 foo.py 加判空")  # noqa: E731
    _, fs, bl = go(reg, dirs, fixer)
    [it] = bl.items()
    assert it.auto and "foo.py 加判空" in it.notes and it.id in fs.replies[-1][1] and "是 handler 少了判断" in fs.replies[-1][1]


def test_need_alex_only_tells_him_one_thing_and_creates_nothing(reg, dirs):
    # need_alex wrongly files a backlog item / dumps raw content on the owner → red
    fixer = lambda *a: FX.Fix("need_alex", "要登录后台", todo="在 friday 的浏览器登录一次 Lark 开发者后台")  # noqa: E731
    _, fs, bl = go(reg, dirs, fixer)
    assert bl.items() == [] and "要你做什么:在 friday" in fs.replies[-1][1]
    assert ROOT not in SB.load(dirs[1])            # after doing it, the owner can reply "修" again to retry


def test_session_crash_or_none_falls_back_to_backlog_and_says_so(reg, dirs):
    # crashed session swallows "修" / doesn't say it failed → red
    def boom(*a):
        raise RuntimeError("x")
    _, fs, bl = go(reg, dirs, boom)
    assert len(bl.items()) == 1 and "没跑通" in fs.replies[-1][1]


def test_parse_rejects_unverified_fixed_and_bad_state():
    # fixed without read-back evidence / status not in enum / empty conclusion → must count as not fixed (red = a bare "fixed it" from the model is trusted)
    ok = {"status": "fixed", "conclusion": "好了", "evidence": "读回"}
    assert FX.parse(ok).status == "fixed"
    assert FX.parse({**ok, "evidence": ""}) is None
    assert FX.parse({**ok, "status": "done"}) is None
    assert FX.parse({**ok, "conclusion": " "}) is None
    assert FX.parse({"status": "need_code", "conclusion": "x"}) is None
    assert FX.parse("x") is None


def test_fix_runs_claude_first_with_full_tools_and_none_when_all_fail():
    # chain isn't claude→agy→codex (agy → codex once Claude stops) / tool tier isn't device / failure doesn't return None → red
    seen = {}

    def run(task, chain):
        seen.update(chain=chain, tools=task.tools, name=task.name)
        return SimpleNamespace(ok=True, data={"status": "fixed", "conclusion": "好", "evidence": "e"})
    fx = FX.fix("ctx", "thread", "修", run=run)
    assert seen == {"chain": ("claude", "agy", "codex"), "tools": "device", "name": "fix-session"} and fx.status == "fixed"
    assert FX.fix("c", "t", "修", run=lambda t, chain: SimpleNamespace(ok=False, data=None)) is None


def test_egotool_stops_on_failing_step_and_main_always_reports(capsys):
    # continues after a failed step / bad args not rejected / session error doesn't return error JSON → red
    class Bad(FakePage):
        def click(self, sel):
            raise RuntimeError("element not found")
    out = EG.run_steps(Bad(), [{"text": True}, {"click": "x"}, {"text": True}])
    assert not out["ok"] and len(out["results"]) == 1 and "step 1 failed" in out["error"]
    assert EG.main(["not json"], session=lambda s: {}) == 2
    assert EG.main(['[{"open":"u"}]'], session=lambda s: (_ for _ in ()).throw(OSError("tunnel"))) == 1
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["ok"] is False
