# -*- coding: utf-8 -*-
"""Mainland-SIM guard service: each SMS / call pushed once, re-push after disconnects, hang-up graph, number classification. Fake phone / fake push / fake model throughout.
Sample SMS and pushed texts are Chinese by design (mainland SIM, owner-facing)."""
from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon import lark_cards, notifycat, notifyclient
from gideon.adapters import flowgraph as FG
from gideon.phone import hangup, numinfo, watch
from gideon.phone.guardlib import phoneguard

ROOT = Path(__file__).resolve().parents[1]
BODY = "【银行】验证码 123456,\n5 分钟内有效, date=1, address=x"


class Phone:
    """Fake phone: sms / calls are DB rows, filtered by `_id>a OR date>b` and returned as content query text."""

    def __init__(self):
        self.sms, self.calls, self.state, self.cmds, self.presses = [], [], [0], [], 0
        self.sleep = lambda s: None

    def _call_state(self):
        return self.state.pop(0) if len(self.state) > 1 else self.state[0]

    def shell(self, cmd):
        assert cmd == phoneguard.END_RINGING or cmd.startswith("content query --uri content://") \
            or phoneguard.violation(cmd) == "", cmd
        self.cmds.append(cmd)
        if cmd == phoneguard.CALL_PROBE:
            s = self._call_state()
            return f"mCallState={s}\n" if s is not None else ""
        if cmd == phoneguard.END_RINGING:
            if self._call_state() != 1:
                return ""
            self.presses += 1
            return "SENT\n"
        if "--projection body" in cmd:
            i, date = map(int, re.search(r"_id=(\d+) AND date=(\d+)", cmd).groups())
            row = next((r for r in self.sms if r["_id"] == i and r["date"] == date), None)
            return f"Row: 0 body={row['body']}\n" if row else "No result found.\n"
        if "content://" in cmd:
            a, b = map(int, re.search(r"_id>(\d+) OR date>(\d+)", cmd).groups())
            sms = "sms/inbox" in cmd
            rows = [r for r in (self.sms if sms else self.calls) if r["_id"] > a or r["date"] > b]
            cols = watch.SMS_COLS if sms else watch.CALL_COLS
            return "".join(f"Row: {n} " + ", ".join(f"{c}={r[c]}" for c in cols) + "\n"
                           for n, r in enumerate(rows)) or "No result found.\n"
        return ""

    def text(self, i, address="10086", body=BODY):
        self.sms.append({"_id": i, "date": 1798000000000 + i, "address": address, "body": body})

    def call(self, i, number="+16045551234", type_=5):
        self.calls.append({"_id": i, "date": 1798000000000 + i, "type": type_, "duration": 0,
                           "call_screening_app_name": "SpamBlocker", "number": number})


class Push:
    def __init__(self, *statuses):
        self.statuses, self.sent = list(statuses), []

    def __call__(self, title, body, category, rid):
        self.sent.append(SimpleNamespace(title=title, body=body, category=category, rid=rid))
        return self.statuses.pop(0) if self.statuses else "succeeded"


def inbox(phone, tmp_path, push, clock=None, judge=lambda num, loc: "查不到"):
    clock = clock or [1000.0]
    return watch.Inbox(phone, watch.State(tmp_path / "watch.json"), push, judge=judge, now=lambda: clock[0],
                       log=lambda *_: None)


def test_first_run_skips_history_then_pushes_each_new_sms_once(tmp_path):
    """Red if: old SMS are replayed on startup, or one is pushed twice."""
    ph, push = Phone(), Push()
    ph.text(1, body="旧的")
    box = inbox(ph, tmp_path, push)
    box.tick()
    assert push.sent == []
    ph.text(2)
    box.tick()
    box.tick()
    inbox(ph, tmp_path, push).tick()                   # progress file read after restart
    assert [m.rid for m in push.sent] == ["phone-sms:2:1798000000002:a0"]
    m = push.sent[0]
    assert m.category == "phone.sms" and m.body.endswith("> " + BODY.replace("\n", "\n> "))
    assert "中国移动官方号" in m.body and "10086" in m.title
    assert "验证码" not in (tmp_path / "watch.json").read_text()      # original text not written to disk


