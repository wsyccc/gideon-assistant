# -*- coding: utf-8 -*-
"""Escalation fallback subgraph (spec docs/design/langgraph-ladder.md).

When code can't do it (UI changed / popup / format changed / parse failure / unexpected state), don't dump it on Alex: model
tiers first pick an action **from the allowlist**, and **code reads back** whether it is fixed; stop at the tier that fixes it,
only when all fail tell Alex in plain words (with the scene). Call sites give hooks only, no copied ladders:

    program → [first available tier] → (action picked) act → verify → fixed: rerun → END / next tier / unknown or out of tiers: ask_alex
    ask_alex: with checkpoint = interrupt for Alex ("done, retry" → program, "drop it" → END); without = record the reason and END (the caller tells Alex)

- Tier nodes only call `runner.run_agent(task, chain=(this tier,))` (read only: ask a model, pick an action); the runner is unchanged, still single-tier underneath.
- External side effects only in the shared `act` node: actions carry `request_id` (`ladder:<name>:<run_id>:<round>:<tier>`, call sites are
  idempotent on it); with a checkpoint, act reads back first and does nothing if already fixed (process died after the action, before the
  checkpoint: resume re-enters act without redoing).
- Tier order comes only from `runner.active_chain(tiers)`, computed once when the program tier gets stuck and stored in state (tier removal /
  reorder applies automatically; call sites never copy tier names). The graph structure is fixed (one node per tier); routing skips tiers not in the order.
- The model may only pick actions in `allowed` (names hitting `NEVER` — enabling features / sending / paying / deleting — are rejected at
  build time; so are such words in args); outside the allowlist = that tier is `refused`, nothing runs. `act` returning `unknown` (may have
  taken effect, unverified) or raising → stop escalating, go to Alex (no redo by the next tier).
- Text entering state (checkpoint) is always `creds.scrub`bed first: symptom / scene / action args / action result / model words.
- Local Qwen failed and a cloud tier fixed it: `tried` + scene go to the mistake book (for later distillation).

Step details and plain-words reasons stay Chinese by design: they end up in the message to Alex.
"""
from __future__ import annotations

import dataclasses
import re
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, TypedDict

from .base import AgentResult, AgentTask
from .creds import scrub
from .runner import CHAIN

FLOW = "ladder"
NONE = "none"                    # reserved action name for the model's "do nothing" (not in the allowlist)
CLIP = 2000                      # cap for model words / prompt stored in tried (checkpoint + mistake book)
#: substring match, over-block on purpose (resend / sendMessage / email blocked; postpone / dropdown too — use names like later / dismiss)
NEVER = re.compile(r"enable|turn.?on|activat|subscri|send|post|publish|reply|messag|mail|notif|pay|purchas|buy|order|"
                   r"delet|remov|erase|wipe|drop|clear|reset|grant|approv|allow|accept|confirm|log.?in|sign|install|"
                   r"upgrade|share|invite|开启|打开|启用|发送|发布|回复|付款|支付|购买|删除|移除|清空|同意|允许|批准|授权|"
                   r"登录|分享|邀请", re.I)
UNAVAILABLE = ("unavailable", "skipped")      # tier couldn't take the job (not deployed / provider disabled / unsupported)
READ_TOOLS = ("none", "read", "inspect", "search")   # tier nodes are read only: a model acting itself (write / device) would bypass allowlist and readback
MAX_DEPTH = 30                   # nesting depth for clean's masking (the checkpoint guard checks 40; deeper scenes get rejected by it)
ARGS_DEPTH = 4                   # max nesting of action args (deeper = refused: risky words can't be fully checked)
_RESERVED = {"program", "act", "verify", "rerun", "ask_alex"}


@dataclass(frozen=True)
class Outcome:
    """Program-tier result. stuck = plain-words symptom; scene = the scene (UI text / raw response / error / screenshot path; scrubbed
    again before entering state); result = output when ok (must be serializable with a checkpoint)."""
    ok: bool
    stuck: str = ""
    scene: Any = ""
    result: Any = None


@dataclass(frozen=True)
class Action:
    name: str
    args: dict = field(default_factory=dict)
    why: str = ""
    request_id: str = ""         # idempotency key from the subgraph (use as request_id when writes go through the executor)


@dataclass(frozen=True)
class ActResult:
    """done = action completed (whether it fixed things is check's readback); failed = failed before side effects (may escalate);
    unknown = may have taken effect, unverified (stop, ask Alex)."""
    status: str
    detail: str = ""


