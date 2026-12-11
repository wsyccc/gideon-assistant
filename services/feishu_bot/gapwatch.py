# -*- coding: utf-8 -*-
"""Capability-gap self-learning, scheduled step (server cron, every 5 minutes):

1. **Propose**: gaps with status=new (at most MAX_PROPOSALS_PER_DAY per day) → first check finished backlog items (model
   says "already covered" and code confirms the item is really done → no proposal, tell the owner where it is);
   otherwise the model writes a plan via `agents.runner` (Qwen → Codex → Claude; family content not treated differently)
   → code validation → a new DM thread to the owner via the **"Gideon system" bot** (not Elsa), with the original
   question and asker; the source thread (Elsa) gets a one-line "proposal DM'd". If models are unavailable, queue and
   retry; no template within PLAN_WAIT seconds; only after that send a template that says a full plan will follow.
2. **Track progress**: for status=scheduled gaps, read back the backlog item: done and (the new capability is registered
   enabled on this host) → reply "done" + evidence summary in the proposal thread, and optionally tell the asker in the
   original thread; blocked / dropped → say where it's stuck and what the owner must do. State is marked around each
   notification, so nothing is sent twice.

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
from typing import Callable

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "services"))

from feishu_bot import gaps as G  # noqa: E402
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
            "在本话题里回复「可以」(或 做 / 好)= 我建排期并自动派;回复别的内容 = 不做。只认你的回复。")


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


def propose(st: Path, reg, fs, *, run: Callable = run_agent, now: float | None = None, real: bool = True,
            sys_fs=None, bl=None) -> list[str]:
    """fs = Elsa (only for the "proposal DM'd" note in the source thread); sys_fs = "Gideon system" bot (DMs the plan to the owner; defaults to fs for tests)."""
    now = now if now is not None else time.time()
    sys_fs = sys_fs if sys_fs is not None else fs
    done = done_items(bl)
    out = []
    todo = [g["id"] for g in sorted(G.load(st)["gaps"].values(), key=lambda x: x["created"]) if g["status"] == "new"]
    for gid in todo:
        d0 = G.load(st)
        if d0["daily"].get(G._day(now), {}).get("proposals", 0) >= MAX_PROPOSALS_PER_DAY:
            out.append("daily-cap")
            break
        g = d0["gaps"][gid]
        stored = CAT.asks_stored_credential(g["original"], g["missing"])
        if stored:                                     # catalog match: gap asks for already-stored credentials → no proposal, don't bother the owner
            covered(st, gid, stored, real)
            out.append(f"{gid}:covered")
            continue
        plan = make_plan(g, reg, run, done)
        if plan is not None and plan.get("already_done"):      # gap already closed: no proposal, tell the owner where
            it = done[plan["already_done"]]
            msg = (f"【能力缺口 {gid} 已有,不用做】\n提问人:{g['asker_name']}\n原话:{g['original']}\n"
                   f"已由排期 {it.id}({short(it.title, 80)})补上。\n证据摘要:{short(it.evidence)}\n让提问人再问一次即可。")
            if not real:
                print(f"[dry-run] already covered, DM to owner:\n{msg}")
                out.append(f"{gid}:dry-run")
                continue
            rid, idt = alex_target(reg)
            r = sys_fs.send_text(rid, msg, key=f"gap-{gid}-have", id_type=idt)
            with G.txn(st) as d:
                d["gaps"][gid].update(status="covered" if r.get("message_id") else "unknown", covered_by=[it.id])
            notify_source(fs, g, f"你问的「{short(g['original'], 40)}」其实已经能做了(排期 {it.id}),可以再问一次。", "have")
            out.append(f"{gid}:covered")
            continue
        if plan is not None:
            stored = CAT.asks_stored_credential(plan["title"], plan["summary"], *plan["auth_steps"])
            if stored:                                 # plan asks the owner for credentials we already have = don't send
                covered(st, gid, stored, real)
                out.append(f"{gid}:covered")
                continue
        first_fail = g.get("plan_first_fail") or now
        if plan is None and now - first_fail >= PLAN_WAIT:     # send the short template only after the retry window is exhausted
            plan = template_plan(g)
        if plan is None:
            if real:
                with G.txn(st) as d:
                    d["gaps"][gid].update(plan_first_fail=first_fail, plan_tries=g.get("plan_tries", 0) + 1)
            out.append(f"{gid}:plan-retry")
            continue
        text = compose(g, plan)
        if not real:
            print(f"[dry-run] proposal DM to owner:\n{text}")
            out.append(f"{gid}:dry-run")
            continue
        rid, idt = alex_target(reg)
        r = sys_fs.send_text(rid, text, key=f"gap-{gid}", id_type=idt)
        mid = r.get("message_id", "")
        if not mid:                                    # no message_id read back = unknown outcome, never resend (leaving it new would resend, so mark unknown)
            with G.txn(st) as d:
                d["gaps"][gid]["status"] = "unknown"
            out.append(f"{gid}:send-unknown")
            continue
        with G.txn(st) as d:
            gg = d["gaps"][gid]
            gg.update(status="proposed", proposal_mid=mid, proposal_by="system", plan=plan, proposed_at=now)
            G.day_used(d, now)["proposals"] += 1
        notify_source(fs, g, f"你问的这个我还不会,已把补能力的方案私信给 Alex(「Gideon 系统」机器人)。做好后会回到这里告诉你。", "dm")
        out.append(f"{gid}:proposed")
    return out


def notify_source(fs, g: dict, text: str, tag: str) -> None:
    """Reply once in the source thread (where the question was asked in Elsa); optional, failure doesn't affect the sent proposal."""
    if not g.get("message_id"):
        return
    try:
        fs.reply_text(g["message_id"], text, key=f"gap-{g['id']}-{tag}")
    except Exception as e:  # noqa: BLE001
        print(f"{g['id']}:source-notice-failed:{type(e).__name__}", file=sys.stderr)


