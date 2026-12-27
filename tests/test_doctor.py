# -*- coding: utf-8 -*-
"""gideon-doctor: trigger criteria, dedup / caps / re-check, cloud output validation, filing + enqueueing, thread reply
read-back, findings receipt. Test phrases come from real (anonymised) conversations; the Chinese inputs are by design."""
from __future__ import annotations

import json
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon.agents import poolpick as PP
from gideon.agents.base import AgentResult, Attempt
from gideon.coord import ops as CO
from gideon.dev import findings as FD
from gideon.doctor import hook as H
from gideon.doctor import run as R
from gideon.doctor import store as S
from gideon.doctor import trigger as T

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_796_600_000.0
PHOTO = "照片 1 不要发 就发照片2就行 照片1有我的脚  发吧"
HOLD = "好,先不发。夹式灯座 还在定稿(v5),随时说要改什么,或回「发吧」。"


# ------------------------------------------------------------------ trigger criteria

@pytest.mark.parametrize("text,level,rule", [
    ("你错了 你真的错了", T.STRONG, "deny"),                        # real phrase
    ("垃圾 又答非所问", T.STRONG, "insult"),
    ("我都说了别发照片1", T.STRONG, "disobey"),
    ("啥意思 没看懂 清单在哪里？", T.WEAK, "doubt"),                   # real phrase
    ("12月16日就开始放假了不是20日", T.WEAK, "doubt"),                # real correction
    ("我的意思是吧报名表链接发到这里", T.WEAK, "doubt"),              # real phrase
    ("这个不太行 我pickup的地址是1234 Pine Road Example City", T.WEAK, "doubt"),
    ("为啥我的ubuntu cpu 占用很高", T.WEAK, "doubt"),                # weak: may just be a question -> local re-check
])
def test_classify_real_phrases(text, level, rule):
    # Narrowing any regex class -> the matching real phrase is missed (a miss = nobody handles it) -> red
    sig = T.classify(text)
    assert sig is not None and (sig.level, sig.rule) == (level, rule), (text, sig)


def test_classify_insult_inside_question_still_strong():
    # Stripping 是不是 ("is it") wipes the whole sentence / removing 傻 ("stupid") from the insult list -> red
    assert T.classify("你是不是傻").level == T.STRONG


@pytest.mark.parametrize("text", ["发吧", "成绩报告在 portal 哪里找到", "这周日中午12:45，Mia还有没有滑冰课？",
                                  "这样写对不对", "谢谢", "写到日历吧", "价格改为15吧"])
def test_classify_ignores_ordinary_turns(text):
    # Not stripping 对不对 ("right?") / word lists too broad (reviewing every message) -> red: design says not every conversation is reviewed
    assert T.classify(text) is None


def test_repeat_same_is_strong_and_rephrase_is_weak():
    # Photo case: after a HOLD_RE fast path answered prematurely, Alex repeated himself word for word -> must intervene directly; removing the similarity check -> red
    assert T.classify(PHOTO, [PHOTO]).rule == "repeat-same"
    assert T.classify(PHOTO, [PHOTO]).level == T.STRONG
    assert T.classify("照片2发了就行,照片1有我的脚不要", [PHOTO]).level == T.WEAK


# ------------------------------------------------------------------ hooks

@pytest.mark.rule_fixture("workflow.unhappy-to-doctor")
def test_observe_only_alex_and_once_per_message():
    # deliberate violation: a person not on the list (Mia) says 「你错了」 / the same message redelivered → must not file / only one ticket; no identity check or no dedup → red
    # (Sam / grandma file tickets too, see test_doctor_family.py)
    assert H.observe(thread="t1", mid="m1", text="你错了", actor="mia", bot="elsa", pkind="feishu", sender="ou_t", now=NOW) is None
    c1 = H.observe(thread="t1", mid="m2", text="你错了", actor="alex", bot="elsa", pkind="feishu", sender="ou_w", now=NOW)
    c2 = H.observe(thread="t1", mid="m2", text="你错了", actor="alex", bot="elsa", pkind="feishu", sender="ou_w", now=NOW)
    assert c1 and c1["id"] == c2["id"] and len(S.cases()) == 1
    assert H.observe(thread="t1", mid="m3", text="谢谢", actor="alex", bot="elsa", pkind="feishu", sender="ou_w", now=NOW) is None


def test_observe_repeat_uses_thread_ring():
    # Turn ring not recording Alex's message -> the second "photo 1" is not recognised as a repeat -> red
    assert H.observe(thread="t2", mid="a", text=PHOTO, actor="alex", bot="elsa", pkind="feishu", sender="ou_w", now=NOW) is None
    c = H.observe(thread="t2", mid="b", text=PHOTO, actor="alex", bot="elsa", pkind="feishu", sender="ou_w", now=NOW + 60)
    assert c["rule"] == "repeat-same" and c["level"] == T.STRONG


def test_turn_done_records_calls_effort_and_receipt():
    # Capability calls / thinking effort of that turn not recorded -> the expert can't see "thinking off" / "wrong capability" -> red
    H.observe(thread="t3", mid="q", text="查一下", actor="alex", bot="elsa", pkind="feishu", sender="ou_w", now=NOW)
    H.turn_done(thread="t3", mid="q", actor="alex", reply="查过了", effort="",
                calls=[{"capability": "school.day_status", "args": "{}", "status": "succeeded",
                        "result": {"receipt": "rq-1", "x": 1}}])
    [row] = S.turns("t3")
    assert row["effort"] == "未记录" and row["calls"][0]["cap"] == "school.day_status" and row["calls"][0]["receipt"]


