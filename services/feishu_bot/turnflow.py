# -*- coding: utf-8 -*-
"""The Feishu bot's per-turn routing: one route table + the LangGraph graph `feishu-turn` generated from it (design doc docs/design/feishu-turn-flow.md).

`ROUTES`: one row per intent -> handler, order is priority. Handler `(turn) -> str | None`: returns a tag = message handled, the graph ends;
None = next row. Each step has a single exit, so once a handler takes a message later handlers don't run.

Where errors go (`Route.guard`):
- `""`: exception propagates to the caller (`handle_event` doesn't mark it read, Feishu redelivers);
- `"reply"`: the Q&A part, any exception -> `failed` (reply that something went wrong);
- `"llm"`: as above, but local model rate limit / unavailable (`LLMUnavailable`) -> `llm_down` takes the fallback tiers.

No checkpointer: nodes have side effects (sending, pending confirms, tickets); if the process dies, rely on Feishu redelivery + existing message_id dedup / request_id read-back,
never resume mid-graph. The state holds the live `Turn` object, passed only within this process.
"""
from __future__ import annotations

from typing import Any, NamedTuple, TypedDict

from feishu_bot import sellhandover as SH
from feishu_bot import turnaction as A
from feishu_bot import turnanswer as N
from feishu_bot import turndeliver as D
from feishu_bot import turnintake as I
from feishu_bot import turnprompt as P
from feishu_bot import turnroutes as R
from feishu_bot.turn import Turn
from gideon.adapters import flowgraph as FG
from gideon.gateway.llm import LLMUnavailable

FLOW = "feishu-turn"
DONE, NEXT, LLM_DOWN, FAIL = "done", "next", "llm_down", "fail"


class Route(NamedTuple):
    name: str
    intent: str
    handler: Any
    guard: str = ""


ROUTES = (
    Route("gate", "in a group only others were @-mentioned / unregistered person", I.gate),
    Route("family", "messages from read-only family members", I.family),
    Route("intake", "attachments, lone images, non-text messages", I.intake),
    Route("observe", "mark wrong / approve previous reply (record dissatisfaction first)", I.observe),
    Route("clash_reply", "typed reply in a course conflict card thread", I.clash_reply),
    Route("stale_cancel", "cancel a confirm card past the typed-reply window", I.stale_cancel),
    Route("typed_ask", "typed answer to a button card in a thread", I.typed_ask),
    Route("mail_compose", "send / revise mail on behalf", I.mail_compose),
    Route("sell_handover", "system bot got a resale with images -> hand to Elsa resale", SH.route),
    Route("offer_actions", "list actions available for this message", A.offer_actions),
    Route("choose_actions", "model picks actions", A.choose_actions),
    Route("normalize_actions", "normalise actions; ask back where needed", A.normalize_actions),
    Route("tool_actions", "login credential / resale actions", A.tool_actions),
    Route("owner_only_mail", "someone else confirming a mail send for Alex", R.owner_only_mail),
    Route("remap_action", "allow-list additions go the plan route; 「好」 means confirm plan", R.remap_action),
    Route("gap_reply", "capability gap proposal: approve / don't", R.gap_reply),
    Route("face_reply", "family face: correct / name", R.face_reply),
    Route("idle_revise", "revise a resale draft", R.idle_revise),
    Route("pending_guard", "pending confirm: not @-mentioned / wrong card", R.pending_guard),
    Route("pending_cancel", "cancel a pending action", R.pending_cancel),
    Route("pending_confirm", "confirm and execute a pending action", R.pending_confirm),
    Route("idle_degraded", "recognise resale by keywords when degraded", R.idle_degraded),
    Route("coordinator", "coordinator: queue / backlog / proposals", R.coordinator),
    Route("sys_fix", "system topic: fix", R.sys_fix),
    Route("sys_do", "system topic: run the reviewed plan", R.sys_do),
    Route("sys_cancel", "system topic: drop the plan", R.sys_cancel),
    Route("investigate", "root-cause in an Elsa notification thread", R.investigate),
    Route("reopen_action", "action cannot proceed -> back to dialogue / plan", R.reopen_action),
    Route("create_llm", "create local model client", P.create_llm, "reply"),
    Route("llm_missing", "client cannot even be built", P.llm_missing, "reply"),
    Route("build_prompt", "assemble thread context and tools", P.build_prompt, "reply"),
    Route("gather_evidence", "code looks up school / course / all-day lists first", P.gather_evidence, "reply"),
    Route("mail_prep", "read the original before replying to mail", P.mail_prep, "reply"),
    Route("first_ask", "ask the local model; rerun at xhigh on bad calls", N.first_ask, "llm"),
    Route("mail_retry", "reply draft was not produced", N.mail_retry, "llm"),
    Route("approval_retry", "only asked for confirmation in words, no write pending", N.approval_retry, "llm"),
    Route("deep_escalate", "unsure / degraded -> cloud re-check", N.deep_escalate, "llm"),
    Route("sys_gate", "system topic unanswered -> cloud investigation", N.sys_gate, "llm"),
    Route("repeat_gate", "repeats the previous one -> re-answer", N.repeat_gate, "llm"),
    Route("post_answer", "review system reply draft; record corrections", N.post_answer, "reply"),
    Route("compose_takeover", "switch to the compose flow when a send card applies", D.compose_takeover),
    Route("hold_pending", "hold a write as pending confirm", D.hold_pending),
    Route("pending_card", "send confirm card", D.pending_card),
    Route("commit_pending", "persist pending confirm; card notes", D.commit_pending),
    Route("plan_card", "send system plan card", D.plan_card),
    Route("send_text", "send body", D.send_text),
    Route("finish", "closing records", D.finish),
)
#: the two fallback nodes off the straight line: (route row, which step follows normal completion)
FALLBACKS = (
    (Route("llm_down", "local model rate limited / unavailable", N.llm_down, "reply"), "post_answer"),
    (Route("failed", "error in Q&A part: reply once", N.failed), None),
)


