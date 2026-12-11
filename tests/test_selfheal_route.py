"""Routing of self-heal blockers: things the main session can do → repair session (no owner push); only real-event acceptance left → awaiting live test (no "stuck" card);
owner cards say in one plain sentence where it's stuck and who's handling it, ⛔ no raw block text / commands / paths.
Block texts and card texts below are Chinese by design (they exercise the Chinese parsers and Lark cards). Tokens quoted in comments:
"主会话:" = main session:, "等实测:" = awaiting live test:, "需要 Alex" = needs Alex, "卡在" = stuck at, "不用你做" = nothing for you."""
from __future__ import annotations

import re
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from gideon import plainout as PO
from gideon.dev import dispatch as D
from gideon.dev import selfheal as SH
from tests import test_dispatch as TD
from tests.test_dispatch import FakeGit
from tests.test_selfheal import _run_one

env = TD.env

# two real block texts (the first mentions "repo-autosync-friday", which old code misread as a deploy step)
T95A = ("block:第一块已交付并推上 origin/main(daf985f):friday 装好(clone+3.15.1 venv+PG17+库连通+托管号可取+githooks,"
        "真 pre-push 2m50s 推成功 vs server 9~16m)、dispatcher 单一开关、macOS 内存守护、repo-autosync-friday/logship-friday 已装。"
        "未做=切换本身:本会话跑在 server 派活器上不能自切,且 friday 首次真派活未验。需主会话在当前无单在跑时按 "
        "docs/design/dispatch-friday.md「切换」5 步做:drain→machines.toml dispatcher 挪 friday + dispatch-queue 服务改 friday "
        "launchd→rsync order.txt/history.jsonl/heal→deploy apply→读回,并盯第一条在 friday 的派活。")
T95B = ("block:第一块已在 origin/main(daf985f)。剩切换本身:本会话跑在 server 派活器上不能自切;需主会话在无单在跑时按 "
        "docs/design/dispatch-friday.md「切换」5 步做(drain→dispatcher 挪 friday→迁 order/history→deploy apply→读回并盯首条 "
        "friday 派活)。dispatch 自愈的部署步骤只读回 server 服务,与切换无关。")
# real block text: code is live, only the owner's next real charging session remains
T728 = ("block:代码已上线(origin/main c7ad826..6223cdf,server cron 04:22 起跑新版,ChargePoint 保活通)。测试 test_chargepoint.py "
        "20 条 + test_tesla_charge.py 新 21 条,mutate 15 处红绿;实测(server):真读 EXAMPLE 桩计价,11-13 真会话回放(真 HA 历史 + "
        "真会话详情 / 计价)插枪 / 充满 / 小结实付 3.72 CAD 与 App 一致。知识:knowledge/gideon-dev/chargepoint-driver-api-readonly.md。"
        "卡在验收要的真插枪:需要 Alex 下次充电时看 Elsa 私信——ChargePoint 一次(插枪 5 分钟内首条、计价 / 预计充满对照 App、"
        "免费期结束前 10 分钟催拔、拔后小结费用对照 App)+ 非 ChargePoint 一次(不催拔)。看完说一声对不对,就可以收口。")
RAW = ("block:要 Alex 在 Lark 控制台点授权;先跑 `bin/gideon-dev deploy apply --execute`,"
       "日志在 /home/alex/.local/state/gideon/dispatch/events.jsonl,service_stale 8a388f1c")


@pytest.fixture
def led(tmp_path):
    return SH.Ledger(tmp_path / "d", lambda: datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc))


# ---------- Classification: decided by code ----------

@pytest.mark.parametrize("text", [T95A, T95B, "block:主会话:重启 friday 上的 relay 再读回", "要主会话切换 dispatcher"])
def test_session_doable_block_goes_to_fix_session_not_alex(led, text):
    # Red: drop the SESSION class / an incidental autosync mention steals it as a deploy step → human / deploy (it used to push the owner directly)
    d = SH.decide("bl-95ed9a7d", text, led)
    assert d.action == "fix" and d.kind == SH.SESSION


def test_session_block_with_alex_only_step_still_goes_to_alex(led):
    # Red: _HUMAN_STRONG doesn't block → things needing the owner's login are also handed to a repair session and he never finds out
    d = SH.decide("bl-x", "block:需主会话切换 dispatcher,另外要 Alex 登录 Lark 开发者后台", led)
    assert d.action == "human"


