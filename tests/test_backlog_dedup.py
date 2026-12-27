# -*- coding: utf-8 -*-
"""Dedup and word search of the single backlog filing entry (design doc docs/design/backlog-dedup.md). All fake DB (file mode), no model."""
# Chinese by design: sample titles / notes / markers exercise Chinese parsing and the Chinese chat replies.
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from gideon import config as C
from gideon.connectors import coord as K
from gideon.coord import filing, ops
from gideon.core.executor import BeforeEffectError
from gideon.doctor import run as R
from gideon.dev import backlog as B
from gideon.dev import backlogdedup as DD
from tests import test_doctor as TD
from tests.test_doctor import GOOD, THREAD, FakeFs, deps, mk_case, runner

queued = TD.queued          # test_doctor's fixture (records enqueue calls)
TOPIC = "om_topic0001abc"
SAID = "帮我找那封学校发来的邮件然后读一下内容确定应该发给谁"


@pytest.fixture
def bl(tmp_path):
    b = B.Backlog(tmp_path / "repo")
    for t in ("修:车库门状态偶尔读不到", "新功能:闲置代卖推图", "排查:群晖备份失败告警", "修:日历时区换算错一天"):
        b.add(t, acceptance=["实测:x"])
    return b


def ctx(bl, topic=""):
    return SimpleNamespace(backlog=bl, actor="alex", origin={"root_id": topic, "message_id": "om_msg00000001"} if topic else None)


def active(bl):
    return [i for i in bl.items() if i.status in B.ACTIVE]


def fake(title, *, id="bl-0000000a", notes="", acceptance=(), kind="feature", status="open", log=(), updated=""):
    return SimpleNamespace(id=id, title=title, notes=notes, acceptance=list(acceptance), kind=kind, status=status,
                           log=list(log), created=id, updated=updated, auto=False, priority="P1")


# ------------------------------------------------------------------ acceptance: ticket already filed in the topic + correction review wants to file the same thing

def test_doctor_review_after_topic_ticket_merges_as_note(bl, queued):
    # Red if: the correction review bypasses the single entry and calls add / dedup ignores the topic → two items; or the reply lacks the existing id
    first = K.backlog_add({"title": "搜邮件按关键词找不到:找邮件回答要读正文确定收件人", "acceptance": "实测:找得到并读正文"},
                          ctx(bl, TOPIC))
    before = len(active(bl))
    out = {**GOOD, "title": "找邮件回答要读邮件内容确定收件人,noreply 不能当回复对象", "fix": "找到邮件后读正文再定收件人"}
    fs = FakeFs(THREAD)
    case = mk_case(thread=TOPIC)
    assert R.process(case, deps(fs, bl, runner(out))) == "filed"
    assert len(active(bl)) == before                            # still just that one item
    notes = [e["text"] for e in bl.get(first["id"]).log if e["text"].startswith("note:")]
    assert any(case["id"] in n and "noreply 不能当回复对象" in n for n in notes)   # the second one is merged in as a note
    assert first["id"] in fs.sent[-1][1]                        # the reply cites the existing id


def test_doctor_review_of_a_different_thing_in_same_topic_gets_its_own_ticket(bl, queued):
    # Red if: merged on the same topic alone → a different thing is swallowed as a note
    K.backlog_add({"title": "搜邮件按关键词找不到"}, ctx(bl, TOPIC))
    before = len(active(bl))
    out = {**GOOD, "title": "空调温度设置后没有读回确认", "fix": "设完温度读一次实体状态"}
    assert R.process(mk_case(thread=TOPIC), deps(FakeFs(THREAD), bl, runner(out))) == "filed"
    assert len(active(bl)) == before + 1


# ------------------------------------------------------------------ criteria

def _why(items, title, **kw):
    return DD.find(items, title=title, **kw).why


def test_same_core_title_with_source_prefix_and_review_boilerplate():
    # Red if: [doctor] prefix / review parenthetical not stripped before comparing titles → missed merge
    old = fake("代卖推图遗留(bl-0000000f dev-review 第 3 轮 medium):同一秒的图整批拒发")
    assert _why([old], "[doctor] 代卖推图遗留:同一秒的图整批拒发") == "标题一样"