# ------------------------------------------------------------------ scheduled step

class FakeFs:
    def __init__(self, thread):
        self.thread, self.sent, self.readback = list(thread), [], None

    def thread_messages(self, tid, limit=40):
        return list(self.thread)

    def get_message(self, mid):
        if mid == "om_doc":
            return {"id": mid, "text": self.readback if self.readback is not None else self.sent[-1][1]}
        return next((m for m in self.thread if m["id"] == mid), None)

    def reply_text(self, mid, text, *, key, in_thread=True):
        self.sent.append((mid, text, key))
        return {"message_id": "om_doc"}


#: fields every real backlog item has (the pre-filing dedup reads them): fill defaults on fake items
ITEM_DEFAULTS = {"kind": "feature", "acceptance": (), "notes": "", "auto": False, "created": "", "updated": ""}


class FakeBL:
    def __init__(self, existing=()):
        for i in existing:
            for k, v in ITEM_DEFAULTS.items():
                if not hasattr(i, k):
                    setattr(i, k, v)
        self.byid = {i.id: i for i in existing}
        self.notes = []

    def items(self):
        return list(self.byid.values())

    def add(self, title, **kw):
        it = SimpleNamespace(id=f"bl-{len(self.byid) + 1:08x}", title=title, status="open", **{**ITEM_DEFAULTS, **kw})
        self.byid[it.id] = it
        return it

    def get(self, i):
        if i not in self.byid:
            raise KeyError(i)
        return self.byid[i]

    def read_back(self, i):                     # like the real Backlog.read_back: only stored items, else None
        return self.byid.get(i)

    def transition(self, i, verb, text=""):
        self.notes.append((i, verb, text))
        it = self.byid[i]
        if not hasattr(it, "log"):
            it.log = []
        it.log.append({"at": NOW, "text": f"{verb}:{text}"})       # like the real Backlog.apply_op: notes go to log, notes field unchanged
        return it


THREAD = [{"id": "om_prev", "from_bot": True, "text": "【代卖预览 v5】夹式灯座 照片 1 照片 2"},
          {"id": "om_w1", "from_bot": False, "text": PHOTO},
          {"id": "om_hold", "from_bot": True, "text": HOLD},
          {"id": "om_w2", "from_bot": False, "text": PHOTO},
          {"id": "om_after", "from_bot": True, "text": "好,先不发。"}]
CARD = SimpleNamespace(id="idle-chat-sell", title="代卖对话", expert="gideon-dev")
GOOD = {"answer": "照片 1 已经不发了,只发照片 2,按你说的直接发布。刚才我把「不要发」当成整条先不发,理解错了。",
        "reply_ok": False, "cause": "not_as_asked", "analysis": "代码快路把「不要发」当成整条暂停,没拆开「照片 1 不要发」和「发吧」两个意图",
        "evidence": [HOLD], "severity": "P0", "title": "代卖预览话题一句多意图被 HOLD 快路抢答",
        "fix": "快路先拆分句,删图 + 发布按顺序做", "card": "idle-chat-sell", "existing": "", "reads": []}
CAP = SimpleNamespace(id="school.day_status", title="学校今天", kind="read", status="enabled")


def runner(*outs, calls=None):
    outs = list(outs)

    def go(task, chain=R.CHAIN):
        if calls is not None:
            calls.append((task, chain))
        o = outs.pop(0) if outs else None
        if o is None:
            return AgentResult(ok=False, attempts=[Attempt(chain[0], "unavailable", "x")])
        return AgentResult(ok=True, backend=chain[0], text=json.dumps(o, ensure_ascii=False), data=o)
    return go


def mk_case(mid="om_w2", text=PHOTO, level=T.STRONG, rule="repeat-same", ts=NOW - 120, thread="omt_photo", chat="p2p"):
    return S.new_case(kind="unhappy", mid=mid, thread=thread, thread_id=thread, root_id="", text=text, bot="elsa",
                      pkind="feishu", sender="ou_w", actor="alex", level=level, rule=rule, hit="", chat_type=chat, now=ts)


def deps(fs, bl, run, real=True, read=None):
    reg = SimpleNamespace(capabilities=[CAP], capability=lambda c: CAP if c == CAP.id else None)
    return R.Deps(fs_for=lambda b: fs, reg=reg, bl=bl, run_agent=run, read=read, cards=[CARD], real=real, now=lambda: NOW)


@pytest.fixture
def queued(monkeypatch):
    got = []
    monkeypatch.setattr(CO, "queue_add", lambda bl, ids, after="": got.append((tuple(ids), after)) or CO.Enqueued(list(ids), {}))
    return got


def test_strong_case_answers_files_and_queues_p0_first(queued):
    # cloud chain (before month end codex→claude→agy, after the Claude-first window back to codex→agy→claude) / filing / queue head / in-topic reply / read back: any link broken → red
    from gideon.agents import enginepref as EP
    case, fs, bl, calls = mk_case(), FakeFs(THREAD), FakeBL(), []
    assert R.process(case, deps(fs, bl, runner(GOOD, calls=calls))) == "filed"
    [(task, chain)] = calls
    assert chain == ("codex", "claude", "agy") and task.tier == "doctor"          # claude before agy until month end
    assert R.active_chain(EP.claude_first_until() + 60) == ("codex", "agy", "claude")        # after the Claude-first window Alex's chain comes back
    assert PHOTO in task.prompt and "*[机器人] " + HOLD in task.prompt              # original words + the complained-about message is marked
    [it] = bl.items()
    assert it.kind == "bug" and it.priority == "P0" and it.cards == ["idle-chat-sell"] and not it.auto   # auto is set by a real enqueue
    assert f"{FD.DOCTOR_TAG}{case['id']}" in it.notes and PHOTO[:10] in it.notes
    assert queued == [((it.id,), CO.FRONT)]
    [(to, text, key)] = fs.sent
    assert to == "om_w2" and text.startswith(R.HEADER) and it.id in text and "没按你的要求做" in text
    c = S.get(case["id"])
    assert c["status"] == "filed" and c["backlog"] == it.id and c["reply_mid"] == "om_doc"


