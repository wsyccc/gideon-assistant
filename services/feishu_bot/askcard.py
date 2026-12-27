# -*- coding: utf-8 -*-
"""Things Alex must decide in a topic -> one "✅ confirm / ❌ cancel" button card (spec: docs/design/ask-buttons.md).

The whole run uses the generic decision node `gideon.decidegraph` (card -> interrupt wait -> claim -> recheck -> execute -> update card), thread `topic-ask:<id>`;
this module only supplies hooks and "what a confirm actually does" (KINDS), ⛔ no claim / confirm logic of its own. Button tap (`handle_action`) and typing in the topic
(`reply`, typing is a fallback, not advertised) resume the same interrupt: only the first counts, the result goes back onto the card.

- plan: a reviewed plan from the system topic -> file a backlog item (`sysbot.do_plan`)
- fix: the system-topic investigation says something must be changed -> fix flow (`sysbot.run_fix`)
- coord: coordinator plan -> create and enqueue (`coordbot.confirm`)
- backlog: the model promised in prose "reply 加 and I'll file it" with nothing registered -> register it as this kind first, then post the card

`asks.json` (shared state dir) only records "which topic has which undecided card", for typed replies and re-sends; the checkpoint is the truth for flow progress.
"""
# Chinese by design: card texts, chat replies, the words parsed from messages and backlog item texts.
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from gideon import askwords
from gideon import decidegraph as DG
from gideon.coord import filing

from . import sysbot

log = logging.getLogger(__name__)

FLOW = "topic-ask"
BUTTON_KEY = "topicask"
FILE = "asks.json"
CHOICES = (DG.Choice("do", "✅ 确认", "primary"), DG.Choice("skip", "❌ 取消"))
MD_CHUNK = 1500
BODY_MAX = 8000            # longer body: the caller sends it first and the card only points to it (⛔ never truncate a plan)
KEEP = 200                 # asks.json keeps at most this many
#: kinds whose old card in the same topic is voided when a new one of this kind is posted (approach changed, old plan / fix card ⛔ must not stay tappable); backlog items are separate
REPLACES = {"plan": ("plan", "fix"), "fix": ("fix", "plan"), "coord": ("coord",)}
HEADS = {"plan": "要不要按这个方案做", "fix": "要不要我动手修", "coord": "要不要按这个方案建单", "backlog": "要不要建排期"}
#: a promise is registrable only for dev work (file / dispatch / change code); "reply 加 and I'll add it to the calendar" is not, just delete it
SCHEDULABLE_RE = re.compile(r"建(?:一?[条个])?(?:排期|单)|(?:写|记)(?:进|到)?(?:一[条个])?排期|排(?:个|一[条个])期|(?:就|去|来)排期(?!状态|列表|情况|详情)|入队|派(?:给)?\s*gideon-?dev|改代码|"
                            r"(?:加|补)(?:上|个|一个)?[^，,。]{0,8}能力|我(?:就)?(?:去)?修")     # ⛔ a bare "排期" doesn't count ("查排期状态" creates nothing)
#: the promise is about "doing this matter" (only then attach to an existing card / plan); "I'll add it to the calendar" style is just deleted
ABOUT_RE = re.compile(rf"{SCHEDULABLE_RE.pattern}|方案|执行|动手|部署|回\S{{0,3}}[「『]做[」』]")
#: a clause saying "won't file / won't dispatch" is not a promise
WONT_RE = re.compile(r"(?:不|别|没法|无法|不能)(?:会|再|用|去)?\s*(?=建|写|记|排|入队|派|改|加上|补|修)")
SUPERSEDED = "下面有更新的一张卡,这张作废。"
#: checkpoint factory: None = NAS PG (production); test fixtures inject an in-memory one
CHECKPOINTS: Callable | None = None


def checkpoints(flow: str = FLOW):
    return (CHECKPOINTS or DG.default_checkpoints)(flow)