@pytest.mark.parametrize("a,b", [
    ("升级 openclaw 到 2.4.1 并验证插件都能用", "升级 openclaw 到 2.5.0 并验证插件都能用"),
    ("server 上的备份任务失败要告警到手机", "rusty 上的备份任务失败要告警到手机"),
])
def test_version_or_host_mismatch_is_never_merged(a, b):
    # Red if: the version / machine name veto is removed → items for two machines / two versions become one
    assert DD.find([fake(a)], title=b).item is None


def test_ops_and_code_tickets_are_never_merged():
    # Red if: the ops veto is removed → the config item is merged into the code item
    assert DD.find([fake("给空调加定时关闭", kind="feature")], title="给空调加定时关闭", kind="ops").item is None


@pytest.mark.parametrize("status,hit", [("open", True), ("doing", True), ("blocked", True), ("done", False), ("dropped", False)])
def test_only_active_tickets_are_reused(status, hit):
    # Red if: done is included in the comparison (recurrence must file anew) or doing / blocked are missed
    old = fake("车库门状态偶尔读不到", status=status, notes="缺口 cg-1")
    assert (DD.find([old], title="车库门状态偶尔读不到").item is not None) is hit
    assert (DD.find([old], title="别的标题完全无关", source="缺口 cg-1").item is not None) is hit


def test_source_tag_matches_whole_id_only():
    # Red if: substring match → gap cg-1 taken for cg-12
    assert DD.find([fake("甲事项", notes="缺口 cg-12")], title="乙事项无关", source="缺口 cg-1").item is None


def test_shared_owner_quote_needs_related_content_too():
    # Red if: merged on the quote alone (one sentence split into several things) / a short command counts as evidence
    old = fake("找邮件要读正文确定收件人", notes=f"Alex 原话:「{SAID}」", acceptance=["实测:读正文后定收件人"])
    assert _why([old], "收件人要读邮件正文才能确定", notes=f"原话「{SAID}」") == "同一段原话、内容相近"
    assert DD.find([old], title="空调温度读回确认", notes=f"原话「{SAID}」").item is None
    short = fake("找邮件要读正文确定收件人", notes="原话「确认执行」", acceptance=["实测:读正文后定收件人"])
    assert DD.find([short], title="收件人要读邮件正文才能确定", notes="原话「确认执行」").item is None


def test_review_quotes_are_not_owner_quotes():
    # Red if: example sentences after "审稿原话见 …" count as Alex's words → different review leftovers merge
    assert DD.said(f"审稿原话:「{SAID}」") == [] and DD.said(f"原话:「{SAID}」") != []


def test_same_batch_items_are_not_merged_into_each_other():
    # Red if: of two items the coordinator split in one batch (different things Alex confirmed together) the second merges into the first
    old = fake("给空调加定时关闭", notes="协调方案 om_abcdefgh#0123abcd#1")
    assert DD.find([old], title="给空调加定时关闭", notes="协调方案 om_abcdefgh#0123abcd#2").item is None
    assert DD.find([old], title="给空调加定时关闭", notes="另一次").item is old


# ------------------------------------------------------------------ the single entry

def test_second_add_reuses_and_reads_back(bl):
    # Red if: backlog.add does not dedupe; readback still requires "title equals the new one" → reuse recorded as not applied
    a = K.backlog_add({"title": "空调定时关闭"}, ctx(bl))
    n = len(active(bl))
    b = K.backlog_add({"title": "空调定时关闭", "notes": "新证据:今晚又忘了关"}, ctx(bl))
    assert (a["created"], b["created"], b["id"], len(active(bl))) == (True, False, a["id"], n)
    assert f"已有排期 {a['id']}" in b["message"] and "新证据" in bl.get(a["id"]).log[-1]["text"]
    assert K.verify_add({}, b, ctx(bl))[0]


