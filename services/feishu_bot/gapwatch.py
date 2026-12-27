# -*- coding: utf-8 -*-
"""Capability-gap self-learning, scheduled step (server cron, every 10 minutes, off-peak). A LangGraph graph (only via
adapters/flowgraph; diagram and node notes in docs/design/capability-gap-flow.md): each round every gap runs `GapFlow`
from its current state in gaps.json (no checkpointer; gaps.json is the source of truth, its markers are the resume
points). The "wait for the owner's decision" part after the plan is sent is another graph with PG checkpoints
(`gapdecide`, the generic decision node).

1. **Propose** (status=new, at most MAX_PROPOSALS_PER_DAY per day): quota → catalog (the gap asks for credentials already
   stored → covered) → plan (model via the `agents.runner` default chain Qwen → Codex → agy → Claude, code-validated by
   `parse_plan`; "already covered" and the backlog item really done → have, the system bot tells the owner where) → no
   valid plan this time: within PLAN_WAIT seconds retry (next round), after that template (short, says a full plan will
   follow) → propose: start the decision thread, the system bot DMs the owner a plan card with buttons, the source thread
   (Elsa) gets "plan DM'd".
2. **Track progress** (status=scheduled): track reads back the backlog item: done and the new capability in the plan
   registered enabled on this host → notify "done" + evidence summary → asker (tell them in their thread they can ask
   now) → settle; blocked / dropped / done but not live for long → notify why. Markers in gaps.json, nothing sent twice.

In a dev session (dispatch session env var present) the default is dry-run: no real sends, no persistence (--real to send).
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, TypedDict

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "services"))

from feishu_bot import gaps as G  # noqa: E402
from feishu_bot import gapdecide as GD
from gideon.agents.runner import AgentTask, run_agent  # noqa: E402
from gideon.core.executor import DISPATCH_SESSION_ENV  # noqa: E402
from gideon.gateway import capcatalog as CAT  # noqa: E402

MAX_PROPOSALS_PER_DAY = 3
PLAN_WAIT = 30 * 60                # no valid plan from the model: how long to keep retrying after the first failure before sending the template
DONE_SHOWN = 120                   # number of recent done backlog items fed to the model
BLOCKED_WAIT = 6 * 3600            # done but capability still not registered enabled here: after this long, report honestly that it's not live yet
CAP_RE = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")


def done_items(bl, n: int = DONE_SHOWN) -> dict:
    """Recent done backlog items {id: item}; backlog unreadable → empty (doesn't block proposals)."""
    try:
        its = [i for i in bl.items() if i.status == "done"] if bl is not None else []
    except Exception:  # noqa: BLE001
        return {}
    return {i.id: i for i in its[-n:]}


def plan_prompt(g: dict, reg, done: dict | None = None) -> str:
    caps = "\n".join(f"- {c.id} [{c.expert}/{c.kind}/{c.status}] {c.title}" for c in reg.capabilities)
    exps = "\n".join(f"- {e.id}: {e.title}" for e in reg.experts)
    dn = "\n".join(f"- {i.id} {i.title[:90]}" for i in (done or {}).values())
    # LLM prompt (Chinese by design: its plan text is shown to the family owner).
    return (f"你在为家庭管家 Gideon 评估一个「能力缺口」:有人问了它答不了的问题。\n"
            f"提问人:{g['asker_name']}\n原话:{g['original']}\n管家说缺:{g['missing']}\n\n"
            f"【现有能力】\n{caps}\n\n【已完成排期】\n{dn or '(无)'}\n\n【专家】\n{exps}\n\n"
            "产出一个 JSON 对象(只输出它):\n"
            '{"already_done":"<上面已完成排期里已经补上这个缺口的排期 id,没有则空>",'
            '"capability_id":"<专家前缀>.<动作>,小写下划线,如 contact.read_avatar;现有能力就能解决则留空>",'
            '"kind":"read 或 write","owner_expert":"<上面专家 id 之一>","title":"一句话排期标题",'
            '"auth_steps":["要 Alex 做的授权步骤,没有则空数组"],'
            '"risks":["涉及隐私 / 外网 / 花钱 / 写操作的风险,没有则空数组"],"summary":"方案一两句话"}\n'
            "不要编造现有能力里没有的东西;不确定就如实写进 risks。")


def parse_plan(data: dict, reg, done: dict | None = None) -> dict | None:
    """Validate model output; invalid → None (never send a half-baked plan to the owner). Unregistered owning expert → not trusted, use gideon-dev."""
    if not isinstance(data, dict):
        return None
    ad = str(data.get("already_done") or "").strip()
    if ad and ad in (done or {}):                       # only trust backlog ids code verified as done
        return {"already_done": ad, "source": "model"}
    title = str(data.get("title") or "").strip()
    cap = str(data.get("capability_id") or "").strip()
    if not title or (cap and not CAP_RE.match(cap)):
        return None
    if cap and reg.capability(cap) is not None:
        return None                                     # an existing capability isn't a "new capability"
    kind = data.get("kind") if data.get("kind") in ("read", "write") else "read"
    owner = str(data.get("owner_expert") or "")
    if not any(e.id == owner for e in reg.experts):
        owner = "gideon-dev"
    def lst(k):
        v = data.get(k)
        return [str(x)[:200] for x in v][:8] if isinstance(v, list) else []
    return {"capability_id": cap, "kind": kind, "owner_expert": owner, "title": title[:120],
            "auth_steps": lst("auth_steps"), "risks": lst("risks"), "summary": str(data.get("summary") or "")[:300],
            "source": "model"}


def template_plan(g: dict) -> dict:
    # Fallback plan shown to the owner (Chinese by design).
    return {"capability_id": "", "kind": "read", "owner_expert": "gideon-dev", "title": f"补能力:{g['missing']}"[:120],
            "auth_steps": ["待 gideon-dev 调研后列出"], "risks": ["未经模型评估,隐私 / 外网 / 花钱请你自行判断"],
            "summary": "模型这会儿都忙,这是按缺口原文生成的简版方案,稍后补完整方案。", "source": "template"}


def make_plan(g: dict, reg, run: Callable = run_agent, done: dict | None = None) -> dict | None:
    """→ plan, or None (no valid plan this time; retry later). Chain = runner default Qwen → Codex → Claude."""
    res = run(AgentTask(name="capability-gap-plan", prompt=plan_prompt(g, reg, done), expect="json",
                        required_keys=(), tools="none", priority="background"))
    return parse_plan(res.data, reg, done) if res.ok else None


def compose(g: dict, plan: dict) -> str:
    # Proposal DM to the owner (Chinese by design).
    cap = plan["capability_id"]
    what = (f"新增能力 {cap}({'写' if plan['kind'] == 'write' else '只读'})" if cap else "现有能力组合 / 补充配置")
    steps = "\n".join(f"  {i}. {s}" for i, s in enumerate(plan["auth_steps"], 1)) or "  无"
    risks = "\n".join(f"  - {s}" for s in plan["risks"]) or "  无(未发现)"
    tail = "(模型这会儿都忙,这是简版方案,未经模型评估;稍后补完整方案)\n" if plan["source"] == "template" else ""
    return (f"【能力缺口方案 {g['id']}】\n提问人:{g['asker_name']}(同类累计 {g.get('count', 1)} 次)\n"
            f"原话:{g['original']}\n缺什么:{g['missing']}\n\n方案:{plan['title']}\n  {what},归属专家 {plan['owner_expert']}\n"
            f"  {plan['summary']}\n要你做的授权步骤:\n{steps}\n风险:\n{risks}\n{tail}\n"
            f"点「{GD.word('do')}」我就建排期并自动派;点「{GD.word('skip')}」就不做;要带修改意见就在同意的话后面接着写。只认你。")


def alex_target(reg) -> tuple[str, str]:
    """Owner's recipient id under the "Gideon system" bot → (id, id_type). Prefer union_id (config/notify.toml [bot.system]), then open_id, then the registered open_id."""
    try:
        from gideon import notifycat
        b = notifycat.load().bots["system"]
        if b.alex_union_id:
            return b.alex_union_id, "union_id"
        if b.alex_open_id:
            return b.alex_open_id, "open_id"
    except Exception:  # noqa: BLE001 —— fall back to the registered open_id only if config is unreadable
        pass
    ids = [p.id for p in reg.principals if p.kind == "feishu" and p.actor == G.APPROVER]
    if not ids:
        raise SystemExit("owner has no registered Feishu open_id")
    return ids[0], "open_id"


class State(TypedDict, total=False):
    gid: str
    gap: dict           # gap as read from gaps.json on entry (source of truth)
    verdict: str        # previous step's outcome (routing only reads this)
    hits: list          # data source ids matched in the catalog
    hit_msg: str
    plan: dict          # plan (model / template)
    have: str           # backlog id recognized as "already covered"
    item: dict          # backlog item read back {id, status, evidence, title}
    msg: str            # text to reply in the proposal thread
    final: bool         # the gap is terminal after this reply (done / dropped)
    mark: dict          # markers to record after replying (deploy_warned / blocked_note)
    out: list           # result lines for this gap this round (returned by propose / progress, cron log)


class GapFlow:
    """One gap's graph for this round: nodes / routes are methods (dependencies injected once), same structure for every gap.
    Messages to the owner / asker are user-facing (Chinese by design).
    fs = Elsa (asker's thread), sys_fs = "Gideon system" bot (plan card / already-covered DM / progress in the proposal
    thread); bl = backlog store; run = single model call (default: runner)."""

    def __init__(self, st: Path, reg, fs, *, sys_fs=None, bl=None, run: Callable = run_agent, now: float | None = None,
                 real: bool = True, tell_asker: bool = True):
        self.st, self.reg, self.fs, self.bl, self.run = st, reg, fs, bl, run
        self.sys_fs = sys_fs if sys_fs is not None else fs
        self.now = now if now is not None else time.time()
        self.real, self.tell_asker = real, tell_asker
        self._done: dict | None = None

    def done(self) -> dict:
        if self._done is None:
            self._done = done_items(self.bl)
        return self._done

    @staticmethod
    def _out(s: State, *lines: str) -> list:
        return [*(s.get("out") or []), *lines]

    # ---------------- nodes
    def load(self, s: State) -> State:
        """Re-read gaps.json on entry: status is the route (new: propose / scheduled: track / others untouched this round)."""
        g = G.load(self.st)["gaps"].get(s["gid"]) or {}
        return {"gap": g, "verdict": g.get("status", "missing")}

    def quota(self, s: State) -> State:
        used = G.load(self.st)["daily"].get(G._day(self.now), {}).get("proposals", 0)
        if used >= MAX_PROPOSALS_PER_DAY:
            return {"verdict": "full", "out": self._out(s, "daily-cap")}
        return {"verdict": "ok"}

    def catalog(self, s: State) -> State:
        """Catalog match: the gap asks for already-stored credentials → no plan, don't bother the owner."""
        g = s["gap"]
        hits = CAT.asks_stored_credential(g["original"], g["missing"])
        if hits:
            return {"verdict": "covered", "hits": [h.id for h in hits], "hit_msg": CAT.hit_message(hits)}
        return {"verdict": "ok"}

    def plan(self, s: State) -> State:
        """Model writes the plan (read-only, one runner call); code validates + judges "already covered / plan asks for
        stored credentials / no valid plan"."""
        g = s["gap"]
        if g.get("sent_plan"):                         # card send failed last round: resend that plan (a new one would mismatch the version when deduped back to the old card)
            return {"verdict": "ok", "plan": g["sent_plan"]}
        plan = make_plan(g, self.reg, self.run, self.done())
        if plan is not None and plan.get("already_done"):
            return {"verdict": "have", "have": plan["already_done"]}
        if plan is not None:
            hits = CAT.asks_stored_credential(plan["title"], plan["summary"], *plan["auth_steps"])
            if hits:                                   # plan asks the owner for credentials we already have = don't send
                return {"verdict": "covered", "hits": [h.id for h in hits], "hit_msg": CAT.hit_message(hits)}
            return {"verdict": "ok", "plan": plan}
        first_fail = g.get("plan_first_fail") or self.now
        return {"verdict": "template" if self.now - first_fail >= PLAN_WAIT else "retry"}

    def retry(self, s: State) -> State:
        """No valid plan this time: record the first failure, stay new and retry next round (no template within PLAN_WAIT)."""
        g, gid = s["gap"], s["gid"]
        if self.real:
            with G.txn(self.st) as d:
                d["gaps"][gid].update(plan_first_fail=g.get("plan_first_fail") or self.now, plan_tries=g.get("plan_tries", 0) + 1)
        return {"out": self._out(s, f"{gid}:plan-retry")}

    def template(self, s: State) -> State:
        return {"plan": template_plan(s["gap"])}

    def covered(self, s: State) -> State:
        """Gap already has a data source / credentials (catalog hit): mark covered, no proposal (dry-run doesn't persist)."""
        gid = s["gid"]
        if not self.real:
            print(f"[dry-run] {gid} covered by catalog: {s.get('hit_msg', '')}")
        else:
            with G.txn(self.st) as d:
                d["gaps"][gid].update(status="covered", covered_by=list(s.get("hits") or []))
        return {"out": self._out(s, f"{gid}:covered")}

    def have(self, s: State) -> State:
        """A done backlog item already covers the gap: the system bot tells the owner where, the source thread gets "ask
        again", mark covered."""
        g, gid, it = s["gap"], s["gid"], self.done()[s["have"]]
        msg = (f"【能力缺口 {gid} 已有,不用做】\n提问人:{g['asker_name']}\n原话:{g['original']}\n"
               f"已由排期 {it.id}({short(it.title, 80)})补上。\n证据摘要:{short(it.evidence)}\n让提问人再问一次即可。")
        if not self.real:
            print(f"[dry-run] already covered, DM to owner:\n{msg}")
            return {"out": self._out(s, f"{gid}:dry-run")}
        rid, idt = alex_target(self.reg)
        r = self.sys_fs.send_text(rid, msg, key=f"gap-{gid}-have", id_type=idt)
        with G.txn(self.st) as d:
            d["gaps"][gid].update(status="covered" if r.get("message_id") else "unknown", covered_by=[it.id])
        notify_source(self.fs, g, f"你问的「{short(g['original'], 40)}」其实已经能做了(排期 {it.id}),可以再问一次。", "have")
        return {"out": self._out(s, f"{gid}:covered")}

    def propose(self, s: State) -> State:
        """DM: start this gap's decision thread (gapdecide), the system bot sends the plan card with buttons and waits for the owner. Dry-run only prints."""
        g, gid, plan = s["gap"], s["gid"], s["plan"]
        text = compose(g, plan)
        if not self.real:
            print(f"[dry-run] proposal DM to owner:\n{text}")
            return {"out": self._out(s, f"{gid}:dry-run")}
        hooks = GD.GapHooks(st=self.st, sys_fs=self.sys_fs, target=alex_target(self.reg), fs=self.fs, now=self.now)
        try:
            v = GD.start(hooks, gid, plan, text)
        except Exception as e:  # deliberately broad -- checkpoint DB unreachable etc.: before the send gaps.json is still new (retry next round), after it the send hook has recorded proposed / unknown
            return {"out": self._out(s, f"{gid}:propose-error:{type(e).__name__}")}
        if v.get("state") == "rejected":                 # not sent: drop the thread, gaps.json still new, retry next round (no forever-"rejected" thread)
            try:
                GD.drop(gid)
            except Exception as e:  # deliberately broad -- cannot drop: next start gets the old rejected one, still reports send-error; a human checks graph status
                print(f"{gid}:drop-thread-failed:{type(e).__name__}", file=sys.stderr)
            return {"out": self._out(s, f"{gid}:send-error")}
        ok = v.get("sent") == "ok" and v.get("message_id")
        return {"out": self._out(s, f"{gid}:proposed" if ok else f"{gid}:send-unknown")}

    def track(self, s: State) -> State:
        """Track: read the backlog item back and decide whether / what to reply in the proposal thread (store unreadable = check next round, report neither success nor failure)."""
        g, gid = s["gap"], s["gid"]
        try:
            it = self.bl.get(g["backlog_id"])
        except Exception as e:  # deliberately broad -- store temporarily down
            return {"verdict": "unreadable", "out": self._out(s, f"{gid}:backlog-unreadable:{type(e).__name__}")}
        item = {"id": it.id, "status": it.status, "evidence": getattr(it, "evidence", "")}
        if it.status == "done":
            cap = (g.get("plan") or {}).get("capability_id") or ""
            c = self.reg.capability(cap) if cap else None
            if (not cap) or (c is not None and c.status == "enabled"):
                return {"item": item, "verdict": "done", "final": True, "mark": {},
                        "msg": (f"做好了:{it.id} 已完成,{'能力 ' + cap + ' 已在本机登记并启用' if cap else ''}。\n"
                                f"证据摘要:{short(it.evidence)}")}
            if self.now - g.get("scheduled_at", self.now) > BLOCKED_WAIT and not g.get("deploy_warned"):
                return {"item": item, "verdict": "undeployed", "final": False, "mark": {"deploy_warned": True},
                        "msg": (f"排期 {it.id} 已 done,但能力 {cap} 在 server 上还没登记为 enabled(可能还没部署)。"
                                "请 Alex 看一下 `gideon-dev deploy check` / pm2 feishu-bot 是否已换新码。")}
        elif it.status == "blocked":
            last = short((it.log[-1].get("text") if it.log else "") or it.notes)
            if g.get("blocked_note") != last:
                return {"item": item, "verdict": "blocked", "final": False, "mark": {"blocked_note": last},
                        "msg": f"排期 {it.id} 卡住了:{last}\n需要 Alex 处理后解除 blocked(或回复我怎么办)。"}
        elif it.status == "dropped":
            return {"item": item, "verdict": "dropped", "final": True, "mark": {},
                    "msg": f"排期 {it.id} 被撤销了,这个缺口不会做。"}
        return {"item": item, "verdict": "waiting", "out": self._out(s, f"{gid}:waiting:{it.status}")}

    def notify(self, s: State) -> State:
        """Reply progress in the proposal thread (system-bot plans are answered by it; older ones sent by Elsa still use Elsa). Same text = same send key, a redelivery does not resend."""
        g, gid, msg = s["gap"], s["gid"], s["msg"]
        if not self.real:
            print(f"[dry-run] reply in thread {g.get('proposal_mid', '')}:\n{msg}")
            return {"verdict": "dry", "out": self._out(s, f"{gid}:dry-run")}
        if not g.get("proposal_mid"):                    # no proposal thread to reply to (old data with unknown send result): never call the API with an empty message id
            return {"verdict": "settle"}
        key = f"gap-{gid}-" + hashlib.sha256(msg.encode()).hexdigest()[:8]
        (self.sys_fs if g.get("proposal_by") == "system" else self.fs).reply_text(g["proposal_mid"], msg, key=key)
        tell = (s.get("final") and s["item"]["status"] == "done" and self.tell_asker and g.get("message_id")
                and g.get("asker") != G.APPROVER)
        return {"verdict": "asker" if tell else "settle"}

    def asker(self, s: State) -> State:
        """Tell the asker in their original thread they can ask now (optional; failure doesn't affect the notice already sent)."""
        g, gid = s["gap"], s["gid"]
        try:
            self.fs.reply_text(g["message_id"], f"你之前问的「{short(g['original'], 40)}」我现在学会了,可以再问一次。",
                               key=f"gap-{gid}-asker")
        except Exception as e:  # deliberately broad -- optional step
            return {"out": self._out(s, f"{gid}:asker-notify-failed:{type(e).__name__}")}
        return {}

    def settle(self, s: State) -> State:
        """Record markers / terminal state (only after sending: if it failed, next round resends, deduped by send key)."""
        gid, st = s["gid"], s["item"]["status"]
        with G.txn(self.st) as d:
            gg = d["gaps"][gid]
            gg.update(s.get("mark") or {})
            if s.get("final"):
                gg["status"] = "done" if st == "done" else "dropped"
                gg["finished_at"] = self.now
        return {"out": self._out(s, f"{gid}:notified:{st}")}

    # ---------------- routes (one test per edge)
    @staticmethod
    def after_load(s: State) -> str:
        v = s.get("verdict")
        return v if v in ("new", "scheduled") else "other"

    @staticmethod
    def after_quota(s: State) -> str:
        return "full" if s.get("verdict") == "full" else "ok"

    @staticmethod
    def after_catalog(s: State) -> str:
        return "covered" if s.get("verdict") == "covered" else "ok"

    @staticmethod
    def after_plan(s: State) -> str:
        return s["verdict"] if s.get("verdict") in ("have", "covered", "template", "retry") else "ok"

    @staticmethod
    def after_track(s: State) -> str:
        v = s.get("verdict")
        return "tell" if v in ("done", "undeployed", "blocked", "dropped") else ("unreadable" if v == "unreadable" else "waiting")

    @staticmethod
    def after_notify(s: State) -> str:
        return s["verdict"] if s.get("verdict") in ("dry", "asker") else "settle"

    def build(self) -> Any:
        from gideon.adapters import flowgraph as FG
        nodes = {"load": self.load, "quota": self.quota, "catalog": self.catalog, "plan": self.plan, "retry": self.retry,
                 "template": self.template, "covered": self.covered, "have": self.have, "propose": self.propose,
                 "track": self.track, "notify": self.notify, "asker": self.asker, "settle": self.settle}
        return FG.build(State, nodes, entry="load", name="capability-gap-tick",
                        edges=[("retry", FG.END), ("template", "propose"), ("covered", FG.END), ("have", FG.END),
                               ("propose", FG.END), ("asker", "settle"), ("settle", FG.END)],
                        branches={
                            "load": (self.after_load, {"new": "quota", "scheduled": "track", "other": FG.END}),
                            "quota": (self.after_quota, {"ok": "catalog", "full": FG.END}),
                            "catalog": (self.after_catalog, {"ok": "plan", "covered": "covered"}),
                            "plan": (self.after_plan, {"ok": "propose", "have": "have", "covered": "covered",
                                                       "template": "template", "retry": "retry"}),
                            "track": (self.after_track, {"tell": "notify", "waiting": FG.END, "unreadable": FG.END}),
                            "notify": (self.after_notify, {"asker": "asker", "settle": "settle", "dry": FG.END}),
                        })

    def tick(self, gid: str) -> list[str]:
        """Run one gap through the graph → result lines."""
        return list(self.build().invoke({"gid": gid, "out": []}).get("out") or [])


def propose(st: Path, reg, fs, *, run: Callable = run_agent, now: float | None = None, real: bool = True,
            sys_fs=None, bl=None) -> list[str]:
    """Run the graph for each status=new gap in creation order (stop at the daily cap). fs = Elsa (only the one line in
    the source thread); sys_fs = "Gideon system" bot (plan card / already-covered DM, defaults to fs for tests)."""
    flow = GapFlow(st, reg, fs, sys_fs=sys_fs, bl=bl, run=run, now=now, real=real)
    out: list[str] = []
    for g in sorted(G.load(st)["gaps"].values(), key=lambda x: x["created"]):
        if g["status"] != "new":
            continue
        lines = _safe_tick(flow, g["id"])
        out += lines
        if "daily-cap" in lines:
            break
    return out


def progress(st: Path, reg, fs, bl, *, now: float | None = None, real: bool = True, tell_asker: bool = True,
             sys_fs=None) -> list[str]:
    """Run the graph for each status=scheduled gap (track progress). Proposal thread: plans sent by the system bot
    (proposal_by=system) reply via sys_fs, older ones sent by Elsa via fs; the asker's thread always uses fs (Elsa)."""
    flow = GapFlow(st, reg, fs, sys_fs=sys_fs, bl=bl, now=now, real=real, tell_asker=tell_asker)
    out: list[str] = []
    for g in list(G.load(st)["gaps"].values()):
        if g["status"] == "scheduled":
            out += _safe_tick(flow, g["id"])
    return out


def _safe_tick(flow: GapFlow, gid: str) -> list[str]:
    """A failing gap only logs one line and never takes down the remaining gaps of this round."""
    try:
        return flow.tick(gid)
    except Exception as e:  # deliberately broad -- whatever goes wrong with one gap, just record this line
        return [f"{gid}:error:{type(e).__name__}"]


notify_source = GD.notify_source


def short(s: str, n: int = 300) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[:n] + "…"


def main(argv=None, *, fs=None, reg=None, bl=None, st: Path | None = None, run: Callable = run_agent,
         sys_fs=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", action="store_true")
    a = ap.parse_args(argv)
    real = a.real or not os.environ.get(DISPATCH_SESSION_ENV)
    if reg is None:
        from gideon.config import registry
        reg = registry()
    if st is None:
        from feishu_bot.bot import state_dir
        st = state_dir()
    from feishu_bot import sysbot
    fixes = sysbot.load(st)
    if not G.load(st)["gaps"] and not fixes:
        return 0
    lines = []
    if sys_fs is None and real:                # "Gideon system" bot: used for gap proposal DMs and for progress of "修" (fix) backlog items
        from gideon import notifycat
        from gideon.connectors.feishu import Feishu, load_secret
        b = notifycat.load().bots["system"]
        sys_fs = Feishu(app_id=b.app_id, secret_fn=lambda: load_secret(b.secret_name))
    if fixes:
        if bl is None:
            from gideon.dev.backlog import Backlog
            bl = Backlog()
        lines += sysbot.progress(st, sys_fs, bl, real=real)
    if not G.load(st)["gaps"]:
        for line in lines:
            print(line, flush=True)
        return 0
    if fs is None and real:
        from gideon.connectors.feishu import Feishu
        fs = Feishu()
    if bl is None:
        from gideon.dev.backlog import Backlog
        bl = Backlog()
    for line in lines + propose(st, reg, fs, run=run, real=real, sys_fs=sys_fs, bl=bl) + progress(st, reg, fs, bl, real=real, sys_fs=sys_fs):
        print(line, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
