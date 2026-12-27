# -*- coding: utf-8 -*-
"""Replay harness for the single-item dispatch flow (used by `test_dispatch_replay.py`).

Enters only through `Dispatcher._dispatch`, swaps the **seams** (session / git / backlog DB / notification) for fakes that reply from a script, and records "what was called in what order"
and the final Outcome. `_dispatch / _session / _claimed_session / _drive / leg-switch verify / _heal / rebase recovery / account fault` are all real code,
and `selfheal.decide` + Ledger are real too (fed blocker text in the shape of live records).

Script = {seam name: [1st reply, 2nd reply, ...]}; after the last one it keeps replying that, unlisted seams use the default (one item, passes first time).
Record with `bin/gideon-python tests/dispatchreplay.py --record`: ⛔ only when the behaviour is meant to change; say in the commit which cases changed.
"""
# Chinese by design: blocker / verification texts and owner texts are parsed or written in Chinese by dispatch and selfheal.
from __future__ import annotations

import json
import re
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "src")]

from gideon.dev import backlog as B
from gideon.dev import dispatch as D
from gideon.dev import devengine as DE
from gideon.dev import rebaserecovery as RR
from gideon.dev import relay as R
from gideon.dev import selfheal as SH

ITEM = "bl-00000001"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "dispatch_replay.json"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
# fixed fake paths (not under tmp): they enter result texts -> fault identity hash, so recording and replay must match
WT, SDIR = Path("/nonexistent/gideon-replay/wt"), Path("/nonexistent/gideon-replay/relay")


class Script:
    def __init__(self, plan: dict):
        self.plan = {k: list(v) for k, v in plan.items()}
        self.trace: list[str] = []
        self.engine = DE.CLAUDE

    def take(self, seam: str, default=None):
        q = self.plan.get(seam)
        if not q:
            return default
        return q.pop(0) if len(q) > 1 else q[0]

    def log(self, *parts) -> None:
        line = " ".join(str(p) for p in parts)
        line = re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+(\+00:00)?", "<ts>", line)
        self.trace.append(line[:400])


def _maybe_raise(value):
    if value == "raise":
        raise B.BacklogError("script: backlog DB error")
    return value


class FakeBacklog:
    """Backlog in file-mode shape (db=None): status replies from the script."""
    db = None

    def __init__(self, s: Script, kind: str, expert: str):
        self.s, self.kind, self.expert, self.status = s, kind, expert, "open"

    def item(self, status: str) -> B.Item:
        return B.Item(id=ITEM, title="replay item", kind=self.kind, expert=self.expert, status=status, auto=True)

    def get(self, item_id):
        return self.item(_maybe_raise(self.s.take("get", self.status)))

    def read_back(self, item_id):
        st = self.s.take("read_back", "doing")
        self.s.log("backlog.read_back", st)
        _maybe_raise(st)
        return None if st is None else self.item(st)

    def transition(self, item_id, verb, text=""):
        self.s.log("backlog.transition", verb, text[:160])
        _maybe_raise(self.s.take("transition", "ok"))

    def items(self):
        return [self.item(self.status)]


class FakeAuth:
    def __init__(self, s: Script):
        self.s, self.account = s, "acct-a"

    def limited(self, until, text):
        self.s.log("auth.limited", until is not None)

    def auth_failed(self):
        self.s.log("auth.auth_failed")

    def next_free_at(self):
        return self.s.take("next_free_at", None)


