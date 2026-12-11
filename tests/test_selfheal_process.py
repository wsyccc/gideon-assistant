"""Stuck dispatch: the dev workflow gates' own problems aren't reported to the owner; auto-redispatch with the raw text.

Design decision: a tripped gate isn't a reason to stop — keep fixing; don't report. Evidence: two real blocks
(review round count / defer refused / not pushed) that the old classifier judged as owner asks because of "误授权" and "Alex 本人…待发布后", pushing two cards on the spot;
the second card also masked hashes into the broken sentence "从独立 worktree 的 接续,代码版本". Block / card texts below are Chinese by design.
Tokens quoted in comments: "误授权" = wrongly authorized (a defect), "待发布后" = after release, "上线后,再" = after go-live, then,
"主会话:" = main session:, "push 被拒" = push rejected, "磁盘空间不足" = disk full."""
from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest

from gideon.dev import dispatch as D
from gideon.dev import selfheal as SH
from tests import test_dispatch as TD
from tests.test_dispatch import FakeGit
from tests.test_selfheal import _run_one

env = TD.env

# two real block texts from dispatch history.jsonl, verbatim, including the two parentheticals dispatch appends
T1203 = ("block:主会话:发布前请从独立分支 dispatch/bl-481dc60b 的 b76664201c11 续修第三轮高风险遗留（旧预览误授权、派错操作、"
         "中文明文凭据可能送云端）。17 条后续排期已逐条建库，编号在 progress.md。三次审查仅一次被闸计为完整复审，不能正式转出 "
         "blocker 或报 done。Server 真实 Qwen 隔离重放 Elsa 与系统通知各三条通过，最终重点回归 258 项通过。提交已保存并读回为未在 "
         "origin/main，生产未发布。问题修完并上线后，再验收 Alex 本人在两个频道各说三句。知识:knowledge/gideon-dev/"
         "feishu-model-turn.md(另:有 1 个提交没推到 origin/main)(worktree 留着:/home/alex/.local/state/gideon/worktrees/bl-481dc60b)")
T2319 = ("block:主会话:发布前从独立 worktree 的 e23d9208 接续，代码版本 922f835a。四批复审 681e91bccad89668 仍有未送达新版误确认 "
         "bl-cc6b9b22 / bl-88543e58、降级发布问句误授权 bl-5c25890c、凭据遮蔽 bl-2b0d478c / bl-82e204f1 / bl-a70ddf39 等。"
         "新分单 25 条见 progress.md，机器只计两轮，backlog defer 拒绝。重点回归 917 项通过。实测:Server 真实 Qwen 与隔离接收器"
         "回放 Elsa 和系统通知各 3 条通过，无外发。landed 核对未进 origin/main，未上线，Alex 本人两处验收待发布后。知识:"
         "knowledge/gideon-dev/feishu-model-turn.md(另:有 4 个提交没推到 origin/main)(worktree 留着:/home/alex/.local/state/"
         "gideon/worktrees/bl-481dc60b)")


@pytest.fixture
def led(tmp_path):
    return SH.Ledger(tmp_path / "d", lambda: datetime(2026, 12, 6, 2, 0, tzinfo=timezone.utc))


# ---------- Classification: workflow gates vs. really needing the owner ----------

@pytest.mark.parametrize("text,gates", [
    (T1203, ["dev-review 计轮", "done 闸不放", SH.NOT_PUSHED]),
    (T2319, ["dev-review 计轮", "backlog defer 被拒", SH.NOT_PUSHED]),
    ("block:pre-push 全量偶发红 2 次,rc 75 等锁满了", ["pre-push 没过"]),
    ("block:done 闸拒收:缺知识回执", ["done 闸不放"]),
    ("block:代码已推到 origin/main,landed HEAD rc 0,done 闸已放行", []),      # it says the gate "passed"; not stuck on a gate
    # Review round 1: the real CLI refusal text is "⛔ done 拒绝:…"
    ("block:⛔ done 拒绝:progress.md 本条那节没写到后续排期 bl-1a2b3c4d", ["done 闸不放"]),
    ("block:not-landed   1a2b3c4d5e6f  origin/main 上没有这条提交 —— 去推", [SH.NOT_PUSHED]),
    ("block:landed HEAD rc 1,提交还在本地", [SH.NOT_PUSHED]),
    ("block:跑了 landed HEAD 结果 not-landed", [SH.NOT_PUSHED]),
    # unjudgeable landed (rc 2 / unknown) ⛔ doesn't count as not pushed: the redispatch prompt would push again, and repushing with an unknown result is a side effect
    ("block:landed HEAD rc 2,判不了,结果未知", []),
    ("block:⚠ unknown:1 条判不了(1a2b3c4d)—— ⛔ 不许当成没交付去重推,先把判不了修掉", []),
])
def test_process_gates_named(text, gates):
    # Red when: PROCESS_GATES misses the round-count / defer / done / unpushed gates in the real text, or treats "already pushed / already passed" as stuck
    assert SH.process_gates(text) == gates


