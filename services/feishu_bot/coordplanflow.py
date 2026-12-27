# -*- coding: utf-8 -*-
"""Coordinator proposal graph `coord-plan` (diagram in docs/design/coordinator.md): one thread per proposal version, paused at an interrupt awaiting
[dispatch / revise / cancel]; dispatch -> create tickets one by one -> read back -> enqueue one by one -> receipt; if a step failed, back to the interrupt for another confirm.

- Thread `coord-plan:<topic hash>-<version>-<proposal hash>`; the version is in `coord.json` (bumped on a new proposal; the proposal hash avoids hitting
  another proposal's old thread in the DB if `coord.json` is lost and versions restart); state holds only version, proposal hash and position, the proposal text and
  his words stay in `coord.json` (no long text in checkpoints).
- Side-effect nodes (create / enqueue) use request id = topic + proposal hash + step + attempt: re-entry only replays executor receipts, never reruns from a checkpoint.
  `tries` / `retry_due` are kept across versions in `coord.json` (switching back to an old proposal must know its attempts), read into state each round and written back with the receipt.
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypedDict

from feishu_bot import coordbot as CB
from gideon.adapters import flowgraph as FG
from gideon.agents.high import scrub_for_cloud
from gideon.coord import analyze as AN
from gideon.coord import filing
from gideon.coord import ops
from gideon.dev.mainsession import _URL_PASS_RE

log = logging.getLogger(__name__)


def scrub(text: str) -> str:
    """Redact before the receipt enters a checkpoint / is sent (including passwords in connection strings)."""
    return _URL_PASS_RE.sub(lambda m: m.group(1) + "***" + m.group(2), scrub_for_cloud(text))

FLOW = "coord-plan"
#: checkpointer factory: None = NAS PG (production); tests inject an in-memory one
CHECKPOINTS: Callable | None = None
BUSY = "这版方案正在处理中,稍等一下看结果;过会儿再回一次「派吧」也行,已经建过的不会重复建。"


class State(TypedDict, total=False):
    root: str
    version: int
    pid: str                  # hash of proposal content (a different proposal in the same topic is new)
    status: str               # pending / confirmed / cancelled / superseded
    choice: str               # received by this interrupt: dispatch / cancel / revise
    mid: str                  # message id of this confirmation
    tries: dict               # "proposal hash#step" -> how many times the request id was changed
    due: dict                 # "proposal hash#step" -> message id when it failed before the side effect (only another confirm changes the id)
    total: int
    i: int                    # which proposal item ticket creation is at
    j: int                    # which ticket enqueueing is at
    cur: dict                 # this item's creation result, passed to the read-back node
    created: list             # tickets created and to enqueue
    lines: list               # receipt, line by line
    clean: bool
    reply: str


@dataclass
class Deps:
    """What nodes need but is not checkpointed. When only waiting / closing threads no executor is needed; shared + root suffice."""
    shared: Path
    root: str
    ex: Any = None
    kind: str = ""
    sender: str = ""
    bl_factory: Callable | None = None
    plan: AN.Plan | None = None
    question: str = ""
    _bl: Any = None

    def bl(self):
        if self._bl is None:
            self._bl = self.bl_factory()
        return self._bl


class Nodes:
    def __init__(self, deps: Deps):
        self.d = deps

    # ------------------------------------------------------------ await confirmation

    def record(self, s: State) -> dict:
        return {"status": "pending"}

    def wait(self, s: State) -> dict:
        v = FG.interrupt({"root": s["root"], "version": s["version"], "pid": s["pid"]})
        return {"choice": v["choice"], "mid": v.get("mid", "")}

    def close(self, s: State) -> dict:
        return {"status": "cancelled" if s["choice"] == "cancel" else "superseded"}

    def begin(self, s: State) -> dict:
        """Start of a confirm round: read the cross-version retry ledger into state and clear last round's progress.
        Counts start at 0, never from the old topic-wide `attempt` (not per proposal: it would make a proposal skip ids it never used and
        rerun unknown writes on those ids)."""
        if _stored(self.d.shared, s["root"]) != (s["pid"], s["version"]):      # revised / cancelled after the check
            return {"status": "superseded", "reply": CHANGED, "total": 0}
        st = CB._read(self.d.shared).get(s["root"]) or {}
        return {"tries": {k: int(v) for k, v in (st.get("tries") or {}).items()},
                "due": {k: str(v) for k, v in (st.get("retry_due") or {}).items()},
                "total": len(self.d.plan.proposals), "i": 0, "j": 0, "cur": {}, "created": [], "lines": [], "clean": True}

    def advance(self, s: State) -> dict:
        """A new id only for "another confirm message": the same message redelivered (crash before the reply cache) keeps the id and only replays."""
        tries, due = dict(s["tries"]), dict(s["due"])
        for k in [k for k, at in due.items() if at != s["mid"]]:
            tries[k] = tries.get(k, 0) + 1
            del due[k]
        return {"tries": tries, "due": due}

    # ------------------------------------------------------------ create and read back

    def _run(self, s: State, cap: str, params: dict, key: str) -> tuple[Any, dict, dict]:
        """One step via the executor -> (result, receipt content, new due). Request ids counted per "proposal identity + step": after switching proposals and back,
        the old proposal's steps are unaffected by the new one's failures. Only clear failures before the side effect (RETRYABLE) are recorded in due."""
        count = f"{s['pid']}#{key}"
        rid = CB._rid(f"{s['root']}|{s['pid']}|{s['tries'].get(count, 0)}", key)
        out, res = CB._run(self.d.ex, cap, params, self.d.kind, self.d.sender, rid)
        due = dict(s["due"])
        if out.status in CB.RETRYABLE:
            due[count] = s["mid"]
        return out, res, due

    def _tag(self, s: State, n: int) -> str:
        return f"协调方案 {s['root']}#{s['pid']}#{n}"

    def create(self, s: State) -> dict:
        """Create one proposal item's ticket (not recreated if recognised by its mark)."""
        n = s["i"] + 1
        p, plan = self.d.plan.proposals[s["i"]], self.d.plan
        tag = self._tag(s, n)
        notes = (f"{tag}(Gideon 系统机器人协调员,bl-93e82ac1)。Alex 原话:{self.d.question[:200]}。"
                 f"根因:{plan.conclusion[:300]}。证据:{plan.evidence[:400]}")
        why = ops.risky_text(" ".join([p.title, *p.acceptance, notes]))      # original words / evidence in the notes count too (queue.add checks notes; both sides use one criterion)
        it = filing.already(self.d.bl().items(), tag)
        if it is not None:
            return {"cur": {"iid": it.id, "found": True, "why": why}}
        out, res, due = self._run(s, "backlog.add", {"title": p.title, "kind": p.kind, "priority": p.priority,
                                  "acceptance": "; ".join(p.acceptance), "notes": notes, "auto": False}, f"add{n}")
        if out.status != "succeeded" or not res.get("id"):
            return {"cur": {"failed": out.status}, "due": due}
        dup = "(这件事已有这张单,内容补进它的备注了,没另建)" if res.get("created") is False else ""
        return {"cur": {"iid": res["id"], "dup": dup, "why": why}, "due": due}

    def readback(self, s: State) -> dict:
        """Turn the creation result into receipt lines: new ones were read back by the executor verify; existing ones recognised by mark are read from the store here."""
        n, cur = s["i"] + 1, s["cur"]
        p, iid = self.d.plan.proposals[s["i"]], cur.get("iid")
        if "failed" in cur:
            line = f"{n}. 「{p.title}」建单没成功({cur['failed']}),没入队;其余照常。"
            return {"i": n, "lines": [*s["lines"], scrub(line)], "clean": False}
        if cur.get("found"):
            got = self.d.bl().read_back(iid)      # replay: notes added last time may still be only in the local outbox; not in the store = don't treat as created
            if got is None or not filing.tagged(got, self._tag(s, n)):
                line = f"{n}. {iid}「{p.title}」还没写进排期库,没入队;过会儿再点一次。"
                return {"i": n, "lines": [*s["lines"], scrub(line)], "clean": False}
        CB.reg_progress(self.d.shared, s["root"], iid, p.title)
        made = {"iid": iid, "queue": p.queue, "why": cur.get("why", "")}
        line = f"{n}. {iid}「{p.title}」{cur.get('dup', '')}"
        return {"i": n, "created": [*s["created"], made], "lines": [*s["lines"], scrub(line)]}

    # ------------------------------------------------------------ enqueue and receipt

    def enqueue(self, s: State) -> dict:
        c = s["created"][s["j"]]
        iid, queue, why = c["iid"], c["queue"], c["why"]
        j = s["j"] + 1

        def done(line: str, **kw) -> dict:
            return {"j": j, "lines": [*s["lines"], scrub(line)], **kw}
        if why:
            return done(f"  {iid}:涉及「{why}」,要你先授权,已建单但没入队、没设自动派。")
        cap = "queue.add" if queue == "end" else "queue.insert_after"
        args = {"ids": iid} if queue == "end" else {"ids": iid, "after": ops.FRONT if queue == "front" else queue[6:]}
        if args.get("after") == iid:            # the ticket recognised by dedup is the plan's anchor itself: the queue rejects "insert after itself"
            if iid in ops.order_ids():
                return done(f"  {iid}:就是方案里说要排在它后面的那张,已在队列里,位置不动。")
            cap, args = "queue.add", {"ids": iid}
        out, res, due = self._run(s, cap, args, f"q{iid}")
        return done(f"  {iid}:" + CB._enqueue_reply(res, out), due=due,
                    **({"clean": False} if out.status != "succeeded" else {}))

    def receipt(self, s: State) -> dict:
        CB.save_retry(self.d.shared, s["root"], s["tries"], s["due"])
        body = "\n".join(s["lines"])
        if not s["created"]:
            return {"status": "pending", "reply": "一条都没建成,方案还留着,卡上的「确认」可以再点一次。\n" + body}
        if s["clean"]:
            CB.finish_plan(self.d.shared, s["root"], s["version"])
            status, tail = "confirmed", "每条做完或卡住我会在这个话题里回。"
        else:
            status, tail = "pending", "有一步没成,方案还留着:卡上的「确认」再点一次就补齐(已建的单不会重复)。"
        return {"status": status, "reply": f"已按方案建单并处理队列(都读回过):\n{body}\n{tail}"}


