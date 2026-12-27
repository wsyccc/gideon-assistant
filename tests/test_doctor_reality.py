# -*- coding: utf-8 -*-
"""The correction review reads the actual state before answering (bl-888c1738). Replays dc-00000001 (Strata repair mail): a topic built from the raw Feishu API shape
(rich text with 2 images, confirm card read back flat); the cloud answer is the rewritten draft. Also locks the "original answer / review answer" difference on 11 past reviews."""
from __future__ import annotations

import gzip
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon.coord import ops as CO
from gideon.config import registry
from gideon.connectors import feishu as F
from gideon.doctor import hook as H
from gideon.doctor import reality as RL
from gideon.doctor import restate as Q
from gideon.doctor import run as R
from gideon.doctor import store as S
from gideon.doctor import trigger as T
from services.feishu_bot import cardconfirm as CC
from tests.test_doctor import FakeBL, FakeFs, runner

HISTORY = json.loads((Path(__file__).parent / "data" / "doctor_restate.json").read_text(encoding="utf-8"))
NOW = 1_798_004_200.0
THREAD, ROOT, ASK = "omt_strata", "om_root", "om_ask"
SUBJECT = "ACME - Ceiling Repairs"
BODY = ("Hi Sam,\n\nI'm the owner of unit B999 at Acme Court. The ceiling finish in my primary bedroom is flaking and peeling off. "
        "Could you please arrange an inspection and let me know the next steps for the repair?\n\n"
        "Happy to send photos or provide any further details if that helps.\n\nThank you,\nAlex")
REWRITE = ("现有记录指向天花板缺陷那封通知。下面是可以直接用的草稿。\n\n## 英文草稿\n\nHi Sam,\n\nI’m writing about the ceiling in "
           "the primary bedroom of my unit at Acme Court (Unit B999). The ceiling finish is peeling and flaking off.\n\nCould you "
           "please arrange an inspection and let me know the next steps for the repair? I can send photos if helpful.\n\n"
           "Thank you,\nAlex")


def _raw(mid, mtype, content, bot=False):
    return {"message_id": mid, "msg_type": mtype, "body": {"content": json.dumps(content, ensure_ascii=False)},
            "sender": {"sender_type": "app" if bot else "user", "id": "cli_x" if bot else "ou_w"}, "create_time": "0"}


def _card_raw(title, args, mid="om_card"):
    """Flat card shape as the API reads it back: title + 2-D elements array."""
    return _raw(mid, "interactive", {"title": title, "elements": [
        [{"tag": "text", "text": "1. 发送 Gmail 回信"}, {"tag": "text", "text": "(gmail.send_reply)"}],
        [{"tag": "text", "text": f"{k}:\n{v}"} for k, v in args.items()]]}, bot=True)


ARGS = {"to": "pm@strata.example", "body": BODY, "subject": f"{SUBJECT} - Unit B999 - Peeling Ceiling Plaster"}
STRATA = [F.parse_message(m) for m in (
    _raw(ROOT, "post", {"title": "", "content": [[{"tag": "img", "image_key": "a"}], [{"tag": "img", "image_key": "b"}],
                                                 [{"tag": "text", "text": "帮我给Strata那个邮件发个邮件说主卧天花板掉墙皮"}]]}),
    _raw("om_first", "text", {"text": "英文报修邮件已拟好,里面请物业安排检查主卧天花板"}, bot=True),
    _raw(ASK, "text", {"text": "你再去找找 完事你给我一个发给哪个邮箱发什么内容的草稿"}),
    _card_raw("已取消", ARGS),
)]
ROW = {"mid": ASK, "reply": "回信全文和收件人都在确认卡上。", "path": "held", "calls": [
    {"cap": "gmail.read_thread", "status": "succeeded", "args": "{}",
     "result": json.dumps({"receipt": {"result": {"found": True, "messages": [{"subject": SUBJECT}]}}})}]}
CARD = SimpleNamespace(id="gmail-compose", title="代发邮件", expert="gideon-dev")
MODEL = {"answer": REWRITE, "right": ["收件人认对了"], "missing": [], "reply_ok": False, "cause": "capability_bug",
         "analysis": "模糊指代没有先搜原邮件就挂了确认卡", "evidence": ["英文报修邮件已拟好"], "severity": "P0",
         "title": "代拟物业邮件没带图没接原线程", "fix": "追问也走代发邮件流程", "card": "gmail-compose",
         "existing": "bl-00000001", "reads": []}


