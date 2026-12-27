# -*- coding: utf-8 -*-
"""Graph `gateway-handle` for one turn of the butler conversation (formerly the for loop in `agent.handle`; design doc docs/design/gateway.md).

Identify → pick tools → one model round → run tools / exit gates (`turngates.py`: leak → cache check → original email → deals → completeness → sources → links → gaps)
→ bounce (with the tools to add; per-gate counts and the round cap decide whether to take the bounce edge) / code fallback answer / deliver → wrap-up (mistake book).

⛔ No checkpoints: state is the live object `Turn` (with model client and executor), a turn never resumes across processes; replay protection for write capabilities is in the executor
(request_id = source message id + params hash), which Feishu redelivery relies on; ⛔ never resume and redo from the middle of the graph.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import TypedDict

from .. import lark_render as LR
from .. import usagecards as UC
from ..adapters import flowgraph as FG
from ..core import identity
from ..deals import gate as DG
from ..timeutil import home_tz
from . import capcatalog as CAT
from . import expertask as EA
from . import mailguard as MG
from . import toolpick as TP
from . import turngates as G
from .sysprompt import system_prompt
from .toolloop import ANSWER_NOW, call_key, has_bad_tool_call, latest_question
from .tools import cap_id, tools_for
from .turnstate import Reply, Turn
from .turntools import GAP_SPEC, run_tool

FLOW = "gateway-handle"
OVERFLOW_KEEP = 2500      # characters kept per tool result when retrying after context overflow
log = logging.getLogger("gideon.agent")


class State(TypedDict, total=False):
    turn: Turn
    verdict: str


def shrink_tool_results(msgs: list[dict], keep: int = OVERFLOW_KEEP) -> None:
    """Context overflow: shorten tool results (on a copy, ⛔ never delete a message: tool_call and result must pair up)."""
    for i, m in enumerate(msgs):
        body = m.get("content")
        if m.get("role") == "tool" and isinstance(body, str) and len(body) > keep:
            msgs[i] = {**m, "content": body[:keep] + f"…(上下文不够,已掐短,原 {len(body)} 字)"}


# ---------------------------------------------------------------- nodes

def identify(state: State) -> dict:
    """The speaker comes from the authenticated principal, ⛔ never from what the text claims."""
    turn = state["turn"]
    req = turn.req
    turn.reg = req.executor.reg
    try:
        turn.speaker = identity.actor_for_principal(turn.reg, req.principal_kind, req.principal_id,
                                                    readonly_ok=req.persona is not None)
    except identity.IdentityError as e:
        turn.out = Reply(text=f"抱歉,我认不出你的身份({e})。", degraded="identity")
        return {"verdict": "denied"}
    return {"verdict": "ok"}


def _pick_tools(turn: Turn) -> None:
    """Pick tools for the question: the picked ones + catalog tools + expert / gap / read-only tools; the read-only tier gets only what is listed."""
    from .readtools import SPECS as READ_SPECS
    req, reg = turn.req, turn.reg
    turn.all_tools = tools_for(reg)
    turn.all_tools = [t for t in turn.all_tools if cap_id(t["function"]["name"]) not in req.hidden_caps]
    turn.gap_reporter, turn.expert_asker, turn.read_tools = req.gap_reporter, req.expert_asker, req.read_tools or {}
    if req.persona:
        turn.gap_reporter, turn.expert_asker, turn.read_tools = None, None, {}
        turn.all_tools = [t for t in turn.all_tools if cap_id(t["function"]["name"]) in req.persona.allow]
    turn.picked = (set(TP.pick(reg, req.prompt))        # multi-turn context keeps the user's latest sentence first; extra_tools = what the caller always requires
                   | (set(TP.pick(reg, turn.user_q)) if turn.user_q and turn.user_q != (req.prompt or "").strip() else set())
                   | set(req.extra_tools))
    turn.tools = [t for t in turn.all_tools if cap_id(t["function"]["name"]) in turn.picked] + [TP.LIST_ALL_SPEC, CAT.DETAIL_SPEC]
    if req.persona:
        turn.tools = list(turn.all_tools)                  # short list, give all; ⛔ list-all / catalog detail
    turn.tools += (([EA.spec(reg)] if turn.expert_asker else []) + ([GAP_SPEC] if turn.gap_reporter else [])
                   + [s for s in READ_SPECS if s["function"]["name"] in turn.read_tools])


def _opening_messages(turn: Turn, now: datetime) -> None:
    """System prompt + usage cards (preselected capabilities carry cards from the start; others get one from `run_tool` before first call) + the user's words."""
    req, reg = turn.req, turn.reg
    names = [cap_id(t["function"]["name"]) for t in turn.tools]
    pre_ids = [i for i in names if reg.capability(i) is not None]
    turn.carded = {i for i in pre_ids if UC.get(i) is not None}     # only actually injected cards count as read (a missing card gets a fallback card on first call)
    cards = UC.block(pre_ids, knowledge=req.persona is None)      # read-only tier gets no related knowledge (internal ops notes)
    head = req.persona.system if req.persona else (
        system_prompt(reg, turn.speaker.name, now, bool(turn.gap_reporter), bool(turn.read_tools), bool(turn.expert_asker))
        + "\n\n" + CAT.catalog_text())
    turn.msgs = [{"role": "system", "content": head + (("\n\n" + cards) if cards else "")
                                               + (("\n\n" + LR.prompt_block(req.lark_style)) if req.lark_style else "")},
                 {"role": "user", "content": req.prompt}]


