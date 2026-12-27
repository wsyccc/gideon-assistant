# -*- coding: utf-8 -*-
"""Capability-gap self-learning: record gap → DM proposal to owner → only the owner's confirm word counts → file backlog item → report back when done.
Fake model / Feishu / backlog throughout. Chinese strings are user-facing inputs/replies (by design)."""
from __future__ import annotations

import dataclasses
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B  # noqa: E402
from feishu_bot import gapwatch as W  # noqa: E402
from feishu_bot import gaps as G  # noqa: E402
from feishu_bot.test_bot import FakeEx, FakeFs, FakeLlm, call, ev  # noqa: E402
from gideon.agents.base import AgentResult  # noqa: E402
from gideon.config import Principal, registry  # noqa: E402

ALEX, SAM = "ou_alex", "ou_sam"
NOW = 1_800_000_000.0


@pytest.fixture
def reg():
    r = registry()
    base = tuple(x for x in r.principals if x.kind != "feishu")
    return dataclasses.replace(r, principals=base + (Principal("feishu", ALEX, "alex"), Principal("feishu", SAM, "sam")))


class FakeBacklog:
    def __init__(self):
        self.added, self.byid = [], {}

    def items(self):
        return list(self.byid.values())

    def add(self, title, **kw):
        it = SimpleNamespace(id=f"bl-{len(self.byid):08x}", title=title, status="open", evidence="", log=[], **kw)
        self.byid[it.id] = it
        self.added.append(it)
        return it

    def get(self, i):
        return self.byid[i]


def rec(st, missing="读头像并看图", mid="om_q", now=NOW):
    return G.record(st, original="你看我头像可爱吗", missing=missing, asker="sam", asker_name="Sam", open_id=SAM,
                    message_id=mid, thread="om_t", now=now)


# ---------------------------------------------------------------- recording gaps


def test_record_keeps_original_asker_and_dedups_same_kind(tmp_path):
    # remove dedup → each repeat of a similar gap adds a row and the owner gets pinged repeatedly
    a = rec(tmp_path)
    b = rec(tmp_path, missing="读头像并看图。", mid="om_q2")
    assert a["outcome"] == "new" and b == {"gap_id": a["gap_id"], "outcome": "dup"}
    g = G.load(tmp_path)["gaps"][a["gap_id"]]
    assert g["original"] == "你看我头像可爱吗" and g["asker_name"] == "Sam" and g["message_id"] == "om_q"
    assert g["thread"] == "om_t" and g["count"] == 2
    assert rec(tmp_path, missing="查询特斯拉电池健康度")["outcome"] == "new"


def test_daily_cap_counts_but_does_not_record(tmp_path, monkeypatch):
    # remove the daily cap → unlimited gaps in one day
    monkeypatch.setattr(G, "MAX_GAPS_PER_DAY", 2)
    assert [rec(tmp_path, missing=m)["outcome"] for m in ("甲甲甲甲", "乙乙乙乙", "丙丙丙丙")] == ["new", "new", "capped"]
    d = G.load(tmp_path)
    assert len(d["gaps"]) == 2 and list(d["daily"].values())[0]["capped"] == 1


def test_dropped_gap_not_reproposed_within_cooldown_then_allowed(tmp_path):
    # owner declined, raised again within cooldown → red
    gid = rec(tmp_path)["gap_id"]
    with G.txn(tmp_path) as d:
        d["gaps"][gid].update(status="dropped", dropped_at=NOW)
    assert rec(tmp_path, now=NOW + 86400)["outcome"] == "dropped-recent"
    assert rec(tmp_path, now=NOW + 31 * 86400)["outcome"] == "new"


# ---------------------------------------------------------------- gateway: both model and code paths record gaps