# ---------------------------------------------------------------- routing

def after_wait(s: State) -> str:
    return s["choice"]


def retry_or_fresh(s: State) -> str:
    """retry_due holds entries left by another message = this confirm should retry with a new id."""
    if s.get("status") == "superseded":
        return "stale"
    if not s["total"]:
        return "nothing"
    return "retry" if any(at != s["mid"] for at in s["due"].values()) else "fresh"


def after_readback(s: State) -> str:
    if s["i"] < s["total"]:
        return "next"
    return "enqueue" if s["created"] else "none"


def after_enqueue(s: State) -> str:
    return "next" if s["j"] < len(s["created"]) else "done"


def after_receipt(s: State) -> str:
    return "confirmed" if s["status"] == "confirmed" else "retry"


def build(deps: Deps, cp: Any) -> Any:
    n = Nodes(deps)
    return FG.build(
        State,
        {"record": n.record, "wait": n.wait, "close": n.close, "begin": n.begin, "advance": n.advance,
         "create": n.create, "readback": n.readback, "enqueue": n.enqueue, "receipt": n.receipt},
        entry="record",
        edges=[("record", "wait"), ("close", FG.END), ("advance", "create"), ("create", "readback")],
        branches={"wait": (after_wait, {"dispatch": "begin", "cancel": "close", "revise": "close"}),
                  "begin": (retry_or_fresh, {"retry": "advance", "fresh": "create", "nothing": "receipt", "stale": FG.END}),
                  "readback": (after_readback, {"next": "create", "enqueue": "enqueue", "none": "receipt"}),
                  "enqueue": (after_enqueue, {"next": "enqueue", "done": "receipt"}),
                  "receipt": (after_receipt, {"confirmed": FG.END, "retry": "wait"})},
        checkpointer=cp, name=FLOW)


