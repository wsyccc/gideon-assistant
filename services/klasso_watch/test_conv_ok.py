# -*- coding: utf-8 -*-
"""Per-conversation complete rounds (conv_ok, used by gmail for per-conversation cross-checks) + stuck ok_ts alert.
Split out of test_api.py (per-file reading budget). Fake fetch / push / clock throughout, no network.
Each test comment states the failure it guards against."""
from __future__ import annotations

import json

from services.klasso_watch.test_api import A, CID, NEW, NOW, OLD, W, Env, api_msgs, body, conv, gmsg


# ---------------------------------------------------------------- per-conversation complete rounds (conv_ok) + stuck ok_ts alert

def _round(e, convs, now, **extra):
    d = {"feed": "Post Feed\n", "notifications": "Notifications\n", "convs": convs, "conv_sigs": [c["sig"] for c in convs],
         "feed_images": [], **extra}
    return W.run(fetch=lambda known: d, summarize=e.summarize, push=e.push, state_path=e.state, today=now.date(), sleep=lambda s: None,
                 download=e.download, alert_push=e.alert, now=lambda: now)


def _base(e):
    """Baseline round + one complete round (ok_ts = NOW)."""
    _round(e, [conv("A", [OLD])], NOW.replace(hour=10))
    _round(e, [conv("A", [OLD])], NOW)
    assert json.loads(e.state.read_text())["ok_ts"] == NOW.timestamp()


def test_conv_ok_advances_for_read_conversation_while_ok_ts_stuck(tmp_path):
    # Guards: when other conversations fail to open (conv_unopened) and the round's ok_ts stalls, a conversation that was
    # fully read via the API with its new messages pushed must still record conv_ok (otherwise gmail, seeing only ok_ts,
    # re-pushes it as a fallback); and ok_ts itself must not advance (the other conversations really were not read).
    e = Env(tmp_path)
    _base(e)
    ok0 = json.loads(e.state.read_text())["ok_ts"]
    t1 = NOW.replace(hour=13)
    _round(e, [conv("B", [OLD, NEW])], t1, conv_unopened=4)
    st = json.loads(e.state.read_text())
    assert len(e.pushed) == 1 and st["ok_ts"] == ok0 and st["conv_ok"][CID]["t"] == t1.timestamp()
    assert st["conv_ok"][CID]["n"] == 2 and st["conv_ok"][CID]["old"] == W._iso("2026-10-20T20:00:00.100+00:00")


def test_conv_ok_not_advanced_when_its_message_was_not_pushed(tmp_path):
    # Guards: recording conv_ok even though this conversation's new message failed to push (deferred to next round) ->
    # gmail would cancel the mail against older evidence, leaving only klasso-watch retries.
    e = Env(tmp_path)
    _base(e)
    e.push = lambda t, b, rid, images=(): "failed"
    t1 = NOW.replace(hour=13)
    _round(e, [conv("B", [OLD, NEW])], t1)
    assert json.loads(e.state.read_text()).get("conv_ok", {}).get(CID, {}).get("t", 0) < t1.timestamp()    # only the baseline round's value


def test_ok_ts_stuck_over_3h_alerts_alex_once_with_reason(tmp_path):
    # Guards: ok_ts stuck for hours with nobody noticing (gmail then re-pushes every Klasso mail as a fallback);
    # alerting every round; alerts that don't say where it is stuck; alerting within 3h (one or two failed rounds are common).
    e = Env(tmp_path)
    _base(e)
    e.alerts.clear()
    _round(e, [], NOW.replace(hour=14), conv_unopened=4)                   # stuck 2h: silent
    assert e.alerts == []
    bodies = []
    e.alert = lambda t, b, rid: (e.alerts.append(t), bodies.append((b, rid)), "succeeded")[2]
    _round(e, [], NOW.replace(hour=15, minute=15), conv_unopened=4)        # stuck 3h15m: alert once
    _round(e, [], NOW.replace(hour=15, minute=30), conv_unopened=4)        # same stall: no repeat
    # Alert title/body are read by the owner (Chinese by design).
    assert e.alerts == ["Klasso 监看好几个小时没完整跑完一轮"]
    assert "列表 4 个会话点不开" in bodies[0][0] and "兜底再推" in bodies[0][0] and bodies[0][1].startswith("klasso-alert-okstale-")
    _round(e, [], NOW.replace(hour=16))                                     # recovered: ok_ts advances
    _round(e, [], NOW.replace(hour=19, minute=30), conv_unopened=1)        # stuck 3.5h again: a new stall, alert again
    assert len(e.alerts) == 2


