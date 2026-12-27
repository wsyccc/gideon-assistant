# -*- coding: utf-8 -*-
"""Send/receive facts before doctor concludes / never ask them to redo / the posting and correction entry (bl-0e88280d).
Replay of a case: the Elsa app reading the message gets 230002, the system bot's dir has the pending entry, one log line carries the bot tag and one doesn't."""
from __future__ import annotations

import gzip
import json
import sqlite3
from types import SimpleNamespace

import pytest

from gideon.core import store as CS
from gideon.doctor import advice as A
from gideon.doctor import cli as CLI
from gideon.doctor import facts as FX
from gideon.doctor import family as FM
from gideon.doctor import reality as RL
from gideon.doctor import run as R
from gideon.doctor import say as SAY
from gideon.doctor import store as S
from gideon.doctor import trigger as T

MID, TID = "om_x100b00000000000000000000000000a1", "omt_00000000000000a1"
CARD_MID, DOC_MID = "om_x100b00000000000000000000000000a2", "om_x100b00000000000000000000000000a3"
APP = {"elsa": "cli_elsa", "system": "cli_system"}
ASK = "我要在 marketplace 上帮我卖掉这把椅子 很新没有用过几次 卖 40 加币 可以吧 可折叠 头枕处可以伸缩"
ARGS = {"name": "折叠椅", "price": "40", "currency": "CAD"}
THREAD = [
    {"id": MID, "from_bot": False, "sender": "ou_w", "text": ASK, "images": 4, "ts": "1798262407210"},
    {"id": CARD_MID, "from_bot": True, "sender": APP["system"], "text": "待确认:登记一件闲置物品", "ts": "1798262537038"},
    {"id": DOC_MID, "from_bot": True, "sender": APP["system"], "text": "🩺 纠错复核 / 上面那张确认卡先别点", "ts": "1798262971460"},
]
NOTIN = "GET /im/v1/messages failed: code=230002 Bot/User can NOT be out of the chat."
# advice of the kind doctor actually sent once
BAD_ADVICE = "最快的办法:把这 4 张照片和这句话原样发到 Elsa 私聊,Elsa 会直接出 Marketplace 草稿给你看。"


class Fs:
    def __init__(self, bot, *, member=True, thread=THREAD):
        self.app_id, self.member, self.thread, self.sent, self.echo = APP[bot], member, list(thread), [], None

    def get_message_raw(self, mid):
        if not self.member:
            raise RuntimeError(NOTIN)
        return {"message_id": mid, "chat_id": "oc_1", "thread_id": TID}

    def thread_messages(self, tid, limit=40):
        if not self.member:
            raise RuntimeError(NOTIN)
        return list(self.thread)

    def get_message(self, mid):
        if mid == "om_sent":
            return {"id": mid, "text": self.echo if self.echo is not None else self.sent[-1][1]}
        return next((m for m in self.thread if m["id"] == mid), None)

    def reply_text(self, mid, text, *, key, in_thread=True):
        self.sent.append((mid, text, key))
        return {"message_id": "om_sent"}


def _dirs(tmp_path, *, receiver="system"):
    """receiver = which bot's dir the event record lands in; cards are always sent by the system bot (counter-case: Elsa receives, system sends the card)."""
    st = tmp_path / "feishu"
    (st / "system").mkdir(parents=True)
    mine = st / "system" if receiver == "system" else st
    for d in (st, st / "system"):
        (d / "seen.json").write_text(json.dumps([MID] if d == mine else []))
        (d / "pending.json").write_text("{}")
    entry = {"src": MID, "items": [{"cap": "idle.register", "args": ARGS}], "pid": "pc-1", "card_mid": CARD_MID}
    (mine / "pending.json").write_text(json.dumps({MID: entry}))
    logs = tmp_path / "pm2"
    logs.mkdir()
    (logs / "feishu-bot-out.log").write_text(
        f"2026-12-26T05:20:35: feishu-bot: {MID} 选中动作 dialogue\n"
        f"2026-12-26T05:22:19: feishu-bot[{receiver}]: {MID} → replied-pending\n")
    return st, logs


def _turn():
    S.user_said(MID, MID, ASK, now=1.0)
    S.bot_replied(MID, MID, reply="结论:登记已提交", actions=("dialogue",), path="held",
                  held=[{"cap": "idle.register", "args": ARGS}])