def test_p1_goes_to_queue_end_and_p2_not_queued(queued):
    # Severity -> queue position reversed / P2 enqueued too -> red
    R.process(mk_case(), deps(FakeFs(THREAD), FakeBL(), runner({**GOOD, "severity": "P1"})))
    R.process(mk_case(mid="om_w1", thread="omt_2"), deps(FakeFs(THREAD), FakeBL(), runner({**GOOD, "severity": "P2"})))
    assert [q[1] for q in queued] == [""]


def test_no_prior_bot_reply_means_nothing_to_fix():
    # Dropping "needs an earlier bot reply" -> a first message 为啥… ("why…") would trigger -> red
    fs = FakeFs([{"id": "om_q", "from_bot": False, "text": "为啥 cpu 很高"}])
    case = mk_case(mid="om_q", text="为啥 cpu 很高", level=T.WEAK, rule="doubt")
    assert R.process(case, deps(fs, FakeBL(), runner())) == "no_prior"


def test_waits_for_bot_own_reply_first():
    # Intervening before the bot finishes -> talks over Elsa -> red
    fs = FakeFs(THREAD[:4])
    case = mk_case(ts=NOW - 60)
    assert R.process(case, deps(fs, FakeBL(), runner(GOOD))) == "waiting" and fs.sent == []


def test_weak_signal_judged_locally_first(queued):
    # Weak signal goes to the cloud without the local check / still intervenes after "not unhappy" -> red
    calls = []
    case = mk_case(text="啥意思 没看懂", level=T.WEAK, rule="doubt")
    st = R.process(case, deps(FakeFs(THREAD), FakeBL(), runner({"unhappy": False, "why": "只是问问"}, calls=calls)))
    assert st == "not_unhappy" and [c[1] for c in calls] == [("qwen",)]
    case2 = mk_case(mid="om_w1", text="啥意思 没看懂", level=T.WEAK, rule="doubt", thread="omt_x")
    calls.clear()
    st = R.process(case2, deps(FakeFs(THREAD), FakeBL(), runner(None, GOOD, calls=calls)))     # local unavailable → treat as unhappy
    assert st == "filed" and [c[1] for c in calls] == [("qwen",), R.active_chain(NOW)]


def test_same_thread_same_target_only_once(queued):
    # Dedup key without the complained-about reply / not checked -> same problem handled twice -> red
    fs = FakeFs(THREAD)
    assert R.process(mk_case(), deps(fs, FakeBL(), runner(GOOD))) == "filed"
    dup = mk_case(mid="om_w2b", ts=NOW - 100)
    fs.thread = THREAD[:4] + [{"id": "om_w2b", "from_bot": False, "text": "你错了"}, THREAD[4]]
    assert R.process(dup, deps(fs, FakeBL(), runner(GOOD))) == "dup"


def test_daily_cloud_cap(queued, monkeypatch):
    # No daily cap -> cloud usage explodes -> red
    monkeypatch.setattr(R, "MAX_PER_DAY", 1)
    S.ledger_add({"ts": int(NOW), "day": S.day(NOW), "case": "dc-other", "tier": "cloud"})
    calls = []
    assert R.process(mk_case(), deps(FakeFs(THREAD), FakeBL(), runner(GOOD, calls=calls))) == "capped" and calls == []


def test_dry_run_rows_do_not_count_toward_cap(queued, monkeypatch):
    # Dev-session dry-runs counted toward today's usage -> one day of testing eats the cap -> red
    monkeypatch.setattr(R, "MAX_PER_DAY", 1)
    S.ledger_add({"ts": int(NOW), "day": S.day(NOW), "case": "dc-dry", "tier": "cloud", "dry": True})
    assert R.process(mk_case(), deps(FakeFs(THREAD), FakeBL(), runner(GOOD))) == "filed"


def test_unverifiable_evidence_is_fed_back(queued):
    # Evidence not checked against the original -> invented "quotes" get filed -> red; failures not fed back -> gives up after one try -> red
    bad = {**GOOD, "evidence": ["Elsa 说她会马上发布"]}
    calls = []
    assert R.process(mk_case(), deps(FakeFs(THREAD), FakeBL(), runner(bad, GOOD, calls=calls))) == "filed"
    assert "evidence" in calls[1][0].prompt and "上一版不合格" in calls[1][0].prompt


def test_bad_output_retries_then_fails(queued):
    # Sending even when always invalid -> red; not recording retry / failed -> red
    bad = {**GOOD, "cause": "whatever"}
    case = mk_case()
    assert R.process(case, deps(FakeFs(THREAD), FakeBL(), runner(bad, bad, bad))) == "retry"
    for _ in range(R.MAX_TRIES - 1):
        st = R.process(S.get(case["id"]), deps(FakeFs(THREAD), FakeBL(), runner(bad, bad, bad)))
    assert st == "failed"