def test_gateway_tool_records_gap_with_event_text_not_model_paraphrase(reg, tmp_path):
    # remove the report_capability_gap tool, or use the model's paraphrase as original → red
    llm = FakeLlm(call("report_capability_gap", {"question": "评价头像", "missing": "读头像并看图"}),
                  {"content": "这个我还不会,已经记下来了。"})
    tag = B.handle_event(ev("你看我头像可爱吗", sender=SAM), fs=FakeFs(), reg=reg, executor=FakeEx(reg),
                         llm_factory=lambda: llm, state=tmp_path)
    assert tag == "replied"
    (g,) = G.load(tmp_path)["gaps"].values()
    assert g["original"] == "你看我头像可爱吗" and g["asker"] == "sam" and g["message_id"] == "om_1"
    assert g["thread"] == "om_root" and g["status"] == "new"


def test_gateway_exposes_gap_tool_and_code_fallback_on_not_yet_phrase(reg, tmp_path):
    # model says "这个我还不会" ("I can't do this yet") without calling the tool → code records it; remove that → red (don't rely on the model)
    seen = {}

    class L(FakeLlm):
        def chat(self, msgs, tools, **kw):
            seen["tools"] = [t["function"]["name"] for t in tools]
            return super().chat(msgs, tools, **kw)

    B.handle_event(ev("帮我订机票", sender=ALEX), fs=FakeFs(), reg=reg, executor=FakeEx(reg),
                   llm_factory=lambda: L({"content": "这个我还不会,可以让 gideon-dev 加"}, {"content": "这个我还不会,可以让 gideon-dev 加"}),
                   state=tmp_path)
    # with read-only knowledge tools, saying 'can't' without trying a tool is bounced once (look first); only a repeat is recorded
    assert "report_capability_gap" in seen["tools"] and "knowledge_search" in seen["tools"]
    (g,) = G.load(tmp_path)["gaps"].values()
    assert g["original"] == "帮我订机票" and "按回复补记" in g["missing"]



def test_sam_gets_no_knowledge_search_alex_does(reg, tmp_path):
    # knowledge search reads all expert knowledge-card bodies; like evidence files, owner only.
    # drop bot.py's actor.id == MR.OWNER check (spouse gets know_tools) → red; owner doesn't get them → red
    def tools_for(sender, d):
        got = []

        class L2(FakeLlm):
            def chat(self, msgs, tools, **kw):
                got.append({t["function"]["name"] for t in tools})
                return super().chat(msgs, tools, **kw)
        B.handle_event(ev("家里网络安全巡检怎么看", sender=sender), fs=FakeFs(), reg=reg, executor=FakeEx(reg),
                       llm_factory=lambda: L2({"content": "好的"}), state=d)
        assert got, "model was not called"
        return set().union(*got)

    (tmp_path / "t").mkdir()
    (tmp_path / "w").mkdir()
    assert "knowledge_search" not in tools_for(SAM, tmp_path / "t")
    assert "knowledge_search" in tools_for(ALEX, tmp_path / "w")

def test_unknown_tool_call_counts_as_gap(reg, tmp_path):
    # model calls a nonexistent tool → record a gap
    llm = FakeLlm(call("avatar__view", {}), {"content": "好"})
    B.handle_event(ev("看头像", sender=SAM), fs=FakeFs(), reg=reg, executor=FakeEx(reg), llm_factory=lambda: llm, state=tmp_path)
    (g,) = G.load(tmp_path)["gaps"].values()
    assert "avatar__view" in g["missing"]


def test_gap_record_failure_does_not_break_the_turn(reg, tmp_path, monkeypatch):
    # gap recording raises → conversation still replies
    def boom(*a, **k):
        raise OSError("disk")

    monkeypatch.setattr(G, "record", boom)
    llm = FakeLlm(call("report_capability_gap", {"question": "q", "missing": "m"}), {"content": "这个我还不会"})
    tag = B.handle_event(ev("x", sender=SAM), fs=FakeFs(), reg=reg, executor=FakeEx(reg), llm_factory=lambda: llm, state=tmp_path)
    assert tag == "replied"


# ---------------------------------------------------------------- proposal DM


