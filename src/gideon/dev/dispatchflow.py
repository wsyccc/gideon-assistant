# -*- coding: utf-8 -*-
"""The three LangGraph graphs for dispatching one item (spec docs/design/dispatch-flow.md).

- `dispatch-item` (`ItemFlow`, formerly `Dispatcher._dispatch`): one session round → switch engine / account / park / self-heal → dispatch again or close.
- `dispatch-session` (`SessionFlow`, formerly `_drive` + `_leg_outcome`): first run → watch → verify → repair loop → close / switch leg.
- `dispatch-heal` (`HealFlow`, formerly `_heal`): `selfheal.decide` judges once, one path per action.

The seams nodes call (engine choice and claim `_session`, first run, watch, verify, notify…) are still `Dispatcher` methods; the outer queue loop, lock and relay watching are not in the graphs.
No checkpoints: if the process dies, the next tick re-dispatches from the item status (worktree kept and reused); never resume mid-graph and redo side effects.
State holds live objects (item snapshot, relay, decisions), passed only within this process.
"""
from __future__ import annotations

import sys
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, TypedDict

from ..adapters import flowgraph as FG
from . import dispatch as D

ITEM_FLOW, SESSION_FLOW, LEG_FLOW, HEAL_FLOW = "dispatch-item", "dispatch-session", "dispatch-leg", "dispatch-heal"
#: This used to be an unbounded while loop, converging by leg switching (engines run out) / heal ledger / repair rounds; the graph's step limit must not be another gate
#: (raising midway = neither close nor park is reached), so set it where it is never hit
STEP_LIMIT = sys.maxsize


def _invoke(app: Any, state: dict) -> dict:
    return app.invoke(state, {"recursion_limit": STEP_LIMIT})


# ---------------------------------------------------------------- one item: from session start to close
class ItemState(TypedDict, total=False):
    it: Any            # this round's item snapshot
    extra: str         # prompt appended to the next session
    heal_extra: str    # the part of it given by self-heal (kept when another engine continues)
    tries: int         # re-dispatches so far for account / engine faults
    skip: Any          # engines that already hit quota for this item
    seen: Any          # item as of this round's start (park uses it to count reopens)
    out: Any           # this round's result; reaching END makes it the item's result
    step: str          # the node's verdict for routing


