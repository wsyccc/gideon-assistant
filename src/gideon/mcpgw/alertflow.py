# -*- coding: utf-8 -*-
"""Send graph AlertFlow for public MCP gateway alerts (spec docs/design/notify-flow.md, alert semantics public-mcp.md).

`cli._alert_send` is a thin shell over this graph. One alert = one Lark one-tap-shutdown card to Alex; the fallback chain is named edges:
journal →[already switched to push → push | card first sent beyond Feishu's dedupe window → finish | new → prepare]
prepare (recipient + token) →[ok → card | Feishu itself unusable → push (Bark category only) | card may already be out → finish (raise)]
card →[sent → finish | Feishu explicitly rejected → push (Feishu text DM category, Bark only if Feishu is fully down) | outcome unknown → finish (raise)]
push → finish. All branches join at `finish`; errors are re-raised by the shell to Alerter (it counts and retries later).

Record before acting (`mark`; a failed write = AlertJournalError stops at that step); card uuid comes from rid (Feishu dedupes), push request_id = rid + attempt number.
No checkpointer: the ledger (Alerter's pending / channel record) is the cross-run state; never resend by rerunning the graph.
"""
from __future__ import annotations

import sys
import time
from typing import Any, Callable, TypedDict

from ..adapters import flowgraph as FG

FLOW = "mcpgw-alert"
CARD_DEDUPE_S = 3000.0   # Feishu dedupes a uuid for 1 hour; 10-minute margin: resending the same uuid later may add a second message


def lark_rejected(e) -> bool:
    """Did Feishu **explicitly reject** it (not sent)? The connector marks only Feishu business error codes (≥ `feishu.LARK_CODE_MIN`) as api;
    non-JSON HTTP errors, a proxy's 502 etc. are not marked — Feishu may have accepted it then, so the outcome is unknown."""
    return bool(getattr(e, "api", False))


class AState(TypedDict, total=False):
    title: str
    body: str
    rid: str
    state: dict                  # this alert's channel record (via / card_at / cat / push_n)
    mark: Callable
    push: Callable | None
    now: Callable
    card_at: float
    cat: str
    prepared: Any
    step: str
    err: Exception


def journal(s: AState) -> dict:
    """Journal check: already on push → keep pushing with the category chosen then (same request_id needs same args); card may be out and past the dedupe window → don't resend (miss rather than duplicate)."""
    from . import killswitch as KS
    st = s["state"]
    if st.get("via") == "push":
        return {"step": "push", "cat": st.get("cat") or KS.ALERT_FALLBACK_CATEGORY}
    card_at = float(st.get("card_at") or 0)
    if card_at and s["now"]() - card_at > CARD_DEDUPE_S:
        print(f"gideon-mcp: alert card may already have arrived and is past Feishu's dedupe window, not resending: {s['title'][:60]}", file=sys.stderr)
        return {"step": "stale"}
    return {"step": "prepare", "card_at": card_at, "cat": KS.ALERT_FALLBACK_CATEGORY}


def prepare(s: AState) -> dict:
    """Before sending: target + token (cached on fs, not fetched again at send). Failure with no card possibly sent → Feishu itself is unusable, Bark only."""
    from . import killswitch as KS
    try:
        prepared = KS.alex_target()
        prepared[0].token()
    except Exception as e:  # broad catch on purpose: failing to read config / recipient / key / token all mean Feishu is unusable
        if s["card_at"]:
            return {"step": "fail", "err": e}       # an earlier attempt may have gone out: only keep trying the card
        print(f"gideon-mcp: alert card failed before sending {type(e).__name__}, switching to Bark", file=sys.stderr)
        return {"step": "bark", "cat": KS.ALERT_BARK_CATEGORY}
    return {"step": "card", "prepared": prepared}