def version_of(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


def ask_id(kind: str, root: str, version: str) -> str:
    return "ta-" + hashlib.sha256(f"{kind}|{root}|{version}".encode()).hexdigest()[:12]


@dataclass
class Env:
    """What one call needs. shared = shared state dir (plans.json / coord.json / asks.json live there)."""
    shared: Path
    fs: Any = None
    bl_factory: Callable | None = None
    fixer: Any = None
    executor: Any = None              # executor or executor factory (coord needs it)
    pkind: str = ""
    sender: str = ""
    patcher: Callable | None = None   # (message_id, card) -> bool; default fs.update_card
    clock: Callable[[], float] = time.time   # read again after the card is sent: a "好" arriving while sending doesn't count as seen (seen_before)

    def ex(self):
        return self.executor() if callable(self.executor) else self.executor

    def backlog(self):
        if self.bl_factory is not None:
            return self.bl_factory()
        from gideon.dev.backlog import Backlog
        return Backlog()


class State(DG.DecideState, total=False):
    kind: str
    root: str            # topic key
    reply_to: str        # message the card replies under
    title: str
    body: str
    data: dict


# ---------------------------------------------------------------- registry

def _load(shared: Path) -> dict:
    try:
        return json.loads((shared / FILE).read_text())
    except (OSError, ValueError):
        return {}


def live(shared: Path, root: str) -> list[tuple[str, dict]]:
    """Undecided cards in this topic (in send order)."""
    rows = [(a, e) for a, e in _load(shared).items() if e.get("root") == root and e.get("state") == "open"]
    return sorted(rows, key=lambda r: r[1].get("ts", 0))


def _record(shared: Path, ask: str, **kw) -> None:
    with sysbot.txn(shared, FILE) as d:
        d.setdefault(ask, {}).update(kw)
        done = sorted((a for a in d if d[a].get("state") == "done" and not d[a].get("fix_started")), key=lambda a: d[a].get("ts", 0))
        for old in done[:max(0, len(d) - KEEP)]:      # ⛔ never evict undecided ones: lose a void mark / fix-started flag and an old card can act again
            d.pop(old)


def _close(shared: Path, ask: str) -> None:
    if ask in _load(shared):
        _record(shared, ask, state="done")


def fix_started(shared: Path, root: str) -> bool:
    """This topic's fix program started but left no result (process died / filing failed after it): devices may have been changed."""
    return not sysbot.load(shared).get(root) and any(e.get("root") == root and e.get("fix_started") for e in _load(shared).values())


def mids(entry: dict) -> list[str]:
    return list(entry.get("mids") or [])


# ---------------------------------------------------------------- per kind: recheck / execute / cancel

def _plan_of(env: Env, s: dict) -> dict:
    return sysbot.load_plans(env.shared).get(s["root"]) or {}


def _plan_check(env: Env, s: dict) -> tuple[str, str]:
    p = _plan_of(env, s)
    if not p:
        return "closed", "这个方案已经取消了,没有执行。"
    if p.get("status") == "scheduled":
        return "closed", f"这个方案已经排期 {p.get('backlog_id', '')} 了。"
    if p.get("status") not in ("approved", "awaiting_delivery") or version_of(p.get("plan")) != s.get("version"):
        return "changed", "方案在发卡后改过,这张作废;请看最新的方案。"
    return "ok", ""


def _plan_run(env: Env, s: dict) -> tuple[str, str]:
    ok, msg = sysbot.do_plan(env.shared, s["root"], s.get("message_id") or s["reply_to"], "确认", env.backlog, delivered=True,
                             same=lambda plan: version_of(plan) == s.get("version"))      # checked inside the lock: ⛔ an old card must not dispatch a replaced new version
    if msg == sysbot.PLAN_UNSURE:
        return "unknown", "建单跑到一半出错,建没建成不确定"
    return ("succeeded" if ok else "failed"), msg


def _plan_cancel(env: Env, s: dict) -> tuple[str, str]:
    with sysbot.txn(env.shared, sysbot.PLANS_FILE) as plans:
        p = plans.get(s["root"]) or {}
        if p.get("status") == "scheduled":       # on resume it was already filed from another entry: ⛔ don't delete the record, ⛔ don't claim nothing was filed
            return "skipped", f"这个方案已经建成排期 {p.get('backlog_id', '')},这里取消不了;要撤请说撤哪条排期。"
        if version_of(p.get("plan")) == s.get("version"):
            plans.pop(s["root"], None)
    return "succeeded", "已取消,没建单、没执行。"


def _fix_check(env: Env, s: dict) -> tuple[str, str]:
    rec = sysbot.load(env.shared).get(s["root"])
    if not rec:
        return "ok", ""
    return "closed", (f"这件事已经排期 {rec['backlog_id']} 了。" if rec.get("backlog_id") else "这件事已经修过了。")


def _fix_run(env: Env, s: dict) -> tuple[str, str]:
    data = s.get("data") or {}
    mine = _load(env.shared).get(s["ask"]) or {}
    if mine.get("fix_result"):                              # finished but the process died before the graph stored the result: return the last one, ⛔ never run again
        return mine["fix_result"][0], mine["fix_result"][1]
    if not sysbot.load(env.shared).get(s["root"]):          # the fix program can write devices: started without a result ⛔ no rerun
        if mine.get("fix_started"):
            return "unknown", "上次修复跑到一半就断了,改没改成不确定"
        if fix_started(env.shared, s["root"]):              # a newer card too: judged per topic
            return "skipped", "这个话题的修复程序起过、没记下结果(可能已改过设备),这次没执行;要继续请另说要建什么排期。"
    if mine.get("state") == "superseded":                   # resume doesn't pass recheck: a voided old diagnosis ⛔ must not act
        return "stale", SUPERSEDED
    _record(env.shared, s["ask"], fix_started=True)
    ran: list[int] = []
    got: list = []
    fixer = None if env.fixer is None else lambda *a, **k: (ran.append(1), got.append(env.fixer(*a, **k)), got[-1])[2]
    msg = sysbot.run_fix(env.shared, s["root"], s.get("message_id") or s["reply_to"], "修", env.backlog, fixer=fixer,
                         thread_fn=lambda: data.get("thread", ""), finding=data.get("finding", ""))
    if not msg.startswith(sysbot.NOT_SCHEDULED):
        _record(env.shared, s["ask"], fix_started=False, fix_result=["succeeded", msg],      # finished, result recorded
                again=any(getattr(r, "status", "") == "need_alex" for r in got))      # he only has to do something: a new card can still be posted later
        return "succeeded", msg
    if ran:           # fix program ran = devices may have changed: only filing failed, ⛔ no re-tap (it would rerun the whole fix)
        out = "修复程序跑过了(可能已改过设备),但后续排期没建上。为免重复改动,不再自动重跑;要继续请另说要建什么排期。"
        _record(env.shared, s["ask"], fix_result=["skipped", out])
        return "skipped", out
    _record(env.shared, s["ask"], fix_started=False)       # nothing was done: can be tapped again
    return "failed", msg


def _nothing(env: Env, s: dict) -> tuple[str, str]:
    return "succeeded", "好,不做了,没建单。"


def coord_version(st: dict) -> str:
    """A coordinator card matches "plan text + version": a re-issue with the same text voids the old card (old records without a version match text only)."""
    return version_of([st.get("plan"), st["version"]] if st.get("version") else st.get("plan"))


def _coord_state(env: Env, s: dict) -> dict:
    from . import coordbot
    return coordbot._read(env.shared).get(s["root"]) or {}


def _coord_check(env: Env, s: dict) -> tuple[str, str]:
    st = _coord_state(env, s)
    if not st.get("plan"):
        return "closed", ("这个方案已经建单入队了。" if st.get("confirmed") else "这个方案已经作废了,没建单。")
    if coord_version(st) != s.get("version"):
        return "changed", "方案在发卡后改过,这张作废;请看最新的那张。"
    return "ok", ""


def _coord_run(env: Env, s: dict) -> tuple[str, str]:
    from . import coordbot
    st = _coord_state(env, s)
    if coord_version(st) != s.get("version"):      # resume skips recheck: check again before executing, ⛔ no building an unconfirmed new version from an old card
        return "stale", "方案在发卡后改过,这张作废;请看最新的那张。"
    # message id carries the tap count: steps that failed before side effects are redone with a new request id (as in coordbot.confirm)
    msg = coordbot.confirm(env.shared, s["root"], f"{s['ask']}:{s.get('attempts', 1)}", coordbot._plan_load(st["plan"]),
                           ex=env.ex(), kind=env.pkind, sender=env.sender, question=st.get("question") or "",
                           bl_factory=env.backlog)
    return ("failed" if _coord_state(env, s).get("plan") else "succeeded"), msg


def _coord_cancel(env: Env, s: dict) -> tuple[str, str]:
    from . import coordbot
    if coord_version(_coord_state(env, s)) == s.get("version"):
        coordbot.set_plan(env.shared, s["root"], None, "cancel")
    return "succeeded", "好,这个方案作废了,不再建单;之前已经建成的单(如果有)不动。"


def _backlog_tag(s: dict) -> str:
    """By content version: still recognises this was already filed after checkpoint cleanup changed the id."""
    return f"拍板卡 {ask_id(s['kind'], s['root'], s['version']) if s.get('version') else s['ask']}"


def _backlog_find(env: Env, s: dict, bl=None):
    tag = _backlog_tag(s)
    return filing.already((bl or env.backlog()).items(), tag)


def _backlog_check(env: Env, s: dict) -> tuple[str, str]:
    bl = env.backlog()
    it = _backlog_find(env, s, bl)
    if it is None or filing.unlanded(bl, it, _backlog_tag(s)):     # only in the local outbox: ⛔ don't say filed
        return "ok", ""
    return "closed", f"已经排期 {it.id} 了。"


def _backlog_run(env: Env, s: dict) -> tuple[str, str]:
    from gideon.coord import ops
    data = s.get("data") or {}
    title, notes = data.get("title") or s.get("title", ""), data.get("notes", "")
    why = ops.risky_text(f"{title} {notes}")      # public exposure / car control / spending / login grants: file but don't auto-dispatch (as the coordinator does)
    try:
        bl = env.backlog()
        it = _backlog_find(env, s, bl)
        if it is not None and filing.unlanded(bl, it, _backlog_tag(s)):
            return "failed", f"单子 {it.id} 里这次的内容还没写进排期库,稍后再点一次"
        if it is None:
            if (_load(env.shared).get(s["ask"]) or {}).get("add_started"):     # process died mid-filing last time and nothing found
                return "unknown", "上次建单跑到一半就断了,建没建成不确定"
    except Exception as e:  # broad catch on purpose: nothing written yet, can tap again
        return "failed", f"建排期失败({type(e).__name__})"
    if it is None:
        from gideon.dev.backlog import BacklogError
        _record(env.shared, s["ask"], add_started=True)
        try:
            it = filing.file(bl, title, kind="feature", priority="P1", expert="gideon-dev", auto=not why,
                             topic=s["root"], source=_backlog_tag(s), newer_wins=True,
                             acceptance=["按 Alex 确认的这件事做完;写操作走执行器 + request_id + 读回", "实测:在真运行位置确认结果"],
                             notes=f"{_backlog_tag(s)}(话题 {s['root']},bl-18628de1)。\n{notes}"[:2000])
        except BacklogError as e:          # explicitly rejected by the backlog layer = not written: clear the flag for a retry
            _record(env.shared, s["ask"], add_started=False)
            return "failed", f"建排期失败({type(e).__name__})"
        except Exception as e:  # broad catch on purpose: failed mid-write, outcome unknown, ⛔ no second item
            return "unknown", f"建单出错({type(e).__name__}),建没建成不确定"
    note = sysbot.queued_note(bl, it.id, filing.reuse_uid(it))
    if note:
        return "succeeded", note
    if dup := filing.reused_text(it):
        return "succeeded", dup
    if why:
        return "succeeded", f"已建单 {it.id};涉及「{why}」,要你先授权,没有自动派。"
    return "succeeded", f"已排期 {it.id},派活器会自动接手。"


KINDS: dict[str, tuple[Callable, Callable, Callable]] = {
    "plan": (_plan_check, _plan_run, _plan_cancel),
    "fix": (_fix_check, _fix_run, _nothing),
    "coord": (_coord_check, _coord_run, _coord_cancel),
    "backlog": (_backlog_check, _backlog_run, _nothing),
}


# ---------------------------------------------------------------- card and hooks

def _chunks(text: str) -> list[str]:
    out, cur = [], ""
    for ln in (text or "").split("\n"):
        for piece in [ln[i:i + MD_CHUNK] for i in range(0, len(ln), MD_CHUNK)] or [""]:
            if cur and len(cur) + 1 + len(piece) > MD_CHUNK:
                out.append(cur)
                cur = ""
            cur = f"{cur}\n{piece}" if cur else piece
    return [c for c in [*out, cur] if c.strip()]


def _card(s: dict, color: str, tail: list[dict]) -> dict:
    """Old card structure (schema 2.0 rejects action, same as ownerdecide / gapdecide)."""
    els = [{"tag": "markdown", "content": c} for c in _chunks(s.get("body") or "")]
    head, title = HEADS.get(s.get("kind", ""), "要你拍板"), s.get("title") or ""
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": (f"{head}:{title}" if title else head)[:80]}, "template": color},
            "elements": els + tail}