def _item(status="blocked", log=(("block:等实测:重发那句", -400),)):   # the fake backlog log uses timestamps; for real ISO see test_live_since
    return SimpleNamespace(id="bl-00000001", title="代发新邮件不先找对象", status=status, notes="", priority="P0",
                           log=[{"at": NOW + o, "text": t} for t, o in log])


class Backlog(FakeBL):
    def transition(self, i, verb, text=""):
        it = super().transition(i, verb, text)
        if verb == "reopen":
            it.status = "open"
        it.log[-1]["at"] = NOW + 60
        return it


@pytest.fixture
def queued(monkeypatch):
    got = []
    monkeypatch.setattr(CO, "queue_add", lambda bl, ids, after="": got.append((tuple(ids), after)) or CO.Enqueued(list(ids), {}))
    return got


def _logs(tmp_path, line=f"x: feishu-bot: {ASK} 选中动作 dialogue"):
    d = tmp_path / "pm2"
    d.mkdir(exist_ok=True)
    (d / "feishu-bot-out__2026-12-23.log.gz").write_bytes(gzip.compress((line + "\n").encode()))
    return d


def _case():
    return S.new_case(kind="unhappy", mid=ASK, thread=ROOT, thread_id=THREAD, root_id=ROOT, bot="elsa", pkind="feishu",
                      sender="ou_w", actor="alex", level=T.STRONG, rule="deny", hit="", chat_type="p2p", now=NOW - 120,
                      text="你再去找找 完事你给我一个发给哪个邮箱发什么内容的草稿")


def _replay(tmp_path, bl, model=MODEL, msgs=STRATA, calls=None):
    with S.txn("turns.json", {}) as data:
        data[ROOT] = [ROW]
    fs = FakeFs(msgs)
    d = R.Deps(fs_for=lambda b: fs, reg=registry(), bl=bl, run_agent=runner(model, model, model, calls=calls), cards=[CARD],
               real=True, now=lambda: NOW, feishu_dir=tmp_path, log_dir=_logs(tmp_path))
    case = _case()
    return R.process(case, d), fs, S.get(case["id"]), d


def test_replay_strata_points_out_real_gaps_and_reopens_live_item(tmp_path, queued):
    # Not reading images / card args / route log, only noting a shipped item, or sending the rewritten draft as is → red
    bl, calls = Backlog([_item()]), []
    st, fs, case, d = _replay(tmp_path, bl, calls=calls)
    assert st == "filed", d.out
    [(_, text, _)] = fs.sent
    for must in ("确认卡没带图", "发了 2 张图", "一张都没有", f"没接原邮件线程「{SUBJECT}」", "dialogue 路由", "bl-00000001",
                 "已经上线", "上线后又错", "修没生效,已经重开", "收件人认对了"):
        assert must in text.replace("，", ","), (must, text)
    assert "Hi Sam" not in text and "I can send photos" not in text and "不换个说法重发" in text
    [(bid, verb, note)] = bl.notes
    assert (bid, verb) == ("bl-00000001", "reopen") and "Failed again after release" in note and "确认卡没带图" in note
    assert queued == [(("bl-00000001",), CO.FRONT)] and case["backlog_action"] == "reopened" and case["result"]["restated"]
    [(task, _)] = calls                       # passes first time: ⛔ sent back for the model to rephrase
    assert "Alex 在这个话题里发了 2 张图" in task.prompt and "路由:dialogue" in task.prompt and "已上线" in task.prompt


def test_replay_after_crash_does_not_reopen_twice(tmp_path, queued):
    # Rerun after dying post-reopen: recognised by this case's mark, ⛔ reopen / note again
    bl = Backlog([_item()])
    _, _, case, d = _replay(tmp_path, bl)
    out = case["out"]
    bid, action = R.file_backlog(case, out, STRATA[1], d)
    assert (bid, action) == ("bl-00000001", "reopened") and len(bl.notes) == 1 and out["live_at"]


@pytest.mark.parametrize("item,action,says", [
    (_item("open", ()), "note", "还没上线"),
    (_item("doing"), "note", "它还开着"),                       # already being fixed: ⛔ flipping back to open interrupts others
    (_item("done", (("done", -900),)), "reopen", "已经重开"),
])
def test_existing_item_note_or_reopen_by_live_state(tmp_path, queued, item, action, says):
    bl = Backlog([item])
    st, fs, _, d = _replay(tmp_path, bl)
    assert st == "filed", d.out
    assert bl.notes[0][1] == action and says in fs.sent[0][1]


