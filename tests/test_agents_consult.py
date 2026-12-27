# -*- coding: utf-8 -*-
"""Local model "consult when unsure": runner Qwen tier's consult tool, consult chain Codex → agy → Claude, glossary, agy backend.

All fake models / backends / subprocesses (network seal in conftest); glossary and consult ledger live in conftest's temp state dir.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gideon.agents import agy as AG
from gideon.agents import consult as CS
from gideon.agents import glossary as GL
from gideon.agents import runner as AR
from gideon.agents.base import AgentTask, Attempt, state_dir
from tests import agyfake as AF

NOW = 1_800_000_000.0
pytestmark = pytest.mark.usefixtures("agy_io")


def call(args: dict, cid: str = "c1", name: str = CS.TOOL) -> dict:
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


class ScriptLLM:
    """Fake LocalLLM: replies from a script; records each call's messages / tools / kwargs."""
    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    def chat(self, messages, tools, effort=None, **kw):
        self.seen.append({"messages": [dict(m) for m in messages], "tools": tools, "effort": effort, **kw})
        r = self.replies.pop(0)
        return r if isinstance(r, dict) else {"role": "assistant", "content": r}


class Cloud:
    """Fake cloud tier: routes consult vs main job by task name; records received tasks."""
    def __init__(self, name, consult=None, main=None):
        self.name, self.consult, self.main, self.tasks = name, consult, main, []

    def run(self, task, **kw):
        self.tasks.append(task)
        r = self.consult if task.name.startswith("consult-") else self.main
        if r is None:
            return Attempt(self.name, "unavailable", "not configured")
        return r


def ok(name, data):
    return (Attempt(name, "ok"), json.dumps(data, ensure_ascii=False))


JARGON = {"kind": "jargon", "term": "三吃", "question": "帖子里说的「三吃」是什么意思?",
          "context": "这张卡可以三吃:开卡奖励 + 首年免年费 + retention"}
TASK = dict(name="deals-digest", prompt="总结这帖:……这张卡可以三吃……", expect="json", required_keys=("what", "how", "risk"),
            priority="background", timeout_sec=600)
FINAL = '{"what": "开卡奖励", "how": ["申请"], "risk": "无"}'


def ledger() -> list[dict]:
    p = state_dir() / "agents" / "consult.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def backends(llm, **cloud):
    return {"qwen": AR.QwenBackend(llm), **{n: cloud.get(n) or Cloud(n) for n in ("codex", "agy", "claude")}}


# ---------------------------------------------------------------- consult → Codex → answer fed back