@dataclass
class AskHooks:
    env: Env
    flow: str = FLOW
    button_key: str = BUTTON_KEY
    choices: tuple = CHOICES
    tried: bool = False               # was the card send API actually called this time

    def card(self, s: dict, buttons: list[dict], note: str) -> dict:
        for b in buttons:
            b.setdefault("value", {})["key"] = s.get("root", "")     # the listener uses it to wait only for this topic's messages, ⛔ not blocked by other busy topics
        tail = ([{"tag": "markdown", "content": note[:MD_CHUNK]}] if note else []) + [{"tag": "action", "actions": buttons}]
        return _card(s, "orange", tail)

    def result_card(self, s: dict) -> dict:
        ok = s.get("status") in DG.OK_STATUSES
        done = s.get("status") == "succeeded" and s.get("choice") == "do"
        color = ("green" if done else "grey") if ok else "yellow"
        return _card(s, color, [{"tag": "markdown", "content": f"**{'✅ ' if done else ''}{result_text(s)}**"[:MD_CHUNK * 2]}])

    def send(self, s: dict, card: dict) -> str:
        if self.env.fs is None or not hasattr(self.env.fs, "reply_card"):
            raise DG.SendRejected("this channel cannot send cards")
        try:
            self.tried = True
            out = self.env.fs.reply_card(s["reply_to"], card, key=f"ask-{s['ask']}", in_thread=True)
        except Exception as e:
            if getattr(e, "api", False):      # explicit API rejection = not sent; network / timeout re-raise: the card may have arrived, thread stays for the tap
                raise DG.SendRejected(f"{type(e).__name__}: {str(e)[:160]}") from None
            raise
        return (out or {}).get("message_id") or ""

    def _patch_one(self, mid: str, card: dict) -> bool:
        if self.env.patcher is not None:
            return self.env.patcher(mid, card) is not False
        self.env.fs.update_card(mid, card)
        return True

    def patch(self, message_id: str, card: dict) -> None:
        if not self._patch_one(message_id, card):
            raise RuntimeError("card update failed")
        final = not any(e.get("tag") == "action" and e.get("actions") for e in card.get("elements") or ())
        for ask, entry in _load(self.env.shared).items():      # update re-sent copies of the card too (failure only logged)
            if message_id in mids(entry):
                whole = True
                for other in mids(entry):
                    if other != message_id:
                        try:
                            self._patch_one(other, card)
                        except Exception as e:  # broad catch on purpose: optional step
                            whole = False
                            log.warning("cannot update re-sent card %s:%s", other, type(e).__name__)
                if final and whole:
                    _record(self.env.shared, ask, patched=True)      # original and copies show the result; another tap gets one line

    def recheck(self, s: dict) -> tuple[str, str]:
        if (_load(self.env.shared).get(s["ask"]) or {}).get("state") == "superseded":
            return "changed", SUPERSEDED
        verdict, detail = KINDS[s["kind"]][0](self.env, s)
        if verdict != "ok":
            _close(self.env.shared, s["ask"])
        return verdict, detail

    def execute(self, s: dict) -> tuple[str, str]:
        _check, run, cancel = KINDS[s["kind"]]
        status, detail = (cancel if s.get("choice") == "skip" else run)(self.env, s)
        if status not in DG.RETRY_STATUSES:
            _close(self.env.shared, s["ask"])
        return status, detail