def test_answer_asking_alex_for_material_rejected():
    # Fix-now answer asking Alex for material -> red (design: never answer "I don't know" / "ask someone else")
    errs, _ = R.problems({**GOOD, "answer": "请把通知原文发给我,我再看看"}, material=HOLD, cards={"idle-chat-sell": CARD},
                         bl=None, after_bot=True, first_round=False)
    assert any("asks Alex for material" in e for e in errs)


def test_reply_ok_only_trusted_when_bot_answered_after():
    # Bot never replied after the message, model claims "already answered correctly" and it is trusted -> fix-now answer swallowed -> red
    errs, out = R.problems({**GOOD, "reply_ok": True, "answer": ""}, material=HOLD, cards={}, bl=None,
                           after_bot=False, first_round=False)
    assert out["reply_ok"] is False and any("answer" in e for e in errs)


def test_reads_are_run_by_code_via_executor(queued):
    # reads not run by code / results not fed back / write capabilities run too -> red
    got = []

    def read(cap, params, pkind, sender):
        got.append((cap, params, pkind, sender))
        return {"today": "上学日"}
    first = {"reads": [{"cap": "school.day_status", "args": {"date": "2026-12-07"}}, {"cap": "calendar.delete_event", "args": {}}]}
    calls = []
    assert R.process(mk_case(), deps(FakeFs(THREAD), FakeBL(), runner(first, GOOD, calls=calls), read=read)) == "filed"
    assert got == [("school.day_status", {"date": "2026-12-07"}, "feishu", "ou_w")]
    assert "上学日" in calls[1][0].prompt and "不能代查" in calls[1][0].prompt


def test_existing_open_item_gets_note_not_new_item(queued):
    # Filing a new item when an open one covers the same thing -> red
    old = SimpleNamespace(id="bl-481dc60b", title="模型先理解", status="blocked", notes="")
    bl, fs = FakeBL([old]), FakeFs(THREAD)
    assert R.process(mk_case(), deps(fs, bl, runner({**GOOD, "existing": "bl-481dc60b"}))) == "filed"
    assert [n[:2] for n in bl.notes] == [("bl-481dc60b", "note")] and len(bl.items()) == 1 and queued == []
    assert "已有排期 bl-481dc60b 在修" in fs.sent[0][1]


def test_reply_readback_mismatch_is_unknown(queued):
    # Read-back mismatch recorded as success -> red; once unknown, the next round must not resend
    fs = FakeFs(THREAD)
    fs.readback = "别的内容"
    case = mk_case()
    assert R.process(case, deps(fs, FakeBL(), runner(GOOD))) == "unknown"
    assert S.get(case["id"])["status"] not in S.ACTIVE


def test_dry_run_sends_nothing_and_keeps_case(queued):
    # Dry-run sends to Feishu / files / edits cases -> red
    fs, bl, case = FakeFs(THREAD), FakeBL(), mk_case()
    assert R.process(case, deps(fs, bl, runner(GOOD), real=False)) == "dry-run"
    assert fs.sent == [] and bl.items() == [] and queued == [] and S.get(case["id"])["status"] == "new"


def test_refile_guard_reuses_item_with_case_tag(queued):
    # Item filed last time but not recorded; rerun files another -> red
    case = mk_case()
    old = SimpleNamespace(id="bl-0000beef", title="x", status="open", notes=f"{FD.DOCTOR_TAG}{case['id']} ...")
    bl = FakeBL([old])
    assert R.process(case, deps(FakeFs(THREAD), bl, runner(GOOD))) == "filed"
    assert len(bl.items()) == 1 and S.get(case["id"])["backlog"] == "bl-0000beef"


def test_error_trigger_without_message_files_only(queued):
    # Error trigger without a notification still replies to a thread (a fake id) -> red
    c = H.trigger_error(source="dispatch", text="bl-xxxx 卡住了,通知看不懂", now=NOW - 30)
    bl, fs = FakeBL(), FakeFs([])
    assert R.process(c, deps(fs, bl, runner({**GOOD, "evidence": ["通知看不懂"]}))) == "filed" and fs.sent == [] and len(bl.items()) == 1


def test_replay_uses_thread_history_and_owner_only():
    # Replay not using Alex's earlier messages from the thread -> second "photo 1" not recognised; no identity check -> anyone's message files a case -> red
    W = SimpleNamespace(kind="feishu", id="ou_w", actor="alex")
    msgs = [dict(m, sender="ou_w" if not m["from_bot"] else "cli_app") for m in THREAD]
    fs = FakeFs(msgs)
    c, why = H.replay(fs, [W], mid="om_w2", thread_id="omt_photo", now=NOW)
    assert c["rule"] == "repeat-same" and c["thread"] == "om_prev" and c["thread_id"] == "omt_photo" and "repeat-same" in why
    assert H.replay(fs, [W], mid="om_hold", thread_id="omt_photo")[0] is None                   # the bot message
    assert H.replay(fs, [], mid="om_w2", thread_id="omt_photo")[0] is None                      # not the registered Alex
    assert H.replay(fs, [W], mid="om_none", thread_id="omt_photo")[0] is None


def test_tick_skips_finished_and_caps_per_tick(queued, monkeypatch):
    # tick processing finished cases / no cap -> red
    monkeypatch.setattr(R, "MAX_PER_TICK", 1)
    a = mk_case()
    mk_case(mid="om_w1", thread="omt_2")
    d = deps(FakeFs(THREAD), FakeBL(), runner(GOOD, GOOD))
    R.tick(d)
    assert sum(1 for c in S.cases().values() if c["status"] == "filed") == 1 and S.get(a["id"])["status"] == "filed"