def select_tools(state: State) -> dict:
    from ..agents.high import scrub_for_cloud
    turn = state["turn"]
    req = turn.req
    now = req.now or datetime.now(home_tz())
    turn.user_q = req.question
    turn.safe_q = scrub_for_cloud(latest_question(req.prompt) or turn.user_q)     # full redaction of credentials / tokens, Chinese or English
    _pick_tools(turn)
    turn.sources = [req.prompt]        # sources of email addresses: this prompt + real lookup results (mailguard; ⛔ example addresses in system prompt / cards)
    turn.high_seen = bool((req.source_guard or {}).get("high_evidence"))     # prefetched high-priority sources
    _opening_messages(turn, now)
    turn.started = time.monotonic()
    return {}


def model_round(state: State) -> dict:
    """Start a model round: deadline / call failure handled here; the edge decides tool calls vs text."""
    turn = state["turn"]
    req = turn.req
    turn.rnd += 1
    if time.monotonic() - turn.started > req.deadline_s and turn.calls:     # deadline: say truthfully how far it got, start no new round
        turn.give_up("deadline")
        return {"verdict": "done"}
    try:
        msg = req.llm.chat(turn.msgs, [] if turn.notools else turn.tools, **({"catalog": False} if req.persona else {}))
    except Exception as e:
        if turn.link_prev is not None:        # model failed in the add-link round: the first version passed the other checks, send it
            turn.out = turn.link_prev
            return {"verdict": "done"}
        if turn.calls and not turn.compacted and "context_overflow" in str(e):
            return {"verdict": "overflow"}
        e.partial_calls = list(turn.calls)    # the fallback must carry what was found this turn (bot passes it to the escalation tier), ⛔ not thrown away
        raise
    tcs = msg.get("tool_calls") or []
    if tcs and turn.notools:
        turn.give_up("max_rounds", req.max_rounds + 1)
        return {"verdict": "done"}
    if tcs:
        turn.tcs, turn.content = tcs, msg.get("content") or ""
        return {"verdict": "tools"}
    reply = (msg.get("content") or "").strip() or "(没有回答)"
    if turn.deals_retries or turn.link_retried:    # rewrite after a bounce: strip "改动:…" / "抱歉刚才补了数" first, then run the gates
        reply = DG.strip_retry_meta(reply) or reply
    turn.reply = reply
    return {"verdict": "reply"}