def _bots(**kw):
    got = {"elsa": Fs("elsa", member=False), "system": Fs("system"), **kw}
    return got.__getitem__


def _db(tmp_path, rows):
    db = tmp_path / "r.db"
    con = sqlite3.connect(db)
    con.execute("create table receipts (request_id text, capability text, status text, updated_at text)")
    con.executemany("insert into receipts values (?,?,?,?)", rows)
    con.commit()
    con.close()
    return db


# ------------------------------------------------------------------ send / receive facts

def test_replay_shampoo_chair(tmp_path):
    # acceptance replay: receiver / topic messages / route log / pending / missed branch, any one not assembled → red
    st, logs = _dirs(tmp_path)
    _turn()
    f = FX.collect(MID, fs_for=_bots(), feishu_dir=st, log_dir=logs, db=_db(tmp_path, []))
    assert f.receiver == ["system"] and "代卖分路漏接" in f.missed and "idle.register" in f.missed
    text = f.text()
    for want in ("哪个机器人收到这句:Gideon 系统机器人", "Elsa 应用不在这个会话(230002)", "4 张图", "提问人 → Gideon 系统机器人 收",
                 "Gideon 系统机器人 发出", "选中动作 dialogue", "→ replied-pending", "还挂着,没执行", "本机执行库里没有对得上的回执"):
        assert want in text, want


def test_card_sender_never_decides_receiver(tmp_path):
    # Elsa receives, system bot sends the card: inferring the receiver from the card sender → red
    st, logs = _dirs(tmp_path, receiver="elsa")
    f = FX.collect(MID, fs_for=_bots(elsa=Fs("elsa"), system=Fs("system", member=False)), feishu_dir=st, log_dir=logs,
                   msgs=THREAD)
    assert f.receiver == ["elsa"] and "Gideon 系统机器人 发出" in f.text()


def test_no_event_record_and_both_readable_is_unknown():
    # both apps in the group can read it, no receipt record at all: guessing one (e.g. by who sent the reply) → red
    f = FX.collect(MID, fs_for=_bots(elsa=Fs("elsa")), feishu_dir=None, log_dir=None)
    assert f.receiver == [] and "哪个机器人收到这句:判不出" in f.text() and "读不到日志" in f.text()
    assert "本机读不到机器人状态" in f.text() and "挂起记录读不到" in f.text()


def test_membership_alone_decides_when_no_record():
    f = FX.collect(MID, fs_for=_bots(), feishu_dir=None, log_dir=None)
    assert f.receiver == ["system"] and "只有它在这个会话里" in f.why


def test_listener_log_beats_seen_and_ignored_group_does_not_count(tmp_path):
    st, _ = _dirs(tmp_path)                       # seen is recorded on the system side
    can = {"elsa": True, "system": True}
    seen = {"elsa": False, "system": True}
    line = [f"x: feishu-bot[elsa]: {MID} → replied"]
    assert FX.received_by(MID, can=can, seen=seen, lines=line, feishu_dir=st)[0] == ["elsa"]
    dropped = [f"x: feishu-bot[elsa]: {MID} → ignored-group"]
    assert FX.received_by(MID, can=can, seen=seen, lines=dropped, feishu_dir=st)[0] == ["system"]


def test_receipt_and_done_card_are_reported(tmp_path):
    st, logs = _dirs(tmp_path)
    (st / "system" / "cards_done.json").write_text(json.dumps({"pc-1": "done"}))
    rid = CS.confirm_request_id(MID, "idle.register", ARGS)
    text = FX.collect(MID, fs_for=_bots(), feishu_dir=st, log_dir=logs,
                      db=_db(tmp_path, [(rid, "idle.register", "succeeded", "t")])).text()
    assert "已处理(done)" in text and "回执 idle.register:succeeded(t)" in text


def test_receipt_found_from_turn_after_card_left_pending(tmp_path):
    # once the card is handled it's gone from pending: match receipts by the args recorded that turn; failing to → red
    st, logs = _dirs(tmp_path)
    (st / "system" / "pending.json").write_text("{}")
    _turn()
    rid = CS.confirm_request_id(MID, "idle.register", ARGS)
    text = FX.collect(MID, fs_for=_bots(), feishu_dir=st, log_dir=logs,
                      db=_db(tmp_path, [(rid, "idle.register", "unknown", "t")])).text()
    assert "回执 idle.register:unknown" in text
    assert "读不到执行库" in FX.collect(MID, fs_for=_bots(), feishu_dir=st, log_dir=logs, db=tmp_path / "no.db").text()