class ItemFlow:
    def __init__(self, d: "D.Dispatcher", agent: str, wt: Any, ops: bool):
        self.d, self.agent, self.wt, self.ops = d, agent, wt, ops

    def session(self, s: ItemState) -> dict:
        # park's gen = reopen count known when this round's session **started**: a reopen from before the start must not void this round's
        # failure; an external reopen while it runs may void it (a human decided to redo). Never read it after the session ends
        seen = self.d._park_seen(s["it"])
        out = self.d._session(s["it"], self.agent, wt=self.wt, ops=self.ops, extra=s["extra"], skip=s["skip"])
        return {"seen": seen, "out": out}

    @staticmethod
    def after_session(s: ItemState) -> str:
        out = s["out"]
        return "switch" if out.result == D.LEG and out.engine and out.engine not in s["skip"] else "settle"

    def switch_engine(self, s: ItemState) -> dict:
        """Switch leg: this engine hit quota and the wait is too long → the next one continues the same item; exhausted ones are not picked again."""
        it, out = s["it"], s["out"]
        skip = s["skip"] | {out.engine}
        D.log_event("leg_switch", item=it.id, engine=out.engine, why=out.detail[:300], skip=sorted(skip))
        # keep the self-heal instruction (what to fix this round) and append the handover note after it (overwriting would hide what to fix from the next engine)
        note = D.LEG_NOTE.format(engine=out.engine, id=it.id)
        return {"skip": skip, "extra": (s["heal_extra"] + "\n\n" if s["heal_extra"] else "") + note}

    def settle(self, s: ItemState) -> dict:
        out = s["out"]
        if out.result == D.LEG:             # should not get here (exhausted engines are not picked again): treat as blocked and self-heal, never drop silently
            out = replace(out, result=D.BLOCKED, detail=f"engine switch did not happen: {out.detail}")
        if out.result == D.VERIFIED:
            self.d._clear_faults(s["it"].id)
        return {"out": out}

    @staticmethod
    def after_settle(s: ItemState) -> str:
        out = s["out"]
        if out.result not in (D.UNVERIFIED, D.BLOCKED):
            return "done"
        return "account" if out.fault else "park"

    def account_fault(self, s: ItemState) -> dict:
        """Account / engine broke: blame the account, not the item → re-dispatch on another account / engine, never park; not applicable (ops / foreign landing / human changed the status /
        reopen failed) → park + self-heal as usual."""
        got = self.d._account_fault(s["it"], s["out"], self.wt, self.ops, s["tries"] + 1)
        if got is None:
            return {"step": "park"}
        done, it, extra = got
        update = {"tries": s["tries"] + 1, "it": it, "extra": extra, "step": "again" if done is None else "done"}
        return update if done is None else {**update, "out": done}

    def park_item(self, s: ItemState) -> dict:
        d, it, out = self.d, s["it"], s["out"]
        d._fault_sig.pop(it.id, None)   # last round's account fault was worked around: this close follows the self-heal verdict
        D.park(out, seen=s["seen"])
        if not d.heal or D.EX.for_item(it) is not None:     # external-repo item: self-heal criteria / deploy steps are all this repo's, not applicable → hand to a human
            why = "自愈关闭" if not d.heal else "外部仓单不自愈"   # Chinese by design (as are the other Decision notes below): owner notification
            d._notify_human(it.id, out, D.SH.Decision("human", D.SH.HUMAN, why))
            return {"step": "done"}
        return {"step": "heal"}

    def heal(self, s: ItemState) -> dict:
        extra = self.d._heal(s["it"], s["out"], self.wt)
        if not extra:
            return {"step": "done"}
        step = "resume" if D.RR.CAUSE in self.d._last_kinds else "reopen"
        return {"extra": extra, "heal_extra": extra, "step": step}

    def resume_rebase(self, s: ItemState) -> dict:
        """Git restored: only continue items still in progress, don't override an external block / done."""
        it = s["it"]
        try:
            current = self.d.backlog_at(self.wt).read_back(it.id)
        except (D.B.BacklogError, D.BD.DbError, OSError):
            return {"step": "done"}
        if current is None or current.status not in ("open", "doing"):
            return {"step": "done"}
        D.unpark(it.id)
        return {"it": current, "step": "again"}

    def reopen_item(self, s: ItemState) -> dict:
        """Another round: unpark and put the item back to open (the session starts it)."""
        d, it, out = self.d, s["it"], s["out"]
        try:
            D.unpark(it.id)
            reopened = d._reopen(it.id, self.wt, "dispatch self-heal: one more round")
        except (D.B.BacklogError, D.BD.DbError, OSError) as e:
            d._notify_human(it.id, out, D.SH.Decision("human", D.SH.HUMAN, f"自愈要重开排期但失败:{str(e)[:120]}"))
            return {"step": "done"}
        try:                               # next round's snapshot = the real item re-read (read_back from the source of truth): our own / external reopens during the run count as known
            it = d.backlog_at(self.wt).read_back(it.id) or (D.seen_reopened_now(it) if reopened else it)
        except (D.B.BacklogError, D.BD.DbError, OSError):   # unreadable: +1 only if we really reopened (conservative lower bound)
            it = D.seen_reopened_now(it) if reopened else it
        return {"it": it, "step": "again"}

    @staticmethod
    def by_step(s: ItemState) -> str:
        return s["step"]

    def build(self) -> Any:
        nodes = {"session": self.session, "switch_engine": self.switch_engine, "settle": self.settle,
                 "account_fault": self.account_fault, "park_item": self.park_item, "heal": self.heal,
                 "resume_rebase": self.resume_rebase, "reopen_item": self.reopen_item}
        return FG.build(ItemState, nodes, entry="session", name=ITEM_FLOW,
                        edges=[("switch_engine", "session")],
                        branches={
                            "session": (self.after_session, {"switch": "switch_engine", "settle": "settle"}),
                            "settle": (self.after_settle, {"done": FG.END, "account": "account_fault", "park": "park_item"}),
                            "account_fault": (self.by_step, {"park": "park_item", "again": "session", "done": FG.END}),
                            "park_item": (self.by_step, {"done": FG.END, "heal": "heal"}),
                            "heal": (self.by_step, {"done": FG.END, "resume": "resume_rebase", "reopen": "reopen_item"}),
                            "resume_rebase": (self.by_step, {"done": FG.END, "again": "session"}),
                            "reopen_item": (self.by_step, {"done": FG.END, "again": "session"}),
                        })

    def run(self, it: Any) -> Any:
        start = {"it": it, "extra": "", "heal_extra": "", "tries": 0, "skip": frozenset()}
        return _invoke(self.build(), start)["out"]