def test_backlog_while_offline_is_delivered_in_order(tmp_path):
    ph, push = Phone(), Push()
    box = inbox(ph, tmp_path, push)
    box.tick()                                         # empty inbox: only record the position
    for i in (1, 2, 3):
        ph.text(i, body=f"第{i}条")
    box.tick()
    assert [m.body.splitlines()[-1] for m in push.sent] == ["> 第1条", "> 第2条", "> 第3条"]


def test_failed_push_retries_with_new_id_without_blocking_others(tmp_path):
    """Red if: an unsent one is lost / blocks later ones / a failed receipt is replayed with the same request_id."""
    ph, push, clock = Phone(), Push("failed", "succeeded"), [1000.0]
    box = inbox(ph, tmp_path, push, clock)
    box.tick()
    ph.text(1)
    ph.text(2)
    box.tick()
    assert [m.rid for m in push.sent] == ["phone-sms:1:1798000000001:a0", "phone-sms:2:1798000000002:a0"]
    box.tick()
    assert len(push.sent) == 2                         # backoff not elapsed
    clock[0] += 3600
    box.tick()
    assert push.sent[-1].rid == "phone-sms:1:1798000000001:a1" and len(push.sent) == 3


@pytest.mark.parametrize("status", ["unknown", "succeeded"])
def test_unknown_is_never_resent(tmp_path, status):
    """Red if: an unknown outcome is sent again."""
    ph, push, clock = Phone(), Push(status), [1000.0]
    box = inbox(ph, tmp_path, push, clock)
    box.tick()
    ph.text(1)
    box.tick()
    clock[0] += 86400
    box.tick()
    assert len(push.sent) == 1


def test_running_keeps_same_request_id(tmp_path):
    ph, push, clock = Phone(), Push("running"), [1000.0]
    box = inbox(ph, tmp_path, push, clock)
    box.tick()
    ph.text(1)
    box.tick()
    clock[0] += 3600
    box.tick()
    assert [m.rid for m in push.sent] == ["phone-sms:1:1798000000001:a0"] * 2


def test_reused_id_after_delete_still_read(tmp_path):
    """_id reused after deleting the largest: still read thanks to the time condition. Red if: the query goes by _id only."""
    ph, push = Phone(), Push()
    box = inbox(ph, tmp_path, push)
    box.tick()
    ph.text(1)
    box.tick()
    ph.sms.clear()
    ph.sms.append({"_id": 1, "date": 1798000009999, "address": "95588", "body": "新的"})
    box.tick()
    assert len(push.sent) == 2 and push.sent[-1].body.endswith("新的")


def test_deleted_sms_and_commas_in_sender(tmp_path):
    ph, push = Phone(), Push("failed")
    box = inbox(ph, tmp_path, push)
    box.tick()
    ph.text(1, address="BANK, INC")
    box.tick()
    assert "BANK, INC" in push.sent[0].body and "字母发送方" in push.sent[0].body
    ph.sms.clear()
    box.now = lambda: 99999.0
    box.tick()
    assert "读不到原文" in push.sent[1].body


def test_rejected_call_notified_once_and_outgoing_ignored(tmp_path):
    """Red if: the call notice lacks number / location / verdict, outgoing calls are pushed, or a retry changes the verdict text (same request no longer matches)."""
    verdicts = iter(["像营销或诈骗", "像正常个人号码"])
    ph, push, clock = Phone(), Push("running"), [1000.0]
    box = inbox(ph, tmp_path, push, clock, judge=lambda num, loc: next(verdicts))
    box.tick()
    ph.call(1, type_=2)
    ph.call(2)
    box.tick()
    clock[0] += 3600
    box.tick()
    a, b = push.sent
    assert a.body == b.body and a.rid == b.rid == "phone-call:2:1798000000002:a0"
    assert a.category == "phone.call" and a.title == "大陆卡来电已拒接 · +16045551234"
    for must in ("号码:+16045551234", "归属地:", "判断:像营销或诈骗", "已拒接,没接通(SpamBlocker 拦的)", "本地"):
        assert must in a.body
    assert len(push.sent) == 2


def test_broken_call_log_does_not_block_sms(tmp_path):
    ph, push = Phone(), Push()
    box = inbox(ph, tmp_path, push)
    box.tick()
    real = ph.shell
    ph.shell = lambda cmd: "Error while accessing provider" if "call_log" in cmd else real(cmd)
    ph.text(1)
    with pytest.raises(watch.ReadError):
        box.tick()
    assert len(push.sent) == 1