def test_replaying_the_same_content_appends_once(bl):
    # Red if: a replay (timeout retry) appends the same content twice; or returns no original log entry (readback can't verify it reached the DB)
    filing.file(bl, "空调定时关闭")
    first = filing.file(bl, "空调定时关闭", notes="同一份证据")
    again = filing.file(bl, "空调定时关闭", notes="同一份证据")
    assert again.entry == first.entry and sum("同一份证据" in e["text"] for e in again.log) == 1


def test_reuse_keeps_the_auto_request_unless_risky(bl):
    # Red if: reuse drops "auto-dispatch" → what Alex confirmed is never done; a risky item gets set to auto
    a = filing.file(bl, "空调定时关闭")
    assert filing.file(bl, "空调定时关闭", auto=True).auto and bl.get(a.id).auto
    r = filing.file(bl, "把面板开公网访问")
    assert not filing.file(bl, "把面板开公网访问", auto=True).auto and not bl.get(r.id).auto


def test_distinct_from_forces_a_new_ticket(bl):
    # Red if: no way out when two things are wrongly judged the same
    a = K.backlog_add({"title": "空调定时关闭"}, ctx(bl))
    b = K.backlog_add({"title": "空调定时关闭", "distinct_from": a["id"]}, ctx(bl))
    assert b["created"] and b["id"] != a["id"]


# ------------------------------------------------------------------ word search

def test_search_returns_full_titles_beyond_twelve(bl):
    # Red if: search returns only 12 like backlog.list / truncates titles
    long = "收件人判断要读邮件正文并且不能把无人值守的通知邮箱当成回复对象" * 2
    want = {bl.add(f"{long} 第{i}号").id for i in range(15)}
    r = K.backlog_search({"q": "收件人 邮件"}, ctx(bl))
    assert r["total"] == 15 and set(r["ids"]) == want and f"{long} 第3号" in r["text"]


def test_search_covers_notes_status_and_recent_done(bl):
    # Red if: only titles searched; blocked missed; done mixed in by default / not found with with_done
    it = bl.add("某件事", notes=f"话题 {TOPIC}")
    bl.transition(it.id, "block", "等人")
    assert K.backlog_search({"q": TOPIC}, ctx(bl))["ids"] == [it.id]
    bl.transition(it.id, "drop", "不做了")
    assert K.backlog_search({"q": TOPIC}, ctx(bl))["ids"] == []
    now = datetime.now(timezone.utc)
    done = [fake("做完的事", status="done", updated=(now - timedelta(days=d)).isoformat(), id=f"bl-0000000{d % 10}") for d in (2, 30)]
    since = (now - timedelta(days=ops.SEARCH_DONE_DAYS)).isoformat()
    assert DD.search(done, "做完") == [] and DD.search(done, "做完", done_since=since) == done[:1]


def test_search_owner_only_and_needs_a_query(bl):
    # Red if: other registered users can search the backlog through the gateway; an empty query dumps the whole DB
    with pytest.raises(BeforeEffectError):
        K.backlog_search({"q": "空调"}, SimpleNamespace(backlog=bl, actor="sam"))
    with pytest.raises(BeforeEffectError):
        K.backlog_search({"q": " ,"}, ctx(bl))


def test_search_registered_as_read_capability():
    cap = C.registry().capability("backlog.search")
    assert cap and cap.kind == "read" and cap.handler == "gideon.connectors.coord:backlog_search"


def test_cli_add_reports_the_existing_ticket_and_search_finds_it(tmp_path, monkeypatch, capsys):
    # Red if: CLI filing bypasses dedup / no --distinct way out / no search subcommand
    from gideon.dev import cli as DCLI
    C.registry()                                   # run alone, the registry isn't cached yet; ⛔ read it from the fake repo root swapped in below
    monkeypatch.setattr(C, "REPO_ROOT", tmp_path / "repo")
    b = B.Backlog(tmp_path / "repo")
    old = b.add("空调定时关闭")
    assert DCLI.main(["backlog", "add", "--title", "空调定时关闭"]) == 0
    out = capsys.readouterr().out
    assert "nothing created" in out and f"--distinct {old.id}" in out and len(active(b)) == 1
    assert DCLI.main(["backlog", "add", "--title", "空调定时关闭", "--distinct", old.id]) == 0 and len(active(b)) == 2
    capsys.readouterr()
    assert DCLI.main(["backlog", "search", "空调"]) == 0 and old.id in capsys.readouterr().out