# ---------------------------------------------------------------- one session round: first run to close / switch leg
class SessionState(TypedDict, total=False):
    rc: int            # first-run return code
    why: str           # relay's end reason
    repairs: int       # repair rounds run so far
    verdict: Any       # latest verification
    leg_detail: str    # reason for switching leg
    out: Any           # this round's result
    step: str          # the node's verdict for routing


class SessionFlow:
    def __init__(self, d: "D.Dispatcher", it: Any, rl: Any, wt: Any, ops: bool, extra: str = ""):
        self.d, self.it, self.rl, self.wt, self.ops, self.extra = d, it, rl, wt, ops, extra
        self.engine = getattr(rl, "engine", D.DE.CLAUDE)

    def _outcome(self, result: str, detail: str) -> Any:
        return D.Outcome(self.it.id, result, detail, self.rl.session_id, agent=self.rl.agent)

    def _verified(self, detail: str) -> Any:
        """Verification passed: clean up (worktree / branch); cleanup notes are appended to the result."""
        note = "" if self.ops else self.d.cleanup(self.it.id)
        return self._outcome(D.VERIFIED, f"{detail}" + (f" (cleanup: {note})" if note else ""))

    def first_run(self, s: SessionState) -> dict:
        d, it, rl, wt = self.d, self.it, self.rl, self.wt
        d._last_kinds = ()
        d._stalled_rebase = None
        rl.on_timeout = lambda _rc, rnd: d._timeout_report(it, rl, wt, rnd)
        note = (D.AGY_NOTE if self.engine == D.DE.AGY else
                D.CODEX_NOTE if getattr(rl, "codex", None) is not None else "")
        cwd = wt if wt is not None else d.root
        with (rl.guard() if hasattr(rl, "guard") else nullcontext()):     # the first run also registers the watch lock, so `relay stop` can stop it
            rc = d._first_run(rl, d.prompt(it, rl, wt) + note + self.extra, cwd)
        D.R.log_event(rl.sdir, "dispatch_first_run", item=it.id, rc=rc)
        if rc == -9:
            d._timeout_report(it, rl, wt, 0)
        return {"rc": rc, "repairs": 0}

    def after_first_run(self, s: SessionState) -> str:
        if (getattr(self.rl, "fault", None) or {}).get("kind") == "broken":
            return "broken"
        return "no_slot" if s["rc"] == D.LEG_RC else "attach"

    def broken_binary(self, s: SessionState) -> dict:
        """The local binary crashed: even with a session file written, resuming would crash too → no relay, re-dispatch on another engine.
        Verify first as usual: changes may have been pushed before the crash, and unfixable failures such as foreign landings must block the engine switch."""
        v = self.d.verify(self.it.id, self.wt, ops=self.ops)
        self.d._last_kinds = tuple(p.kind for p in v.problems)
        if v.result == D.VERIFIED:      # finished and verified before the crash: close and clean up as usual, don't re-dispatch as a failure
            return {"out": self._verified(v.detail)}
        why = f"local codex binary crashed rc={s['rc']}: {self.rl.fault.get('detail', '')};{v.detail}"
        return {"out": self._outcome(D.UNVERIFIED, why)}

    def no_slot(self, s: SessionState) -> dict:
        """No usable slot on the first run under auto: hand to the next engine, no relay."""
        rl, eng = self.rl, self.engine
        hooks = str(getattr(rl, "hooks_problem", "") or "")
        return {"leg_detail": f"{eng} hook-trust readback failed before the first run ({hooks[:200]})" if hooks else
                f"{eng} has no usable slot for the first run ({str(getattr(rl.auth, 'wait_reason', ''))[:200]})"}

    def attach(self, s: SessionState) -> dict:
        """Session record found → prepare for relay watching; none = the session never started (relay would wait for the session file forever, stay out)."""
        d, rl = self.d, self.rl
        sf = rl.session_file()
        if sf is None:
            return {"step": "lost"}
        if (check_rebase := getattr(rl, "check_rebase_progress", None)) is not None:
            check_rebase()
        # first run ended normally without writing the done marker → treat as "a round we resumed ourselves": relay nudges after 2 minutes instead of the nudge threshold
        own = rl.state_of(sf) if hasattr(rl, "state_of") else D.Q.session_state(sf)
        if own.state != D.Q.UNKNOWN:        # leave it if the pool can't tell (empty uuid): don't overwrite "our own round" with an empty string
            rl.own_last_uuid = own.uuid
        rl.proc_gone = s["rc"] < 0          # killed by signal / hit a limit: process is dead, resume on the short ENDED threshold even if the last entry is a tool call
        return {"step": "watch"}

    def no_session(self, s: SessionState) -> dict:
        d, rl, rc = self.d, self.rl, s["rc"]
        d._first_run_fault(rl, rc)
        if (getattr(rl, "fault", None) or {}).get("kind") == "limited" and rl.leg_switch_s > 0:
            free = rl.auth.next_free_at() if rl.auth is not None else rl.fault.get("until")
            wait = (free - d._now()) if free is not None else None
            if wait is None or wait > rl.leg_switch_s:
                return {"leg_detail": f"{self.engine} first run hit a rate limit: {rl.fault.get('detail', '')[:200]}", "step": "leg"}
            # short rate limit (≤ leg_switch_s, or managed mode with another account free now): stay on this engine, re-dispatch switches account / sleeps until free, never switch engine
            rl.fault["stay_engine"] = True
            if free is not None and wait > 0:
                rl.fault["wait_until"] = free
        return {"out": self._outcome(D.UNVERIFIED, f"会话没起来 rc={rc},看 {rl.sdir}/run-000.json"), "step": "done"}   # 「会话没起来」 (session did not start) is a selfheal TRANSIENT marker

    def watch(self, s: SessionState) -> dict:
        why = self.d._watch(self.rl)         # rate limits / stalls are all left to relay until the done / blocked marker
        if why.startswith(D.R.LEG):          # quota wait too long under auto: `dispatch-item` continues with the next engine
            return {"why": why, "leg_detail": why, "step": "leg"}
        return {"why": why, "step": "check"}

    def check(self, s: SessionState) -> dict:
        why = s["why"]
        v = self.d.verify(self.it.id, self.wt, ops=self.ops)
        if v.result == D.VERIFIED and not why.startswith(D.R.DONE):
            v = D.Verdict(D.UNVERIFIED, f"item is done but relay ended with reason {why}")
        elif v.result == D.UNVERIFIED and why.startswith(D.R.BLOCKED):
            v = D.Verdict(D.BLOCKED, f"{why};{v.detail}", v.problems)
        return {"verdict": v}

    def after_check(self, s: SessionState) -> str:
        v = s["verdict"]                     # anything relay did not end as done is never repairable
        return "repair" if v.repairable and s["repairs"] < self.d.max_repairs else "conclude"

    def repair(self, s: SessionState) -> dict:
        """Session says done but verification failed: resume the same session with the failures, verify again."""
        d, it, rl, ops, v = self.d, self.it, self.rl, self.ops, s["verdict"]
        repairs = s["repairs"] + 1
        D.R.log_event(rl.sdir, "dispatch_repair", item=it.id, round=repairs, problems=[p.line() for p in v.problems])
        (rl.sdir / D.R.DONE).unlink(missing_ok=True)
        lines = "\n".join(f"- {p.line()}" + (f" → {hint.format(id=it.id)}" if (hint := D._fix_hint(p.kind, ops)) else "")
                          for p in v.problems)
        tmpl = D.OPS_REPAIR_PROMPT if ops else D.REPAIR_PROMPT
        rl.prompt = tmpl.format(n=repairs, max=d.max_repairs, id=it.id, expert=it.expert, problems=lines,
                                done_cmd="{done_cmd}", block_cmd="{block_cmd}")
        if (spec := D.EX.for_item(it)) is not None and not ops:
            rl.prompt = D.EX.adapt_prompt(rl.prompt, spec, d.root)
        rl.kick = f"verify_repair_{repairs}"
        return {"repairs": repairs}

    def conclude(self, s: SessionState) -> dict:
        d, rl, v, repairs = self.d, self.rl, s["verdict"], s["repairs"]
        result, detail = v.result, v.detail
        d._last_kinds = tuple(p.kind for p in v.problems)
        d._stalled_rebase = getattr(rl, "rebase_stalled", None)
        if d._stalled_rebase is not None:
            d._last_kinds += (D.RR.CAUSE,)
        if result == D.UNVERIFIED and repairs:
            result, detail = D.BLOCKED, f"核验没过,修复 {repairs} 轮仍不过:{detail}"   # boilerplate stripped by selfheal (_BOILER)
        if result == D.VERIFIED:
            if not self.ops:
                note = d.cleanup(self.it.id)
                if note:
                    detail = f"{detail} (cleanup: {note})"
        elif not self.ops:
            detail = f"{detail}(worktree 留着:{self.wt})"   # 「worktree 留着」 = "worktree kept"; stripped by selfheal (_BOILER)
        return {"out": self._outcome(result, detail)}

    def leg_verify(self, s: SessionState) -> dict:
        """Verify before switching leg: the previous engine may have written backlog done / block before hitting quota — if it verifies, close as usual."""
        v = self.d.verify(self.it.id, self.wt, ops=self.ops)
        if v.result == D.VERIFIED:
            return {"verdict": v, "out": self._verified(v.detail), "step": "done"}
        return {"verdict": v, "step": "status"}

    def leg_status(self, s: SessionState) -> dict:
        """Item no longer open / doing (done but unverified = repair round, blocked / dropped = a human's or session's decision) → park / self-heal per the verification,
        never hand the next engine the full start prompt to redo (it would `backlog start` a done item, repeat successful ops, ignore a block)."""
        d, it, v, detail = self.d, self.it, s["verdict"], s["leg_detail"]
        try:
            cur = d.backlog_at(self.wt).read_back(it.id)
        except (D.B.BacklogError, D.BD.DbError, OSError):
            cur = None
        status = getattr(cur, "status", "")
        if status in ("open", "doing") and all(p.kind in D.REPAIRABLE for p in v.problems):
            return {"out": self._outcome(D.LEG, detail)}
        # unfixable failures such as foreign landings: park to the main session as before, never let the next engine continue
        d._last_kinds = tuple(p.kind for p in v.problems)
        result = D.BLOCKED if status in ("blocked", "") else v.result
        why = f"verification before engine switch: item is {status or 'unreadable'}, not handed on ({detail[:200]});{v.detail}"
        return {"out": self._outcome(result, why + ("" if self.ops else f"(worktree 留着:{self.wt})"))}

    @staticmethod
    def by_step(s: SessionState) -> str:
        return s["step"]

    def build(self) -> Any:
        nodes = {n: getattr(self, n) for n in ("first_run", "broken_binary", "no_slot", "attach", "no_session", "watch",
                                               "check", "repair", "conclude", "leg_verify", "leg_status")}
        return FG.build(SessionState, nodes, entry="first_run", name=SESSION_FLOW,
                        edges=[("broken_binary", FG.END), ("no_slot", "leg_verify"), ("repair", "watch"),
                               ("conclude", FG.END), ("leg_status", FG.END)],
                        branches={
                            "first_run": (self.after_first_run, {"broken": "broken_binary", "no_slot": "no_slot",
                                                                 "attach": "attach"}),
                            "attach": (self.by_step, {"lost": "no_session", "watch": "watch"}),
                            "no_session": (self.by_step, {"leg": "leg_verify", "done": FG.END}),
                            "watch": (self.by_step, {"leg": "leg_verify", "check": "check"}),
                            "check": (self.after_check, {"repair": "repair", "conclude": "conclude"}),
                            "leg_verify": (self.by_step, {"done": FG.END, "status": "leg_status"}),
                        })

    def build_leg(self) -> Any:
        """Only the two leg-switch steps (`Dispatcher._leg_outcome`)."""
        return FG.build(SessionState, {"leg_verify": self.leg_verify, "leg_status": self.leg_status},
                        entry="leg_verify", name=LEG_FLOW, edges=[("leg_status", FG.END)],
                        branches={"leg_verify": (self.by_step, {"done": FG.END, "status": "leg_status"})})

    def run(self) -> Any:
        return _invoke(self.build(), {})["out"]

    def leg(self, detail: str) -> Any:
        return _invoke(self.build_leg(), {"leg_detail": detail})["out"]