def compact(state: State) -> dict:
    """Context overflow (71 tool schemas after list-all + whole-thread results): keep only useful tools, shorten old results and ask once more."""
    turn = state["turn"]
    turn.compacted = True
    used = turn.picked | {str(c.get("capability") or "") for c in turn.calls}
    turn.tools[:] = [t for t in turn.tools
                     if (cid := cap_id(t["function"]["name"])) in used or turn.reg.capability(cid) is None]
    shrink_tool_results(turn.msgs)
    turn.expanded = False                                 # tools were trimmed: the model may list all capabilities again
    log.warning("context overflow at round %s: retry with %s tools", turn.rnd, len(turn.tools))
    return {}


def run_tools(state: State) -> dict:
    """Run this round's tool calls; bad calls degrade at once; the same call two rounds running = looping, tools withdrawn."""
    turn = state["turn"]
    bad = has_bad_tool_call(turn.tcs)
    if bad:      # empty / truncated name / illegal structure: stopped before call_key, not run, no false gap; marked malformed_tool + unsure so the upper layer escalates
        log.warning("round %s malformed tool call (%s)", turn.rnd, bad)
        turn.give_up("malformed_tool")
        return {}
    keys = [call_key(tc) for tc in turn.tcs]
    log.info("round %s tools: %s", turn.rnd, "; ".join(k[:120] for k in keys))     # for review
    turn.msgs.append({"role": "assistant", "content": turn.content, "tool_calls": turn.tcs})
    looped = False
    for tc, k in zip(turn.tcs, keys):
        if k in turn.prev_keys:               # looping: don't run
            looped = True
            log.warning("tool loop: %s repeated, not executed", k[:120])
            turn.msgs.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content":
                              '{"status": "repeat", "message": "同一工具同样参数刚调过,结果已在上文,不再执行。"}'})
            continue
        run_tool(turn, tc)
    turn.prev_keys = set(keys) - turn.gated
    turn.gated.clear()
    turn.carded |= turn.shown
    turn.shown.clear()
    if looped:
        turn.force = True
        turn.msgs.append({"role": "user", "content": ANSWER_NOW})
    return {}


def run_text_tools(state: State) -> dict:
    """No tools left but the model still writes the call as text: parse, run once, then ask for a plain answer."""
    turn = state["turn"]
    turn.msgs.append({"role": "assistant", "content": "", "tool_calls": turn.tcs})
    for tc in turn.tcs:
        run_tool(turn, tc)
    turn.msgs.append({"role": "user", "content": ANSWER_NOW})
    return {}


def bounce(state: State) -> dict:
    """Bounce: feed the gate's message into the conversation (each gate has already added the tools)."""
    turn = state["turn"]
    turn.msgs += turn.bounce
    turn.bounce = []
    return {}


def out_of_rounds(state: State) -> dict:
    """Rounds used up: the add-link round got no answer → send the pre-bounce version (⛔ not "not found"); else degrade honestly."""
    turn = state["turn"]
    turn.give_up("max_rounds", turn.req.max_rounds + 1)
    return {}


def finish(state: State) -> dict:
    """Wrap-up: side collection for the mistake book: looping / degraded turns record signal 6, clean passes are sampled as positives."""
    from ..agents import mistakebook as MB
    turn = state["turn"]
    req, rep = turn.req, turn.out
    if not turn.out_logged or req.persona or not MB.enabled():      # read-only tier threads and lookups don't go into the mistake book
        return {}
    tool_names = [t.get("function", {}).get("name") for t in turn.tools if isinstance(t, dict)]
    if rep.rounds >= MB.TOOL_LOOP_THRESHOLD or rep.degraded in ("deadline", "max_rounds", "malformed_tool", "tool_leak"):
        MB.safe_record(signal=MB.SIGNAL_TOOL_LOOP, source="gateway.agent", messages=turn.msgs, tools=tool_names,
                       tool_results=rep.calls, qwen_output=rep.text, reason=rep.degraded or f"tool_rounds={rep.rounds}",
                       meta={"rounds": rep.rounds, "degraded": rep.degraded, "message_id": req.message_id})
    elif not rep.degraded and not rep.unsure and not rep.mail_unread:
        MB.maybe_sample_positive(seed_key=f"gateway:{req.message_id}:{req.prompt[:120]}:{rep.text[:120]}",
                                 source="gateway.agent", messages=turn.msgs, tools=tool_names, tool_results=rep.calls,
                                 answer=rep.text, meta={"rounds": rep.rounds, "message_id": req.message_id})
    return {}