def test_group_dossier_has_no_private_parts(tmp_path):
    st, logs = _dirs(tmp_path)
    _turn()
    text = FX.collect(MID, fs_for=_bots(), feishu_dir=st, log_dir=logs, private=False).text()
    assert "挂起与回执" not in text and "处理记录" not in text and "折叠椅" not in text


def test_sell_miss_only_when_route_known_and_not_sell():
    msg = {"images": 4, "text": ASK}
    assert FX._sell_missed(msg, {"actions": ["idle_start"]}, [], "") == ""
    assert FX._sell_missed(msg, {}, ["idle-sell"], "") == ""
    assert FX._sell_missed(msg, {}, [], "") == ""                          # route unreadable: ⛔ guess
    assert FX._sell_missed(msg, {}, ["superseded"], "") == "" and FX._sell_missed(msg, {}, ["dup"], "") == ""
    assert FX._sell_missed({"images": 0, "text": ASK}, {"actions": ["dialogue"]}, [], "") == ""
    assert "漏接" in FX._sell_missed(msg, {}, [], "dialogue")


def test_rotated_logs_are_read_and_secrets_masked(tmp_path):
    d = tmp_path / "pm2"
    d.mkdir()
    (d / "feishu-bot-out__2026.log.gz").write_bytes(gzip.compress(f"a {MID} old line\n".encode()))
    (d / "feishu-bot-error.log").write_text(f"b {MID} token=sk-abcdefghijklmnopqrstuvwxyz012345\n")
    assert len(FX.log_lines(d, {MID})) == 2
    assert "sk-abcdefghij" not in FX.collect(MID, fs_for=_bots(), feishu_dir=None, log_dir=d).text()


def test_route_log_parsed_with_and_without_bot_tag(tmp_path):
    for i, head in enumerate(("feishu-bot:", "feishu-bot[system]:")):
        d = tmp_path / str(i)
        d.mkdir()
        (d / "feishu-bot-out.log").write_text(f"t: {head} {MID} 选中动作 dialogue\n")
        assert RL.route_from_log(d, MID) == "dialogue"


def test_args_masked_before_json_and_receipt_keyed_on_raw_args(tmp_path):
    # ① json first then mask: a verification code after a newline leaks into the prompt → red; ② recomputing the idempotency key from the masked / stringified summary: receipt not matched → red
    st, logs = _dirs(tmp_path)
    args = {"body": "Your verification code is:\n483920", "price": 40}
    entry = {"src": MID, "items": [{"cap": "idle.register", "args": args}], "pid": "pc-1", "card_mid": CARD_MID}
    (st / "system" / "pending.json").write_text(json.dumps({MID: entry}))
    assert "483920" not in FX.collect(MID, fs_for=_bots(), feishu_dir=st, log_dir=logs).text()
    (st / "system" / "pending.json").write_text("{}")
    S.bot_replied(MID, MID, reply="x", held=[{"cap": "idle.register", "args": args}])
    rid = CS.confirm_request_id(MID, "idle.register", args)
    db = _db(tmp_path, [(rid, "idle.register", "succeeded", "t")])
    assert "回执 idle.register:succeeded" in FX.collect(MID, fs_for=_bots(), feishu_dir=st, log_dir=logs, db=db).text()


def test_old_turn_without_key_never_claims_not_executed(tmp_path):
    st, logs = _dirs(tmp_path)
    (st / "system" / "pending.json").write_text("{}")
    with S.txn("turns.json", {}) as data:
        data[MID] = [{"mid": MID, "held": [{"cap": "idle.register", "args": ARGS}]}]
    text = FX.collect(MID, fs_for=_bots(), feishu_dir=st, log_dir=logs, db=_db(tmp_path, [])).text()
    assert "认不出执行过没有" in text and "没有对得上的回执" not in text


