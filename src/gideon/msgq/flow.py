# -*- coding: utf-8 -*-
"""Processing graph for one batch of messages (manual docs/design/msg-queue.md). The resume point = the queue table row (re-claimed when the lease expires), no checkpoint.

check ─ last run sent a reply and was then cut off? → note (just say so, ⛔ don't redo or reply twice)
      └→ handle ─ ok → finish (mark done; ones voided by a new message meanwhile go back to be merged)
                └ raise → retry (back to the queue within the limit) → over it give_up (tell the sender + alert)
"""
from __future__ import annotations

from typing import Any, TypedDict

from ..adapters import flowgraph as FG

FLOW_NAME = "msg-batch"


class BatchState(TypedDict, total=False):
    batch: Any
    tag: str
    error: str
    outcome: str


class BatchFlow:
    """io: handle(batch) → tag, interrupted(batch), finish(batch, tag) → result, fail(batch, error) → retry/dead/lost,
    give_up(batch)。"""

    def __init__(self, io):
        self.io = io
        self.app = FG.build(
            BatchState,
            {"check": self.check, "note": self.note, "handle": self.handle, "finish": self.finish,
             "retry": self.retry, "give_up": self.give_up},
            entry="check",
            edges=[("note", "finish"), ("finish", FG.END), ("give_up", FG.END)],
            branches={"check": (self.after_check, {"interrupted": "note", "fresh": "handle"}),
                      "handle": (self.after_handle, {"ok": "finish", "error": "retry"}),
                      "retry": (self.after_retry, {"dead": "give_up", "again": FG.END})},
            name=FLOW_NAME)

    def check(self, state: BatchState) -> dict:
        return {}

    def after_check(self, state: BatchState) -> str:
        b = state["batch"]
        return "interrupted" if b.attempts > 1 and b.sends else "fresh"

    def note(self, state: BatchState) -> dict:
        self.io.interrupted(state["batch"])
        return {"tag": "interrupted"}

    def handle(self, state: BatchState) -> dict:
        try:
            return {"tag": str(self.io.handle(state["batch"]) or ""), "error": ""}
        except Exception as e:  # any handling error takes the retry branch, ⛔ never crashes the worker thread
            print(f"msgq: handling {state['batch'].id} raised {type(e).__name__}: {str(e)[:200]}", flush=True)
            return {"error": f"{type(e).__name__}"}

    def after_handle(self, state: BatchState) -> str:
        return "error" if state.get("error") else "ok"

    def finish(self, state: BatchState) -> dict:
        return {"outcome": self.io.finish(state["batch"], state.get("tag", ""))}

    def retry(self, state: BatchState) -> dict:
        return {"outcome": self.io.fail(state["batch"], state["error"])}

    def after_retry(self, state: BatchState) -> str:
        return "dead" if state.get("outcome") == "dead" else "again"

    def give_up(self, state: BatchState) -> dict:
        self.io.give_up(state["batch"])
        return {}

    def run(self, batch) -> str:
        return self.app.invoke({"batch": batch}).get("outcome", "")