class TurnState(TypedDict, total=False):
    turn: Any
    step: str      # the previous node's routing verdict
    tag: str       # processing result tag


def _step(handler, guard: str):
    def step(s: TurnState) -> dict:
        turn = s["turn"]
        try:
            tag = handler(turn)
        except Exception as e:  # noqa: BLE001 —— don't let Q&A exceptions escape the graph: record on turn, hand to the fallback node
            if not guard:
                raise
            if guard == "llm" and isinstance(e, LLMUnavailable):
                turn.down = e
                return {"step": LLM_DOWN}
            turn.error = e
            return {"step": FAIL}
        return {"step": NEXT} if tag is None else {"step": DONE, "tag": tag}
    return step


def after_step(s: TurnState) -> str:
    return s["step"]


def _exits(guard: str, nxt: str | None) -> dict:
    ends = {DONE: FG.END}
    if nxt:
        ends[NEXT] = nxt
    if guard:
        ends[FAIL] = "failed"
    if guard == "llm":
        ends[LLM_DOWN] = "llm_down"
    return ends


def build(routes: tuple = ROUTES, fallbacks: tuple = FALLBACKS) -> Any:
    rows = [(r, routes[i + 1].name if i + 1 < len(routes) else None) for i, r in enumerate(routes)]
    rows += list(fallbacks)
    return FG.build(TurnState, {r.name: _step(r.handler, r.guard) for r, _ in rows}, entry=routes[0].name,
                    branches={r.name: (after_step, _exits(r.guard, nxt)) for r, nxt in rows}, name=FLOW)


#: compiled at import; the resident process (`listener.run_bot`) imports this module at start: if sources change while running, compiling later reads source with mismatched line numbers
APP = build()


def run(*args, **kwargs) -> str:
    """Entry of `bot._handle`: one message through the graph -> result tag."""
    # don't pass recursion_limit: langgraph carries it into subgraphs run in nodes (decision cards, executor write graph…) and cuts their step counts; this graph is linear, the default suffices
    return APP.invoke({"turn": Turn(*args, **kwargs)})["tag"]