PLAN = {"capability_id": "contact.read_avatar", "kind": "read", "owner_expert": "gideon-dev", "title": "读联系人头像并看图",
        "auth_steps": ["Lark 后台开通 contact:user.avatar 权限"], "risks": ["隐私:头像图片会发给本地 Qwen"], "summary": "读头像"}


class SendFs(FakeFs):
    def __init__(self, mid="om_plan"):
        super().__init__()
        self.sent, self.mid = [], mid

    def send_text(self, open_id, text, *, key, id_type="open_id"):
        self.sent.append((open_id, text, key))
        return {"message_id": self.mid, "thread_id": ""}

    def send_card(self, open_id, card, *, key, id_type="open_id"):
        # the proposal is now a card with buttons: record what is on the card; assertions still look at the body
        text = "\n".join(e.get("content", "") for e in card["elements"] if e.get("tag") == "markdown")
        self.sent.append((open_id, text, key))
        self.cards = [*getattr(self, "cards", []), card]
        return {"message_id": self.mid, "thread_id": ""}


def runner(data=PLAN, ok=True, calls=None):
    def run(task, chain=None, **kw):
        if calls is not None:
            calls.append((task, chain))
        return AgentResult(ok=ok, data=data if ok else None)
    return run


def test_propose_dms_only_alex_with_question_and_asker_via_qwen_only(reg, tmp_path):
    # proposal sent to someone else / missing original question or asker / went to the cloud tier → red
    gid = rec(tmp_path)["gap_id"]
    fs, calls = SendFs(), []
    out = W.propose(tmp_path, reg, fs, run=runner(calls=calls), now=NOW)
    assert out == [f"{gid}:proposed"]
    (oid, text, _), = fs.sent
    assert oid == W.alex_target(reg)[0] != SAM and "你看我头像可爱吗" in text and "Sam" in text and "contact.read_avatar" in text
    assert "头像图片" in text and "点「确认执行」" in text and "回复「" not in text
    assert calls[0][1] is None            # no chain override = runner default Qwen → Codex → Claude (family content not treated differently)
    g = G.load(tmp_path)["gaps"][gid]
    assert g["status"] == "proposed" and g["proposal_mid"] == "om_plan"
    assert W.propose(tmp_path, reg, fs, run=runner(), now=NOW) == [] and len(fs.sent) == 1     # no resend


def test_propose_daily_cap(reg, tmp_path, monkeypatch):
    # remove the daily proposal cap → unlimited DMs to the owner
    monkeypatch.setattr(W, "MAX_PROPOSALS_PER_DAY", 1)
    for m in ("甲甲甲甲", "乙乙乙乙"):
        rec(tmp_path, missing=m)
    fs = SendFs()
    out = W.propose(tmp_path, reg, fs, run=runner(), now=NOW)
    assert len(fs.sent) == 1 and out[-1] == "daily-cap"


def test_model_busy_queues_retry_no_empty_template_until_wait_then_plain_template(reg, tmp_path):
    # busy model immediately sends a 'model unavailable' empty template / queue exhausted but never proposes → red
    gid = rec(tmp_path)["gap_id"]
    fs = SendFs()
    bad = runner(data={"capability_id": "Bad Id!", "title": "x"})
    assert W.propose(tmp_path, reg, fs, run=bad, now=NOW) == [f"{gid}:plan-retry"]
    assert W.propose(tmp_path, reg, fs, run=runner(ok=False), now=NOW + W.PLAN_WAIT - 1) == [f"{gid}:plan-retry"]
    assert fs.sent == []
    assert W.propose(tmp_path, reg, fs, run=runner(ok=False), now=NOW + W.PLAN_WAIT) == [f"{gid}:proposed"]
    assert "稍后补完整方案" in fs.sent[0][1] and "未经模型评估" in fs.sent[0][1] and "暂不可用" not in fs.sent[0][1]