@pytest.mark.parametrize("text", [T1203, T2319])
def test_replay_481_blocks_are_not_alex_asks(text):
    # Red when: real_asks treats "误授权" (a defect description), "上线后,再验收 Alex 本人" or "Alex 本人两处验收待发布后" (future work) as current asks
    assert SH.real_asks(text) == []


@pytest.mark.parametrize("text", [
    "block:需要 Alex 重新登录 Codex 号;另外 landed 核对未进 origin/main",
    "block:要 Alex 拍板走方案 A 还是 B,backlog defer 拒绝",
    "block:Lark 控制台要开通 im:message 权限,提交未在 origin/main",
    "block:token 已过期需重新授权;机器只计两轮",
    # "待发布后" only covers its own clause; ⛔ not carried across commas onto a real ask in the second half
    "block:旧功能待发布后验收，但现在需要 Alex 登录 Codex 号，backlog defer 拒绝",
    "block:修完并上线后验收，需要 Alex 拍板走方案 A 还是 B，done 拒绝",
    # "later" only exempts acceptance: a login in the same clause is needed now
    "block:backlog defer 拒绝。需要 Alex 登录以便发布后再验收",
])
def test_real_asks_still_reported(led, text):
    # Red when: workflow-gate words also cover real asks (login / decision / permission / authorization) and turn them into auto-redispatch
    assert SH.real_asks(text)
    d = SH.decide("bl-1", text, led)
    assert d.action == "human" and d.kind != SH.PROCESS


def test_later_lead_in_only_covers_the_clause_it_introduces():
    # Red when: the "上线后，再…" lead-in spans into other clauses; or "上线后，再验收 Alex 本人" is treated as a current ask
    assert SH.real_asks("block:问题修完并上线后，再验收 Alex 本人在两个频道各说三句") == []
    assert SH.real_asks("block:问题修完并上线后，再验收，需要 Alex 重新登录 Codex 号")


def test_review_blockers_with_round_gate_go_process_not_review_stall(led):
    # Red when (review round 1): "unfixed high/medium" + "only counted two rounds / defer refused" enters the REVIEW convergence gate first,
    # so a session missing only rounds / handoff with zero commits is reported to the owner as "not converging" in round 2
    text = "block:dev-review 还有 2 条未修 high/medium，机器只计两轮，backlog defer 拒绝"
    assert SH.REVIEW in {c.kind for c in SH.classify(text)}
    seen = [SH.decide("bl-1", text, led, head="h1") for _ in range(SH.PROCESS_REPORT_AT)]
    assert [(d.action, d.kind) for d in seen] == [("redispatch", SH.PROCESS)] * (SH.PROCESS_REPORT_AT - 1) + \
        [("human", SH.PROCESS)]
    # only unfixed blockers, not stuck on round count / defer / done: the REVIEW convergence gate as before
    plain = "block:dev-review 还有 2 条未修 high/medium，pre-push 偶发红"
    assert SH.decide("bl-2", plain, led, head="h1").kind == SH.REVIEW


@pytest.mark.parametrize("text,kinds", [
    ("block:push 被拒，随后 landed HEAD rc 2", ()),
    ("block:git push 被拒;landed 判不了", ("not_pushed",)),
    ("block:push rejected", ("git_error",)),
])
def test_push_unknown_is_not_not_pushed(led, text, kinds):
    # Red when (review round 2): "push 被拒" / the not_pushed failure is present but the push state is unjudgeable (landed rc 2 / git_error)
    # and still counts as "not pushed" → the redispatch prompt pushes again while the remote state is unknown
    assert SH.NOT_PUSHED not in SH.gates_for(text, kinds)
    assert SH.decide("bl-1", text, led, problem_kinds=kinds).kind != SH.PROCESS


def test_not_pushed_alone_does_not_preempt_main_session_block(led):
    # Red when (review round 2): with only the not_pushed failure, PROCESS preempts the main-session blocker, so "主会话需先切换 dispatcher"
    # is redispatched to the original dev session and the repair session never receives the prerequisite
    d = SH.decide("bl-1", "block:主会话:需先切换 dispatcher 再接着做", led, problem_kinds=("not_pushed",))
    assert (d.action, d.kind) == ("fix", SH.SESSION)
    # stuck on round count / defer gates in the same text: still redispatched as a workflow gate (the real text starts with "主会话:…")
    d = SH.decide("bl-2", "block:主会话:需先切换 dispatcher;机器只计两轮", led, problem_kinds=("not_pushed",))
    assert d.kind == SH.PROCESS