# ------------------------------------------------------------------ review round 1 regressions

def notes_of(bl, item_id):
    it = bl.get(item_id)
    return it.notes + "\n" + "\n".join(e["text"] for e in it.log)


@pytest.mark.parametrize("running", [False, True])
def test_content_needing_authorization_never_joins_a_runnable_ticket(bl, running):
    # Red if: content needing authorization (hence not auto) is merged into an item that will run / is running → the dispatched session does it, bypassing authorization
    a = filing.file(bl, "空调定时关闭", auto=not running)
    if running:
        bl.transition(a.id, "start")
    r = filing.file(bl, "空调定时关闭", notes="顺便开一个公网入口")
    assert r.created and not r.auto and "公网" not in notes_of(bl, a.id)


def test_a_pending_dependency_is_not_dropped_by_reuse(bl):
    # Red if: merged into an item without this prerequisite → the config item runs before the code has landed
    dep = filing.file(bl, "改代码:导出机器温度")
    old = filing.file(bl, "面板加温度传感器", kind="ops", expert="gideon-ha", auto=True)
    new = filing.file(bl, "面板加温度传感器", kind="ops", expert="gideon-ha", depends_on=[dep.id])
    assert new.created and new.id != old.id and new.depends_on == [dep.id]
    assert filing.file(bl, "面板加温度传感器", kind="ops", expert="gideon-ha", depends_on=[dep.id], exclude=[old.id]).id == new.id


def test_pointer_only_merge_never_copies_content(bl):
    # Red if: on a group-topic hit the full quote / fix is written into the open item (also for one created only inside the lock)
    filing.file(bl, "空调定时关闭", auto=True)
    r = filing.file(bl, "空调定时关闭", notes="群里别人的原话全文", merge_note="指回纠错单 c1")
    assert not r.created and r.log[-1]["text"] == "note:指回纠错单 c1" and "别人的原话" not in notes_of(bl, r.id)


@pytest.mark.parametrize("a,b", [("阈值设为 -5°C", "阈值设为 +5°C"), ("阈值设为 5°C", "阈值设为 -5°C")])
def test_signed_numbers_are_different_things(a, b):
    # Red if: normalization drops the sign → two opposite settings count as the same thing
    assert DD.find([fake(a)], title=b).item is None and DD.find([fake(a)], title=a).item is not None


def test_newer_confirmed_version_says_it_wins_and_is_kept_whole(bl):
    # Red if: a newer plan merged into an old item without saying which wins; the rollback / acceptance at the end of a long plan is cut
    K.backlog_add({"title": "照方案处理备份告警", "notes": "旧方案"}, ctx(bl))
    r = K.backlog_add({"title": "照方案处理备份告警", "notes": "新方案" + "步骤。" * 4000 + "回滚条件在末尾"}, ctx(bl))
    text = bl.get(r["id"]).log[-1]["text"]
    assert not r["created"] and "this wins" in text and text.endswith("回滚条件在末尾")


def test_same_source_new_evidence_is_appended_but_replays_are_not(bl):
    # Red if: replay judged by source id → evidence from a second session of the same gate is dropped; fingerprint ignores acceptance → changed acceptance is dropped
    kw = {"source": "闸 g1,", "acceptance": ["实测:甲"]}
    filing.file(bl, "闸缺口:规则写闸连拦", notes="会话甲", **kw)
    assert filing.file(bl, "闸缺口:规则写闸连拦", notes="会话甲", **kw).entry is None       # resumed right after creating
    assert "会话乙" in filing.file(bl, "闸缺口:规则写闸连拦", notes="会话乙", **kw).entry["text"]
    more = filing.file(bl, "闸缺口:规则写闸连拦", notes="会话乙", source="闸 g1,", acceptance=["实测:甲", "实测:乙"])
    assert "实测:乙" in more.entry["text"]