def test_miss_found_on_earlier_turn_when_complaint_is_short(tmp_path):
    # only comparing the "wrong" message (no images) → the turn that went wrong is missed, red
    st, logs = _dirs(tmp_path)
    _turn()
    later = {"id": "om_no", "from_bot": False, "sender": "ou_w", "text": "不对", "ts": "1798263000000"}
    f = FX.collect("om_no", fs_for=_bots(), feishu_dir=st, log_dir=logs, msgs=[*THREAD, later])
    assert MID in f.missed and "代卖分路漏接" in f.missed


def test_ignored_group_beats_seen_record(tmp_path):
    st, _ = _dirs(tmp_path)
    lines = [f"x: feishu-bot[system]: {MID} → ignored-group"]
    got, _why = FX.received_by(MID, can={"elsa": True, "system": True}, seen={"elsa": False, "system": True},
                               lines=lines, feishu_dir=st)
    assert got == []


def test_long_report_keeps_writes_and_says_it_was_cut(tmp_path, monkeypatch):
    # assembling topic before receipts and hard-cutting from the tail → receipts gone and the cut invisible, red
    st, logs = _dirs(tmp_path)
    many = [{**THREAD[1], "id": f"om_{i}", "text": "长" * 300} for i in range(60)]
    monkeypatch.setattr(FX, "TEXT_CAP", 1500)
    text = FX.collect(MID, fs_for=_bots(), feishu_dir=st, log_dir=logs, msgs=[THREAD[0], *many]).text()
    assert "还挂着,没执行" in text and text.endswith(FX.CUT_NOTE) and len(text) <= FX.TEXT_CAP


def test_asked_message_older_than_thread_page_is_read_by_id(tmp_path):
    st, logs = _dirs(tmp_path)
    f = FX.collect(MID, fs_for=_bots(), feishu_dir=st, log_dir=logs, msgs=[THREAD[1]])
    assert f.thread[0]["id"] == MID and "代卖分路漏接" in f.missed          # no handling record: route taken from the log line
    assert f"({MID})" in f.text()


def test_group_message_membership_is_not_receipt():
    # a group message that only @s someone else, ignore log rotated away: treating it as sent to Elsa just because Elsa is in the group → red
    class Group(Fs):
        def get_message_raw(self, mid):
            return {**super().get_message_raw(mid), "mentions": [{"id": "ou_other"}]}

    f = FX.collect(MID, fs_for=_bots(elsa=Group("elsa"), system=Fs("system", member=False)), feishu_dir=None, log_dir=None)
    assert f.receiver == []

    class Topic(Fs):
        def chat_mode(self, chat_id):
            return "group"

    f = FX.collect(MID, fs_for=_bots(elsa=Topic("elsa"), system=Fs("system", member=False)), feishu_dir=None, log_dir=None)
    assert f.receiver == []


def test_thread_line_agrees_with_header_on_ignored_group(tmp_path):
    st, logs = _dirs(tmp_path)
    (logs / "feishu-bot-out.log").write_text(f"x: feishu-bot[system]: {MID} → ignored-group\n")
    (st / "system" / "pending.json").write_text("{}")
    text = FX.collect(MID, fs_for=_bots(), feishu_dir=st, log_dir=logs).text()
    assert "提问人 → 没有收件记录" in text


def test_old_rows_noted_even_when_others_have_keys(tmp_path):
    st, logs = _dirs(tmp_path)
    with S.txn("turns.json", {}) as data:
        data[MID] = [{"mid": MID, "held": [{"cap": "a.old", "args": {}}]}]
    text = FX.collect(MID, fs_for=_bots(), feishu_dir=st, log_dir=logs, db=_db(tmp_path, [])).text()
    assert "回执 a.old:这条旧记录没记幂等键" in text and "回执 idle.register" in text


def test_model_down_placeholder_is_not_a_route():
    assert FX._sell_missed({"images": 4, "text": ASK}, {}, ["superseded"], "-(模型不可用,降级)") == ""


# ------------------------------------------------------------------ into doctor's prompt