def test_replay_459_session_words_but_alex_must_add_cname_goes_to_alex(led):
    # Red: SESSION ignores "需 Alex 在…" / public exposure → asking the owner to add a CNAME or disturbing the family is silently handed to a repair session (caught by a replay against the real DB)
    t = ("block:前置未就绪:① 公网入口代码已 done 但未对外启用,上线在 bl-178f2ae0(open,主会话执行);"
         "③ 需 Alex 在 Cloudflare 加 CNAME gideon→alex.me(灰云);④ 验收要实机动空调,无人值守会打扰家人。")
    assert SH.decide("bl-459d6527", t, led).action == "human"
    assert SH.decide("bl-a", "block:需主会话切换;需 Alex 确认一下顺序", led).action == "human"
    assert SH.decide("bl-b", "block:需主会话把公网入口对外启用", led).action == "human"     # public exposure blocks the handoff even without naming the owner


def test_service_stale_problem_still_runs_deploy_even_with_session_words(led):
    # Red: SESSION unconditionally preempts deploy → a really stale service (verification failure) is no longer auto-restarted and read back
    d = SH.decide("bl-x", "需主会话看一下", led, problem_kinds=("service_stale",))
    assert d.action == "deploy"


def test_fix_session_tries_are_capped_then_handed_to_main_session(led):
    # Red: drop MAX_FIX_TRIES → endless repair sessions when the same kind of block recurs after a fix
    acts = [SH.decide("bl-y", T95B, led).action for _ in range(SH.MAX_FIX_TRIES + 1)]
    assert acts == ["fix"] * SH.MAX_FIX_TRIES + ["handoff"]


def test_await_live_replay_728_is_not_stuck_and_asks_one_plain_sentence(led):
    # Red: drop AWAIT_LIVE → falls into HUMAN and sends "stuck, needs your look / decision" (the owner asked why it was "stuck")
    d = SH.decide("bl-728ffc31", T728, led)
    assert d.action == "await_live" and d.ask == "下次充电时看 Elsa 私信" and not d.reported
    led.mark_reported(d.fid)                                      # recorded as reported after dispatcher pushes successfully
    assert SH.decide("bl-728ffc31", T728, led).reported           # second time for the same item: already reminded (red: not tracked per item → pushed every tick)


def test_await_live_marker_and_fallback_sentence(led):
    assert SH.decide("bl-z", "block:等实测:下次 Mia 上学日早上看一眼 Bark;代码已推", led).ask == "下次 Mia 上学日早上看一眼 Bark"
    assert SH.live_ask("只差真实事件验收") == "下次真实用到它的时候看一眼结果对不对"
    assert "/" not in SH.live_ask("等实测:下次看 /home/alex/x.log 里的结果")


def test_cloudflare_text_with_session_block_is_not_swallowed_as_pure_cloudflare(led):
    # Red: the Cloudflare criteria in _other_causes / decide don't recognize SESSION → a main-session blocker is silently backed off as a pure block
    d = SH.decide("bl-c", "Cloudflare 临时拦截;需主会话切换 dispatcher", led)
    assert d.action == "fix"


# ---------- Card: one plain sentence, no raw text / commands / paths ----------

def test_human_card_has_no_raw_block_commands_or_paths_and_says_who_is_handling():
    # Red: human_text pastes the whole _plain text into "卡在" again / doesn't strip commands → backticks, bin/, --execute, paths, hashes leak
    head, body = SH.human_text("bl-x", "标题", SH.Decision("human", SH.HUMAN, "需要 Alex"), RAW)
    assert PO.problem(body) is None
    for bad in ("`", "bin/", "--execute", "/home/", "events.jsonl", "service_stale", "8a388f1c", "block:"):
        assert bad not in body, bad
    stuck = re.search(r"卡在:([^。\n]*)", body).group(1)
    assert ";" not in stuck and ";" not in stuck and len(stuck) <= 60       # one sentence (red: several clauses joined)
    assert "谁在处理:" in body and "授权" in body.split("要你做什么:")[1]   # what he must do is its own sentence


def test_live_card_is_not_stuck_and_carries_the_ask():
    head, body = SH.live_text("bl-728ffc31", "充电提醒", SH.Decision("await_live", SH.AWAIT_LIVE, ask="下次充电时看 Elsa 私信"))
    assert "卡住" not in head and "不是卡住" in body and "下次充电时看 Elsa 私信" in body
    assert PO.problem(body) is None


# ---------- End to end: dispatcher wired to the repair session ----------