def result_text(s: dict) -> str:
    detail = s.get("detail") or ""
    if s.get("status") in DG.OK_STATUSES:
        return detail or "处理完了。"
    return f"结果不明({detail[:120]}),⛔ 别再点,我核对后告诉你。"


def build(hooks: AskHooks, cp: Any) -> Any:
    from gideon.adapters import flowgraph as FG
    d = DG.Decide(hooks)
    return FG.build(State, d.nodes(), entry="record", edges=d.edges(FG.END), branches=d.branches(FG.END),
                    checkpointer=cp, name=FLOW)


# ---------------------------------------------------------------- post / re-send

def offer(env: Env, *, root: str, reply_to: str, kind: str, body: str, version: str, title: str = "",
          data: dict | None = None) -> str:
    """Register a matter to decide and post a button card -> card message id; send not confirmed -> "" (caller says so; if it did arrive, tapping still works).
    An undecided card of the same version already in the topic -> re-send that one."""
    from gideon.adapters import flowgraph as FG
    from gideon.agents.high import scrub_for_cloud as scrub
    hooks = AskHooks(env)
    title, body = scrub(title)[:60], scrub(body)          # text going into checkpoint / card / backlog notes: mask credentials first
    data = {k: scrub(v) if isinstance(v, str) else v for k, v in (data or {}).items()}
    init = {"kind": kind, "root": root, "reply_to": reply_to, "title": title, "body": body, "data": data, "version": version}
    ask, init_was = "", init
    try:
        with checkpoints(FLOW) as cp:
            app = build(hooks, cp)
            for n in range(20):          # same version: cancelled before and raised again -> a new id; ⛔ never redo a completed one
                ask = ask_id(kind, root, f"{version}#{n}" if n else version)
                if (_load(env.shared).get(ask) or {}).get("lost"):
                    continue                                       # voided for missing body: ⛔ don't revive (the old card may not show as voided)
                snap, cur = DG.peek(app, FLOW, ask)
                if snap.created_at is None:
                    if cp.status(FG.thread_config(FLOW, ask)["configurable"]["thread_id"]) in ("done", "pruned"):
                        continue                                  # only a tombstone left after checkpoint cleanup: next id
                    break
                if snap.interrupts:
                    revived = (_load(env.shared).get(ask) or {}).get("state") == "superseded"
                    # revived old version: he saw it voided, typing can't confirm until re-sent (a tap still counts); keep old message ids to write results
                    _record(env.shared, ask, state="open", kind=kind, root=root, title=title, about=f"{title}\n{body}"[:2000],
                            **({"unseen": True} if revived else {}))
                    _supersede(env, root, kind, keep=ask)          # back to the old version: the one in between is voided
                    return resend(env, ask, reply_to)
                if cur.get("state") == "rejected":
                    DG.drop_thread(cp, FLOW, ask)
                    break
                if snap.next and not cur.get("choice"):            # last time the process died around sending: continue from the checkpoint below
                    init = None
                    break
                if (_load(env.shared).get(ask) or {}).get("again"):
                    continue
                if snap.next or cur.get("choice") != "skip":
                    return ""
            else:
                return ""
            # register and void old cards before sending: ⛔ no unfindable, unvoidable tappable card if the process dies; no message id = typing can't confirm
            _record(env.shared, ask, kind=kind, root=root, version=version, state="open", ts=env.clock(), title=title,
                    about=f"{title}\n{body}"[:2000], mids=mids(_load(env.shared).get(ask) or {}))
            _supersede(env, root, kind, keep=ask)
            v = FG.run_thread(app, FLOW, ask, None if init is None else {**init, "ask": ask}).values
            mid = v.get("message_id") or ""
            if v.get("state") == "rejected":
                DG.drop_thread(cp, FLOW, ask)
                _record(env.shared, ask, state="done")
                return ""
    except Exception as e:  # broad catch on purpose: checkpoint DB unreachable, no card sent, caller says so
        log.warning("decision card not sent (%s): %s: %s", kind, type(e).__name__, str(e)[:200])
        if ask and init is init_was and not hooks.tried and not mids(_load(env.shared).get(ask) or {}):
            _close(env.shared, ask)          # never sent (checkpoint not writable): ⛔ no registration waiting forever
        return ""
    _record(env.shared, ask, mids=[mid] if mid else [], ts=env.clock())
    return mid


