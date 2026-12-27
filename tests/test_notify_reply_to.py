# -*- coding: utf-8 -*-
"""notify.owner_push goes back to the original thread: a live deal search Alex asked in an Elsa thread replies in that thread, never a new DM.

Red if: a new DM despite reply_to / reply not under the original message / not in_thread; network error not retried to the same target; retry changes uuid (would double send);
no DM fallback when every try is explicitly rejected / reason not recorded; DM fallback after a network error (could send two); still replying when the thread is on another bot; verify passes although readback is off thread;
owner_push doesn't hand reply_to to the exit; notifyclient drops the reply_to param. Fake Feishu throughout, no network.

Chinese by design: family-facing notification titles and bodies."""
from __future__ import annotations

import json
from types import SimpleNamespace as N

import pytest

from gideon import notifycat, notifyclient, notifyfeishu as NF
from gideon.connectors import notify
from gideon.connectors.feishu import FeishuError

ORIGIN = {"bot": "elsa", "message_id": "om_alex_q1", "thread_id": "omt_topic1", "root_id": "om_root1", "chat_id": "oc_p2p1"}


def _api(msg="rejected"):
    e = FeishuError(msg)
    e.api = True
    return e


class Fs:
    """errs: errors the reply raises in turn (success once used up); readback: mode ok / off / missing / error."""

    def __init__(self, errs=(), readback="ok", cards=True):
        self.errs, self.readback, self.cards = list(errs), readback, cards
        self.replies, self.sent = [], []
        self.anchor_sender, self.mode, self.tries = "ou_w_elsa", "p2p", []

    def chat_mode(self, chat_id):
        return self.mode

    def _reply(self, kind, mid, payload, key, in_thread):
        self.tries.append(kind)
        if self.errs:
            raise self.errs.pop(0)
        self.replies.append((kind, mid, key, in_thread))
        return {"message_id": f"om_r{len(self.replies)}", "thread_id": ORIGIN["thread_id"]}

    def reply_card(self, mid, card, *, key, in_thread=True):
        if not self.cards:
            raise _api("card rejected")
        return self._reply("card", mid, card, key, in_thread)

    def reply_text(self, mid, text, *, key, in_thread=True):
        return self._reply("text", mid, text, key, in_thread)

    def send_card(self, rid, card, *, key, id_type="open_id"):
        self.sent.append(("card", rid, key))
        return {"message_id": f"om_dm{len(self.sent)}", "thread_id": ""}

    def send_text(self, rid, text, *, key, id_type="open_id"):
        self.sent.append(("text", rid, key))
        return {"message_id": f"om_dm{len(self.sent)}", "thread_id": ""}

    def get_message_raw(self, mid):
        if mid == ORIGIN["message_id"]:           # check the original message before replying (check_anchor)
            return {"message_id": mid, "chat_id": ORIGIN["chat_id"], "sender": {"id": self.anchor_sender, "id_type": "open_id"}}
        if self.readback == "error":
            raise FeishuError("network error")
        if self.readback == "missing":
            return None
        if self.readback == "off":
            return {"message_id": mid, "thread_id": "omt_other", "parent_id": "om_x", "root_id": "om_x"}
        return {"message_id": mid, "chat_id": ORIGIN["chat_id"], "thread_id": ORIGIN["thread_id"], "parent_id": ORIGIN["message_id"],
                "root_id": ORIGIN["root_id"]}


def _reg():
    return N(principals=[N(kind="feishu", id="ou_w_elsa", actor="alex"), N(kind="feishu", id="ou_t_elsa", actor="sam")])


def _go(fs, tmp_path, reply_to=ORIGIN, cat="deals", sleeps=None, **kw):
    table = notifycat.load()
    return NF.deliver(table.categories[cat], table, title="撸毛 · 实时搜:西南 商白", body="搜到 3 条线索", rid="deals-live-j1",
                      reg=_reg(), fs_for=lambda bot: fs, sdir=tmp_path, reply_to=reply_to,
                      sleep=(sleeps.append if sleeps is not None else (lambda s: None)), **kw)


def test_reply_to_goes_into_original_topic_not_new_dm(tmp_path):
    # Red if: a new DM although there is a source thread / reply anchor isn't Alex's message / not in_thread
    fs = Fs()
    res = _go(fs, tmp_path)
    assert fs.sent == []
    assert fs.replies == [("card", "om_alex_q1", "deals-live-j1:alex:thread", True)]
    d = res.deliveries[0]
    assert d["via"] == "thread" and d["reply_to"] == "om_alex_q1" and d["readback"] == "ok" and "thread_error" not in d