def test_consult_prompt_carries_dossier(tmp_path):
    # the cloud gets no send/receive facts (can only guess who it was sent to) → red
    st, logs = _dirs(tmp_path)
    seen = []

    def run(task, chain=()):
        seen.append(task.prompt)
        return SimpleNamespace(ok=False, data=None, backend="", summary=lambda: "x")

    case = S.new_case(kind="unhappy", mid=MID, thread=MID, thread_id=TID, text="不对", bot="system", actor="alex",
                      chat_type="p2p", level=T.STRONG, rule="deny", now=1798262900.0)
    reg = SimpleNamespace(capabilities=[], capability=lambda c: None)
    deps = R.Deps(fs_for=_bots(), reg=reg, run_agent=run, real=False, feishu_dir=st, log_dir=logs, now=lambda: 1798262999.0)
    R.consult(case, THREAD[:1], THREAD[1:], THREAD[1], deps, THREAD)
    assert "哪个机器人收到这句:Gideon 系统机器人" in seen[0] and "选中动作 dialogue" in seen[0]


# ------------------------------------------------------------------ never ask them to redo

@pytest.mark.parametrize("text", [
    BAD_ADVICE, "你去 Elsa 私聊发一下就行", "请把图重新发一次", "再试一次应该就好了", "到系统机器人那边再说",
    "照片重新上传后再点", "改到 Elsa 里发", "请把照片再发给我", "把原话再发一下", "不用等\uff0c重试就行", "别急\uff01你重新发送就好",
    "请再发一下照片", "麻烦再传照片"])
def test_redo_advice_detected(text):
    # REDO_RE recognizes one fewer way of "telling them to do it" → the matching case is red
    assert A.unverified_redo(text)


@pytest.mark.parametrize("text", [
    "上面那张确认卡先别点", "不用再发一次", "别重发,我在查", "机器人把同一张卡重发了两遍",
    "你这条发到了「Gideon 系统」这个机器人", "系统会自动重试", "已建单 bl-12345678 去修",
    "机器人重新发送了确认卡"])
def test_statements_and_negations_pass(text):
    # treating damage control / negation / statement as telling them to redo (whole sentence swallowed) → red
    assert A.unverified_redo(text) == ""


def test_drop_redo_keeps_the_rest():
    assert A.drop_redo(f"卡先别点。{BAD_ADVICE}") == "卡先别点。"
    assert A.drop_redo(f"## 怎么办\n- {BAD_ADVICE}") == ""
    # full-width sentence punctuation not recognized → the whole paragraph is dropped together, red
    assert A.drop_redo("卡先别点\uff01你重新发一次\uff1b我在查\uff1f") == "卡先别点\uff01我在查\uff1f"


def test_problems_strips_redo_from_reply_and_render_never_says_retry():
    data = {"answer": f"上面那张确认卡先别点,它写错了价钱。{BAD_ADVICE}", "right": [], "missing": ["请重新发一次照片", "照片没存下来"],
            "cause": "capability_bug", "severity": "P1", "title": "带图代卖漏接要修", "fix": "系统机器人接代卖分路",
            "analysis": f"这句落到了普通对话。{BAD_ADVICE}", "evidence": ["落到了普通对话"]}
    errs, out = R.problems(data, material="落到了普通对话", cards={}, bl=None, after_bot=False, first_round=True)
    assert not errs and out["answer"] == "上面那张确认卡先别点,它写错了价钱。" and out["missing"] == ["照片没存下来"]
    assert "Elsa" not in out["analysis"]
    said = R.render({**out, "newer": True, "live_at": None}, "bl-12345678", "noted")
    assert "再试" not in said and "还没核实" in said and "初步判断" in said


def test_family_answer_with_redo_rejected():
    assert "重做" in FM.problems("你重新发一次就好", question="q", status=None, day=None, today=None, basis=True)


# ------------------------------------------------------------------ posting / correction entry

def _deps(tmp_path):
    st, logs = _dirs(tmp_path)
    bots = _bots()
    return R.Deps(fs_for=bots, reg=None, feishu_dir=st, log_dir=logs), bots


def test_post_replies_through_receiving_bot_once(tmp_path):
    deps, bots = _deps(tmp_path)
    words = "那张确认卡先别点,已建单 bl-00000018。"
    rc, line = SAY.post(MID, words, deps)
    assert rc == 0 and "dry-run" in line and not bots("system").sent
    assert SAY.post(MID, words, deps, real=True)[0] == 0
    assert len(bots("system").sent) == 1 and bots("system").sent[0][1].startswith("🩺 纠错复核\n")
    rc, line = SAY.post(MID, words, deps, real=True)
    assert rc == 1 and "never resend" in line and len(bots("system").sent) == 1