# ---------------------------------------------------------------- conditional edges

def by_verdict(state: State) -> str:
    """The verdict a node reached is the edge taken."""
    return state["verdict"]


def round_left(state: State) -> str:
    """Round cap: two extra wrap-up rounds beyond the tool rounds (no tools), then fallback. Only on the two nodes also reached in wrap-up rounds;
    bouncing and running tools happen only in tool rounds (gates bounce only when `not turn.notools`; tool calls in wrap-up rounds end at the model node)."""
    turn = state["turn"]
    return "again" if turn.rnd < turn.req.max_rounds + 2 else "spent"


def after_tools(state: State) -> str:
    """A bad call already settled the result → wrap up; else ask the model again (tools only run in tool rounds, a wrap-up round always follows)."""
    return "done" if state["turn"].out is not None else "again"


# ---------------------------------------------------------------- graph

NODES = {
    "identify": identify, "select_tools": select_tools, "model": model_round, "compact": compact,
    "run_tools": run_tools, "run_text_tools": run_text_tools,
    "gate_leak": G.gate_leak, "gate_bypass": G.gate_bypass, "gate_mail": G.gate_mail, "gate_deals": G.gate_deals,
    "deals_answer": G.deals_answer, "gate_exhaust": G.gate_exhaust, "gate_source": G.gate_source,
    "gate_link": G.gate_link, "gate_gap": G.gate_gap, "deliver": G.deliver,
    "bounce": bounce, "out_of_rounds": out_of_rounds, "finish": finish,
}
_AGAIN = {"again": "model", "spent": "out_of_rounds"}


def _gate(nxt: str, *, done: bool = False, **more: str) -> tuple:
    ends = {"pass": nxt, "bounce": "bounce", **more}
    if done:
        ends["done"] = "finish"
    return (by_verdict, ends)


def build():
    return FG.build(
        State, NODES, entry="identify", name=FLOW,
        edges=[("select_tools", "model"), ("bounce", "model"), ("deals_answer", "finish"), ("out_of_rounds", "finish"),
               ("deliver", "finish"), ("finish", FG.END)],
        branches={
            "identify": (by_verdict, {"ok": "select_tools", "denied": FG.END}),
            "model": (by_verdict, {"tools": "run_tools", "reply": "gate_leak", "overflow": "compact", "done": "finish"}),
            "compact": (round_left, _AGAIN),
            "run_tools": (after_tools, {"again": "model", "done": "finish"}),
            "run_text_tools": (round_left, _AGAIN),
            "gate_leak": _gate("gate_bypass", done=True, run_text="run_text_tools"),
            "gate_bypass": _gate("gate_mail", done=True),
            "gate_mail": _gate("gate_deals"),
            "gate_deals": _gate("gate_exhaust", done=True, code="deals_answer"),
            "gate_exhaust": _gate("gate_source"),
            "gate_source": _gate("gate_link", done=True),
            "gate_link": _gate("gate_gap", done=True),
            "gate_gap": _gate("deliver"),
        })


APP = build()


def step_limit(max_rounds: int) -> int:
    """LangGraph step limit (default 25 is far too low): at most model + 8 gate nodes + bounce per round."""
    return (max_rounds + 2) * 12 + 10


def run(turn: Turn) -> Reply:
    APP.invoke({"turn": turn}, {"recursion_limit": step_limit(turn.req.max_rounds)})
    return turn.out
