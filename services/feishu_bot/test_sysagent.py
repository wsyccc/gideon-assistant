# -*- coding: utf-8 -*-
"""System-bot thread investigation chain: the Qwen tool loop answers first; failing the exit gate escalates to the Codex → Claude read-only investigation.
Chinese strings are bot inputs / expected replies / prompt fragments (Chinese by design)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

from feishu_bot import bot as B
from feishu_bot import sysagent as SA
from feishu_bot import test_sysbot as TS
from feishu_bot.test_bot import FakeLlm, call
from gideon.agents.base import AgentResult, AgentTask

reg = TS.reg          # reuse fixture
dirs = TS.dirs
_no_real_review = TS._no_real_review

#: Real files for evidence verification: the evidence in GOOD / BEST quotes lines / screenshots from here
def _materialize_evidence() -> Path:
    """Evidence dir: checkin.log is in the repo; report.jsonl / step3.png are synthetic samples generated into a temp dir at import (the public repo ships no jsonl / images)."""
    import shutil
    import tempfile
    d = Path(tempfile.mkdtemp(prefix="sysagent-ev-")) / "sysagent-ev"
    shutil.copytree(Path(__file__).parent / "testdata" / "sysagent-ev", d)
    (d / "report.jsonl").write_text(
        '{"ts": "2026-11-13T04:15:00", "client": "10.0.1.248", "udp_8900_targets": 208, "note": "大量 UDP 8900"}\n',
        encoding="utf-8")
    (d / "step3.png").write_bytes(bytes.fromhex("89504e470d0a1a0a" "0000000d4948445200000001"))
    return d


EVD = _materialize_evidence()
CHK = SA.Checker((str(EVD),))
GOOD_EV = [{"file": str(EVD / "checkin.log"), "quote": "第 3 步 点击分享海报 → 进入网页页", "saw": "点击分享海报后进入网页页"},
           {"file": str(EVD / "step3.png"), "saw": "画啦啦广告弹窗盖住首页"}]
GOOD = {"conclusion": "首页弹出了画啦啦广告,点分享海报点进了广告页",
        "what_happened": "第 3 步截图里首页盖着画啦啦的弹窗,分享按钮那一下点到了弹窗上;下一步只看页面类型就当成功了",
        "evidence": GOOD_EV,
        "done": "读了这次打卡日志和三张截图", "todo_for_alex": "不用你做", "action": "none", "fix_note": "", "reads": []}


def caps_reg():
    def c(i, kind, status="enabled"):
        return SimpleNamespace(id=i, title=i, kind=kind, status=status, enabled=status == "enabled")
    return SimpleNamespace(capabilities=(c("hosts.reachability", "read"), c("notify.owner_push", "write"),
                                         c("ha.notify", "read", "proposed")))


# ---------------------------------------------------------------- parse (code validation + rewrite)

def test_parse_accepts_answer_with_evidence():
    a = SA.parse(GOOD, "codex", check=CHK)
    assert a and a.action == "none" and len(a.evidence) == 2 and a.backend == "codex"


def test_parse_rejects_no_evidence_or_no_conclusion():
    # removing the "at least one evidence item" check → fails: an answer that only restates the card (read nothing) would pass
    assert SA.parse(dict(GOOD, evidence=[]), check=CHK) is None
    assert SA.parse(dict(GOOD, evidence="读了日志"), check=CHK) is None
    assert SA.parse(dict(GOOD, conclusion=""), check=CHK) is None
    assert SA.parse("不是 JSON", check=CHK) is None


def test_manual_todo_is_rewritten_to_fix():
    # real case: "open the app yourself and share" → code rewrites to fix and the todo becomes "nothing for you"; removing the MANUAL_RE rewrite → fails
    a = SA.parse(dict(GOOD, todo_for_alex="你手动打开豌豆 App 分享一下", action="none"), check=CHK)
    assert a.action == "fix" and a.todo == SA.NO_TODO and "手动打开豌豆" in a.fix_note
    assert "手动" not in SA.render(a).split("要你做什么:")[1]


def test_render_three_sections_with_evidence():
    out = SA.render(SA.parse(GOOD, check=CHK))
    lines = out.splitlines()
    assert lines[0].startswith("结论:") and lines[1].startswith("发生了什么:") and lines[-1].startswith("要你做什么:")
    assert "画啦啦" in out and "我已做的:" in out


def test_render_passes_plain_gate():
    # the three-part reply must pass the plain-language gate unchanged (⛔ a rewrite / template would lose the evidence)
    from gideon import plainout
    assert plainout.problem(SA.render(SA.parse(GOOD, check=CHK))) is None
    assert plainout.problem(SA.render(SA.parse(dict(GOOD, action="fix", fix_note="改 phase1 的页面判据"), check=CHK))) is None


# ---------------------------------------------------------------- investigate (order / tool tier / proxied capabilities)

def test_investigate_runs_codex_then_claude_inspect_readonly(tmp_path):
    # fails if the cloud order starts with Qwen again, the tool tier is not read-only inspect, or no readable dirs are given
    seen = []

    def run(task, chain=None):
        seen.append((task, chain))
        return AgentResult(ok=True, backend="codex", data=GOOD, text="{}")
    a = SA.investigate(None, "ctx", "thread", "你帮我看看 为啥", reg=caps_reg(), run=run, root_dirs=(str(tmp_path), str(EVD)))
    task, chain = seen[0]
    assert a and chain == ("codex", "agy", "claude") and task.tools == "inspect" and task.read_only   # runner.CLOUD_CHAIN(bl-091a6af9)
    assert task.add_dirs == (str(tmp_path), str(EVD)) and "你帮我看看 为啥" in task.prompt and str(tmp_path) in task.prompt


def test_investigate_runs_only_enabled_read_caps_then_asks_again(tmp_path):
    # proxying write / disabled capabilities → fails; proxied results missing from the second round → fails
    calls, ran = [], []

    def run(task, chain=None):
        calls.append(task.prompt)
        if len(calls) == 1:
            return AgentResult(ok=True, backend="codex", data=dict(GOOD, reads=[
                {"cap": "hosts.reachability", "params": {"host": "rusty"}},
                {"cap": "notify.owner_push", "params": {"text": "x"}},
                {"cap": "ha.notify", "params": {}}]))
        return AgentResult(ok=True, backend="codex", data=GOOD)
    a = SA.investigate(None, "ctx", "t", "为啥", reg=caps_reg(), run=run, root_dirs=(str(tmp_path), str(EVD)),
                       read_fn=lambda c, p: ran.append(c) or {"up": True})
    assert a and ran == ["hosts.reachability"] and len(calls) == 2
    assert "系统已代跑" in calls[1] and '"up": true' in calls[1]


def test_investigate_failure_returns_none(tmp_path):
    assert SA.investigate(None, "c", "t", "为啥", reg=caps_reg(), root_dirs=(),
                          run=lambda task, chain=None: AgentResult(ok=False)) is None
    assert SA.investigate(None, "c", "t", "为啥", reg=caps_reg(), root_dirs=(),
                          run=lambda task, chain=None: AgentResult(ok=True, data=dict(GOOD, evidence=[]))) is None


def test_roots_skip_credentials_and_include_evidence(tmp_path):
    # making agents (credential copies / CODEX_HOME) readable → fails
    st, home = tmp_path / "state", tmp_path / "home"
    for d in ("agents", "worktrees", "logs", "feishu"):
        (st / d).mkdir(parents=True)
    ev = home / "services" / "android-checkin" / "state"
    ev.mkdir(parents=True)
    (home / ".pm2" / "logs").mkdir(parents=True)
    r = SA.roots({"evidence_paths": ["~/services/android-checkin/state", "/nope"]}, state=st, home=home)
    assert str(st / "logs") in r and str(st / "feishu") in r and str(ev) in r and str(home / ".pm2" / "logs") in r
    assert not any(x.endswith("/agents") or x.endswith("/worktrees") for x in r) and "/nope" not in r


# ---------------------------------------------------------------- backend tool tier

def test_codex_inspect_profile_reads_roots_sees_images_no_network(tmp_path):
    # fails if the inspect tier allows writes / network, disables image viewing, or omits readable dirs
    from gideon.agents import codex as CX
    t = AgentTask(name="x", prompt="p", tools="inspect", add_dirs=(str(tmp_path),))
    cfg = CX.config_toml(t, tmp_path / "cwd", "")
    assert f'"{tmp_path.resolve()}" = "read"' in cfg and "enabled = false" in cfg
    assert "view_image = false" not in cfg and "shell_tool = false" not in cfg
    assert "workspace" not in cfg and "danger" not in cfg


def test_claude_inspect_argv_readonly_tools(tmp_path):
    # fails if Edit / Write / Bash are allowed (Bash bypasses Read denies, git show --output writes) or secret files are not denied
    from gideon.agents import claude as CL
    pin = tmp_path / "lock_pin.txt"
    t = AgentTask(name="x", prompt="p", tools="inspect", add_dirs=(str(tmp_path),), deny_paths=(str(pin),))
    argv = CL.argv_for("claude", t)
    allow = argv[argv.index("--allowedTools") + 1]
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob" and allow == "Read,Grep,Glob"   # ⛔ Bash (git show --output can write)
    assert argv[argv.index("--add-dir") + 1] == str(tmp_path) and "dontAsk" in argv
    assert argv[argv.index("--disallowedTools") + 1] == f"Read(/{pin})"
    (tmp_path / ".venv").mkdir()
    argv = CL.argv_for("claude", AgentTask(name="x", prompt="p", tools="inspect", deny_paths=(str(tmp_path / ".venv"),)))
    assert argv[argv.index("--disallowedTools") + 1] == f"Read(/{tmp_path}/.venv/**)"


def test_codex_inspect_denies_secret_files(tmp_path):
    from gideon.agents import codex as CX
    pin = tmp_path / "lock_pin.txt"
    cfg = CX.config_toml(AgentTask(name="x", prompt="p", tools="inspect", add_dirs=(str(tmp_path),), deny_paths=(str(pin),)), tmp_path / "cwd", "")
    assert f'"{pin.resolve()}" = "deny"' in cfg
    # symlinks are ⛔ not resolved to their target for deny (that would deny normal dirs too; verified with codex sandbox)
    (tmp_path / "out").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "out")
    cfg = CX.config_toml(AgentTask(name="x", prompt="p", tools="inspect", add_dirs=(str(tmp_path),), deny_paths=(str(tmp_path / "link"),)), tmp_path / "cwd", "")
    assert f'"{(tmp_path / "out").resolve()}" = "deny"' not in cfg


def test_secret_files_found_and_passed_to_task(tmp_path):
    # lock-screen PIN / token files in evidence dirs must be denied one by one; removing deny_paths → fails
    (tmp_path / "state").mkdir()
    for n in ("lock_pin.txt", "run.log", "a.png"):
        (tmp_path / "state" / n).write_text("x")
    (tmp_path / "deep" / "x").mkdir(parents=True)
    (tmp_path / "deep" / "x" / "codex-token.json").write_text("x")
    keep, found = SA.secret_files((str(tmp_path),))
    assert keep == (str(tmp_path),)
    assert str(tmp_path / "state" / "lock_pin.txt") in found and str(tmp_path / "deep" / "x" / "codex-token.json") in found
    assert not any(f.endswith(("run.log", "a.png")) for f in found)
    seen = []
    SA.investigate(None, "c", "t", "为啥", reg=caps_reg(), root_dirs=(str(tmp_path), str(EVD)),
                   run=lambda task, chain=None: seen.append(task) or AgentResult(ok=False))
    assert str(tmp_path / "state" / "lock_pin.txt") in seen[0].deny_paths


def test_roots_take_evidence_dirs_from_current_category(tmp_path, monkeypatch):
    # an old notification without the screenshot dir gets the category's current registration (shots added in config/notify.toml); using only the notification's record → fails
    from gideon import notifycat
    shots = tmp_path / "shots"
    shots.mkdir()
    cat = SimpleNamespace(evidence_paths=(str(shots),))
    monkeypatch.setattr(notifycat, "load", lambda *a, **k: SimpleNamespace(categories={"checkin.failed": cat}))
    r = SA.roots({"category": "checkin.failed", "evidence_paths": []}, state=tmp_path / "nostate", home=tmp_path)
    assert str(shots) in r


# ---------------------------------------------------------------- bot.py wiring

def _agent(ans, seen=None):
    def go(ctx, ctx_text, thread_text, question, **kw):
        if seen is not None:
            seen.append((ctx, ctx_text, question))
        return ans
    return go


UNSURE_QWEN = {"content": "结论:目前无法判断是哪个软件。\n发生了什么:现有材料没有这台电脑的告警。\n要你做什么:请把那条关于 248 的原始告警内容和发生时间发给我。"}


def test_qwen_answers_first_and_good_answer_stops_chain(reg, dirs, monkeypatch):
    # Qwen first, Codex / Claude only if it fails. Qwen used tools and answered confidently → no escalation; cloud-first / unconditional escalation → fails
    seen = []
    monkeypatch.setattr(B, "SYS_AGENT", _agent(SA.parse(GOOD, "codex", check=CHK), seen))
    llm = FakeLlm(call("hosts__reachability", {}), {"content": "结论:Rusty 在线。\n发生了什么:刚探测过能连上。\n要你做什么:不用你做"})
    tag, fs, _ = TS.run(TS.ev("Rusty 现在在线吗"), reg, dirs, llm)
    assert tag == "replied" and llm.seen and not seen and "Rusty 在线" in fs.replies[-1][1]


def test_qwen_unsure_or_asks_material_escalates_to_cloud(reg, dirs, monkeypatch):
    # replay: Qwen replied "cannot tell… send me the original alert" → code escalates and the investigation answer replaces it;
    # the previous tier's answer must be passed to the cloud tier. Removing the exit gate → fails (owner gets "send me the alert")
    seen, kw = [], {}

    def agent(ctx, ctx_text, thread_text, question, **k):
        seen.append(question)
        kw.update(k)
        return SA.parse(GOOD, "codex", check=CHK)
    monkeypatch.setattr(B, "SYS_AGENT", agent)
    llm = FakeLlm(call("hosts__reachability", {}), UNSURE_QWEN)
    tag, fs, _ = TS.run(TS.ev("你帮我看看 为啥"), reg, dirs, llm)
    assert tag == "agent" and llm.seen and seen == ["你帮我看看 为啥"]
    assert "画啦啦" in fs.replies[-1][1] and not any("发给我" in t for _, t in fs.replies)
    assert "请把那条关于 248" in kw["tried"] and "hosts.reachability" in kw["tried"]


def test_qwen_question_without_any_tool_escalates(reg, dirs, monkeypatch):
    # a question with no successful tool call = no verifiable evidence → escalate; "ok thanks" does not. Removing "escalate without evidence" → fails
    seen = []
    monkeypatch.setattr(B, "SYS_AGENT", _agent(SA.parse(GOOD, check=CHK), seen))
    tag, _, _ = TS.run(TS.ev("这个设备是哪台"), reg, dirs, FakeLlm({"content": "结论:是一台电脑。\n发生了什么:x\n要你做什么:不用你做"}))
    assert tag == "agent" and seen
    seen.clear()
    tag, _, _ = TS.run(TS.ev("好的收到", mid="om_2"), reg, dirs, FakeLlm({"content": "结论:好的。\n发生了什么:无\n要你做什么:不用你做"}))
    assert tag == "replied" and not seen


def test_agent_fix_goes_to_fix_flow_not_alex(reg, dirs, monkeypatch):
    # agent decides a fix is needed (or wants the owner to do it manually) → code hands it to the fix flow; the reply ⛔ never asks the owner to do it. Removing the fix branch → fails
    ans = SA.parse(dict(GOOD, todo_for_alex="你手动分享一下", fix_note="phase1 要先关弹窗、按标题认页面"), check=CHK)
    monkeypatch.setattr(B, "SYS_AGENT", _agent(ans))
    tag, fs, bl = TS.run(TS.ev("你帮我看看 为啥"), reg, dirs, FakeLlm(UNSURE_QWEN))
    [it] = bl.items()
    assert tag == "agent-fix" and "先关弹窗" in it.notes and it.auto is True
    assert any(it.id in t for _, t in fs.replies) and not any("你手动" in t for _, t in fs.replies)


def test_all_tiers_fail_gives_honest_reply_not_material_request(reg, dirs, monkeypatch):
    # no tier passed: ⛔ never forward Qwen's "send me the alert"; forwarding it → fails
    monkeypatch.setattr(B, "SYS_AGENT", _agent(None))
    tag, fs, _ = TS.run(TS.ev("这是怎么回事"), reg, dirs, FakeLlm(UNSURE_QWEN))
    assert tag == "replied" and not any("发给我" in t or "无法判断" in t for _, t in fs.replies)
    assert "不编" in fs.replies[-1][1]


def test_cloud_none_keeps_confident_qwen_answer(reg, dirs, monkeypatch):
    # escalated only for "no tool call" and both cloud tiers produced nothing: send Qwen's confident answer as is, not "could not find out"
    monkeypatch.setattr(B, "SYS_AGENT", _agent(None))
    llm = FakeLlm({"content": "Qwen 的回答"})
    tag, fs, _ = TS.run(TS.ev("这是怎么回事"), reg, dirs, llm)
    assert tag == "replied" and llm.seen and fs.replies[-1][1].startswith("Qwen 的回答")
    assert SA.UNVERIFIED in fs.replies[-1][1]          # an answer sent without evidence must be marked as inferred; removing the mark → fails


def test_agent_crash_falls_back_to_qwen(reg, dirs, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(B, "SYS_AGENT", boom)
    llm = FakeLlm({"content": "Qwen 的回答"})
    tag, _, _ = TS.run(TS.ev("这是怎么回事"), reg, dirs, llm)
    assert tag == "replied"


def test_fix_word_still_code_path_before_agent(reg, dirs, monkeypatch):
    # the "fix" confirmation word still creates a backlog item in code, bypassing the investigation agent
    seen = []
    monkeypatch.setattr(B, "SYS_AGENT", _agent(SA.parse(GOOD, check=CHK), seen))
    tag, _, _ = TS.run(TS.ev("修"), reg, dirs, FakeLlm())
    assert tag == "fix-scheduled" and not seen


def test_system_qwen_client_down_escalates_to_cloud_investigation(reg, dirs, monkeypatch):
    # Qwen client cannot be built → go straight to Codex → Claude read-only investigation; no result from either → plain "could not answer",
    # ⛔ no plain-text Codex / Claude restatement (restoring cloud_answer → fails; not escalating → fails)
    from feishu_bot.test_bot import FakeEx, FakeFs
    from gideon.gateway.llm import LLMUnavailable
    seen, inv = [], []
    monkeypatch.setattr(B, "RUN_AGENT", lambda task, backends=None, chain=None: seen.append(chain) or AgentResult(ok=True, text="复述"))

    def down():
        raise LLMUnavailable("down")
    st, shared = dirs
    monkeypatch.setattr(B, "SYS_AGENT", _agent(SA.parse(GOOD, "codex", check=CHK), inv))
    fs = FakeFs()
    tag = B.handle_event(TS.ev("这是啥"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=down, state=st,
                         backlog_factory=TS.FakeBacklog, bot_id="system", shared=shared)
    assert tag == "agent" and inv and "画啦啦" in fs.replies[-1][1]
    monkeypatch.setattr(B, "SYS_AGENT", _agent(None))
    fs = FakeFs()
    tag = B.handle_event(TS.ev("这是啥", mid="om_2"), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=down, state=st,
                         backlog_factory=TS.FakeBacklog, bot_id="system", shared=shared)
    assert tag == "llm-unavailable" and not seen and "十分钟" in fs.replies[-1][1]


def test_lan_hint_reaches_qwen_and_cloud(reg, dirs, monkeypatch):
    # device hints computed by code (device table + scans) must reach both the Qwen prompt and the cloud context; missing either → fails
    kw = {}

    def agent(ctx, ctx_text, thread_text, question, **k):
        kw["ctx_text"] = ctx_text
        return SA.parse(GOOD, check=CHK)
    monkeypatch.setattr(B, "SYS_AGENT", agent)
    from feishu_bot import lanhint
    monkeypatch.setattr(B, "LAN_HINT", lambda q: lanhint.Hint("【线索】10.0.1.248 = 「我的电脑」", (("10.0.1.248", "我的电脑"),))
                        if "248" in q else lanhint.Hint())
    llm = FakeLlm(UNSURE_QWEN)
    tag, fs, _ = TS.run(TS.ev("248 那台电脑怎么回事"), reg, dirs, llm)
    assert "我的电脑" in llm.seen[0][-1]["content"] and "我的电脑" in kw["ctx_text"]
    # cloud answer omits the router's device name → code adds a line; removing name_line → fails
    assert tag == "agent" and "248 是路由器里叫「我的电脑」的那台" in fs.replies[-1][1]


def test_secret_scan_over_cap_drops_root(tmp_path, monkeypatch):
    # a dir that cannot be fully scanned is refused whole (fail closed); partial acceptance → fails
    big, small = tmp_path / "big", tmp_path / "small"
    for d in (big, small):
        d.mkdir()
    for i in range(6):
        (big / f"f{i}.log").write_text("x")
    monkeypatch.setattr(SA, "SCAN_CAP", 4)
    keep, _ = SA.secret_files((str(big), str(small)))
    assert keep == (str(small),)


def test_evidence_file_does_not_open_parent(tmp_path):
    # opening the parent of a file evidence path (e.g. gideon.db in the state dir) would expose agents credentials → fails
    st, home = tmp_path / "state", tmp_path / "home"
    (st / "agents").mkdir(parents=True)
    (st / "gideon.db").write_text("x")
    home.mkdir()
    r = SA.roots({"evidence_paths": [str(st / "gideon.db"), str(st), str(home)]}, state=st, home=home)
    assert str(st) not in r and str(home) not in r and not any("agents" in x or x.endswith("gideon.db") for x in r)


def test_codex_answer_without_evidence_falls_to_next_cloud_tier(tmp_path):
    # Codex answered without evidence → the next tier (agy) investigates from scratch (not straight back to Qwen); giving up after one tier → red
    chains = []

    def run(task, chain=None):
        chains.append(chain)
        if chain[0] == "codex":
            return AgentResult(ok=True, backend="codex", data=dict(GOOD, evidence=[]))
        return AgentResult(ok=True, backend=chain[0], data=GOOD)
    a = SA.investigate(None, "c", "t", "为啥", reg=caps_reg(), root_dirs=(str(tmp_path), str(EVD)), run=run)
    assert a and a.backend == "agy" and chains == [("codex", "agy", "claude"), ("agy", "claude")]


def test_cloud_order_follows_active_chain_before_month_end(tmp_path, monkeypatch):
    # in the claude-first window claude comes before agy (config/engine_prefs.toml): escalation follows the order at that moment, ⛔ a static CLOUD index (would skip agy) → red
    from gideon.agents import enginepref as EP, runner as AR
    monkeypatch.setattr(AR, "_wall", lambda: EP.claude_first_until() - 3600)
    chains = []

    def run(task, chain=None):
        chains.append(chain)
        if chain[0] != "agy":
            return AgentResult(ok=True, backend=chain[0], data=dict(GOOD, evidence=[]))
        return AgentResult(ok=True, backend="agy", data=GOOD)
    a = SA.investigate(None, "c", "t", "为啥", reg=caps_reg(), root_dirs=(str(tmp_path), str(EVD)), run=run)
    assert a and a.backend == "agy" and chains == [("codex", "claude", "agy"), ("claude", "agy"), ("agy",)]


def test_symlinks_and_dependency_dirs_are_denied(tmp_path):
    # unscanned dependency dirs / symlinks still readable = credentials leak to the cloud → fails
    (tmp_path / ".venv" / "lib").mkdir(parents=True)
    (tmp_path / "out").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "out")
    _, deny = SA.secret_files((str(tmp_path),))
    assert str(tmp_path / ".venv") in deny and str(tmp_path / "link") in deny


def test_plain_question_with_fix_verdict_does_not_auto_fix(reg, dirs, monkeypatch):
    # ordinary query (not asking for a cause / fix) judged to need a fix: ⛔ no automatic fix, only the "reply fix" offer; removing wants_fix → fails
    monkeypatch.setattr(B, "SYS_AGENT", _agent(SA.parse(dict(GOOD, action="fix", fix_note="改判据"), check=CHK)))
    tag, fs, bl = TS.run(TS.ev("这个设备是哪台"), reg, dirs, FakeLlm(UNSURE_QWEN))
    assert tag == "agent" and not bl.items() and SA.OFFER in fs.replies[-1][1] and SA.FIXING not in fs.replies[-1][1]


def test_superseded_before_fix_does_not_start_fix(reg, dirs, monkeypatch):
    # a new message in the thread after the ack: ⛔ no fixer / backlog item (the diagnosis is no longer sent separately first); removing the cancelled check → fails
    from feishu_bot.test_bot import FakeEx, FakeFs
    monkeypatch.setattr(B, "SYS_AGENT", _agent(SA.parse(dict(GOOD, action="fix", fix_note="改判据"), check=CHK)))
    st, shared = dirs
    bl, flag, ran = TS.FakeBacklog(), {"new": False}, []

    class Fs(FakeFs):
        def reply_text(self, mid, text, **kw):        # ack just sent, a new message arrives in the thread
            flag["new"] = True
            return super().reply_text(mid, text, **kw)
    ev = dict(TS.ev("你帮我看看 为啥"), cancelled=lambda: flag["new"])
    tag = B.handle_event(ev, fs=Fs(), reg=reg, executor=FakeEx(reg), llm_factory=lambda: FakeLlm(UNSURE_QWEN), state=st,
                         backlog_factory=lambda: bl, bot_id="system", shared=shared, fixer=lambda *a: ran.append(1))
    assert tag == "superseded" and not bl.items() and not ran


def test_prompt_and_read_results_scrubbed_for_cloud(tmp_path):
    # tokens from the thread / proxied results reaching the cloud unredacted → fails
    seen = []

    def run(task, chain=None):
        seen.append(task.prompt)
        if len(seen) == 1:
            return AgentResult(ok=True, backend="codex", data=dict(GOOD, reads=[{"cap": "hosts.reachability", "params": {}}]))
        return AgentResult(ok=True, backend="codex", data=GOOD)
    SA.investigate(None, "ctx password=hunter2", "Bearer abcdefgh12345678", "为啥", reg=caps_reg(), run=run,
                   root_dirs=(str(tmp_path), str(EVD)), read_fn=lambda c, p: {"api_key": "sk-" "abcdefghijklmnopqrstuvwx"})
    assert seen and not any("hunter2" in p or "abcdefgh12345678" in p or "sk-abcdefghijklmnop" in p for p in seen)


def test_secret_dir_and_env_variants_denied(tmp_path):
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "a.txt").write_text("x")
    for n in (".env.local", "claude_env.sh", "app.log"):
        (tmp_path / n).write_text("x")
    _, deny = SA.secret_files((str(tmp_path),))
    assert str(tmp_path / "secrets") in deny and str(tmp_path / ".env.local") in deny and str(tmp_path / "claude_env.sh") in deny
    assert str(tmp_path / "app.log") not in deny


def test_action_request_skips_investigation(reg, dirs, monkeypatch):
    # action requests like "restart it": even if Qwen is unsure, ⛔ do not escalate to the read-only investigation (it would end the turn and swallow the write-confirmation flow); removing wants_action → fails
    seen = []
    monkeypatch.setattr(B, "SYS_AGENT", _agent(SA.parse(GOOD, check=CHK), seen))
    llm = FakeLlm(UNSURE_QWEN)
    TS.run(TS.ev("重启一下这个服务"), reg, dirs, llm)
    assert not seen and llm.seen
    assert SA.wants_fix("为啥挂了,怎么修") and not SA.wants_action("为啥挂了,怎么修")



# ---------------------------------------------------------------- exit gate

UNSURE_ANS = {"conclusion": "目前无法判断是哪个软件", "what_happened": "现有材料没有这台电脑的告警",
              "evidence": [{"file": str(EVD / "report.jsonl"), "quote": "大量 UDP 8900", "saw": "大量 UDP"}], "todo_for_alex": "请把那条关于 248 的原始告警内容和发生时间发给我"}
BEST = {"conclusion": "248 是你的电脑,最可能是 ExpressVPN 客户端在测各服务器延迟", "sure": False,
        "what_happened": "这台每 10 分钟对约 208 个机房 IP 的 8900 端口发 UDP,目标托管商组合与 ExpressVPN 服务器网络吻合",
        "evidence": [{"file": str(EVD / "report.jsonl"), "quote": '"udp_8900_targets": 208', "saw": "8900 端口 208 个目标"}],
        "checked": ["路由器设备表", "11-13 巡检日报", "web.search「UDP 8900 VPN」"],
        "best_guess": "ExpressVPN Windows 客户端后台测速(把握约八成)", "verify": "在电脑右下角托盘看 ExpressVPN 是不是开着",
        "todo_for_alex": "不用你做"}


def test_exit_gate_rejects_material_request_and_bare_unsure():
    # the real reply shape ("cannot tell" + "send me the alert") must fail; unsure but with sources checked + best guess + one-step check = pass.
    # removing asks_material or any of the three unsure requirements → fails
    why = SA.problems(UNSURE_ANS, check=CHK)
    assert any("要材料" in w for w in why) and any("最可能" in w for w in why) and SA.parse(UNSURE_ANS, check=CHK) is None
    for k in ("best_guess", "checked", "verify"):
        assert SA.parse(dict(BEST, **{k: [] if k == "checked" else ""}), check=CHK) is None, k
    assert SA.parse(dict(BEST, best_guess="不知道"), check=CHK) is None
    a = SA.parse(BEST, check=CHK)
    assert a and a.best_guess and a.verify and a.checked


def test_render_best_guess_and_verify_pass_plain_gate():
    # best guess + one-step check must reach the reply and still pass the plain-language gate; dropping them → fails
    from gideon import plainout
    t = SA.render(SA.parse(BEST, check=CHK))
    assert "最可能:ExpressVPN" in t and "想确认的话:在电脑右下角" in t and plainout.problem(t) is None


def test_unsure_tier_escalates_and_last_tier_is_retried_once(tmp_path):
    # Codex answers "cannot tell + send material" → rejected, escalate to agy (with reasons) → still failing, escalate to Claude; Claude's first fails too → one more retry;
    # used only if the second passes. escalating without retry / retry without naming what is missing → red
    calls = []

    def run(task, chain=None):
        calls.append((chain, task.prompt))
        if chain[0] != "claude":
            return AgentResult(ok=True, backend=chain[0], data=UNSURE_ANS)
        n = sum(1 for c, _ in calls if c[0] == "claude")
        return AgentResult(ok=True, backend="claude", data=UNSURE_ANS if n == 1 else BEST)
    a = SA.investigate(None, "c", "t", "248 怎么回事", reg=caps_reg(), root_dirs=(str(tmp_path), str(EVD)), run=run, tried="【前一档的回答】x")
    assert a and a.backend == "claude" and [c for c, _ in calls] == [("codex", "agy", "claude"), ("agy", "claude"),
                                                                     ("claude",), ("claude",)]
    assert "打回" in calls[1][1] and "要材料" in calls[1][1] and "【前一档的回答】x" in calls[0][1]
    calls.clear()
    assert SA.investigate(None, "c", "t", "x", reg=caps_reg(), root_dirs=(str(tmp_path), str(EVD)),
                          run=lambda task, chain=None: calls.append(chain) or AgentResult(ok=True, backend=chain[0], data=UNSURE_ANS)) is None
    assert calls == [("codex", "agy", "claude"), ("agy", "claude"), ("claude",), ("claude",)]   # the last tier gets exactly one retry, no infinite loop


def test_prompt_allows_web_search_and_netsec_and_forbids_asking():
    # fails if the prompt still says "no internet" / does not point to network-scan data / still allows "not figured out yet"
    assert "web.search" in SA.PROMPT and "{netsec}" in SA.PROMPT and "不能联网" not in SA.PROMPT
    assert "不许向 Alex 要材料" in SA.PROMPT and "best_guess" in SA.PROMPT and "verify" in SA.PROMPT
    assert SA.QWEN_TOOLS == ("web.search",)


def test_roots_include_netsec_data_dirs_not_monitor_root(tmp_path):
    # network-scan data (device table / forensics / reports) must be readable by cloud tiers; the whole monitor dir (router private key) ⛔ must not be → fails
    home, st = tmp_path / "home", tmp_path / "state"
    st.mkdir()
    mon = home / "services" / "home-network-monitor"
    for d in ("state", "reports", "cache"):
        (mon / d).mkdir(parents=True)
    (mon / "router-conntrack-key").write_text("PRIVATE")
    r = SA.roots(None, state=st, home=home)
    assert all(str(mon / d) in r for d in ("state", "reports", "cache")) and str(mon) not in r


def test_qwen_escalates_judgement():
    ok_calls = [{"capability": "hosts.reachability", "status": "succeeded", "result": {"receipt": {"result": {"up": True}}}}]
    assert SA.qwen_escalates("为啥", "结论:无法判断", ok_calls)
    assert SA.qwen_escalates("为啥", "", ok_calls)
    assert SA.qwen_escalates("248 是哪台?", "是电脑", [])                 # a question without any successful tool call
    assert SA.qwen_escalates("248 是哪台?", "是电脑", [{"capability": "x", "status": "rejected"}])
    assert not SA.qwen_escalates("248 是哪台?", "是我的电脑", ok_calls)
    assert not SA.qwen_escalates("好的", "好", [])
    assert SA.qwen_escalates("好的", "好", [], unsure=True)


def test_unsure_after_plain_rewrite_still_escalates(reg, dirs, monkeypatch):
    # observed: Qwen's original was not unsure (it used tools) but the plain-language rewrite turned it into "not figured out yet" → must also escalate to Codex → Claude;
    # checking only before the rewrite → fails (owner gets "not figured out yet")
    seen = []
    monkeypatch.setattr(B, "SYS_AGENT", _agent(SA.parse(GOOD, "codex", check=CHK), seen))
    monkeypatch.setattr(B.sysbot, "review_reply", lambda *a, **k: "结论:还没查清楚,卡在读到的数据不完整。\n发生了什么:x\n要你做什么:换个说法再问")
    llm = FakeLlm(call("hosts__reachability", {}), {"content": "248 的 SYN 计数只看到一段数字"})
    tag, fs, _ = TS.run(TS.ev("248 那台电脑怎么回事"), reg, dirs, llm)
    assert tag == "agent" and seen and "画啦啦" in fs.replies[-1][1]


def test_unsure_without_web_search_gets_code_seeded_search(tmp_path, monkeypatch):
    # observed: a cloud tier said "needs online verification" but wrote no reads and returned an unsure answer. Code uses its best guess + ports / hosting names in the evidence
    # to search on its behalf and feeds results back to the same tier; removing the seeded search → fails (ends in "root cause not pinned"); escalate only if it still fails after searching
    monkeypatch.setattr(SA, "seed_vocab", lambda *a, **k: ("ExpressVPN", "GSL Networks"))
    reg2 = SimpleNamespace(capabilities=caps_reg().capabilities + (SimpleNamespace(id="web.search", title="搜", kind="read", status="enabled", enabled=True),))
    calls, ran = [], []
    first = dict(BEST, evidence=["巡检日报:端口 8900 共 208 条,目标属 GSL Networks"])

    def run(task, chain=None):
        calls.append(chain)
        return AgentResult(ok=True, backend=chain[0], data=BEST if "系统已代跑" in task.prompt else first)
    a = SA.investigate(None, "c", "t", "248 怎么回事", reg=reg2, root_dirs=(str(tmp_path), str(EVD)), run=run,
                       read_fn=lambda c, p: ran.append((c, p["query"])) or {"results": [{"title": "ExpressVPN servers GSL"}]})
    assert a and calls == [("codex", "agy", "claude"), ("codex",)]
    assert ran[0] == ("web.search", "ExpressVPN UDP port 8900") and "8900" in ran[1][1] and "GSL Networks" in ran[1][1]
    assert SA.problems(BEST, searched=False, check=CHK) and not SA.problems(BEST, searched=True, check=CHK) and not SA.problems(BEST, check=CHK)


def test_root_cause_pushed_back_to_alex_escalates_and_names_device(reg, dirs, monkeypatch):
    # observed: Qwen "probably download / accelerator software, but you need to confirm which program" = root cause not pinned → escalate;
    # if the cloud also has nothing, Qwen's best guess is sent as is (not "not pinned") and code adds the router's device name. Removing ROOT_UNSURE_RE / name_line → fails
    from feishu_bot import lanhint
    seen = []
    monkeypatch.setattr(B, "SYS_AGENT", _agent(None, seen))
    monkeypatch.setattr(B, "LAN_HINT", lambda q: lanhint.Hint("【线索】", (("10.0.1.248", "我的电脑"),)))
    qwen = {"content": "结论:248 上有个下载 / 加速类软件在连大量陌生 IP,大概率不是病毒,但得你确认是哪个程序。\n"
                       "发生了什么:8900 端口连了 4396 次。\n要你做什么:打开任务管理器看看"}
    monkeypatch.setattr(B.sysbot, "review_reply", lambda shared, root, mid, ctx, q, draft, *a, **k: draft.replace("发生了什么:", "发生了什么\uff1a"))   # rewrites often use full-width colons
    tag, fs, _ = TS.run(TS.ev("248 那台电脑怎么回事"), reg, dirs, FakeLlm(call("hosts__reachability", {}), qwen))
    out = fs.replies[-1][1]
    assert seen and tag == "replied" and "下载 / 加速类软件" in out and "248 是路由器里叫「我的电脑」的那台" in out
    assert SA.sys_unsure("没法替你点名是哪个程序") and SA.sys_unsure("需要上机确认") and not SA.sys_unsure("248 是你的电脑,在跑 VPN 测速")


def test_catalog_only_calls_are_not_evidence_and_failed_search_is_not_searched(tmp_path):
    # browsing the capability catalog is not evidence (questions still escalate); failed / empty web.search runs do not count as searched (unsure still fails). Removing either → fails
    meta = [{"capability": "gideon_list_all_capabilities", "status": "ok"}, {"capability": "gideon_catalog_detail", "status": "ok"}]
    assert SA.qwen_escalates("248 是哪台?", "是电脑", meta)
    reg2 = SimpleNamespace(capabilities=caps_reg().capabilities + (SimpleNamespace(id="web.search", title="搜", kind="read", status="enabled", enabled=True),))

    def run(task, chain=None):
        return AgentResult(ok=True, backend=chain[0], data=BEST)

    def boom(c, p):
        raise RuntimeError("搜索不可用")
    assert SA.investigate(None, "c", "t", "x", reg=reg2, root_dirs=(str(tmp_path), str(EVD)), run=run, read_fn=boom) is None
    assert SA.investigate(None, "c", "t", "x", reg=reg2, root_dirs=(str(tmp_path), str(EVD)), run=run, read_fn=lambda c, p: {"results": []}) is None
    assert SA.investigate(None, "c", "t", "x", reg=reg2, root_dirs=(str(tmp_path), str(EVD)), run=run, read_fn=lambda c, p: {"results": [{"url": "u"}]})


def test_seed_queries_never_carry_chinese_text_or_device_names():
    # [high] seeded search terms ⛔ never use the model's own Chinese words (that would send home details to a public search engine); only ports + English proper nouns. Reverting → fails
    data = dict(BEST, best_guess="我的电脑上 Mia 装的 UU 加速器在测速,10.0.1.248 MAC 00:11:22:33:44:55",
                evidence=["巡检日报:端口 8900 共 208 条,目标属 GSL Networks / M247"])
    qs = [p["query"] for _, p in SA.seed_searches(data, BUILTIN)]
    assert qs and all(re.fullmatch(r"[\x20-\x7e]+", q) for q in qs) and not any("Mia" in q or "10.0.1." in q or "00:11" in q for q in qs)
    assert any("8900" in q and "GSL Networks" in q for q in qs)
    assert SA.seed_searches(dict(BEST, evidence=["没有端口信息"], what_happened="x", best_guess="某个软件")) == []


def test_seed_search_round_keeps_earlier_read_results(tmp_path):
    # the model first requested read capabilities; the seeded-search round must keep those earlier results; restarting from the original prompt → fails
    reg2 = SimpleNamespace(capabilities=caps_reg().capabilities + (SimpleNamespace(id="web.search", title="搜", kind="read", status="enabled", enabled=True),))
    prompts = []
    first = dict(BEST, evidence=["巡检日报:端口 8900 共 208 条,目标属 GSL Networks"], reads=[{"cap": "hosts.reachability", "params": {}}])

    def run(task, chain=None):
        prompts.append(task.prompt)
        return AgentResult(ok=True, backend=chain[0], data=BEST if len(prompts) >= 3 else first)
    a = SA.investigate(None, "c", "t", "x", reg=reg2, root_dirs=(str(tmp_path), str(EVD)), run=run,
                       read_fn=lambda c, p: {"up": "RUSTY-ONLINE"} if c == "hosts.reachability" else {"results": [{"t": "SEARCH-HIT"}]})
    assert a and len(prompts) == 3 and "RUSTY-ONLINE" in prompts[2] and "SEARCH-HIT" in prompts[2]


BUILTIN = tuple(SA.SOFTWARE) + tuple(SA.HOSTING)


def _home(tmp_path, devices: dict | None = None, asn: dict | None = None) -> Path:
    st = tmp_path / "services" / "home-network-monitor" / "state"
    st.mkdir(parents=True)
    (st / "devices.json").write_text(json.dumps({"by_ip": devices or {}}, ensure_ascii=False))
    (st / "asn-cache.json").write_text(json.dumps(asn or {}))
    return tmp_path


def test_seed_queries_only_whitelisted_names_never_device_person_or_token(tmp_path):
    # [high] seeded search terms use only allowlisted proper nouns (software table / hosting table / ASN-cache hosting names);
    # MacBookPro, device-table names, family names and token fragments in evidence ⛔ never enter queries. Reverting to "any capitalized English word" → fails
    home = _home(tmp_path, devices={"10.0.1.30": {"name": "Alice-PC", "dhcp_name": "Bobs-Laptop"}},
                 asn={"1.2.3.4": {"owner": "AS137409 GSLNETWORKS-AS-AP - GSL Networks Pty LTD, AU"},
                      "5.6.7.8": {"owner": "AS64500 QWERTYHOST - Qwertyhost Datacenters Ltd, NL"}})
    reg = SimpleNamespace(actors=(SimpleNamespace(id="carol", name="Carol", aliases=("Caz",)),))
    vocab = SA.seed_vocab(home=home, reg=reg)
    data = dict(BEST, conclusion="Carol 的 MacBookPro 上 ExpressVPN 在测速", best_guess="Alice-PC 上 Caz 装的 ExpressVPN,token Abc123XyZ789Qq",
                what_happened="Bobs-Laptop 与 Alice 也连了 port 8900",
                evidence=["巡检日报:UDP 8900 共 208 条,目标属 GSL Networks / Qwertyhost Datacenters / Zenlayer,AKIAABCDEFGH1234"])
    qs = [p["query"] for _, p in SA.seed_searches(data, vocab)]
    assert qs and all("8900" in q for q in qs)
    words = set(" ".join(qs).split())
    assert words <= {"UDP", "port", "8900", "software", "ExpressVPN", "GSL", "Networks", "Qwertyhost", "Datacenters", "Zenlayer"}, words
    assert "ExpressVPN" in qs[0] and "GSL Networks" in qs[1] and "Qwertyhost Datacenters" in qs[1]     # hosting names from the ASN cache are recognized


def test_seed_vocab_drops_device_table_and_actor_names(tmp_path):
    # allowlist entries clashing with device-table names (name / dhcp_name and their words) or actor names / nicknames are removed; removing that filter → fails
    home = _home(tmp_path, devices={"10.0.1.9": {"name": "Plex 盒子", "dhcp_name": "Sonos-Kitchen"}},
                 asn={"9.9.9.9": {"owner": "AS1 JSMITH - John Smith, US"}, "8.8.8.8": {"owner": "AS2 KH - Kitchen Hosting Ltd, GB"}})
    reg = SimpleNamespace(actors=(SimpleNamespace(id="w", name="Alex", aliases=("Steam", "John")),))
    vocab = SA.seed_vocab(home=home, reg=reg)
    assert "ExpressVPN" in vocab and "GSL Networks" in vocab
    assert not {"Plex", "Sonos", "Steam", "John Smith", "Kitchen Hosting"} & set(vocab)     # a multi-word name is dropped if any word is a person / device name
    assert SA.find_terms("john smith 的 steam 也在 Steamy", ("Steam",)) == ["Steam"]     # word boundary: Steamy does not match


def test_asn_hosting_strips_corp_suffix_and_rejects_odd_strings():
    # ASN names lose company suffix / country code; names outside the allowed charset (CJK / quotes) are rejected; token-like check. Breaking parsing / the check → fails
    got = SA.asn_hosting({"a": {"owner": "AS137409 GSLNETWORKS-AS-AP - GSL Networks Pty LTD, AU"},
                          "b": {"owner": "AS23724 CHINANET-IDC-BJ-AP - IDC, China Telecommunications Corporation, CN"},
                          "c": {"owner": "AS1 X - 某某 网络, CN"}, "d": {"owner": "未知"}, "e": "bad"})
    assert got == ["GSL Networks", "China Telecommunications"]
    assert SA._TOKENISH.match("Abc123XyZ789Qq") and not SA._TOKENISH.match("GSL Networks")


def test_seed_vocab_fails_closed_without_device_table_and_rejects_personal_asn(tmp_path):
    # device table unreadable → empty allowlist (cannot strip a device named Sonos, search the port only); individually registered AS names / token-like words rejected.
    # fails if built-in tables are used when unreadable / ASN skips the suffix and handle check / tokens are not checked per word
    assert SA.seed_vocab(home=tmp_path / "none", reg=SimpleNamespace(actors=())) == ()
    data = dict(BEST, best_guess="Sonos 在测速", evidence=["UDP 8900 连 GSL Networks"])
    assert [p["query"] for _, p in SA.seed_searches(data, ())] == ["UDP port 8900  software"]
    got = SA.asn_hosting({"a": {"owner": "AS1 JSMITH - John Smith, US"}, "b": {"owner": "AS9009 M247 - M247 Europe SRL, RO"},
                          "c": {"owner": "AS2 ACE-AS-AP - ACE, SG"}, "d": {"owner": "AS3 X - Abc123XyZ789Qq Ltd, US"}})
    assert got == ["M247 Europe", "ACE"]


def test_secret_files_content_and_more_name_variants(tmp_path, monkeypatch):
    # logs / JSON with ordinary names but tokens / passwords inside must be denied; removing content scanning (secret_files not calling content_secret) → fails;
    # normal logs and code reading env vars are not denied (relaxing key=value to need no digit → code.py fails); narrowing name variants → fails
    monkeypatch.setattr(SA, "_SCANNED", {})
    fake = "ab12" * 5
    files = {
        "run.log": f"2026-11-12 login ok token={fake}\n",
        "state.json": json.dumps({"access_token": "x", "password": fake}),
        "hdr.log": f"Authorization: Bearer {fake}\n",
        "remote.txt": f"https://alex:{fake}@example.com/x\n",
        "key.txt": "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nAAAA\n",
        "llm.log": "sk-" + "Q" * 24 + "\n",
        "gh.txt": "github_pat_" + "A" * 24 + "\n",
        "pw.log": "login user=alex password=correcthorsebatterystaple ok\n",
        "pw.json": json.dumps({"user": "w", "passwd": "horsebattery"}),
        "app.log": "2026-11-12 service started, 3 tasks, port 8080\n",
        "code.py": "token = os.environ.get(name)\npassword = getpass.getpass()\nlogin(user, password=password)\n",
        "task-list.txt": "disk-" + "usage-report-of-the-week\n",
        "environment.md": "说明\n",
    }
    for n, body in files.items():
        (tmp_path / n).write_text(body)
    for n in ("env.local", "x_env.sh", "prod-env", ".netrc", "cert.p12", "id_ecdsa", ".pgpass", "vpn.ovpn"):
        (tmp_path / n).write_text("x")
    keep, deny = SA.secret_files((str(tmp_path),))
    assert keep == (str(tmp_path),)
    for n in ("run.log", "state.json", "hdr.log", "remote.txt", "key.txt", "llm.log", "gh.txt", "pw.log", "pw.json",
              "env.local", "x_env.sh", "prod-env", ".netrc", "cert.p12", "id_ecdsa", ".pgpass", "vpn.ovpn"):
        assert str(tmp_path / n) in deny, n
    for n in ("app.log", "code.py", "task-list.txt", "environment.md"):
        assert str(tmp_path / n) not in deny, n


def test_secret_files_content_across_chunks_big_and_budget(tmp_path, monkeypatch):
    # tokens spanning chunks are caught (removing the overlap tail → fails); files over CONTENT_MAX are denied unscanned (removing → fails);
    # a root over CONTENT_BUDGET is refused whole (removing → fails); changed files are rescanned (cache ignoring mtime / size → fails)
    monkeypatch.setattr(SA, "_SCANNED", {})
    monkeypatch.setattr(SA, "_CHUNK", 64)
    split = tmp_path / "split.log"
    split.write_text("x" * 50 + "Bearer " + "ab12" * 6 + "\n" + "y" * 100)
    big = tmp_path / "big.log"
    big.write_text("z" * 300)
    ok = tmp_path / "ok.log"
    ok.write_text("fine\n")
    monkeypatch.setattr(SA, "CONTENT_MAX", 200)
    _, deny = SA.secret_files((str(tmp_path),))
    assert str(split) in deny and str(big) in deny and str(ok) not in deny
    ok.write_text("later password=" + "cd34" * 5 + "\n")
    _, deny = SA.secret_files((str(tmp_path),))
    assert str(ok) in deny
    # a same-size overwrite with mtime restored (touch -r) must still be rescanned: a cache keyed on size + mtime only → fails
    same = tmp_path / "same.log"
    same.write_text("a" * 30)
    st = same.stat()
    assert str(same) not in SA.secret_files((str(tmp_path),))[1]
    same.write_text("token=" + "ef56" * 6)
    import os
    os.utime(same, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert str(same) in SA.secret_files((str(tmp_path),))[1]
    monkeypatch.setattr(SA, "CONTENT_BUDGET", 100)
    keep, _ = SA.secret_files((str(tmp_path),))
    assert keep == ()


def test_content_unreadable_file_denied(tmp_path, monkeypatch):
    # unreadable files are ⛔ never treated as secret-free (content_secret returning False on OSError → fails)
    monkeypatch.setattr(SA, "_SCANNED", {})
    f = tmp_path / "x.log"
    f.write_text("fine")
    real_open = open

    def boom(p, *a, **k):
        if str(p) == str(f):
            raise PermissionError("no")
        return real_open(p, *a, **k)
    monkeypatch.setattr("builtins.open", boom)
    _, deny = SA.secret_files((str(tmp_path),))
    assert str(f) in deny
