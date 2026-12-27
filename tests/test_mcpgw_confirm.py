# -*- coding: utf-8 -*-
"""Confirm card for consequential writes from the public MCP gateway (bl-3e358311, graph mcp-confirm): zero side effects before the tap; only Alex counts; re-checked on tap; executed once.
Feishu / executor / checkpointer are all fakes."""
from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace

import pytest

from gideon import config as C
from gideon.adapters import flowgraph as FG
from gideon.core.executor import DISPATCH_SESSION_ENV, BeforeEffectError
from gideon.mcpgw import confirm as CF
from gideon.mcpgw.state import State

EVENT = {"uid": "u-1", "summary": "芭蕾课", "start": "2026-12-28T10:00:00-08:00", "end": "2026-12-28T11:00:00-08:00", "location": "EXS"}
OCC = "2026-12-28T10:00:00-08:00"


class Fs:
    def __init__(self, send_error=None):
        self.sent, self.send_error = [], send_error

    def send_card(self, rid, card, *, key, id_type):
        if self.send_error:
            raise self.send_error
        self.sent.append((rid, card, key))
        return {"message_id": f"om_{len(self.sent)}"}

    def get_message_raw(self, mid):
        return {"message_id": mid}


class Env:
    """A set of fakes: cards go to fs, executions are recorded in runs, card edits in patched."""

    def __init__(self, tmp_path, monkeypatch, *, send_error=None, status="succeeded"):
        monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
        self.fs = Fs(send_error)
        self.cp = FG.memory_checkpointer()
        self.cps = lambda flow: contextlib.nullcontext(self.cp)
        self.events, self.etag = [dict(EVENT)], "etag-1"
        self.backlog = {"title": "旧排期", "status": "open"}
        self.gate = State(tmp_path / "st")
        self.client = self.gate.add_client("车上 Grok", ["https://grok.example.com/cb"])["id"]
        self.runs, self.patched, self.status = [], [], status
        self.reg = C.load()
        self.store = None

    def read(self, cap, params):
        if cap == "calendar":
            return {"events": [dict(e) for e in self.events], "etag": self.etag}
        assert cap == "backlog", cap
        return dict(self.backlog)

    def ctx(self, rid="rid-1"):
        return SimpleNamespace(registry=self.reg, request_id=rid, store=self.store, principal="mcp:owner", mcp_confirm_checkpoints=self.cps,
                               mcp_confirm_target=(self.fs, SimpleNamespace(receive_id="on_w", id_type="union_id")),
                               mcp_confirm_read=self.read, mcp_confirm_gate=self.gate)

    def request(self, tool, args, rid="rid-1", **kw):
        return CF.request({"tool": tool, "args": json.dumps(args), "client": self.client, **kw}, self.ctx(rid))

    def run(self, cap, params, rid):
        self.runs.append((cap, params, rid))
        return SimpleNamespace(status=self.status, message="boom" if self.status != "succeeded" else "",
                               receipt=SimpleNamespace(result={"id": "bl-new00001"}))

    def card(self, i=0):
        return self.fs.sent[i][1]

    def value(self, choice="do", i=0):
        act = [e for e in self.card(i)["elements"] if e.get("tag") == "action"][0]
        return next(b["value"] for b in act["actions"] if b["value"]["choice"] == choice)

    def click(self, choice="do", *, i=0, owner=True, event="ev1", now=None, mid=None):
        resp, job = CF.handle_action(self.value(choice, i), is_owner=owner, message_id=mid or f"om_{i + 1}", run=self.run,
                                     patch=lambda m, c: self.patched.append((m, c)) or True, event_id=event,
                                     checkpoints=self.cps, gate=self.gate, read=self.read, **({"now": now} if now else {}))
        if job:
            job()
        return resp["toast"]["content"]

    def state(self, task):
        return CF.status({"task_id": task}, self.ctx())


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def text_of(card) -> str:
    return json.dumps(card, ensure_ascii=False)


MAIL = {"to": "someone@example.com", "subject": "Hi", "body": "line1\n**not bold** [x](http://evil.example)"}