def _fx(**kw):
    base = {"status": "fixed", "conclusion": "已按切换步骤做完并读回", "evidence": "dispatch status 显示 friday", "todo": "不用你做",
            "code_change": "", "what_happened": ""}
    return SimpleNamespace(**{**base, **kw})


def test_e2e_fix_session_fixed_redispatches_without_pushing_alex(env):
    # Red: _heal doesn't handle fix → pushes the owner / doesn't redispatch
    seen = []
    it, d, outs = _run_one(env, FakeGit(), [(D.BLOCKED, T95B, ()), "ok"],
                           fixer=lambda i, t, det: seen.append((i, det)) or _fx())
    assert [o.result for o in outs] == [D.VERIFIED], outs
    assert seen and seen[0][0] == it.id and "需主会话" in seen[0][1]
    assert len(env.calls()) == 2 and "handled by the fix session" in env.calls()[1]["argv"][-1]
    assert not env.pushed or not any("要你看" in t for t, _ in env.pushed)


def test_e2e_fix_session_needs_alex_pushes_one_plain_card(env):
    it, d, outs = _run_one(env, FakeGit(), [(D.BLOCKED, T95B, ())],
                           fixer=lambda *a: _fx(status="need_alex", todo="在 friday 的 ego 里登录一次 Lark 开发者后台"))
    cards = [b for t, b in env.pushed if "要你看" in t]
    assert len(cards) == 1 and "登录一次 Lark 开发者后台" in cards[0] and "修复会话查过了" in cards[0]
    assert "dispatch-friday" not in cards[0] and "drain" not in cards[0] and PO.problem(cards[0]) is None


@pytest.mark.parametrize("fx", [None, "crash", _fx(status="need_code", code_change="改 dispatch 的 machines 判据")])
def test_e2e_fix_session_failed_hands_off_silently(env, fx):
    # Red: a failed repair session pushes Alex / a crash blows up the queue / no hand-to-main-session note is left
    def fixer(*a):
        if fx == "crash":
            raise RuntimeError("boom")
        return fx
    it, d, outs = _run_one(env, FakeGit(), [(D.BLOCKED, T95B, ())], fixer=fixer)
    assert outs[0].result == D.BLOCKED and not any("要你看" in t for t, _ in env.pushed)
    assert it.id in D.parked_ids() and it.id in d._edge
    notes = [x["text"] for x in env.bl.get(it.id).log if x["text"].startswith("note:")]
    assert notes and "交主会话" in notes[-1] and "backlog reopen" in notes[-1]


FRESH = dict(service_gate=lambda root, sleep=None: "")       # service reads back as the new version (⛔ unit tests must not touch real pm2 / autosync)


@pytest.fixture
def no_review_blockers(monkeypatch):
    from gideon.dev import review as RV
    monkeypatch.setattr(RV, "gate_problem", lambda root: "")


def test_e2e_await_live_pushes_once_without_stuck_and_notes_backlog(env, no_review_blockers):
    it, d, outs = _run_one(env, FakeGit(), [(D.BLOCKED, T728, ())], fixer=lambda *a: pytest.fail("不该起修复会话"), **FRESH)
    assert len(env.pushed) == 1 and "卡住" not in env.pushed[0][0] and "下次充电时看 Elsa 私信" in env.pushed[0][1]
    assert it.id in D.parked_ids() and it.id in d._edge
    assert any("等实测:下次充电时看 Elsa 私信" in x["text"] for x in env.bl.get(it.id).log)
    assert d.ledger().get(SH.fault_id(it.id, SH.AWAIT_LIVE, "live")).get("reported")


def test_default_fixer_uses_fix_session_with_dispatch_intro(monkeypatch):
    # Red: default_fixer doesn't swap the opener → the repair session thinks the owner replied "修" in the thread
    seen = {}
    sys.path.insert(0, str(D.C.REPO_ROOT / "services"))
    from feishu_bot import fixsession as FS
    real_fix = FS.fix
    monkeypatch.setattr(FS, "fix", lambda ctx, thread, alex, intro="": seen.update(thread=thread, intro=intro) or "fx")
    assert D.default_fixer("bl-1", "切换", "需主会话做 X") == "fx"
    assert "bl-1" in seen["intro"] and "dispatcher" in seen["intro"] and seen["thread"] == "需主会话做 X"
    task = {}
    real_fix("", "卡点", "w", intro="派活器开场", run=lambda t, chain: task.update(p=t.prompt) or SimpleNamespace(ok=False, data=None))
    assert task["p"].startswith("派活器开场") and "回了「修」" not in task["p"]