def test_ok_ts_stale_alert_failed_send_retried_next_round(tmp_path):
    # Guards: a failed alert send being recorded as delivered -> the owner never learns about this stall.
    e = Env(tmp_path)
    _base(e)
    e.alerts.clear()
    rids = []
    e.alert = lambda t, b, rid: (e.alerts.append(t), rids.append(rid), "failed")[2]
    _round(e, [], NOW.replace(hour=16), conv_unopened=4)
    e.alert = lambda t, b, rid: (e.alerts.append(t), rids.append(rid), "succeeded")[2]
    _round(e, [], NOW.replace(hour=16, minute=15), conv_unopened=4)
    _round(e, [], NOW.replace(hour=16, minute=30), conv_unopened=4)
    assert len(e.alerts) == 2 and rids[0] != rids[1]          # one request_id per attempt (reusing one would make the executor replay the failed receipt)


def test_conv_ok_not_refreshed_by_unchanged_list_signature(tmp_path):
    # Guards: refreshing conv_ok.t merely because the list signature is unchanged -- a new message with the same minute and
    # preview keeps the same signature and was not read, so gmail would cancel its mail against the previous record.
    e = Env(tmp_path)
    _base(e)
    t1, t2 = NOW.replace(hour=13), NOW.replace(hour=13, minute=15)
    _round(e, [conv("B", [OLD, NEW])], t1, conv_unopened=4)
    _round(e, [], t2, conv_sigs=["B"], conv_unopened=4)                     # signature B unchanged, not opened
    assert json.loads(e.state.read_text())["conv_ok"][CID]["t"] == t1.timestamp()


def test_conv_ok_page_count_includes_removed_messages(tmp_path):
    # Guards: dropping removed messages when counting, so a full page (15 of 20 removed) records n=5 -> gmail thinks it has the whole conversation.
    e = Env(tmp_path)
    _base(e)
    c = {**conv("B", [OLD, NEW]), "api_page": 20}
    _round(e, [c], NOW.replace(hour=13))
    assert json.loads(e.state.read_text())["conv_ok"][CID]["n"] == 20
    assert A.edge_count(body([OLD, NEW, gmsg("msg.GONE", "x", "2026-10-21T00:00:00", removed=True)])) == 3 and A.edge_count("x") == 0


def test_preview_only_pushed_message_is_not_evidence(tmp_path):
    # Guards: treating a new message for which the API gave only a preview (no full text) as handled evidence -> a truncated
    # preview is pushed while gmail marks the full-text mail as handled (including later re-reads that still only have the preview).
    e = Env(tmp_path)
    _base(e)
    # Chinese preview text = realistic class-feed content (family-facing).
    pv = {"message": {**NEW["message"], "content": None, "contentPreview": "家长会后通知:附件是11月日历…"}}
    _round(e, [conv("B", [OLD, pv])], NOW.replace(hour=13))
    st = json.loads(e.state.read_text())
    sk = W.sent_key(CID, api_msgs([OLD, pv])[-1])
    assert len(e.pushed) == 1 and sk in st["msg_seen"] and sk in st["unpushed"]


def test_ok_ts_never_set_after_baseline_still_alerts_after_3h(tmp_path):
    # Guards: conversations keep failing to open after the baseline, so ok_ts was never set -> the stall check returns early
    # every round and never alerts.
    e = Env(tmp_path)
    _round(e, [conv("A", [OLD])], NOW.replace(hour=9))                      # baseline round (does not write ok_ts)
    e.alerts.clear()
    _round(e, [], NOW.replace(hour=10), conv_unopened=4)
    _round(e, [], NOW.replace(hour=12), conv_unopened=4)
    assert e.alerts == []
    _round(e, [], NOW.replace(hour=13, minute=15), conv_unopened=4)        # stuck 3h15m counting from the 10:00 round
    _round(e, [], NOW.replace(hour=13, minute=30), conv_unopened=4)
    assert e.alerts == ["Klasso 监看好几个小时没完整跑完一轮"]