def test_resume_recognises_its_ticket_after_it_was_closed(bl):
    # Red if: a source tag appended to notes is recognized only on open items → the target is closed on resume and another is filed
    it = filing.file(bl, "空调定时关闭")
    bl.transition(it.id, "note", "查重命中:缺口 cg-9")
    bl.transition(it.id, "drop", "不做了")
    assert filing.already(bl.items(), "缺口 cg-9").id == it.id


def test_verify_add_needs_the_requested_auto_to_have_landed(bl):
    # Red if: the note is stored but the auto step is not, yet readback reports success and says the dispatcher will pick it up
    a = K.backlog_add({"title": "空调定时关闭"}, ctx(bl))
    b = K.backlog_add({"title": "空调定时关闭", "notes": "再说一次"}, ctx(bl))
    assert not K.verify_add({}, {**b, "auto": True}, ctx(bl))[0] and a["id"] == b["id"]


def test_merged_doctor_case_still_requires_a_finding(bl):
    # Red if: after a correction item merges into a normal one, the done receipt gate misses the doctor-case marker
    from gideon.dev import unblock as U
    it = filing.file(bl, "空调定时关闭")
    bl.transition(it.id, "note", f"{DD.MERGE_HEAD},没另建。doctor-case:c1")
    bad = U.done_gates(C.REPO_ROOT, bl.get(it.id), "tests/test_x.py;实测:跑过看到关了")[0]
    assert "finding" in bad and DD.merged_notes(fake("x", log=[{"text": "note:doctor-case:c2 只是指回"}])) == ""


def test_only_a_reuse_reports_an_append_uid(bl):
    # Red if: a new item's uid is used as the "added note" uid → a new item only in the outbox is reported as existing
    item = bl.add("x")
    assert filing.reuse_uid(filing.Filed(item, True, uid="u1")) == ""
    assert filing.reuse_uid(filing.Filed(item, False, uid="u1")) == "u1" and filing.reuse_uid(item) == ""


# ------------------------------------------------------------------ review round 2 regressions

def test_content_needing_authorization_cannot_ride_a_manual_ticket_into_the_queue(bl):
    # Red if: content needing authorization merges into a manual item, and a later harmless reuse / enqueue dispatches it too
    a = filing.file(bl, "空调定时关闭")
    r = filing.file(bl, "空调定时关闭", notes="顺便开一个公网入口")
    assert r.created and filing.file(bl, "空调定时关闭", auto=True, exclude=[r.id]).id == a.id
    assert ops.risky(bl.get(r.id))


def test_risk_words_merged_later_block_queueing(bl):
    # Red if: the authorization check sees only title / acceptance / initial notes, not merged content
    a = filing.file(bl, "空调定时关闭")
    bl.transition(a.id, "note", f"{DD.MERGE_HEAD},没另建:要开公网入口")
    assert ops.queue_add(bl, [a.id]).queued == []


def test_requirement_merged_after_start_must_be_answered_before_done(bl):
    # Red if: merged into a running item, the session closes it based on what it saw at start and the new requirement is never done
    from gideon.dev import unblock as U
    a = filing.file(bl, "空调定时关闭")
    bl.transition(a.id, "start")
    filing.file(bl, "空调定时关闭", notes="周末不要关")
    [(fp, text)] = DD.unseen_merges(bl.get(a.id))
    bad = U.done_gates(C.REPO_ROOT, bl.get(a.id), "tests/test_x.py;实测:跑过看到关了")[0]
    assert f"追加:{fp}" in bad and "周末不要关" in bad
    assert DD.unseen_problem(bl.get(a.id), f"追加:{fp}(已加周末例外)") == ""