class FakeRelay:
    def __init__(self, s: Script, sdir: Path, **kw):
        self.s, self.sdir, self.session_id, self.agent = s, sdir, kw["session_id"], kw["agent"]
        self.prompt, self.kick, self.extra_env = kw["prompt"], "", dict(kw.get("extra_env") or {})
        self.engine = s.engine
        self.codex, self.auth, self.fault, self.rebase_stalled = None, None, None, None
        self.leg_switch_s, self.hooks_problem, self.run_timeout_sec = 0, "", 0
        self.on_timeout, self.own_last_uuid, self.proc_gone = None, "", False
        if s.plan.get("check_rebase"):
            self.check_rebase_progress = lambda: s.log("check_rebase_progress")

    def gideon_dev_cmd(self, verb):
        return f"relay {verb}"

    def session_file(self):
        return (self.sdir / "s.jsonl") if self.s.take("session_file", True) else None

    def state_of(self, sf):
        state = self.s.take("state", "ended")
        return D.Q.SessionState(state, uuid="" if state == D.Q.UNKNOWN else "u1")

    def run(self):
        why = self.s.take("watch", f"{R.DONE}: ok")
        self.s.log("relay.run", why[:80], f"kick={self.kick}", f"leg={self.leg_switch_s}", f"gone={self.proc_gone}",
                   f"last={self.own_last_uuid}", self.prompt[:60].replace("\n", " "))
        if self.s.take("rebase_stalled", None):
            self.rebase_stalled = RR.Conflict(f"refs/heads/{D.branch_of(ITEM)}", "a" * 40, "b" * 40, "1/1")
        return why


class Replay(D.Dispatcher):
    backlog = property(lambda self: self.fbl)

    def backlog_at(self, where):
        return self.fbl

    # ---- engine pick / claim ----
    def pick_engine(self, ops, skip=frozenset(), avoid=""):
        eng = self.s.take("engine", DE.CLAUDE)
        self.s.log("pick_engine", eng, "skip=" + ",".join(sorted(skip)), "avoid=" + avoid)
        self.s.engine = eng
        return DE.Choice(eng, "script", {})

    def _engine_worktree_problem(self, engine, cwd):
        return self.s.take(f"worktree_problem:{engine}", "")

    def _codex_hook_problem(self, cwd, sid):
        return self.s.take("codex_hook_problem", "")

    def _has_switchable_next(self, engine, cwd, skip):
        return self.s.take("switchable", False)

    def _claim(self, it, sid, rec):
        why = self.s.take("claim", "")
        self.s.log("claim", sid, rec.get("engine"), why)
        return why

    def _release(self, item, sid, hist):
        self.s.log("release", sid, (hist or {}).get("result"))

    def _record(self, kind, rec):
        self.s.log("record", kind, rec.get("result"), str(rec.get("detail", ""))[:120])

    # ---- one session round ----
    def prompt(self, it, rl, wt=None):
        return "PROMPT"

    def _first_run(self, rl, prompt, cwd):
        rc = self.s.take("first_run", 0)
        extra = prompt[len("PROMPT"):].strip().replace("\n", " ")
        self.s.log("first_run", rl.session_id, "rc", rc, "extra=" + extra[:120])
        rl.fault = None
        if fault := self.s.take("first_fault", None):
            rl.fault = dict(fault)
        if self.s.take("with_auth", False):
            rl.auth = FakeAuth(self.s)
        rl.hooks_problem = self.s.take("hooks_problem", "")
        return rc

    def _first_run_fault(self, rl, rc):
        self.s.log("first_run_fault", rc)
        if fault := self.s.take("late_fault", None):
            rl.fault = dict(fault)

    def _timeout_report(self, it, rl, wt, rnd):
        self.s.log("timeout_report", rnd)

    def _watch(self, rl):
        why = rl.run()
        if fault := self.s.take("watch_fault", None):
            rl.fault = dict(fault)
        return why

    def verify(self, item_id, where=None, ops=False):
        result, detail, kinds = self.s.take("verify", [D.VERIFIED, "实测:ok", []])
        self.s.log("verify", result, detail[:80], "ops" if ops else "")
        return D.Verdict(result, detail, [D.Problem(k, detail) for k in kinds])

    def cleanup(self, item_id):
        note = self.s.take("cleanup", "")
        self.s.log("cleanup", note)
        return note

    # ---- close out / self-heal ----
    def _park_seen(self, it):
        return it

    def _clear_faults(self, item_id):
        self.s.log("clear_faults")

    def _reopen(self, item_id, wt, why):
        got = self.s.take("reopen", True)
        self.s.log("reopen", why[:120], got)
        return _maybe_raise(got)

    def _live_extra(self, detail, wt):
        return [tuple(x) for x in self.s.take("live_extra", [])]

    def _run_deploy(self, text, wt=None):
        ok, what = self.s.take("deploy", [True, "服务已在跑新版本(读回)"])
        self.s.log("run_deploy", ok, what)
        return ok, what

    def _run_fix(self, it, out, d):
        status = self.s.take("fix", "handoff")
        self.s.log("run_fix", status)
        if status == "redispatch":
            return SH.Decision("redispatch", SH.SESSION, "修好了", fid=d.fid), "FIXPROMPT"
        if status == "human":
            return SH.Decision("human", SH.SESSION, "只有你能做", ask="点一下", fid=d.fid), ""
        return SH.Decision("handoff", SH.SESSION, "没修成", tried=["交修复会话 1 次"], fid=d.fid), ""

    def _notify_human(self, item_id, out, d):
        sent = self.s.take("notify_sent", True)
        self.s.log("notify_human", d.action, d.kind, d.note[:100], sent)
        if sent:
            self._handled.add(item_id)
        return sent

    def _handoff(self, item_id, d, wt):
        self.s.log("handoff", d.kind, d.note[:100])
        self._handled.add(item_id)

    def _hold_foreign(self, item_id, out, d, wt):
        self.s.log("hold_foreign", d.note[:100])

    def _abort_rebase(self, sid, wt, conflict, branch):
        got = self.s.take("abort_rebase", True)
        self.s.log("abort_rebase", got)
        return got

    def _title(self, item_id):
        return "replay item"

    def _breaker_load(self):
        sig = self._fault_sig.get(ITEM, "") if self.s.take("same_fault", False) else ""
        return {"sig": sig, "streak": ["bl-00000002"] if sig else []}