def _supersede(env: Env, root: str, kind: str, *, keep: str) -> None:
    """A new card of `kind` is out: void the old cards it replaces (REPLACES) in the topic."""
    void(env, root, REPLACES.get(kind, ()), keep=keep)


def lost(env: Env, root: str, mid: str) -> None:
    """The card read back without its body: the whole id is void for good (taps and typing don't count), ⛔ never revived by a later same version."""
    hooks = AskHooks(env)
    for ask, entry in live(env.shared, root):
        if mid not in mids(entry):
            continue
        _record(env.shared, ask, state="superseded", lost=True)
        card = hooks.result_card({"ask": ask, "kind": entry.get("kind"), "title": entry.get("title", ""), "status": "stale",
                                  "detail": "这张卡没显示全,作废。"})
        for old in mids(entry):
            try:
                hooks._patch_one(old, card)
            except Exception as e:  # broad catch on purpose: untappable anyway, recheck honours superseded
                log.warning("cannot update the card with missing body %s:%s", ask, type(e).__name__)


def unread(env: Env, root: str, mid: str) -> None:
    """Card not readable back: typing can't confirm it (a tap still counts)."""
    for ask, entry in live(env.shared, root):
        if mid in mids(entry):
            _record(env.shared, ask, unseen=True)


def void(env: Env, root: str, kinds: tuple[str, ...], *, keep: str = "") -> None:
    """Void the undecided cards of these kinds in the topic right now (untappable even if the update fails: recheck honours superseded)."""
    hooks = AskHooks(env)
    for old, entry in live(env.shared, root):
        kind = entry.get("kind")
        if kind not in kinds or old == keep:
            continue
        _record(env.shared, old, state="superseded")
        card = hooks.result_card({"ask": old, "kind": kind, "title": entry.get("title", ""), "status": "stale", "detail": SUPERSEDED})
        for mid in mids(entry):
            try:
                hooks._patch_one(mid, card)
            except Exception as e:  # broad catch on purpose: optional step
                log.warning("cannot update the old decision card %s:%s", mid, type(e).__name__)


