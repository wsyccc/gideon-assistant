# -*- coding: utf-8 -*-
"""Coordinator replay: list backlog / dispatch by index / pause / "why" -> plan only / items created and queued only on confirmation / progress posted to the thread. Fake executor = real connectors + file store. Chat inputs and bot replies are Chinese by design."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import coordbot as CB  # noqa: E402
from feishu_bot import sysbot as SB  # noqa: E402
from feishu_bot.test_bot import FakeFs  # noqa: E402
from gideon.connectors import coord as K  # noqa: E402
from gideon.coord import analyze as AN  # noqa: E402
from gideon.core.executor import BeforeEffectError, Outcome  # noqa: E402
from gideon.config import registry  # noqa: E402
from gideon.dev import backlog as B  # noqa: E402
from gideon.dev import dispatch as D  # noqa: E402


class CoordEx:
    """Runs the real registry handler / verify without the SQLite receipt store; records calls."""

    def __init__(self, bl):
        self.bl, self.calls, self.reg = bl, [], registry()

    def execute(self, cap_id, params, *, principal_kind, principal_id, request_id=None):
        cap = self.reg.capability(cap_id)
        self.calls.append((cap_id, params, request_id))
        mod = lambda ref: getattr(K, ref.split(":")[1])  # noqa: E731
        ctx = SimpleNamespace(backlog=self.bl, actor="alex")
        try:
            res = mod(cap.handler)(params, ctx)
        except BeforeEffectError as e:
            return Outcome("failed", cap_id, str(e))
        if cap.verify and not mod(cap.verify)(params, res, ctx)[0]:
            return Outcome("unknown", cap_id, "readback mismatch")
        return Outcome("succeeded", cap_id, "ok", receipt=SimpleNamespace(result=res))


@pytest.fixture
def env(tmp_path):
    bl = B.Backlog(tmp_path / "repo")
    for t, p in (("甲 A", "P0"), ("乙 B", "P1"), ("丙 C", "P1")):
        bl.add(t, kind="feature", priority=p, acceptance=["实测:x"])
    return SimpleNamespace(bl=bl, ex=CoordEx(bl), shared=tmp_path / "shared", n=0)


def say(env, text, analyze=None, root="om_root"):
    env.n += 1
    return CB.handle(env.shared, root, f"om_{env.n}", "alex", text, ex=env.ex, kind="feishu_system", sender="on_x",
                     bl_factory=lambda: env.bl, ctx_fn=lambda: "话题全文", dispatch_text=lambda: "派活:空", analyze=analyze)


PLAN = AN.Plan("Klasso 重推是因为去重键没带版本", "每次抓取都换了 id", "不用你做", "services/klasso 日志",
               [AN.Proposal("Klasso 去重键加版本", ["实测:连抓两次只推一次"], "P1", "bug", "front"),
                AN.Proposal("补回归测试", ["实测:红绿各一次"], "P2", "chore", "end")])


def test_list_replay_groups_and_numbers(env):
    # Remove the list entry point -> red
    r = say(env, "看看我们的排期吧")
    assert "【P0】" in r and "【P1】" in r and "1. bl-" in r and "3. bl-" in r


def test_numbered_dispatch_enqueues_and_reads_back(env):
    # Remove index -> backlog id mapping / queue readback -> red
    say(env, "看看排期")
    r = say(env, "1、2、3 去派吧")
    ids = [x.id for x in B.sort_active(env.bl.items())]
    assert D.order_ids() == ids and "已入队并读回确认" in r
    assert all(env.bl.get(i).auto for i in ids)


def test_numbered_dispatch_without_list_asks_to_list(env):
    assert "先说「看看排期」" in say(env, "1、2 去派吧")


def test_model_numbered_dispatch_requires_reply_to_current_numbering(env):
    # Indices from an old list must not map onto a freshly updated list.
    root = "om_root"
    first = B.sort_active(env.bl.items())[0].id
    CB._remember(env.shared, root, listed=[first], listed_mid="om_list_source")
    CB.reply_delivered(env.shared, root, "om_list_source", ["om_latest"])

    def add(source, target):
        return CB.handle(env.shared, root, source, "alex", "1 去派吧", ex=env.ex, kind="feishu_system",
                         sender="on_x", bl_factory=lambda: env.bl, action="add", strict_writes=True,
                         parent=target)

    assert "最新排期列表" in add("om_try_old", "om_old") and not D.order_ids()
    assert "读回确认" in add("om_try_current", "om_latest") and D.order_ids() == [first]


def test_relisting_drops_reply_ids_of_previous_numbering(env):
    # Re-listing (even via the old path that does not record delivery ids) without clearing listed_reply_mids -> a "1" replying to the previous list maps onto new indices -> red
    root = "om_root"
    items = B.sort_active(env.bl.items())
    CB._remember(env.shared, root, listed=[items[-1].id], listed_mid="om_list_source")
    CB.reply_delivered(env.shared, root, "om_list_source", ["om_latest"])
    say(env, "看看排期", root=root)                       # New numbering; delivery ids of the new list not recorded
    assert CB._read(env.shared)[root]["listed_reply_mids"] == []
    out = CB.handle(env.shared, root, "om_try", "alex", "1 去派吧", ex=env.ex, kind="feishu_system", sender="on_x",
                    bl_factory=lambda: env.bl, action="add", strict_writes=True, parent="om_latest")
    assert "最新排期列表" in out and not D.order_ids()


def test_new_plan_version_drops_all_old_delivery_ids(env):
    # Re-planning that clears only plan_reply_mid and keeps plan_reply_mids / delivery time -> old delivery proof confirms the new plan -> red
    root = "om_root"
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN, root=root)
    plan_mid = CB._read(env.shared)[root]["plan_mid"]
    CB.reply_delivered(env.shared, root, plan_mid, ["om_old_a", "om_old_b"], at=5.0)
    say(env, "第二单不要了", analyze=lambda *a, **k: AN.Plan("改后", proposals=PLAN.proposals[:1]), root=root)
    st = CB._read(env.shared)[root]
    assert (st["plan_reply_mid"], st["plan_reply_mids"], st["plan_shown_ts"]) == (None, [], None)
    say(env, "算了", root=root)                                  # Cancel clears them too
    st = CB._read(env.shared)[root]
    assert st["plan"] is None and st["plan_reply_mids"] == []


def test_pause_and_resume_read_back(env):
    # Remove the pause entry point -> red
    assert "已暂停" in say(env, "先暂停自动派") and D.drained()
    assert "已恢复" in say(env, "恢复自动派") and not D.drained()


def test_only_alex(env):
    assert CB.handle(env.shared, "r", "m", "sam", "先暂停自动派", ex=env.ex, kind="k", sender="s", bl_factory=lambda: env.bl) is None
    assert not D.drained()


def test_why_returns_plan_only_and_creates_nothing(env):
    # Creating items on "why" -> red
    before = len(env.bl.items())
    r = say(env, "为啥 Klasso 那单又重推了", analyze=lambda *a, **k: PLAN)
    assert "结论:Klasso 重推" in r and "这么修对不对" in r and "还没建单" in r
    assert len(env.bl.items()) == before and D.order_ids() == []


def test_why_analysis_failure_is_honest_and_not_stored(env):
    r = say(env, "为啥排期 X", analyze=lambda *a, **k: None)
    assert "不编" in r and (CB._read(env.shared).get("om_root") or {}).get("plan") is None


def test_confirm_creates_items_with_evidence_and_enqueues_in_place(env):
    # Confirmation that does not create items / lacks owner words + evidence / ignores position -> red
    say(env, "先暂停自动派")
    say(env, "看看排期")
    say(env, "1 派")
    first = D.order_ids()[0]
    say(env, "为啥 Klasso 那单又重推了", analyze=lambda *a, **k: PLAN)
    r = say(env, "就这样派吧")
    new = [i for i in env.bl.items() if "协调方案 om_root#" in (i.notes or "")]
    assert len(new) == 2 and all(i.auto and "Klasso 那单又重推" in i.notes and "services/klasso 日志" in i.notes for i in new)
    order = D.order_ids()
    t1 = next(i.id for i in new if i.priority == "P1")
    t2 = next(i.id for i in new if i.priority == "P2")
    assert order[0] == t1 and order[-1] == t2 and first in order and "读回" in r
    fixes = SB.load(env.shared)
    assert f"om_root#{t1}" in fixes and fixes[f"om_root#{t1}"]["coord"] is True
    r2 = say(env, "就这样派吧")        # Plan already consumed, not recreated
    assert r2 is None and len([i for i in env.bl.items() if "协调方案" in (i.notes or "")]) == 2


def test_revision_reanalyzes_instead_of_creating(env):
    seen = {}

    def second(q, ctx, bl, d, prior=None, revision=""):
        seen["prior"], seen["rev"] = prior, revision
        return AN.Plan("改后方案", proposals=[AN.Proposal("只做一件", ["实测:x"], "P1", "bug", "end")])
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    r = say(env, "第二单不要了,只做第一个", analyze=second)
    assert seen["rev"] == "第二单不要了,只做第一个" and seen["prior"].proposals[0].title == PLAN.proposals[0].title
    assert "改后方案" in r and not [i for i in env.bl.items() if "协调方案" in (i.notes or "")]


def test_cancel_clears_plan(env):
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    assert "作废" in say(env, "算了")
    assert say(env, "就这样派吧") is None and not [i for i in env.bl.items() if "协调方案" in (i.notes or "")]


def test_risky_proposal_created_but_not_enqueued(env):
    plan = AN.Plan("要开公网入口", proposals=[AN.Proposal("NPM 新开公网 proxy host", ["实测:x"], "P1", "feature", "end")])
    say(env, "为啥排期 X", analyze=lambda *a, **k: plan)
    r = say(env, "派吧")
    [it] = [i for i in env.bl.items() if "协调方案" in (i.notes or "")]
    assert "授权" in r and D.order_ids() == [] and it.auto is False      # Authorization-gated items must not be auto; otherwise the dispatcher would pick them up anyway


def test_failed_step_keeps_plan_and_retry_does_not_duplicate(env):
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    real = env.ex.execute
    env.ex.execute = lambda cap, *a, **k: Outcome("failed", cap, "boom") if cap == "queue.add" else real(cap, *a, **k)
    assert "还留着" in say(env, "就这样派吧")
    env.ex.execute = real
    say(env, "就这样派吧")
    assert len([i for i in env.bl.items() if "协调方案" in (i.notes or "")]) == 2 and (CB._read(env.shared)["om_root"].get("plan") is None)


def test_new_plan_in_same_thread_creates_new_items(env):
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    say(env, "就这样派吧")
    other = AN.Plan("另一个问题", proposals=[AN.Proposal("完全不同的修法", ["实测:x"], "P1", "bug", "end")])
    say(env, "为啥排期 Y", analyze=lambda *a, **k: other)
    say(env, "就这样派吧")
    assert len([i for i in env.bl.items() if "协调方案" in (i.notes or "")]) == 3


def test_progress_reports_done_with_title_and_batch_finish(env):
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    say(env, "就这样派吧")
    new = [i for i in env.bl.items() if "协调方案" in (i.notes or "")]
    fs = FakeFs()
    for i in new:
        env.bl.transition(i.id, "start", "")
        env.bl.transition(i.id, "done", "测试 t;实测:server 上跑过 ok;知识: 无新知识 — 无")
    out = SB.progress(env.shared, fs, env.bl)
    texts = [t for _, t, *_ in fs.replies]
    assert any("「Klasso 去重键加版本」" in t and new[0].id[:3] == "bl-" for t in texts)
    assert texts.count("这批跑完了。") == 1 and all(o.endswith(("notified:done", "batch-notified")) for o in out)


def test_batch_finish_send_failure_is_resent_next_round_exactly_once(env):
    # Send-then-record / no pending marker -> red: after a failed first send all items are done and the batch-done message is never retried;
    # not clearing the marker after a successful send -> red: sent again in round three
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    say(env, "就这样派吧")
    for i in [i for i in env.bl.items() if "协调方案" in (i.notes or "")]:
        env.bl.transition(i.id, "start", "")
        env.bl.transition(i.id, "done", "测试 t;实测:server 上跑过 ok;知识: 无新知识 — 无")

    class Flaky(FakeFs):
        fail = True

        def reply_text(self, mid, text, *, key, in_thread=True):
            if text == "这批跑完了。" and self.fail:
                self.fail = False
                raise RuntimeError("network error")
            return super().reply_text(mid, text, key=key, in_thread=in_thread)
    fs = Flaky()
    out1 = SB.progress(env.shared, fs, env.bl)

    def batch():
        return [t for _, t, *_ in fs.replies].count("这批跑完了。")
    assert batch() == 0 and any("batch-unsent" in o for o in out1)
    out2 = SB.progress(env.shared, fs, env.bl)
    assert batch() == 1 and any("batch-notified" in o for o in out2)
    SB.progress(env.shared, fs, env.bl)
    assert batch() == 1 and not any(v.get("batch_pending") for v in SB.load(env.shared).values())


def test_status_reply(env):
    r = say(env, "派活状态怎么样")
    assert "派活器" in r and "队列" in r


def test_retry_reuses_request_ids_so_unknown_is_never_rerun(env):
    # Request id derived from mid -> red: a re-confirmation would re-run an unknown write under a new id
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    say(env, "就这样派吧")
    first = {(c, r) for c, _, r in env.ex.calls if c in ("backlog.add", "queue.add", "queue.insert_after")}
    CB._remember(env.shared, "om_root", plan=CB._plan_dump(PLAN))      # Simulate an incomplete cleanup: plan still present
    say(env, "就这样派吧")
    second = {(c, r) for c, _, r in env.ex.calls if c in ("backlog.add", "queue.add", "queue.insert_after")}
    assert second == first


def test_generic_why_in_registered_notification_topic_goes_to_old_diagnosis_flow(env):
    # A generic "what happened" in a notification thread intercepted by the coordinator -> red (goes to the investigation chain with notification evidence)
    def ask(text):
        return CB.handle(env.shared, "om_root", "om_x", "alex", text, ex=env.ex, kind="feishu_system", sender="on_x",
                         bl_factory=lambda: env.bl, analyze=lambda *a, **k: PLAN)
    assert ask("这是怎么回事") is None
    assert "结论:" in ask("为啥排期里 bl-12345678 又重推了")


@pytest.mark.parametrize("q", ["你看看我那个248是我的台式windows电脑 你让codex或者claude看看到底怎么回事 去分析分析是什么软件干的",
                               "为啥 NAS 又报警了", "打卡怎么又失败了", "这个设备为什么一直连外网"])
def test_non_backlog_why_in_dm_goes_to_investigation_not_coordinator(env, q):
    # Regression: a DM (not a notification thread) asked what was wrong with a desktop PC; coordinator analysis (backlog + queue only) intercepted it and answered "cannot tell".
    # A "why" that names no backlog / dispatch / queue / item id must return None for the investigation chain; restoring "non-notification threads always go to the coordinator" -> red
    called = []
    assert say(env, q, analyze=lambda *a, **k: called.append(1) or PLAN) is None and not called


@pytest.mark.parametrize("q", ["为啥 bl-12345678 卡住了", "为啥派活停了", "队列怎么又空了", "为什么排期没动", "为啥这单没派"])
def test_backlog_why_still_goes_to_coordinator(env, q):
    # "Why" naming backlog / dispatch / queue / item ids still gets a coordinator plan; COORD_TOPIC_RE too narrow -> red
    assert "结论:" in say(env, q, analyze=lambda *a, **k: PLAN)


def test_unrelated_question_with_pending_plan_is_not_a_revision(env):
    # With a plan pending, an unrelated question must not be treated as a change request (it would turn the plan into a network issue) -> red
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    called = []
    assert say(env, "248 是哪台电脑?", analyze=lambda *a, **k: called.append(1) or PLAN) is None and not called
    assert (CB._read(env.shared).get("om_root") or {}).get("plan")      # Plan kept; confirmation can still create items


@pytest.mark.parametrize("q", ["现在恢复自动派了吗?", "是不是已经暂停自动派了", "有没有暂停自动派"])
def test_status_questions_do_not_execute_pause_or_resume(env, q):
    # PAUSE/RESUME not guarding against questions -> red: a status question executed as a command
    D.set_drain(True, "t")
    assert say(env, q) is None and D.drained()


def test_failed_revision_invalidates_old_plan(env):
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    assert "不编" in say(env, "去掉第二单", analyze=lambda *a, **k: None)
    assert say(env, "就这样派吧") is None and not [i for i in env.bl.items() if "协调方案" in (i.notes or "")]


def test_risky_evidence_in_notes_blocks_auto(env):
    plan = AN.Plan("要开公网入口", "", "不用你做", "NPM 新开 proxy host", [AN.Proposal("改一个配置", ["实测:x"], "P1", "bug", "end")])
    say(env, "为啥排期 X", analyze=lambda *a, **k: plan)
    say(env, "派吧")
    [it] = [i for i in env.bl.items() if "协调方案" in (i.notes or "")]
    assert it.auto is False and D.order_ids() == []


def test_redelivered_confirm_returns_same_reply_and_never_falls_through(env):
    # Remove per-message reply cache -> red: redelivered confirmation returns None the second time and the "fix" flow creates another auto item
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    env.n += 1
    first = CB.handle(env.shared, "om_root", "om_dup", "alex", "派吧", ex=env.ex, kind="feishu_system", sender="on_x", bl_factory=lambda: env.bl)
    again = CB.handle(env.shared, "om_root", "om_dup", "alex", "派吧", ex=env.ex, kind="feishu_system", sender="on_x", bl_factory=lambda: env.bl)
    assert first and again == first and len([i for i in env.bl.items() if "协调方案" in (i.notes or "")]) == 2


def test_failed_insert_leaves_item_manual_not_auto(env):
    # auto=True on creation -> red: after a failed insert the dispatcher would still pick it up, bypassing the order the owner confirmed
    plan = AN.Plan("c", proposals=[AN.Proposal("插队的", ["实测:x"], "P1", "bug", "after:bl-deadbeef")])
    say(env, "为啥排期 X", analyze=lambda *a, **k: plan)
    say(env, "派吧")
    [it] = [i for i in env.bl.items() if "协调方案" in (i.notes or "")]
    assert it.auto is False and D.order_ids() == []


def test_why_failure_with_pending_plan_clears_it(env):
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    assert "不编" in say(env, "为啥第二单也要做", analyze=lambda *a, **k: None)
    assert say(env, "就这样派吧") is None


def test_second_confirm_word_after_confirmed_does_not_fall_through_to_fix_flow(env):
    # Returning None -> red: the "fix" flow creates another auto item
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    say(env, "派吧")
    r = say(env, "派吧")
    assert r and "不会重复建" in r


@pytest.mark.parametrize("t", ["不要暂停自动派", "别把 bl-12345678 插到最前", "先别恢复自动派", "先不要把 bl-12345678 插到最前"])
def test_negated_commands_do_not_execute(env, t):
    D.set_drain(False, "")
    assert say(env, t) is None and not D.drained() and D.order_ids() == []


@pytest.mark.parametrize("w", ["修", "执行", "做"])
def test_fix_or_do_word_with_pending_plan_confirms_it_not_fall_through(env, w):
    # Remove the is_do/is_fix confirmation branch -> red: returns None and the "fix" flow creates a generic auto item
    say(env, "为啥排期 X", analyze=lambda *a, **k: PLAN)
    r = say(env, w)
    assert r is not None and [i for i in env.bl.items() if "协调方案" in (i.notes or "")]


def test_long_negated_resume_does_not_execute(env):
    # Distance-limited negation in NEG_RE -> red: long negative sentences slip through and queue.resume really runs
    D.set_drain(True, "")
    assert say(env, "不要在 bl-12345678 的部署检查、全量测试和实机验证全部通过之前恢复自动派") is None and D.drained()


def test_word_internal_bie_is_not_negation(env):
    D.set_drain(True, "")
    assert "已恢复" in say(env, "特别希望恢复自动派") and not D.drained()


def test_negation_does_not_cross_clause(env):
    D.set_drain(True, "")
    assert "已恢复" in say(env, "现在不用等了，恢复自动派") and not D.drained()


class ReplayEx(CoordEx):
    """Same idempotency semantics as the real executor: a repeated request_id replays the previous receipt (failed / unknown too) and never re-runs the handler.
    unknown_once: these capabilities record unknown on their first real run (simulates a readback mismatch)."""

    def __init__(self, bl, unknown_once=()):
        super().__init__(bl)
        self.receipts, self.ran, self.unknown_once = {}, [], set(unknown_once)

    def execute(self, cap_id, params, *, principal_kind, principal_id, request_id=None):
        if request_id in self.receipts:
            return self.receipts[request_id]
        self.ran.append((cap_id, dict(params), request_id))
        out = super().execute(cap_id, params, principal_kind=principal_kind, principal_id=principal_id, request_id=request_id)
        if cap_id in self.unknown_once and out.status == "succeeded":
            self.unknown_once.discard(cap_id)
            out = Outcome("unknown", cap_id, "readback mismatch")
        if request_id:
            self.receipts[request_id] = out
        return out


def test_failed_insert_retries_with_new_rid_while_unknown_step_is_replayed_not_rerun(env):
    # Acceptance replay. Red: (1) one thread-wide attempt (no new id while anything is unknown) -> the insert step replays the failed receipt forever,
    # still failing after the reference item is queued; (2) all steps re-id together -> the unknown queue.add re-runs under a new id
    ref = next(i for i in env.bl.items() if i.title == "乙 B")
    plan = AN.Plan("c", proposals=[AN.Proposal("插在乙后", ["实测:x"], "P1", "bug", f"after:{ref.id}"),
                                   AN.Proposal("排末尾", ["实测:x"], "P2", "chore", "end")])
    env.ex = ReplayEx(env.bl, unknown_once={"queue.add"})
    say(env, "为啥排期 X", analyze=lambda *a, **k: plan)
    r1 = say(env, "就这样派吧")
    assert "不在队列里" in r1 and "不明" in r1 and "还留着" in r1          # Insert failed before side effect (failed), append outcome unknown
    ins, tail = sorted((i for i in env.bl.items() if "协调方案" in (i.notes or "")), key=lambda i: "插在乙后" != i.title)
    assert D.order_ids() == [tail.id]                                       # The unknown step actually did write
    D.set_order([ref.id, tail.id])                                          # Owner queues the reference item (simulates another queue.add)
    r2 = say(env, "就这样派吧")
    assert D.order_ids() == [ref.id, ins.id, tail.id], r2                  # Insert retried under a new id succeeded
    ran = [(c, p.get("ids")) for c, p, _ in env.ex.ran]
    assert ran.count(("queue.insert_after", ins.id)) == 2                   # The failed step really re-ran once
    assert ran.count(("queue.add", tail.id)) == 1                           # The unknown step only replayed, never re-ran
    assert len([i for i in env.bl.items() if "协调方案" in (i.notes or "")]) == 2


def test_failed_step_replayed_receipt_does_not_block_third_retry(env):
    # Red: re-id only once (tries not accumulated) -> the third try gets the replayed failed receipt again
    ref = next(i for i in env.bl.items() if i.title == "乙 B")
    plan = AN.Plan("c", proposals=[AN.Proposal("插在乙后", ["实测:x"], "P1", "bug", f"after:{ref.id}")])
    env.ex = ReplayEx(env.bl)
    say(env, "为啥排期 X", analyze=lambda *a, **k: plan)
    say(env, "派吧")
    say(env, "就这样派吧")
    D.set_order([ref.id])
    say(env, "就这样派吧")
    [ins] = [i for i in env.bl.items() if "协调方案" in (i.notes or "")]
    assert D.order_ids() == [ref.id, ins.id]
    assert len({r for c, _, r in env.ex.ran if c == "queue.insert_after"}) == 3


def test_retry_counter_is_scoped_by_plan_identity(env):
    # Red: tries keyed only by step name (add1), not plan identity -> plan B's add1 failure re-ids plan A's add1 too,
    # re-running A's running / unknown creation (possible duplicate items)
    a = AN.Plan("a", proposals=[AN.Proposal("方案A单", ["实测:x"], "P1", "bug", "end")])
    b = AN.Plan("b", proposals=[AN.Proposal("方案B单", ["实测:x"], "P1", "bug", "end")])
    env.ex = ReplayEx(env.bl)
    real = CoordEx.execute
    say(env, "为啥排期 X", analyze=lambda *a_, **k: a)
    env.ex.receipts.clear()
    CoordEx.execute = lambda self, cap, *x, **k: Outcome("unknown", cap, "?") if cap == "backlog.add" else real(self, cap, *x, **k)
    try:
        say(env, "就这样派吧")                                            # A's add1 outcome unknown
        say(env, "为啥排期 Y", analyze=lambda *a_, **k: b)
        CoordEx.execute = lambda self, cap, *x, **k: Outcome("failed", cap, "boom") if cap == "backlog.add" else real(self, cap, *x, **k)
        say(env, "就这样派吧")                                            # B's add1 failed before side effect
    finally:
        CoordEx.execute = real
    say(env, "为啥排期 X", analyze=lambda *a_, **k: a)                       # Switch back to plan A
    say(env, "就这样派吧")
    a_rids = [r for c, p, r in env.ex.ran if c == "backlog.add" and p["title"] == "方案A单"]
    assert len(a_rids) == 1                                                # A only replayed, never re-ran under a new id


def test_rejected_step_keeps_request_id(env):
    # Red: rejected treated as retryable -> a "same id, different params" rejection re-runs a write with unknown outcome
    env.ex = ReplayEx(env.bl)
    real = CoordEx.execute
    say(env, "为啥排期 X", analyze=lambda *a_, **k: PLAN)
    CoordEx.execute = lambda self, cap, *x, **k: Outcome("rejected", cap, "已用于另一个请求") if cap == "backlog.add" else real(self, cap, *x, **k)
    try:
        say(env, "就这样派吧")
    finally:
        CoordEx.execute = real
    env.ex.receipts.clear()
    say(env, "就这样派吧")
    rids = [r for c, _, r in env.ex.ran if c == "backlog.add"]
    assert len(rids) == 4 and len(set(rids)) == 2                         # Two proposals, two attempts each, both keep the same id


def _pending(env, extra=None):
    d = {"om_a#bl-a": {"backlog_id": "bl-a", "src_mid": "om_a", "status": "done", "coord": True, "batch_pending": True}}
    d.update(extra or {})
    with SB.txn(env.shared) as f:
        f.update(d)


def test_pending_batch_flushed_before_other_items_can_raise(env):
    # Flushing only after the loop -> red: another thread's per-item reply keeps raising and this pending message never goes out
    class Bl:
        def get(self, i):
            return SimpleNamespace(id=i, status="done", evidence="e", log=[], notes="")
    _pending(env, {"om_b#bl-b": {"backlog_id": "bl-b", "src_mid": "om_b", "status": "scheduled", "coord": True}})

    class Fs(FakeFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            if mid == "om_b":
                raise RuntimeError("network error")
            return super().reply_text(mid, text, key=key, in_thread=in_thread)
    fs = Fs()
    with pytest.raises(RuntimeError):
        SB.progress(env.shared, fs, Bl())
    assert [t for m, t, *_ in fs.replies if m == "om_a"] == ["这批跑完了。"]


def test_pending_batch_superseded_by_new_scheduled_item_in_same_topic(env):
    # Flushing without checking for newly dispatched items in the same thread -> red: batch-done announced while new items are still running
    _pending(env, {"om_a#bl-new": {"backlog_id": "bl-new", "src_mid": "om_a", "status": "scheduled", "coord": True}})
    fs = FakeFs()
    assert SB.flush_batches(env.shared, fs) == ["om_a:batch-superseded"]
    assert fs.replies == [] and not SB.load(env.shared)["om_a#bl-a"].get("batch_pending")


def test_two_pending_records_in_one_topic_send_batch_once(env):
    # Sending per record in the same thread -> red: two concurrent rounds mark pending on different records and the batch-done message arrives twice
    _pending(env, {"om_a#bl-b": {"backlog_id": "bl-b", "src_mid": "om_a", "status": "done", "coord": True, "batch_pending": True}})
    fs = FakeFs()
    assert SB.flush_batches(env.shared, fs) == ["om_a:batch-notified"]
    assert [t for _, t, *_ in fs.replies] == ["这批跑完了。"] and not any(v.get("batch_pending") for v in SB.load(env.shared).values())


def test_stale_snapshot_does_not_mark_batch_pending_again(env):
    # Not checking "this round really moved the status from scheduled to terminal" -> red: an item finished by another round is re-processed from a stale snapshot and marked pending again
    class Bl:
        def get(self, i):
            return SimpleNamespace(id=i, status="done", evidence="e", log=[], notes="")
    with SB.txn(env.shared) as f:
        f["om_a#bl-a"] = {"backlog_id": "bl-a", "src_mid": "om_a", "status": "scheduled", "coord": True}
    real_load = SB.load
    stale = real_load(env.shared)
    with SB.txn(env.shared) as f:
        f["om_a#bl-a"]["status"] = "done"           # Another concurrent round already moved it to terminal and sent
    SB.load = lambda shared: stale
    try:
        SB.progress(env.shared, FakeFs(), Bl(), real=True)
    finally:
        SB.load = real_load
    assert not SB.load(env.shared)["om_a#bl-a"].get("batch_pending")


def test_batch_retry_key_fixed_when_earlier_sorting_record_joins(env):
    # Key taken from sorted(mine)[0]'s item id (instead of the batch_key fixed at recording time) -> red: after the first send's response is lost, the same thread gains
    # a pending record that sorts earlier, the retry changes key, Feishu dedup fails -> duplicate send
    class Bl:
        def get(self, i):
            return SimpleNamespace(id=i, status="done", evidence="e", log=[], notes="")
    with SB.txn(env.shared) as f:
        f["om_a#bl-b"] = {"backlog_id": "bl-b", "src_mid": "om_a", "status": "scheduled", "coord": True}
    keys = []

    class Lost(FakeFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            if text == "这批跑完了。":
                keys.append(key)
                if len(keys) == 1:
                    raise RuntimeError("response lost")
            return super().reply_text(mid, text, key=key, in_thread=in_thread)
    fs = Lost()
    SB.progress(env.shared, fs, Bl())
    assert SB.load(env.shared)["om_a#bl-b"]["batch_key"] == "batch-om_a-bl-b"
    with SB.txn(env.shared) as f:      # A pending record without key from another concurrent round / older version that sorts earlier
        f["om_a#bl-a"] = {"backlog_id": "bl-a", "src_mid": "om_a", "status": "done", "coord": True, "batch_pending": True}
    SB.progress(env.shared, fs, Bl())
    assert keys == ["batch-om_a-bl-b", "batch-om_a-bl-b"]
    assert not any(v.get("batch_pending") or v.get("batch_key") for v in SB.load(env.shared).values())


def test_second_pending_record_in_topic_reuses_existing_batch_key(env):
    # Not reusing the thread's existing batch_key when recording pending -> red: two pending records of the same batch carry different keys
    class Bl:
        def get(self, i):
            return SimpleNamespace(id=i, status="done", evidence="e", log=[], notes="")
    _pending(env)
    with SB.txn(env.shared) as f:
        f["om_a#bl-a"]["batch_key"] = "batch-om_a-bl-z"
        f["om_a#bl-0"] = {"backlog_id": "bl-0", "src_mid": "om_a", "status": "scheduled", "coord": True}
    real_flush = SB.flush_batches
    SB.flush_batches = lambda shared, fs: []      # Only the recording part is tested; flushing is out of scope
    try:
        SB.progress(env.shared, FakeFs(), Bl())
    finally:
        SB.flush_batches = real_flush
    assert SB.load(env.shared)["om_a#bl-0"]["batch_key"] == "batch-om_a-bl-z"


def test_legacy_pending_without_key_keeps_its_key_after_new_record_joins(env):
    # Legacy pending records have no batch_key; not persisting the key into the record before sending -> red:
    # old notice delivered but response lost, an earlier-sorting key-less record appears before retry, retry changes key and sends twice
    with SB.txn(env.shared) as f:
        f["om_a#bl-m"] = {"backlog_id": "bl-m", "src_mid": "om_a", "status": "done", "coord": True, "batch_pending": True}
    keys = []

    class Lost(FakeFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            if text == "这批跑完了。":
                keys.append(key)
                if len(keys) == 1:
                    raise RuntimeError("response lost")
            return super().reply_text(mid, text, key=key, in_thread=in_thread)
    fs = Lost()
    SB.flush_batches(env.shared, fs)
    with SB.txn(env.shared) as f:      # A not-yet-upgraded process writes an earlier-sorting pending record without key
        f["om_a#bl-a"] = {"backlog_id": "bl-a", "src_mid": "om_a", "status": "done", "coord": True, "batch_pending": True}
    SB.flush_batches(env.shared, fs)
    assert keys == ["batch-om_a-bl-m", "batch-om_a-bl-m"]


def test_legacy_pending_new_record_adopts_old_algorithm_key(env):
    # Not reusing the old algorithm for a key-less legacy pending record in the same thread -> red: the new record gets its own key, different from the old first-send key
    class Bl:
        def get(self, i):
            return SimpleNamespace(id=i, status="done", evidence="e", log=[], notes="")
    with SB.txn(env.shared) as f:
        f["om_a#bl-m"] = {"backlog_id": "bl-m", "src_mid": "om_a", "status": "done", "coord": True, "batch_pending": True}
        f["om_a#bl-a"] = {"backlog_id": "bl-a", "src_mid": "om_a", "status": "scheduled", "coord": True}
    real_flush = SB.flush_batches
    SB.flush_batches = lambda shared, fs: []
    try:
        SB.progress(env.shared, FakeFs(), Bl())
    finally:
        SB.flush_batches = real_flush
    assert SB.load(env.shared)["om_a#bl-a"]["batch_key"] == "batch-om_a-bl-m"


def test_batch_key_persisted_before_send_survives_crash(env):
    # Key persisted only in the same txn as the send -> red: Feishu received it, process crashed before persisting, an earlier-sorting key-less record appears, retry changes key and sends twice
    with SB.txn(env.shared) as f:
        f["om_a#bl-m"] = {"backlog_id": "bl-m", "src_mid": "om_a", "status": "done", "coord": True, "batch_pending": True}
    keys = []

    class Crash(FakeFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            keys.append(key)
            if len(keys) == 1:
                raise SystemExit("process exited before persisting")      # Not an Exception: the flush fallback does not catch it, txn does not commit
            return super().reply_text(mid, text, key=key, in_thread=in_thread)
    fs = Crash()
    with pytest.raises(SystemExit):
        SB.flush_batches(env.shared, fs)
    with SB.txn(env.shared) as f:
        f["om_a#bl-a"] = {"backlog_id": "bl-a", "src_mid": "om_a", "status": "done", "coord": True, "batch_pending": True}
    SB.flush_batches(env.shared, fs)
    assert keys == ["batch-om_a-bl-m", "batch-om_a-bl-m"]


def test_legacy_topic_attempt_is_not_used_as_step_start(env):
    # Red: old thread-wide `attempt` as each step's start -> after another plan bumped attempt to 1, this plan's unknown creation at attempt 0 re-runs under a new id
    a = AN.Plan("a", proposals=[AN.Proposal("方案A单", ["实测:x"], "P1", "bug", "end")])
    env.ex = ReplayEx(env.bl)
    real = CoordEx.execute
    say(env, "为啥排期 X", analyze=lambda *a_, **k: a)
    CoordEx.execute = lambda self, cap, *x, **k: Outcome("unknown", cap, "?") if cap == "backlog.add" else real(self, cap, *x, **k)
    try:
        say(env, "就这样派吧")                                            # A's add1 (id #0) outcome unknown
    finally:
        CoordEx.execute = real
    CB._remember(env.shared, "om_root", attempt=1)                       # Before upgrade another plan's failure bumped the thread-level attempt to 1
    say(env, "就这样派吧")
    a_rids = [r for c, p, r in env.ex.ran if c == "backlog.add" and p["title"] == "方案A单"]
    assert len(a_rids) == 1                                                # Only #0 replayed, never re-ran under a new id


def test_redelivered_confirm_after_lost_reply_does_not_auto_retry_failed_step(env):
    # Red: persisting the counter immediately on failed -> process crashes before caching the reply, the same confirmation is redelivered with a new id,
    # re-running the failed step without a new confirmation from the owner; only a new confirmation message should re-id
    ref = next(i for i in env.bl.items() if i.title == "乙 B")
    plan = AN.Plan("c", proposals=[AN.Proposal("插在乙后", ["实测:x"], "P1", "bug", f"after:{ref.id}")])
    env.ex = ReplayEx(env.bl)
    say(env, "为啥排期 X", analyze=lambda *a, **k: plan)

    def call(mid):
        return CB.handle(env.shared, "om_root", mid, "alex", "就这样派吧", ex=env.ex, kind="feishu_system",
                         sender="on_x", bl_factory=lambda: env.bl)
    assert "不在队列里" in call("om_dup")                                   # Insert failed before side effect
    with SB.txn(env.shared, CB.COORD_FILE) as d:                            # Simulate a crash before writing the reply cache
        d["_replies"].pop("om_dup")
    D.set_order([ref.id])
    call("om_dup")                                                          # Feishu redelivers the same message
    [ins] = [i for i in env.bl.items() if "协调方案" in (i.notes or "")]
    assert [p.get("ids") for c, p, _ in env.ex.ran if c == "queue.insert_after"] == [ins.id]   # Replayed only, never re-ran under a new id
    assert D.order_ids() == [ref.id]
    call("om_new")                                                          # Owner confirms again -> new id, real retry
    assert D.order_ids() == [ref.id, ins.id]


def test_proposal_matching_its_own_queue_anchor_is_not_inserted_after_itself(env):
    # Red if: the item dedupe recognises is exactly the one to "insert after" → the queue rejects and the plan can never finish confirming
    old = env.bl.add("Klasso 去重键加版本", kind="bug", priority="P1", acceptance=["实测:x"])
    D.set_order([old.id])
    plan = AN.Plan("c", proposals=[AN.Proposal("Klasso 去重键加版本", ["实测:连抓两次只推一次"], "P1", "bug", f"after:{old.id}")])
    say(env, "为啥排期 X", analyze=lambda *a, **k: plan)
    r = say(env, "就这样派吧")
    assert "位置不动" in r and D.order_ids() == [old.id] and CB._read(env.shared)["om_root"].get("plan") is None


def test_replay_does_not_treat_an_unlanded_note_as_filed(env, monkeypatch):
    # Red if: seeing the marker in the overlay view counts as created (not in the DB yet) → the plan content is lost outside the DB and the confirm state cleared
    plan = AN.Plan("c", proposals=[AN.Proposal("插队的", ["实测:x"], "P1", "bug", "end")])
    say(env, "为啥排期 X", analyze=lambda *a, **k: plan)
    real = env.ex.execute
    env.ex.execute = lambda cap, *a, **k: Outcome("failed", cap, "boom") if cap == "queue.add" else real(cap, *a, **k)
    say(env, "就这样派吧")
    env.ex.execute = real
    monkeypatch.setattr(env.bl, "read_back", lambda i: None)
    r = say(env, "就这样派吧")
    assert "还没写进排期库" in r and D.order_ids() == [] and CB._read(env.shared)["om_root"].get("plan")
