# -*- coding: utf-8 -*-
"""Fallback when the local model doesn't finish (spec: the "fallback graph" in docs/design/course-notices.md): three LangGraph tiers.

A local run overflowed the context after many rounds and the old fallback gave the tool-less cloud only the topic text: everything found was lost, the answer was "no access".
Now: `deep` (escalation tier = cloud proposes reads, code runs them via the executor, plus what this turn found) -> `plain` (no tools, with material and pictures) ->
`code` (a code-built conclusion, or honestly where it broke, what was found and what wasn't). Any tier saying "can't read mail / calendar" counts as no answer.
"""
# Chinese by design: replies to the family and the words matched in them.
from __future__ import annotations

import contextlib
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TypedDict

from feishu_bot import fallback
from gideon.adapters import flowgraph as FG
from gideon.connectors.gmail import _image_ext
from gideon.gateway.toolloop import tool_label

FLOW = "downflow"
MAX_IMAGES = 4


class State(TypedDict, total=False):
    deep_fn: Callable          # () -> str | None (escalation tier; None = not applicable)
    plain_fn: Callable         # () -> str
    code_answer: str           # conclusion established by code (course holidays and the like)
    settled: bool              # code conclusion usable as is (no picture) = skip the tool-less plain tier; with a picture the cloud must still look
    step: str                  # where the local model broke (plain words)
    calls: list
    out: str
    how: str                   # deep / plain / code / giveup


def step_text(err: str) -> str:
    """LLMUnavailable reason -> plain words (⛔ no technical names in replies)."""
    if "context_overflow" in (err or ""):
        return "本地模型查到一半,材料太多装不下断了"
    if "截断" in (err or ""):
        return "本地模型回答写到一半被截断了"
    return "本地模型这会儿没回上"


def honest(step: str, calls: list) -> str:
    """Neither cloud tier answered: say where it broke, what was found and what wasn't. Nothing checked at all = the old wording."""
    def labels(ok: bool) -> str:
        got = [tool_label(str(c.get("capability") or "")) for c in calls or ()
               if (c.get("status") in ("succeeded", "ok")) is ok and c.get("status") not in (None, "repeat", "read_card_first")]
        return "、".join(dict.fromkeys(x for x in got if x))
    done, failed = labels(True), labels(False)
    if not done and not failed:
        return fallback.GIVEUP
    parts = [f"{step},云端兜底也没给出能用的回答。"]
    if done:
        parts.append(f"已经查到的:{done}。")
    if failed:
        parts.append(f"没查成的:{failed}。")
    parts.append("没做成的是把查到的整理成回答这一步,过十分钟再问一次。")
    return "".join(parts)


def _try(name: str, fn: Callable | None) -> str:
    if fn is None:
        return ""
    try:
        out = (fn() or "").strip()
    except Exception as e:      # a crashed tier moves to the next, ⛔ never fail the whole message
        print(f"feishu-bot: fallback {name}  tier failed {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
        return ""
    return "" if fallback.claims_no_access(out) else out


def pick(s: State) -> dict:
    return {}


def deep(s: State) -> dict:
    out = _try("deep", s.get("deep_fn"))
    return {"out": out, "how": "deep"} if out else {}


def plain(s: State) -> dict:
    out = _try("plain", s.get("plain_fn"))
    return {"out": out, "how": "plain"} if out else {}


def code(s: State) -> dict:
    if s.get("code_answer"):
        return {"out": s["code_answer"], "how": "code"}
    return {"out": honest(s.get("step") or step_text(""), s.get("calls") or []), "how": "giveup"}


def after_pick(s: State) -> str:
    if s.get("deep_fn"):
        return "deep"
    return "code" if s.get("settled") else "plain"


def after_deep(s: State) -> str:
    if s.get("out"):
        return "done"
    return "code" if s.get("settled") else "plain"


def after_plain(s: State) -> str:
    return "done" if s.get("out") else "code"


NODES = {"pick": pick, "deep": deep, "plain": plain, "code": code}


def build():
    return FG.build(State, NODES, entry="pick", name=FLOW, edges=[("code", FG.END)],
                    branches={"pick": (after_pick, {"deep": "deep", "plain": "plain", "code": "code"}),
                              "deep": (after_deep, {"done": FG.END, "plain": "plain", "code": "code"}),
                              "plain": (after_plain, {"done": FG.END, "code": "code"})})


def run(**state) -> tuple[str, str]:
    """-> (reply, how)."""
    final = build().invoke(state)
    return final["out"], final["how"]


@contextlib.contextmanager
def images_of(fs, ev: dict):
    """Download the pictures of this message and topic to a temp dir (at most MAX_IMAGES, newest first) -> paths; delete after use. Failure is only logged."""
    refs = list(ev.get("images") or [])
    try:
        if ev.get("thread_id") and hasattr(fs, "thread_items"):     # thread_messages' images is just a count; raw message items are needed
            from feishu_bot.listener import item_to_event
            msgs = [item_to_event(raw) or {} for raw in fs.thread_items(ev["thread_id"])]
            refs = [x for m in msgs if m.get("sender") == ev.get("sender") for x in m.get("images") or []] + refs
    except Exception as e:      # unreadable topic only means a few pictures fewer
        print(f"feishu-bot: fallback: cannot read topic pictures {type(e).__name__}", file=sys.stderr)
    seen: dict = {}
    for x in refs:
        seen[(x.get("mid"), x.get("key"))] = x
    with tempfile.TemporaryDirectory(prefix="gideon-down-") as tmp:
        paths = []
        for i, x in enumerate(list(seen.values())[-MAX_IMAGES:]):
            try:
                data = fs.message_resource(x["mid"], x["key"])
                p = Path(tmp) / f"{i}.{_image_ext(data) or 'jpg'}"
                p.write_bytes(data)
                paths.append(str(p))
            except Exception as e:
                print(f"feishu-bot: fallback: picture download failed {type(e).__name__}", file=sys.stderr)
        yield tuple(paths)
