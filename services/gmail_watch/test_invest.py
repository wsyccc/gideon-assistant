# -*- coding: utf-8 -*-
"""Trade-recording hook."""
from __future__ import annotations

from datetime import datetime

from services.gmail_watch.test_quiet import CONF2, WS
from services.gmail_watch.test_watch import TODAY, Env, W, msg


def run_inv(e, p, invest):
    return W.run(now=datetime(2026, 11, 5, 10, 0, tzinfo=W.TZ), connect=lambda: e.conn, classify=e.classify, web=e.web, push=e.push, alert_push=e.alert_push,
                 cal_write=e.cal_write, state_path=p, today=TODAY, conf=CONF2, invest=invest)


def test_muted_confirmation_still_booked_and_retry_not_marked_seen(tmp_path):
    # Red if: invest runs after mute (muted confirmations go unrecorded); a recording retry still marks the mail seen (never backfilled)
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"verdict": "quiet", "reason": "例行"})  # model verdict fixture (Chinese, as the model returns)
    calls, mode = [], ["ok"]

    def invest(h, body):
        calls.append(h["message_id"])
        return ("retry", 0) if mode[0] == "retry" else (("recorded", 1) if h["from_addr"] == WS else ("not_candidate", 0))
    run_inv(e, p, invest)
    e.conn.mails[2] = msg("<2@x>", frm=WS, subj="order filled", text="ok")
    mode[0] = "retry"
    assert run_inv(e, p, invest) == 1 and "<2@x>" not in W.load_state(p)["seen"]
    mode[0] = "ok"
    assert run_inv(e, p, invest) == 0
    assert "<2@x>" in W.load_state(p)["seen"] and e.pushes == [] and calls.count("<2@x>") == 2