def test_human_card_keeps_hard_fault_clause_with_path():
    # Red when (review round 2, low): "磁盘空间不足 /var/log/syslog" is dropped as a whole clause because of the path, leaving only generic card text
    _, body = SH.human_text("bl-1", "t", SH.Decision("human", SH.HUMAN, ""), "block:磁盘空间不足 /var/log/syslog,写不进去")
    assert "磁盘空间不足" in body


def test_heal_without_worktree_gives_no_push_steps(env):
    # Red when (review round 2, high): ops items have no separate worktree, yet the redispatch prompt still says pull --rebase / push origin HEAD:main,
    # which would push other items' local commits from the main worktree too
    it = env.bl.add("查 HA 日志", kind="ops", expert="gideon-ha", auto=True)
    d = env.dispatcher(FakeGit(), notify=True, sids=TD.SIDS, max_repairs=0)
    d._last_kinds = ("not_pushed",)
    extra = d._heal(it, D.Outcome(it.id, D.BLOCKED, "block:机器只计两轮"), None)
    assert "卡在开发流程闸" in extra and "git push" not in extra and "pull --rebase" not in extra
    assert "for the main session to check" in extra and "- dev-review 计轮:" in extra
    it2 = env.bl.add("写代码", auto=True)
    extra = d._heal(it2, D.Outcome(it2.id, D.BLOCKED, "block:机器只计两轮"), env.root)
    assert "git push origin HEAD:main" in extra


def test_gate_names_survive_notification_scrub():
    # Red when (review round 1, low): the gate name contains jargon like origin/main and is masked as "未推到" or sent for rewriting on its way to the card
    from gideon import plainout as PO
    for name, _ in SH.PROCESS_GATES:
        assert PO.scrub(name) == name and not PO.JARGON_RE.search(name) and not PO.INTERNAL_RE.search(name), name


def test_round_hint_allows_segment_base():
    # Red when (review round 1): round-count redispatch always says not to pass --base; after a rebase the default start is pulled early by old blockers and repeated truncation has no way out
    assert "--base <segment start>" in D.PROCESS_HINT["dev-review 计轮"]
    assert "rc 2 = undecidable, never re-push" in D.PROCESS_HINT[SH.NOT_PUSHED]


def test_hard_fault_with_process_gate_still_reported(led):
    # Red when: hard errors like a full disk alongside "defer 被拒" are auto-redispatched as a workflow gate
    d = SH.decide("bl-1", "block:No space left on device;backlog defer 拒绝", led)
    assert d.kind != SH.PROCESS and d.action == "human"


@pytest.mark.parametrize("text", [T1203, T2319])
def test_replay_481_redispatches_twice_then_reports_with_gate(led, text):
    # Red when: the real text is pushed to the owner right away (old behavior action=human kind=human); or repeated sticking is never reported; or the card doesn't say which gate
    seen = [SH.decide("bl-481dc60b", text, led, problem_kinds=("not_pushed",)) for _ in range(SH.PROCESS_REPORT_AT)]
    assert [d.action for d in seen] == ["redispatch"] * (SH.PROCESS_REPORT_AT - 1) + ["human"]
    assert all(d.kind == SH.PROCESS for d in seen)
    last = seen[-1]
    assert "开发流程闸" in last.note and SH.NOT_PUSHED in last.note
    _, body = SH.human_text("bl-481dc60b", "t", last, text)
    assert "卡在:开发流程闸「" in body and "不用你登录或动手" in body
    assert "主会话" not in body and "接续" not in body                    # ⛔ never pick "what you need to do" from the raw text
    # reported = this period is closed: after the owner reopens, PROCESS_REPORT_AT - 1 more auto-redispatches are allowed
    assert SH.decide("bl-481dc60b", text, led).action == "redispatch"


def test_not_pushed_kind_alone_is_a_process_gate(led):
    # Red when: with the not_pushed verification failure (no push wording in the text) it isn't treated as a workflow gate and is pushed to the owner
    d = SH.decide("bl-1", "未 done:排期状态是 doing,不是 done", led, problem_kinds=("not_done", "not_pushed"))
    assert (d.action, d.kind) == ("redispatch", SH.PROCESS)
    assert SH.NOT_PUSHED in d.note


