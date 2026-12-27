# -*- coding: utf-8 -*-
"""Asking Muse to publish got CANNOT: first decide whether it can self-heal (bl-62f9c633; manual docs/design/idle-publish.md, "CANNOT fallback").

Two gates:
1. **Code gate** `blocked`: if it may already have been published (an approval sheet popped up, the reply has a link / STATUS / review wording, or the wording is ambiguous), or Muse's words
   are neither a photo problem nor a clear statement that nothing was published → ⛔ no self-heal (may be published = result unknown; the rest stays in needs-fix).
2. **Model gate** `diagnose`: the scene goes to the escalating fallback subgraph (bl-560aa737, `agents/ladder`); each tier's model only judges the **cause**: photos not received /
   one-off glitch / none. The subgraph's act only records the cause and ⛔ sends nothing itself; resending pictures and the same publish instruction is done by the publish graph's existing nodes
   (add photos and read back the count, store before sending, never resend on unknown result). Price change / copy change / tapping allow have no label, so the model cannot pick them.
"""
from __future__ import annotations

import contextvars
import re
from collections.abc import Callable
from typing import Any

from ..agents import ladder as L
from ..agents.base import AgentResult, AgentTask
from . import scrub as S

NAME = "idle-cannot"
# Both causes get the same action (resend the album pictures → resend the same publish instruction): the instruction refers to "the pictures just sent", and after the judging step ⛔ do not assume the old ones are still the latest
PHOTOS = "photos_missing"
GLITCH = "temporary_glitch"
TIMEOUT_S = 120
#: Plain wording at the top of the card after one retry (Chinese by design: card and reply-matching text below)
DID = {PHOTOS: "Muse 说收不到照片,尝试补发一次", GLITCH: "Muse 说这次没发成,尝试重发一次发布指令"}
CHECK_LISTINGS = "请到 Marketplace 的 Your listings 看一眼有没有这条"

_VERB = r"(?:publish|post|list|creat|submit)"
_NOT_DONE = re.compile(
    r"\b(?:not|never|nothing(?:\s+(?:was|has\s+been|got))?|no\s+listing\s+was|haven't|hasn't|didn't|wasn't|isn't|won't|"
    r"can't|cannot|couldn't|unable\s+to)\s+(?:(?:yet|been|be|actually|currently|even|able\s+to)\s+)*"
    + _VERB + r"\w*(?:\s+(?:it|this|that|the|your|an?)(?:\s+(?:listing|ad)\b)?)?", re.I)
# Things like "send me the pictures so I can publish" are a condition / a plan, not a claim of having sent
_OFFER = re.compile(r"\b(?:so(?:\s+that)?\s+i\s+(?:can|could|will)|and\s+i(?:'ll|\s+will|\s+can)|then\s+i(?:'ll|\s+will|\s+can)|"
                    r"before\s+i\s+can|(?<!able )to)\s+(?:publish|post|list|create)\b(?:\s+(?:it|this|that|the|your|an?)(?:\s+(?:listing|ad)\b)?)?", re.I)
# Anything still carrying these after removing the two kinds above = cannot tell whether it was published (better to over-block: a duplicate listing is worse than asking Alex to check once)
_DOUBT = re.compile(
    r"\b(?:not\s+sure|unsure|uncertain|unclear|unknown|verif\w*|confirm\w*|whether|maybe|may|might|possibl\w*|could\s+have|"
    r"appears?|seems?|timed?\s*-?\s*out|already|buyers?|ads?|advert\w*|listing|visible|online|publish\w*|post(?:ed|ing)?|listed|submit\w*|creat\w*|saved|draft\w*|"
    r"able\s+to|managed|succe\w*|went\s+through|go(?:es)?\s+through|in\s+progress|pending|processing|duplicate|live|"
    r"is\s+up|your\s+listings|partial\w*|halfway)\b", re.I)
# Things like "I added it" = the listing may already exist, just without pictures, ⛔ no resend (mentions of the ad / buyers are caught by _DOUBT)
_EXISTS = re.compile(
    r"\bi\s+(?:have\s+|had\s+|just\s+)?(?:added|made|put|uploaded|set\s+up|started)\b|"
    r"\b(?:added|made|put|uploaded)\b[^.;!?]{0,60}?\bmarketplace\b", re.I)
_PIC = r"(?:photos?|pictures?|images?|attachments?|pics?)\b"
_PHOTO = re.compile(
    r"\b(?:can't|cannot|couldn't|could\s+not|unable|don't|do\s+not|didn't|did\s+not|haven't|have\s+not|not|no|missing|"
    r"without)\b[^.;!?]{0,60}?\b" + _PIC + "|"
    r"\b" + _PIC + r"[^.;!?]{0,60}?(?:\bmissing\b|\bnot\b|n't\b)", re.I)


def _plain(t: str) -> str:
    return (t or "").replace("\u2019", "'").replace("\u2018", "'")


def blocked(pub: dict, reply: str, why: str, *, maybe_sent: bool) -> str | None:
    """Code gate → None = may ask the model; a string = no self-heal; non-empty = may already be published (result unknown), appended after the reason.
    maybe_sent: the caller saw from the reply's structure that it may be published (awaiting approval / review wording / STATUS / link)."""
    if pub.get("approve") or pub.get("allow_told") or pub.get("dup_told"):
        return f"这次发布弹过审批单、可能已经点过,没自动重试;{CHECK_LISTINGS}"
    said = _plain(reply)
    if maybe_sent or _EXISTS.search(said) or _DOUBT.search(_OFFER.sub(" ", _NOT_DONE.sub(" ", said))):
        return f"从 Muse 的话里没法确定发没发出去,没自动重试;{CHECK_LISTINGS}"
    w = _plain(why)
    return None if _PHOTO.search(w) or _NOT_DONE.search(w) else ""