def test_no_reply_to_still_dm_as_before(tmp_path):
    # Red if: behaviour changes when no thread is given (scheduled deals-watch / an explicit DM request)
    fs = Fs()
    res = _go(fs, tmp_path, reply_to=None)
    assert fs.replies == [] and [s[1] for s in fs.sent] == ["ou_w_elsa"] and res.deliveries[0]["via"] == "dm"


def test_network_error_retries_same_target_same_key(tmp_path):
    # Red if: network error not retried / retry changes target or uuid key (Feishu dedupes by uuid; a new key sends twice)
    fs, sleeps = Fs(errs=[FeishuError("timeout")]), []
    res = _go(fs, tmp_path, sleeps=sleeps)
    assert fs.replies == [("card", "om_alex_q1", "deals-live-j1:alex:thread", True)] and fs.sent == []
    assert sleeps == [NF.THREAD_RETRY_S] and res.deliveries[0]["readback"] == "ok"


def test_rejected_every_try_falls_back_to_dm_and_records_why(tmp_path):
    # original message recalled / bot not in chat: every try explicitly rejected (not sent) → fall back to DM and record why; red if not
    fs = Fs(errs=[_api("message recalled"), _api("message recalled")] * 2)      # card and text fallback each rejected, both times
    res = _go(fs, tmp_path)
    assert fs.replies == [] and [s[1] for s in fs.sent] == ["ou_w_elsa"]
    d = res.deliveries[0]
    assert d["via"] == "dm(thread-fallback)" and "recalled" in d["thread_error"] and "tried 2 times" in d["thread_error"]


def test_network_error_then_rejection_is_unknown_never_dm(tmp_path):
    # one network error = it may already be in the thread: DMing too would send two; red if so
    fs = Fs(errs=[FeishuError("timeout"), _api("rejected"), _api("rejected")])
    with pytest.raises(NF.NotifyUnknown):
        _go(fs, tmp_path)
    assert fs.sent == []


def test_card_timeout_then_rejection_never_falls_back_to_text(tmp_path):
    # card timed out (may be sent), retry rejected: switching to text (another uuid) would double send; red; report as unknown
    fs = Fs(errs=[FeishuError("timeout"), _api("rejected")])
    with pytest.raises(NF.NotifyUnknown):
        _go(fs, tmp_path)
    assert fs.replies == [] and fs.sent == []


def test_text_reply_timeout_is_not_retried(tmp_path):
    # the text exit splits / degrades itself (each part its own uuid), so rerunning after a timeout may double send; red; try once and report unknown
    fs = Fs(errs=[FeishuError("timeout")], cards=False)
    with pytest.raises(NF.NotifyUnknown):
        _go(fs, tmp_path)
    assert fs.tries == ["text"] and fs.sent == []


def test_dedup_same_thread_other_anchor_and_prior_dm_fallback():
    # resent in the same thread with another anchor message / last time fell back to DM despite a thread and this thread reply is swallowed as duplicate; red
    def rec(rt, via):
        return N(request_id="old", status="succeeded", params={"title": "t", "body": "b", "reply_to": json.dumps(rt)},
                 result={"deliveries": [{"to": "alex", "via": via, "message_id": "om_x"}]})
    other_anchor = {**ORIGIN, "message_id": "om_alex_q9"}

    def ctx(r):
        return N(store=N(recent_for_capability=lambda cap, since_iso: [r]), request_id="new")
    assert notify._recent_duplicate(ctx(rec(ORIGIN, "thread")), "t", "b", reply_to=json.dumps(other_anchor)) is not None
    assert notify._recent_duplicate(ctx(rec(ORIGIN, "dm(thread-fallback)")), "t", "b", reply_to=json.dumps(ORIGIN)) is None
    assert notify._recent_duplicate(ctx(rec(ORIGIN, "dm(thread-fallback)")), "t", "b") is not None


def test_group_category_dm_fallback_is_not_turned_into_reply(tmp_path):
    # group-thread category without DM fallback configured gets turned into a reply because of reply_to; red
    from dataclasses import replace
    table = notifycat.load()
    cat = replace(table.categories["deals"], feishu_to="group", thread="gideon-deals")
    table = replace(table, bots={**table.bots, "elsa": replace(table.bots["elsa"], group_chat_id="")})
    fs = Fs()
    res = NF.deliver(cat, table, title="t", body="b", rid="r9", reg=_reg(), fs_for=lambda bot: fs, sdir=tmp_path,
                     reply_to=ORIGIN, sleep=lambda s: None)
    assert fs.replies == [] and res.fallback == "dm" and "not replying in thread" in res.deliveries[0]["thread_error"]