def test_process_hint_covers_every_gate():
    # Red when: a new workflow gate is added without a correct path in dispatch.PROCESS_HINT (the redispatch prompt wouldn't say how to pass it)
    assert set(D.PROCESS_HINT) == {name for name, _ in SH.PROCESS_GATES}


# ---------- Notification text: no broken sentences after masking ----------

_HOLE = re.compile(r"的\s+[一-鿿]|版本\s*[。;；\n]|见\s*[,，。]|真实\s+与")


@pytest.mark.parametrize("text", [T1203, T2319])
def test_human_card_has_no_masked_holes(text):
    # Red when (real card text "要你做什么:主会话:发布前从独立 worktree 的 接续，代码版本"):
    # clauses left with holes after masking hashes / paths / internal terms still reach the card
    _, body = SH.human_text("bl-481dc60b", "t", SH.Decision("human", SH.HUMAN, "需要 Alex"), text)
    assert not _HOLE.search(body), body
    assert "worktree 的 接续" not in body and "代码版本" not in body
    assert "要你做什么:看一眼上面卡在哪并拍板" in body                     # "误授权" isn't treated as something he must do


def test_human_card_ask_is_not_a_defect_description():
    # Red when: "what you need to do" is picked from the clause hitting a human-action word without excluding defect descriptions ("旧预览误授权") → telling the owner to "误授权"
    _, body = SH.human_text("bl-1", "t", SH.Decision("human", SH.HUMAN, ""), "block:旧预览误授权还没修完,数据库连不上")
    assert "要你做什么:看一眼上面卡在哪并拍板" in body and "误授权" not in body.split("要你做什么:")[1]


def test_human_card_keeps_real_ask_even_if_masked():
    # Red when: dropping broken clauses also drops the real ask (what the owner must do can't be omitted just because it contains a codename)
    _, body = SH.human_text("bl-1", "t", SH.Decision("human", SH.HUMAN, ""),
                            "block:需要 Alex 在 Lark 控制台给 cli_a1b2c3 开通权限,部署未完成")
    assert "开通权限" in body.split("要你做什么:")[1]


def test_dropped_sentence_end_returns_its_full_stop():
    # Red when: dropping the sentence-final segment also drops its period, gluing two sentences together with a comma
    assert SH._drop_holed("17 条已建库，编号在 progress.md。三次审查不计") == "17 条已建库。三次审查不计"


# ---------- End to end: dispatcher auto-redispatches with the raw text, no owner push ----------

def test_e2e_481_block_redispatched_with_original_text_no_push(env):
    # Red when: blocks like the real text are pushed to the owner right away / not redispatched / the redispatch prompt lacks the previous text and each gate's correct path
    it, d, outs = _run_one(env, FakeGit(), [(D.BLOCKED, T2319, ("not_pushed",)), "ok"])
    assert [o.result for o in outs] == [D.VERIFIED], outs
    assert len(env.calls()) == 2 and not any("要你看" in t for t, _ in env.pushed), env.pushed
    prompt = env.calls()[1]["argv"][-1]
    assert "卡在开发流程闸" in prompt and "机器只计两轮，backlog defer 拒绝" in prompt       # previous raw text
    assert "backlog defer <follow-up id>" in prompt and "landed HEAD" in prompt              # each gate's correct path
    assert it.id not in D.parked_ids()


def test_e2e_not_pushed_kind_gets_push_hint(env):
    # Red when (mutant M9): the block text has no push wording, only the not_pushed failure, and the redispatch prompt omits the "没推上主线" correct path
    it, d, outs = _run_one(env, FakeGit(), [(D.BLOCKED, "block:机器只计两轮", ("not_pushed",)), "ok"])
    assert [o.result for o in outs] == [D.VERIFIED], outs
    prompt = env.calls()[1]["argv"][-1]
    assert f"- {SH.NOT_PUSHED}:" in prompt and "landed HEAD" in prompt and "- dev-review 计轮:" in prompt


def test_e2e_481_reported_after_three_process_blocks(env):
    # Red when: stuck on workflow gates repeatedly → endless redispatch (never reported), or reported on the first time
    it, d, outs = _run_one(env, FakeGit(), [(D.BLOCKED, T1203, ("not_pushed",))] * 4)
    assert outs[0].result == D.BLOCKED and len(env.calls()) == SH.PROCESS_REPORT_AT
    [(t, b)] = [(t, b) for t, b in env.pushed if "要你看" in t]
    assert t.startswith(f"{it.id}「") and "开发流程闸" in b and "dev-review 计轮" in b
    assert it.id in D.parked_ids()