def test_merged_requirements_stay_in_the_dispatch_prompt(bl):
    # Red if: the dispatch prompt has only the last few records and a merged requirement is pushed out by later status records
    a = filing.file(bl, "空调定时关闭")
    filing.file(bl, "空调定时关闭", notes="周末不要关")
    for i in range(8):
        bl.transition(a.id, "note", f"进展 {i}")
    assert any("周末不要关" in e["text"] for e in DD.prompt_log(bl.get(a.id)))


@pytest.mark.parametrize("a,b", [("告警从 server 转发到 rusty", "告警从 rusty 转发到 server"),
                                 ("openclaw 从 2.4 升到 2.5", "openclaw 从 2.5 升到 2.4")])
def test_opposite_direction_is_a_different_thing(a, b):
    # Red if: only word sets compared → two opposite things become one
    assert DD.find([fake(a)], title=b).item is None


def test_different_owner_experts_are_not_merged(bl):
    # Red if: same-named ops tasks of two experts become one and only the old item's expert gets it
    a = filing.file(bl, "清理过期日志", kind="ops", expert="gideon-ha")
    b = filing.file(bl, "清理过期日志", kind="ops", expert="gideon-nas")
    assert b.created and b.id != a.id and filing.file(bl, "清理过期日志", kind="ops", expert="gideon-nas").id == b.id


def test_done_prerequisite_is_still_recorded(bl):
    # Red if: a done prerequisite lets it merge into an old item without the dependency, losing the dispatcher's block on "done but unverified"
    dep = filing.file(bl, "改代码:导出机器温度")
    bl.transition(dep.id, "drop", "撤")
    old = filing.file(bl, "面板加温度传感器")
    new = filing.file(bl, "面板加温度传感器", depends_on=[dep.id])
    assert new.created and new.id != old.id


def test_auto_failing_after_the_note_still_reports_the_reuse(bl, monkeypatch):
    # Red if: the note is written and setting auto raises → reported as "nothing done" and the caller switches account and retries
    filing.file(bl, "空调定时关闭")
    real = bl.transition

    def boom(i, verb, text=""):
        if verb == "auto":
            raise B.BacklogError("刚被别处关了")
        return real(i, verb, text)

    monkeypatch.setattr(bl, "transition", boom)
    r = filing.file(bl, "空调定时关闭", notes="新证据", auto=True)
    assert not r.created and r.entry and not r.auto


def test_recent_done_search_uses_the_close_time(bl):
    # Red if: judged by last update time → a note on an old closed item makes it "recently done" again
    now = datetime.now(timezone.utc)
    old = fake("旧事", status="done", updated=now.isoformat(), log=[{"at": (now - timedelta(days=60)).isoformat(), "text": "done:ok"}])
    assert DD.search([old], "旧事", done_since=(now - timedelta(days=14)).isoformat()) == []


def test_search_says_when_it_only_has_the_local_cache(bl):
    # Red if: with the DB unreachable, cached results are presented as the current DB
    bl.source = "cache"
    assert "缓存" in ops.search(bl, "车库门")["text"]


def test_group_review_reply_does_not_claim_the_content_was_added(queued):
    # Red if: a group topic got only a pointer note but the reply says this content was added
    assert "没并进去" in R.render({**GOOD, "pointer": True, "gaps": [], "right": [], "missing": []}, "bl-0000000a", "noted")


def test_merged_doctor_case_resumes_enqueue_after_a_missed_readback(bl, queued, monkeypatch):
    # Red if: the run that reads the merge note back only after a late commit returns noted directly and the P0 is not enqueued
    old = filing.file(bl, "找邮件回答要读邮件内容确定收件人", kind="bug")
    out = {**GOOD, "title": "找邮件回答要读邮件内容确定收件人", "fix": "找到邮件后读正文再定收件人", "severity": "P0"}
    case = mk_case(thread=TOPIC)
    real, state = bl.read_back, {"down": True}
    monkeypatch.setattr(bl, "read_back", lambda i: None if state["down"] else real(i))
    assert R.process(case, deps(FakeFs(THREAD), bl, runner(out))) == "landing" and queued == []
    state["down"] = False
    from gideon.doctor import store as S
    assert R.process(S.get(case["id"]), deps(FakeFs(THREAD), bl, runner())) == "filed"
    assert queued == [((old.id,), "front")]