def resend(env: Env, ask: str, reply_to: str) -> str:
    """Post the undecided card again as is (same id, same button round: tapping either executes once) -> message id / ""."""
    hooks = AskHooks(env)
    try:
        with checkpoints(FLOW) as cp:
            snap, s = DG.peek(build(hooks, cp), FLOW, ask)
        if snap.created_at is None or not snap.interrupts:
            return ""
        card = hooks.card(s, DG.buttons(hooks, s), s.get("note", ""))
        mid = (env.fs.reply_card(reply_to, card, key=f"ask-{ask}-{reply_to}", in_thread=True) or {}).get("message_id") or ""
    except Exception as e:  # broad catch on purpose: re-send failed, the original is still in the topic
        log.warning("decision card re-send failed %s:%s", ask, type(e).__name__)
        return ""
    if mid:
        entry = _load(env.shared).get(ask) or {}
        got = "ok"
        if entry.get("kind") == "plan" and hasattr(env.fs, "content_readback"):      # re-sent copies check the body too
            got = env.fs.content_readback([mid], s.get("body") or "", body_only=True)[0]
        _record(env.shared, ask, mids=[*mids(entry), mid], ts=env.clock(), unseen=got != "ok")
        if got == "missing-content":
            lost(env, s.get("root", ""), mid)
            return ""
    return mid


# ---------------------------------------------------------------- model promises "reply X and I'll..." -> a card

def promise_card(env: Env, root: str, asked: list[str], *, owner: bool, plan: dict | None = None) -> str:
    """Which card this promise becomes: "resend" (undecided card exists) / "plan" (reviewed plan without a card) / "backlog" (about filing) / "" (just delete)."""
    if not owner:
        return ""
    clauses = [c for s in asked for c in re.split(r"[,，;；]", s) if not WONT_RE.search(c)]
    if any(SCHEDULABLE_RE.search(c) for c in clauses):    # about filing / code change: register in its own words, ⛔ don't bind to another plan
        return "backlog"
    if not any(ABOUT_RE.search(s) for s in asked):
        return ""
    if live(env.shared, root):
        return "resend" if matching(env, root, asked) else ""
    if (plan or {}).get("status") != "approved" or not plan.get("plan"):
        return ""
    return "plan" if same_thing(asked, f"{plan.get('title', '')}\n{plan['plan']}") else ""


def same_thing(asked: list[str], about: str) -> bool:
    """What the promise names (`askwords.object_of`) must be in the card / plan; a bare "I'll execute it / do as said" names nothing and counts as the same matter."""
    hay = askwords.norm(about)
    for obj in (askwords.object_of(s) for s in asked):
        if obj and not all(obj[i:i + 2] in hay for i in range(max(1, len(obj) - 1))):
            return False
    return True


def matching(env: Env, root: str, asked: list[str] | None) -> list[str]:
    """Undecided cards in the topic about the same matter as this promise (asked = None -> all)."""
    return [a for a, e in live(env.shared, root) if asked is None or same_thing(asked, e.get("about") or e.get("title") or "")]


def clip_mid(text: str, n: int) -> str:
    """Too long: keep head and tail; promises often sit at the end of a long reply, ⛔ not just the front half."""
    return text if len(text) <= n else f"{text[:n // 2]}\n…\n{text[-(n // 2):]}"


def show_promised(env: Env, how: str, *, root: str, reply_to: str, plan: dict | None = None, title: str = "",
                  notes: str = "", detail: str = "", asked: list[str] | None = None) -> bool:
    if how == "resend":
        return any([resend(env, a, reply_to) for a in matching(env, root, asked)])
    if how == "plan":
        return bool(offer(env, root=root, reply_to=reply_to, kind="plan", body=plan["plan"], title=plan.get("title", ""),
                          version=version_of(plan["plan"])))
    if how == "backlog":
        body = f"确认后我建一条排期派 gideon-dev 做:{title}" + (f"\n\n{clip_mid(detail, MD_CHUNK)}" if detail else "")
        return bool(offer(env, root=root, reply_to=reply_to, kind="backlog", body=body, title=title,
                          version=version_of([title, notes]), data={"title": title, "notes": notes}))
    return False