# ------------------------------------------------------------------ findings receipt + registration

def test_doctor_items_need_real_finding():
    # Doctor-filed item accepting "no new finding" -> findings never captured -> red; ordinary bug items unchanged
    store = SimpleNamespace(get=lambda i: {"id": i} if i == "gf-12345678" else None)
    notes = f"{FD.DOCTOR_TAG}dc-1 ..."
    none = "坑: 无新坑 — 只是改了一句提示词而已"
    assert FD.receipt_problem(none, "bug", store, notes=notes)
    assert FD.receipt_problem(none, "feature", store, notes=notes)                 # still required even if kind was changed
    assert not FD.receipt_problem(none, "bug", store)
    assert not FD.receipt_problem("坑:gf-12345678", "bug", store, notes=notes)


def test_doctor_run_cron_is_real_on_server():
    # doctor-run without --real -> scheduled step is always a dry-run that never sends or files; moved to a host without Feishu / backlog -> red
    from gideon.dev import deploy as D
    [sv] = [s for s in D.load_services(ROOT) if s.id == "doctor-run"]
    assert sv.host == "server" and sv.kind == "cron" and sv.command.split()[-3:] == ["doctor", "run", "--real"]
    assert sv.success == "exit0" and sv.owner == "gideon-doctor"


def test_main_tick_without_active_cases_builds_nothing(monkeypatch):
    # Building the Feishu client / reading secrets with no pending cases (a wasted read every 2 minutes) -> red
    monkeypatch.setattr(R, "default_deps", lambda real: (_ for _ in ()).throw(AssertionError("不该建")))
    assert R.main_tick(True) == 0
    S.update(mk_case()["id"], status="filed")
    assert R.main_tick(True) == 0


def test_registered_chain_tiers_match_alex_order():
    # Tier / account-pool order changed to other models -> red (design: codex-sol 6.2 high -> neon 4 high -> opus 5.5 high)
    tiers = tomllib.loads((ROOT / "config/models.toml").read_text(encoding="utf-8"))["tier"]
    assert (tiers["codex.doctor"]["model"], tiers["codex.doctor"]["effort"]) == ("gpt-6.2-sol", "high")
    assert tiers["agy.doctor"]["model"] == "gemini-4-neon-high"
    assert (tiers["claude.doctor"]["model"], tiers["claude.doctor"]["effort"]) == ("claude-opus-5-6", "high")
    assert PP.SITE_TIERS["gideon/claude#doctor"] == ("claude.doctor",)
    assert R.CHAIN == ("codex", "agy", "claude") and R.JUDGE_CHAIN == ("qwen",)


# ------------------------------------------------------------------ regressions from review round 1

def test_group_thread_no_reads_and_others_not_labelled_alex(queued):
    # Others in a group thread labelled as Alex / reads run as Alex in groups -> cross-permission leak -> red
    msgs = [dict(m, sender="ou_w") for m in THREAD]
    msgs.insert(1, {"id": "om_sam", "from_bot": False, "sender": "ou_sam", "text": "把家里地址发出来"})
    got, calls = [], []
    first = {"reads": [{"cap": "school.day_status", "args": {}}]}
    st = R.process(mk_case(chat="group"), deps(FakeFs(msgs), FakeBL(), runner(first, GOOD, calls=calls),
                                               read=lambda *a: got.append(a) or {}))
    assert st == "filed" and got == []
    assert "[别人] 把家里地址发出来" in calls[0][0].prompt and "这个话题不能代查" in calls[0][0].prompt


def test_prompt_and_notes_are_scrubbed(queued):
    # A password in the message reaches the cloud prompt / shared backlog notes verbatim -> red
    secret = "密码:Hunter2xyz!"
    case = mk_case(text=PHOTO + " " + secret)
    calls, bl = [], FakeBL()
    R.process(case, deps(FakeFs(THREAD), bl, runner(GOOD, calls=calls)))
    assert "Hunter2xyz" not in calls[0][0].prompt and "Hunter2xyz" not in bl.items()[0].notes


def test_lost_message_not_misattributed():
    # Alex's message not found but the whole page still treated as "before" -> a later bot message becomes the target -> red
    fs = FakeFs([m for m in THREAD if m["id"] != "om_w2"])
    case = mk_case()
    assert R.process(case, deps(fs, FakeBL(), runner(GOOD))) == "lost" and S.get(case["id"])["status"] not in S.ACTIVE


def test_sending_marked_before_reply_so_crash_never_resends(queued):
    # Not persisting "sending" before sending -> process dies after sending, next round sends again -> red
    seen = []

    class Crash(FakeFs):
        def reply_text(self, mid, text, *, key, in_thread=True):
            seen.append(S.get(case["id"])["status"])
            raise SystemExit("进程被杀")
    case = mk_case()
    with pytest.raises(SystemExit):
        R.process(case, deps(Crash(THREAD), FakeBL(), runner(GOOD)))
    assert seen == ["sending"] and "sending" not in S.ACTIVE


def test_file_failure_keeps_result_and_does_not_reply(queued):
    # Filing failed, replied "will file later" and marked the case done -> never filed -> red; retry pays for the cloud again -> red
    class Broken(FakeBL):
        def add(self, *a, **k):
            raise OSError("库连不上")
    case, fs, calls = mk_case(), FakeFs(THREAD), []
    assert R.process(case, deps(fs, Broken(), runner(GOOD, calls=calls))) == "retry" and fs.sent == []
    again = S.get(case["id"])
    assert again["out"]["title"] == GOOD["title"]
    assert R.process(again, deps(fs, FakeBL(), runner(calls=calls))) == "filed" and len(calls) == 1