def test_restated_answer_without_any_difference_is_sent_back(tmp_path, queued):
    # Restated but can't say what differs → sent back; never can → not sent (⛔ sending the original again)
    plain = [F.parse_message(_raw("om_first", "text", {"text": BODY}, bot=True)), STRATA[2],
             F.parse_message(_raw("om_b2", "text", {"text": "好,先放着"}, bot=True))]
    model = dict(MODEL, right=[], evidence=["flaking and peeling off"], existing="")
    st, fs, case, _ = _replay(tmp_path, Backlog(), model=model, msgs=plain)
    assert st == "retry" and fs.sent == [] and "rewrote the original draft" in case["log"][-1]["text"]


@pytest.mark.parametrize("row", HISTORY, ids=[r["id"] for r in HISTORY])
def test_history_restatement_lock(row):
    # 11 real reviews: only dc-00000001 rewrote the original; threshold looser → misses it, tighter → real new content swallowed → red
    assert bool(Q.restates(row["answer"], row["originals"], row["asked"])) == row["restated"]
    assert row["restated"] == (row["id"] == "dc-00000001")


def test_same_words_with_new_fact_is_not_restating():
    old = "这张卡的年费是 95 美元,开卡奖励 6 万分,三个月内刷满 4000 美元。"
    assert Q.restates("年费是 95 美元,开卡奖励 6 万分,三个月内刷满 4000 美元。", [old])
    assert not Q.restates("年费是 95 美元,开卡奖励 6 万分,三个月内刷满 5000 美元。", [old])
    assert not Q.restates("Hi Sam,\n\nThe ceiling repair for unit B1234 is urgent.\nThanks,\nAlex", [BODY])


def test_card_parse_reads_back_real_pending_card():
    # Card layout change makes args unparseable → the review can't see "no attachment on the card" → red
    args = dict(ARGS, attachments="x.jpg,y.jpg", in_reply_to="<a@b.c>")
    card = CC.pending_card(registry(), {"items": [{"cap": "gmail.send_reply", "args": args}], "pid": "pc-1"}, key="k")
    flat = F.card_text(card).replace("**", "")
    [got] = RL.parse_card("待确认:发送 Gmail 回信\n" + flat.split("\n", 1)[1], registry())
    assert got["args"]["to"] == ARGS["to"] and got["args"]["in_reply_to"] == "<a@b.c>" and got["args"]["body"] == BODY
    assert RL._count(got["args"]["attachments"]) == 2 and got["status"].startswith("还挂着")
    assert RL.parse_card("普通回复 (gmail.send_reply)", registry()) == []


def test_mail_card_tail_is_not_read_into_the_body():
    # Mail card (bl-0387daee: buttons 「确认发送 / 不发」, the no-expiry line, attachment names) ⛔ glued into the last argument
    card = CC.pending_card(registry(), {"items": [{"cap": "gmail.send_reply", "args": dict(ARGS)}], "pid": "pc-1",
                                        "preview": [{"name": "photo-1.jpg"}], "mail": {"requester": "alex"}}, key="k")
    flat = F.card_text(card).replace("**", "")
    [got] = RL.parse_card("待确认:发送 Gmail 回信\n" + flat.split("\n", 1)[1], registry())
    assert got["args"]["body"] == BODY and list(got["args"]) == list(ARGS)


def test_live_pending_entry_wins_and_complete_card_has_no_gap(tmp_path):
    # Use pending.json's original args when present; all images and the original thread → ⛔ invent any gap
    done = dict(ARGS, attachments="x.jpg,y.jpg", in_reply_to="<a@b.c>", body="Hi Sam,\nplease see the two photos.\nAlex")
    (tmp_path / "pending.json").write_text(json.dumps({ROOT: {"card_mid": "om_card", "items": [
        {"cap": "gmail.send_reply", "args": done}]}}), encoding="utf-8")
    seen = RL.gather({"mid": ASK, "thread": ROOT, "sender": "ou_w"}, STRATA, [ROW], registry(), feishu_dir=tmp_path,
                     log_dir=_logs(tmp_path))
    facts = "\n".join(seen.facts)
    assert seen.images == 2 and seen.gaps == [] and "还挂着" in facts and "<a@b.c>" in facts


def test_live_since_iso_log_and_reopen():
    # Self-heal auto-reopen counted as a failure reopen → wrong-after-go-live missed; failure reopen not clearing the live mark → "修没生效" before the fix is done → red
    def it(*texts):
        return SimpleNamespace(log=[{"at": f"2026-12-23T0{i}:00:00+00:00", "text": t} for i, t in enumerate(texts)])
    end = RL._ts("2026-12-23T09:00:00+00:00")
    assert RL.live_since(it("start", "block:等实测:看一眼", "reopen:dispatch 自愈:再派一轮"), end)
    assert not RL.live_since(it("block:等实测:看一眼", "reopen:Alex 验收失败"), end)
    assert not RL.live_since(it("block:需要 Alex 登录"), end)
    assert not RL.live_since(it("start", "done"), RL._ts("2026-12-23T00:30:00+00:00"))