def test_post_correction_only_on_doctor_message_and_logs_case(tmp_path):
    deps, bots = _deps(tmp_path)
    case = S.new_case(kind="unhappy", mid=MID, thread=MID)
    S.update(case["id"], reply_mid=DOC_MID)
    assert SAY.post(MID, "上一条的结论作废。", deps, corrects=CARD_MID, real=True)[0] == 1
    rc, _ = SAY.post(MID, "上一条让你换地方发的办法没复核过,别照做。", deps, corrects=DOC_MID, real=True)
    assert rc == 0 and bots("system").sent[0][1].startswith("🩺 纠错更正\n")
    assert any("corrected" in e["text"] for e in S.get(case["id"])["log"])


def test_post_refuses_redo_advice_and_unknown_receiver(tmp_path):
    deps, bots = _deps(tmp_path)
    rc, line = SAY.post(MID, BAD_ADVICE, deps, real=True)
    assert rc == 1 and "asks them to redo" in line and not bots("system").sent
    assert SAY.post(MID, "  ", deps)[0] == 1
    blind = R.Deps(fs_for=_bots(elsa=Fs("elsa")), reg=None)
    rc, line = SAY.post(MID, "卡先别点。", blind, real=True)
    assert rc == 1 and "cannot tell" in line
    assert SAY.post(MID, "卡先别点。", blind, bot="system")[0] == 0


def test_post_readback_mismatch_is_unknown_and_not_resent(tmp_path):
    deps, bots = _deps(tmp_path)
    bots("system").echo = "别的内容"
    rc, line = SAY.post(MID, "卡先别点。", deps, real=True)
    assert rc == 1 and "outcome unknown" in line
    assert SAY.post(MID, "卡先别点。", deps, real=True)[0] == 1 and len(bots("system").sent) == 1


def test_post_correction_checks_author_and_finds_older_message(tmp_path):
    deps, bots = _deps(tmp_path)
    fs = bots("system")
    other = {"id": "om_other", "from_bot": True, "sender": "cli_someone", "text": "🩺 纠错复核 / 别的应用", "ts": "1"}
    fs.thread = [THREAD[0], other]                       # doctor's message is already beyond the latest few dozen
    assert SAY.post(MID, "更正一下。", deps, corrects="om_other")[0] == 1
    fs.get_message = lambda mid: next((m for m in THREAD if m["id"] == mid), None)
    assert SAY.post(MID, "更正一下。", deps, corrects=DOC_MID)[0] == 0


def test_post_definite_rejection_can_be_retried(tmp_path):
    deps, bots = _deps(tmp_path)
    fs = bots("system")
    real_reply = fs.reply_text

    def rejected(*a, **k):
        e = RuntimeError("code=230002")
        e.api = True
        raise e

    fs.reply_text = rejected
    rc, line = SAY.post(MID, "卡先别点。", deps, real=True)
    assert rc == 1 and "not sent" in line
    fs.reply_text = real_reply
    assert SAY.post(MID, "卡先别点。", deps, real=True)[0] == 0
    rc, line = SAY.post(MID, "卡先别点。", deps, bot="elsa", real=True)
    assert rc == 1 and "never reply with another bot" in line
    blind = R.Deps(fs_for=_bots(), reg=None)
    rc, line = SAY.post(MID, "卡先别点。", R.Deps(fs_for=_bots(elsa=Fs("elsa", member=False), system=Fs("system", member=False)),
                                             reg=None), bot="elsa")
    assert rc == 1 and "not in the chat of this message" in line and blind


def test_readonly_deps_has_no_store():
    d = R.readonly_deps()
    assert d.bl is None and d.read is None and d.feishu_dir and d.log_dir


def test_cli_facts_and_post(tmp_path, monkeypatch, capsys):
    deps, _ = _deps(tmp_path)
    monkeypatch.setattr(R, "readonly_deps", lambda: deps)
    monkeypatch.setattr(R, "default_deps", lambda real: pytest.fail("read-only commands ⛔ open a writable execution DB / backlog DB"))
    assert CLI.main(["facts", "--mid", MID]) == 0
    assert "哪个机器人收到这句:Gideon 系统机器人" in capsys.readouterr().out
    assert CLI.main(["post", "--mid", MID, "--text", "卡先别点。"]) == 0
    assert "[dry-run]" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        CLI.main(["post", "--mid", MID])