def test_plan_goes_via_system_bot_not_elsa_and_source_topic_gets_notice(reg, tmp_path):
    # proposal went via Elsa (fs) instead of the system bot / source thread not told it was DM'd → red
    gid = rec(tmp_path)["gap_id"]
    elsa, sysfs = SendFs(mid="om_elsa"), SendFs(mid="om_sys")
    assert W.propose(tmp_path, reg, elsa, run=runner(), now=NOW, sys_fs=sysfs) == [f"{gid}:proposed"]
    assert elsa.sent == [] and len(sysfs.sent) == 1
    assert [r for r in elsa.replies if r[0] == "om_q" and "私信" in r[1]]
    g = G.load(tmp_path)["gaps"][gid]
    assert g["proposal_mid"] == "om_sys" and g["proposal_by"] == "system"
    bl = FakeBacklog()
    it = bl.add("t", kind="feature")
    it.status, it.evidence = "done", "ok"
    with G.txn(tmp_path) as d:
        d["gaps"][gid].update(status="scheduled", backlog_id=it.id, plan={"capability_id": ""})
    W.progress(tmp_path, SimpleNamespace(capability=lambda c: None), elsa, bl, now=NOW, sys_fs=sysfs)
    assert any(r[0] == "om_sys" for r in sysfs.replies) and not any(r[0] == "om_sys" for r in elsa.replies)
    assert any(r[0] == "om_q" for r in elsa.replies)       # the asker's original thread still goes through Elsa


def test_gap_already_done_in_backlog_no_plan_tells_alex_where(reg, tmp_path):
    # gap already closed by a done backlog item but still proposed → red; a made-up backlog id must not count as 'already done'
    gid = rec(tmp_path, missing="Klasso 图片附件")["gap_id"]
    bl = FakeBacklog()
    it = bl.add("Klasso 改读自己的数据接口 + 图片指纹账本", kind="feature")
    it.status, it.evidence = "done", "实测:真截获"
    elsa, sysfs = SendFs(), SendFs()
    out = W.propose(tmp_path, reg, elsa, run=runner(data={"already_done": it.id}), now=NOW, sys_fs=sysfs, bl=bl)
    assert out == [f"{gid}:covered"] and len(sysfs.sent) == 1 and it.id in sysfs.sent[0][1] and "已有" in sysfs.sent[0][1]
    assert G.load(tmp_path)["gaps"][gid]["status"] == "covered"
    gid2 = rec(tmp_path, missing="完全不同的另一件事情啊", mid="om_q9")["gap_id"]
    out = W.propose(tmp_path, reg, elsa, run=runner(data={"already_done": "bl-nonexist", "title": "x"}), now=NOW, sys_fs=sysfs, bl=bl)
    assert out == [f"{gid2}:proposed"]


def test_system_bot_thread_reply_approves_gap(reg, tmp_path):
    # owner's "可以" ("OK") in the system-bot thread fails to file a backlog item → red (approval must work in the system bot's thread)
    gid = rec(tmp_path)["gap_id"]
    W.propose(tmp_path, reg, SendFs(), run=runner(), now=NOW, sys_fs=SendFs(mid="om_sys"))
    from feishu_bot import sysbot
    bl = FakeBacklog()
    st = tmp_path / "sysstate"
    st.mkdir()
    reg2 = dataclasses.replace(reg, principals=reg.principals + (Principal(sysbot.SYSTEM_KIND, "on_alex", "alex"),))
    tag = B.handle_event({**ev("可以", mid="om_r9", sender="ou_x"), "root_id": "om_sys", "union_id": "on_alex"}, fs=FakeFs(), reg=reg2,
                         executor=FakeEx(reg2), llm_factory=lambda: FakeLlm({"content": "x"}), state=st, backlog_factory=lambda: bl,
                         bot_id="system", shared=tmp_path, now=lambda: NOW)
    assert tag == "gap-reply" and len(bl.added) == 1 and G.load(tmp_path)["gaps"][gid]["status"] == "scheduled"


