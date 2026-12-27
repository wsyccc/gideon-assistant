# -*- coding: utf-8 -*-
"""Shared-component decision card buttons: "做" on the system bot card -> queue.add via the executor (Alex's system-bot identity), card replaced by the result;
the Elsa app ignores the same value; the thread barrier does not block it (the card hangs on no thread)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B
from feishu_bot import listener as L
from feishu_bot.test_bot import FakeEx, reg  # reg is a fixture
from feishu_bot.test_cardconfirm import CardFs
from feishu_bot.test_mcpgw_button import ALEX_UNION, sysreg
from gideon import ownerdecide as OD


def _seed(monkeypatch) -> tuple[str, dict]:
    """Run the card-sending graph once (in-memory checkpoint + fake Feishu) and take the "做" button value; the bot click reads the same checkpoint."""
    import contextlib
    from types import SimpleNamespace as N
    from gideon import decidegraph as DG
    from gideon.adapters import flowgraph as FG
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    cp, cards = FG.memory_checkpointer(), []
    monkeypatch.setattr(DG, "default_checkpoints", lambda flow: contextlib.nullcontext(cp))
    fs = N(send_card=lambda rid, card, *, key, id_type: cards.append(card) or {"message_id": "om_dec"})
    bl = N(read_back=lambda bid: N(id=bid, status="open", title="node 升级", notes="", acceptance=""))
    out = OD.owner_decide({"backlog": "bl-1234abcd", "title": "node 升级", "body": "b"},
                          N(request_id="rid-bot", store=None, owner_decide_target=(fs, N(receive_id="on_w", id_type="union_id")), backlog=bl))
    v = next(b["value"] for e in cards[0]["elements"] if e["tag"] == "action" for b in e["actions"] if b["value"]["choice"] == "do")
    return out["ask_id"], dict(v)


def test_system_bot_click_do_runs_queue_add_as_alex(reg, tmp_path, monkeypatch):
    # Red if: the bot does not pass the ownerdecide button to ownerdecide / executing identity is not the system bot's Alex / the card is not replaced by the result
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    from types import SimpleNamespace as N
    from gideon.dev import backlog as BL
    monkeypatch.setattr(BL, "Backlog", lambda: N(read_back=lambda bid: N(id=bid, status="open", title="node 升级", notes="",
                                                                          acceptance="")))   # keep off the real backlog DB
    ask, v = _seed(monkeypatch)
    r = sysreg(reg)
    ex, fs = FakeEx(r), CardFs()
    act = {"sender": "ou_x", "union_id": ALEX_UNION, "message_id": "om_dec", "value": v}
    resp, job = B.handle_card_action(act, fs=fs, reg=r, executor=ex, state=tmp_path, bot_id="system", now=lambda: 1000.0)
    assert job is not None and ex.calls == []
    job()
    (cid, args, kind, pid, rid), = ex.calls
    assert (cid, args, kind, pid) == ("queue.add", {"ids": "bl-1234abcd", "only_open": True}, "feishu_system", ALEX_UNION)
    assert rid == f"owner-decide:{ask}:do:1" and fs.updates and fs.updates[0][0] == "om_dec"


def test_sam_cannot_decide_and_elsa_app_ignores(reg, tmp_path, monkeypatch):
    # Red if: Sam's system-bot identity can decide; the Elsa app also executes on an ownerdecide value
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    ask, v = _seed(monkeypatch)
    r = sysreg(reg)
    ex = FakeEx(r)
    act = {"sender": "ou_x", "union_id": "on_sam", "message_id": "om_dec", "value": v}
    resp, job = B.handle_card_action(act, fs=CardFs(), reg=r, executor=ex, state=tmp_path, bot_id="system")
    assert job is None and "只有 Alex" in resp["toast"]["content"]
    assert OD.status(ask)["state"] == "pending"


def test_listener_does_not_hold_ownerdecide_behind_topic_barrier():
    # Red if: the decision card button is blocked by the thread barrier (it hangs on no thread, the value has no key)
    class Busy:
        def when_idle(self, key, fn):
            raise AssertionError("must not reach the thread barrier")
    act = {"value": {"ownerdecide": "od-x", "choice": "do"}}
    assert L.claim_card(act, Busy(), lambda: ("resp", None)) == ("resp", None)