class LadderState(TypedDict, total=False):
    goal: str           # what to achieve (one plain sentence from the caller)
    run_id: str         # random id of this run (made on first entry to program, goes into request_id)
    stuck: str          # latest program-tier symptom
    scene: Any          # scene from the program tier (scrubbed)
    tier: str           # current tier (program / tier name; unchanged after act / verify)
    order: list         # this round's tier order (computed by active_chain when the program tier gets stuck)
    rnd: int            # round number (+1 when Alex taps "done, retry")
    tried: list         # [{rnd, tier, status, action, detail, ms, prompt?, answer?}], appended in order
    fixed: bool         # check readback is true
    fixed_by: str       # tier that fixed it (readback ok after acting); fixed by itself without acting = "self"
    ok: bool            # the program tier (or rerun after the fix) produced output
    result: Any         # program-tier output
    ask_alex: str      # plain-words reason for asking Alex (empty = no need)
    alex: str          # Alex's answer: retry / drop


Program = Callable[[dict], Outcome]
Ask = Callable[[dict, str], "AgentTask | None"]
Act = Callable[[dict, Action], ActResult]
Check = Callable[[dict], bool]


def bad_allowed(allowed: Iterable[str]) -> list[str]:
    """Action names that must not be in an allowlist (enable / send / pay / delete kinds, or reserved none / empty)."""
    return sorted(str(a) for a in allowed if not str(a).strip() or a == NONE or NEVER.search(str(a)))


def parse_action(data: Any) -> tuple[Action | None, str]:
    """Model JSON → action / reason for none. args = data["args"] (dict), else keys other than action / why (e.g. index)."""
    if not isinstance(data, dict):
        return None, "回的不是 JSON 对象"
    name = str(data.get("action") or "").strip()
    if not name:
        return None, "没有 action"
    args = data.get("args")
    if not isinstance(args, dict):
        args = {k: v for k, v in data.items() if k not in ("action", "why", "args", "request_id")}
    return Action(name, dict(args), str(data.get("why") or "")[:300]), ""


def _clip(t: Any) -> str:
    return _scrub(str(t or ""))[:CLIP]


def _scrub(t: str) -> str:
    """creds.scrub plus the checkpoint guard's own secret shapes (graphpg.SECRET_VALUE_RES): text entering state must not be rejected
    by _Guard (rejection after act = redo on resume)."""
    from ..adapters import graphpg as GP
    out = scrub(t)
    for rx in GP.SECRET_VALUE_RES:
        out = rx.sub("<打码>", out)
    return out


def _secret_name(k: Any) -> bool:
    from ..adapters import graphpg as GP
    return isinstance(k, str) and bool(GP.SECRET_KEY_RE.search(k)) and not GP.SECRET_KEY_OK.search(k)


def clean(x: Any, depth: int = 0) -> Any:
    """Mask before entering state: strings go through `_scrub`, entries with secret-like key names are dropped (the guard rejects even
    placeholders), dict / list recursively; other types as is (numbers / None / caller objects)."""
    if isinstance(x, str):
        return _scrub(x)
    if depth < MAX_DEPTH and isinstance(x, dict):
        return {k: clean(v, depth + 1) for k, v in x.items() if not _secret_name(k)}
    if depth < MAX_DEPTH and isinstance(x, (list, tuple)):
        return [clean(v, depth + 1) for v in x]
    return x