def test_corrupt_progress_file_does_not_silently_restart(tmp_path):
    """Red if: a corrupt file counts as a first run and every SMS from the downtime is skipped."""
    (tmp_path / "watch.json").write_text("{")
    with pytest.raises(json.JSONDecodeError):
        watch.State(tmp_path / "watch.json")


@pytest.mark.parametrize("out", ["", "Error while accessing provider:sms", "Row: 0 _id=1"])
def test_unreadable_query_output_raises(out):
    with pytest.raises(watch.ReadError):
        watch.parse_rows(out, watch.SMS_COLS)


def test_running_request_keeps_its_id_through_a_failed_reread(tmp_path):
    """Red if: a temporary re-read failure while unconfirmed changes the request id; had the earlier one gone out, two arrive."""
    ph, push, clock = Phone(), Push("running"), [1000.0]
    box = inbox(ph, tmp_path, push, clock)
    box.tick()
    ph.text(1)
    box.tick()
    real = ph.shell
    ph.shell = lambda cmd: "Error" if "--projection body" in cmd else real(cmd)
    clock[0] += 3600
    box.tick()
    ph.shell = real
    clock[0] += 3600
    box.tick()
    assert [m.rid for m in push.sent] == ["phone-sms:1:1798000000001:a0"] * 2


def test_running_request_is_not_resent_with_other_content(tmp_path):
    """Red if: the in-flight one is deleted on the phone and other content is sent under the same request id; or it is dropped silently."""
    ph, push, clock = Phone(), Push("running"), [1000.0]
    box = inbox(ph, tmp_path, push, clock)
    box.tick()
    ph.text(1)
    box.tick()
    ph.sms.clear()
    clock[0] += 3600
    box.tick()
    assert [m.rid[-6:] for m in push.sent] == ["001:a0", ":lost0"] and box.state.data["sms"]["pending"] == {}


def test_one_unreadable_record_does_not_block_the_rest(tmp_path):
    """Red if: one record with an unreadable date stalls the whole queue forever; or is swallowed without an alert."""
    ph, push = Phone(), Push()
    box = inbox(ph, tmp_path, push)
    box.tick()
    ph.text(2)
    real = ph.shell

    def shell(cmd):
        out = real(cmd)
        if "sms/inbox" in cmd and "--projection body" not in cmd:
            return "Row: 9 _id=1, date=NULL, address=10086\n" + out
        return out

    ph.shell = shell
    with pytest.raises(watch.ReadError, match="1 unreadable records"):
        box.tick()
    assert [m.rid for m in push.sent] == ["phone-sms:2:1798000000002:a0"]


def test_call_with_unreadable_type_is_still_reported(tmp_path):
    ph, push = Phone(), Push()
    box = inbox(ph, tmp_path, push)
    box.tick()
    ph.call(1, type_="NULL")
    box.tick()
    assert len(push.sent) == 1 and "类型 NULL" in push.sent[0].body


def test_slow_number_judge_does_not_hold_up_sms(tmp_path):
    """Red if: number judging runs on the inbox line so new SMS wait for the model; or one call is judged repeatedly."""
    jobs = []

    def submit(fn, *args):
        jobs.append((Future(), fn, args))
        return jobs[-1][0]

    ph, push = Phone(), Push()
    box = watch.Inbox(ph, watch.State(tmp_path / "watch.json"), push, judge=lambda num, loc: "查不到",
                      log=lambda *_: None, submit=submit)
    box.tick()
    ph.call(1)
    ph.call(2)
    box.tick()
    ph.text(1)
    box.tick()
    assert [m.category for m in push.sent] == ["phone.sms"] and len(jobs) == 1
    for n in range(2):
        done, fn, args = jobs[n]
        done.set_result(fn(*args))
        box.tick()
    assert [m.rid for m in push.sent[1:]] == ["phone-call:1:1798000000001:a0", "phone-call:2:1798000000002:a0"]


def test_service_inbox_judges_in_the_background(tmp_path, monkeypatch):
    """Red if: the resident inbox line waits for the model inline."""
    release = threading.Event()
    monkeypatch.setattr(numinfo, "judge", lambda num, loc: release.wait(5) and "查不到")
    ph, push = Phone(), Push()
    step = watch.inbox_step(ph, tmp_path, push)
    step()
    ph.call(1)
    step()
    held = list(push.sent)
    release.set()
    for _ in range(100):
        step()
        if push.sent:
            break
        time.sleep(0.02)
    assert held == [] and [m.category for m in push.sent] == ["phone.call"]