def test_plan_rejects_existing_capability_and_unknown_owner(reg):
    # treat an existing capability as new / trust an unregistered expert → red
    assert W.parse_plan({**PLAN, "capability_id": "ha.presence"}, reg) is None
    assert W.parse_plan({**PLAN, "owner_expert": "nobody"}, reg)["owner_expert"] == "gideon-dev"


def test_unconfirmed_send_marks_unknown_not_resent(reg, tmp_path):
    # sent but message_id not read back → outcome unknown, never resend
    gid = rec(tmp_path)["gap_id"]
    fs = SendFs(mid="")
    assert W.propose(tmp_path, reg, fs, run=runner(), now=NOW) == [f"{gid}:send-unknown"]
    assert W.propose(tmp_path, reg, fs, run=runner(), now=NOW) == [] and len(fs.sent) == 1


def test_dry_run_sends_and_writes_nothing(reg, tmp_path):
    gid = rec(tmp_path)["gap_id"]
    fs = SendFs()
    assert W.propose(tmp_path, reg, fs, run=runner(), now=NOW, real=False) == [f"{gid}:dry-run"]
    assert fs.sent == [] and G.load(tmp_path)["gaps"][gid]["status"] == "new"


# ---------------------------------------------------------------- only the owner's approval counts


def proposed(tmp_path, reg):
    gid = rec(tmp_path)["gap_id"]
    W.propose(tmp_path, reg, SendFs(), run=runner(), now=NOW)
    return gid


def reply(tmp_path, reg, text, sender=ALEX, mid="om_r1", bl=None, root="om_plan"):
    bl = bl if bl is not None else FakeBacklog()
    fs = FakeFs()
    tag = B.handle_event({**ev(text, mid=mid, sender=sender), "root_id": root}, fs=fs, reg=reg, executor=FakeEx(reg),
                         llm_factory=lambda: FakeLlm({"content": "(走了正常对话)"}), state=tmp_path, backlog_factory=lambda: bl, now=lambda: NOW)
    return tag, fs, bl


def test_alex_confirm_creates_auto_backlog_with_gap_id_and_replies_id(reg, tmp_path):
    # confirm word doesn't file an item / item lacks gap id / not marked auto → red
    gid = proposed(tmp_path, reg)
    tag, fs, bl = reply(tmp_path, reg, "可以")
    assert tag == "gap-reply" and len(bl.added) == 1
    it = bl.added[0]
    assert it.auto is True and it.kind == "feature" and gid in it.notes and gid in it.title
    assert any("contact.read_avatar" in a for a in it.acceptance) and any("Verify live" in a for a in it.acceptance)
    assert f"已排期 {it.id}" in fs.replies[0][1]
    g = G.load(tmp_path)["gaps"][gid]
    assert g["status"] == "scheduled" and g["backlog_id"] == it.id


def test_sam_reply_in_proposal_thread_does_not_approve(reg, tmp_path):
    # remove the identity check → the spouse's "可以" also files an item
    gid = proposed(tmp_path, reg)
    tag, fs, bl = reply(tmp_path, reg, "可以", sender=SAM)
    assert tag != "gap-reply" and bl.added == [] and G.load(tmp_path)["gaps"][gid]["status"] == "proposed"


def test_other_reply_drops_and_other_thread_unaffected(reg, tmp_path):
    # any other reply = declined, recorded as dropped; "可以" in another thread can't approve
    gid = proposed(tmp_path, reg)
    assert reply(tmp_path, reg, "可以", root="om_other")[2].added == []
    tag, fs, bl = reply(tmp_path, reg, "先不用了", mid="om_r2")
    assert tag == "gap-reply" and bl.added == [] and G.load(tmp_path)["gaps"][gid]["status"] == "dropped"
    assert reply(tmp_path, reg, "可以", mid="om_r3")[2].added == []        # already dropped; saying "可以" again doesn't revive it