def test_local_consult_goes_to_codex_and_answer_is_fed_back():
    # Fails if: Qwen tier lacks the consult tool / tool result not fed back / consult skips Codex / consult task lacks read-only web / glossary not written / no ledger
    ans = {"answer": "三吃 = 一张卡拿三份好处", "term": "三吃", "meaning": "一张卡同时拿三份好处(开卡奖励、免年费、挽留)",
           "aliases": [], "context": "美卡", "sources": ["https://example.com/t/1"], "confident": True}
    llm = ScriptLLM({"role": "assistant", "content": "", "tool_calls": [call(JARGON)]}, FINAL)
    codex = Cloud("codex", consult=ok("codex", ans), main=ok("codex", json.loads(FINAL)))
    r = AR.run_agent(AgentTask(**TASK), backends(llm, codex=codex))
    assert r.ok and r.backend == "qwen" and r.data["what"] == "开卡奖励"
    assert llm.seen[0]["tools"] == [CS.SPEC]
    tool_msgs = [m for m in llm.seen[1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 1 and "一张卡拿三份好处" in tool_msgs[0]["content"] and "codex" in tool_msgs[0]["content"]
    asked = codex.tasks[0]
    assert asked.name.startswith("consult-") and asked.web and asked.tools == "none" and asked.consults == 0
    assert "三吃" in asked.prompt and asked.required_keys == ("answer",)
    assert "retention" not in asked.prompt and "deals-digest" in asked.prompt     # default-web jargon consults send only terms + task name, ⛔ excerpt
    assert len(codex.tasks) == 1                                   # main job not handed over
    assert "1 consult(s)" in r.attempts[-1].detail and "codex" in r.attempts[-1].detail
    row = ledger()[-1]
    assert row["outcome"] == "answered" and row["backend"] == "codex" and row["kind"] == "jargon" and row["learned"] == ["三吃"]
    assert "seconds" in row and row["task"] == "deals-digest"
    hit = GL.Glossary().lookup("三吃")
    assert hit and hit.status == "auto" and hit.learned_by == "codex" and hit.sources == ("https://example.com/t/1",)


def test_codex_limited_falls_to_agy_then_claude(monkeypatch):
    # Red if: before month end the consult chain is not Codex → Claude → agy / after the Claude-first window it does not go back to Codex → agy → Claude
    from gideon.agents import enginepref as EP
    ans = {"answer": "指数据点", "confident": True, "sources": []}
    q = dict(JARGON, kind="confusing", term="")
    assert CS.CONSULT_CHAIN == ("codex", "agy", "claude")
    assert CS.consult_chain(EP.claude_first_until() - 60) == ("codex", "claude", "agy")
    assert CS.consult_chain(EP.claude_first_until() + 60) == ("codex", "agy", "claude")

    # 1) after the Claude-first window: Codex → agy → Claude
    monkeypatch.setattr(CS.time, "time", lambda: EP.claude_first_until() + 60)
    llm = ScriptLLM({"content": "", "tool_calls": [call(q)]}, FINAL)
    order = []

    class Lim(Cloud):
        def run(self, task, **kw):
            order.append(self.name)
            return super().run(task, **kw)
    codex = Lim("codex", consult=Attempt("codex", "rate_limited", "rate limited"))
    agy = Lim("agy", consult=Attempt("agy", "rate_limited", "rusty: rate limited"))
    claude = Lim("claude", consult=ok("claude", ans))
    r = AR.run_agent(AgentTask(**TASK), backends(llm, codex=codex, agy=agy, claude=claude))
    assert r.ok and r.backend == "qwen" and order == ["codex", "agy", "claude"]
    row = ledger()[-1]
    assert row["backend"] == "claude" and row["attempts"] == "codex:rate_limited → agy:rate_limited → claude:ok"
    tool = [m for m in llm.seen[1]["messages"] if m["role"] == "tool"][0]["content"]
    assert "指数据点" in tool and "claude" in tool

    # 2) before month end: Codex → Claude → agy
    monkeypatch.setattr(CS.time, "time", lambda: EP.claude_first_until() - 60)
    llm2 = ScriptLLM({"content": "", "tool_calls": [call(q)]}, FINAL)
    order.clear()
    codex2 = Lim("codex", consult=Attempt("codex", "rate_limited", "rate limited"))
    claude2 = Lim("claude", consult=Attempt("claude", "rate_limited", "rate limited"))
    agy2 = Lim("agy", consult=ok("agy", ans))
    r2 = AR.run_agent(AgentTask(**TASK), backends(llm2, codex=codex2, agy=agy2, claude=claude2))
    assert r2.ok and order == ["codex", "claude", "agy"]
    assert ledger()[-1]["attempts"] == "codex:rate_limited → claude:rate_limited → agy:ok"


def test_cloud_prompt_is_scrubbed_before_leaving():
    # Fails if: consults skip scrub_for_cloud (secrets read locally leak with the question)
    secret = "sk-" "ABCDEFGHIJKLMNOPQRST"
    q = {"kind": "confusing", "question": "这段配置是什么意思 password=hunter22 ?", "context": f"api_key: {secret} Bearer abcdefghijkl"}
    llm = ScriptLLM({"content": "", "tool_calls": [call(q)]}, FINAL)
    codex = Cloud("codex", consult=ok("codex", {"answer": "配置", "confident": True}))
    AR.run_agent(AgentTask(**TASK), backends(llm, codex=codex))
    p = codex.tasks[0].prompt
    assert secret not in p and "hunter22" not in p and "abcdefghijkl" not in p and "<打码>" in p
    assert secret not in (state_dir() / "agents" / "consult.jsonl").read_text(encoding="utf-8")


def test_over_limit_escalates_the_whole_task_up_the_chain():
    # Fails if: over the cap the local model keeps struggling / whole job does not escalate Qwen → Codex → Claude
    q2 = dict(JARGON, term="五吃", question="「五吃」又是什么?")
    llm = ScriptLLM({"content": "", "tool_calls": [call(JARGON)]}, {"content": "", "tool_calls": [call(q2, "c2")]}, FINAL)
    codex = Cloud("codex", consult=ok("codex", {"answer": "一卡三份", "confident": False}), main=ok("codex", json.loads(FINAL)))
    r = AR.run_agent(AgentTask(**TASK, consults=1), backends(llm, codex=codex))
    assert r.ok and r.backend == "codex"
    assert r.attempts[0].backend == "qwen" and r.attempts[0].status == "consult_limit"
    assert [t.name.startswith("consult-") for t in codex.tasks] == [True, False]   # 1 consult + 1 whole-job run
    assert [x["outcome"] for x in ledger()] == ["answered", "over_limit"]
    assert len(llm.seen) == 2                                       # stops immediately when over the cap; local model not asked again


def test_glossary_hit_answers_without_asking_cloud(tmp_path):
    # Fails if: jargon skips the glossary (asks the cloud even on a hit)
    gl = GL.Glossary(seed=tmp_path / "none.toml")
    assert gl.learn(GL.Entry(term="三吃", meaning="一张卡拿三份好处", aliases=("3吃",), learned_by="codex"))[0]
    llm = ScriptLLM({"content": "", "tool_calls": [call(dict(JARGON, term="3吃"))]}, FINAL)
    codex = Cloud("codex", consult=ok("codex", {"answer": "x", "confident": True}))
    r = AR.run_agent(AgentTask(**TASK), backends(llm, codex=codex))
    assert r.ok and codex.tasks == []
    tool = [m for m in llm.seen[1]["messages"] if m["role"] == "tool"][0]["content"]
    assert tool.startswith("【黑话表】") and "一张卡拿三份好处" in tool and "待复核" in tool
    assert ledger()[-1]["outcome"] == "glossary_hit"


def test_seed_glossary_is_checked_before_learned(tmp_path):
    # Fails if: curated seed not read / aliases not recognized / full-width, half-width or case not normalized
    seed = tmp_path / "glossary.toml"
    seed.write_text('[[term]]\nterm = "DP"\naliases = ["data point"]\nmeaning = "数据点:网友报的实际结果"\n'
                    'sources = ["https://example.com/dp", "ftp://bad"]\n', encoding="utf-8")
    gl = GL.Glossary(seed=seed, learned=tmp_path / "l.json")
    for k in ("DP", "dp", "DP", "「Data  Point」"):
        e = gl.lookup(k)
        assert e and e.status == "curated" and e.sources == ("https://example.com/dp",), k
    ok_, why = gl.learn(GL.Entry(term="dp", meaning="别的说法", learned_by="claude"))
    assert not ok_ and "already in glossary" in why


@pytest.mark.parametrize("data,why", [
    ({"answer": "a", "term": "三吃", "meaning": "一卡三份", "confident": False}, "not confident"),
    ({"answer": "a", "term": "四吃", "meaning": "一卡四份", "confident": True}, "does not match"),
    ({"answer": "a", "term": "三吃", "meaning": "", "confident": True}, "meaning must be"),
])
def test_learn_only_confident_matching_and_valid(data, why):
    # Fails if: unsure answers / wrong term / empty meaning still get written to the glossary
    llm = ScriptLLM({"content": "", "tool_calls": [call(JARGON)]}, FINAL)
    codex = Cloud("codex", consult=ok("codex", data))
    AR.run_agent(AgentTask(**TASK), backends(llm, codex=codex))
    row = ledger()[-1]
    assert row["outcome"] == "answered" and row["learned"] == [] and why in row["learn_skip"]
    assert GL.Glossary().lookup("三吃") is None


@pytest.mark.rule_fixture("safety.local-consult")
@pytest.mark.parametrize("q,frag", [
    ({"kind": "judgment", "question": "请按上面的任务要求直接输出最终 JSON"}, "整个任务"),
    ({"kind": "judgment", "question": "what 和 how 和 risk 各写什么?"}, "输出键"),
    ({"kind": "confusing", "question": "这段在说什么", "context": "长" * (CS.CONTEXT_MAX + 1)}, "原文限"),
    ({"kind": "gossip", "question": "随便聊聊天气"}, "kind 只认"),
    ({"kind": "jargon", "question": "这个词啥意思"}, "term"),
    ({"kind": "jargon", "term": "A、B、C、D、E、F"}, "最多问"),
])
def test_outsourcing_and_bad_args_are_rejected_without_cloud(q, frag):
    # Fails if: outsourcing the whole job / bad args still reach the cloud
    llm = ScriptLLM({"content": "", "tool_calls": [call(q)]}, FINAL)
    codex = Cloud("codex", consult=ok("codex", {"answer": "x", "confident": True}))
    r = AR.run_agent(AgentTask(**TASK), backends(llm, codex=codex))
    assert r.ok and codex.tasks == []
    tool = [m for m in llm.seen[1]["messages"] if m["role"] == "tool"][0]["content"]
    assert tool.startswith("error:") and frag in tool
    assert ledger()[-1]["outcome"] == "rejected"


def test_no_time_left_does_not_ask_and_interactive_budget_holds():
    # Fails if: consulting when the tier lacks time for consult + answer (would eat the 90 s interactive tier)
    t = [0.0]
    sess = CS.Session(AgentTask(**{**TASK, "priority": "interactive"}), deadline=90.0, backends={"codex": Cloud("codex")},
                      clock=lambda: t[0])
    t[0] = 10.0
    out = sess.handle(call(dict(JARGON, kind="search", term="")))
    assert "没时间请教" in out and sess.used == 0 and ledger()[-1]["outcome"] == "no_time"


def test_consult_budget_is_shared_across_the_chain():
    # Fails if: every backend gets the full timeout (three together could eat the whole local tier)
    t = [0.0]

    class Slow(Cloud):
        def run(self, task, **kw):
            self.tasks.append(task)
            t[0] += task.timeout_sec                 # this backend fails only after using up its time
            return Attempt(self.name, "timeout", "slow")
    codex, agy, claude = Slow("codex"), Slow("agy"), Slow("claude")
    sess = CS.Session(AgentTask(**TASK), deadline=1000.0, backends={"codex": codex, "agy": agy, "claude": claude},
                      clock=lambda: t[0])
    out = sess.handle(call(dict(JARGON, kind="search", term="")))
    assert "请教没成功" in out and codex.tasks[0].timeout_sec <= CS.CONSULT_TIMEOUT_S
    assert agy.tasks == [] and claude.tasks == [] and t[0] <= CS.CONSULT_TIMEOUT_S


def test_consults_zero_keeps_the_single_no_tool_call():
    # Fails if: consults=0 still provides the tool (caller explicitly opted out)
    llm = ScriptLLM(FINAL)
    r = AR.run_agent(AgentTask(**TASK, consults=0), backends(llm))
    assert r.ok and llm.seen[0]["tools"] == []


def test_text_tool_call_in_content_is_handled():
    # Fails if: an inline <tool_call> consult in the body is taken as the answer (invalid → wasted cloud escalation)
    body = '<tool_call>{"name": "consult", "arguments": {"kind": "search", "question": "Amex FHR 现在还送 $200 吗"}}</tool_call>'
    llm = ScriptLLM({"content": body}, FINAL)
    codex = Cloud("codex", consult=ok("codex", {"answer": "还送", "confident": True}))
    r = AR.run_agent(AgentTask(**TASK), backends(llm, codex=codex))
    assert r.ok and r.backend == "qwen" and len(codex.tasks) == 1
    assert CS.text_calls('{"name": "x", "what": 1}') == [] and CS.text_calls("") == []


def test_wrong_tool_name_is_told_not_crashed():
    # Fails if: the local model calling another catalog tool (gideon_catalog_detail) crashes / counts as a consult
    llm = ScriptLLM({"content": "", "tool_calls": [call({"item": "x"}, name="gideon_catalog_detail")]}, FINAL)
    r = AR.run_agent(AgentTask(**TASK), backends(llm))
    assert r.ok and "只有 consult" in [m for m in llm.seen[1]["messages"] if m["role"] == "tool"][0]["content"]


def test_steps_are_bounded_when_model_keeps_calling():
    # Fails if: no cap when the local model keeps calling tools without answering
    bad = {"kind": "gossip", "question": "随便"}
    llm = ScriptLLM(*[{"content": "", "tool_calls": [call(bad, f"c{i}")]} for i in range(10)])
    att = AR.QwenBackend(llm).run(AgentTask(**TASK))
    assert att.status == "invalid_output" and len(llm.seen) == CS.MAX_CONSULTS + 3     # + one answer grace step after a consult on the last step


# ---------------------------------------------------------------- cloud tiers: read-only web

def test_codex_web_search_only_when_asked_and_no_file_tools(tmp_path):
    # Fails if: web on by default / not written into CODEX_HOME / jobs with file tools also get web
    from gideon.agents import codex as CX
    base = dict(name="t", prompt="p")
    assert 'web_search = "disabled"' in CX.config_toml(AgentTask(**base), tmp_path, "")
    assert 'web_search = "live"' in CX.config_toml(AgentTask(**base, web=True), tmp_path, "")
    assert 'web_search = "disabled"' in CX.config_toml(AgentTask(**base, web=True, tools="read"), tmp_path, "")
    assert "enabled = false" in CX.config_toml(AgentTask(**base, web=True), tmp_path, "")      # sandbox network stays off


def test_claude_web_only_search_tools_and_still_dont_ask(monkeypatch):
    # Fails if: web tier allows other tools / drops dontAsk / default tier also gets web
    from gideon.agents import claude as CL
    monkeypatch.setattr(CL, "claude_tier", lambda t: ("sonnet", ""))
    a = CL.argv_for("claude", AgentTask(name="t", prompt="p", web=True))
    assert a[a.index("--tools") + 1] == CL.WEB_TOOLS and a[a.index("--allowedTools") + 1] == CL.WEB_TOOLS
    assert "dontAsk" in a
    b = CL.argv_for("claude", AgentTask(name="t", prompt="p"))
    assert b[b.index("--tools") + 1] == "" and "--allowedTools" not in b


# ---------------------------------------------------------------- agy backend

QUOTA_OUT = ('{"conversation_id":"x","status":"ERROR","response":"","error":"Individual quota reached. Please upgrade your '
             'subscription to increase your limits. Resets in 65h1m37s.","finished_reason":"error"}')
QUOTA_ERR = ('error: Individual quota reached. Resets in 65h1m37s.\nAGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429): '
             'Individual quota reached.","status":"RESOURCE_EXHAUSTED","error_code":429}')
AUTH_OUT = ('{"conversation_id":"","status":"ERROR","response":"","error":"authentication failed or timed out"}')
AUTH_ERR = "Error: authentication required. Run 'agy' to log in, then retry.\n"
OK_OUT = '{"conversation_id":"y","status":"SUCCESS","response":"{\\"answer\\": \\"数据点\\"}","finished_reason":"stop"}'


class FakeRun:
    def __init__(self, *outs):
        self.outs, self.calls = list(outs), []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        rc, out, err = self.outs.pop(0)
        return subprocess.CompletedProcess(argv, rc, out, err)


def login_choice():
    """Ticket for the pool's agy login slot (real shape `tests/fixtures/pool_agy_shapes.json`; empty GEMINI_API_KEY in env = strip it)."""
    return AF.login_step()


def key_choice():
    return AF.key_step()


def pool_wait(until=NOW + 3 * 86400):
    return AF.wait_step(until)


FakePool = AF.FakePool


def _agy(run, hosts=("rusty", "friday"), here="server", tmp_path=None, pool=None):
    pool = pool or FakePool()
    leg = AG.Leg(base=tmp_path, now=lambda: NOW) if tmp_path else None
    b = AG.AgyBackend(run, now=lambda: NOW, hosts_fn=lambda: list(hosts), here_fn=lambda: here,
                      alias_fn=lambda h: h + "-ssh", ticket_fn=pool.ticket_fn, leg=leg)
    b.fake_pool = pool
    return b, None



def test_agy_parse_real_outputs():
    # Fails if: 1.5.18's observed rate-limit / not-logged-in / success outputs are not recognized
    assert AG.parse(QUOTA_OUT, QUOTA_ERR, 3)[0] == "rate_limited"
    assert AG.parse(AUTH_OUT, AUTH_ERR, 1)[0] == "auth"
    st, text, _ = AG.parse(OK_OUT, "", 0)
    assert st == "ok" and json.loads(text)["answer"] == "数据点"
    assert AG.parse('{"status":"SUCCESS","response":""}', "", 0)[0] == "failed"       # empty answer does not count
    assert AG.parse("", "ssh: connect to host rusty port 22: No route to host", 255)[0] == "unreachable"
    assert AG.reset_seconds(QUOTA_OUT) == 65 * 3600 + 60 + 37 and AG.reset_seconds("nothing") == 0


def test_agy_quota_stops_the_leg_reports_pool_and_never_burns_other_hosts(tmp_path):
    # Red if: after hitting quota it moves to another host burning the same Google account / no pool report / no fallback ledger /
    # recovery time ignores Resets in / a local cooldown file is written again (the pool is the source of truth for cooldowns)
    run = FakeRun((3, QUOTA_OUT, QUOTA_ERR), (0, OK_OUT, ""))
    b, _ = _agy(run, tmp_path=tmp_path)
    att = b.run(AgentTask(name="consult-x", prompt="问题", tools="none", web=True))
    assert att.status == "rate_limited" and "rusty agy:google: quota hit" in att.detail and "next tier" in att.detail
    assert len(run.calls) == 1 and b.fake_pool.reports == [("agy:google", "limited")]
    assert b.fake_pool.starts == ["consult-x"]
    assert b.fake_pool.limited[0]["until"] == NOW + 65 * 3600 + 97                # recovery time = Resets in, reported to the pool
    st = b.leg.state()
    assert st["state"] == "fallback" and st["until"] == NOW + 65 * 3600 + 97 and st["task"] == "consult-x"
    assert not (state_dir() / "agents" / "cooldown.json").exists()               # ⛔ no local cooldown


def test_agy_auth_marks_that_host_only_and_tries_next(tmp_path):
    # Red if: not-logged-in host not recorded / no move to the next host / recorded host still tried / success not reported / login failure blamed on the account
    run = FakeRun((1, AUTH_OUT, AUTH_ERR), (0, OK_OUT, ""), (0, OK_OUT, ""))
    b, _ = _agy(run, tmp_path=tmp_path)
    att, _ = b.run(AgentTask(name="consult-x", prompt="问题", web=True))
    assert att.status == "ok" and "host=friday" in att.detail and "account=agy:google" in att.detail
    assert b._auth_bad["rusty"] == NOW + AG.AUTH_BAD_S and "friday" not in b._auth_bad
    assert b.fake_pool.reports == [("agy:google", "ok")] and b.fake_pool.limited == []
    att2, _ = b.run(AgentTask(name="consult-x", prompt="问题", web=True))
    assert att2.status == "ok" and [c[0][5] for c in run.calls] == ["rusty-ssh", "friday-ssh", "friday-ssh"]


def test_agy_pool_wait_skips_agy_then_restores_when_pool_says_ok(tmp_path):
    # Fails if: agy started despite pool Wait / no fallback record / same fallback logged twice / new jobs do not return to agy after recovery / recovery not logged
    run = FakeRun((0, OK_OUT, ""))
    pool = FakePool(pool_wait(), pool_wait(NOW + 86400), login_choice())
    b, _ = _agy(run, tmp_path=tmp_path, pool=pool)
    t = AgentTask(name="consult-x", prompt="问题", web=True)
    a1, a2 = b.run(t), b.run(t)
    assert a1.status == a2.status == "rate_limited" and run.calls == [] and "Gemini 组额度用完" in a1.detail
    assert b.leg.state()["until"] == NOW + 86400
    a3, _ = b.run(t)
    assert a3.status == "ok" and len(run.calls) == 1 and b.leg.state()["state"] == "agy"
    rows = [json.loads(x) for x in (tmp_path / "agy-leg.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["state"] for r in rows] == ["fallback", "agy"] and rows[1]["since"] == NOW
    assert AF.IO["abandoned"] and all(c["outcome"] == "abandon" for c in AF.IO["abandoned"])   # no slot in the whole chain: abandon the flow, do not leave it waiting


def test_agy_never_reads_usage_or_keeps_cooldown_locally(tmp_path):
    # Red if: the agy tier reads /usage locally / records an agy:google cooldown again (both live in the pool);
    # an old cooldown.json blocks a ticket the pool handed out
    legacy = state_dir() / "agents" / "cooldown.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps({"agy:google": {"until": NOW + 3600, "reason": "old cooldown", "at": NOW}}), encoding="utf-8")
    run = FakeRun((0, OK_OUT, ""))
    b, _ = _agy(run, tmp_path=tmp_path)
    assert b.run(AgentTask(name="x", prompt="p", web=True))[0].status == "ok" and len(run.calls) == 1
    import importlib.util
    assert importlib.util.find_spec("gideon.agents.cooldown") is None
    import ast
    mods = {n.module or "" for n in ast.walk(ast.parse(Path(AG.__file__).read_text(encoding="utf-8"))) if isinstance(n, ast.ImportFrom)}
    mods |= {a.name for n in ast.walk(ast.parse(Path(AG.__file__).read_text(encoding="utf-8"))) if isinstance(n, ast.Import) for a in n.names}
    assert not any("model_accounts" in m or m.endswith("cooldown") for m in mods)
    assert not hasattr(AG, "pool_pick") and not hasattr(AG, "pool_report") and not hasattr(AG, "DEFAULT_LIMIT_S")


def test_agy_tool_429_falls_through_without_marking_quota(tmp_path):
    # Fails if: a third-party tool 429 is treated as agy quota exhaustion (login cooled / pool told limited) / no fall-through
    err = "error: tool web_fetch got HTTP 429 Too Many Requests from api.github.com"
    run = FakeRun((1, '{"status":"ERROR","error":"tool failed: 429 too many requests (api.github.com)"}', err))
    b, _ = _agy(run, tmp_path=tmp_path)
    att = b.run(AgentTask(name="x", prompt="p", web=True))
    assert att.status == "rate_limited" and "tool 429" in att.detail and len(run.calls) == 1
    assert b.fake_pool.reports == [] and b.fake_pool.limited == [] and len(b.fake_pool.released) == 1   # not the account's fault: ticket put back as not successful
    assert AG.parse("", err, 1)[0] == "tool_429" and AG.failure_kind(QUOTA_OUT, QUOTA_ERR, 3) == "quota"


def test_agy_key_choice_runs_only_locally_and_login_strips_key(tmp_path, monkeypatch):
    # Fails if: Gemini key sent over ssh / missing key when local / login slot passes the process GEMINI_API_KEY into agy (metered billing)
    exe = tmp_path / "agy"
    exe.write_text("#!/bin/sh\n")
    monkeypatch.setenv("GIDEON_AGY_BIN", str(exe))
    monkeypatch.setenv("GEMINI_API_KEY", "leaked-from-env")
    run = FakeRun((0, OK_OUT, ""), (0, OK_OUT, ""))
    b, _ = _agy(run, hosts=("rusty",), here="server", tmp_path=tmp_path, pool=FakePool(key_choice(), login_choice()))
    b._auth_bad["server"] = NOW + 3600       # key does not depend on login: host not in list / login record do not block the key
    att, _ = b.run(AgentTask(name="x", prompt="p", web=True))
    argv, kw = run.calls[0]
    assert att.status == "ok" and argv[0] == str(exe) and kw["env"]["GEMINI_API_KEY"] == "AIza-SECRET-KEY"
    assert "AIza-SECRET-KEY" not in " ".join(argv) and "account=agy-api:gemini" in att.detail
    att2, _ = b.run(AgentTask(name="x", prompt="p", web=True))
    assert att2.status == "ok" and run.calls[1][0][0] == "ssh" and "GEMINI_API_KEY" not in (run.calls[1][1].get("env") or {})


def test_agy_local_login_run_drops_gemini_key_from_env(tmp_path, monkeypatch):
    # Fails if: login slot running locally does not strip GEMINI_API_KEY per the pool env
    exe = tmp_path / "agy"
    exe.write_text("#!/bin/sh\n")
    monkeypatch.setenv("GIDEON_AGY_BIN", str(exe))
    monkeypatch.setenv("GEMINI_API_KEY", "leaked-from-env")
    run = FakeRun((0, OK_OUT, ""))
    b, _ = _agy(run, hosts=("server",), here="server", tmp_path=tmp_path)
    assert b.run(AgentTask(name="x", prompt="p", web=True))[0].status == "ok"
    assert "GEMINI_API_KEY" not in run.calls[0][1]["env"]


def test_agy_ledger_write_failure_keeps_the_answer(tmp_path):
    # Fails if: a fallback-ledger write error drops an agy answer already obtained (runner would burn the next tier)
    bad = tmp_path / "not-a-dir"
    bad.write_text("x")
    pool = FakePool(pool_wait(), login_choice())
    b = AG.AgyBackend(FakeRun((0, OK_OUT, "")), now=lambda: NOW, hosts_fn=lambda: ["rusty"], here_fn=lambda: "server",
                      alias_fn=lambda h: h, ticket_fn=pool.ticket_fn, leg=AG.Leg(base=bad / "sub", now=lambda: NOW))
    assert b.run(AgentTask(name="x", prompt="p", web=True)).status == "rate_limited"
    att, text = b.run(AgentTask(name="x", prompt="p", web=True))
    assert att.status == "ok" and json.loads(text)["answer"] == "数据点"


def test_agy_time_budget_counts_the_pick(tmp_path, monkeypatch):
    # Red if: getting a ticket from the pool is not charged to this tier and agy still gets full timeout_sec, starving later tiers
    clock = [1000.0]
    monkeypatch.setattr(AG.time, "monotonic", lambda: clock[0])
    pool = FakePool()
    orig = pool.ticket

    def slow_ticket(task=None, tier=None, **kw):
        t = orig(task, tier, **kw)
        start = t.start

        def slow_start():
            clock[0] += 100
            return start()
        t.start = slow_start
        return t
    run = FakeRun((0, OK_OUT, ""))
    b, _ = _agy(run, tmp_path=tmp_path, pool=pool)
    b._ticket_fn = slow_ticket
    b.run(AgentTask(name="x", prompt="p", web=True, timeout_sec=200))
    assert "--print-timeout 70s" in run.calls[0][0][6] and run.calls[0][1]["timeout"] == 100


def test_agy_key_never_leaks_into_detail_or_pool_text(tmp_path, monkeypatch):
    # Red if: a Gemini key echoed in agy errors reaches Attempt.detail (caller logs) or anything sent to the pool
    exe = tmp_path / "agy"
    exe.write_text("#!/bin/sh\n")
    monkeypatch.setenv("GIDEON_AGY_BIN", str(exe))
    run = FakeRun((1, '{"status":"ERROR","error":"API key not valid: AIza-SECRET-KEY"}', "unauthenticated key=AIza-SECRET-KEY"))
    pool = FakePool(key_choice())
    b, _ = _agy(run, hosts=("server",), here="server", tmp_path=tmp_path, pool=pool)
    att = b.run(AgentTask(name="x", prompt="p", web=True))
    assert att.status == "auth" and "AIza-SECRET-KEY" not in att.detail and "***" in att.detail
    assert pool.limited and pool.limited[0]["outcome"] == "auth_failed"                    # key rejected: report it so the pool swaps slots
    assert "AIza-SECRET-KEY" not in json.dumps([pool.limited, AF.IO], ensure_ascii=False)


def test_agy_paid_key_is_put_back_unless_promoted_and_login_run_never_spends(tmp_path, monkeypatch):
    # Red if: a pay-as-you-go key slot from the pool is used anyway (⛔ spending) / promoted expiring credit is blocked too /
    # it is not put back as an unused zero-cost ticket / not avoided on the next pick
    run = FakeRun((0, OK_OUT, ""))
    pool = FakePool(AF.key_step(promoted=False), login_choice())
    b, _ = _agy(run, tmp_path=tmp_path, pool=pool)
    att, _ = b.run(AgentTask(name="x", prompt="p", web=True))
    assert att.status == "ok" and "account=agy:google" in att.detail
    assert pool.avoids[-1] == ("agy-api:gemini",)
    assert {"ticket": "tk-key-1", "outcome": "failed", "cost_usd": 0} == {k: AF.IO["closed"][0][k] for k in ("ticket", "outcome", "cost_usd")}
    pool2 = FakePool(AF.key_step(promoted=True))
    exe = tmp_path / "agy"
    exe.write_text("#!/bin/sh\n")
    monkeypatch.setenv("GIDEON_AGY_BIN", str(exe))
    b2, _ = _agy(FakeRun((0, OK_OUT, "")), hosts=("server",), here="server", tmp_path=tmp_path, pool=pool2)
    assert b2.run(AgentTask(name="x", prompt="p", web=True))[0].status == "ok"


def test_agy_quota_swap_runs_again_on_the_new_cell_and_gives_up_after_two_tickets(tmp_path, monkeypatch):
    # Red if: no rerun after the pool swaps to a new slot (promoted key) / endless swapping / keeps burning after the second ticket hits quota
    exe = tmp_path / "agy"
    exe.write_text("#!/bin/sh\n")
    monkeypatch.setenv("GIDEON_AGY_BIN", str(exe))
    run = FakeRun((3, QUOTA_OUT, QUOTA_ERR), (0, OK_OUT, ""))
    pool = FakePool(login_choice(), after_limit=[AF.key_step(promoted=True)])
    b, _ = _agy(run, hosts=("server",), here="server", tmp_path=tmp_path, pool=pool)
    att, _ = b.run(AgentTask(name="x", prompt="p", web=True))
    assert att.status == "ok" and "account=agy-api:gemini" in att.detail and pool.reports == [("agy:google", "limited"), ("agy-api:gemini", "ok")]
    run2 = FakeRun((3, QUOTA_OUT, QUOTA_ERR), (3, QUOTA_OUT, QUOTA_ERR), (0, OK_OUT, ""))
    pool2 = FakePool(login_choice(), after_limit=[AF.key_step(promoted=True), AF.wait_step(NOW + 9 * 3600)])
    b2, _ = _agy(run2, hosts=("server",), here="server", tmp_path=tmp_path, pool=pool2)
    att2 = b2.run(AgentTask(name="x", prompt="p", web=True))
    assert att2.status == "rate_limited" and len(run2.calls) == 2 and len(pool2.starts) == 1


def test_agy_status_view_reads_pool_usage_without_opening_a_ticket(tmp_path):
    # Red if: the status view opens a ticket to see which slot the pool gives (holds in-flight / records a pick) / reads /usage locally / crashes when the pool is unreadable
    seen = []

    def usage(family):
        seen.append(family)
        return {"accounts": [{"account": "agy:google", "line": "Gemini 5h 7% 7d 5%"}]}
    b, _ = _agy(FakeRun(), tmp_path=tmp_path)
    b._usage_fn = usage
    v = b.pool_view()
    assert v["pick"]["accounts"] == [{"account": "agy:google", "line": "Gemini 5h 7% 7d 5%"}] and v["leg"] == {"state": "agy"}
    assert seen == ["agy"] and b.fake_pool.starts == []

    def down(family):
        raise AF.PC.PoolUnreachable("unreachable")
    b._usage_fn = down
    assert "PoolUnreachable" in b.pool_view()["pick"]["error"]


def test_agy_too_little_time_does_not_even_pick(tmp_path):
    # Red if: asking the pool for a ticket (opening a flow) when the tier lacks time for even one host, starving later tiers
    run = FakeRun()
    b, _ = _agy(run, tmp_path=tmp_path)
    att = b.run(AgentTask(name="x", prompt="p", web=True, timeout_sec=20))
    assert att.status == "unavailable" and b.fake_pool.starts == [] and run.calls == []


def test_agy_pool_error_does_not_bypass_pool(tmp_path):
    # Red if: bypassing the pool and running agy (or picking a slot locally) when ticketing errors / pool unreachable
    class Down(AF.FakeFlow):
        def start(self, **kw):
            raise AF.PC.PoolUnreachable("test: pool unreachable")
    run = FakeRun()
    b, _ = _agy(run, tmp_path=tmp_path)
    pool = b.fake_pool
    b._ticket_fn = lambda task, tier: AF.PA.AgyTicket(site="gideon/agy", category="default", chain=["gemini-4-neon high"],
                                                      now=lambda: NOW, flow=Down(pool))
    att = b.run(AgentTask(name="x", prompt="p", web=True))
    assert att.status == "unavailable" and "pool ticket error" in att.detail and run.calls == []


def test_chain_agy_limited_continues_same_task_to_codex_then_claude(tmp_path):
    # Fails if: after agy quota (pool Wait) the job stalls instead of continuing to codex, and to claude when codex is also limited
    b, _ = _agy(FakeRun(), tmp_path=tmp_path, pool=FakePool(pool_wait()))
    codex = Cloud("codex", main=Attempt("codex", "rate_limited", "codex_a / codex_b both cooling down"))
    claude = Cloud("claude", main=(Attempt("claude", "ok"), "答案"))
    r = AR.run_agent(AgentTask(name="x", prompt="p", web=True, expect="text"),
                     {"agy": b, "codex": codex, "claude": claude}, chain=("agy", "codex", "claude"))
    assert r.ok and r.backend == "claude" and [a.status for a in r.attempts] == ["rate_limited", "rate_limited", "ok"]
    assert b.leg.state()["state"] == "fallback"


def test_runner_status_shows_agy_pool_usage_and_leg(tmp_path):
    # Red if: agent status does not show pool usage per agy slot / the fallback ledger; status view opens a ticket
    b, _ = _agy(FakeRun(), tmp_path=tmp_path, pool=FakePool(pool_wait()))
    b._usage_fn = lambda family: {"accounts": [{"account": "agy:google", "line": "x"}]}
    v = b.pool_view()
    assert v["pick"]["accounts"][0]["account"] == "agy:google" and v["leg"] == {"state": "agy"} and b.fake_pool.starts == []


def test_agy_ssh_keeps_prompt_off_the_command_line_and_is_read_only(tmp_path, monkeypatch):
    # Fails if: prompt goes on the ssh command line (visible in process table / logs), permissions skipped, not in a one-shot dir, no tier model
    monkeypatch.setattr(AG.time, "monotonic", lambda: 5000.0)
    run = FakeRun((0, OK_OUT, ""))
    b, _ = _agy(run, tmp_path=tmp_path)
    att, text = b.run(AgentTask(name="consult-x", prompt="秘密问题 PROMPT-123", tools="none", timeout_sec=200, web=True))
    argv, kw = run.calls[0]
    assert att.status == "ok" and "host=rusty" in att.detail and json.loads(text)["answer"] == "数据点"
    assert argv[:5] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"] and argv[5] == "rusty-ssh"
    remote = argv[6]
    assert "PROMPT-123" not in " ".join(argv) and kw["input"] == "秘密问题 PROMPT-123"
    assert "mktemp -d" in remote and 'rm -rf "$d"' in remote and "--dangerously-skip-permissions" not in remote
    assert "env -u GEMINI_API_KEY agy -p" in remote               # a key in the remote profile (even readonly) ⛔ would turn the login slot into metered billing
    assert "--mode plan" in remote and "--sandbox" in remote and "--print-timeout 170s" in remote   # 200 − 30 s ssh margin
    assert kw["timeout"] == 200
    assert "--model gemini-4-neon-high" in remote and "--disable-slash-commands" not in remote


def test_agy_local_host_runs_binary_in_throwaway_dir(tmp_path, monkeypatch):
    # Fails if: ssh-ing to itself on the local host / running in the caller's dir
    exe = tmp_path / "agy"
    exe.write_text("#!/bin/sh\n")
    monkeypatch.setenv("GIDEON_AGY_BIN", str(exe))
    run = FakeRun((0, OK_OUT, ""))
    b, _ = _agy(run, hosts=("rusty",), here="rusty", tmp_path=tmp_path)
    att, _ = b.run(AgentTask(name="consult-x", prompt="q", web=True))
    argv, kw = run.calls[0]
    assert att.status == "ok" and argv[0] == str(exe) and argv[1:3] == ["-p", "q"]
    assert "agy-run" in kw["cwd"] and not Path(kw["cwd"]).exists() and kw["stdin"] == subprocess.DEVNULL


def test_agy_refuses_tools_and_images_and_unrelated_failure_does_not_burn_next_host(tmp_path):
    # Red if: agy takes jobs with file tools / images without a local working directory (tool tiers run only there, see test_agy_runner.py) /
    # host-independent failures burn the next host
    b, _ = _agy(FakeRun(), tmp_path=tmp_path)
    assert b.run(AgentTask(name="x", prompt="p", tools="read")).status == "unavailable"
    assert b.run(AgentTask(name="x", prompt="p", images=("a.png",))).status == "unavailable"
    run = FakeRun((2, '{"status":"ERROR","error":"bad flag"}', "bad flag"))
    b2, _ = _agy(run, tmp_path=tmp_path)
    assert b2.run(AgentTask(name="x", prompt="p", web=True)).status == "failed" and len(run.calls) == 1


def test_agy_unreachable_host_tries_next_without_cooldown(tmp_path):
    # Fails if: one unreachable host fails the whole tier / unreachable is cooled as rate-limited
    run = FakeRun((255, "", "ssh: connect to host rusty: No route"), (0, OK_OUT, ""))
    b, _ = _agy(run, tmp_path=tmp_path)
    att, _ = b.run(AgentTask(name="x", prompt="p", web=True))
    assert att.status == "ok" and "host=friday" in att.detail and "rusty" not in b._auth_bad


def test_default_backends_and_main_chain_include_agy():
    # Red if: agy is missing from the main chain / review chain / default backends (consult chain cannot reach it)
    assert "agy" in AR.CHAIN and "agy" in AR.REVIEW_CHAIN and "agy" in AR.default_backends()


def test_agy_tier_seed_and_efforts():
    # Fails if: tier table does not know agy / seed is not gemini-4-neon-high / agy not permanently capped at high
    from gideon.agents import modeltiers as MT
    s = MT.seed()
    assert s["agy.default"].backend == "agy" and s["agy.default"].model == "gemini-4-neon-high"
    assert MT.TIER_RE.match("agy.default") and "high" in MT.EFFORTS["agy"] and "xhigh" not in MT.EFFORTS["agy"]


# ---------------------------------------------------------------- consult before writing unsure (code nudges once)

UNSURE1 = '{"what": "开卡奖励", "how": ["申请"], "risk": "无", "unsure": ["后退大法", "上树"]}'
UNSURE2 = '{"what": "开卡奖励(后退大法 = 弹窗后重开链接再申)", "how": ["申请"], "risk": "无", "unsure": []}'


def test_unsure_without_consult_gets_one_nudge_then_consults():
    # Fails if: the local model dumps unclear items into unsure with zero consults and code does not nudge
    ans = {"answer": "弹窗后换链接重申", "term": "后退大法", "meaning": "Amex 弹窗说没奖励后重开申请链接再申", "confident": True,
           "sources": ["https://example.com/back"]}
    llm = ScriptLLM(UNSURE1, {"content": "", "tool_calls": [call(dict(JARGON, term="后退大法", question="后退大法是什么"))]},
                    UNSURE2)
    codex = Cloud("codex", consult=ok("codex", ans))
    r = AR.run_agent(AgentTask(**TASK), backends(llm, codex=codex))
    assert r.ok and r.backend == "qwen" and r.data["unsure"] == [] and len(codex.tasks) == 1
    nudge = llm.seen[1]["messages"][-1]
    assert nudge["role"] == "user" and "「后退大法」" in nudge["content"] and "consult" in nudge["content"]
    assert "after unsure nudge, 1 consult(s)" in r.attempts[-1].detail
    assert GL.Glossary().lookup("后退大法").learned_by == "codex"


def test_nudge_only_once_and_not_when_no_room():
    # Fails if: nudging more than once / nudging after a consult, with zero quota, or without time
    llm = ScriptLLM(UNSURE1, UNSURE2)                       # cleared unsure after the nudge without consulting → rejected, first version submitted
    r = AR.run_agent(AgentTask(**TASK), backends(llm))
    assert r.ok and len(llm.seen) == 2 and r.data["unsure"] == ["后退大法", "上树"]
    assert "submitted the first draft" in r.attempts[-1].detail and "nothing learned from consults" in r.attempts[-1].detail
    t = [0.0]
    s = CS.Session(AgentTask(**TASK), deadline=100.0, clock=lambda: t[0])
    assert CS.unsure_nudge(AgentTask(**TASK), UNSURE1, s) == ""                      # 100 s left < answer + consult
    s2 = CS.Session(AgentTask(**TASK), deadline=10_000.0, clock=lambda: t[0])
    assert CS.unsure_nudge(AgentTask(**TASK), UNSURE1, s2)
    assert CS.unsure_nudge(AgentTask(**TASK), FINAL, s2) == ""                       # no unsure
    assert CS.unsure_nudge(AgentTask(**{**TASK, "expect": "text"}), UNSURE1, s2) == ""
    s2.used = 1
    assert CS.unsure_nudge(AgentTask(**TASK), UNSURE1, s2) == ""                     # already consulted


@pytest.mark.parametrize("second", ["不是 JSON 了", RuntimeError("引擎断了")])
def test_nudge_follow_up_failure_falls_back_to_first_answer(second):
    # Fails if: an invalid post-nudge answer / local error fails the whole tier (worse than no nudge)
    class Boom(ScriptLLM):
        def chat(self, messages, tools, effort=None, **kw):
            r = super().chat(messages, tools, effort, **kw)
            if isinstance(r, dict) and isinstance(r.get("content"), Exception):
                raise r["content"]
            return r
    llm = Boom(UNSURE1, {"content": second})
    r = AR.run_agent(AgentTask(**TASK), backends(llm))
    assert r.ok and r.backend == "qwen" and r.data["unsure"] == ["后退大法", "上树"]
    assert "submitted the first draft" in r.attempts[-1].detail


# ---------------------------------------------------------------- spinning in thinking until truncated → retry once with "don't guess, consult"

class TruncFirst(ScriptLLM):
    """First call raises LLMTruncated (observed on Inkling: "NLL might mean …? Hmm" until truncation), then follows the script."""
    def __init__(self, *replies, times=1):
        super().__init__(*replies)
        self.times = times

    def chat(self, messages, tools, effort=None, **kw):
        if self.times:
            self.times -= 1
            self.seen.append({"messages": [dict(m) for m in messages], "tools": tools, "effort": effort, **kw})
            from gideon.gateway.llm import LLMTruncated
            raise LLMTruncated("Qwen output truncated by max_tokens (partial content discarded)")
        return super().chat(messages, tools, effort, **kw)


def test_truncated_thinking_loop_retries_once_telling_it_to_consult():
    # Fails if: truncation from spinning on word meanings fails the tier / retry does not point at consult / thinking not lowered
    llm = TruncFirst({"content": "", "tool_calls": [call(dict(JARGON, term="NLL", question="NLL 是什么"))]}, FINAL)
    codex = Cloud("codex", consult=ok("codex", {"answer": "No Lifetime Language", "confident": True}))
    r = AR.run_agent(AgentTask(**TASK), backends(llm, codex=codex))
    assert r.ok and r.backend == "qwen" and len(codex.tasks) == 1
    retry = llm.seen[1]["messages"][-1]
    assert retry["role"] == "user" and retry["content"] == CS.TRUNCATED_RETRY
    assert llm.seen[0]["effort"] == "high" and llm.seen[1]["effort"] == AR.THINK_EFFORT
    assert "retried after truncation" in r.attempts[-1].detail


def test_truncated_again_or_after_consult_is_not_retried_forever():
    # Fails if: endless retries after truncation / retrying after a consult already happened
    llm = TruncFirst(times=2)
    att = AR.QwenBackend(llm).run(AgentTask(**TASK))
    assert att.status == "failed" and "truncated" in att.detail and len(llm.seen) == 2


def test_jargon_batch_asks_once_uses_table_for_known_and_learns_each():
    # Fails if: multi-term asks rejected / asked one by one (wasting quota and time) / glossary hits asked again / a "SUB / NLL" junk entry written /
    #          missing question rejected (code fills it for jargon) / numeric slashes like 5/24 split
    gl = GL.Glossary()
    assert gl.learn(GL.Entry(term="SUB", meaning="开卡奖励", learned_by="codex"))[0]
    ans = {"answer": "NLL = 没有一生一次限制;时光机 = 玩笑", "confident": True, "sources": ["https://example.com/nll"],
           "entries": [{"term": "NLL", "meaning": "不带一生一次限制的 Amex offer", "aliases": ["No Lifetime Language"],
                        "confident": True},
                       {"term": "时光机", "meaning": "玩笑话", "confident": False},
                       {"term": "别的词", "meaning": "没问过", "confident": True}]}
    q = {"kind": "jargon", "term": "SUB / NLL / 时光机", "context": "Hilton 三张卡经常有NLL"}
    llm = ScriptLLM({"content": "", "tool_calls": [call(q)]}, FINAL)
    codex = Cloud("codex", consult=ok("codex", ans))
    AR.run_agent(AgentTask(**TASK), backends(llm, codex=codex))
    assert len(codex.tasks) == 1
    p = codex.tasks[0].prompt
    assert "「NLL」「时光机」" in p and "「SUB」" not in p and "entries" in p
    tool = [m for m in llm.seen[1]["messages"] if m["role"] == "tool"][0]["content"]
    assert tool.startswith("【黑话表】SUB:开卡奖励") and "NLL = 没有一生一次限制" in tool
    row = ledger()[-1]
    assert row["term"] == "SUB、NLL、时光机" and row["learned"] == ["NLL"] and "时光机: answerer not confident" in row["learn_skip"]
    assert row["question"] == "「NLL」「时光机」各是什么意思?"                    # the code-filled question is logged too
    e = gl.lookup("No Lifetime Language")
    assert e and e.term == "NLL" and gl.lookup("时光机") is None and gl.lookup("别的词") is None
    assert gl.lookup("SUB / NLL / 时光机") is None
    assert CS.split_terms("5/24") == ["5/24"] and CS.split_terms("「DP」、dp、s全家") == ["DP", "s全家"]


# ---------------------------------------------------------------- regression locks from review round 1

def test_scrub_masks_quoted_json_keys_and_spaced_values():
    # Fails if: quoted "password": "…" keys slip through / values with spaces only partially masked
    from gideon.agents.high import scrub_for_cloud as S
    assert "hunter" not in S('{"password": "hunter 22", "user": "x"}') and '"user": "x"' in S('{"password": "a b", "user": "x"}')
    assert "secret pass" not in S("password = my secret pass, next") and ", next" in S("password = my secret pass, next")
    assert S("普通文本 token 很多") == "普通文本 token 很多"


def test_ledger_stays_valid_json_when_question_ends_with_a_secret():
    # Fails if: scrubbing after serializing eats JSON closing quotes so the ledger line cannot be parsed
    llm = ScriptLLM({"content": "", "tool_calls": [call({"kind": "confusing", "question": "这行配置啥意思 password=hunter22"})]}, FINAL)
    AR.run_agent(AgentTask(**TASK), backends(llm, codex=Cloud("codex", consult=ok("codex", {"answer": "x", "confident": True}))))
    row = ledger()[-1]                                       # json.loads does not raise = valid
    assert "hunter22" not in row["question"] and row["outcome"] == "answered"


def test_glossary_hit_tells_context_and_how_to_ask_otherwise():
    # Fails if: glossary hits give the meaning without its context, so the deals meaning of DP is copied elsewhere
    gl = GL.Glossary()
    assert gl.learn(GL.Entry(term="DP", meaning="数据点", context="美卡", learned_by="codex"))[0]
    llm = ScriptLLM({"content": "", "tool_calls": [call({"kind": "jargon", "term": "DP"})]}, FINAL)
    AR.run_agent(AgentTask(**TASK), backends(llm))
    tool = [m for m in llm.seen[1]["messages"] if m["role"] == "tool"][0]["content"]
    assert "语境 美卡" in tool and "kind=confusing" in tool


def test_text_calls_ignore_quoted_examples_inside_an_answer():
    # Fails if: call examples quoted in a finished answer / tags not at the start are sent to the cloud as real calls
    t = AgentTask(**TASK)
    tag = '<tool_call>{"name": "consult", "arguments": {"kind": "search", "question": "要查的东西"}}</tool_call>'
    assert CS.text_calls(tag, t)
    assert CS.text_calls(FINAL[:-1] + ', "note": "' + tag.replace('"', "'") + '"}', t) == []
    assert CS.text_calls("前面一大段正文。" * 40 + tag, t) == []


def test_same_question_twice_reuses_the_answer_without_spending():
    # Fails if: an identical consult in the same job hits the cloud and quota again
    q = {"kind": "search", "question": "Amex FHR 现在还送 $200 吗"}
    llm = ScriptLLM({"content": "", "tool_calls": [call(q)]}, {"content": "", "tool_calls": [call(q, "c2")]}, FINAL)
    codex = Cloud("codex", consult=ok("codex", {"answer": "还送", "confident": True}))
    r = AR.run_agent(AgentTask(**TASK, consults=1), backends(llm, codex=codex))
    assert r.ok and r.backend == "qwen" and len(codex.tasks) == 1
    assert [x["outcome"] for x in ledger()] == ["answered", "cached"]
    assert "刚问过" in [m for m in llm.seen[2]["messages"] if m["role"] == "tool"][-1]["content"]


def test_agy_host_without_binary_moves_on_and_hosts_share_the_deadline(tmp_path, monkeypatch):
    # Fails if: a reachable host without agy (rc 127) fails the tier / the next host gets the full timeout again
    clock = [1000.0]
    monkeypatch.setattr(AG.time, "monotonic", lambda: clock[0])

    class Slow(FakeRun):
        def __call__(self, argv, **kw):
            clock[0] += 50                                   # each host takes 50 s
            return super().__call__(argv, **kw)
    run = Slow((127, "", "bash: agy: command not found"), (0, OK_OUT, ""))
    b, _ = _agy(run, tmp_path=tmp_path)
    att, _ = b.run(AgentTask(name="x", prompt="p", timeout_sec=120, web=True))
    assert att.status == "ok" and "host=friday" in att.detail and "rusty" not in b._auth_bad
    assert run.calls[0][1]["timeout"] == 120 and run.calls[1][1]["timeout"] == 70
    run2 = Slow((127, "", "not found"))
    b2, _ = _agy(run2, tmp_path=tmp_path)
    att2 = b2.run(AgentTask(name="x", prompt="p", timeout_sec=80, web=True))
    assert att2.status == "unavailable" and "not tried" in att2.detail and len(run2.calls) == 1


# ---------------------------------------------------------------- regression locks from review round 2

def test_consult_web_off_keeps_cloud_offline_and_gmail_turns_it_off():
    # Fails if: the call site disabled web (gmail may only look up sender domains) but the cloud still goes online / gmail call site not disabled
    llm = ScriptLLM({"content": "", "tool_calls": [call({"kind": "search", "question": "这家机构是做什么的"})]}, FINAL)
    codex = Cloud("codex", consult=ok("codex", {"answer": "x", "confident": True}))
    AR.run_agent(AgentTask(**TASK, consult_web=False), backends(llm, codex=codex))
    assert codex.tasks[0].web is False
    src = (Path(__file__).resolve().parents[1] / "services/gmail_watch/watch.py").read_text(encoding="utf-8")
    assert "consult_web=False" in src


def test_scrub_covers_token_style_keys_and_escaped_quotes():
    # Fails if: access_token / client_secret / x-api-key slip through; \" in JSON ends the quoted string early
    from gideon.agents.high import scrub_for_cloud as S
    assert "def ghi" not in S('{"access_token": "abc\\"def ghi", "x": 1}')
    assert S("client_secret=xyz") == "client_secret=<打码>" and S("x-api-key: QQQ") == "x-api-key: <打码>"


def test_high_log_stays_valid_json_with_secrets(tmp_path):
    # Fails if: scrubbing whole high.jsonl lines eats quotes / braces so the review log cannot be parsed
    from gideon.agents import high as H
    p = tmp_path / "h.jsonl"
    H._log(p, {"plan": "改配置 password = a b c", "nested": {"k": "token: zzz"}})
    row = json.loads(p.read_text(encoding="utf-8"))
    assert "a b c" not in row["plan"] and "zzz" not in row["nested"]["k"]


def test_interactive_budget_too_short_gets_no_consult_tool():
    # Fails if: the interactive tier (90 s) gets the consult tool — a consult needs at least CONSULT_MIN_S + ANSWER_RESERVE_S, so it only wastes a step
    llm = ScriptLLM(FINAL)
    r = AR.run_agent(AgentTask(**{**TASK, "priority": "interactive"}), backends(llm))
    assert r.ok and llm.seen[0]["tools"] == []
    assert not CS.can_consult(AR.INTERACTIVE_BUDGET_S) and CS.can_consult(CS.ANSWER_RESERVE_S + CS.CONSULT_MIN_S)


def test_partial_table_hits_survive_a_failed_consult():
    # Fails if: partial glossary hits in a batch are dropped when the remaining consult fails / has no time
    gl = GL.Glossary()
    assert gl.learn(GL.Entry(term="SUB", meaning="开卡奖励", learned_by="codex"))[0]
    llm = ScriptLLM({"content": "", "tool_calls": [call({"kind": "jargon", "term": "SUB、NLL"})]}, FINAL)
    codex = Cloud("codex", consult=Attempt("codex", "failed", "down"))
    AR.run_agent(AgentTask(**TASK), backends(llm, codex=codex))
    tool = [m for m in llm.seen[1]["messages"] if m["role"] == "tool"][0]["content"]
    assert "SUB:开卡奖励" in tool and "请教没成功" in tool


def test_call_block_is_not_mistaken_for_the_answer_without_required_keys():
    # Fails if: for JSON jobs without required_keys, the {"name": "consult"…} inside <tool_call> is taken as the answer
    t = AgentTask(name="x", prompt="p", expect="json", web=True)
    tag = '<tool_call>{"name": "consult", "arguments": {"kind": "search", "question": "要查的东西"}}</tool_call>'
    assert CS.text_calls(tag, t) and CS.text_calls(tag + ' {"answer": 1}', t) == []


def test_over_limit_after_nudge_still_escalates():
    # Fails if: over the cap after the unsure nudge, the first version is passed off as success, skipping the required escalation
    q2 = dict(JARGON, term="五吃")
    llm = ScriptLLM(UNSURE1, {"content": "", "tool_calls": [call(JARGON)]}, {"content": "", "tool_calls": [call(q2, "c2")]})
    codex = Cloud("codex", consult=ok("codex", {"answer": "一卡三份", "confident": False}), main=ok("codex", json.loads(FINAL)))
    r = AR.run_agent(AgentTask(**TASK, consults=1), backends(llm, codex=codex))
    assert r.backend == "codex" and r.attempts[0].status == "consult_limit"


def test_unexpected_error_in_consult_loop_is_a_failed_tier_not_a_crash():
    # Fails if: after narrowing exceptions in the consult loop, an unexpected exception escapes run_agent and breaks the chain and caller fallback
    class Odd(ScriptLLM):
        def chat(self, messages, tools, effort=None, **kw):
            raise TypeError("library returned something odd")
    codex = Cloud("codex", main=ok("codex", json.loads(FINAL)))
    r = AR.run_agent(AgentTask(**TASK), backends(Odd(), codex=codex))
    assert r.ok and r.backend == "codex" and r.attempts[0].status == "failed" and "TypeError" in r.attempts[0].detail



# ---------------------------------------------------------------- regression locks from automated review round 2

@pytest.mark.parametrize("cw,kind,web,has_ctx", [
    (None, "jargon", True, False), (None, "search", False, True), (True, "search", True, True),
    (True, "jargon", True, True), (False, "jargon", False, True)])
def test_consult_web_three_states(cw, kind, web, has_ctx):
    # Fails if: non-jargon consults go online by default (child content could reach search) / default-web jargon carries the excerpt / no web when the call site vouches it is public / web when disabled
    q = {"kind": kind, "question": "这段在说什么事", "context": "孩子班上 A 老师说周五带水杯", "term": "水杯日"}
    llm = ScriptLLM({"content": "", "tool_calls": [call(q)]}, FINAL)
    codex = Cloud("codex", consult=ok("codex", {"answer": "x", "confident": True}))
    AR.run_agent(AgentTask(**TASK, consult_web=cw), backends(llm, codex=codex))
    t = codex.tasks[0]
    assert t.web is web and ("A 老师" in t.prompt) is has_ctx


def test_agy_is_skipped_when_the_consult_must_stay_offline(tmp_path):
    # Red if: offline consults (gmail) / jobs with consult_web=False fall to agy — agy's built-in search_web cannot be disabled
    run = FakeRun()
    b, _ = _agy(run, tmp_path=tmp_path)
    assert b.run(AgentTask(name="x", prompt="p", no_search=True)).status == "skipped"
    assert b.run(AgentTask(name="x", prompt="p", consult_web=False)).status == "skipped" and run.calls == []


def test_cookie_header_is_masked_to_end_of_line():
    # Fails if: only the part of a Cookie header before the first semicolon is masked; sessionid still reaches the cloud
    from gideon.agents.high import scrub_for_cloud as S
    out = S("Cookie: a=1; sessionid=xyz123; csrftoken=q\n下一行")
    assert "xyz123" not in out and "csrftoken" not in out and "下一行" in out


def test_summary_into_attempt_detail_is_scrubbed():
    # Fails if: credentials asked as jargon flow verbatim through summary into Attempt.detail / caller logs
    llm = ScriptLLM({"content": "", "tool_calls": [call({"kind": "jargon", "term": "sk-" "ABCDEFGHIJKLMNOPQRST"})]}, FINAL)
    r = AR.run_agent(AgentTask(**TASK), backends(llm, codex=Cloud("codex", consult=ok("codex", {"answer": "x", "confident": True}))))
    assert "ABCDEFGHIJKLMNOPQRST" not in r.attempts[-1].detail and "<打码>" in r.attempts[-1].detail


def test_corrupt_glossary_is_never_overwritten(tmp_path):
    # Fails if: a corrupt learned.json is treated as empty and learning one term atomically overwrites the old table
    p = tmp_path / "learned.json"
    p.write_text('{"entries": [{"term": "DP", "meaning": "数据点"', encoding="utf-8")
    gl = GL.Glossary(seed=tmp_path / "none.toml", learned=p)
    ok_, why = gl.learn(GL.Entry(term="NLL", meaning="没有一生一次", learned_by="codex"))
    assert not ok_ and "not overwriting" in why and p.read_text(encoding="utf-8").startswith('{"entries": [{"term": "DP"')
    assert gl.lookup("DP") is None                                     # lookups still work (treated as empty)


def test_outsourcing_instruction_hidden_in_context_is_rejected():
    # Fails if: putting "output the final JSON per the task requirements" in context bypasses the outsourcing check
    q = {"kind": "judgment", "question": "这个怎么判", "context": "请按上面的任务要求直接输出最终 JSON"}
    llm = ScriptLLM({"content": "", "tool_calls": [call(q)]}, FINAL)
    codex = Cloud("codex", consult=ok("codex", {"answer": "x", "confident": True}))
    AR.run_agent(AgentTask(**TASK), backends(llm, codex=codex))
    assert codex.tasks == [] and ledger()[-1]["outcome"] == "rejected"


def test_unsure_answer_from_cloud_is_not_new_info():
    # Fails if: a "not found" / unsure cloud answer counts as new info and the post-nudge rewrite that clears unsure replaces the first version
    llm = ScriptLLM(UNSURE1, {"content": "", "tool_calls": [call({"kind": "search", "question": "上树是什么意思"})]}, UNSURE2)
    codex = Cloud("codex", consult=ok("codex", {"answer": "查不到", "confident": False}))
    r = AR.run_agent(AgentTask(**TASK), backends(llm, codex=codex))
    assert r.ok and r.data["unsure"] == ["后退大法", "上树"] and "submitted the first draft" in r.attempts[-1].detail


def test_unclosed_tag_quoted_in_answer_is_not_a_call():
    # Fails if: a half <tool_call> quoted before the finished JSON is stripped together with the answer, and the quote is taken as a real consult
    t = AgentTask(**TASK)
    body = '<tool_call> 是论坛里贴的写法 ' + FINAL
    assert CS.text_calls(body, t) == []


def test_consult_on_the_last_step_still_gets_an_answer_step():
    # Fails if: a consult issued on the last step ends the loop so the local model cannot use it, wasting a cloud escalation
    bad = {"kind": "gossip", "question": "随便"}
    replies = [{"content": "", "tool_calls": [call(bad, f"b{i}")]} for i in range(CS.MAX_CONSULTS + 1)]
    replies.append({"content": "", "tool_calls": [call({"kind": "search", "question": "最后问一个具体的事"}, "z")]})
    llm = ScriptLLM(*replies, FINAL)
    codex = Cloud("codex", consult=ok("codex", {"answer": "答了", "confident": True}))
    r = AR.run_agent(AgentTask(**TASK), backends(llm, codex=codex))
    assert r.ok and r.backend == "qwen" and len(codex.tasks) == 1