def test_turn_records_route_and_held_write():
    # Route / pending args not recorded → unreadable to the review once the card is cancelled → red
    H.turn_done(thread="t-held", mid="q", actor="alex", reply="见卡", path="held", actions=("dialogue",),
                held=[{"cap": "gmail.send_reply", "args": {"to": "a@b.co", "body": "x" * 5000}}],
                calls=[{"capability": "gmail.read_thread", "status": "succeeded", "args": {},
                        "result": {"pad": "y" * 900, "subject": SUBJECT}}])
    [row] = S.turns("t-held")
    assert row["actions"] == ["dialogue"] and row["held"][0]["args"]["to"] == "a@b.co"
    assert len(row["held"][0]["args"]["body"]) == S.TEXT_CAP and row["calls"][0]["subjects"] == [SUBJECT]


def test_parse_message_counts_images_only_when_present():
    assert STRATA[0]["images"] == 2 and "images" not in STRATA[1]
    assert F.parse_message(_raw("m", "image", {"image_key": "k"}))["images"] == 1


def test_gaps_do_not_invent_problems(tmp_path):
    # Complaint screenshots after the card counted as missing attachments, a new mail with another subject reported as "not threaded", "photos attached" read as an offer → false positives → red
    later = STRATA[3:] + [dict(STRATA[2], id="om_shot", images=3)]
    args = dict(ARGS, subject="Parking pass renewal", body="Hi Sam,\nI've attached the photos.\nAlex")
    msgs = STRATA[:3] + [F.parse_message(_card_raw("已取消", args)), *later[1:]]
    seen = RL.gather({"mid": ASK, "thread": ROOT, "sender": "ou_w"}, msgs, [ROW], registry(), feishu_dir=tmp_path)
    assert seen.images == 2 and not any("线程" in g or "再发照片" in g for g in seen.gaps)
    assert RL.offers_photos("Happy to send photos or provide details.") and not RL.offers_photos("I've attached the photos.")


def _gather(msgs, tmp_path, **kw):
    return RL.gather({"mid": ASK, "thread": ROOT, "sender": "ou_w"}, msgs, [ROW], registry(), feishu_dir=tmp_path, **kw)


def test_only_the_complained_matter_is_compared(tmp_path):
    # Another mail after Alex's next message, or images the previous one took, counted in; a replaced old card still "runs on confirm" → red
    other = F.parse_message(_card_raw("待确认:发送 Gmail 回信", dict(ARGS, to="other@x.example"), mid="om_other"))
    seen = _gather(STRATA + [dict(STRATA[2], id="om_next"), other], tmp_path)
    assert not any("other@x.example" in f for f in seen.facts) and seen.images == 2
    sent = F.parse_message(_card_raw("✅ 已完成", dict(ARGS, attachments="2 张图片"), mid="om_sent"))
    assert _gather([STRATA[0], sent, *STRATA[1:]], tmp_path).images == 0
    (tmp_path / "pending.json").write_text("{}", encoding="utf-8")
    stale = F.parse_message(_card_raw("待确认:发送 Gmail 回信", ARGS))
    seen = _gather(STRATA[:3] + [stale], tmp_path)
    assert any("点了不会执行" in g for g in seen.gaps) and not any("先别点确认" in g for g in seen.gaps)


def test_card_facts_keep_newlines_for_masking(tmp_path):
    # Args JSON-encoded before masking → a code on the line after its label is missed and goes into the cloud prompt → red
    args = dict(ARGS, body="Your verification code:\n482913\nAlex")
    seen = _gather(STRATA[:3] + [F.parse_message(_card_raw("已取消", args))], tmp_path)
    assert "482913" not in R.safe("\n".join(seen.facts))


def test_swapped_conclusion_and_junk_lines_are_not_accepted():
    # A correction with the same words but roles swapped dropped as a restatement; a whole draft / copied gaps stuffed into right / missing → red
    assert not Q.restates("费用由物业承担,业主不承担。", ["费用由业主承担,物业不承担。"])
    data = dict(MODEL, answer="", missing=[REWRITE, "确认卡没带图", "收件地址没核实过"], right=["请把原邮件发给我看一下"])
    errs, out = R.problems(data, material="英文报修邮件已拟好", cards={}, bl=None, after_bot=False, first_round=False,
                           real_state=RL.Reality(gaps=["确认卡没带图:你在这个话题发了 2 张图"]))
    assert out["missing"] == ["收件地址没核实过"] and out["right"] == [] and errs == []