def test_dedup_counts_dm_when_reply_would_not_happen(monkeypatch):
    # with images / bot mismatch only a DM goes out: the earlier identical DM must block this one; resending with another reply_to is red
    calls = []
    monkeypatch.setattr(NF, "deliver", lambda cat, table, **kw: calls.append(kw) or NF.Result(deliveries=[]))
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    old = N(request_id="old", status="succeeded", params={"title": "t", "body": "b", "category": "deals"},
            result={"deliveries": [{"to": "alex", "via": "dm", "message_id": "om_1"}]})
    ctx = N(store=N(recent_for_capability=lambda cap, since_iso: [old]), request_id="new", now=None)
    out = notify.owner_push({"title": "t", "body": "b", "category": "deals", "reply_to": json.dumps({**ORIGIN, "bot": "system"})}, ctx)
    assert out.get("deduped") is True and calls == []


def test_dedup_unknown_prior_matches_any_place_and_reports_via(monkeypatch):
    # last time had a thread but timed out (no delivery list, may have DMed): sending with another request_id is red; dedup result carries where it actually went
    unk = N(request_id="old", status="unknown", params={"title": "t", "body": "b", "reply_to": json.dumps({**ORIGIN, "bot": "system"})},
            result=None)
    ctx = N(store=N(recent_for_capability=lambda cap, since_iso: [unk]), request_id="new")
    assert notify._recent_duplicate(ctx, "t", "b") is not None
    assert notify._via(unk) == "" and notify._via(N(result={"deliveries": [{"via": "thread"}]})) == "thread"
    calls = []
    monkeypatch.setattr(NF, "deliver", lambda cat, table, **kw: calls.append(kw) or NF.Result(deliveries=[]))
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    old = N(request_id="old", status="succeeded", params={"title": "t", "body": "b", "category": "deals", "reply_to": json.dumps(ORIGIN)},
            result={"deliveries": [{"to": "alex", "via": "thread", "message_id": "om_1"}]})
    out = notify.owner_push({"title": "t", "body": "b", "category": "deals", "reply_to": json.dumps(ORIGIN), "images": "[]"},
                            N(store=N(recent_for_capability=lambda cap, since_iso: [old]), request_id="new"))
    # images="[]" taken as having images (dedup as DM) → this same-thread reply isn't recognised as duplicate; red
    assert out["deduped"] is True and out["dedup_via"] == "thread" and calls == []


def test_verbatim_category_dedup_ignores_reply_to(monkeypatch):
    # verbatim relays don't reply in thread: changing reply_to to bypass the 24h same-text dedup and resend is red
    calls = []
    monkeypatch.setattr(NF, "deliver", lambda cat, table, **kw: calls.append(kw) or NF.Result(deliveries=[]))
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    old = N(request_id="old", status="succeeded", params={"title": "t", "body": "b", "category": "shared.local-llm"},
            result={"deliveries": [{"to": "alex", "via": "dm", "message_id": "om_1"}]})
    ctx = N(store=N(recent_for_capability=lambda cap, since_iso: [old]), request_id="new", now=None)
    out = notify.owner_push({"title": "t", "body": "b", "category": "shared.local-llm", "reply_to": json.dumps(ORIGIN)}, ctx)
    assert out.get("deduped") is True and calls == []


@pytest.mark.parametrize("who,mode", [("ou_t_elsa", "p2p"), ("ou_w_elsa", "group")])
def test_anchor_not_alex_p2p_is_not_replied(tmp_path, who, mode):
    # reply_to points at Sam's message / a group message: replying would put an Alex-only result where others see it; red
    fs = Fs()
    fs.anchor_sender, fs.mode = who, mode
    res = _go(fs, tmp_path)
    assert fs.replies == [] and [s[1] for s in fs.sent] == ["ou_w_elsa"] and res.deliveries[0]["thread_error"]


def test_dedup_only_same_topic():
    # same text sent by DM / another thread, and this thread's reply swallowed by the 24h dedup; red
    def rec(rt):
        return N(request_id="old", status="succeeded", result={}, params={"title": "t", "body": "b", **({"reply_to": rt} if rt else {})})
    store = N(recent_for_capability=lambda cap, since_iso: [rec(None)])
    ctx = N(store=store, request_id="new", now=None)
    assert notify._recent_duplicate(ctx, "t", "b", reply_to=json.dumps(ORIGIN)) is None
    assert notify._recent_duplicate(ctx, "t", "b") is not None
    store2 = N(recent_for_capability=lambda cap, since_iso: [rec(json.dumps(ORIGIN))])
    assert notify._recent_duplicate(N(store=store2, request_id="new"), "t", "b", reply_to=json.dumps(ORIGIN)) is not None