def settle(env: Env, root: str, kind: str, text: str) -> None:
    """The matter was done without the card (typed path): write the result onto the card, ⛔ leave no two live buttons."""
    hooks = AskHooks(env)
    for ask, entry in live(env.shared, root):
        if entry.get("kind") != kind:
            continue
        card = hooks.result_card({"ask": ask, "kind": kind, "title": entry.get("title", ""), "status": "succeeded",
                                  "choice": "do", "detail": text})
        for mid in mids(entry):
            try:
                hooks._patch_one(mid, card)
            except Exception as e:  # broad catch on purpose: update failure doesn't affect what was done (a tap just says done)
                log.warning("decision card update failed %s:%s", mid, type(e).__name__)
        _close(env.shared, ask)


# ---------------------------------------------------------------- typing (fallback, not advertised)

def typed(env: Env, root: str, text: str, *, aimed: str = "", also: dict | None = None, competing: bool = False,
          seen: Callable[[float], bool] = lambda ts: True, event: str = "") -> tuple[str, list[str]] | None:
    """A confirm / refuse word typed in the topic with an undecided card -> (reply, ids to re-send); not ours -> None.
    aimed = message explicitly replied to; also = {kind: message id of that matter's body} (replying to a plan body only matches the plan card); competing = other things in the topic also await him.
    Unclear which card (several / the newest not seen yet) -> do nothing, re-send the card to tap."""
    choice = "do" if askwords.is_yes(text) else "skip" if askwords.is_no(text) else ""
    hit = next((a for a, e in _load(env.shared).items() if event in (e.get("typed") or ())), "") if choice and event else ""
    if hit:          # same message redelivered (recognised even after the card closed): ⛔ not a new one; show the card if it never finished
        if (_load(env.shared).get(hit) or {}).get("state") == "open":
            return "这条确认上次处理过但没办完,不自动重做;点下面卡上的按钮继续。", [hit]
        return "这条确认已经处理过了,没再执行。", []
    rows = live(env.shared, root) if choice else []      # clarity is judged over all undecided cards (he may have seen the one whose send timed out)
    if not rows:
        return None
    # no message id on send / revived but not re-sent = he may not have seen it: typing can't confirm (cancel can); ⛔ don't pass to the old path
    shown = {a for a, e in rows if mids(e) and not e.get("unseen")}
    unsent = "按钮卡可能没发到,我重发在下面,看过再点;这次没有执行。"
    if aimed:
        hit = [a for a, e in rows if aimed in mids(e)] or [
            a for a, e in rows if aimed in ((also or {}).get(e.get("kind")) or ())]
        if choice == "do" and (hit and hit[-1] not in shown or not hit and not shown and not competing):
            return unsent, [hit[-1]] if hit else [a for a, _ in rows]
        return (reply(env, hit[-1], choice, event=event), []) if hit else None
    if competing:       # other things await him in the topic: unclear -> do nothing, re-send
        return f"这个话题里不止一件事在等你,这次没有{'执行' if choice == 'do' else '取消'};点要办的那张卡上的按钮。", [a for a, _ in rows]
    if len(rows) > 1:
        return "这个话题里有不止一张没拍的卡,我重发在下面,点要办的那张。", [a for a, _ in rows]
    ask, entry = rows[0]
    if choice == "do" and ask not in shown:
        return unsent, [ask]
    if not seen(entry.get("ts", 0)):
        return "这张卡是你发这句话之后才到的,我重发在下面,看过再点。", [ask]
    return reply(env, ask, choice, event=event), []



def reply(env: Env, ask: str, choice: str, *, event: str = "") -> str:
    """Typing "修 / 做 / 加 / 可以" (do) or "取消 / 不做 / 撤" (skip) in the topic -> resume the same card -> one truthful result."""
    from gideon.adapters import flowgraph as FG
    hooks = AskHooks(env)
    resumed = False
    try:
        with checkpoints(FLOW) as cp:
            app = build(hooks, cp)
            snap, _cur = DG.peek(app, FLOW, ask)
            if snap.created_at is None:
                _close(env.shared, ask)
                return "这张确认卡已经失效,没有执行。"
            if event and event in (_cur.get("events") or []):          # restart replays the same "做": ⛔ not a new one
                return "这条确认已经处理过了,没再执行;要再试请点卡上的按钮。"
            if event:          # record before acting: if the process dies before seen is stored, a redelivery won't fall into another path
                _record(env.shared, ask, typed=[*((_load(env.shared).get(ask) or {}).get("typed") or []), event][-20:])
            if snap.next and not snap.interrupts:          # process died mid-run last time: continue first
                FG.run_thread(app, FLOW, ask)
            resumed = True
            r = FG.run_thread(app, FLOW, ask, resume={"choice": choice, "event": event, "message_id": ""})
            _sync_cards(hooks, app, ask)
    except Exception as e:  # broad catch on purpose: checkpoint DB error; tell "not executed" apart from "unknown"
        if "is running elsewhere" in str(e):
            return "正在处理上一次的确认,结果会写在卡上。"
        if resumed:
            return f"记结果时出错({type(e).__name__}),执行没执行不确定;看卡和排期上的结果,⛔ 先别重复确认。"
        return f"确认单读不了({type(e).__name__}),这次没有执行;过一会儿再点一次卡上的按钮。"
    v = r.values
    if not r.ran:
        _close(env.shared, ask)
        return f"这张卡已经处理过了。{v.get('detail') or ''}".strip()
    if v.get("state") == "pending":
        return f"这次没成:{v.get('detail') or '?'}\n卡上的按钮还能再点。"
    return result_text(v)