def test_confirm_replay_does_not_create_second_backlog(reg, tmp_path):
    # redelivery after crash: item filed but state not persisted → dedup by gap id in notes, no second item
    gid = proposed(tmp_path, reg)
    bl = FakeBacklog()
    reply(tmp_path, reg, "可以", bl=bl)
    with G.txn(tmp_path) as d:
        d["gaps"][gid]["status"] = "proposed"
    tag, fs, bl = reply(tmp_path, reg, "可以", mid="om_r9", bl=bl)
    assert len(bl.added) == 1 and tag == "gap-reply"


def test_backlog_failure_is_reported_and_keeps_proposed(reg, tmp_path):
    gid = proposed(tmp_path, reg)

    class Boom(FakeBacklog):
        def add(self, *a, **k):
            raise RuntimeError("db down")

    tag, fs, _ = reply(tmp_path, reg, "可以", bl=Boom())
    assert "建排期失败" in fs.replies[0][1] and G.load(tmp_path)["gaps"][gid]["status"] == "proposed"


# ---------------------------------------------------------------- progress back to the thread


def scheduled(tmp_path, reg):
    gid = proposed(tmp_path, reg)
    bl = FakeBacklog()
    reply(tmp_path, reg, "可以", bl=bl)
    return gid, bl


def test_done_and_enabled_replies_done_with_evidence_and_tells_asker(reg, tmp_path):
    # done not reported / reported done before the capability is enabled / asker not told → red
    gid, bl = scheduled(tmp_path, reg)
    it = bl.added[0]
    it.status, it.evidence = "done", "测试绿;实测:server 上能看头像"
    cap = SimpleNamespace(id="contact.read_avatar", status="proposed")
    r = SimpleNamespace(capability=lambda c: cap if c == "contact.read_avatar" else None)
    fs = SendFs()
    assert W.progress(tmp_path, r, fs, bl, now=NOW + 10) == [f"{gid}:waiting:done"] and fs.replies == []
    cap.status = "enabled"
    assert W.progress(tmp_path, r, fs, bl, now=NOW + 20) == [f"{gid}:notified:done"]
    assert fs.replies[0][0] == "om_plan" and "做好了" in fs.replies[0][1] and "实测:server 上能看头像" in fs.replies[0][1]
    assert fs.replies[1][0] == "om_q" and "可以再问" in fs.replies[1][1]
    assert W.progress(tmp_path, r, fs, bl, now=NOW + 30) == [] and len(fs.replies) == 2    # terminal state not resent


def test_done_but_not_deployed_warns_once_after_wait(reg, tmp_path):
    gid, bl = scheduled(tmp_path, reg)
    bl.added[0].status, bl.added[0].evidence = "done", "x"
    r = SimpleNamespace(capability=lambda c: SimpleNamespace(status="proposed"))
    fs = SendFs()
    W.progress(tmp_path, r, fs, bl, now=NOW + W.BLOCKED_WAIT + 5)
    W.progress(tmp_path, r, fs, bl, now=NOW + W.BLOCKED_WAIT + 600)
    assert len(fs.replies) == 1 and "还没登记为 enabled" in fs.replies[0][1]


def test_blocked_is_explained_once_per_note(reg, tmp_path):
    # blocked without saying where in the thread / spams every round → red
    gid, bl = scheduled(tmp_path, reg)
    it = bl.added[0]
    it.status, it.log = "blocked", [{"text": "需要 Alex 在 Lark 后台开通头像权限"}]
    r = SimpleNamespace(capability=lambda c: None)
    fs = SendFs()
    W.progress(tmp_path, r, fs, bl, now=NOW)
    W.progress(tmp_path, r, fs, bl, now=NOW + 300)
    assert len(fs.replies) == 1 and "开通头像权限" in fs.replies[0][1]
    assert G.load(tmp_path)["gaps"][gid]["status"] == "scheduled"
    it.log = [{"text": "换了个新阻塞"}]
    W.progress(tmp_path, r, fs, bl, now=NOW + 600)
    assert len(fs.replies) == 2