# ---------------------------------------------------------------- running

def checkpoints():
    return (CHECKPOINTS or FG.pg_checkpointer)(FLOW)


CHANGED = "方案刚改过或已经收掉了,这次没执行;看最新的那版再确认。"


def _stored(shared: Path, root: str) -> tuple[str, int]:
    """The proposal currently open in the topic -> (proposal hash, version), read at once; none = ("", version)."""
    st = CB._read(shared).get(root) or {}
    plan = st.get("plan")
    return plan_id(CB._plan_load(plan)) if plan else "", int(st.get("version") or 0)


def biz_id(root: str, version: int, pid: str) -> str:
    return f"{hashlib.sha256(root.encode()).hexdigest()[:16]}-{version}-{pid}"


def plan_id(plan: AN.Plan) -> str:
    return hashlib.sha256(json.dumps(CB._plan_dump(plan), sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:8]


def _initial(root: str, version: int, pid: str) -> dict:
    return {"root": root, "version": version, "pid": pid}


def open_plan(shared: Path, root: str, version: int, plan: AN.Plan) -> None:
    """A proposal was issued: open a thread paused awaiting confirm. If it cannot open (checkpoint DB unreachable) just log — confirm opens it then."""
    try:
        with checkpoints() as cp:
            app = build(Deps(shared, root, plan=plan), cp)
            pid = plan_id(plan)
            FG.run_thread(app, FLOW, biz_id(root, version, pid), _initial(root, version, pid))
    except Exception as e:  # broad catch on purpose — the proposal is still given, opened at confirm
        log.warning("coordination proposal thread not opened: %s: %s", type(e).__name__, str(e)[:200])


def retire(shared: Path, root: str, version: int, old: dict, choice: str) -> None:
    """This version is no longer awaited (changed = revise / dropped = cancel): a thread awaiting confirm runs to the end; one stopped mid-creation is deleted
    (the version changed, it can never be resumed and cleanup would not collect it). Failure is only logged."""
    try:
        with checkpoints() as cp:
            app = build(Deps(shared, root), cp)
            biz = biz_id(root, version, plan_id(CB._plan_load(old)))
            cfg = FG.thread_config(FLOW, biz)
            if app.get_state(cfg).interrupts:
                FG.run_thread(app, FLOW, biz, resume={"choice": choice, "mid": ""})
            else:
                _drop_half_run(app, cp, cfg)
    except Exception as e:  # broad catch on purpose — wrap-up only
        log.warning("old coordination proposal thread not closed: %s: %s", type(e).__name__, str(e)[:200])


def _drop_half_run(app: Any, cp: Any, cfg: dict) -> None:
    """Delete a thread stopped mid-creation. Read inside the lock: another process running it -> FlowError; just finished -> don't delete (keep receipt and registration)."""
    tid = cfg["configurable"]["thread_id"]
    with cp.thread_lock(tid):
        snap = app.get_state(cfg)
        if snap.next and not snap.interrupts:
            cp.delete_thread(tid)
            cp.forget(tid, any_status=True)


def _waiting(app: Any, deps: Deps, mid: str, pid: str, version: int) -> tuple[str, str]:
    """Bring the current version's thread to "awaiting confirm" -> (thread business id, ""); if last run stopped halfway and this one finished it, that is this message's result -> ("", receipt)."""
    for _ in range(2):
        biz = biz_id(deps.root, version, pid)
        run = FG.run_thread(app, FLOW, biz, _initial(deps.root, version, pid))   # start a new thread / continue a half-run one
        v = run.values
        finished = run.ran and run.status == "done"          # stopped halfway last time, finished now: the receipt is this message's result
        if v.get("reply") and (finished or v.get("mid") == mid and (run.ran or run.status != "interrupted")):
            return "", v["reply"]
        if run.status == "interrupted":
            return biz, ""
        version = CB._bump(deps.shared, deps.root, version)      # finished but the proposal is still open: open a new version (request ids unchanged, only replay)
        if not version:
            return "", CHANGED
    raise FG.FlowError("协调方案线程已经走完,这次没法确认")


def dispatch(deps: Deps, mid: str) -> str:
    """Alex confirms -> resume the current version's thread to create and enqueue -> receipt. Node exceptions propagate (the next confirm continues from the checkpoint)."""
    pid = plan_id(deps.plan)
    stored, version = _stored(deps.shared, deps.root)      # version read together with this check: if revised afterwards, this confirm cannot open the new one
    if stored != pid:
        return CHANGED
    try:
        with checkpoints() as cp:
            app = build(deps, cp)
            biz, done = _waiting(app, deps, mid, pid, version)
            if not biz:
                return done
            run = FG.run_thread(app, FLOW, biz, resume={"choice": "dispatch", "mid": mid})
            return run.values["reply"] if run.ran and run.values.get("reply") else BUSY
    except FG.FlowError as e:
        log.error("coordination proposal confirm did not run: %s", str(e)[:200])
        if "is running elsewhere" in str(e):
            return BUSY
        return f"流程状态库这次读写不了({str(e)[:80]}),结果我没法确认;方案还留着,过会儿再回一次「派吧」,已经建过的不会重复建。"