def test_note_live_mark_and_nested_post_images():
    it = SimpleNamespace(log=[{"at": 1.0, "text": "note:等实测:看一眼(代码已上线)"}])
    assert RL.live_since(it, 2.0) == 1.0
    nested = {"zh_cn": {"title": "", "content": [[{"tag": "img", "image_key": "a"}]]}}
    assert F.parse_message(_raw("m", "post", nested))["images"] == 1


def test_round_bound_cards_unreadable_pending_and_parens(tmp_path):
    # An earlier other mail's card applied to this complaint / broken pending.json read as card dead / "(example.com)" in the body cutting later args → red
    old = F.parse_message(_card_raw("已取消", dict(ARGS, to="old@x.example"), mid="om_old"))
    msgs = [STRATA[0], old, dict(STRATA[2], id="om_mid", text="另一件事"), STRATA[1], STRATA[2]]
    assert not any("old@x.example" in f for f in _gather(msgs, tmp_path).facts)
    (tmp_path / "pending.json").write_text("{坏", encoding="utf-8")
    live = F.parse_message(_card_raw("待确认:发送 Gmail 回信", ARGS))
    assert any("先别点确认" in g for g in _gather(STRATA[:3] + [live], tmp_path).gaps)
    args = dict(ARGS, body="see portal (example.com)\nThanks", in_reply_to="<a@b.c>")
    [got] = RL.parse_card(F.parse_message(_card_raw("已取消", args))["text"], registry())
    assert got["args"]["in_reply_to"] == "<a@b.c>"


def test_new_version_after_complaint_is_not_called_ineffective(tmp_path, queued):
    # Another version shipped between the complaint and the review, yet reopen and say "修没生效" → red
    bl = Backlog([_item(log=(("block:等实测:看", -400), ("start", -60), ("block:等实测:新版", -30)))])
    st, fs, _, d = _replay(tmp_path, bl)
    assert st == "filed", d.out
    assert bl.notes[0][1] == "note" and "又上线了一版" in fs.sent[0][1] and "那版没生效" in fs.sent[0][1]
    assert "修没生效" not in bl.notes[0][2][:60]


def test_single_digit_correction_and_new_recipient_are_new():
    assert not Q.restates("这个活动每个账户限购 3 张,过期作废。", ["这个活动每个账户限购 2 张,过期作废。"])
    assert not Q.restates("收件人应是 other@strata.example。\n\n" + BODY, [BODY])


def test_system_bot_reads_its_own_pending_dir(tmp_path, monkeypatch):
    got = []
    monkeypatch.setattr(RL, "gather", lambda *a, **kw: got.append(kw["feishu_dir"]) or RL.Reality())
    d = R.Deps(fs_for=lambda b: None, reg=registry(), bl=None, run_agent=runner(), feishu_dir=tmp_path, now=lambda: NOW)
    R.consult({"id": "dc-s", "bot": "system", "text": "x", "thread": "t"}, [], [], {}, d)
    assert got == [tmp_path / "system"]


# ------------------------------------------------------------------ dc-54331dc7: false "wrong after go-live", the review saw empty recipients

BAD_AT, LIVE_AT = NOW - 3000, NOW - 1000


def _rich(mid, *rows, at=None, bot=True):
    """Rich text as the API reads it back: one list per paragraph, mail addresses as separate `a` elements (sent as Markdown, Feishu auto-links them)."""
    m = _raw(mid, "post", {"title": "", "content": [list(r) for r in rows]}, bot=bot)
    return {**m, "create_time": str(int(at * 1000))} if at else m


def _t(text):
    return {"tag": "text", "text": text}


def _a(addr):
    return {"tag": "a", "href": addr, "text": addr}


OLD_REVIEW = _rich("om_review", [_t("🩺 纠错复核\n"), _t("列出的收件人是 Sam("), _a("pm@strata.example"), _t(")。")],
                   [_t("收件人 "), _a("pm@strata.example")], [_t("Hi Sam,")], [_t("I can send photos if helpful.")], at=BAD_AT)
GOOD_CARD = _card_raw("待确认:发送 Gmail 回信", dict(ARGS, in_reply_to="<a@b.c>", attachments="2 张图片",
                                        body="Hi Sam,\nI have attached two photos of the ceiling.\nAlex"), mid="om_good")