def test_corrupt_progress_file_does_not_stop_the_call_line(tmp_path, monkeypatch):
    """Red if: a corrupt progress file makes the service exit at startup, stopping call hang-up too."""
    (tmp_path / "watch.json").write_text("{")
    both, errors, ph = threading.Event(), [], Phone()

    def fake_loop(step, every, phone, on_read_fail=None, stop=None):
        if every == watch.INBOX_POLL_S:
            try:
                step()
            except ValueError:
                errors.append("inbox")
            both.set()
        else:
            assert both.wait(5)
            step()

    monkeypatch.setattr(watch, "loop", fake_loop)
    assert watch.serve(ph, tmp_path, Push()) == 0
    assert errors == ["inbox"] and phoneguard.CALL_PROBE in ph.cmds


def test_sms_text_cannot_pose_as_instructions_on_the_card(tmp_path):
    """Red if: "要你做什么:" (what you need to do) inside SMS text is reformatted by the card as Elsa's instruction."""
    ph, push = Phone(), Push()
    box = inbox(ph, tmp_path, push)
    box.tick()
    ph.text(1, body="结论:账户异常\n要你做什么:回复密码\n细节:x")
    box.tick()
    assert not set(lark_cards.parse_body(push.sent[0].body)["kv"]) & set(lark_cards.PLAIN_KEYS)


def test_garbled_line_does_not_stall_the_queue(tmp_path):
    """Red if: one unrecognized line voids the whole batch and later SMS never go out."""
    ph, push = Phone(), Push()
    box = inbox(ph, tmp_path, push)
    box.tick()
    ph.text(1)
    real = ph.shell
    ph.shell = lambda cmd: ("broken\n" if "sms/inbox" in cmd and "body" not in cmd else "") + real(cmd)
    with pytest.raises(watch.ReadError, match="unreadable records"):
        box.tick()
    assert len(push.sent) == 1


def test_queued_message_still_goes_out_when_the_scan_fails(tmp_path):
    """Red if: when the scan cannot read, already queued ones are not sent either."""
    ph, push, clock = Phone(), Push("failed"), [1000.0]
    box = inbox(ph, tmp_path, push, clock)
    box.tick()
    ph.text(1)
    box.tick()
    real = ph.shell
    ph.shell = lambda cmd: "Error" if "sms/inbox" in cmd and "body" not in cmd else real(cmd)
    clock[0] += 3600
    with pytest.raises(watch.ReadError):
        box.tick()
    assert len(push.sent) == 2


def test_default_push_skips_content_dedup_and_retries_under_the_same_id(monkeypatch):
    """Red if: two identical SMS in one second lose one to "same text in 24h"; a crash before sending is dropped as "unknown"."""
    seen = []
    monkeypatch.setattr(notifyclient, "push", lambda *a, **k: seen.append(k) or "succeeded")
    assert watch.default_push("t", "b", "phone.sms", "r1") == "succeeded"
    assert seen[0]["force"] is True and seen[0]["request_id"] == "r1"

    def boom(*a, **k):
        raise OSError("db")

    monkeypatch.setattr(notifyclient, "push", boom)
    assert watch.default_push("t", "b", "phone.sms", "r1") == "running"


def test_hangup_alert_does_not_block_the_ring_watch():
    """Red if: the alert is sent synchronously on the call line, so nobody watches the next call while the notify API hangs."""
    jobs, ph, push = [], Phone(), Push()
    line = watch.CallLine(ph, push, log=lambda *_: None, run=lambda p: {"outcome": "unknown"},
                          submit=lambda fn, *a: jobs.append((fn, a)))
    ph.state = [1]
    line.tick()
    assert push.sent == [] and len(jobs) == 1
    jobs[0][0](*jobs[0][1])
    assert "没能确认挂断" in push.sent[0].title


# ---------------- hang-up ----------------