def test_request_only_sends_a_card_nothing_is_executed(env):
    # Red if: the target write capability runs when the card is sent; the card's params aren't verbatim plain text (client-supplied links become clickable)
    out = env.request("send_email", MAIL)
    assert env.runs == [] and len(env.fs.sent) == 1 and out["message_id"] == "om_1"
    assert out["task_id"] == CF.task_id_for("rid-1")
    card = env.card()
    blob = text_of(card)
    assert "lark_md" not in blob and "someone@example.com" in blob and "**not bold** [x](http://evil.example)" in blob
    assert "车上 Grok" in blob and [b["text"]["content"] for b in card["elements"][-2]["actions"]] == ["确认执行", "取消"]
    assert env.state(out["task_id"])["status"] == "waiting_for_confirmation"
    ok, proof = CF.verify_request({}, out, env.ctx())
    assert ok, proof


def test_alex_confirm_executes_once_with_stable_request_id(env):
    # Red if: tapping 「确认执行」 doesn't execute; double tap / Feishu redelivery executes twice; params differ from the card
    task = env.request("send_email", MAIL)["task_id"]
    assert env.click("do") == "执行中…"
    env.click("do", event="ev2")
    env.click("do", event="ev1")
    env.click("skip", event="ev3")
    assert [(c, p["to"], p["body"]) for c, p, _r in env.runs] == [("gmail.send", MAIL["to"], MAIL["body"])]
    assert env.runs[0][2] == f"mcp-confirm:{task}:do:1"
    assert env.state(task)["status"] == "succeeded" and "已完成" in text_of(env.patched[-1][1])


def test_cancel_and_non_owner_click_never_execute(env):
    # Red if: someone else's tap can execute / kill the card; tapping 「取消」 executes
    task = env.request("send_email", MAIL)["task_id"]
    assert "只有 Alex" in env.click("do", owner=False)
    assert env.runs == [] and env.state(task)["status"] == "waiting_for_confirmation"
    env.click("skip")
    env.click("do", event="ev2")
    assert env.runs == [] and env.state(task)["status"] == "cancelled"


def test_click_on_another_message_is_ignored(env):
    # Red if: a button payload from another message can execute this request
    env.request("send_email", MAIL)
    env.click("do", mid="om_other")
    assert env.runs == []


@pytest.mark.parametrize("break_it,why", [
    (lambda e: e.gate.set_kill(True), "入口已经关闭"),
    (lambda e: e.gate.revoke_client(e.client), "授权已经收回"),
])
def test_kill_switch_or_revoked_client_voids_pending_cards(env, break_it, why):
    # Red if: after the kill switch / revoking the initiator, the old card in hand still executes on tap
    task = env.request("backlog_add", {"title": "t"})["task_id"]
    break_it(env)
    env.click("do")
    got = env.state(task)
    assert env.runs == [] and got["status"] == "not_executed" and why in got["detail"]


def test_non_mail_card_expires_after_a_day_but_mail_does_not(env):
    # Red if: an expired calendar / backlog card still executes; the mail card counts as expired (mail cards don't expire)
    later = lambda: __import__("time").time() + CF.TTL + 60
    env.request("backlog_add", {"title": "t"}, rid="r-a")
    env.click("do", now=later)
    assert env.runs == [] and "已过期" in env.state(CF.task_id_for("r-a"))["detail"]
    env.request("send_email", MAIL, rid="r-b")
    env.click("do", i=1, now=later, event="ev9")
    assert [c for c, *_ in env.runs] == ["gmail.send"]


def test_calendar_delete_card_names_the_event_from_the_calendar(env):
    # Red if: the card only shows the uid (Alex can't tell what is deleted) or uses the client's own description
    env.request("calendar_delete", {"uid": "u-1", "occurrence": OCC})
    blob = text_of(env.card())
    assert "芭蕾课" in blob and "EXS" in blob
    env.click("do")
    assert env.runs[0][0] == "calendar.delete_event" and env.runs[0][1] == {"uid": "u-1", "start": OCC}


def test_calendar_delete_series_fills_title_from_calendar(env):
    # Red if: the title lock for deleting a whole series comes from the client; the card doesn't warn 「整个系列」
    env.request("calendar_delete_series", {"uid": "u-1", "occurrence": OCC})
    assert "整个系列都会删掉" in text_of(env.card())
    env.click("do")
    assert env.runs[0][1]["title"] == "芭蕾课"