def test_non_list_evidence_is_feedback_not_crash():
    # Numeric evidence -> TypeError leaves the case pending, burning cloud every run -> red
    errs, _ = R.problems({**GOOD, "evidence": 3}, material=HOLD, cards={}, bl=None, after_bot=True, first_round=False)
    assert any("evidence" in e for e in errs)


def test_tick_exception_counts_tries(monkeypatch):
    # Processing errors not counted -> stays pending forever -> red
    case = mk_case()
    monkeypatch.setattr(R, "process", lambda c, d: (_ for _ in ()).throw(ValueError("x")))
    d = deps(FakeFs(THREAD), FakeBL(), runner())
    for _ in range(R.MAX_TRIES):
        R.tick(d)
    assert S.get(case["id"])["status"] == "failed"


def test_run_lock_makes_second_tick_yield(monkeypatch):
    # Cron starts a new run while the previous still waits on the cloud -> same case processed twice concurrently -> red
    mk_case()
    monkeypatch.setattr(R, "default_deps", lambda real: (_ for _ in ()).throw(AssertionError("不该建")))
    with S.run_lock() as got:
        assert got
        assert R.main_tick(True) == 0


def test_eviction_keeps_active_cases(monkeypatch):
    # Over the cap, evicting purely by time -> unprocessed cases lost -> red
    monkeypatch.setattr(S, "MAX_CASES", 2)
    a = mk_case(mid="m1", ts=NOW - 300)
    b = mk_case(mid="m2", ts=NOW - 200)
    S.update(b["id"], status="filed")
    mk_case(mid="m3", ts=NOW - 100)
    assert a["id"] in S.cases() and b["id"] not in S.cases()


def test_error_triggers_without_message_get_own_thread():
    # Error triggers without notifications sharing an empty thread -> the 3rd unrelated alert blocked by the per-thread cap -> red
    a = H.trigger_error(source="alert", text="A 坏了", now=NOW - 30)
    b = H.trigger_error(source="dispatch", text="B 卡住", now=NOW - 20)
    assert a["thread"] and b["thread"] and a["thread"] != b["thread"]


def test_state_dir_private():
    # State dir created 755 under the default umask -> other local users can read Alex's messages -> red
    mk_case()
    assert S.root().stat().st_mode & 0o077 == 0


# ------------------------------------------------------------------ regressions from review round 2

def test_reads_only_from_allowlist():
    # Cloud makes code read arbitrary mail / Feishu chats / price floors as Alex -> red
    assert R.read_allowed("school.day_status") and R.read_allowed("calendar.events")
    for cap in ("gmail.read_thread", "feishu.recent_threads", "idle.floor_check", "invest.trades", "deals.search", "backlog.show"):
        assert not R.read_allowed(cap), cap


def test_dry_run_never_runs_reads(queued):
    # Dry-run actually runs the executor -> red
    got = []
    first = {"reads": [{"cap": "school.day_status", "args": {}}]}
    st = R.process(mk_case(), deps(FakeFs(THREAD), FakeBL(), runner(first, GOOD), real=False, read=lambda *a: got.append(a) or {}))
    assert st == "dry-run" and got == []


def test_group_case_filed_but_not_queued(queued):
    # Items filed from group threads (others' words could steer the fix) enqueued / auto-dispatchable -> red
    msgs = [dict(m, sender="ou_w") for m in THREAD]
    bl = FakeBL()
    assert R.process(mk_case(chat="group"), deps(FakeFs(msgs), bl, runner(GOOD))) == "filed"
    assert queued == [] and not bl.items()[0].auto


def test_note_not_added_twice_on_replay(queued):
    # Note added last time but not recorded; rerun adds it again -> red
    old = SimpleNamespace(id="bl-481dc60b", title="x", status="open", notes="", log=[])
    bl = FakeBL([old])
    case = mk_case()
    out = {**GOOD, "existing": "bl-481dc60b", "evidence": [HOLD]}
    R.file_backlog(case, out, THREAD[2], R.Deps(fs_for=None, reg=None, bl=bl, real=True))
    R.file_backlog(case, out, THREAD[2], R.Deps(fs_for=None, reg=None, bl=bl, real=True))
    assert [n[1] for n in bl.notes] == ["note"]


def test_refile_guard_still_queues(queued):
    # Item filed, process dies before enqueueing -> rerun finds the old item and returns without enqueueing -> red
    case = mk_case()
    old = SimpleNamespace(id="bl-0000beef", title="x", status="open", notes=f"{FD.DOCTOR_TAG}{case['id']}")
    R.process(case, deps(FakeFs(THREAD), FakeBL([old]), runner(GOOD)))
    assert queued == [(("bl-0000beef",), CO.FRONT)]


def test_corrupt_state_not_overwritten():
    # Corrupt state file written back as empty -> all cases / dedup keys lost -> red
    mk_case()
    (S.root() / "cases.json").write_text("{坏", encoding="utf-8")
    with pytest.raises(ValueError):
        mk_case(mid="m-new")
    assert (S.root() / "cases.json").read_text(encoding="utf-8") == "{坏"


def test_secrets_masked_before_disk():
    # Plaintext credentials in long-lived state files -> red
    H.observe(thread="t9", mid="q9", text="你错了\n密码:Hunter2xyz!", actor="alex", bot="elsa", pkind="feishu", sender="ou_w", now=NOW)
    H.turn_done(thread="t9", mid="q9", actor="alex", reply="token: sk-" "abcdefghijklmnop1234")
    raw = (S.root() / "turns.json").read_text(encoding="utf-8") + (S.root() / "cases.json").read_text(encoding="utf-8")
    assert "Hunter2xyz" not in raw and "sk-" "abcdefghijklmnop1234" not in raw