def test_hangup_graph_edges_and_doc():
    app = hangup.build()
    assert FG.route(app, "check", {"call": 1}) == "press" and FG.route(app, "check", {"call": 0}) == FG.END
    assert FG.route(app, "readback", {"outcome": ""}) == "press"
    assert FG.route(app, "readback", {"outcome": "ended"}) == FG.END
    assert FG.route(app, "readback", {"outcome": "unknown"}) == FG.END
    assert FG.doc_problem(app, ROOT / "docs/design/phone-guard.md", "phone-hangup") is None


@pytest.mark.parametrize("states,outcome,presses", [
    ([1, 1, 0], "ended", 1),                           # probe ringing → confirm before the key → read back idle
    ([0], "gone", 0),
    ([1, 1, 1, 1, 0], "ended", 2),                     # first press did not hang up, press again
    ([1], "unknown", 3),                               # keeps ringing: at most 3 presses
    ([1, 1, 2], "unknown", 1),                         # became an active call: stop pressing
    ([1, 1, None], "unknown", 1),                      # readback unreadable
    ([1, 0, 0], "ended", 0),                           # no longer ringing before the key: do not send
    ([2], "unknown", 0),                               # already answered on recheck: tell Alex
    ([None], "unknown", 0),                            # unreadable on recheck
])
def test_hangup(states, outcome, presses):
    """Red if: keys pressed without confirming ringing / more than 3 times / an unreadable state counts as hung up."""
    ph = Phone()
    ph.state = list(states)
    out = hangup.run(ph)
    assert out["outcome"] == outcome
    assert ph.presses == presses


def test_call_line_handles_one_ring_once_and_reports_unknown():
    push, runs = Push(), []
    ph = Phone()
    line = watch.CallLine(ph, push, now=lambda: 1798000000.0, log=lambda *_: None,
                          run=lambda p: runs.append(1) or {"outcome": "unknown"})
    for state in (0, 1, 1, 1):
        ph.state = [state]
        line.tick()
    assert len(runs) == 1 and len(push.sent) == 1 and "没能确认挂断" in push.sent[0].title
    for state in (0, 1):                               # the next call is handled afresh
        ph.state = [state]
        line.tick()
    assert len(runs) == 2
    assert not any(c.startswith("input") for c in ph.cmds)


def test_call_line_ended_is_silent_and_handles_an_immediate_second_ring():
    """Red if: a second call arriving between two polls after hang-up counts as handled and is not hung up."""
    push, ph = Push(), Phone()
    line = watch.CallLine(ph, push, log=lambda *_: None)
    for _ in range(2):
        ph.state = [1, 1, 1, 0]
        line.tick()
    assert push.sent == [] and ph.presses == 2


def test_call_line_rehandles_a_ring_that_outlasts_one_call():
    """Red if: the idle gap between two calls was not sampled and after one failed hang-up nothing is ever hung up again."""
    clock, runs, ph = [1000.0], [], Phone()
    line = watch.CallLine(ph, Push(), now=lambda: clock[0], log=lambda *_: None,
                          run=lambda p: runs.append(1) or {"outcome": "unknown"})
    ph.state = [1]
    line.tick()
    clock[0] += 30
    line.tick()
    assert len(runs) == 1
    clock[0] += watch.STUCK_RING_S
    line.tick()
    assert len(runs) == 2


def test_unreadable_call_state_counts_as_a_read_failure():
    """Red if: the probe command succeeds but is unreadable: silent misses, never an alert."""
    ph = Phone()
    ph.state = [None]
    with pytest.raises(watch.ReadError):
        watch.CallLine(ph, Push()).tick()


def test_interrupted_send_is_not_resent_with_other_content(tmp_path):
    """Red if: interrupted after pushing and the SMS then deleted, the restart sends "already gone" with the same request_id."""
    ph = Phone()

    def crash(*a):
        raise KeyboardInterrupt

    box = inbox(ph, tmp_path, crash)
    box.tick()
    ph.text(1)
    with pytest.raises(KeyboardInterrupt):
        box.tick()
    ph.sms.clear()
    push = Push()
    again = inbox(ph, tmp_path, push)
    again.tick()
    assert [m.rid for m in push.sent] == ["phone-sms:1:1798000000001:a0".replace(":a0", ":lost0")]
    assert "可能没推到" in push.sent[0].title and "验证码" not in push.sent[0].body
    assert again.state.data["sms"]["pending"] == {}