def test_event_changed_after_card_voids_it(env):
    # Red if: the calendar changed after the card and it is still deleted per the old card
    task = env.request("calendar_delete", {"uid": "u-1", "occurrence": OCC})["task_id"]
    env.events[0]["summary"] = "钢琴课"
    env.click("do")
    assert env.runs == [] and env.state(task)["status"] == "not_executed"


def test_backlog_drop_shows_item_and_rechecks(env):
    # Red if: the drop-backlog card doesn't say which item; drops even though the item's status changed
    env.request("backlog_drop", {"id": "bl-0123abcd", "text": "不做"})
    assert "旧排期" in text_of(env.card())
    env.backlog["status"] = "doing"
    env.click("do")
    assert env.runs == []


@pytest.mark.parametrize("tool,args,why", [
    ("calendar_events", {}, "is not a tool that needs confirmation"),
    ("nope", {}, "is not a tool that needs confirmation"),
    ("announce", {"text": "x"}, "is not a tool that needs confirmation"),
    ("send_email", {"to": "not-an-address", "subject": "s", "body": "b"}, "收件人"),
    ("send_email", {"to": "a@b.co", "subject": "s", "body": "b", "attachments": "x"}, "unknown argument"),
    ("backlog_add", {"title": "t", "notes": "n" * 2000, "acceptance": "a" * 1500}, ""),
    ("calendar_delete", {"uid": "nope-uid", "occurrence": OCC}, "no event with this uid"),
])
def test_bad_requests_send_no_card(env, tool, args, why):
    # Red if: a card is sent despite bad params / missing target; or request bypasses the tool classification (lets a non-confirm tool through)
    if not why:
        assert env.request(tool, args)["task_id"]           # within limits: sent as usual
        return
    with pytest.raises(BeforeEffectError, match=why):
        env.request(tool, args)
    assert env.fs.sent == [] and env.runs == []


def test_content_too_long_for_card_is_refused_not_truncated(env):
    # Red if: over-long content is truncated and sent (Alex decides on incomplete content)
    args = {"title": "t", "notes": "\\" * 2000, "acceptance": "\\" * 1500}   # exceeds what the card holds after escaping
    with pytest.raises(BeforeEffectError, match="does not fit"):
        env.request("backlog_add", args)
    assert env.fs.sent == []


def test_dev_session_does_not_send_real_cards_by_default(env, monkeypatch):
    # Red if: a dev / test session sends Alex a card with a mere call
    monkeypatch.setenv(DISPATCH_SESSION_ENV, "s1")
    with pytest.raises(BeforeEffectError, match="dry-run"):
        env.request("backlog_add", {"title": "t"})
    assert env.fs.sent == []
    assert env.request("backlog_add", {"title": "t"}, rid="r2", real=True)["message_id"] == "om_1"


def test_send_rejected_is_failed_but_timeout_is_unknown(tmp_path, monkeypatch):
    # Red if: a Feishu rejection is reported as sent; a network timeout as not sent (would send another)
    from gideon.connectors._remote import RemoteOutcomeUnknown
    from gideon.connectors.feishu import FeishuError
    err = FeishuError("bad card")
    err.api = True
    with pytest.raises(BeforeEffectError):
        Env(tmp_path / "a", monkeypatch, send_error=err).request("backlog_add", {"title": "t"})
    with pytest.raises(RemoteOutcomeUnknown):
        Env(tmp_path / "b", monkeypatch, send_error=TimeoutError()).request("backlog_add", {"title": "t"})


def test_execution_failure_keeps_card_clickable_and_unknown_is_final(tmp_path, monkeypatch):
    # Red if: the card is voided after a pre-effect failure; an unknown outcome can be tapped again (duplicate mail)
    e = Env(tmp_path / "a", monkeypatch, status="failed")
    task = e.request("send_email", MAIL)["task_id"]
    e.click("do")
    assert e.state(task)["status"] == "waiting_for_confirmation"
    u = Env(tmp_path / "b", monkeypatch, status="unknown")
    task = u.request("send_email", MAIL)["task_id"]
    u.click("do")
    u.click("do", event="ev2")
    assert len(u.runs) == 1 and u.state(task)["status"] == "unknown"