def _sync_cards(hooks: AskHooks, app: Any, ask: str) -> None:
    """When the first send returned no message id the checkpoint has none, so update by the copies in asks.json."""
    _snap, s = DG.peek(app, FLOW, ask)
    if s.get("message_id") or s.get("state") not in ("done", "unknown"):
        return
    for mid in mids(_load(hooks.env.shared).get(ask) or {}):
        try:
            hooks._patch_one(mid, hooks.result_card(s))
        except Exception as e:  # broad catch on purpose: optional step
            log.warning("cannot update a decision card copy %s:%s", mid, type(e).__name__)


# ---------------------------------------------------------------- button tap

#: cases not executed after a tap: the callback already replied "received", the background says it in the topic
NOT_RUN = {"bad": "不认识的按钮", "legacy": "这张卡是旧版的,已失效", "missing": "这张确认卡已经失效",
           "mismatch": "这张确认卡对不上"}


def _toast(kind: str, text: str) -> dict:
    return {"toast": {"type": kind, "content": text}}


def _tell(env: Env, message_id: str, key: str, text: str) -> None:
    if env.fs is None or not message_id:
        return
    try:
        env.fs.reply_text(message_id, text, key=key, in_thread=True)
    except Exception as e:  # broad catch on purpose: cannot say it: log; card unchanged, Alex can tap again
        log.warning("decision card reply failed %s:%s", message_id, type(e).__name__)


def handle_action(value: dict, *, env: Env, is_owner: bool, message_id: str, event_id: str = ""):
    """Button callback -> (callback response, job or None). Alex only. The callback thread must answer within 3 s: only read the local asks.json here,
    ⛔ don't open the checkpoint DB (pool wait can reach 10 s); matching, claiming and executing are in job."""
    ask = str(value.get(BUTTON_KEY) or "")
    if not ask or value.get("choice") not in {c.key for c in CHOICES}:
        return _toast("warning", NOT_RUN["bad"]), None
    if not is_owner:
        return _toast("error", "无权限:只有 Alex 能确认"), None
    entry = _load(env.shared).get(ask) or {}
    if entry.get("state") == "done" and entry.get("patched"):      # ones whose original card wasn't updated are fixed in job
        return _toast("info", "已经处理过了"), None
    checked = "" if message_id in mids(entry) else message_id      # the re-sent card counts too

    def job() -> None:
        hooks, resumed = AskHooks(env), False
        said = f"ask-click-{ask}-{event_id or message_id}"
        try:
            with checkpoints(FLOW) as cp:
                app = build(hooks, cp)
                c = DG.judge_click(hooks, app, value, message_id=checked, event_id=event_id)
                if c.verdict == "continue" and not c.values.get("choice"):     # died inside sending last time: reach the wait point first, then take this tap
                    DG.resume(hooks, app, ask, c, value, message_id=message_id, event_id=event_id)
                    c = DG.judge_click(hooks, app, value, message_id=checked, event_id=event_id)
                if c.verdict in ("ok", "continue"):
                    resumed = True
                    # no message id on first send: carry the tapped one so result / retry text can reach the card
                    DG.resume(hooks, app, ask, c, value, message_id=message_id, event_id=event_id)
                    _sync_cards(hooks, app, ask)
                elif c.verdict == "handled" and c.values.get("state") in ("done", "unknown"):      # last card update failed: fill in the result
                    hooks._patch_one(message_id, hooks.result_card(c.values))
                elif c.verdict == "handled":
                    _tell(env, message_id, said, "这一下对应的那次已经在处理或处理过了,没再执行;结果看卡上。")
                elif c.verdict in NOT_RUN:
                    _tell(env, message_id, said, f"{NOT_RUN[c.verdict]},这次没有执行。")
                elif c.verdict == "error":
                    _tell(env, message_id, said, f"确认单读不了({c.values.get('error')}),这次没有执行;过一会儿再点一次。")
        except Exception as e:  # broad catch on purpose: background thread; tell "not executed" apart from "unknown"
            log.warning("decision card %s handling failed:%s: %s", ask, type(e).__name__, str(e)[:200])
            _tell(env, message_id, said,
                  f"处理时出错({type(e).__name__}),执行没执行不确定;看卡和排期上的结果,⛔ 先别重复确认。" if resumed
                  else f"确认单读不了({type(e).__name__}),这次没有执行;过一会儿再点一次。")
    return _toast("info", f"收到,{'正在处理' if value['choice'] == 'do' else '取消中'}…卡片没变就再点一次"), job