def covered(st: Path, gid: str, hits, real: bool) -> None:
    """Gap already has a data source / credentials (catalog hit): mark covered, no proposal (dry-run doesn't persist)."""
    if not real:
        print(f"[dry-run] {gid} covered by catalog: {CAT.hit_message(hits)}")
        return
    with G.txn(st) as d:
        d["gaps"][gid].update(status="covered", covered_by=[s.id for s in hits])


def short(s: str, n: int = 300) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[:n] + "…"


def progress(st: Path, reg, fs, bl, *, now: float | None = None, real: bool = True, tell_asker: bool = True,
             sys_fs=None) -> list[str]:
    """Progress in the proposal thread: proposals sent by the system bot (proposal_by=system) reply via sys_fs; older ones (sent by Elsa) via fs. The asker's thread always uses fs (Elsa). Messages are user-facing (Chinese by design)."""
    now = now if now is not None else time.time()
    sys_fs = sys_fs if sys_fs is not None else fs
    out = []
    for g in [x for x in G.load(st)["gaps"].values() if x["status"] == "scheduled"]:
        gid, mid = g["id"], g.get("proposal_mid", "")
        try:
            it = bl.get(g["backlog_id"])
        except Exception as e:  # noqa: BLE001 —— backlog unreadable (temporarily down): check next time; report neither success nor failure
            out.append(f"{gid}:backlog-unreadable:{type(e).__name__}")
            continue
        msg, final, mark = "", False, {}
        if it.status == "done":
            cap = (g.get("plan") or {}).get("capability_id") or ""
            c = reg.capability(cap) if cap else None
            live = (not cap) or (c is not None and c.status == "enabled")
            if live:
                msg, final = (f"做好了:{it.id} 已完成,{'能力 ' + cap + ' 已在本机登记并启用' if cap else ''}。\n"
                              f"证据摘要:{short(it.evidence)}"), True
            elif now - g.get("scheduled_at", now) > BLOCKED_WAIT and not g.get("deploy_warned"):
                msg = (f"排期 {it.id} 已 done,但能力 {cap} 在 server 上还没登记为 enabled(可能还没部署)。"
                       "请 Alex 看一下 `gideon-dev deploy check` / pm2 feishu-bot 是否已换新码。")
                mark = {"deploy_warned": True}
        elif it.status == "blocked":
            last = short((it.log[-1].get("text") if it.log else "") or it.notes)
            if g.get("blocked_note") != last:
                msg, mark = f"排期 {it.id} 卡住了:{last}\n需要 Alex 处理后解除 blocked(或回复我怎么办)。", {"blocked_note": last}
        elif it.status == "dropped":
            msg, final = f"排期 {it.id} 被撤销了,这个缺口不会做。", True
        if not msg:
            out.append(f"{gid}:waiting:{it.status}")
            continue
        if not real:
            print(f"[dry-run] reply in thread {mid}:\n{msg}")
            out.append(f"{gid}:dry-run")
            continue
        key = f"gap-{gid}-" + hashlib.sha256(msg.encode()).hexdigest()[:8]
        (sys_fs if g.get("proposal_by") == "system" else fs).reply_text(mid, msg, key=key)
        if final and it.status == "done" and tell_asker and g.get("message_id") and g.get("asker") != G.APPROVER:
            try:
                fs.reply_text(g["message_id"], f"你之前问的「{short(g['original'], 40)}」我现在学会了,可以再问一次。", key=f"gap-{gid}-asker")
            except Exception as e:  # noqa: BLE001 —— optional step; failure doesn't affect the notice already sent in the main thread
                out.append(f"{gid}:asker-notify-failed:{type(e).__name__}")
        with G.txn(st) as d:
            gg = d["gaps"][gid]
            gg.update(mark)
            if final:
                gg["status"] = "done" if it.status == "done" else "dropped"
                gg["finished_at"] = now
        out.append(f"{gid}:notified:{it.status}")
    return out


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