def test_status_uses_later_readback_receipt(env):
    # Red if: a later read-back of the write graph confirms success but task_result still says unknown
    env.status = "unknown"
    task = env.request("send_email", MAIL)["task_id"]
    env.click("do")
    env.store = SimpleNamespace(get=lambda rid: SimpleNamespace(status="succeeded") if rid == f"mcp-confirm:{task}:do:1" else None)
    assert env.state(task)["status"] == "succeeded"
    with pytest.raises(BeforeEffectError):
        env.state("mc-000000000000")


def test_gateway_to_card_to_click_through_real_executor(tmp_path, monkeypatch):
    # Red if: params / identity / read-back don't connect along gateway → executor → card-sending capability (unit tests green, the whole broken)
    from gideon.core.executor import Executor
    from gideon.core.store import Store
    from gideon import decidegraph as DG
    from tests.test_mcpgw import body, get_tokens, make, rpc

    env = Env(tmp_path / "e", monkeypatch)
    monkeypatch.setattr(DG, "default_checkpoints", env.cps)
    monkeypatch.setattr(CF, "alex_target", lambda: (env.fs, SimpleNamespace(receive_id="on_w", id_type="union_id")))
    monkeypatch.setattr(CF, "_gate", lambda: env.gate)
    reg = C.load()
    seen = []

    def execute(cap, params, profile, rid):
        ex = Executor(reg, Store(tmp_path / "r.sqlite"), allow_disabled=True, allow_any_host=True,
                      checkpointer=lambda *a, **k: contextlib.nullcontext(FG.memory_checkpointer()), can_wait=False)
        o = ex.execute(cap, params, principal_kind="mcp", principal_id=profile, request_id=rid)
        seen.append((cap, o.status, o.message))
        return {"status": o.status, "message": o.message, "result": o.receipt.result if o.receipt else None}

    (tmp_path / "g").mkdir()
    gw, *_ = make(tmp_path / "g")
    gw.reg, gw.execute = reg, execute
    monkeypatch.setattr(gw, "_enabled", lambda _c: True)                     # the capability is disabled until accepted on real hardware; only the chain is checked here
    _, tk = get_tokens(gw, "owner")
    r = body(rpc(gw, tk["access_token"], "tools/call", {"name": "backlog_add", "arguments": {"title": "链路测试"}}))["result"]
    out = json.loads(r["content"][0]["text"])
    assert out["status"] == "confirm_card_sent", (r, seen)
    assert len(env.fs.sent) == 1 and env.value("do")[CF.BUTTON_KEY] == out["task_id"]
    got = body(rpc(gw, tk["access_token"], "tools/call", {"name": "task_result", "arguments": {"task_id": out["task_id"]}}, mid=2))["result"]
    assert json.loads(got["content"][0]["text"])["status"] == "waiting_for_confirmation", (got, seen)
    assert [c for c, *_ in seen] == ["mcpgw.confirm_request", "mcpgw.confirm_status"]


# ———— regressions from review comments (bl-3e358311) ————
@pytest.mark.parametrize("change", [lambda e: e.events[0].update(description="改过的备注"),
                                    lambda e: setattr(e, "etag", "etag-2")])   # the series changed elsewhere / HA not yet synced
def test_any_change_to_the_event_record_voids_the_card(env, change):
    # Red if: only title / time / location from HA's expansion are compared: notes or recurrence rule changed, or HA lagging, and it still executes
    task = env.request("calendar_delete_series", {"uid": "u-1", "occurrence": OCC})["task_id"]
    change(env)
    env.click("do")
    assert env.runs == [] and env.state(task)["status"] == "not_executed"


@pytest.mark.parametrize("tool,extra,event,why", [
    ("calendar_cancel_occurrence", {}, {"recurrence_id": "2026-12-21 18:00:00+00:00"}, "time was changed before"),
    ("calendar_move_occurrence", {"new_start": "2026-12-29T10:00:00-08:00"}, {"recurrence_id": "2026-12-27 18:00:00+00:00"}, "time was changed before"),
    ("calendar_update", {"scope": "occurrence", "title": "x"}, {"recurrence_id": "20261221T180000Z"}, "time was changed before"),
    ("calendar_delete", {}, {"recurrence_id": "2026-12-28 18:00:00+00:00"}, "occurrence of a recurring event"),
])
def test_occurrences_the_connector_would_mistarget_get_no_card(env, tool, extra, event, why):
    # Red if: a moved instance takes its current time as the original (hits another one); an RDATE-only series is deleted whole as a one-off
    env.events[0].update(event)
    with pytest.raises(BeforeEffectError, match=why):
        env.request(tool, {"uid": "u-1", "occurrence": OCC, **extra})
    assert env.fs.sent == []