def test_unreadable_backlog_is_skipped_not_reported(reg, tmp_path):
    gid, bl = scheduled(tmp_path, reg)

    class Bad:
        def get(self, i):
            raise OSError("db")

    fs = SendFs()
    assert W.progress(tmp_path, SimpleNamespace(capability=lambda c: None), fs, Bad(), now=NOW)[0].startswith(f"{gid}:backlog-unreadable")
    assert fs.replies == []


def test_main_dry_run_in_dev_session_does_not_send(reg, tmp_path, monkeypatch, capsys):
    # gapwatch in a dev session defaults to dry-run: no real sends, no state changes
    monkeypatch.setenv(W.DISPATCH_SESSION_ENV, "1")
    gid = rec(tmp_path)["gap_id"]
    assert W.main([], fs=None, reg=reg, bl=FakeBacklog(), st=tmp_path, run=runner()) == 0
    assert "[dry-run]" in capsys.readouterr().out and G.load(tmp_path)["gaps"][gid]["status"] == "new"


def test_gap_watch_service_is_registered_on_server_cron():
    # gap-watch registration removed or moved to another machine / script → red (without it, proposals never go out and progress never comes back)
    from gideon.dev import deploy as D
    sv = next(s for s in D.load_services(Path(__file__).resolve().parents[2]) if s.id == "gap-watch")
    assert sv.host == "server" and sv.kind == "cron" and "services/feishu_bot/gapwatch.py" in sv.command


# ---------------------------------------------------------------- capability catalog matching

def test_replay_2026_10_28_concert_question_no_gap_plan_but_checks_school_data(reg, tmp_path):
    # Replay: "can students sign up to perform at the concert?". Old behavior: model reports a gap 'needs EXS portal credentials' → gap → gapwatch asks the owner for credentials.
    # New: catalog hits the EXS portal → gap report rejected, use existing tools first, no gap recorded. Remove catalog matching → gap recorded → red
    llm = FakeLlm(call("report_capability_gap", {"question": "音乐会学生可以报名表演吗", "missing": "需要 EXS 门户账号密码才能查"}),
                  call("school__day_status", {"date": "2026-10-29"}),
                  {"content": "我查了学校日历和公告,音乐会没有写必须报名。"})
    tag = B.handle_event(ev("音乐会学生可以报名表演吗", sender=SAM), fs=FakeFs(), reg=reg, executor=FakeEx(reg),
                         llm_factory=lambda: llm, state=tmp_path)
    assert tag == "replied" and G.load(tmp_path)["gaps"] == {}
    rejected = [m for turn in llm.seen[1:2] for m in turn if m.get("role") == "tool"]
    assert rejected and "exs-portal" in rejected[0]["content"] and "不得向 Alex 要" in rejected[0]["content"]


def test_gap_asking_stored_credential_is_rejected_even_after_trying(reg, tmp_path):
    # red if: after trying tools it can still ask the owner for stored EXS credentials
    llm = FakeLlm(call("school__day_status", {"date": "2026-10-29"}),
                  call("report_capability_gap", {"question": "q", "missing": "需要 EXS 门户登录凭据"}),
                  {"content": "好"})
    B.handle_event(ev("EXS 公告", sender=SAM), fs=FakeFs(), reg=reg, executor=FakeEx(reg), llm_factory=lambda: llm, state=tmp_path)
    assert G.load(tmp_path)["gaps"] == {}