def card(s: AState) -> dict:
    """Send the card: record card_at (earliest time it may have gone out) first; no message_id in the reply = unconfirmed, retry later with the same uuid.
    Explicit Feishu rejection with nothing sent before → record card_at=0 and switch to push; outcome unknown / possibly sent before → raise, never switch to push."""
    from . import killswitch as KS
    from ..connectors.feishu import FeishuError
    title, body, rid = s["title"], s["body"], s["rid"]
    try:
        if not s["card_at"]:
            s["mark"](card_at=s["now"]())
        mid = KS.send_card(KS.kill_card(f"**{title}**\n{body}"), f"mcpgw-alert:{rid}" if rid else
                           KS.card_key("mcpgw-alert", title + body), prepared=s["prepared"])
        if not mid:
            raise RuntimeError("alert card reply has no message_id, delivery unconfirmed")
    except FeishuError as e:
        if s["card_at"] or not lark_rejected(e):
            return {"step": "fail", "err": e}
        try:
            s["mark"](card_at=0)                  # definitely not sent this time, and never before
        except Exception as je:  # broad catch on purpose: if the record can't be written, stop here
            return {"step": "fail", "err": je}
        print(f"gideon-mcp: Feishu rejected the alert card {type(e).__name__}, switching to push", file=sys.stderr)
        return {"step": "rejected"}
    except Exception as e:  # broad catch on purpose: re-raised to Alerter (record failed / reply lacks id / other)
        return {"step": "fail", "err": e}
    return {"step": "sent"}


def push(s: AState) -> dict:
    """Fallback push: record via=push + the chosen category first, then stick to it; request_id = rid + attempt number; only an explicit failed moves to the next number.
    force: skip the 24h same-text dedupe — the same text after a cooldown is a new event; request_id prevents resends."""
    from . import server as S
    st, cat, rid = s["state"], s["cat"], s["rid"]
    try:
        s["mark"](via="push", cat=cat)
        n = int(st.get("push_n") or 0)
        fn = s.get("push")
        if fn is None:
            from .. import notifyclient
            fn = notifyclient.push
        text = s["body"] + f"\n(一键关闭卡片没发出;要关入口:ssh server 跑 {S.CLI} kill)"   # Chinese by design: pushed to Alex
        r = fn(s["title"], text, cat, f"mcpgw-alert-{rid}-{n}" if rid else None, force=True)
        if r == "succeeded":
            return {"step": "sent"}
        if r == "failed":
            s["mark"](push_n=n + 1)               # definitely not sent: next time resend under a new number
        return {"step": "fail", "err": RuntimeError(f"neither alert card nor push was sent: {r}")}
    except Exception as e:  # broad catch on purpose: re-raised to Alerter
        return {"step": "fail", "err": e}


def finish(s: AState) -> dict:
    """The only exit: sent / past window / failed all end here; failures are raised by the shell."""
    return {}


def after_journal(s: AState) -> str:
    return s["step"]


def after_prepare(s: AState) -> str:
    return s["step"]


def after_card(s: AState) -> str:
    return s["step"]


NODES = {"journal": journal, "prepare": prepare, "card": card, "push": push, "finish": finish}


def build_app():
    return FG.build(AState, NODES, entry="journal", name=FLOW,
                    edges=[("push", "finish"), ("finish", FG.END)],
                    branches={
                        "journal": (after_journal, {"push": "push", "stale": "finish", "prepare": "prepare"}),
                        "prepare": (after_prepare, {"card": "card", "bark": "push", "fail": "finish"}),
                        "card": (after_card, {"sent": "finish", "rejected": "push", "fail": "finish"}),
                    })


_APP: list = []


def app():
    """The compiled graph (compiled once per process)."""
    if not _APP:
        _APP.append(build_app())
    return _APP[0]


def send(title: str, body: str, rid: str = "", *, state: dict | None = None, mark=None, push=None, now=time.time) -> None:
    """Run the graph once; failures are raised as is (Alerter counts and retries)."""
    final = app().invoke({"title": title, "body": body, "rid": rid, "state": dict(state or {}),
                          "mark": mark or (lambda **f: None), "push": push, "now": now})
    if final.get("err") is not None:
        raise final["err"]