def test_unmoved_recurring_instance_can_be_cancelled(env):
    # Red if: original start (UTC form) and current start are the same instant but treated as moved
    env.events[0]["recurrence_id"] = "2026-12-28 18:00:00+00:00"
    env.request("calendar_cancel_occurrence", {"uid": "u-1", "occurrence": OCC})
    env.click("do")
    assert env.runs[0][0] == "calendar.cancel_occurrence"


@pytest.mark.parametrize("tool,extra", [("calendar_move_occurrence", {"new_start": "2026-12-29T10:00:00-08:00"}),
                                        ("calendar_update", {"scope": "occurrence", "title": "x"})])
def test_all_day_single_occurrence_change_gets_no_card(env, tool, extra):
    # Red if: a single edit of an all-day event is written by the connector as a timed hour from 0:00 and reported as success
    env.events[:] = [{"uid": "u-2", "summary": "放假", "start": "2026-12-28", "end": "2026-12-29", "all_day": True}]
    with pytest.raises(BeforeEffectError, match="all-day"):
        env.request(tool, {"uid": "u-2", "occurrence": "2026-12-28", **extra})


def test_series_update_keeps_the_located_occurrence_and_recurring_never_follows_school(env):
    # Red if: occurrence is dropped -> the connector only searches the next 400 days, sends a card it can't apply; a recurring event is auto-switched to follow the school calendar
    env.request("calendar_update", {"uid": "u-1", "occurrence": OCC, "scope": "series", "title": "x"})
    env.click("do")
    assert env.runs[0][1]["occurrence"] == OCC
    from gideon.mcpgw import tools as T
    assert T.cap_params("calendar_create_recurring", {"title": "t"})["follows"] == "none"


def test_capability_refuses_callers_other_than_the_gateway(env):
    # Red if: calling this capability directly from chat / CLI bypasses the tier and card quota
    ctx = env.ctx()
    ctx.principal = "feishu:ou_x"
    with pytest.raises(BeforeEffectError, match="gateway"):
        CF.request({"tool": "backlog_add", "args": '{"title":"t"}'}, ctx)
    assert env.fs.sent == []


def test_other_instance_of_the_same_day_is_never_substituted(env):
    # Red if: the given start doesn't match and another one the same day stands in on the card (named and acted-on differ)
    with pytest.raises(BeforeEffectError, match="no event with this uid"):
        env.request("calendar_delete", {"uid": "u-1", "occurrence": "2026-12-28T15:00:00-08:00"})
    assert env.fs.sent == []


def test_all_day_event_can_be_targeted_by_its_date(env):
    # Red if: calendar_events returns a bare date for all-day events and using it to delete / edit is refused by param validation
    env.events[:] = [{"uid": "u-2", "summary": "放假", "start": "2026-12-28", "end": "2026-12-29", "all_day": True}]
    env.request("calendar_delete", {"uid": "u-2", "occurrence": "2026-12-28"})
    env.click("do")
    assert env.runs[0][0] == "calendar.delete_event" and env.runs[0][1]["start"].startswith("2026-12-28T00:00")


def test_revoked_authorization_voids_card_even_if_client_stays_registered(env):
    # Red if: /oauth/revoke or a refresh replay revoked this grant (client registration remains) and the old card still executes
    env.gate.issue(client=env.client, profile="owner", access_ttl=3600, refresh_ttl=86400, family="fam1")
    task = env.request("backlog_add", {"title": "t"}, family="fam1")["task_id"]
    env.gate.revoke_family("fam1")
    env.click("do")
    got = env.state(task)
    assert env.runs == [] and got["status"] == "not_executed" and "授权已经失效" in got["detail"]


@pytest.mark.parametrize("receipt,runs,status", [(None, 0, "skipped"), (object(), 1, "succeeded")])
def test_resume_after_crash_rechecks_only_if_executor_never_started(env, receipt, runs, status):
    # Red if: the process died between "pushing recorded" and entering the executor, and recovery still does the first write though the entry is killed;
    # conversely: what already entered the executor must not be reported "not executed" (replay the receipt by the original request_id)
    env.gate.set_kill(True)
    hooks = CF.Hooks(run=env.run, gate=env.gate, receipt=lambda rid: receipt)
    got, _ = hooks.execute({"choice": "do", "cap": "backlog.add", "params": {"title": "t"}, "request_id": "mcp-confirm:x:do:1"})
    assert got == status and len(env.runs) == runs