def run_case(case: dict, tmp: Path, monkeypatch) -> dict:
    """Run one script -> {trace, outcome, state}. state = instance fields still visible outside the graph (the queue loop relies on them)."""
    s = Script(case.get("plan", {}))
    ops = case.get("ops", False)
    now = [T0]

    def sleep(sec):
        s.log("sleep", int(sec))
        now[0] += timedelta(seconds=sec)

    def relay_log(sdir, kind, **f):
        s.log("relay_event", kind, *(f"{k}={f[k]}" for k in sorted(f) if k != "why"))

    monkeypatch.setattr(D, "log_event", lambda kind, **f: s.log("event", kind, *(f"{k}={f[k]}" for k in sorted(f))))
    monkeypatch.setattr(R, "log_event", relay_log)
    monkeypatch.setattr(D, "park", lambda out, seen=None: s.log("park", out.result, out.detail[:80]))
    monkeypatch.setattr(D, "unpark", lambda item_id: s.log("unpark"))
    monkeypatch.setattr(D, "retry_set", lambda item_id, at: s.log("retry_set", at))
    kind, expert = ("ops", "gideon-calendar") if ops else ("feature", "gideon-dev")
    tier = (case.get("tier", "m"), "high")          # tier unreadable = empty model -> defer
    sids = iter(f"sid-{n}" for n in range(1, 99))
    wt = None if ops else WT
    runs = []
    for _ in range(case.get("repeat", 1)):          # dispatch several times over one state dir (new instance = next tick; the ledger accumulates)
        d = Replay(root=tmp / "repo", notify=case.get("notify", True), heal=case.get("heal", True),
                   engine=case.get("engine", DE.AUTO), max_repairs=case.get("max_repairs", D.MAX_REPAIRS),
                   dev_tier=lambda: tier, codex_tier=lambda: tier, agy_tier=lambda: tier,
                   relay_factory=lambda **kw: FakeRelay(s, SDIR / kw["session_id"], **kw),
                   new_session_id=lambda: next(sids), clock=lambda: now[0], sleep=sleep,
                   human_probe=(lambda text: True) if case.get("probe") else None,
                   git=lambda root, *args: (0, s.take("head", "c" * 40)))
        d.s, d.fbl = s, FakeBacklog(s, kind, expert)
        d._queue_mode = case.get("queue_mode", False)
        out = d._dispatch(d.fbl.item("open"), expert, wt=wt, ops=ops)
        state = {"handled": sorted(d._handled), "edge": sorted(d._edge), "fault_sig": d._fault_sig,
                 "tripped": bool(d._tripped), "avoid": d._avoid, "last_kinds": list(d._last_kinds)}
        runs.append({"outcome": dict(out.__dict__), "state": state})
    return {"trace": s.trace, "runs": runs}