AGAIN = [F.parse_message(m) for m in (
    _raw(ROOT, "post", {"title": "", "content": [[{"tag": "img", "image_key": "a"}], [{"tag": "img", "image_key": "b"}],
                                                 [_t("帮我给Strata那个邮件发个邮件")]]}),
)] + [F.parse_message(OLD_REVIEW), STRATA[2], F.parse_message(GOOD_CARD)]
LATER = dict(MODEL, answer="原通知是从 noreply@strata.example 发出的。", right=[], missing=["上一条复核没给可复制的收件人"],
             evidence=["列出的收件人是 Sam"])


def test_parse_message_keeps_links_and_paragraphs():
    # Only text elements taken → addresses vanish (「Sam()」), paragraphs run together → red
    got = F.parse_message(OLD_REVIEW)["text"]
    assert "Sam(pm@strata.example)" in got and "收件人 pm@strata.example\nHi Sam,\nI can send photos" in got, got
    code = _rich("m", [{"tag": "md", "text": "**粗**"}], [{"tag": "code_block", "text": "x = 1"}], [{"tag": "at", "user_id": "u"}])
    assert F.parse_message(code)["text"] == "**粗**\nx = 1"


def test_reply_readback_with_email_is_filed_not_unknown():
    # A reply with an address loses the link on readback → "body mismatch" recorded unknown (dc-54331dc7) → red
    text = "🩺 纠错复核\n通知是从 noreply@strata.example 发出的。\n\n## 还缺的\n- 收件人"
    back = F.parse_message(_rich("om_r", [_t("🩺 纠错复核\n"), _t("通知是从 "), _a("noreply@strata.example"), _t(" 发出的。")],
                                 [_t("还缺的")], [_t("- "), _t("收件人")]))
    fs = SimpleNamespace(reply_text=lambda *a, **kw: {"message_id": "om_r"}, get_message=lambda mid: back)
    d = R.Deps(fs_for=lambda b: fs, reg=registry())
    assert R.reply(_case(), text, d) == "om_r"


@pytest.mark.parametrize("live,verb", [(LIVE_AT, "note"), (BAD_AT - 500, "reopen")], ids=["发于上线前", "发于上线后"])
def test_reopen_needs_a_bad_reply_made_after_the_fix_went_live(tmp_path, queued, live, verb):
    # Go-live judged at Alex's complaint time → an old reply sent before go-live counts as "修没生效" and reopens the just-fixed item (dc-54331dc7) → red
    bl = Backlog([_item("done", (("done", live - NOW),))])
    st, fs, _, d = _replay(tmp_path, bl, model=LATER, msgs=AGAIN)
    assert st == "filed", d.out
    said = fs.sent[0][1]
    assert bl.notes[0][1] == verb, said
    if verb == "note":
        assert "上线之前发的" in said and "修没生效" not in said and "还没上线" not in said and queued == []
    else:
        assert "已经重开" in said and queued


def test_consult_sees_what_the_bot_did_after_this_sentence(tmp_path, queued):
    # Only the complained-about turn's records given, this turn's mail search / read receipts invisible; a pending card read as "not a draft" → red
    calls = []
    with S.txn("turns.json", {}) as data:
        data[ROOT] = [{"mid": ASK, "path": "mail-compose", "reply": "已发出确认卡", "calls": [
            {"cap": "gmail.read_thread", "status": "succeeded", "args": "{}", "result": "原信发件人 noreply@strata.example"}]}]
    d = R.Deps(fs_for=lambda b: None, reg=registry(), bl=None, run_agent=runner(LATER, calls=calls), feishu_dir=tmp_path,
               now=lambda: NOW)
    out, why = R.consult(_case(), AGAIN[:2], AGAIN[3:], AGAIN[1], d, AGAIN)
    assert out, why
    prompt = calls[0][0].prompt
    after = prompt.split("【Alex 这句之后那一轮")[1].split("【实况")[0]
    assert "gmail.read_thread" in after and "原信发件人 noreply@strata.example" in after
    assert "现在什么都没做" in prompt and "Sam(pm@strata.example)" in prompt


@pytest.mark.parametrize("status", ["done", "open"])
def test_right_answer_after_complaint_never_reopens(tmp_path, queued, status):
    # "The one above was already right" and "fix didn't take, reopened" appear together (dc-54331dc7 live replay) → red
    log = (("done", BAD_AT - 500 - NOW),)
    bl = Backlog([_item(status, log)])
    st, fs, _, d = _replay(tmp_path, bl, model=dict(LATER, reply_ok=True), msgs=AGAIN)
    assert st == "filed", d.out
    said = fs.sent[0][1]
    assert "已经答对了" in said and "不算修没生效" in said and "修没生效,已经重开" not in said and "说明修没生效" not in said
    assert bl.notes[0][1] == "note" and queued == []