def test_unsent_card_is_reported_unknown_not_waiting(tmp_path, monkeypatch):
    # Red if: the send response was lost and queries keep saying "waiting for you" (mail cards don't expire = waiting forever on an undelivered card)
    from gideon.connectors._remote import RemoteOutcomeUnknown
    e = Env(tmp_path, monkeypatch, send_error=TimeoutError("read timed out"))
    with pytest.raises(RemoteOutcomeUnknown):
        e.request("send_email", MAIL)
    got = e.state(CF.task_id_for("rid-1"))
    assert got["status"] == "unknown" and "may not have reached" in got["detail"]


def test_confirm_writes_are_never_queued_for_background_retry():
    # Red if: a temporary failure before a calendar write goes to the background retry queue and runs outside the graph (no more target / kill-switch checks)
    from gideon.core import writeretry as WR
    for cid, kinds in WR.TABLE.items():
        for kind in kinds:
            assert WR.allowed(cid, kind, "r-1") and not WR.allowed(cid, kind, "mcp-confirm:mc-x:do:1"), (cid, kind)


def test_rdate_only_series_is_never_deleted_as_a_one_off_and_title_lock_uses_master(env):
    # Red if: a recurring series whose HA entries lack recurrence_id is deleted whole as a one-off; series delete locks on a separately renamed instance's title
    facts = CF._series_facts("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:u-1\r\nSUMMARY:主标题\r\nDTSTART:20261228T100000\r\n"
                             "RDATE:20270104T100000\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
    assert facts == {"recurring": True, "title": "主标题"}
    read = lambda what, p: {"events": [dict(EVENT)], "etag": "e", **facts}
    with pytest.raises(CF.Refused, match="occurrence of a recurring event"):
        CF.target_of("calendar_delete", {"uid": "u-1", "occurrence": OCC}, read)
    rows, _ = CF.target_of("calendar_delete_series", {"uid": "u-1", "occurrence": OCC}, read)
    assert CF.cap_params_at_send("calendar_delete_series", {}, rows)["title"] == "主标题"


@pytest.mark.parametrize("tool,args,why", [
    ("calendar_update", {"uid": "u-1", "occurrence": OCC, "scope": "series"}, "no field to change"),
    ("calendar_update", {"uid": "u-1", "occurrence": OCC, "scope": "following", "title": "x"}, "scope"),
])
def test_requests_that_cannot_run_as_shown_get_no_card(env, tool, args, why):
    # Red if: a card that must fail on tap; "following" rebuilds the series losing attendees / reminders
    with pytest.raises(BeforeEffectError, match=why):
        env.request(tool, args)
    assert env.fs.sent == []


def test_read_error_before_executor_keeps_card_retryable(env):
    # Red if: an error in the second pre-run re-check is closed as terminal "unknown" (it never entered the executor)
    def boom(what, p):
        raise TimeoutError("ssh alex@host")
    hooks = CF.Hooks(run=env.run, read=boom, gate=env.gate, receipt=lambda rid: None)
    got, why = hooks.execute({"choice": "do", "tool": "backlog_drop", "args": {"id": "bl-0123abcd"}, "target": [["排期", "x"]],
                              "request_id": "mcp-confirm:x:do:1"})
    assert got == "failed" and env.runs == [] and "alex@" not in why


def test_series_update_cannot_promise_a_new_date(env):
    # Red if: the card says moved to a new date but the connector only applies the clock time to the series -> approved and done differ
    read = lambda what, p: {"events": [dict(EVENT)], "etag": "e", "recurring": True, "title": "芭蕾课"}
    args = {"uid": "u-1", "occurrence": OCC, "scope": "series", "start": "2026-12-30T10:00:00-08:00"}
    with pytest.raises(CF.Refused, match="cannot change the date"):
        CF.target_of("calendar_update", args, read)
    CF.target_of("calendar_update", {**args, "start": "2026-12-28T11:00:00-08:00"}, read)
