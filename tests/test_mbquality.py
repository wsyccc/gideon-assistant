# -*- coding: utf-8 -*-
"""Mistake book quality overhaul (bl-b1c0c5b2): trainability criteria, correction-chain replay, good-example checks, main-session entry, privacy re-check, cleaning existing records.

The replayed topics are shaped after three kinds of real correction (card offer, points promo, class holidays); the content is fake.
"""
from __future__ import annotations

import io
import json
import re
import stat
import sys

import pytest

from gideon.agents import mbcli as CL
from gideon.agents import mbmask as MK
from gideon.agents import mbquality as MQ
from gideon.agents import mistakebook as MB
from gideon.agents.base import AgentResult, Attempt
from gideon.dev import cli as DC

T0 = 1_800_000_000.0


@pytest.fixture
def mb(tmp_path, monkeypatch):
    p = tmp_path / "mb" / "samples.jsonl"
    monkeypatch.setenv(MB.PATH_ENV, str(p))
    monkeypatch.delenv(MB.OFF_ENV, raising=False)
    return p


def msg(i, who, text):
    return {"id": i, "from_bot": who == "bot", "text": text}


def view(rec_id):
    return next(v for v in MQ.views() if v["id"] == rec_id)


def bucket(rec_id):
    return MQ.classify(view(rec_id))[0]


def no_names(_text):
    return []


# ---------------------------------------------------------------- three replayed cases

HILTON_Q = "希尔顿商业卡我开了,现在的开卡任务是什么?"
HILTON_B1 = "Hilton 现在有 3 个相关 offer:买分加赠、入住加赠、订房八折。"
HILTON_U2 = "我是说我开的那张商业信用卡的开卡奖励"
HILTON_B2 = "Hilton 现在有 5 个相关 offer:买分加赠、转分加赠、入住加赠、订房八折、消费返券。"
HILTON_U3 = "不对,你没看我问的是开卡任务"
HILTON_B3 = "你那张商业卡的开卡任务是:半年内消费满 8000 美元,奖励 15 万分。"


def test_hilton_correction_chain_keeps_previous_answer_as_wrong_and_voids_earlier_candidate(mb):
    # Red if: the wrong answer is still stored empty / the right answer takes this turn's new reply directly / a second correction doesn't void the previous candidate and that turn's good example
    good = MB.maybe_sample_positive(seed_key="x", rate=1.0, source="gateway.agent", answer=HILTON_B2, now=T0,
                                    messages=[{"role": "user", "content": HILTON_U2}], meta={"message_id": "om_u2"})
    r1 = MQ.record_correction(thread="om_root", mid="om_u2", pushback=HILTON_U2, candidate=HILTON_B2, why="repeat", now=T0 + 1,
                              history=[msg("om_root", "user", HILTON_Q), msg("om_b1", "bot", HILTON_B1)])
    v = view(r1["id"])
    assert (v["question"], v["wrong"], v["right"]) == (HILTON_Q, HILTON_B1, HILTON_B2)
    assert v["meta"]["thread"] == "om_root" and bucket(r1["id"]) == MQ.PENDING
    assert bucket(good["id"]) == MQ.EXCLUDED                        # this turn's reply is only a candidate, never a good example

    history = [msg("om_root", "user", HILTON_Q), msg("om_b1", "bot", HILTON_B1),
               msg("om_u2", "user", HILTON_U2), msg("om_b2", "bot", HILTON_B2)]
    r2 = MQ.record_correction(thread="om_root", mid="om_u3", pushback=HILTON_U3, candidate=HILTON_B3, history=history, now=T0 + 2,
                              reply_mid="om_b3")
    assert view(r2["id"])["wrong"] == HILTON_B2 and HILTON_U2 in view(r2["id"])["question"]
    assert view(r1["id"])["voided"] and [c["id"] for c in MB.review_candidates()] == [r2["id"]]

    history += [msg("om_u3", "user", HILTON_U3), msg("om_b3", "bot", HILTON_B3)]
    assert MQ.confirm_reply(thread="om_root", mid="om_u4", text="好的 对了", history=history, now=T0 + 3) == [r2["id"]]
    assert bucket(r2["id"]) == MQ.TRAINABLE and bucket(r1["id"]) == MQ.PENDING


UA_NOTICE = "撸毛:1 条新帖,UA 开卡最高 90k,另有 24k。"
UA_U1 = "不对啊,我在官网看到最高 80k,那 24k 是怎么操作的?"
UA_B1 = "库里没核到 90k 和 24k,正在实时查。"
UA_U2 = "你应该真的去看看官网的 offer 再说"
UA_B2 = "官网现在是 70k 加 10k;24k 是论坛说的联名加赠,官网页面上没有。"


def test_ua_notification_is_not_a_model_mistake_and_doctor_closure_confirms(mb):
    # Red if: the notification body is taken as the model's wrong answer / the second correction doesn't void the first candidate / doctor's "already right" doesn't promote it
    r1 = MQ.record_correction(thread="om_n", mid="om_u1", pushback=UA_U1, candidate=UA_B1, now=T0,
                              history=[msg("om_n", "bot", UA_NOTICE)])
    assert view(r1["id"])["wrong"] == "" and view(r1["id"])["question"] == UA_U1 and bucket(r1["id"]) == MQ.PENDING
    history = [msg("om_n", "bot", UA_NOTICE), msg("om_u1", "user", UA_U1), msg("om_b1", "bot", UA_B1)]
    r2 = MQ.record_correction(thread="om_n", mid="om_u2", pushback=UA_U2, candidate=UA_B2, history=history, now=T0 + 1)
    assert view(r2["id"])["wrong"] == UA_B1 and view(r1["id"])["voided"]
    cases = {"dc-1": {"status": "filed", "mid": "om_u2", "result": {"reply_ok": True, "cause": "no_thinking"}}}
    assert MQ.sync_doctor(cases) == {"confirmed": 1, "excluded": 0}
    assert view(r2["id"])["confirmed_by"] == "doctor" and bucket(r2["id"]) == MQ.TRAINABLE
    assert MQ.sync_doctor(cases) == {"confirmed": 0, "excluded": 0}


def test_doctor_capability_bug_is_not_collected(mb):
    # Red if: a sample whose root cause is a code / capability problem goes into training
    r = MQ.record_correction(thread="om_c", mid="om_u1", pushback="不对", candidate="改过的回答内容在这里", now=T0,
                             history=[msg("om_c", "user", "撤掉那两条"), msg("om_b", "bot", "撤不了,没有单号")])
    MQ.sync_doctor({"d": {"status": "filed", "mid": "om_u1", "result": {"cause": "capability_bug"}}})
    assert bucket(r["id"]) == MQ.EXCLUDED