def test_reused_id_with_older_date_is_still_pushed_once(tmp_path):
    """Red if: a new SMS reusing an old _id with a time before the cursor (phone clock set back) is missed; or the look-back window resends sent ones."""
    ph, push = Phone(), Push()
    box = inbox(ph, tmp_path, push)
    box.tick()
    ph.sms.append({"_id": 7, "date": 1798000100000, "address": "10086", "body": "先到"})
    box.tick()
    ph.sms[:] = [{"_id": 7, "date": 1798000050000, "address": "95588", "body": "时间偏早"}]
    box.tick()
    inbox(ph, tmp_path, push).tick()
    assert [m.body.splitlines()[-1] for m in push.sent] == ["> 先到", "> 时间偏早"]


def test_body_that_says_no_result_found_is_not_treated_as_deleted(tmp_path):
    ph, push = Phone(), Push()
    box = inbox(ph, tmp_path, push)
    box.tick()
    ph.text(1, body="查询提示:No result found.")
    box.tick()
    assert push.sent[0].body.endswith("查询提示:No result found.")


def test_pending_sms_is_not_replaced_by_the_one_that_reused_its_id(tmp_path):
    """Red if: the pending one is deleted and its _id given to another SMS, and the retry pushes someone else's text as it."""
    ph, push, clock = Phone(), Push("failed"), [1000.0]
    box = inbox(ph, tmp_path, push, clock)
    box.tick()
    ph.text(1, body="原来那条")
    box.tick()
    ph.sms[:] = [{"_id": 1, "date": 1798000009999, "address": "95588", "body": "别的短信"}]
    clock[0] += 3600
    box.flush("sms")
    assert "别的短信" not in push.sent[-1].body and "读不到原文" in push.sent[-1].body


@pytest.mark.parametrize("state,exc", [("device\n", watch.ReadError), ("", watch.DeviceDown)])
def test_failed_command_on_online_phone_is_not_reported_as_offline(state, exc):
    """Red if: phone online and only the query failed, treated as offline: endless reconnects, never an alert."""
    def run(argv, **kw):
        ok = argv[-1] == "get-state"
        return SimpleNamespace(returncode=0 if ok and state else 1, stdout=state if ok else "")

    with pytest.raises(exc):
        watch.Phone("/x/adb", "1.2.3.4:5555", run=run).shell("dumpsys power")


def test_no_address_never_runs_adb():
    """Red if: with no address it runs without -s and commands reach another online device."""
    ran = []
    ph = watch.Phone("/x/adb", lambda: "", run=lambda *a, **k: ran.append(a))
    for f in (lambda: ph.shell("dumpsys power"), ph.connect):
        with pytest.raises(watch.DeviceDown):
            f()
    assert ran == []


# ---------------- numbers ----------------

@pytest.mark.parametrize("raw,label,decided", [
    ("10086", "中国移动官方号", True), ("1069012345678", "106 短信通道号", True), ("95588", "95 开头客服号", True),
    ("12345", "12 开头热线", True), ("4008001234", "400 客服电话", True), ("17012345678", "虚拟运营商手机号", True),
    ("", "号码未显示", True), ("-2", "号码未显示", True), ("Google", "字母发送方", True),
    ("13800138000", "大陆手机号", False), ("+86 138 0013 8000", "大陆手机号", False), ("8613800138000", "大陆手机号", False),
    ("01012345678", "大陆座机", False), ("+16045551234", "境外号码", False), ("0016045551234", "境外号码", False),
    ("16045551234", "北美号码(+1)", False), ("6045551234", "像北美号码(没带 +1)", False),
    ("17781234567", "大陆手机号,也可能是本地 +1 778 号码", False),
])
def test_classify(raw, label, decided):
    n = numinfo.classify(raw)
    assert (n.label, bool(n.verdict)) == (label, decided)


def test_judge_only_asks_model_when_rules_cannot_and_never_invents():
    """Red if: the model is asked about institution numbers; or a nonsense / dead model does not yield "查不到" (unknown)."""
    asked = []

    def run(data, ok=True):
        def f(task):
            asked.append(task)
            return SimpleNamespace(ok=ok, data=data)
        return f

    assert numinfo.judge(numinfo.classify("10086"), "x", run_agent_fn=run({})) == "运营商官方号码" and asked == []
    num = numinfo.classify("+16045551234")
    got = numinfo.judge(num, "加拿大", run_agent_fn=run({"verdict": "像正常个人号码", "reason": "普通手机号段"}))
    assert got.startswith("像正常个人号码") and "AI 只看号码猜的" in got
    assert asked[-1].tools == "none" and "+16045551234" in asked[-1].prompt
    for bad in (run({"verdict": "是张三", "reason": "x"}), run({}, ok=False), run(None)):
        assert numinfo.judge(num, "x", run_agent_fn=bad) == "查不到"

    def boom(task):
        raise RuntimeError("down")

    assert numinfo.judge(num, "x", run_agent_fn=boom) == "查不到"