# ---------------- scripts: shaped after live dispatch_history / dispatch_event (808 results, 1850 events) ----------------
def _v(result, detail, *kinds):
    return [result, detail, list(kinds)]


OK = _v("verified", "提交 abc 已在 origin/main;实测:跑过")
NOT_DONE = _v("unverified", "未 done:排期状态是 doing,不是 done", "not_done")
# a few kinds of openings of live blocked texts (private content removed)
B_HUMAN = _v("blocked", "block:需要 Alex 拍板:server 上的免密授权要不要收紧;他回一个字母即可")
B_DEPLOY = _v("blocked", "block:代码已提交推送;常驻服务还在跑旧版本:feishu-bot 需要重启换码")
B_DEPLOY_HUMAN = _v("blocked", "block:常驻服务还在跑旧版本:feishu-bot;另外要 Alex 在手机上点确认")
B_REVIEW = _v("blocked", "block:dev-review 有未修 high/medium 2 条,没修完")
B_PROCESS = _v("blocked", "block:pre-push 排队等锁 rc 75,没推上去")
B_TIMEOUT = _v("blocked", "block:群晖连接超时,稍后重试")
B_LIVE = _v("blocked", "block:等实测:下次充电时看一眼 Elsa 私信")
B_MAIN = _v("blocked", "block:主会话:ssh 到 server 补后台开关后解除")
B_API = _v("blocked", "blocked: fatal api error;未 done:排期状态是 doing,不是 done", "not_done")
B_AUTH = _v("blocked", "blocked: auth;未 done:排期状态是 doing,不是 done", "not_done")
B_CF = _v("blocked", "blocked: Failed to authenticate. API Error: 403 Attention Required! | Cloudflare")
B_WAIT = _v("blocked", "block:等 bl-12345678 做完才能接着做")
B_FOREIGN = _v("blocked", "落地改动不归它:领域开发闸兜底:gideon-deals 会话落地的改动有不归它的:services/x.py", D.NO_OWNER)
B_SERVICE = _v("unverified", "service_stale:常驻服务还在跑旧版本:feishu-bot", "service_stale")
BLOCK_WATCH = f"{R.BLOCKED}: 要 Alex 点确认"
DONE_WATCH = f"{R.DONE}: ok"
LEGW = f"{R.LEG}: agy hit a usage limit, earliest recovery 2026-12-13T13:31+00:00"
FAULT_LIMIT = {"engine": "codex", "account": "c1", "kind": "limited", "detail": "usage limit"}
FAULT_AUTH = {"engine": "codex", "account": "codex_a", "kind": "auth", "detail": "401"}
BROKEN = {"kind": "broken", "detail": "SIGILL"}


def _plan(**kw) -> dict:
    return {"plan": kw}


def _ops(**kw) -> dict:
    return {"ops": True, "plan": kw}


def _blocked(verdict, **kw) -> dict:
    """The session blocks itself and verification gets this text -> self-heal."""
    return _plan(watch=[BLOCK_WATCH], verify=[verdict], **kw)


def _fault(**kw) -> dict:
    return _plan(engine=["codex"], watch=["blocked: auth"], watch_fault=[FAULT_AUTH], verify=[NOT_DONE], **kw)


def _rebase(**kw) -> dict:
    """rebase stopped halfway and repair rounds used up -> recovery path."""
    return {"max_repairs": 0, **_plan(watch=["stalled: rebase"], rebase_stalled=[True], verify=[NOT_DONE], **kw)}