def test_human_card_strips_commands_when_the_command_clause_is_the_stuck_point():
    # Red: _plain_parts.clean doesn't strip backticks / flags → "deploy apply --execute" shows up in "卡在"
    _, body = SH.human_text("bl-x", "t", SH.Decision("human", SH.HUMAN, ""),
                            "block:新服务还没装上,先跑 `bin/gideon-dev deploy apply --execute` 再读回")
    stuck = re.search(r"卡在:([^。\n]*)", body).group(1)
    assert "新服务还没装上" in stuck and "--execute" not in body and "deploy apply" not in body


def test_e2e_await_live_already_reported_does_not_push_again(env, no_review_blockers):
    # Red: _heal ignores d.reported → redispatches / re-pushes "please take a look" every tick
    it = env.bl.add("充电提醒", auto=True)
    env.set_plan(session=True, marker="done", item_file=TD.item_file(env, it))
    d = env.dispatcher(FakeGit(), notify=True, max_repairs=0, **FRESH)
    d.ledger().update(SH.fault_id(it.id, SH.AWAIT_LIVE, "live"), reported=True)
    d.verify = lambda item_id, where=None, ops=False: D.Verdict(D.BLOCKED, T728, [])
    d.run(it.id)
    assert not env.pushed and it.id in D.parked_ids()


# ---------- Review round 1 ----------

@pytest.mark.parametrize("text", [
    "落地改动不归它:领域开发闸兜底:…;review 有未修 high/medium:dev-review 还有 2 条未修的 high/medium",
    "落地改动不归它:…(另:block:要 Alex 在手机上点确认)",
    "落地改动不归它:…(另:block:等实测:下次充电时看私信)",
    "落地改动不归它:…(另:Cloudflare 临时拦截 403 Attention Required,不是号的问题,稍后重试)",
])
def test_foreign_landed_always_hands_off_to_main_session(led, text):
    # Red when: foreign_landed coexisting with other blockers is taken by another class — another review round (the session keeps editing someone else's code) /
    #          owner push / parked awaiting live test / Cloudflare backoff; changes a domain session landed outside its ownership can only go to the main session
    d = SH.decide("bl-f", text, led, problem_kinds=(D.NO_OWNER, D.NO_REVIEW))
    assert d.action == "handoff" and d.kind == SH.FOREIGN and d.fid.startswith("bl-f:" + SH.FOREIGN), d
    assert D.NO_OWNER == SH.FOREIGN and D.NO_OWNER not in D.REPAIRABLE


def test_live_blockers_match_dispatch_problem_kinds():
    # Red: LIVE_BLOCKERS has a wrong kind name (e.g. unpushed) → unpushed items are also described as "code is live"
    assert set(SH.LIVE_BLOCKERS) == {D.DIRTY, D.NOT_PUSHED, D.GIT_ERROR, D.NO_DEPLOY, D.NO_REVIEW}


@pytest.mark.parametrize("kind", [D.DIRTY, D.NOT_PUSHED])
def test_await_live_not_claimed_when_code_not_pushed_or_tree_dirty(led, kind):
    # Red: awaiting-live ignores verification failures → unpushed commits / dirty tree are parked with a "code is live" notice
    assert SH.decide("bl-l", T728, led, problem_kinds=(D.NOT_DONE, kind)).action != "await_live"
    assert SH.decide("bl-m", T728, led, problem_kinds=(D.NOT_DONE, D.NO_EVIDENCE)).action == "await_live"


def test_other_human_ask_is_not_swallowed_by_session_or_live(led):
    # Red: SESSION / awaiting-live override human asks not in the hard-word list ("需要人工处理", needs manual handling)
    assert SH.decide("bl-n", "block:需主会话切换;另外需要人工处理旧数据", led).action == "human"
    assert SH.decide("bl-o", "block:等实测:下次充电时看私信;另外需要人工处理旧数据", led).action == "human"
    # Round 2: other clauses naming the owner can't be suppressed by awaiting-live either (red: deleting every "需要 Alex" before judging)
    assert SH.decide("bl-r", "block:等实测:下次充电时看私信;另外需要 Alex 检查旧数据", led).action == "human"
    assert SH.decide("bl-s", "block:等实测:下次充电时看私信;旧数据必须 Alex 本人核对", led).action == "human"
    # Round 3: a human ask after a comma in the same sentence can't be exempted with the whole sentence (red: skipping the whole clause that hit awaiting-live)
    assert SH.decide("bl-t", "block:等实测:下次充电时看私信\uff0c另外需要人工处理旧数据", led).action == "human"
    assert SH.decide("bl-u", "block:等实测:下次充电时看私信,另外需要人工处理旧数据", led).action == "human"
    assert SH.decide("bl-v", "block:等实测:下次充电时看私信,旧数据必须 Alex 本人核对", led).action == "human"