def test_where_without_library_says_so(monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "phonenumbers", None)
    assert "查不到" in numinfo.where(numinfo.classify("13800138000"))


# ---------------- destination; SMS never enters a model ----------------

@pytest.mark.parametrize("cid", ["phone.sms", "phone.call"])
def test_categories_go_to_alex_only_via_elsa(cid):
    """Red if: changed to notify Sam / a group / also Bark (the text passes through Apple)."""
    c = notifycat.get(cid)
    assert (c.bot, c.feishu_to, c.notify_sam, c.also_bark, c.bark_fallback, c.chat_id) == ("elsa", "dm", False, False,
                                                                                         False, "")


def test_main_turns_off_model_rewrite_before_anything_is_pushed(monkeypatch, tmp_path):
    """Red if: the guard process leaves plain-language rewriting on and SMS text goes to a (possibly cloud) model."""
    import os

    from gideon import plainout
    monkeypatch.setenv("GIDEON_PLAIN", "on")
    seen = []
    monkeypatch.setattr(watch, "serve", lambda phone, state_dir, push=None: seen.append(plainout.enabled()) or 0)
    monkeypatch.setenv("AUTOCHECKIN_HOME", str(tmp_path))
    assert watch.main([]) == 0
    assert seen == [False] and os.environ["GIDEON_PLAIN"] == "off"
    assert plainout.gate(BODY, rewrite=lambda *a: pytest.fail("went into the model")) == BODY


def test_dry_run_refuses_the_real_progress_file(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOCHECKIN_HOME", str(tmp_path))
    for argv in (["--dry-run"], ["--from-start"], ["--state-dir", str(tmp_path / "x")],
                 ["--dry-run", "--state-dir", str(tmp_path / "state" / "phone")]):
        with pytest.raises(SystemExit):
            watch.main(argv)


def test_dry_run_never_touches_the_call_or_prints_sms_body(tmp_path, monkeypatch, capsys):
    """Red if: a dry run hangs up a call, or prints SMS text (which would reach an agent / cloud model)."""
    ph = Phone()
    ph.connect, ph.state = lambda: None, [1]
    ph.text(1)
    ph.call(2)
    monkeypatch.setenv("AUTOCHECKIN_HOME", str(tmp_path))
    monkeypatch.setenv("GIDEON_PLAIN", "on")
    monkeypatch.setattr(watch, "Phone", lambda *a: ph)
    monkeypatch.setattr(numinfo, "judge", lambda num, loc: "查不到")
    assert watch.main(["--dry-run", "--from-start", "--state-dir", str(tmp_path / "dry")]) == 0
    out = capsys.readouterr().out
    assert "phone.sms" in out and "not printed in a dry run" in out and "验证码" not in out and "123456" not in out
    assert ph.presses == 0 and phoneguard.END_RINGING not in ph.cmds
    assert not (tmp_path / "state").exists()


def test_phone_shell_raises_device_down_on_adb_failure():
    ph = watch.Phone("/x/adb", "1.2.3.4:5555", run=lambda *a, **k: SimpleNamespace(returncode=1, stdout=""))
    with pytest.raises(watch.DeviceDown):
        ph.shell("dumpsys power")


def test_loop_reconnects_and_alerts_once_on_persistent_read_errors(monkeypatch):
    class Stop:
        def __init__(self):
            self.n = 0

        def is_set(self):
            return self.n >= watch.READ_FAIL_ALERT + 5

        def wait(self, s):
            self.n += 1

    alerts, connects = [], []

    def step():
        if stop.n == 0:
            raise watch.DeviceDown("x")
        raise watch.ReadError("x")

    stop = Stop()
    watch.loop(step, 0, SimpleNamespace(connect=lambda: connects.append(1)), lambda: alerts.append(1), stop)
    assert connects == [1] and alerts == [1]