def _texts(x: Any) -> Iterable[str]:
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for k, v in x.items():
            yield from _texts(k)
            yield from _texts(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from _texts(v)


def _depth(x: Any) -> int:
    if isinstance(x, dict):
        return 1 + max((_depth(v) for v in x.values()), default=0)
    if isinstance(x, (list, tuple)):
        return 1 + max((_depth(v) for v in x), default=0)
    return 0


class Ladder:
    """One call's hooks + graph (nodes / routes are methods; same structure for all call sites).

    program(state) → Outcome: runs the original code (reads, safe to rerun); ask(state, tier) → AgentTask (with allowlist and output
    format; None = nothing to ask this tier); act(state, Action) → ActResult (writes go through the executor with Action.request_id);
    check(state) → bool (code readback, never the model's claim).
    run: injected single-tier call `run(task, chain=(tier,))` (tests / call-site's own); default `runner.run_agent(task, backends, chain=(tier,))`."""

    def __init__(self, name: str, *, program: Program, ask: Ask, act: Act, check: Check, allowed: Iterable[str],
                 tiers: tuple[str, ...] = CHAIN, backends: dict | None = None, run: Callable[..., AgentResult] | None = None,
                 checkpointer: Any = None, wait: bool | None = None, learn: bool = True):
        self.learn = learn          # False = check is not a real readback (the call site only has the model judge the cause), don't record in the mistake book
        self.allowed = frozenset(allowed)
        if bad := bad_allowed(self.allowed):
            raise ValueError(f"ladder {name}: these actions are not allowed in the allowlist (enable / send / pay / delete kinds or reserved names): {bad}")
        if not self.allowed:
            raise ValueError(f"ladder {name}: empty allowlist, the model could do nothing; don't use the subgraph")
        if not tiers or len(set(tiers)) != len(tiers) or _RESERVED & set(tiers):
            raise ValueError(f"ladder {name}: bad tier list: {tiers}")
        # keep a chain with a level (runner.CHAIN) as is: if Alex reorders that level online, escalation follows the new order
        self.name, self.tiers = name, tiers if getattr(tiers, "level", "") else tuple(tiers)
        self._program, self._ask, self._act, self._check = program, ask, act, check
        self.backends, self._run, self.checkpointer = backends, run, checkpointer
        # with a checkpoint = can interrupt for Alex and act may be re-entered on resume; inside a checkpointed parent graph (checkpointer=None inherits it) pass wait=True
        self.wait = checkpointer is not None if wait is None else bool(wait)

    # ---------------- nodes
    def program(self, s: LadderState) -> LadderState:
        """Program tier: original code first; if ok no model is called. Stuck → record symptom / scene, set this round's tier order via
        active_chain. Raising = stuck (the error is the scene)."""
        from . import runner
        rnd = int(s.get("rnd") or 0) + 1
        out = self._call_program(s)
        base: LadderState = {"rnd": rnd, "tier": "program", "fixed": False, "fixed_by": "", "ask_alex": "", "alex": "",
                             "run_id": s.get("run_id") or uuid.uuid4().hex[:12]}
        if out.ok:
            return {**base, "ok": True, "result": out.result, "stuck": ""}
        order = [t for t in runner.active_chain(self.tiers) if t in self.tiers]
        row = {"rnd": rnd, "tier": "program", "status": "stuck", "action": None, "detail": _clip(out.stuck)[:300], "ms": 0}
        return {**base, "ok": False, "result": None, "stuck": _clip(out.stuck), "scene": clean(out.scene), "order": order,
                "tried": [*(s.get("tried") or []), row]}

    def _call_program(self, s: LadderState) -> Outcome:
        try:
            out = self._program(dict(s))
        except Exception as e:  # broad catch on purpose: anything the program tier raises means "can't do it", the error text is the scene for the model
            return Outcome(False, f"程序出错:{type(e).__name__}", f"{type(e).__name__}: {_clip(e)[:500]}")
        if not isinstance(out, Outcome):
            return Outcome(False, "程序档没回 Outcome", _clip(repr(out))[:300])
        return out

    def tier(self, tier: str, s: LadderState) -> LadderState:
        """One tier (read only): ask builds the task → run_agent(chain=(this tier,)) → check allowlist → record picked (the act node does the action)."""
        t0 = time.monotonic()
        row: dict = {"rnd": s.get("rnd", 1), "tier": tier, "action": None, "detail": ""}
        try:
            task = self._ask(dict(s), tier)
            if task is None:
                return self._row(s, row, t0, "failed", "调用点说这档没有可交的现场 / 可选动作")
            if not isinstance(task, AgentTask):
                return self._row(s, row, t0, "failed", f"ask 回的不是 AgentTask:{type(task).__name__}")
            if task.tools not in READ_TOOLS:
                return self._row(s, row, t0, "failed", f"档节点只读:ask 给了 tools={task.tools},没问模型(动作只经 act)")
            task = dataclasses.replace(task, level="normal")     # high would draft + review across the whole chain, turning one tier into many (not allowed)
            if tier != "qwen":
                from .high import scrub_for_cloud
                task = dataclasses.replace(task, prompt=scrub_for_cloud(task.prompt))
            row["prompt"] = _clip(task.prompt)
            res = self._agent(task, tier)
            if not isinstance(res, AgentResult):
                return self._row(s, row, t0, "failed", f"单档调用回的不是 AgentResult:{type(res).__name__}")
        except Exception as e:  # broad catch on purpose: building the task / the tier failing = this tier failed, escalate; don't break the fallback
            return self._row(s, row, t0, "failed", f"{type(e).__name__}: {_clip(e)[:200]}")
        if not res.ok:
            mine = [a for a in res.attempts if a.backend == tier] or res.attempts
            st = "unavailable" if mine and all(a.status in UNAVAILABLE for a in mine) else "failed"
            why = ";".join(f"{a.backend}:{a.status}" + (f" {_clip(a.detail)[:120]}" if a.detail else "") for a in mine)
            return self._row(s, row, t0, st, why[:300])
        row["answer"] = _clip(res.text)
        act, why = parse_action(res.data)
        if act is None:
            return self._row(s, row, t0, "failed", why)
        act = dataclasses.replace(act, request_id=f"{FLOW}:{self.name}:{s.get('run_id', '')}:{row['rnd']}:{tier}")
        row["action"] = clean(dataclasses.asdict(act))
        if _depth(act.args) > ARGS_DEPTH:
            return self._row(s, row, t0, "refused", f"动作参数嵌套超过 {ARGS_DEPTH} 层,没执行")
        if row["action"]["args"] != act.args:              # masking changed the args: act would not get what the model picked
            return self._row(s, row, t0, "refused", "动作参数里像密钥 / 带密钥键名,没执行")
        if act.name == NONE:
            return self._row(s, row, t0, "failed", _clip(f"模型说没有能安全做的动作:{act.why}")[:300])
        if act.name not in self.allowed:
            return self._row(s, row, t0, "refused", f"动作 {_clip(act.name)[:40]!r} 不在白名单 {sorted(self.allowed)},没执行")
        if hit := next((t for t in _texts(act.args) if NEVER.search(t)), ""):
            return self._row(s, row, t0, "refused", f"动作参数带开启 / 发送 / 付款 / 删除类字眼({_clip(hit)[:40]}),没执行")
        return self._row(s, row, t0, "picked", "")

    def _agent(self, task: AgentTask, tier: str) -> AgentResult:
        if self._run is not None:
            return self._run(task, chain=(tier,))
        from .runner import run_agent
        return run_agent(task, self.backends, chain=(tier,))

    @staticmethod
    def _row(s: LadderState, row: dict, t0: float, status: str, detail: str) -> LadderState:
        row.update(status=status, detail=detail, ms=int((time.monotonic() - t0) * 1000))
        return {"tier": row["tier"], "tried": [*(s.get("tried") or []), row]}

    def act(self, s: LadderState) -> LadderState:
        """The only external side-effect node: run the previous tier's picked action (with request_id). With a checkpoint (maybe
        re-entered on resume) read back first; if already fixed, do nothing."""
        tried = [dict(r) for r in (s.get("tried") or [])]
        row = tried[-1]
        a = row.get("action") or {}
        action = Action(str(a.get("name", "")), dict(a.get("args") or {}), str(a.get("why", "")), str(a.get("request_id", "")))
        t0 = time.monotonic()
        if self.wait and self._safe_check(s):
            row.update(status="done", detail="动作前读回已修好(续跑重进 / 自己好了),没再动手")
            return {"tried": tried}
        try:
            ar = self._act(dict(s), action)
        except Exception as e:  # broad catch on purpose: raising inside the action = may have taken effect, the next tier must not redo
            ar = ActResult("unknown", f"动作抛错,结果不明:{type(e).__name__}: {e}")
        ok = isinstance(ar, ActResult) and ar.status in ("done", "failed", "unknown")
        detail = ar.detail if ok else f"act 回了 {ar!r},按结果不明"
        row.update(status=ar.status if ok else "unknown", detail=_clip(detail)[:300],
                   ms=int(row.get("ms") or 0) + int((time.monotonic() - t0) * 1000))
        return {"tried": tried}

    def _safe_check(self, s: LadderState) -> bool:
        try:
            return bool(self._check(dict(s)))
        except Exception:  # broad catch on purpose: readback before acting failed = treat as not fixed and act (the action carries request_id)
            return False

    def verify(self, s: LadderState) -> LadderState:
        """Code readback: check true = fixed (credit this tier if it acted, else it fixed itself). Acted but readback raised = unknown (stop escalating)."""
        tried = [dict(r) for r in (s.get("tried") or [])]
        last = tried[-1] if tried else {}
        acted = last.get("status") in ("done", "unknown")
        try:
            fixed, err = bool(self._check(dict(s))), ""
        except Exception as e:  # broad catch on purpose: readback itself failed: if acted = outcome unknown, else treat as not fixed and continue
            fixed, err = False, f"读回出错:{type(e).__name__}: {_clip(e)[:200]}"
        if acted:
            last["status"] = "ok" if fixed else ("unknown" if err or last.get("status") == "unknown" else "failed")
            last["detail"] = (last.get("detail") or "") + ("" if fixed else f";{err or '读回没修好'}")
        elif err and last:
            last["detail"] = (last.get("detail") or "") + f";{err}"
        out: LadderState = {"tried": tried, "fixed": fixed}
        if fixed:
            out["fixed_by"] = last.get("tier", "") if acted else "self"
            if acted and self.learn:
                self._mistake(s, tried, last)
        return out

    def rerun(self, s: LadderState) -> LadderState:
        """After a fix, run the program tier again to get output (reads, safe); still stuck = ask Alex (say readback said fixed but the program still fails)."""
        out = self._call_program(s)
        if out.ok:
            return {"ok": True, "result": out.result}
        return {"ok": False, "stuck": _clip(out.stuck), "scene": clean(out.scene),
                "ask_alex": f"{s.get('goal') or self.name}没做成:读回说修好了,但程序重跑还是不行({_clip(out.stuck)[:200]})。"}

    def ask_alex(self, s: LadderState) -> LadderState:
        """All failed / unknown: plain-words reason + scene + what each tier tried. With checkpoint = interrupt for Alex (no side effects
        before interrupt); without = just record the reason and end (the caller tells Alex as usual)."""
        reason = s.get("ask_alex") or self.explain(s)
        if not self.wait:
            return {"ask_alex": reason, "alex": "drop"}
        from ..adapters import flowgraph as FG
        v = FG.interrupt({"flow": FLOW, "name": self.name, "goal": s.get("goal", ""), "reason": reason,
                          "scene": s.get("scene"), "tried": summary(s.get("tried") or [], s.get("rnd"))})
        choice = str((v.get("choice") if isinstance(v, dict) else v) or "").strip()
        return {"ask_alex": reason, "alex": "retry" if choice == "retry" else "drop"}

    # ---------------- routes (one test per edge)
    @staticmethod
    def _next(s: LadderState) -> str:
        done = {r.get("tier") for r in (s.get("tried") or []) if r.get("rnd") == s.get("rnd")}
        return next((t for t in (s.get("order") or []) if t not in done), "")

    def after_program(self, s: LadderState) -> str:
        if s.get("ok"):
            return "ok"
        return self._next(s) or "exhausted"

    @staticmethod
    def after_tier(s: LadderState) -> str:
        return "act" if (s.get("tried") or [{}])[-1].get("status") == "picked" else "skip"

    def after_verify(self, s: LadderState) -> str:
        if s.get("fixed"):
            return "fixed"
        last = (s.get("tried") or [{}])[-1]
        if last.get("status") == "unknown":
            return "unknown"
        return self._next(s) or "exhausted"

    @staticmethod
    def after_rerun(s: LadderState) -> str:
        return "ok" if s.get("ok") else "stuck"

    @staticmethod
    def after_alex(s: LadderState) -> str:
        return "retry" if s.get("alex") == "retry" else "drop"

    # ---------------- graph
    def _tier_node(self, tier: str) -> Callable[[LadderState], LadderState]:
        def tier_node(s: LadderState) -> LadderState:
            return self.tier(tier, s)
        tier_node.__name__ = f"tier_{tier}"
        return tier_node

    def build(self) -> Any:
        from ..adapters import flowgraph as FG
        nodes: dict = {"program": self.program, **{t: self._tier_node(t) for t in self.tiers}, "act": self.act,
                       "verify": self.verify, "rerun": self.rerun, "ask_alex": self.ask_alex}
        tiers = {t: t for t in self.tiers}
        app = FG.build(LadderState, nodes, entry="program", name=f"{FLOW}-{self.name}", checkpointer=self.checkpointer,
                       edges=[("act", "verify")],
                       branches={
                           "program": (self.after_program, {"ok": FG.END, "exhausted": "ask_alex", **tiers}),
                           **{t: (self.after_tier, {"act": "act", "skip": "verify"}) for t in self.tiers},
                           "verify": (self.after_verify, {"fixed": "rerun", "unknown": "ask_alex",
                                                          "exhausted": "ask_alex", **tiers}),
                           "rerun": (self.after_rerun, {"ok": FG.END, "stuck": "ask_alex"}),
                           "ask_alex": (self.after_alex, {"retry": "program", "drop": FG.END}),
                       })
        # hard step cap when run alone: per round at most program + each tier (tier + act + verify) + rerun + ask_alex; caps broken
        # routing (instead of langgraph's default 10k). "done, retry" is a new resume and counts afresh. As a node in a parent graph, the parent's recursion_limit applies
        return app.with_config(recursion_limit=3 * len(self.tiers) + 8)

    # ---------------- side paths
    def explain(self, s: LadderState) -> str:
        """Plain words for Alex: the goal, where it stuck, what each tier tried (tier + status, no model words)."""
        goal = s.get("goal") or self.name
        tried = summary(s.get("tried") or [], s.get("rnd"))
        last = (s.get("tried") or [{}])[-1]
        head = ("有一档动了手但结果核不到,为免重复操作没再换档" if last.get("status") == "unknown" else
                "能用的模型都没修好" if tried else "现在没有能用的模型档")
        return f"{goal}没做成:{s.get('stuck') or '程序卡住'}。{head}" + (f"(试过:{tried})" if tried else "") + "。"

    def _mistake(self, s: LadderState, tried: list, fixer: dict) -> None:
        """Qwen really answered this round (has words) and failed, a cloud tier fixed it: scene + cloud's solution go to the mistake
        book (side path, errors don't affect the main flow)."""
        rnd = s.get("rnd")
        qwen = next((r for r in tried if r.get("rnd") == rnd and r.get("tier") == "qwen"), None)
        if fixer.get("tier") == "qwen" or qwen is None or not qwen.get("answer"):
            return
        try:
            from . import mistakebook as MB
            MB.safe_record(signal=MB.SIGNAL_EXIT_GATE, source=f"ladder:{self.name}",
                           messages=[{"role": "user", "content": fixer.get("prompt") or ""}],
                           qwen_output=qwen.get("answer") or "", final_answer=fixer.get("answer") or "",
                           reason=f"ladder {self.name}: qwen {qwen.get('status')} ({str(qwen.get('detail', ''))[:120]})"
                                  f" → {fixer.get('tier')} fixed, confirmed by readback",
                           meta={"task": f"ladder:{self.name}", "goal": s.get("goal", ""), "stuck": s.get("stuck", ""),
                                 "scene": s.get("scene"), "tried": summary(tried, rnd), "fixed_by": fixer.get("tier"),
                                 "request_id": (fixer.get("action") or {}).get("request_id", "")})   # re-entering verify on resume records again: dedupe on this
        except Exception:  # broad catch on purpose: side path, failing to write the mistake book doesn't affect the main flow
            pass


def summary(tried: list, rnd: Any = None) -> str:
    """One-line summary of tried (one round; rnd=None all): `qwen unavailable(…);codex failed(点了「x」;读回没修好)`."""
    rows = [r for r in tried if r.get("tier") != "program" and (rnd is None or r.get("rnd") == rnd)]
    return ";".join(f"{r.get('tier')} {r.get('status')}" + (f"({str(r.get('detail'))[:60]})" if r.get("detail") else "")
                    for r in rows)


def ladder(name: str, *, program: Program, ask: Ask, act: Act, check: Check, allowed: Iterable[str],
           tiers: tuple[str, ...] = CHAIN, backends: dict | None = None, run: Callable[..., AgentResult] | None = None,
           checkpointer: Any = None, wait: bool | None = None, learn: bool = True) -> Any:
    """Build an escalation fallback subgraph (usable as a parent-graph node or alone): alone without waiting → `app.invoke({"goal": ...})`;
    to interrupt for Alex → pass the checkpointer from `pg_checkpointer()` and `FG.run_thread(app, "ladder-<name>", business id, {...})`;
    as a node in a checkpointed parent → checkpointer=None + wait=True (inherits the parent's). Screenshots given by ask go to cloud
    tiers: don't pass private ones. Resume value `{"choice": "retry"}` = done, retry; anything else = drop.
    Read the final state from `ok` / `result` (output), `fixed_by` (tier that fixed), `ask_alex` (non-empty = plain words to tell Alex), `tried`."""
    return Ladder(name, program=program, ask=ask, act=act, check=check, allowed=allowed, tiers=tiers,
                  backends=backends, run=run, checkpointer=checkpointer, wait=wait, learn=learn).build()