@pytest.mark.parametrize("wrapped", [True, False], ids=["agent", "mail-compose"])
def test_turn_keeps_where_each_address_came_from(wrapped):
    # Receipts keep only the first few hundred chars → "address from body or sender" is cut off and the review can't say the source → red
    pad = ["x" * 80] * 8
    search = {"terms": pad, "candidates": [{"to": "pm@strata.example", "via": "body", "sender": "noreply@strata.example"}]}
    thread = {"found": True, "style": pad, "messages": [{"from": "noreply@strata.example", "alex": False},
                                                         {"from": "me@x.example", "alex": True}]}
    wrap = (lambda r: {"status": "succeeded", "receipt": {"status": "succeeded", "result": r}}) if wrapped else (lambda r: r)
    H.turn_done(thread="t-mail", mid="q", actor="alex", reply="见卡", calls=[
        {"capability": "gmail.search", "status": "succeeded", "args": {}, "result": wrap(search)},
        {"capability": "gmail.read_thread", "status": "succeeded", "args": {}, "result": wrap(thread)}])
    shown = R._turn_text(S.turns("t-mail")[0])
    assert "pm@strata.example = 原信正文里写明的联系邮箱(来信发件人 noreply@strata.example)" in shown, shown
    assert "原信发件人 noreply@strata.example" in shown and "me@x.example" not in shown


# ------------------------------------------------------------------ re-review round 1


def test_receipt_body_is_masked_before_it_is_serialized():
    # The whole receipt JSON-encoded before masking → newlines escaped, 「验证码:\n482913」 missed, stored in plaintext and sent to cloud → red
    body = {"messages": [{"from": "a@b.co", "text": "Your verification code:\n482913\nAlex"}]}
    H.turn_done(thread="t-code", mid="q", actor="alex", reply="见卡", calls=[
        {"capability": "gmail.read_thread", "status": "succeeded", "args": {"note": "Your verification code:\n482913"},
         "result": body}])
    assert "482913" not in json.dumps(S.turns("t-code"), ensure_ascii=False)


@pytest.mark.parametrize("log,bad_at,verb", [
    ((("done", -5000), ("start", -2000), ("done", -1000)), BAD_AT, "note"),        # a new version after the failure: no evidence against it
    ((("done", -5000),), BAD_AT, "reopen"),
], ids=["shipped_again_after_error", "already_latest_at_error"])
def test_latest_version_must_be_the_one_that_failed(tmp_path, log, bad_at, verb):
    bl = Backlog([_item("done", log)])
    out = dict(MODEL, gaps=[], bad_at=bad_at, existing="bl-00000001")
    d = R.Deps(fs_for=lambda b: None, reg=registry(), bl=bl, now=lambda: NOW, real=True)
    _, action = R.file_backlog(dict(_case(), severity="P2"), out, {}, d)
    assert action == {"note": "noted", "reopen": "reopened"}[verb], out


def test_bad_at_is_when_the_bad_output_was_sent_and_survives_resume(tmp_path, queued):
    # With gaps the complaint time is used → an old cancelled card from before go-live reopens the item; resume doesn't read Feishu, time not persisted → complaint time again on retry → red
    card = {**_card_raw("已取消", ARGS), "create_time": str(int(BAD_AT * 1000))}
    msgs = STRATA[:3] + [F.parse_message(card)]
    bl = Backlog([_item("done", (("done", LIVE_AT - NOW),))])
    st, fs, case, d = _replay(tmp_path, bl, msgs=msgs)
    assert st == "filed", d.out
    assert case["out"]["bad_at"] == BAD_AT and bl.notes[0][1] == "note" and "上线之前发的" in fs.sent[0][1]


def test_later_round_reply_does_not_count_as_answering_this_one(tmp_path):
    # Alex said something else and the bot answered that, yet reply_ok applies → a real regression isn't reopened → red
    other = [dict(STRATA[2], id="om_next", text="今天天气"), dict(STRATA[1], id="om_weather", text="晴")]
    d = R.Deps(fs_for=lambda b: None, reg=registry(), bl=None, run_agent=runner(dict(LATER, reply_ok=True)),
               feishu_dir=tmp_path, now=lambda: NOW)
    out, why = R.consult(_case(), AGAIN[:2], other, AGAIN[1], d, AGAIN[:3] + other)
    assert out and not out["reply_ok"], (out, why)


def test_reply_to_address_is_not_called_the_sender_and_all_candidates_kept():
    cands = [{"to": f"a{i}@x.example", "via": "from", "sender": "n@x.example"} for i in range(4)]
    got = S.mail_proof({"candidates": cands})
    assert len(got) == 4 and "发件或回信地址" in got[3]