CASES: dict[str, dict] = {
    # ---- first round -> verify -> close out ----
    "verified-claude": _plan(verify=[OK]),
    "verified-codex-cleanup-note": _plan(engine=["codex"], cleanup=["main worktree could not fast-forward"]),
    "verified-ops": _ops(verify=[OK]),
    "first-run-timeout-then-done": _plan(first_run=[-9]),
    "broken-binary-already-done": _plan(engine=["codex"], first_run=[-4], first_fault=[BROKEN]),
    "broken-binary-switches": _plan(engine=["codex", "claude"], first_run=[-4, 0], first_fault=[BROKEN, None],
                                    verify=[NOT_DONE, OK]),
    "no-session": _plan(first_run=[1], session_file=[False], verify=[NOT_DONE]),
    "no-session-ops": _ops(first_run=[1], session_file=[False]),
    "no-session-heal-off": {"heal": False, **_plan(first_run=[1], session_file=[False])},
    "state-unknown-keeps-uuid": _plan(state=[D.Q.UNKNOWN]),
    "signal-killed-marks-gone": _plan(first_run=[-9]),
    # ---- usage limit in the first round ----
    "no-session-limited-leg": _plan(switchable=[True], engine=["codex", "claude"], first_run=[1, 0],
                                    session_file=[False, True], with_auth=[True, False],
                                    late_fault=[FAULT_LIMIT, None], next_free_at=[None], verify=[NOT_DONE, OK]),
    "no-session-limited-short-wait": _plan(switchable=[True], engine=["codex"], first_run=[1, 0],
                                           session_file=[False, True], with_auth=[True, False],
                                           late_fault=[FAULT_LIMIT, None], next_free_at=[1796126500.0], verify=[OK]),
    "short-wait-then-human-dropped": _plan(switchable=[True], engine=["codex"], first_run=[1], session_file=[False],
                                           with_auth=[True], late_fault=[FAULT_LIMIT], next_free_at=[1796126500.0],
                                           read_back=["doing", "dropped"]),
    "first-run-no-account-leg": _plan(switchable=[True], engine=["agy", "codex"], first_run=[D.LEG_RC, 0],
                                      with_auth=[True, False], verify=[NOT_DONE, OK]),
    "first-run-hooks-untrusted-leg": _plan(switchable=[True], engine=["codex", "claude"], first_run=[D.LEG_RC, 0],
                                           with_auth=[True, False], hooks_problem=["not trusted", ""], verify=[NOT_DONE, OK]),
    "leg-same-engine-again": _plan(engine=["agy"], first_run=[D.LEG_RC], with_auth=[True], verify=[NOT_DONE]),
    # ---- leg switch while watching (live leg_switch agy x2) ----
    "watch-leg-then-verified": _plan(switchable=[True], engine=["agy", "codex"], watch=[LEGW, DONE_WATCH],
                                     verify=[NOT_DONE, OK]),
    "watch-leg-already-done": _plan(engine=["agy"], watch=[LEGW], verify=[OK], cleanup=["worktree not removed"]),
    "watch-leg-item-blocked": _plan(engine=["agy"], watch=[LEGW], verify=[NOT_DONE], read_back=["blocked"]),
    "watch-leg-read-fails": _plan(engine=["agy"], watch=[LEGW], verify=[NOT_DONE], read_back=["raise"]),
    "watch-leg-done-unverified": _plan(engine=["agy"], watch=[LEGW], verify=[B_SERVICE], read_back=["done"]),
    "watch-leg-foreign": _plan(engine=["agy"], watch=[LEGW], verify=[B_FOREIGN]),
    "watch-leg-ops": _ops(engine=["agy"], watch=[LEGW], verify=[NOT_DONE], read_back=["open"]),
    # ---- repair loop ----
    "repair-once": _plan(verify=[NOT_DONE, OK]),
    "repair-twice-still-bad": _plan(verify=[NOT_DONE]),
    "repair-ops": _ops(verify=[NOT_DONE, OK]),
    "repair-then-watch-leg": _plan(switchable=[True], engine=["agy", "codex"], watch=[DONE_WATCH, LEGW, DONE_WATCH],
                                   verify=[NOT_DONE, NOT_DONE, OK]),
    "done-marker-missing": _plan(watch=["stalled: no progress for three rounds"], verify=[OK]),
    "session-block-not-repaired": _blocked(NOT_DONE),
    # ---- broken account / engine (live account_fault x3) ----
    "account-fault-switch": _plan(engine=["codex", "claude"], watch=["blocked: auth", DONE_WATCH],
                                  watch_fault=[FAULT_AUTH, None], verify=[NOT_DONE, OK]),
    "account-fault-exhausted": _fault(read_back=["doing", "doing", "doing", "open"]),
    "account-fault-exhausted-reopen-fails": _fault(reopen=["raise"]),
    "account-fault-exhausted-still-doing": _fault(),
    "account-fault-item-gone": _fault(read_back=["raise", "doing"]),
    "account-fault-item-done": _fault(read_back=["done"]),
    "account-fault-ops": _ops(engine=["codex"], watch=["blocked: auth"], watch_fault=[FAULT_AUTH], verify=[NOT_DONE]),
    # ---- claim / defer ----
    "claim-refused": _plan(claim=["another item is dispatching"]),
    "worktree-problem-next-engine": _plan(engine=["codex", "agy"], **{"worktree_problem:codex": ["no hooks"]}),
    "worktree-problem-fallback-claude": _plan(engine=["codex"], **{"worktree_problem:codex": ["no hooks"]}),
    # ---- self-heal paths (live heal_decision: human 89 / review 29 / deploy 16 / fix 13 / await_live 8 / process 3) ----
    "heal-human": _blocked(B_HUMAN),
    "heal-human-notify-fails": _blocked(B_HUMAN, notify_sent=[False]),
    "heal-off": {"heal": False, **_blocked(B_HUMAN)},
    "heal-review-then-verified": _plan(watch=[BLOCK_WATCH, DONE_WATCH], verify=[B_REVIEW, OK], head=["a" * 40]),
    "heal-review-stalls": _blocked(B_REVIEW, head=["a" * 40]),
    "heal-process": _plan(watch=[BLOCK_WATCH, DONE_WATCH], verify=[B_PROCESS, OK]),
    "heal-api-error": _blocked(B_API),
    "heal-transient-backoff": _blocked(B_TIMEOUT),
    "heal-transient-reopen-fails": _blocked(B_TIMEOUT, reopen=["raise"]),
    "heal-auth": _blocked(B_AUTH),
    "heal-deploy-ok": _plan(watch=[BLOCK_WATCH, DONE_WATCH], verify=[B_DEPLOY, OK]),
    "heal-deploy-fails": _blocked(B_DEPLOY, deploy=[[False, "读回仍旧版本"]]),
    "heal-deploy-busy": _blocked(B_DEPLOY, deploy=[[False, f"{D.DEPLOY_BUSY},稍后"]]),
    "heal-deploy-then-human": _blocked(B_DEPLOY_HUMAN),
    "heal-deploy-busy-and-human": _blocked(B_DEPLOY_HUMAN, deploy=[[False, f"{D.DEPLOY_BUSY},稍后"]]),
    "heal-await-live": _blocked(B_LIVE),
    "heal-await-live-note-fails": _blocked(B_LIVE, transition=["raise"]),
    "heal-await-live-but-stale": _blocked(B_LIVE, live_extra=[[["service_stale", "service_stale:feishu-bot 旧版本"]], []]),
    "heal-fix-handoff": _plan(watch=[BLOCK_WATCH, DONE_WATCH], verify=[B_MAIN, OK]),
    "heal-fix-fixed": _plan(watch=[BLOCK_WATCH, DONE_WATCH], verify=[B_MAIN, OK], fix=["redispatch"]),
    "heal-fix-needs-alex": _blocked(B_MAIN, fix=["human"]),
    "heal-foreign": _plan(verify=[B_FOREIGN]),
    "heal-reopen-fails": _blocked(B_REVIEW, reopen=["raise"]),
    "heal-reopen-read-back-fails": _plan(watch=[BLOCK_WATCH, DONE_WATCH], verify=[B_REVIEW, OK], read_back=["raise"]),
    "heal-queue-same-fault": {"queue_mode": True, **_blocked(B_HUMAN)},
    "heal-then-leg-keeps-instruction": _plan(switchable=[True], engine=["agy", "agy", "codex"],
                                             watch=[BLOCK_WATCH, LEGW, DONE_WATCH], verify=[B_REVIEW, NOT_DONE, OK]),
    # ---- corners (coverage gaps before the migration) ----
    "claim-then-no-tier": {"tier": "", **_plan(engine=["codex"])},
    "ops-leg-same-engine": _ops(engine=["agy"], first_run=[D.LEG_RC], with_auth=[True], verify=[NOT_DONE]),
    "account-short-wait-read-fails": _plan(switchable=[True], engine=["codex"], first_run=[1], session_file=[False],
                                           with_auth=[True], late_fault=[FAULT_LIMIT], next_free_at=[1796126500.0],
                                           read_back=["doing", "raise"]),
    "account-fault-reopen-read-still-doing": _fault(read_back=["doing", "doing", "doing", "doing"]),
    "account-fault-reopen-blocked": _fault(read_back=["doing", "doing", "doing", "blocked"]),
    "account-fault-already-open": _fault(read_back=["open"]),
    "heal-generic-redispatch": _plan(watch=[BLOCK_WATCH, DONE_WATCH], verify=[B_TIMEOUT, OK], reopen=[False]),
    "heal-deploy-ok-then-human": _blocked(B_DEPLOY_HUMAN, deploy=[[True, "服务已在跑新版本(读回)"]]),
    "watch-leg-verified-cleanup-note": _plan(engine=["agy"], watch=[LEGW], verify=[OK], cleanup=["branch not deleted"]),
    "repair-then-verified-cleanup-note": _plan(verify=[NOT_DONE, OK], cleanup=["main worktree could not fast-forward"]),
    "watch-progress-hook": _plan(check_rebase=[True], verify=[OK]),
    "heal-probe-satisfied": {"probe": True, **_plan(watch=[BLOCK_WATCH, DONE_WATCH], verify=[B_HUMAN, OK])},
    "heal-same-fault-trips-breaker": {"queue_mode": True, **_blocked(B_HUMAN, same_fault=[True])},
    # several ticks on one item (ledger accumulates)
    "repeat-human-goes-quiet": {"repeat": 2, **_blocked(B_HUMAN)},
    "repeat-transient-persists": {"repeat": 4, **_blocked(B_TIMEOUT)},
    "repeat-cloudflare": {"repeat": 4, **_blocked(B_CF)},
    "repeat-process-gate": {"repeat": 2, **_blocked(B_PROCESS)},
    "repeat-deploy-busy": {"repeat": 7, **_blocked(B_DEPLOY, deploy=[[False, f"{D.DEPLOY_BUSY},稍后"]])},
    "repeat-deploy-never-ok": {"repeat": 4, **_blocked(B_DEPLOY, deploy=[[False, "读回仍旧版本"]])},
    "repeat-fix-handoff": {"repeat": 3, **_blocked(B_MAIN)},
    "repeat-await-live-reported": {"repeat": 2, **_blocked(B_LIVE)},
    "repeat-wait-other": {"repeat": 2, **_blocked(B_WAIT)},
    # ---- rebase stopped halfway ----
    "rebase-abort-redispatch": {"max_repairs": 0, **_plan(watch=["stalled: rebase", DONE_WATCH], rebase_stalled=[True, None],
                                                          verify=[NOT_DONE, OK])},
    "rebase-stalled-repaired": _plan(watch=["stalled: rebase", DONE_WATCH], rebase_stalled=[True, None],
                                     verify=[NOT_DONE, OK]),
    "rebase-abort-fails": _rebase(abort_rebase=[False]),
    "rebase-twice": _rebase(),
    "rebase-item-blocked": _rebase(read_back=["blocked"]),
    "rebase-item-read-fails": _rebase(read_back=["raise"]),
    "rebase-resume-read-fails": _rebase(read_back=["doing", "raise"]),
    "rebase-resume-item-done": _rebase(read_back=["doing", "done"]),
}


def record_all() -> dict:
    import tempfile

    import pytest
    got = {}
    for name, case in CASES.items():
        with tempfile.TemporaryDirectory() as td, pytest.MonkeyPatch.context() as mp:
            mp.setenv("GIDEON_STATE_DIR", str(Path(td) / "state"))
            got[name] = run_case(case, Path(td), mp)
    return got


if __name__ == "__main__":
    if sys.argv[1:] != ["--record"]:
        sys.exit("usage: tests/dispatchreplay.py --record")
    FIXTURE.write_text(json.dumps(record_all(), ensure_ascii=False, indent=0, sort_keys=True) + "\n", encoding="utf-8")
    print(f"recorded {len(CASES)} cases -> {FIXTURE}")