def test_fullwidth_colon_markers_are_recognised(led):
    # Red: marker regexes only accept half-width colons → full-width "主会话:" / "等实测:" aren't recognized
    assert SH.decide("bl-p", "block:主会话\uff1a重启 friday 上的 relay", led).action == "fix"
    d = SH.decide("bl-q", "block:等实测\uff1a下次上学日看一眼 Bark\u3002其余都好", led)
    assert d.action == "await_live" and d.ask == "下次上学日看一眼 Bark"


def test_e2e_need_alex_without_todo_uses_conclusion_not_no_action(env):
    # Red: need_alex uses the default "不用你做" → the card tells him to act and then says he doesn't need to
    it, d, outs = _run_one(env, FakeGit(), [(D.BLOCKED, T95B, ())],
                           fixer=lambda *a: _fx(status="need_alex", todo="不用你做", conclusion="要你在 friday 上点一次信任这台电脑"))
    [card] = [b for t, b in env.pushed if "要你看" in t]
    assert "点一次信任这台电脑" in card.split("要你做什么:")[1] and "不用你做" not in card


# ---------- Review round 2 ----------

def test_e2e_await_live_with_stale_service_goes_to_deploy_not_live(env, no_review_blockers):
    # Red: blocked items don't recheck service versions → "code is live" even though the service still runs old code (verify returns early for blocked)
    ran = []
    it, d, outs = _run_one(env, FakeGit(), [(D.BLOCKED, T728, ())], service_gate=lambda root, sleep=None: "feishu-bot 跑的是旧版本",
                           idle_restarter=lambda root, sleep=None: ran.append(1) or ([], []))
    assert ran and not any("已上线" in t for t, _ in env.pushed)


def test_e2e_await_live_with_review_blockers_redispatches_not_live(env, monkeypatch):
    # Red: blocked items don't recheck review → parked awaiting live test with unfixed high/medium
    from gideon.dev import review as RV
    monkeypatch.setattr(RV, "gate_problem", lambda root: "还有 2 条未修的 high/medium")
    it, d, outs = _run_one(env, FakeGit(), [(D.BLOCKED, T728, ()), "ok"], **FRESH)
    assert [o.result for o in outs] == [D.VERIFIED] and "keep fixing + re-review" in env.calls()[1]["argv"][-1]
    assert not any("已上线" in t for t, _ in env.pushed)


def test_hard_fault_or_transient_beside_live_or_session_is_not_swallowed(led):
    # Red: ignoring _HARD_FAULT / transient → "磁盘已满" described as only awaiting live test / silently handed to a repair session
    assert SH.decide("bl-w", "block:等实测:下次充电时看结果;磁盘已满", led).action != "await_live"
    assert SH.decide("bl-x1", "block:需主会话切换;no space left on device", led).action not in ("fix", "handoff")
    assert SH.decide("bl-x2", "block:等实测:下次充电时看结果;拉取超时", led).action != "await_live"


def test_e2e_await_live_with_notify_off_is_not_marked_reported(env, no_review_blockers):
    # Red: recorded as reminded while notifications are off → never reminded about this item once notifications are back on
    it, d, outs = _run_one(env, FakeGit(), [(D.BLOCKED, T728, ())], **FRESH)
    d2 = env.dispatcher(FakeGit(), notify=False)
    it2 = env.bl.add("另一单", auto=True)
    env.set_plan(session=True, marker="done", item_file=TD.item_file(env, it2))
    d2.verify = lambda item_id, where=None, ops=False: D.Verdict(D.BLOCKED, T728, [])
    d2.service_gate = FRESH["service_gate"]
    d2.run(it2.id)
    assert not d2.ledger().get(SH.fault_id(it2.id, SH.AWAIT_LIVE, "live")).get("reported")


# ---------- Awaiting live test mixed with unrecognized faults ----------