def test_ok_stale_alert_recorded_before_send_and_replayed_after_crash(tmp_path):
    # Guards: process dies after the alert is sent but before state is saved -> next round sends a duplicate with a new
    # request_id / body; or "alerted" is recorded first and the process dies before sending -> this stall is never reported.
    e = Env(tmp_path)
    _base(e)
    calls = []

    def crash(t, b, rid):
        calls.append((t, b, rid, json.loads(e.state.read_text())["ok_stale"]["st"]))
        raise KeyboardInterrupt                                 # process dies at the moment of sending
    e.alert = crash
    try:
        _round(e, [], NOW.replace(hour=15, minute=15), conv_unopened=4)
    except KeyboardInterrupt:
        pass
    e.alert = lambda t, b, rid: (calls.append((t, b, rid, None)), "succeeded")[1]
    _round(e, [], NOW.replace(hour=16, minute=45), conv_unopened=4)        # next round: resend verbatim (same request_id and body -> executor replays the receipt)
    _round(e, [], NOW.replace(hour=17), conv_unopened=4)
    assert len(calls) == 2 and calls[0][3] == "sending" and calls[0][:3] == calls[1][:3]


def test_conv_ok_empty_page_does_not_cover_earlier_mail(tmp_path):
    # Guards: when the parser drops the whole first page (removed / no id), msgs is empty and old is recorded as 0 -> gmail
    # treats this page as covering any mail.
    e = Env(tmp_path)
    _base(e)
    t1 = NOW.replace(hour=13)
    _round(e, [{**conv("B", []), "api_page": 20}], t1)
    v = json.loads(e.state.read_text())["conv_ok"][CID]
    assert v["old"] == t1.timestamp() and v["n"] == 20
    bad = {"message": {**NEW["message"], "createDate": "not-a-date"}}       # unparseable timestamp: treat as a full page starting now (no short-page shortcut)
    _round(e, [conv("C", [OLD, bad])], NOW.replace(hour=14))
    v = json.loads(e.state.read_text())["conv_ok"][CID]
    assert v["n"] == W.API_PAGE_MSGS and v["old"] == NOW.replace(hour=14).timestamp()


def test_legacy_preview_only_seen_by_id_goes_to_unpushed(tmp_path):
    # Guards: a preview-only message marked seen by API id before the upgrade is skipped before the preview_only check on
    # re-read -> never enters unpushed, and gmail takes the new conv_ok as full-text handled evidence.
    e = Env(tmp_path)
    _base(e)
    pv = {"message": {**NEW["message"], "content": None, "contentPreview": "家长会后通知:附件是11月日历…"}}
    st = json.loads(e.state.read_text())
    sk = W.sent_key(CID, api_msgs([OLD, pv])[-1])
    st["msg_seen"] += ["api:msg.NEW", sk]
    e.state.write_text(json.dumps(st))
    _round(e, [conv("B", [OLD, pv])], NOW.replace(hour=13))
    assert e.pushed == [] and sk in json.loads(e.state.read_text())["unpushed"]


def test_conv_ok_not_recorded_when_page_has_idless_message(tmp_path):
    # Guards: recording conv_ok when the page holds a non-removed message without an id (dropped by the parser, never pushed
    # or recorded) -> its notification mail gets cancelled against another pushed record close in time.
    e = Env(tmp_path)
    _base(e)
    t1 = NOW.replace(hour=13)
    _round(e, [{**conv("B", [OLD, NEW]), "api_idless": 1}], t1)
    st = json.loads(e.state.read_text())
    assert st["conv_ok"].get(CID, {}).get("t", 0) < t1.timestamp()
    assert st["ok_ts"] == NOW.timestamp() and "B" not in st["conv_sigs"]       # round ok_ts does not advance, signature not recorded (re-read next round)
    noid = json.dumps({"data": {"conversation": {"conversation": {"id": CID, "messagesConnection": {"edges": [
        {"message": {"content": "x", "isRemoved": False}}, {"message": {"content": "y", "isRemoved": True}}, {"message": None}, OLD]}}}}})
    assert A.idless_count(noid) == 2 and A.idless_count("x") == 0                  # a null message (partial GraphQL error) counts too