def test_topic_in_other_bot_is_not_replied(tmp_path):
    # thread is on the system bot while Elsa sends this category: Elsa can't reply to it, should DM as usual and say so
    fs = Fs()
    res = _go(fs, tmp_path, reply_to={**ORIGIN, "bot": "system"})
    assert fs.replies == [] and len(fs.sent) == 1 and "system" in res.deliveries[0]["thread_error"]


def test_garbage_reply_to_falls_back_to_dm(tmp_path):
    # ids spliced into the API path without validation; red
    fs = Fs()
    res = _go(fs, tmp_path, reply_to={"bot": "elsa", "message_id": "../../chats/x"})
    assert fs.replies == [] and len(fs.sent) == 1 and "malformed" in res.deliveries[0]["thread_error"]


def test_card_refused_reply_falls_back_to_text_in_same_topic(tmp_path):
    # card rejected, text fallback goes to DM / not in the original thread; red
    fs = Fs(cards=False)
    _go(fs, tmp_path)
    assert fs.replies == [("text", "om_alex_q1", "deals-live-j1:alex:thread", True)] and fs.sent == []


@pytest.mark.parametrize("mode,want", [("off", "not-in-thread"), ("missing", "missing"), ("error", "error:FeishuError")])
def test_readback_off_topic_makes_verify_fail(tmp_path, mode, want):
    # readback off thread / unreadable still counted as delivered; red (unknown, never rerun)
    res = _go(Fs(readback=mode), tmp_path)
    assert res.deliveries[0]["readback"] == want
    ok, _ = notify.verify_push({}, {"channel": "feishu", "ok": True, **res.as_dict()}, None)
    assert ok is False


def test_readback_in_topic_verifies(tmp_path):
    # readback really in thread yet verify fails (unknown every time); red
    res = _go(Fs(), tmp_path)
    ok, ev = notify.verify_push({}, {"channel": "feishu", "ok": True, **res.as_dict()}, None)
    assert ok is True and ev["readback"] == ["ok"]


def test_owner_push_hands_reply_to_to_feishu_exit(monkeypatch):
    # owner_push doesn't hand reply_to to the Feishu exit; red
    calls = []

    def fake(cat, table, **kw):
        calls.append(kw)
        return NF.Result(deliveries=[{"to": "alex", "via": "thread", "message_id": "om_r1", "thread_id": "omt_topic1"}])
    monkeypatch.setattr(NF, "deliver", fake)
    monkeypatch.setattr("gideon.config.registry", lambda: _reg())
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    ctx = N(store=None, request_id="rid-1")
    out = notify.owner_push({"title": "t", "body": "b", "category": "deals", "reply_to": json.dumps(ORIGIN)}, ctx)
    assert out["channel"] == "feishu" and json.loads(calls[0]["reply_to"]) == ORIGIN


def test_notifyclient_passes_reply_to_param(monkeypatch):
    # notifyclient.push drops reply_to; red
    got = {}

    class Ex:
        def __init__(self, *a, **k):
            pass

        def execute(self, cap, params, **kw):
            got.update(params)
            return N(status="succeeded", message="")
    monkeypatch.setattr("gideon.core.executor.Executor", Ex)
    monkeypatch.setattr("gideon.core.store.Store", lambda *a, **k: None)
    assert notifyclient.push("t", "b", "deals", "rid-2", reply_to=ORIGIN) == "succeeded"
    assert json.loads(got["reply_to"]) == ORIGIN
    got.clear()
    notifyclient.push("t", "b", "deals", "rid-3")
    assert "reply_to" not in got


def test_notifyclient_result_gets_deliveries(monkeypatch):
    # caller can't get where it actually went (thread / DM fallback); red
    class Ex:
        def __init__(self, *a, **k):
            pass

        def execute(self, cap, params, **kw):
            return N(status="succeeded", message="", receipt=N(result={"deliveries": [{"via": "thread"}]}))
    monkeypatch.setattr("gideon.core.executor.Executor", Ex)
    monkeypatch.setattr("gideon.core.store.Store", lambda *a, **k: None)
    got = {}
    assert notifyclient.push("t", "b", "deals", "rid-4", reply_to=ORIGIN, result=got) == "succeeded"
    assert got["deliveries"] == [{"via": "thread"}]