# real block text: commas in the continuation and a semicolon inside parentheses, still one awaiting-live sentence
TD9C = ("block:等实测:下次 Klasso 老师消息推到群里时,在那条通知的话题里让 Elsa「帮我回老师…」,看过原文回「做」,看话题里回不回"
        "「已发给 …,回读会话里最新一条和原文一致」(11-17 那条旧通知没记会话,会被拒、请你自己发;之后的新通知才能代发)"
        "(worktree 留着:/home/alex/.local/state/gideon/worktrees/bl-d9c309c8)")


@pytest.mark.parametrize("text", [
    "block:等实测:下次充电时看私信;数据库连接失败",
    "block:等实测:下次充电时看私信；数据库连接失败",
    "block:等实测:下次充电时看私信。数据库连接失败",
    "block:等实测:下次充电时看私信\n数据库连接失败",
    "block:等实测:下次充电时看私信,数据库连接失败",
    "block:数据库连接失败,等实测:下次充电时看私信",
    "block:等实测:下次充电时看私信(另:数据库连接失败)",
    "block:等实测:下次充电时看私信(另:数据库连接池满了)",       # "(另:" starts a new sentence; not treated as a parenthetical continuation
    "block:等实测:下次充电时看私信(备注;数据库连接失败)",
    "block:等实测:下次充电时看私信;代码已上线(数据库卡住)",
    "block:等实测:下次充电时看私信;代码已推,但 cron 没起来",
    # Review round 1: independent blockers without fault words in the continuation / same-sentence faults starting with a consequence label
    "block:等实测:下次充电看通知,数据库连接断开",
    "block:等实测:下次充电看通知,数据库连不到主库",
    "block:等实测:下次充电时看私信;缺实测:等待充电,数据库连接失败",
    "block:等实测:下次充电时看私信;未 done:数据库连不到主库",
    # Review round 2: "主会话:" isn't boilerplate; single-character action words mid-segment aren't owner actions
    "block:等实测:下次充电时看通知;主会话:数据库连接池已满",
    "block:等实测:下次充电时看通知,数据库回滚到旧版本",
    # Review round 3: negation at the start of boilerplate ("尚未完成", not yet done); another task glued into the hit segment without a comma ("需要 / 要" …, need)
    "block:测试尚未完成;等实测:下次充电时看结果",
    "block:代码还没推;等实测:下次充电时看结果",
    "block:等实测:下次充电时看结果数据库需要迁回旧版本",
    "block:等实测:下次充电时看结果数据库要重建索引",
])
def test_live_with_unrecognised_fault_is_reported_not_parked(led, text):
    # Red: awaiting-live only checks the human / transient / hard-error regexes → an unrecognized "数据库连接失败" in the same text still parks as await_live and hides a real fault
    assert SH.live_unrecognised(text)
    assert SH.decide("bl-91a", text, led).action == "human"


@pytest.mark.parametrize("text", [T728, TD9C, "block:等实测:下次 Mia 上学日早上看一眼 Bark;代码已推",
                                  "block:等实测：下次上学日看一眼 Bark。其余都好",
                                  "block:等实测:下次充电时看私信;测试 20 条,mutate 15 处红绿;知识:knowledge/x.md",
                                  "blocked:等实测:下次充电时看私信;未 done:排期状态是 doing,不是 done",
                                  # Round 3: fault words inside observation questions for the owner aren't faults; continuations starting with "需要你 / 要 Alex" are actions
                                  "block:等实测:下次充电时看是否报错",
                                  "block:等实测:下次充电时看有没有推送;代码已上线",
                                  "block:等实测:下次充电时看私信,需要你对照 App"])
def test_live_with_only_wrapup_boilerplate_still_awaits(led, text):
    # Red: boilerplate clauses (code live / tests / knowledge / tell me when looked) or commas / parenthesized semicolons in the continuation treated as unrecognized → real awaiting-live misreported as human
    assert SH.live_unrecognised(text) == ""
    assert SH.decide("bl-91b", text, led).action == "await_live"


def test_live_unrecognised_is_not_handed_to_fix_session(led):
    # Red (review round 1): unrecognized text only vetoes awaiting-live without becoming a cause → with "主会话…" in the same text it goes owned to a repair session and the real fault isn't reported
    d = SH.decide("bl-91c", "block:等实测:下次充电看通知;主会话:处理收尾;数据库连接失败", led)
    assert d.action == "human"
    # awaiting-live mixed with main-session text: the main-session sentence isn't boilerplate (may hide a fault); report the whole text as human — over-report rather than under-report
    assert SH.decide("bl-91d", "block:等实测:下次充电看通知;主会话:重启 friday 上的 relay", led).action not in ("await_live", "fix")