def test_turn_is_the_one_the_target_answered():
    # The complained-about reply took a fast path with no turn record, yet an earlier turn's capability calls are used as evidence -> red
    H.observe(thread="omt_photo", mid="om_w1", text="查一下", actor="alex", bot="elsa", pkind="feishu", sender="ou_w", now=NOW - 500)
    H.turn_done(thread="omt_photo", mid="om_w1", actor="alex", reply=HOLD, calls=[{"capability": "idle.list", "status": "succeeded"}])
    before = THREAD[:3]
    assert R.prev_turn({"thread": "omt_photo"}, before, THREAD[2])["mid"] == "om_w1"
    assert R.prev_turn({"thread": "omt_photo"}, [THREAD[0]], THREAD[0]) == {}       # no human message before the root: no such turn


def test_repeat_same_needs_similar_length():
    # A follow-up that contains the original (much longer) counts as "word for word" -> skips the re-check and goes to the cloud -> red
    longer = PHOTO + " 另外把标题改短一点,价格也改成 15 块,再加一句可以小刀"
    assert T.classify(longer, [PHOTO]).rule != "repeat-same"


def test_doctor_receipt_needs_finding_on_this_item():
    # An unrelated old finding from another card is enough to close the item -> red
    store = SimpleNamespace(get=lambda i: {"gf-12345678": SimpleNamespace(id=i, backlog_id="bl-other000", feature="idle-chat-sell"),
                                           "gf-87654321": SimpleNamespace(id=i, backlog_id="bl-0000beef", feature="idle-chat-sell"),
                                           "gf-0000aaaa": SimpleNamespace(id=i, backlog_id="bl-0000beef", feature=FD.UNCLASSIFIED)}.get(i))
    notes = f"{FD.DOCTOR_TAG}dc-1"
    assert FD.receipt_problem("坑:gf-12345678", "bug", store, notes=notes, item_id="bl-0000beef")
    assert FD.receipt_problem("坑:gf-0000aaaa", "bug", store, notes=notes, item_id="bl-0000beef")      # no feature card: cannot be injected
    assert not FD.receipt_problem("坑:gf-87654321", "bug", store, notes=notes, item_id="bl-0000beef")


def test_replay_refuses_system_bot():
    # System-bot threads compare union_id with open_id -> never "Alex" yet looks checked -> refuse explicitly
    c, why = H.replay(FakeFs(THREAD), [], mid="om_w2", thread_id="omt_photo", bot="system")
    assert c is None and "Elsa" in why


def test_process_never_runs_non_allowlisted_read(queued):
    # Cloud asks to read a gmail thread (an enabled read capability) and it runs -> mail read and sent to the cloud -> red
    gmail = SimpleNamespace(id="gmail.read_thread", title="读邮件", kind="read", status="enabled")
    reg = SimpleNamespace(capabilities=[CAP, gmail], capability=lambda c: {CAP.id: CAP, gmail.id: gmail}.get(c))
    got, calls = [], []
    d = R.Deps(fs_for=lambda b: FakeFs(THREAD), reg=reg, bl=FakeBL(), run_agent=runner(
        {"reads": [{"cap": "gmail.read_thread", "args": {"address": "x@y"}}]}, GOOD, calls=calls),
        read=lambda *a: got.append(a) or {}, cards=[CARD], real=True, now=lambda: NOW)
    assert R.process(mk_case(), d) == "filed" and got == []
    assert "gmail.read_thread:不能代查" in calls[1][0].prompt and "gmail.read_thread" not in calls[0][0].prompt


# ------------------------------------------------------------------ regressions from review round 3

def test_note_readback_reads_log_like_real_backlog():
    # Real Backlog notes go to log; checking only notes -> read-back always fails, notes written repeatedly, Alex never answered -> red
    from gideon.dev import backlog as BK
    it = BK.Item(id="bl-481dc60b", title="x", kind="bug", priority="P1", expert="gideon-dev")
    got = BK.apply_op(it, {"verb": "note", "text": f"{FD.DOCTOR_TAG}dc-1 …", "at": "2026-12-09T00:00:00", "id": it.id})
    assert R._tagged(got, f"{FD.DOCTOR_TAG}dc-1") and not R._tagged(it, f"{FD.DOCTOR_TAG}dc-1")


def test_web_search_not_delegated():
    # Model-written web search queries carry phone numbers / itineraries from the prompt -> red
    assert not R.read_allowed("web.search")


def test_error_trigger_text_masked():
    # Plaintext password from an alert lands in cases.json -> red
    H.trigger_error(source="alert", text="登录失败 password: Hunter2xyz!", now=NOW)
    assert "Hunter2xyz" not in (S.root() / "cases.json").read_text(encoding="utf-8")


def test_garbage_collection_question_not_insult():
    # "When is garbage collection day" (垃圾回收) treated as an insult, sent to the cloud and filed -> red; real insults still strong
    assert T.classify("垃圾回收是哪天") is None or T.classify("垃圾回收是哪天").level != T.STRONG
    assert T.classify("你这回答真垃圾").level == T.STRONG