# ---------------------------------------------------------------- self-heal when stuck
class HealState(TypedDict, total=False):
    out: Any           # this round's result (failures found by the re-check are appended to the text)
    dec: Any           # `selfheal.Decision` (re-judged if deploy / repair / backoff fails)
    prompt: str        # non-empty = another round, appended to the session prompt


class HealFlow:
    def __init__(self, d: "D.Dispatcher", it: Any, wt: Any):
        self.d, self.it, self.wt = d, it, wt

    def enter(self, s: HealState) -> dict:
        return {"prompt": ""}

    def after_enter(self, s: HealState) -> str:
        kinds = self.d._last_kinds
        return "rebase" if self.wt is not None and D.RR.CAUSE in kinds and D.NO_OWNER not in kinds else "classify"

    def rebase(self, s: HealState) -> dict:
        return {"prompt": self.d._heal_rebase(self.it, s["out"], self.wt, self.d.ledger())}

    def classify(self, s: HealState) -> dict:
        d, it, wt, out = self.d, self.it, self.wt, s["out"]
        head = ""
        if wt is not None:
            rc, o = d.git(wt, "rev-parse", "--verify", "-q", "HEAD^{commit}")
            head = o.strip() if rc == 0 else ""
        more = d._live_extra(out.detail, wt)            # "awaiting live test" text: re-check the service / review that verify skipped for blocked items
        if more:
            out = replace(out, detail=out.detail + "(另:" + ";".join(t for _, t in more) + ")")   # 「(另:」 = "also:", split on by selfheal
        kinds = tuple(d._last_kinds) + tuple(k for k, _ in more)
        dec = D.SH.decide(it.id, out.detail, d.ledger(), problem_kinds=kinds, head=head, human_probe=d.human_probe)
        D.log_event("heal_decision", item=it.id, action=dec.action, cause=dec.kind, note=dec.note, fault=dec.fid)
        return {"out": out, "dec": dec}

    @staticmethod
    def by_action(s: HealState) -> str:
        dec = s["dec"]
        if dec.action == "handoff":
            return "foreign" if dec.kind == D.SH.FOREIGN else "handoff"
        if dec.action in ("human", "stall"):
            return "human"
        return dec.action if dec.action in ("redispatch", "deploy", "retry_later", "fix", "await_live") else "quiet"

    def redispatch(self, s: HealState) -> dict:
        d, it, out, dec = self.d, self.it, s["out"], s["dec"]
        d.ledger().daily("healed", item=it.id, what=dec.note)
        if dec.kind == D.SH.REVIEW:
            return {"prompt": D.HEAL_REVIEW_PROMPT.format(id=it.id, detail=out.detail[:900])}
        if dec.kind == D.SH.PROCESS:             # include last block text verbatim + each gate's proper path
            table = D.PROCESS_HINT if self.wt is not None else {**D.PROCESS_HINT, **D.PROCESS_HINT_SHARED_TREE}
            hints = "\n".join(f"- {g}:{table[g]}" for g in D.SH.gates_for(out.detail, tuple(d._last_kinds)) if g in table)
            return {"prompt": D.HEAL_PROCESS_PROMPT.format(note=dec.note, detail=out.detail[:2000], hints=hints)}
        return {"prompt": D.HEAL_GENERIC_PROMPT.format(id=it.id, detail=out.detail[:600])}

    def deploy(self, s: HealState) -> dict:
        d, it, out, dec, led = self.d, self.it, s["out"], s["dec"], self.d.ledger()
        ok, what = d._run_deploy(out.detail, self.wt)
        human = D.SH.Decision
        if not ok and what.startswith(D.DEPLOY_BUSY):   # service busy, not restarted != deploy failure: schedule a delayed retry, never push Alex
            rec = led.busy_beat(dec.fid) if dec.fid else {}
            if "另有要 Alex 做的" in dec.note:             # selfheal marker "Alex also has something to do": report human items anyway (never swallowed by the delayed retry); restart after he reopens
                return {"dec": human("human", D.SH.DEPLOY, dec.note, tried=[f"{D.DEPLOY_BUSY},这次没能重启"], fid=dec.fid)}
            if rec.get("busy", 0) >= D.DEPLOY_BUSY_MAX:
                return {"dec": human("human", D.SH.DEPLOY, f"服务连续 {rec['busy']} 次都在忙,一直没能重启",
                                     tried=[f"等忙完再重启 {rec['busy']} 次"], fid=dec.fid)}
            at = (datetime.now(timezone.utc) + timedelta(minutes=D.DEPLOY_BUSY_RETRY_MIN)).isoformat(timespec="seconds")
            return {"dec": human("retry_later", D.SH.DEPLOY, f"{D.DEPLOY_BUSY},{D.DEPLOY_BUSY_RETRY_MIN} 分钟后自动重试部署",
                                 retry_at=at, fid=dec.fid)}
        if not ok:
            return {"dec": human("human", D.SH.DEPLOY, "自动执行部署步骤没过(读回仍不对)", tried=[what], fid=dec.fid)}
        led.daily("healed", item=it.id, what=what)
        if "另有要 Alex 做的" in dec.note:               # deploy done; still report the remaining human asks
            return {"dec": human("human", D.SH.DEPLOY, dec.note, tried=[what], fid=dec.fid)}
        return {"prompt": D.HEAL_DEPLOY_PROMPT.format(id=it.id, what=what)}

    def after_deploy(self, s: HealState) -> str:
        return "done" if s["prompt"] else self.by_action(s)

    def retry_later(self, s: HealState) -> dict:
        d, it, dec = self.d, self.it, s["dec"]
        D.retry_set(it.id, dec.retry_at)
        d._handled.add(it.id)
        d.ledger().daily("healed", item=it.id, what=dec.note)
        try:
            D.unpark(it.id)
            d._reopen(it.id, self.wt, f"dispatch self-heal: {dec.note}")
        except (D.B.BacklogError, D.BD.DbError, OSError):
            return {"dec": D.SH.Decision("human", D.SH.TRANSIENT, "退避重试要重开排期但失败", fid=dec.fid)}
        if dec.edge:                      # only a really scheduled backoff skips the consecutive-failure count (a failed reopen turned human still counts)
            d._edge.add(it.id)
        return {}

    def after_retry(self, s: HealState) -> str:
        return "human" if s["dec"].action == "human" else "done"

    def fix_session(self, s: HealState) -> dict:
        """Blocker the main session can handle: hand to the repair session, never push Alex."""
        dec, prompt = self.d._run_fix(self.it, s["out"], s["dec"])
        if prompt:
            self.d.ledger().daily("healed", item=self.it.id, what=f"修复会话处理了主会话侧卡点:{dec.note}")   # daily digest for the owner (Chinese)
        return {"dec": dec, "prompt": prompt}

    def after_fix(self, s: HealState) -> str:
        step = "done" if s["prompt"] else self.by_action(s)
        return step if step in ("human", "handoff") else "done"

    def await_live(self, s: HealState) -> dict:
        """Only real-world acceptance is missing: don't report "stuck"; say in one plain sentence what to check next time."""
        d, it, dec = self.d, self.it, s["dec"]
        d._edge.add(it.id)
        d._handled.add(it.id)
        D.log_event("heal_await_live", item=it.id, ask=dec.ask, fault=dec.fid)
        try:
            d.backlog.transition(it.id, "note", f"等实测:{dec.ask}(代码已上线,只差真实事件验收;对就 done,不对就 reopen)")   # 「等实测:」 marker parsed by selfheal
        except (D.B.BacklogError, D.BD.DbError, OSError) as e:
            D.log_event("heal_note_failed", item=it.id, error=str(e)[:200])
        if not dec.reported and d.notify and d._notify_human(it.id, s["out"], dec) and dec.fid:   # with notifications off, don't record it as reminded
            d.ledger().mark_reported(dec.fid)
        return {}

    def hold_foreign(self, s: HealState) -> dict:
        """A domain session landed changes it does not own: item → blocked, handed to the main session."""
        self.d._hold_foreign(self.it.id, s["out"], s["dec"], self.wt)
        return {}

    def handoff(self, s: HealState) -> dict:
        """Machine-side blocker (persistent Cloudflare block / repair session failed too): hand to the main session, never push Alex."""
        self.d._edge.add(self.it.id)
        self.d._handoff(self.it.id, s["dec"], self.wt)
        return {}

    def tell_human(self, s: HealState) -> dict:
        d, it, out, dec = self.d, self.it, s["out"], s["dec"]
        sig = D.heal_sig(dec, it.id, out.detail)
        if sig:
            d._fault_sig[it.id] = sig
        if sig and d._queue_mode and sig == d._breaker_load()["sig"]:
            # previous item stuck at the same place: let the queue breaker speak once; never push once per item
            d._tripped = {"sig": sig, "decision": dec}
            D.log_event("heal_same_fault", item=it.id, sig=sig)
            return {}
        if d._notify_human(it.id, out, dec) and dec.fid:
            d.ledger().mark_reported(dec.fid)
        return {}

    def build(self) -> Any:
        nodes = {n: getattr(self, n) for n in ("enter", "rebase", "classify", "redispatch", "deploy", "retry_later",
                                               "fix_session", "await_live", "hold_foreign", "handoff", "tell_human")}
        leaves = ("rebase", "redispatch", "await_live", "hold_foreign", "handoff", "tell_human")
        return FG.build(HealState, nodes, entry="enter", name=HEAL_FLOW, edges=[(n, FG.END) for n in leaves],
                        branches={
                            "enter": (self.after_enter, {"rebase": "rebase", "classify": "classify"}),
                            "classify": (self.by_action, {"redispatch": "redispatch", "deploy": "deploy",
                                                          "retry_later": "retry_later", "fix": "fix_session",
                                                          "await_live": "await_live", "foreign": "hold_foreign",
                                                          "handoff": "handoff", "human": "tell_human", "quiet": FG.END}),
                            "deploy": (self.after_deploy, {"done": FG.END, "human": "tell_human",
                                                           "retry_later": "retry_later"}),
                            "retry_later": (self.after_retry, {"done": FG.END, "human": "tell_human"}),
                            "fix_session": (self.after_fix, {"done": FG.END, "human": "tell_human", "handoff": "handoff"}),
                        })

    def run(self, out: Any) -> str:
        return _invoke(self.build(), {"out": out})["prompt"]


def graphs() -> dict:
    """The compiled graphs (for spec reconciliation / tests)."""
    item, sess, heal = ItemFlow(None, "", None, False), SessionFlow(None, None, None, None, False), HealFlow(None, None, None)
    return {ITEM_FLOW: item.build(), SESSION_FLOW: sess.build(), HEAL_FLOW: heal.build()}