def test_ballet_holiday_thread_replay(mb):
    # Red if: after another correction in the same topic, the earlier approved answer / spot-checked good example stays trainable
    q, b1 = "芭蕾课圣诞节不放假吗?看看舞蹈学校的邮件", "我现在访问不了邮箱,没法确认哪几天停课。"
    b2 = "舞蹈学校只发过感恩节停课通知,圣诞假还没通知,日历照排。"
    r1 = MQ.record_correction(thread="om_l", mid="om_u2", pushback="你应该去读邮件啊", candidate=b2, now=T0,
                              history=[msg("om_l", "user", q), msg("om_b1", "bot", b1)])
    MQ.add_event("confirm", [r1["id"]], by="owner", now=T0 + 1)
    assert bucket(r1["id"]) == MQ.TRAINABLE
    good = MB.maybe_sample_positive(seed_key="y", rate=1.0, source="gateway.agent", answer=b2, now=T0 + 2,
                                    messages=[{"role": "user", "content": q}], meta={"message_id": "om_other"})
    MQ.add_event("audit_ok", [good["id"]], now=T0 + 3)
    assert bucket(good["id"]) == MQ.GOOD
    history = [msg("om_l", "user", q), msg("om_b1", "bot", b1), msg("om_u2", "user", "你应该去读邮件啊"), msg("om_b2", "bot", b2)]
    MQ.record_correction(thread="om_l", mid="om_u3", pushback="还是不对,十二月二十六是节假日", candidate="我再核一下停课通知。",
                         history=history, now=T0 + 4)
    assert bucket(r1["id"]) == MQ.PENDING and bucket(good["id"]) == MQ.EXCLUDED


def test_approval_needs_to_follow_the_candidate_itself(mb):
    # Red if: after other talk following the candidate, one 「对了」 still promotes the old candidate / 「好」「做」 count as approval
    r = MQ.record_correction(thread="om_t", mid="om_u2", pushback="不对", candidate="停课到一月三日。", now=T0, reply_mid="om_b2",
                             history=[msg("om_t", "user", "停课到哪天"), msg("om_b1", "bot", "不停课。")])
    later = [msg("om_u2", "user", "不对"), msg("om_b2", "bot", "停课到一月三日。"), msg("om_u3", "user", "那钢琴呢"),
             msg("om_b3", "bot", "钢琴照常。")]
    assert MQ.confirm_reply(thread="om_t", mid="om_u4", text="对了", history=later) == []
    for word in ("好", "做", "好的谢谢", "对了 那钢琴呢"):
        assert MQ.confirm_reply(thread="om_t", mid="om_u4", text=word, history=later[:2]) == []
    pushed = later[:2]
    other = [*pushed, msg("om_n", "bot", "另一条通知")]                      # the bot sent something else after the candidate: 「对了」 is about that
    assert MQ.confirm_reply(thread="om_t", mid="om_u4", text="对了", history=other) == []
    assert MQ.confirm_reply(thread="om_t", mid="om_u4", text="对了", history=pushed, aimed="om_b1") == []
    assert not view(r["id"])["confirmed_by"]
    assert MQ.confirm_reply(thread="om_t", mid="om_u4", text="对了", history=other, aimed="om_b2") == [r["id"]]


# ---------------------------------------------------------------- bucketing

def test_format_only_infra_and_old_template_are_counted_separately(mb):
    # Red if: layout rewrites / queue timeouts go into trainable mistakes; old three-part or broken "right answers" get exported
    base = dict(messages=[{"role": "user", "content": "今天有什么课"}], question="今天有什么课", now=T0)
    f = MB.record_sample(signal=MB.SIGNAL_EXIT_GATE, source="feishu_bot.plainout", qwen_output="结论:钢琴课。",
                         final_answer="今天是钢琴课。", **base)
    same = MB.record_sample(signal=MB.SIGNAL_PUSHBACK, source="feishu_bot.escalate", qwen_output="结论: 钢琴课四点。",
                            final_answer="## 钢琴课四点", answer_by="owner", **base)
    infra = MB.record_sample(signal=MB.SIGNAL_BG_DEGRADED, source="runner:gmail-watch", qwen_output="",
                             final_answer="云端结果", reason="qwen failed: 503", **base)
    slow = MB.record_sample(signal=MB.SIGNAL_TOOL_LOOP, source="gateway.agent", qwen_output="只查到一半", reason="deadline", **base)
    old = MB.record_sample(signal=MB.SIGNAL_PUSHBACK, source="feishu_bot.escalate", qwen_output="没有课。",
                           final_answer="结论:钢琴课。\n发生了什么:四点。", answer_by="owner", **base)
    cut = MB.record_sample(signal=MB.SIGNAL_PUSHBACK, source="feishu_bot.escalate", qwen_output="没有。",
                           final_answer="明细在 ;新增 12 条", answer_by="owner", **base)
    assert [bucket(r["id"]) for r in (f, same, infra, slow, old, cut)] == [
        MQ.FORMAT, MQ.FORMAT, MQ.INFRA, MQ.INFRA, MQ.EXCLUDED, MQ.EXCLUDED]
    st = MB.stats()
    assert st["buckets"][MQ.FORMAT] == 2 and st["buckets"][MQ.INFRA] == 2 and st["buckets"][MQ.TRAINABLE] == 0


def test_draft_that_asks_for_a_typed_go_ahead_is_never_a_good_example(mb):
    # Red if: reply drafts of the "nod and I'll send" kind land in good examples (at write time or in existing data)
    draft = "给老师的回信拟好了:\nHi, we can do Friday at 4.\n你点头我就发。"
    assert MB.maybe_sample_positive(seed_key="m", rate=1.0, source="runner:elsa-mail-draft", answer=draft,
                                    messages=[{"role": "user", "content": "回一下"}]) is None
    assert not mb.exists()
    old = MB.record_sample(signal=MB.SIGNAL_POSITIVE, source="gateway.agent", qwen_output=draft, final_answer=draft,
                           messages=[{"role": "user", "content": "回一下"}], now=T0)
    MQ.add_event("audit_ok", [old["id"]])
    assert MQ.classify(view(old["id"])) == (MQ.EXCLUDED, "asks the user to type a confirmation (confirmation goes through button cards only)")


def test_draft_confirmed_and_sent_promotes_the_new_draft(mb):
    # Red if: an edited draft stays a candidate after being confirmed and sent
    r = MB.record_sample(signal=MB.SIGNAL_DRAFT_EDITED, source="feishu_bot.gmail.send_reply", qwen_output="Hi, ok.",
                         final_answer="Hi there, Friday at four works for us, thank you!", now=T0,
                         messages=[{"role": "assistant", "content": "Hi, ok."}, {"role": "user", "content": "客气一点"}],
                         meta={"message_id": "om_edit"})
    body = "Hi there, Friday at four works for us, thank you!"
    assert MQ.confirm_sent(body, src="om_other") == [] and MQ.confirm_sent(body, src="") == []   # the same words sent elsewhere ⛔ count
    assert MQ.confirm_sent(body, src="om_edit") == [r["id"]]
    assert bucket(r["id"]) == MQ.TRAINABLE and "客气一点" in view(r["id"])["question"]