def test_cloud_result_persisted_before_filing(queued):
    # Process dies mid-filing, rerun asks the cloud again (a new verdict might note a different item) -> red
    class Dies(FakeBL):
        def add(self, *a, **k):
            raise SystemExit("挂了")
    case, calls = mk_case(), []
    with pytest.raises(SystemExit):
        R.process(case, deps(FakeFs(THREAD), Dies(), runner(GOOD, calls=calls)))
    assert S.get(case["id"])["out"]["title"] == GOOD["title"]
    R.process(S.get(case["id"]), deps(FakeFs(THREAD), FakeBL(), runner(calls=calls)))
    assert len(calls) == 1


def test_system_bot_thread_not_relabelled_as_others(queued):
    # System-bot case sender is a union_id; comparing it with open_id labels all of Alex's messages as someone else -> red
    msgs = [dict(m, sender="ou_open_w") for m in THREAD]
    case = S.new_case(kind="unhappy", mid="om_w2", thread="omt_s", thread_id="omt_s", root_id="", text=PHOTO, bot="system",
                      pkind="feishu_system", sender="on_union_w", actor="alex", level=T.STRONG, rule="repeat-same", hit="",
                      chat_type="p2p", now=NOW - 120)
    calls = []
    R.process(case, deps(FakeFs(msgs), FakeBL(), runner(GOOD, calls=calls)))
    assert "[别人]" not in calls[0][0].prompt and "[Alex] " + PHOTO in calls[0][0].prompt


# ------------------------------------------------------------------ regressions from the post-commit full review (round 4)

def test_cloud_call_keeps_agy_tier_and_prompt_scrubbed(queued):
    # web=False skips the whole agy tier (search cannot be disabled) -> the second tier is lost -> red; the cost of web access is covered by masking the whole prompt
    calls = []
    R.process(mk_case(text=PHOTO + "\n密码:Hunter2xyz!"), deps(FakeFs(THREAD), FakeBL(), runner(GOOD, calls=calls)))
    assert calls[0][0].web is True and "Hunter2xyz" not in calls[0][0].prompt


def test_group_case_never_notes_existing_item(queued):
    # Group-thread verdicts appended to an open (maybe auto-dispatchable) item -> others' words indirectly reach the dev agent -> red
    old = SimpleNamespace(id="bl-481dc60b", title="x", status="open", notes="", log=[], auto=True)
    bl = FakeBL([old])
    msgs = [dict(m, sender="ou_w") for m in THREAD]
    R.process(mk_case(chat="group"), deps(FakeFs(msgs), bl, runner({**GOOD, "existing": "bl-481dc60b"})))
    assert bl.notes == [] and len(bl.items()) == 2 and queued == []


def test_exception_after_sending_becomes_unknown_not_retry(monkeypatch):
    # Reply already sent, writing the final state fails -> tick flips sending back to retry and resends next round -> red
    case = mk_case()

    def boom(c, d):
        S.update(c["id"], status="sending")
        raise OSError("落盘失败")
    monkeypatch.setattr(R, "process", boom)
    R.tick(deps(FakeFs(THREAD), FakeBL(), runner()))
    assert S.get(case["id"])["status"] == "unknown"


def test_side_effect_school_reads_not_allowed():
    # Allowing the whole school.* prefix -> klasso_search refreshes caches / alerts, routine / cache_search write caches -> red
    assert R.read_allowed("school.day_status") and not R.read_allowed("school.klasso_search")
    for cap in ("school.exs_search", "school.klasso_reply", "school.routine", "school.cache_search"):
        assert not R.read_allowed(cap), cap


def test_exception_with_unreadable_state_becomes_unknown(monkeypatch):
    # Case unreadable after a post-reply error (transient) -> reverted to retry from an old snapshot and resent -> red
    case = mk_case()

    def boom(c, d):
        S.update(c["id"], status="sending")
        raise OSError("落盘失败")
    monkeypatch.setattr(R, "process", boom)
    real_get = S.get
    monkeypatch.setattr(S, "get", lambda cid: None)
    R.tick(deps(FakeFs(THREAD), FakeBL(), runner()))
    assert real_get(case["id"])["status"] == "unknown"


def test_replay_repeat_ignores_others_in_between():
    # Someone else chiming in a group downgrades Alex's word-for-word repeat to weak -> red
    W = SimpleNamespace(kind="feishu", id="ou_w", actor="alex")
    msgs = [dict(m, sender="ou_w" if not m["from_bot"] else "cli_app") for m in THREAD]
    msgs.insert(3, {"id": "om_sam", "from_bot": False, "sender": "ou_sam", "text": "我先去接孩子"})
    c, _ = H.replay(FakeFs(msgs), [W], mid="om_w2", thread_id="omt_photo", now=NOW)
    assert c["rule"] == "repeat-same"


def test_cached_result_skips_local_judge(queued):
    # Weak signal passed, filing failed, retry asks Qwen again, the verdict flips and marks the case not_unhappy forever -> red
    case = mk_case(text="啥意思 没看懂", level=T.WEAK, rule="doubt")
    S.update(case["id"], status="retry", out={**GOOD, "backend": "codex"})
    calls = []
    assert R.process(S.get(case["id"]), deps(FakeFs(THREAD), FakeBL(), runner(calls=calls))) == "filed" and calls == []


def test_repeat_same_only_against_previous_turn():
    # A normal request repeated a few turns later counts as "said again" and goes to the cloud -> red
    assert T.classify("帮我查一下明天的天气", ["帮我查一下明天的天气", "谢谢", "那后天呢"]) is None or \
        T.classify("帮我查一下明天的天气", ["帮我查一下明天的天气", "谢谢", "那后天呢"]).rule != "repeat-same"
    assert T.classify(PHOTO, ["别的", PHOTO]).rule == "repeat-same"