# ------------------------------------------------------------------ re-review round 2


def test_successful_mail_receipt_body_is_never_stored():
    # A one-time login link in the mail body isn't caught by masking → the whole receipt stored and sent to cloud → red
    body = {"found": True, "complete": True, "messages": [{"from": "a@b.co", "text": "Log in: https://x.example/m/9f3kQz7"}]}
    H.turn_done(thread="t-link", mid="q", actor="alex", reply="见卡", calls=[
        {"capability": "gmail.read_thread", "status": "succeeded", "args": {}, "result": body},
        {"capability": "gmail.read_thread", "status": "failed", "args": {}, "result": "Gmail 连不上"}])
    ok, bad = S.turns("t-link")[0]["calls"]
    assert "9f3kQz7" not in json.dumps(ok, ensure_ascii=False) and "读到原信" in ok["proof"][0]
    assert bad["result"] == "Gmail 连不上"


def test_later_done_note_of_the_same_version_is_not_a_new_deploy():
    # A done added after 「等实测」 counted as another version → an error in between counts as "before go-live", no reopen → red
    def it(*texts):
        return SimpleNamespace(log=[{"at": float(i + 1), "text": t} for i, t in enumerate(texts)])
    assert RL.live_since(it("block:等实测:看", "done"), 9.0) == 1.0
    assert RL.live_since(it("block:等实测:看", "start", "done"), 9.0) == 3.0


def test_defective_card_from_a_version_deployed_after_complaint_reopens(tmp_path, queued):
    # New version shipped after the complaint, a later card still lacks images, time clipped to complaint time → treated as "new version unverified", only a note → red
    bl = Backlog([_item(log=(("block:等实测:看", -400), ("start", -90), ("block:等实测:新版", -60)))])
    d = R.Deps(fs_for=lambda b: None, reg=registry(), bl=bl, now=lambda: NOW, real=True)
    out = dict(MODEL, gaps=["确认卡没带图"], bad_at=NOW - 30, existing="bl-00000001")
    _, action = R.file_backlog(_case(), out, {}, d)
    assert action == "reopened", out


def test_round_is_bounded_by_alexs_next_line_and_ignores_reviews():
    # A group member's interjection cuts the turn and the correction review counts as "the bot answered" → red
    friend = {"id": "a", "from_bot": False, "sender": "ou_friend", "text": "+1"}
    review = {"id": "b", "from_bot": True, "text": "🩺 纠错复核\n…"}
    real = {"id": "c", "from_bot": True, "text": "这是卡"}
    mine = {"id": "d", "from_bot": False, "sender": "ou_w", "text": "另一件事"}
    later = {"id": "e", "from_bot": True, "text": "晴"}
    assert R._this_round([friend, review, real, mine, later], "ou_w") == [real]
    assert R._this_round([friend, real], "") == []


def test_parse_message_reads_language_layer_post():
    m = _raw("m", "post", {"zh_cn": {"title": "标题", "content": [[_t("发给 "), _a("pm@strata.example")]]}})
    assert F.parse_message(m)["text"] == "标题\n发给 pm@strata.example"


def test_new_mail_cards_are_checked_like_reply_cards():
    # Red check: only gmail.send_reply recognised → new-mail cards skipped; 「2 个」 read as 1; without a button line 「📎 file name」 glued into the last argument
    text = ("待确认:发送邮件\n**接这条线程** 「x」\n1. 发送邮件(gmail.send)\n收件人:\na@x.com\n主题:\nRe: x\n正文:\nhi\n"
            "附件:\n2 个\n📎 a.pdf\n📎 b.pdf")
    [got] = RL.parse_card(text, registry())
    assert got["args"]["attachments"] == "2 个" and RL._count(got["args"]["attachments"]) == 2
    assert got["args"]["in_reply_to"] and "📎" not in "".join(got["args"].values())
    [bare] = RL.parse_card("待确认:发送邮件\n1. 发送邮件(gmail.send)\n收件人:\na@x.com\n正文:\nhi", registry())
    msgs = [{"id": "om_a", "from_bot": False, "images": 2, "text": "发邮件"},
            {"id": "om_c", "from_bot": True, "text": "待确认:发送邮件\n1. 发送邮件(gmail.send)\n收件人:\na@x.com\n正文:\nhi"}]
    found = RL.gather({"mid": "om_a"}, msgs, [], registry())
    assert "in_reply_to" not in bare["args"] and any("没带图" in g for g in found.gaps)