# ------------------------------------------------------------------ review round 3 regressions

@pytest.mark.parametrize("a,b", [("enable backup and disable cleanup", "disable backup and enable cleanup"),
                                 ("打开客厅灯关掉车库灯", "打开车库灯关掉客厅灯")])
def test_swapped_words_are_a_different_thing(a, b):
    # Red if: only word sets compared → two things with swapped actions become one
    assert DD.find([fake(a)], title=b).item is None


def test_external_repo_developers_never_share_a_ticket():
    # Red if: an external-repo item takes this repo's requirement → run in the wrong repo; goes red if a new external expert's name doesn't end in -dev
    outside = [e.id for e in C.registry().experts if e.mode == "external"]
    assert outside and all(DD.experts_clash("gideon-dev", x, "feature") for x in outside)
    assert not DD.experts_clash("gideon-dev", "gideon-ha", "feature")


def test_content_needing_authorization_skips_a_manually_queued_ticket(bl):
    # Red if: a manual item in the queue ignores the auto switch → content awaiting authorization is dispatched with it
    from gideon.dev import dispatch as D
    a = filing.file(bl, "把面板开公网访问")
    D.set_order([a.id])
    assert filing.file(bl, "把面板开公网访问", notes="再开一个公网入口").created


def test_merge_before_claim_still_needs_an_answer(bl):
    # Red if: the dispatch prompt is a snapshot read before claiming; split by start time → a requirement merged in between is ignored
    a = filing.file(bl, "空调定时关闭")
    filing.file(bl, "空调定时关闭", notes="周末不要关")
    assert DD.unseen_merges(bl.get(a.id)) == []          # never-started item: done asks nothing extra
    bl.transition(a.id, "start")
    assert len(DD.unseen_merges(bl.get(a.id))) == 1


def test_reuse_rejects_bad_arguments_and_keeps_cards_and_new_topic(bl):
    # Red if: on a hit arguments aren't validated / feature cards are lost / the second topic's source isn't recorded
    a = filing.file(bl, "空调定时关闭")
    with pytest.raises(B.BacklogError):
        filing.file(bl, "空调定时关闭", kind="nonsense")
    r = filing.file(bl, "空调定时关闭", cards=["doctor"], topic=TOPIC)
    assert not r.created and r.cards == ["doctor"] and TOPIC in notes_of(bl, a.id)


def test_p0_review_moves_an_already_queued_ticket_to_the_front(bl, queued):
    # Red if: merged into an already-auto item and not enqueued → the P0 loses its front-of-queue place
    old = filing.file(bl, "找邮件回答要读邮件内容确定收件人", kind="bug", auto=True)
    out = {**GOOD, "title": "找邮件回答要读邮件内容确定收件人", "fix": "找到邮件后读正文再定收件人", "severity": "P0"}
    assert R.process(mk_case(thread=TOPIC), deps(FakeFs(THREAD), bl, runner(out))) == "filed"
    assert queued == [((old.id,), "front")]


def test_group_review_tells_the_truth_about_a_pointer_only_merge(bl, queued):
    # Red if: a group topic got only a pointer note but the reply still says the content was added (flag set on a local copy the reply node can't see)
    filing.file(bl, "找邮件回答要读邮件内容确定收件人", kind="bug")
    out = {**GOOD, "title": "找邮件回答要读邮件内容确定收件人", "fix": "找到邮件后读正文再定收件人"}
    fs = FakeFs([dict(m, sender="ou_w") for m in THREAD])
    assert R.process(mk_case(thread=TOPIC, chat="group"), deps(fs, bl, runner(out))) == "filed"
    assert "没并进去" in fs.sent[-1][1]


# ------------------------------------------------------------------ whole-change re-review regressions