def test_legacy_pushback_row_gets_question_and_wrong_answer_from_stored_prompt(mb):
    # Red if: old records (wrong answer empty) can't be split into question / wrong answer, or the system prompt tail is taken as the question
    ctx = ("守则\n\n【话题上下文】\n【最近发言】\n<PERSON>: 报销完要不要重订?\nGideon: 请说明你想继续哪一步。\n再说一句。"
           "\n\n【<PERSON> 的最新一句】\n你听不懂吗\n\n【系统提示】别照抄")
    r = MB.record_sample(signal=MB.SIGNAL_PUSHBACK, source="feishu_bot.escalate", final_answer="新回答", now=T0,
                         messages=[{"role": "user", "content": ctx}])
    v = view(r["id"])
    assert v["question"] == "报销完要不要重订?" and v["wrong"] == "请说明你想继续哪一步。\n再说一句。"
    assert bucket(r["id"]) == MQ.PENDING                       # nobody confirmed the new answer


# ---------------------------------------------------------------- privacy

def test_third_party_names_ips_and_school_are_masked_consistently(mb):
    # Red if: teacher / contact names, LAN IPs, school class stored in plaintext, or one person gets two placeholders; relying only on actors.toml
    raw = ("Hi Robin,\nRobin Park <robin@example.org> 说改到周五。给 Robin 回一下。王老师也在 Div. 4,"
           "Maple Grove Elementary School,服务器 10.0.3.7 和 10.100.2.3。\nThanks,\nJamie")
    r = MB.record_sample(signal=MB.SIGNAL_FEISHU_FLAG, source="t", messages=[{"role": "user", "content": raw}],
                         qwen_output="Robin 没回", now=T0)
    text = r["messages"][0]["content"]
    for bad in ("Robin", "Park", "王老师", "Jamie", "10.0.3", "10.100", "Maple Grove", "Div. 4"):
        assert bad not in text + r["qwen_output"], bad
    assert r["qwen_output"].split()[0] in text and "<SCHOOL>" in text and "<IP_1>" in text and "<IP_2>" in text
    assert len(set(re.findall(r"<PERSON_\d+>", text))) == 3          # Robin / Robin Park are one, plus 王老师 and Jamie
    assert "王" not in text and "<PERSON" in text
    # names learned from strong evidence (title / teacher) are masked later even when bare
    later = MB.record_sample(signal=MB.SIGNAL_FEISHU_FLAG, source="t", messages=[{"role": "user", "content": "Robin 呢"}], now=T0)
    assert "Robin" not in later["messages"][0]["content"]
    assert stat.S_IMODE(MB.names_path().stat().st_mode) == 0o600
    assert MK.residue("买 Amex Hilton 卡,问 Costco 的价,于是关于老师节") == []
    assert "school" in MK.residue("去查EXS门户")                  # recognised even with Chinese right next to it
    esc = MB.redact_value({"tool": '{"text": "Hi Robin,\\nThank you,\\nRobin"}'})["tool"]     # escaped newlines inside tool results
    assert "Robin" not in esc
    assert MK.find_names("Dear Night owls, the night is young") == []
    t = "Dana Cole <dana@example.org> 说可以,周五 Dana 到"                 # only the full name recognised; a lone given name must be masked too, same number
    assert MK.Mask().scan(t).apply(t) == "<PERSON_1> <dana@example.org> 说可以,周五 <PERSON_1> 到"


def test_shop_senders_are_not_learned_as_people(mb):
    # Red if: a marketing mail's merchant name enters the list and brands in later deal samples are all masked
    raw = ("From: Uber Eats <ubereats@uber.com>\nLenovo Deals <deals@lenovo.com>\nRewards <rewards@bank.com>\n"
           "Mary Chan <mchan@example.org> 说可以。帮 Rakuten 返现。\nThanks,\nThe Expedia Team")
    r = MB.record_sample(signal=MB.SIGNAL_FEISHU_FLAG, source="t", messages=[{"role": "user", "content": raw}], now=T0)
    text = r["messages"][0]["content"]
    assert "Uber Eats" in text and "Lenovo" in text and "Rakuten" in text and "Mary" not in text
    assert MK.load_names(MB.names_path()) == ["Mary Chan"]           # name <own address> = a person, recorded


def test_export_refuses_when_private_data_is_still_there(mb, tmp_path):
    # Red if: no re-check before export / a failed model check treated as none / a file written despite leftovers
    r = MB.record_sample(signal=MB.SIGNAL_PUSHBACK, source="feishu_bot.escalate", qwen_output="没有课。",
                         final_answer="周五有钢琴课。", answer_by="owner", question="周五有课吗",
                         messages=[{"role": "user", "content": "周五有课吗"}], now=T0)
    out = tmp_path / "train.jsonl"
    assert MQ.export(out, ner=lambda t: ["钢琴"])["problems"] == [{"id": r["id"], "kinds": ["person(found by local model)"]}]
    MK.save_names(MB.names_path().with_name("names-ignore.json"), ["钢琴"])
    assert MQ.export(out, ner=lambda t: None)["problems"][0]["kinds"] == ["unchecked(local model unavailable)"]
    assert not out.exists()
    row = json.loads(mb.read_text().splitlines()[0])
    row.update(final_answer="问 Ms. Harper,机器在 10.0.9.9。", id="mb-raw", question="周六呢", qwen_output="不知道")
    MB._append_line(mb, row)                                    # leftovers written directly, bypassing masking
    rep = MQ.export(out, ner=no_names)
    assert not rep["ok"] and not out.exists() and set(rep["problems"][0]["kinds"]) >= {"ip", "person"}
    assert "Harper" not in json.dumps(rep, ensure_ascii=False)


