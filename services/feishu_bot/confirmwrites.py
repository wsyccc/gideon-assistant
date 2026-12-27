# -*- coding: utf-8 -*-
"""Run a confirmed batch, releasing calendar writes after verified mail delivery."""
from __future__ import annotations

from typing import TypedDict

from feishu_bot import mailreply as MR
from gideon.adapters import flowgraph as FG


class Delivery(TypedDict):
    mail_ok: bool


def run(items: list[dict], execute, skip) -> None:
    """Call execute(item) → status. The executor owns each write's receipt and replay."""
    if not MR.sends_mail(items) or not any(map(MR.calendar_write, items)):
        for item in items:
            execute(item)
        return

    def send_mail(_state: Delivery) -> Delivery:
        statuses = [execute(item) for item in items if item["cap"] in MR.SENDS]
        return {"mail_ok": all(s == "succeeded" for s in statuses)}

    def finish(state: Delivery) -> dict:
        for item in items:
            if item["cap"] in MR.SENDS:
                continue
            if MR.calendar_write(item) and not state["mail_ok"]:
                skip()
            else:
                execute(item)
        return {}

    graph = FG.build(Delivery, {"send_mail": send_mail, "finish": finish},
                     entry="send_mail", edges=[("send_mail", "finish"), ("finish", FG.END)], name="confirmwrites")
    graph.invoke({"mail_ok": False})