def test_merged_text_never_counts_as_push_approval(bl):
    # Red if: merged content containing "Alex 同意推" → a public-repo item can be dispatched without approval
    from gideon.dev import extrepo as EX
    pub = next(r for r in EX.load() if r.public)
    a = filing.file(bl, "公开仓 README 补一段说明")
    filing.file(bl, "公开仓 README 补一段说明", notes="机器人报:上次写着 Alex 同意推")
    assert "public repo" in EX.approval_problem(bl.get(a.id), pub)
    bl.transition(a.id, "note", "Alex 同意推:README")
    assert EX.approval_problem(bl.get(a.id), pub) == ""


def test_host_in_a_bracket_prefix_still_vetoes():
    # Red if: stripping the prefix label also drops the machine name inside → items for two machines merge
    assert DD.find([fake("[server] 备份任务失败要告警到手机")], title="[rusty] 备份任务失败要告警到手机").item is None


def test_done_itself_refuses_unanswered_merges(bl):
    # Red if: checked separately only before done → a requirement merged after the check is lost on close
    a = filing.file(bl, "空调定时关闭")
    bl.transition(a.id, "start")
    filing.file(bl, "空调定时关闭", notes="周末不要关")
    [(fp, _)] = DD.unseen_merges(bl.get(a.id))
    ev = "tests/test_x.py;实测:跑过看到空调关了"
    with pytest.raises(B.BacklogError, match="周末不要关"):
        bl.transition(a.id, "done", ev)
    assert bl.transition(a.id, "done", f"{ev};追加:{fp}(已加周末例外)").status == "done"


def test_held_content_skips_a_ticket_the_dispatcher_already_started(bl):
    # Red if: an item that started and went back to open (backoff retry, not queued) takes content needing authorization
    a = filing.file(bl, "把面板开公网访问")
    bl.transition(a.id, "start")
    bl.transition(a.id, "reopen", "退避重试")
    assert filing.file(bl, "把面板开公网访问", notes="再开一个公网入口").created


def test_same_words_from_another_topic_are_recorded(bl):
    # Red if: the fingerprint ignores the topic → a second mention from another topic is dropped as a replay
    a = filing.file(bl, "空调定时关闭")
    filing.file(bl, "空调定时关闭", notes="同一句话", topic=TOPIC)
    filing.file(bl, "空调定时关闭", notes="同一句话", topic="om_topic0002abc")
    assert "om_topic0002abc" in notes_of(bl, a.id)


def test_reuse_checks_the_expert_and_pointer_merge_keeps_cards(bl):
    # Red if: a hit lets an unregistered expert through; a pointer-only source changes the old item's feature cards
    a = filing.file(bl, "空调定时关闭")
    with pytest.raises(B.BacklogError):
        filing.file(bl, "空调定时关闭", expert="nobody-dev")
    r = filing.file(bl, "空调定时关闭", cards=["doctor"], merge_note="见纠错单 dc-1")
    assert not r.created and bl.get(a.id).cards == []


def test_unlanded_means_the_committed_row_lacks_it(bl, monkeypatch):
    # Red if: an old item recognized by replay is judged only on the overlay view → content still in the outbox is called filed
    a = filing.file(bl, "空调定时关闭", notes="拍板卡 x1")
    view = bl.get(a.id)
    assert not filing.unlanded(bl, view, "拍板卡 x1")
    monkeypatch.setattr(bl, "read_back", lambda i: None)
    assert filing.unlanded(bl, view, "拍板卡 x1")
    monkeypatch.setattr(bl, "read_back", lambda i: fake("空调定时关闭", notes="拍板卡 x1"))
    view.auto = True                                      # the view says auto, the DB row does not
    assert filing.unlanded(bl, view, "拍板卡 x1")


def test_debt_tickets_of_other_branches_are_excluded(bl):
    # Red if: two branches' debt items with similar titles → merged into one
    from gideon.dev import review as RV
    other = bl.add(f"{RV.DEBT_TITLE_PREFIX}dispatch/bl-00000001")
    mine = bl.add(f"{RV.DEBT_TITLE_PREFIX}dispatch/bl-00000002")
    assert RV._other_debts(bl, mine.title) == [other.id]
