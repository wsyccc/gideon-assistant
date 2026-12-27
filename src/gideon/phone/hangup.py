# -*- coding: utf-8 -*-
"""Incoming-call hangup graph `phone-hangup`: confirm ringing -> hang up -> read back -> hang up again if still ringing (3 times in all) -> unknown goes to the owner.

No checkpoint: a call lasts only tens of seconds; after a process death, restarting and looking at the live state is enough.
"""
from __future__ import annotations

from typing import Any, TypedDict

from ..adapters import flowgraph as FG
from .guardlib import phoneguard

MAX_PRESS = 3          # first + at most 2 retries
SETTLE_S = 1.0


class HangupState(TypedDict, total=False):
    io: Any            # .shell(cmd) -> str (ungated low-level execution), .sleep(sec)
    call: int          # last call state read (None = unreadable)
    tries: int
    outcome: str       # ended / gone / unknown


def check(s: HangupState) -> dict:
    """Only a really idle state counts as "already gone"; turned into in-call / unreadable = unknown, tell the owner."""
    call = phoneguard.parse_call_state(s["io"].shell(phoneguard.CALL_PROBE))
    outcome = "" if call == phoneguard.RINGING else "gone" if call == phoneguard.IDLE else "unknown"
    return {"call": call, "tries": 0, "outcome": outcome}


def press(s: HangupState) -> dict:
    """Confirming it is still ringing and sending the key are one command on the phone (`END_RINGING`)."""
    phoneguard.end_ringing_call(s["io"].shell)
    return {"tries": s["tries"] + 1}


def readback(s: HangupState) -> dict:
    s["io"].sleep(SETTLE_S)
    call = phoneguard.parse_call_state(s["io"].shell(phoneguard.CALL_PROBE))
    if call == phoneguard.IDLE:
        return {"call": call, "outcome": "ended"}
    return {"call": call, "outcome": "" if call == phoneguard.RINGING and s["tries"] < MAX_PRESS else "unknown"}


def after_check(s: HangupState) -> str:
    return "ringing" if s["call"] == phoneguard.RINGING else "gone"


def after_readback(s: HangupState) -> str:
    return s["outcome"] or "again"


def build():
    return FG.build(HangupState, {"check": check, "press": press, "readback": readback}, entry="check",
                    edges=[("press", "readback")],
                    branches={"check": (after_check, {"ringing": "press", "gone": FG.END}),
                              "readback": (after_readback, {"ended": FG.END, "unknown": FG.END, "again": "press"})},
                    name="phone-hangup")


_APP = None


def run(io) -> dict:
    """-> {"outcome": ended / gone / unknown, "tries": n, "call": last state}."""
    global _APP
    if _APP is None:
        _APP = build()
    out = _APP.invoke({"io": io})
    return {k: out.get(k) for k in ("outcome", "tries", "call")}