def test_export_caps_good_examples_at_a_fifth_and_skips_unaudited(mb, tmp_path):
    # Red if: good examples exceed 20% / un-audited good examples exported / export permissions not 0600
    for i in range(8):
        MB.record_sample(signal=MB.SIGNAL_PUSHBACK, source="feishu_bot.escalate", qwen_output=f"第 {i} 天没有课。",
                         final_answer=f"第 {i} 天有钢琴课。", answer_by="owner",
                         question=f"第 {i} 天有课吗", messages=[{"role": "user", "content": f"第 {i} 天有课吗"}], now=T0 + i)
    ids = [MB.record_sample(signal=MB.SIGNAL_POSITIVE, source="runner:t", qwen_output=f"结果 {i}", final_answer=f"结果 {i}",
                            messages=[{"role": "user", "content": f"任务 {i}"}], now=T0 + i)["id"] for i in range(10)]
    out = tmp_path / "x" / "train.jsonl"
    assert MQ.export(out, ner=no_names)["goods"] == 0           # none audited yet
    for i in ids:
        MQ.add_event("audit_ok", [i])
    rep = MQ.export(out, ner=no_names)
    assert rep["ok"] and (rep["mistakes"], rep["goods"]) == (8, 2)
    rows = [json.loads(x) for x in out.read_text().splitlines()]
    assert rows[0]["messages"][1]["role"] == "assistant" and rows[0]["rejected"]
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_local_name_check_stays_on_this_machine():
    # Red if: the name check uses a cloud chain / opens consults (content leaves the machine) / names invented by the model count
    seen = []

    def fake(task, chain=None):
        seen.append((chain, task.consults, task.tools))
        return AgentResult(ok=True, backend="qwen", data={"names": ["张小明", "不在原文里"]})
    assert MQ.local_names("张小明说可以", fake) == ["张小明"]
    assert seen == [(("qwen",), 0, "none")]
    assert MQ.local_names("x", lambda t, chain=None: AgentResult(ok=False, backend="", attempts=[Attempt("qwen", "timeout")])) is None


# ---------------------------------------------------------------- cloud review of candidates

def test_audit_reviews_candidates_and_only_ok_promotes(mb):
    # Red if: a candidate promoted without review / still trainable after review says wrong / review not on the high-tier review chain
    ids = []
    for i in range(2):
        ids.append(MQ.record_correction(thread=f"om_{i}", mid=f"om_u{i}", pushback="不对", candidate=f"停课到一月{i}日。", now=T0 + i,
                                        history=[msg(f"om_{i}", "user", f"第{i}个停课到哪天"), msg("om_b", "bot", "不停课。")])["id"])
    verdicts = {"一月0日": "ok", "一月1日": "wrong"}

    def fake(task, chain=None):
        assert "候选正解" in task.prompt and task.claude_effort == "high" and chain
        hit = next(v for k, v in verdicts.items() if k in task.prompt)
        return AgentResult(ok=True, backend="codex", data={"verdict": hit, "reason": "r"})
    rep = MB.run_blind_audit(run_agent_fn=fake, now=T0 + 9, ner=no_names)
    assert (rep["reviewing"], rep["ok"], rep["flagged"]) == (2, 1, 1)
    assert [bucket(i) for i in ids] == [MQ.TRAINABLE, MQ.PENDING] and view(ids[0])["confirmed_by"] == "cloud_review"
    assert MB.run_blind_audit(run_agent_fn=fake, now=T0 + 10, ner=no_names)["candidates"] == 0


# ---------------------------------------------------------------- main-session entry