PROMPT = """你在帮 Gideon 判断:Meta Muse(在聊天里替卖家发 Facebook Marketplace 广告的 agent)为什么没发成,能不能原样再试一次。
广告内容是卖家本人已经同意的定稿,⛔ 不许改价、改文案,也不能替他点任何「允许」。

现场:
- Muse 的原话(CANNOT 后面的原因):{cannot}
- Muse 的整段回复:{reply}
- 推到手机上的照片:{photos} 张;发图那条气泡读回:{seen} 张;发图时 Muse 回的:{photos_reply}
- 上一条发布指令:{instruction}

只能从下面选一个:
- photos_missing:Muse 明说没收到 / 看不到 / 打不开照片或附件 → Gideon 把照片重发一遍,再发同一条发布指令
- temporary_glitch:一次性的临时故障,且 Muse 明确没发出去 → Gideon 同样重发照片和同一条发布指令
- none:账号 / 权限 / 平台政策 / 要改价或文案 / 要卖家本人做点什么 / 说不清发没发出去 / 广告可能已经建出来(哪怕缺图)/ 其它
  —— 重试没有用或不安全

只回一个 JSON 对象:{{"action": "photos_missing" 或 "temporary_glitch" 或 "none", "args": {{}}, "why": "一句中文白话,说给卖家听"}}"""


def task_for(scene: dict) -> AgentTask:
    # consults=0: this ladder already escalates tier by tier, so a local tier asking the cloud would skip tiers; the cause is judged only from the given scene, web=False
    return AgentTask(name="idle-publish-cannot", prompt=PROMPT.format(**scene), expect="json", required_keys=("action",),
                     tools="none", timeout_sec=TIMEOUT_S, priority="background", consults=0, web=False,
                     max_claude_attempts=2)


def redact(text: str) -> str:
    """Mask through the privacy gate before sending to a model (cloud tiers included): deal address, house number, postal code, phone, email; if it cannot be masked cleanly, drop the whole text."""
    out = S.hide_deal_pickup(text)
    for kind, value in S.findings(out):
        out = out.replace(value, f"[{kind}]")
    return "[含隐私内容,已略去]" if S.findings(out) else out


def scene_of(pub: dict, reply: str, why: str) -> dict:
    def clip(t: Any, n: int) -> str:
        return redact(str(t or ""))[:n] or "(没有)"
    return {"cannot": clip(why, 600), "reply": clip(reply, 1200), "photos": int(pub.get("photos") or 0),
            "seen": pub.get("photos_seen", "?"), "photos_reply": clip(pub.get("photos_reply"), 300),
            "instruction": clip(pub.get("sent_text"), 1600)}


def diagnose(scene: dict, run: Callable[..., AgentResult]) -> tuple[str, str, str]:
    """Judge the cause tier by tier → (label PHOTOS / GLITCH or empty = no self-heal, tier that judged, the model's plain reason). The subgraph gets no checkpointer (checkpointer=False):
    it runs inside a publish graph node, ⛔ copy / replies must not be written into the publish thread's checkpoints."""
    chosen: dict = {}

    def program(s: dict) -> L.Outcome:
        if chosen:
            return L.Outcome(True, result=chosen["action"])
        return L.Outcome(False, f"Muse 说发不了:{scene['cannot'][:200]}", scene)

    def ask(s: dict, tier: str) -> AgentTask:
        return task_for(scene)

    def act(s: dict, action: L.Action) -> L.ActResult:
        chosen.update(action=action.name, why=action.why)
        return L.ActResult("done", "only records the cause; the publish graph does it")

    def check(s: dict) -> bool:
        return bool(chosen)

    try:
        # learn=False: the check here only confirms a cause was picked; whether the retry worked waits for reading back the link, ⛔ not a "cloud ground truth" for the mistake book
        app = L.ladder(NAME, program=program, ask=ask, act=act, check=check, allowed=(PHOTOS, GLITCH), run=run,
                       checkpointer=False, wait=False, learn=False)
        # empty context = do not inherit the publish graph's run config: its checkpointer and durability="sync" would be passed in, and langgraph (1.3) raises on a subgraph without checkpoints
        final = contextvars.Context().run(app.invoke, {"goal": "把卖家同意的广告发到 Marketplace"})
    except Exception as e:  # broad catch on purpose — if self-heal dies it stays in needs-fix, ⛔ never interrupt the publish flow
        print(f"⛔ publish CANNOT self-heal judging failed: {type(e).__name__}: {str(e)[:160]}")
        return "", "", ""
    if chosen:
        return chosen["action"], str(final.get("fixed_by") or ""), str(chosen["why"])[:150]
    said = [(r.get("action") or {}).get("why") for r in final.get("tried") or []
            if (r.get("action") or {}).get("name") == L.NONE]
    return "", "", str(next((w for w in reversed(said) if w), ""))[:150]


def live_agent(task: AgentTask, chain: tuple[str, ...]) -> AgentResult:
    """Single-tier call used in production (through the unified entry; cli.publish_deps wires it into Deps.agent, tests inject a fake)."""
    from ..agents.runner import run_agent
    return run_agent(task, chain=chain)