def test_gapwatch_covered_when_plan_or_gap_asks_stored_credential(reg, tmp_path):
    # red if: a gap for already-stored credentials still DMs the owner asking for them
    cred = dict(PLAN, capability_id="", title="读 EXS 门户公告", auth_steps=["Alex 提供 EXS 门户账号密码"])
    gid = rec(tmp_path, missing="读取学校门户公告")["gap_id"]
    fs = SendFs()
    assert W.propose(tmp_path, reg, fs, run=runner(data=cred), now=NOW) == [f"{gid}:covered"] and fs.sent == []
    g = G.load(tmp_path)["gaps"][gid]
    assert g["status"] == "covered" and g["covered_by"] == ["exs-portal"]
    gid2 = G.record(tmp_path, original="EXS 公告", missing="需要 EXS 门户登录密码", asker="sam", asker_name="Sam",
                    open_id=SAM, message_id="om_z", thread="t", now=NOW)["gap_id"]
    assert W.propose(tmp_path, reg, fs, run=runner(), now=NOW) == [f"{gid2}:covered"] and fs.sent == []


def test_confirm_with_addendum_is_approval_and_note_goes_to_backlog(reg, tmp_path):
    # "做 但是…" ("do, but…") treated as decline and dropped → red
    gid = proposed(tmp_path, reg)
    tag, fs, bl = reply(tmp_path, reg, "做 但是意思是让elsa可以做到用我们那些所有的专家 让专家们去读就行了")
    assert tag == "gap-reply" and len(bl.added) == 1
    assert "让专家们去读就行了" in bl.added[0].notes
    g = G.load(tmp_path)["gaps"][gid]
    assert g["status"] == "scheduled" and "安全" not in fs.replies[0][1] and gid in fs.replies[0][1]


def test_explicit_decline_still_dropped_even_with_do_word(reg, tmp_path):
    gid = proposed(tmp_path, reg)
    tag, fs, bl = reply(tmp_path, reg, "先别做")
    assert bl.added == [] and G.load(tmp_path)["gaps"][gid]["status"] == "dropped"


def test_question_reply_asks_back_without_drop(reg, tmp_path):
    gid = proposed(tmp_path, reg)
    tag, fs, bl = reply(tmp_path, reg, "这个是啥意思")
    g = G.load(tmp_path)["gaps"][gid]
    assert tag == "gap-reply" and bl.added == [] and g["status"] == "proposed" and "dropped_at" not in g
    assert gid in fs.replies[0][1] and "安全" not in fs.replies[0][1]


def test_gap_reply_not_rewritten_by_plainout(reg, tmp_path, monkeypatch):
    # output rewriter turns "不做了" ("never mind") into a 'minor security issue' → red: gap replies must be sent verbatim
    from gideon import plainout
    monkeypatch.setattr(plainout, "gate", lambda t, **k: "这个安全小问题已标记为不处理")
    gid = proposed(tmp_path, reg)
    tag, fs, bl = reply(tmp_path, reg, "不做")
    assert gid in fs.replies[0][1] and "安全" not in fs.replies[0][1]


def test_group_unaddressed_ok_does_not_approve_gap(reg, tmp_path):
    # after the bot replies in groups without @, "可以" said to someone else must never approve a proposal; remove the unaddressed check in bot._handle → red
    from gideon.connectors.feishu import ELSA_OPEN_ID
    gid = proposed(tmp_path, reg)
    bl = FakeBacklog()
    base = {"root_id": "om_plan", "chat_type": "group"}

    def say(mid, ids):
        return B.handle_event({**ev("可以", mid=mid), **base, "mention_ids": ids}, fs=FakeFs(), reg=reg, executor=FakeEx(reg),
                              llm_factory=lambda: FakeLlm({"content": "x"}), state=tmp_path, backlog_factory=lambda: bl, now=lambda: NOW)
    assert say("om_g1", []) != "gap-reply" and bl.added == [] and G.load(tmp_path)["gaps"][gid]["status"] == "proposed"
    assert say("om_g2", [ELSA_OPEN_ID]) == "gap-reply" and len(bl.added) == 1


def test_yes_with_note_mentioning_undo_is_not_a_decline():
    # dev-review: the single character 「撤」 in the refusal substrings made 「可以,修复时撤掉旧规则」 void the whole proposal
    assert G.classify_reply("可以，修复时撤掉旧规则", False)[0] == "confirm"
    assert G.classify_reply("撤", False)[0] == "decline"