def test_record_takes_question_wrong_why_right_and_rejects_code_problems(mb, capsys):
    # Red if: recording takes several steps / isn't masked / code-rule problems accepted too
    assert DC.main(["mistakebook", "record", "--question", "Ms. Harper 说改时间了吗", "--wrong", "这是新课", "--why", "是改时间",
                    "--right", "是把原来那节课挪到周五。", "--confirmed-by", "owner"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["bucket"] == MQ.TRAINABLE and "Harper" not in mb.read_text()
    assert DC.main(["mistakebook", "record", "--question", "q", "--wrong", "w", "--why", "y", "--cause", "code"]) == 2
    assert DC.main(["mistakebook", "record", "--question", "q", "--wrong", "w"]) == 2
    assert "missing why it is wrong" in capsys.readouterr().err
    assert len(MB.load_samples()) == 1


def test_record_can_take_the_original_text_from_the_feishu_thread(mb):
    # Red if: given a message id the text must still be copied by hand / topic key not linked
    class FS:
        def get_message_raw(self, mid, raw_card=False):
            assert raw_card
            return {"message_id": mid, "root_id": "om_root", "thread_id": "omt_1", "msg_type": "text",
                    "body": {"content": json.dumps({"text": "收据只能在附件里看。"})}, "sender": {"sender_type": "app"}}

        def thread_messages(self, tid):
            return [msg("om_root", "user", "超市收据上多少钱"), msg("om_a", "bot", "收据只能在附件里看。")]
    rec = CL.record({"message": "om_a", "why": "附件能读"}, client=FS())
    v = view(rec["id"])
    assert (v["question"], v["wrong"], v["meta"]["thread"]) == ("超市收据上多少钱", "收据只能在附件里看。", "om_root")


def test_commands_on_another_host_are_sent_over_stdin_not_argv(mb, monkeypatch, capsys):
    # Red if: items recorded on another machine stay local (training export can't see them) / text or names go into ssh or the remote command line
    from gideon import hostid
    from gideon.dev import dispatchhost as DH
    seen = []

    def fake_ssh(alias, argv, **kw):
        seen.append((alias, argv, kw["stdin_bytes"].decode()))
        return type("P", (), {"returncode": 0, "stdout": b"{}\n", "stderr": b""})()
    with monkeypatch.context() as m:
        m.delenv(MB.PATH_ENV)
        m.setattr(hostid, "host_id", lambda: "friday")
        m.setattr(DH, "ssh_run", fake_ssh)
        assert DC.main(["mistakebook", "record", "--question", "私事原问题", "--wrong", "错", "--why", "因为"]) == 0
        assert DC.main(["mistakebook", "flag", "--qwen-output", "私事错答", "--final-answer", "正解"]) == 0
        assert DC.main(["mistakebook", "names", "--add", "张小明"]) == 0
        m.setattr(sys, "stdin", io.StringIO(json.dumps({"question": "私事原问题", "wrong": "错", "why": "因为"})))
        assert DC.main(["mistakebook", "record", "--stdin"]) == 0
    assert not mb.exists() and {(a, *v) for a, v, _ in seen} == {("server-remote", "mistakebook", "remote")}
    assert ["私事原问题" in seen[0][2], "私事错答" in seen[1][2], "张小明" in seen[2][2], "私事原问题" in seen[3][2]] == [True] * 4
    monkeypatch.setattr(sys, "stdin", io.StringIO(seen[0][2]))          # on the storing machine: records as given, ⛔ forwards again
    assert DC.main(["mistakebook", "remote"]) == 0 and len(MB.load_samples()) == 1
    monkeypatch.setattr(sys, "stdin", io.StringIO('["mistakebook", "remote"]'))
    assert DC.main(["mistakebook", "remote"]) == 2


# ---------------------------------------------------------------- cleaning existing records

def test_reclassify_backs_up_first_then_remasks_and_replays_corrections(mb, capsys):
    # Red if: edits without backup / deletes rows / changes ids / the previous candidate in an old correction chain isn't voided
    def legacy(i, ts, final, user):
        row = {"schema": "gideon.mistakebook.v1", "ts": ts, "at": "a", "signal": MB.SIGNAL_PUSHBACK, "positive": False,
               "source": "feishu_bot.escalate", "reason": "", "tools": [], "tool_results": [], "qwen_output": "",
               "messages": [{"role": "user", "content": user}], "final_answer": final, "meta": {"thread": "om_t"}, "id": i}
        MB._append_line(mb, row)
    legacy("mb-1", 100, "Ms. Harper 说停课。", "停课吗")
    legacy("mb-2", 200, "停课到一月三日。", "不对")
    MB._append_line(mb, {"signal": "unknown", "keep": 1})
    before = mb.read_text()
    assert MQ.reclassify()["applied"] is False and mb.read_text() == before
    assert DC.main(["mistakebook", "reclassify", "--apply"]) == 0
    report = json.loads(capsys.readouterr().out.splitlines()[0])
    backup = mb.parent / "backup"
    assert (next(backup.iterdir()) / "samples.jsonl").read_text() == before and report["voided"] == 1
    assert "Harper" not in mb.read_text() and len(mb.read_text().splitlines()) == 3
    assert [r["id"] for r in MB.load_samples()] == ["mb-1", "mb-2"] and view("mb-1")["voided"] and not view("mb-2")["voided"]


# ---------------------------------------------------------------- from review round 1

def flag(question, wrong, right="", **kw):
    return MB.record_sample(signal=MB.SIGNAL_FEISHU_FLAG, source="t", question=question, qwen_output=wrong, final_answer=right,
                            messages=[{"role": "user", "content": question}], now=T0, **kw)


def test_message_ids_survive_masking_and_placeholders_never_match(mb):
    # Red if: message ids masked so approval / void don't match; two placeholder ids match each other → a cross-topic batch voided
    hex_id = "om_" + "ab12" * 8
    r = flag("q", "w", meta={"thread": hex_id, "message_id": hex_id, "reply_mid": hex_id})
    assert r["meta"] == {"thread": hex_id, "message_id": hex_id, "reply_mid": hex_id}
    rows = [{"id": "a", "meta": {"thread": "<TOKEN>", "message_id": "<TOKEN>"}}]
    assert MQ.related_ids(rows, thread="<TOKEN>", mids=["<TOKEN>"]) == []
    assert flag("q", "另一个错答")["id"] != flag("q", "又一个错答")["id"]      # same second, same question, different wrong answers = two records


def test_late_review_never_overrides_what_he_said_meanwhile(mb):
    # Red if: a late review pass revives what he corrected / a late rejection revokes what he just accepted
    a, b = flag("问一", "错一", "对一")["id"], flag("问二", "错二", "对二")["id"]
    MQ.add_event("void", [a], reason="又被纠正")
    MQ.add_event("confirm", [a], by="cloud_review")
    MQ.add_event("confirm", [b], by="owner")
    MQ.add_event("reject", [b], reason="复核没过")
    assert view(a)["voided"] and not view(a)["confirmed_by"] and view(b)["confirmed_by"] == "owner"


def test_amounts_are_content_not_formatting():
    # Red if: $10.00 changed to $1,000 counts as layout only
    assert MQ.content_sig("退 $10.00") != MQ.content_sig("退 $1,000") and MQ.content_sig("共 1,000 元。") == MQ.content_sig("共1000元")
    assert MQ.content_sig("-5 度") != MQ.content_sig("5 度")


def test_ipv6_ip_numbers_and_same_surname(mb):
    # Red if: IPv6 LAN addresses stored in plaintext / different IPs in two fields both named IP_1 / two people with one surname merged
    r = flag("10.0.1.2 通吗", "fd7a:115c:a1e0::5 和 fe80::1%en0 不通", "Robin Park <rpark@example.org> 和 Jamie Park <jpark@example.org>")
    blob = json.dumps(r, ensure_ascii=False)
    assert "fd7a" not in blob and "fe80" not in blob and "Park" not in r["final_answer"]
    assert r["question"].startswith("<IP_1>") and "<IP_1>" not in r["qwen_output"]
    assert len(set(re.findall(r"<PERSON_\d+>", r["final_answer"]))) == 2
    again = MK.Mask(known=["Dana"]).scan("<PERSON_1> 和 Dana").apply("<PERSON_1> 和 Dana")
    assert again == "<PERSON_1> 和 <PERSON_2>"                            # masking already-masked text: ⛔ collide with old numbers


def test_export_gate_sees_family_names_and_never_overwrites_the_store(mb, tmp_path):
    # Red if: the warning is wiped when only family names remain / --out pointing at the samples overwrites data
    family = MB._load_dynamic_pii()[0][0]
    bad = MQ.privacy_problems([{"id": "x", "messages": [{"role": "user", "content": f"问 {family} 几点"}]}], ner=no_names)
    assert bad == [{"id": "x", "kinds": ["person"]}]
    flag("问", "错", "对的答案")
    for name in ("samples.jsonl", "events.jsonl", "names.json", "backup/x/samples.jsonl"):
        with pytest.raises(ValueError):
            MQ.export(mb.parent / name, ner=no_names)
    assert len(MB.load_samples()) == 1


def test_cloud_review_waits_for_the_local_name_check(mb):
    # Red if: names regexes miss go to the cloud with candidates / sent although the local model is unavailable
    MQ.record_correction(thread="om_p", mid="om_u", pushback="不对", candidate="张小明说周五停课。", now=T0,
                         history=[msg("om_p", "user", "停课吗"), msg("om_b", "bot", "不停课。")])
    sent = []

    def fake(task, chain=None):
        sent.append(task.prompt)
        return AgentResult(ok=True, backend="codex", data={"verdict": "ok", "reason": "r"})
    assert MB.run_blind_audit(run_agent_fn=fake, ner=lambda t: None, now=T0 + 1)["failed"] == 1 and not sent
    assert MB.run_blind_audit(run_agent_fn=fake, ner=lambda t: ["张小明"], now=T0 + 2)["ok"] == 1
    assert "张小明" not in sent[0] and "<PERSON_" in sent[0]


def test_audit_counts_a_wrong_verdict_only_after_the_mistake_is_saved(mb, monkeypatch):
    # Red if: the mistake wasn't persisted yet recorded as audited, never retried
    r = MB.record_sample(signal=MB.SIGNAL_POSITIVE, source="runner:t", qwen_output="结果", final_answer="结果",
                         messages=[{"role": "user", "content": "任务"}], now=T0)
    monkeypatch.setattr(MB, "safe_record", lambda **kw: None)
    fake = lambda task, chain=None: AgentResult(ok=True, backend="codex", data={"verdict": "wrong", "reason": "错"})
    rep = MB.run_blind_audit(run_agent_fn=fake, ner=no_names, now=T0 + 1)
    assert (rep["failed"], rep["audited"]) == (1, 0) and bucket(r["id"]) == MQ.GOOD_UNCHECKED
    assert MB.run_blind_audit(dry_run=True, now=T0 + 2)["candidates"] == 1


def test_old_reply_outside_the_fetched_page_gives_no_question():
    # Red if: the flagged old reply fell off the latest page and a later message is taken as the original question
    class FS:
        def get_message_raw(self, mid, raw_card=False):
            return {"message_id": mid, "root_id": "om_root", "thread_id": "omt_1", "msg_type": "text",
                    "body": {"content": json.dumps({"text": "旧错答"})}, "sender": {"sender_type": "app"}}

        def thread_messages(self, tid):
            return [msg("om_x", "user", "很久以后的另一句")]
    assert CL.fetch_exchange(FS(), "om_old")["question"] == ""


def test_mistakebook_own_model_calls_are_not_sampled(mb):
    # Red if: the name-recognition prompt and result flow back into the mistake book
    from gideon.agents import runner as AR
    from gideon.agents.base import AgentTask
    for name in ("mistakebook-ner", "mistakebook-audit"):
        AR._record_mistakebook(AgentTask(name=name, prompt="张小明", priority="background"),
                               AgentResult(ok=False, backend="", attempts=[Attempt("qwen", "timeout")]), "")
    assert not mb.exists()


def test_two_identical_replies_are_told_apart_by_message_id(mb):
    # Red if: two turns have identical reply text and flagging the second pairs it with the first question
    thread = [msg("om_1", "user", "问一"), msg("om_b1", "bot", "不知道"), msg("om_2", "user", "问二"), msg("om_b2", "bot", "不知道")]
    _, _, rec = MB.flag_from_feishu(actor_id="alex", text="标错 没查", thread_messages=thread, target_reply="不知道",
                                    parent_id="om_b2", message_id="om_f", now=T0)
    assert "问二" in rec["question"]


# ---------------------------------------------------------------- from review round 2

def test_addresses_next_to_chinese_and_two_letter_names_are_masked(mb):
    # Red if: LAN addresses with Chinese right next to them missed / two-letter names like Li not recognised
    text = MB.redact_text("访问nas.local查看,地址fd00::1可达。Hi Li,")
    assert "nas.local" not in text and "fd00" not in text and "Li," not in text
    assert MK.residue("访问nas.local查看") == ["ip"] and MK.is_name("Jo") and not MK.is_name("So")


def test_bad_name_list_from_the_model_is_not_read_as_clean():
    # Red if: a badly formatted model name reply passes as "no names"
    assert MQ.local_names("张小明", lambda t, chain=None: AgentResult(ok=True, backend="qwen", data={"names": [{"n": "张小明"}]})) is None


def test_long_school_name_found_by_the_model_never_leaves(mb, tmp_path):
    # Red if: a proper noun longer than the list limit is recognised yet still exported / sent to cloud
    long = "the Saint Bartholomew International Bilingual Preparatory Institute of Music"
    bad = MQ.privacy_problems([{"id": "x", "messages": [{"role": "user", "content": f"去 {long} 吗"}]}], ner=lambda t: [long])
    assert bad and "person(found by local model)" in bad[0]["kinds"]


def test_event_reason_is_masked_but_sample_ids_are_not_touched(mb):
    # Red if: digit runs in a sample id are rewritten as a phone number and the void targets a nonexistent id
    MQ.add_event("exclude", ["mb-6045551234abcdef"], reason="打 604-555-1234 问过")
    [e] = MQ.load_events()
    assert e["ids"] == ["mb-6045551234abcdef"] and "604-555" not in e["reason"]


def test_percent_currency_and_who_are_content(mb):
    # Red if: 「返 10 元」→「返 10%」 or a different person counts as layout only
    assert MQ.content_sig("返 10%") != MQ.content_sig("返 10") and MQ.content_sig("$5") != MQ.content_sig("¥5")
    r = flag("问", "找 <PERSON_1>", "找 <PERSON_2>", answer_by="owner")
    assert bucket(r["id"]) == MQ.TRAINABLE


def test_typed_confirmation_wording_is_not_a_good_answer():
    # Red if: answers asking the person to type a confirmation (「请回复『可以』」) go into training
    assert MQ.rule_problem("拟好了,请回复「可以」。", "gateway.agent")
    assert not MQ.rule_problem("老师回复可以周五来。", "gateway.agent")
    assert not MQ.rule_problem('{"note": "credit 可能被追回"}], "x": "y"}', "runner:t")      # JSON quotes ⛔ count


def test_export_never_writes_next_to_the_store(mb):
    # Red if: --out pointing at the lock file swaps the inode so appends and re-masking no longer exclude each other
    flag("问", "错", "对")
    with pytest.raises(ValueError):
        MQ.export(mb.parent / "samples.jsonl.lock", ner=no_names)


def test_pointed_reply_is_the_wrong_one(mb):
    # Red if: a long-press correction of an earlier answer is recorded against the last one
    r = MQ.record_correction(thread="om_a", mid="om_u9", pushback="这条不对", candidate="改过的", now=T0, aimed="om_b1",
                             history=[msg("om_u1", "user", "问一"), msg("om_b1", "bot", "答一"), msg("om_u2", "user", "问二"),
                                      msg("om_b2", "bot", "答二")])
    assert (view(r["id"])["question"], view(r["id"])["wrong"]) == ("问一", "答一")


def test_two_corrections_in_the_same_second_keep_the_later_one(mb):
    # Red if: two corrections in the same second void each other on replay
    for i in ("一", "二"):
        MQ.record_correction(thread="om_s", mid=f"om_u{i}", pushback="不对", candidate=f"第{i}版回答内容", now=T0,
                             history=[msg("om_s", "user", "问"), msg("om_b", "bot", f"错{i}")])
    first, last = [r["id"] for r in MB.load_samples()]
    assert MQ._old_voids(MB.load_samples()) == [first] and last != first


def test_flag_on_an_old_reply_outside_the_page_records_no_wrong_answer(mb):
    # Red if: the flagged old reply isn't on the page read and the right answer lands on another turn
    _, _, rec = MB.flag_from_feishu(actor_id="alex", text="标错 错了 正解:对的", thread_messages=[
        msg("om_9", "user", "别的问题"), msg("om_b9", "bot", "别的回答")], parent_id="om_old", message_id="om_f", now=T0)
    assert rec["qwen_output"] == "" and bucket(rec["id"]) == MQ.PENDING


def test_record_refuses_a_message_a_person_sent():
    # Red if: a person's message recorded for training as the model's wrong answer
    class FS:
        def get_message_raw(self, mid, raw_card=False):
            return {"message_id": mid, "msg_type": "text", "body": {"content": "{}"}, "sender": {"sender_type": "user"}}
    with pytest.raises(ValueError):
        CL.fetch_exchange(FS(), "om_u")


def test_too_long_samples_are_not_judged_on_a_cut_copy(mb):
    # Red if: truncated content sent for review and the verdict still confirms / drops the whole entry
    r = MB.record_sample(signal=MB.SIGNAL_POSITIVE, source="runner:t", qwen_output="长" * 7000, final_answer="长" * 7000,
                         messages=[{"role": "user", "content": "问" * 7000}], now=T0)

    def never(task, chain=None):
        raise AssertionError("不该送云端")
    rep = MB.run_blind_audit(run_agent_fn=never, ner=no_names, now=T0 + 1)
    assert [i["status"] for i in rep["items"]] == ["too_long"] and bucket(r["id"]) == MQ.GOOD_UNCHECKED


# ---------------------------------------------------------------- fixed after review round 3

def test_line_separator_inside_a_record_is_not_a_line_break(mb):
    # Red if: U+2028 splits one record in two and re-masking corrupts the sample file
    flag("问", "错\u2028答", "对\u2029的")
    MB.rewrite_redacted(now=T0)
    [r] = MB.load_samples()
    assert r["qwen_output"] == "错\u2028答" and mb.read_text(encoding="utf-8").count("\n") == 1


def test_upper_case_hosts_month_named_people_and_ignored_words(mb):
    # Red if: NAS.LOCAL missed / a person named May can't be listed / a word marked "not a name" still masked
    assert "NAS.LOCAL" not in MB.redact_text("连 NAS.LOCAL 不上")
    MK.save_names(MB.names_path(), ["May"])
    assert "May" not in MB.redact_text("May 说周五来")
    MK.save_names(MB.names_path().with_name("names-ignore.json"), ["Juno"])
    assert "Juno" in MB.redact_text("Hi Juno,")


def test_model_name_with_different_spacing_still_counts():
    # Red if: the model copies a double space as one and the name counts as absent
    fake = lambda t, chain=None: AgentResult(ok=True, backend="qwen", data={"names": ["mary chan"]})
    assert MQ.local_names("问 Mary  Chan 吧", fake) == ["Mary  Chan"]


def test_dates_stay_distinct_and_bare_reply_word_is_rejected():
    # Red if: 12/3 and 1/23 count as layout only / 「请回复同意」 goes into training
    assert MQ.content_sig("改到 12/3") != MQ.content_sig("改到 1/23")
    assert MQ.rule_problem("拟好了,请回复同意", "gateway.agent")


def test_same_answer_in_another_thread_is_not_withdrawn():
    # Red if: correcting one common reply also revokes spot-checked good examples in other topics
    rows = [{"id": "p", "signal": MB.SIGNAL_POSITIVE, "final_answer": "今天是钢琴课,下午四点开始上课。", "meta": {"thread": "om_other"}}]
    assert MQ.related_ids(rows, thread="om_here", answers=["今天是钢琴课,下午四点开始上课。"]) == []


def test_pointing_at_an_unreadable_message_never_borrows_another_turn(mb):
    # Red if: the old message they point at can't be read, and the correction / flag pairs with the latest turn or revokes the whole topic
    history = [msg("om_u", "user", "别的问题"), msg("om_b", "bot", "别的回答")]
    r = MQ.record_correction(thread="om_t", mid="om_x", pushback="不对", candidate="新", now=T0, aimed="om_old", history=history)
    assert view(r["id"])["wrong"] == ""
    keep = flag("问", "错", "对", meta={"thread": "om_t"})["id"]
    MB.flag_from_feishu(actor_id="alex", text="标错 错了", thread_messages=history, thread_key="om_t", parent_id="om_old",
                        message_id="om_f", now=T0 + 1)
    assert not view(keep)["voided"]


def test_review_that_cannot_tell_neither_confirms_nor_rejects(mb):
    # Red if: a reviewer that can't verify is recorded as a formal rejection; what they said when correcting isn't passed to the reviewer
    r = MQ.record_correction(thread="om_v", mid="om_u", pushback="应该是周五才对", candidate="周五停课。", now=T0,
                             history=[msg("om_v", "user", "停课吗"), msg("om_b", "bot", "不停课。")])
    seen = []

    def fake(task, chain=None):
        seen.append(task.prompt)
        return AgentResult(ok=True, backend="codex", data={"verdict": "unsure", "reason": "r"})
    rep = MB.run_blind_audit(run_agent_fn=fake, ner=no_names, now=T0 + 1)
    assert [i["status"] for i in rep["items"]] == ["unsure"] and "应该是周五才对" in seen[0]
    v = view(r["id"])
    assert not v["voided"] and not v["confirmed_by"] and MB.run_blind_audit(dry_run=True, now=T0 + 2)["candidates"] == 0


def test_record_takes_the_question_from_a_reply_without_a_thread_id():
    # Red if: with only a topic root and no thread_id the original question is missing
    class FS:
        def get_message_raw(self, mid, raw_card=False):
            return {"message_id": mid, "root_id": "om_root", "msg_type": "text",
                    "body": {"content": json.dumps({"text": "错答"})}, "sender": {"sender_type": "app"}}

        def get_message(self, mid):
            return msg("om_root", "user", "原问题")
    assert CL.fetch_exchange(FS(), "om_a")["question"] == "原问题"


def test_names_with_odd_spacing_and_existing_placeholders(mb):
    # Red if: full names with double space / tab left in plaintext; re-masking a masked sample lets a new IP take an old number
    assert "Chan" not in MB.redact_text("Dana Chan <dchan@example.org> 和 Dana\t Chan")
    again = MB.redact_text("<IP_1> 换成 10.0.1.9")
    assert again == "<IP_1> 换成 <IP_2>"


def test_broken_name_list_is_never_overwritten(mb):
    # Red if: the list is momentarily unreadable and the next add overwrites the whole old list
    p = MB.names_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{broken")
    with pytest.raises(OSError):
        MK.save_names(p, ["Mary Chan"])
    assert p.read_text() == "{broken"


def test_audit_prompt_is_scrubbed_as_a_whole(mb):
    # Red if: tool-result key names / numeric phone numbers go to the cloud as is
    MB.record_sample(signal=MB.SIGNAL_POSITIVE, source="gateway.agent", qwen_output="好的", final_answer="今天是钢琴课。",
                     messages=[{"role": "user", "content": "课"}], tool_results=[{"mary@example.org": 6045551234}], now=T0)
    sent = []

    def fake(task, chain=None):
        sent.append(task.prompt)
        return AgentResult(ok=True, backend="codex", data={"verdict": "ok"})
    MB.run_blind_audit(run_agent_fn=fake, ner=no_names, now=T0 + 1)
    assert not any("mary@example.org" in x or "6045551234" in x for x in sent)


def test_every_spelling_of_a_name_is_returned():
    # Red if: only the first spelling returned, the other casing leaves as is
    fake = lambda t, chain=None: AgentResult(ok=True, backend="qwen", data={"names": ["Mary"]})
    assert MQ.local_names("Mary 和 MARY", fake) == ["Mary", "MARY"]


def test_ranges_clipped_samples_and_owner_precedence(mb):
    # Red if: 「3–5 岁」=「35 岁」; truncated right answers go into training; a late review overrides what they accepted; a review rejection can't be re-accepted
    assert MQ.content_sig("3–5 岁") != MQ.content_sig("35 岁")
    long = flag("问", "错", "对。" * 5000, answer_by="owner")
    assert bucket(long["id"]) == MQ.EXCLUDED
    r = MQ.record_correction(thread="om_o", mid="om_u", pushback="不对", candidate="周五停课。", now=T0, reply_mid="om_r",
                             history=[msg("om_o", "user", "停课吗"), msg("om_b", "bot", "不停课。")])["id"]
    MQ.add_event("reject", [r], reason="审稿说不对")
    said = [msg("om_o", "user", "停课吗"), msg("om_u", "user", "不对"), msg("om_r", "bot", "周五停课。")]
    assert MQ.confirm_reply(thread="om_o", mid="om_k", text="对了", history=said) == [r]
    MQ.add_event("confirm", [r], by="cloud_review")
    MQ.add_event("reject", [r], reason="迟到")
    assert view(r)["confirmed_by"] == "owner" and bucket(r) == MQ.TRAINABLE


def test_nothing_is_withdrawn_when_the_target_is_unknown(mb):
    # Red if: which one was corrected / flagged is unknown, yet the whole topic is revoked (live or replay)
    keep = flag("问", "错", "对", meta={"thread": "om_t"})["id"]
    MQ.record_correction(thread="om_t", mid="om_x", pushback="不对", candidate="新", now=T0, aimed="om_old",
                         history=[msg("om_u", "user", "别的")])
    MB.flag_from_feishu(actor_id="alex", text="标错 错了", thread_messages=[], thread_key="om_t", message_id="om_f", now=T0 + 1)
    assert not view(keep)["voided"] and keep not in MQ._old_voids(
        [r for r in MB.load_samples() if r["signal"] == MB.SIGNAL_FEISHU_FLAG])


def test_flag_replying_to_his_own_question_takes_the_answer_after_it(mb):
    # Red if: flagging by replying to your own message pairs the wrong answer with the previous turn
    thread = [msg("om_1", "user", "问一"), msg("om_b1", "bot", "答一"), msg("om_2", "user", "问二"), msg("om_b2", "bot", "答二")]
    _, _, rec = MB.flag_from_feishu(actor_id="alex", text="标错 错了", thread_messages=thread, parent_id="om_2",
                                    message_id="om_f", now=T0)
    assert rec["qwen_output"] == "答二" and "问二" in rec["question"]


def test_export_drops_what_was_withdrawn_while_checking(mb, tmp_path):
    # Red if: an answer voided during review is still exported
    r = flag("问", "错", "对的答案", answer_by="owner")["id"]

    def ner(_t):
        MQ.add_event("void", [r], reason="又纠正了")
        return []
    rep = MQ.export(tmp_path / "x" / "o.jsonl", ner=ner)
    assert rep["mistakes"] == 0 and (tmp_path / "x" / "o.jsonl").read_text() == ""


def test_record_takes_only_this_rounds_question():
    # Red if: unrelated earlier questions in a multi-turn topic are glued into the original question
    class FS:
        def get_message_raw(self, mid, raw_card=False):
            return {"message_id": mid, "thread_id": "omt_1", "msg_type": "text",
                    "body": {"content": json.dumps({"text": "错答"})}, "sender": {"sender_type": "app"}}

        def thread_messages(self, tid):
            return [msg("om_1", "user", "无关"), msg("om_b", "bot", "好"), msg("om_2", "user", "这一问"), msg("om_a", "bot", "错答")]
    assert CL.fetch_exchange(FS(), "om_a")["question"] == "这一问"


def test_record_reads_the_text_out_of_a_real_shaped_card():
    # Red if: a card reply is recorded as wrong answer "[interactive消息]" (this nesting is what the live readback looks like)
    def node(tag, **prop):
        return {"tag": tag, "property": prop}
    card = {"schema": "2.0", "header": node("card_header", title=node("plain_text", content="停课安排")),
            "body": node("body", elements=[node("markdown", elements=[node("plain_text", content="周五"), node("br"),
                                                                      node("link", content="不停课", url="https://example.org")])])}
    raw = {"message_id": "om_a", "msg_type": "interactive", "root_id": "om_root", "sender": {"sender_type": "app"},
           "body": {"content": json.dumps({"json_card": json.dumps(card), "card_schema": 2})}}

    class FS:
        def get_message_raw(self, mid, raw_card=False):
            return raw

        def get_message(self, mid):
            return msg("om_root", "user", "停课吗")
    assert CL.fetch_exchange(FS(), "om_a")["wrong"] == "停课安排\n周五\n不停课"
    raw["body"]["content"] = json.dumps({"json_card": "{}"})
    with pytest.raises(ValueError):
        CL.fetch_exchange(FS(), "om_a")


def test_surname_after_a_known_name_is_masked_in_contact_positions(mb):
    """Red if: only the given name is masked, not the surname (`<PERSON_1> Surname <mail>` leaks); or a course name is learned as a surname."""
    raw = "新邮件:\n发件人: Alice Zhou <az@example.com>\n正文:Hi,周日见。Zhou 老师说带琴谱"
    mask = MK.Mask(known=["Alice"]).scan(raw)
    out = mask.apply(raw)
    assert "Alice" not in out and "Zhou" not in out and set(re.findall(r"<PERSON_\d+>", out)) == {"<PERSON_1>"}
    assert "Zhou" in mask.learned                                    # listed; the surname on its own is masked later
    old = "对方(<PERSON_1> Zhou)· 2026-12-14\n发件人 <PERSON_1> Zhou,私人邮箱 <EMAIL>"
    assert MK.residue(old) == ["person"]                             # the pre-export re-check recognises it too
    assert "Zhou" not in MK.Mask().scan(old).apply(old)
    plain = "Alice Skate(周日 12:45);<PERSON_1> Skate 课改时间"         # not a contact position: ⛔ learn
    assert MK.Mask(known=["Alice"]).scan(plain).learned == [] and MK.residue(plain) == []
    assert MK.Mask(known=["Alice"], ignore=["Zhou"]).scan(raw).learned == []


def test_reclassify_learns_surnames_across_rows_before_masking(mb):
    """Red if: earlier rows have only the surname and only a later sender line identifies it, the earlier rows leak."""
    path = MB.store_path(None)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"id": "mb-a", "signal": "positive_sample", "question": "Zhou 周日几点来", "qwen_output": "两点半"},
            {"id": "mb-b", "signal": "positive_sample", "question": "发件人: <PERSON_1> Zhou <<EMAIL>>", "qwen_output": "好"}]
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    MB.rewrite_redacted()
    assert "Zhou" not in path.read_text(encoding="utf-8")
