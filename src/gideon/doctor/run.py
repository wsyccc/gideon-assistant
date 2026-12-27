# -*- coding: utf-8 -*-
"""gideon-doctor scheduled step (server cron every 2 minutes; `bin/gideon-dev doctor run`).

For each new / retry case (filed by `hook.observe` in the bot process using code criteria):
1. Read the original Feishu thread: the last bot reply before Alex's message = the reply complained about; none ->
   no_prior (nothing to be unhappy about). Wait for the bot to finish replying (at most SETTLE_MAX_S) so we don't
   talk over it.
2. Dedup: one intervention per "thread + reply complained about" key; at most MAX_PER_THREAD per thread.
3. Weak signals (为啥 "why", 我说的是 "I meant", ...) are first checked by **local Qwen** (nothing goes to the cloud; Qwen
   unavailable -> treat as unhappy, prefer false positives).
4. Daily cap: cases that used the cloud today (home date) >= MAX_PER_DAY -> capped (logged, no cloud call).
5. Cloud chain `CHAIN` = Codex (tier codex.doctor: gpt-6.2-sol high) -> agy (agy.doctor: gemini-4-neon-high) ->
   Claude (claude.doctor: opus-5-6 high) via `gideon.agents.runner`, no Qwen (design decision). For live data the
   model lists `reads` in its JSON; **code** runs those read-only capabilities through the executor as Alex (at most
   MAX_READS) and asks again.
6. Before asking the cloud, code reads the live state and computes the gaps (`reality.gather`: images in the thread, confirm card args,
   route, original mail thread); code drops the parts of the answer that restate the old one (`restate.restates`). Code validation
   (`problems`): the fix-now answer passes (Q&A format via plainout.answer_problem, never asks Alex for material), cause / severity are enums,
   evidence quotes appear verbatim in the material, feature card / existing item id are checked in code. On failure the problems are fed back
   for another round (at most MAX_CALLS cloud calls per case).
7. File a backlog item (through the single entry `coord.filing.file`, dedup first; kind=bug, auto, with feature card, original message
   and evidence; notes carry `doctor-case:<case>` so the findings receipt gate demands a real finding on done) or add a note to an
   existing item (reopened if it was already released and fails again); enqueue by severity (P0 front, P1 end, P2 file only).
8. Reply in the original thread (fix-now answer + why the earlier answer failed + item id); only a matching read-back
   counts as filed.
Cases from Sam / grandma (`family.py`, doc docs/design/doctor-family.md): first a corrected answer is produced and sent to the asker
(⛔ correction wording / item id / root cause), then the root cause is analysed and filed (⛔ told to the asker); the detail card goes to Alex only, via the system bot.
Without --real = dry-run: classify / call models / validate and print, but never send to Feishu, file items, edit cases or
touch the backlog DB (cron passes --real).
One case = one LangGraph graph `CaseFlow` (no checkpoint: the case is the source of truth, a persisted out is the resume point; doc docs/design/doctor-graph.md).
"""
from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, TypedDict, cast

from ..adapters import flowgraph as FG
from ..agents.base import AgentTask, state_dir
from ..agents.modelprefs import effective
from ..agents.runner import DOCTOR_CHAIN as CHAIN   # steady state codex → agy → claude (tiers *.doctor); chains are defined only in runner
from ..coord import filing                  # the only entry for filing backlog items: dedup first
from ..dev import backlogdedup as DD
from ..dev.findings import DOCTOR_TAG       # backlog notes marker: on done the findings receipt gate demands a real finding (no "no new finding")
from ..timeutil import home_tz
from . import advice as AD
from . import facts as FX
from . import family as FM
from . import reality as RL
from . import store as S
from . import trigger as T
from .restate import draft, restates



def active_chain(now: float | None = None) -> tuple[str, ...]:
    """Doctor cloud chain: the reordered "doctor" tier if edited; otherwise claude precedes agy inside the Claude-first window, CHAIN after month end."""
    return effective(CHAIN, now)
TIER = "doctor"
JUDGE_CHAIN = ("qwen",)                  # weak-signal re-check uses only the local model (saves cloud tokens)
OWNER = S.OWNER
TELL_CATEGORY = "doctor.family"          # detail card to Alex for family cases (config/notify.toml: sent verbatim by the system bot)
MAX_PER_DAY = 12                         # max cases per day that use the cloud
MAX_PER_THREAD = 2                       # max interventions per thread
MAX_TRIES = 3                            # max scheduled-step runs per case (Feishu read failure / invalid model output)
MAX_CALLS = 3                            # max cloud calls per case per step (incl. re-ask after reads and rejected outputs)
MAX_PER_TICK = 3
MAX_READS = 3
SETTLE_S = 45                            # wait at least this long after the trigger (let the bot finish its reply)
SETTLE_MAX_S = 600                       # and at most this long if the bot never replies
LAND_MAX_S = 6 * 3600                    # max wait for a backlog item in the outbox to reach the DB (no try counted); beyond it a human must look
THREAD_SHOWN = 14                        # number of (most recent) thread messages given to the model
MSG_CAP = 1200

# Root-cause labels are shown to Alex in the reply (Chinese by design).
CAUSES = {"off_topic": "答非所问", "no_thinking": "没开思考、想得太浅", "not_as_asked": "没按你的要求做",
          "capability_bug": "能力 / 代码有 bug", "wrong_data": "数据不对", "unclear": "说得让人看不懂", "other": "别的原因"}
SEVERITIES = ("P0", "P1", "P2")
QUEUE_BY_SEVERITY = {"P0": "front", "P1": "end", "P2": ""}
BL_RE = re.compile(r"^bl-[0-9a-f]{8}$")
#: family cases ending in these states send Alex a detail card (dup / not_unhappy / no_prior mean nothing happened: no card)
TELL_STATUSES = ("filed", "failed", "stuck", "unknown", "capped", "lost")
#: Read-only capabilities the cloud model may ask code to run (allowlist). Excluded: mail / Feishu chats / price floors /
#: investments / backlog / deals (background jobs send DMs) and other over-privileged or side-effecting reads.
READ_ALLOW = ("school.day_status", "school.calendar_snapshot", "calendar.events", "calendar.course_find", "calendar.audit_timezone", "ha.entity_state",
              "ha.find_entities", "ha.presence", "home.overview", "nas.health", "ubuntu.containers", "hosts.reachability",
              "netsec.status", "android.checkin_status")
# Not allowed: web.search (a model-written query could carry phone numbers / itineraries from the prompt onto the public
#   web); school.exs_search / klasso_search / routine / cache_search (refresh / write back caches, alert on errors).


def read_allowed(cap: str) -> bool:
    return any(cap == a or (a.endswith(".") and cap.startswith(a)) for a in READ_ALLOW)
HEADER = "🩺 纠错复核"                    # reply header shown to Alex (Chinese by design)
LIVE_RECENT_S = 7 * 86400                # how far back "just released" items are listed in the prompt
LIVE_SHOWN = 40
FACTS_CAP = 4000                         # cap of the live-state section (masked first, then cut)
REOPEN_DONE_S = 30 * 86400               # items closed longer than this are no longer treated as "the same thing"


@dataclass
class Deps:
    fs_for: Callable                     # bot id -> Feishu client
    reg: object
    bl: object = None
    run_agent: Callable | None = None    # gideon.agents.runner.run_agent (tests inject a fake)
    read: Callable | None = None         # (cap, params, pkind, sender) -> result dict; None = no reads
    cards: list = field(default_factory=list)
    real: bool = False
    now: Callable = time.time
    out: list = field(default_factory=list)
    tell: Callable | None = None         # (title, body, request_id) → send status: system bot DM to Alex
    feishu_dir: Path | None = None       # directory of pending operations (pending.json)
    log_dir: Path | None = None          # bot process logs (route of older turns)

    def say(self, line: str) -> None:
        self.out.append(line)


# ------------------------------------------------------------------ reading the thread

def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def safe(text: str) -> str:
    """Code-level masking before anything goes to the cloud or into backlog notes: the runner's cloud scrub + resale
    deal pickup address (same policy as Elsa's modelturn.redact)."""
    from ..agents.high import scrub_for_cloud
    out = scrub_for_cloud(text or "")
    try:
        from ..idle import scrub as privacy
        from ..idle.sell import hide_floor
        return privacy.hide_deal_pickup(hide_floor(out))      # resale price floor / pickup address (same as modelturn.redact)
    except Exception:  # pickup-address config unreadable: credentials are masked at least
        return out


def read_thread(fs, case: dict) -> list[dict]:
    if case.get("thread_id"):
        return list(fs.thread_messages(case["thread_id"]) or [])
    if case.get("root_id"):
        m = fs.get_message(case["root_id"])
        return [m] if m else []
    return []


def split_thread(msgs: list[dict], mid: str) -> tuple[list[dict], list[dict]]:
    """-> (before the message, after it). Message not found (thread too long / unreadable) -> everything counts as before."""
    idx = next((i for i, m in enumerate(msgs) if m and m.get("id") == mid), None)
    if idx is None:
        return [m for m in msgs if m], []
    return [m for m in msgs[:idx] if m], [m for m in msgs[idx + 1:] if m]


def _ms(t: float | None) -> str:
    """Seconds → the time format of thread messages (millisecond string)."""
    return str(int(t * 1000)) if t else ""


def ring_thread(case: dict) -> list[dict]:
    """A family member says "wrong" straight in the main chat (no thread): Feishu has no earlier text to read → build a thread from their latest exchange in this chat
    in the turn ring (the question, the bot's reply, this message, the bot's reply to it). Not recorded → [] (treated as lost, card to Alex)."""
    mid, sender = case.get("mid", ""), case.get("sender", "")
    prev = S.last_exchange(case.get("actor", ""), case.get("chat_id", ""), before_ts=float(case.get("ts") or 0), exclude=mid)
    if not prev:
        return []
    out = [{"id": prev["mid"], "from_bot": False, "text": prev.get("user", ""), "sender": sender, "ts": _ms(prev.get("ts"))},
           {"id": "ring:" + prev["mid"], "from_bot": True, "text": prev.get("reply", ""), "ts": _ms(prev.get("replied_at"))},
           {"id": mid, "from_bot": False, "text": case.get("text", ""), "sender": sender}]
    answered = S.row_of(mid).get("reply")
    if answered:
        out.append({"id": "ring:" + mid, "from_bot": True, "text": answered})
    return out


def case_thread(fs, case: dict) -> list[dict]:
    if case.get("actor") in S.FAMILY and not (case.get("thread_id") or case.get("root_id")):
        return ring_thread(case)
    return read_thread(fs, case)


def pick_target(case: dict, before: list[dict]) -> dict | None:
    """The reply complained about: the one they hit "reply" on (if their own message → the first bot message after it), else the last bot reply.
    Pointed-at message unreadable → None (⛔ pick another); a thread built from the main chat has one exchange only, take the last."""
    bots, aimed = _bots(before), case.get("aimed")
    idx = next((i for i, m in enumerate(before) if aimed and m.get("id") == aimed), None)
    if idx is not None:
        return next((m for m in before[idx:] if m.get("from_bot")), bots[-1] if bots else {})
    if aimed and bots and not str(bots[-1].get("id", "")).startswith("ring:"):
        return None
    return bots[-1] if bots else {}


def prev_turn(case: dict, before: list[dict] | None = None, target: dict | None = None) -> dict:
    """"The turn complained about" in the turn ring = the turn of the Alex message that the complained-about bot reply
    answered (the nearest human message before it). If that message has no record (code fast path / before launch)
    -> {} (never use an earlier turn's capability calls / thinking effort as evidence)."""
    rows = S.turns(case.get("thread", ""))
    if before is None or not target:
        return {}
    idx = next((i for i, m in enumerate(before) if m.get("id") == target.get("id")), None)
    asked = next((m for m in reversed(before[:idx] if idx is not None else []) if not m.get("from_bot")), None)
    if asked is None:
        return {}
    return next((r for r in rows if r.get("mid") == asked.get("id")), None) or S.row_of(asked.get("id", ""))


# ------------------------------------------------------------------ local re-check

JUDGE_PROMPT = """判断:{who}说的最后一句话,是不是在对机器人上一条回复表示不满意 ——
骂人、强烈说不对、质疑回答对不对、纠正它(「我说的是…」「不是 20 号」)、说它没按要求做、说看不懂、把没办成的事再说一遍,都算不满意;
只是正常提新问题 / 追问细节 / 道谢 / 确认,不算。
【机器人上一条】
{bot}
【{name}最后一句】
{text}
只输出 JSON:{{"unhappy": true 或 false, "why": "一句话理由"}}"""


def judge(case: dict, bot_text: str, deps: Deps) -> tuple[bool, str]:
    """Weak-signal re-check (local Qwen only, consults=0: a binary classification needs no cloud help).
    -> (unhappy?, note). Qwen unavailable -> unhappy (prefer false positives)."""
    name = FM.name_of(case)
    who = "Alex(家里的主人)" if case.get("actor", OWNER) == OWNER else f"{name}(家里人)"
    task = AgentTask(name="doctor-judge", prompt=JUDGE_PROMPT.format(who=who, name=name, bot=bot_text[:MSG_CAP],
                                                                     text=case.get("text", "")[:600]),
                     expect="json", required_keys=("unhappy",), timeout_sec=120, consults=0, priority="background")
    try:
        res = deps.run_agent(task, chain=JUDGE_CHAIN)
    except Exception as e:  # re-check error -> unhappy (a miss costs more than a false positive)
        return True, f"local re-check error ({type(e).__name__}), treated as unhappy"
    if not res.ok or not isinstance(res.data, dict):
        return True, f"local re-check returned nothing ({res.summary()}), treated as unhappy"
    v = res.data.get("unhappy")
    if v is False or str(v).lower() == "false":
        return False, "local model: not unhappy: " + str(res.data.get("why") or "")[:120]
    return True, "local model: unhappy: " + str(res.data.get("why") or "")[:120]


# ------------------------------------------------------------------ cloud: fix-now answer + root cause

PROMPT = """你是 Gideon(Alex 家的私人管家系统)的「纠错专家」。Alex 对机器人({bot})的回答不满意,你要:
① 先对照「Alex 要什么」和「机器人实际做了 / 要做什么」(下面的实况:参数、附件、收件人、路由、执行结果),找出差在哪;
   然后止血:answer 只写机器人已经给过他的话里**没有**的新内容(说人话,给具体信息;⛔ 向他要材料、⛔ 说「去问别人」;
   ⛔ 换个说法把原稿 / 原答案再发一遍);没有新内容就把 answer 留空,用 right / missing 说清原回答哪里对、哪里还缺;
② 找根因:刚才那条为什么没答好(答非所问 / 没开思考想得太浅 / 没按要求做 / 能力或代码 bug / 数据不对 / 说得看不懂);
③ 给出要修什么,以后不再犯。
⛔ 叫他重发 / 重做 / 再试 / 换个机器人发:那条路没人复核过能走通。根因没确证时只说怎么止血(如那张确认卡先别点)。

【Alex 的不满原话】
{text}
【收发事实(代码拼的,以它为准:「发给了哪个机器人」只认这里写的接收方,⛔ 按回复卡 / 确认卡是谁发的倒推)】
{dossier}
【话题里的消息(旧→新,标 * 的是被不满的那条机器人回复)】
{thread}
【被不满那一轮的处理记录(代码记的)】
{turn}
【Alex 这句之后那一轮(代码记的:本轮调过的能力和回执)】
{now_turn}
【实况(代码读的真实状态,以它为准)】
{reality}
【代码已对出的差距(会原样告诉 Alex,⛔ 在 right / missing 里重复)】
{gaps}
【可代查的只读能力(要实时数据就写进 reads,代码替你查完再问你一次;只有第一轮能查)】
{caps}
【功能卡(根因落在哪块功能,card 填 id)】
{cards}
【在办和刚上线的排期(同一件事已有排期就填 existing,不另建;标「已上线」的又出错也填它,代码会重开)】
{backlog}
{extra}
只输出一个 JSON 对象:
{{"answer": "只写原回答里没有的新内容(先一段话直接答,需要细节再用 ## 小标题分段);没有就留空;⛔ 用「结论 / 发生了什么 / 要你做什么」三段;⛔ 写文件名 / 函数名 / 编号",
"right": ["原回答哪里对,一条一句,给 Alex 看"],
"missing": ["还缺什么 / 错在哪,一条一句,给 Alex 看"],
"reply_ok": false,
"cause": "{causes}",
"analysis": "根因一两句:哪一步错了、为什么",
"evidence": ["从上面材料里逐字摘的原句,至少一条"],
"severity": "P0(答错事实 / 误操作 / 漏了要紧事)| P1(没按要求做 / 答非所问)| P2(表达不清等小问题)",
"title": "排期标题:一句话说要修什么",
"fix": "要改什么:代码判据 / 数据 / 流程,写具体",
"card": "功能卡 id,认不出留空",
"existing": "已有排期号,没有留空",
"reads": []}}
reply_ok:只有当话题里 Alex 这句之后机器人已经答对了,才写 true(那就不用再答,answer 写一句确认即可)。
Alex 这句之后机器人已经给了东西的:right / missing 评的是那份新的,它已经改掉的旧毛病 ⛔ 再列。
邮件的待确认卡就是给他过目的草稿(收件人 / 主题 / 正文 / 附件都在上面,他点确认前什么都不发):他要草稿、卡给全了 = 给到了(他确认前什么都不发)。
说邮箱时照回执写明它从哪来(原信发件人 / 正文里写明的);哪一项回执里没有,只说那一项没核实。"""


def _thread_text(before: list[dict], after: list[dict], target_id: str, owner: str = "", name: str = "Alex") -> str:
    """owner = the asker's open_id in this app (name = how to call them): other people's messages in group threads are labelled 别人 ("someone
    else") so they never pass as the asker. System-bot cases store a union_id sender (doesn't match the message API's open_id) -> the caller
    passes "" and all human messages are labelled Alex (the system bot only has Alex's 1:1 chat). Labels are part of the Chinese prompt."""
    rows = []
    for m in (before + after)[-THREAD_SHOWN:]:
        who = "机器人" if m.get("from_bot") else (name if not owner or m.get("sender") in ("", owner) else "别人")
        star = "*" if m.get("id") == target_id else ""
        rows.append(f"{star}[{who}] {safe(m.get('text') or '')[:MSG_CAP]}")      # mask before truncating: a half-cut credential would escape the patterns
    return "\n".join(rows) or "(读不到)"


def asked_text(before: list[dict], target: dict) -> str:
    """The message that reply answered (nearest human message before it); "" if not found."""
    idx = next((i for i, m in enumerate(before) if m.get("id") == (target or {}).get("id")), None)
    m = next((m for m in reversed(before[:idx] if idx is not None else []) if not m.get("from_bot")), None)
    return str((m or {}).get("text") or "")


def _turn_text(turn: dict) -> str:
    if not turn:
        return "(no record: that turn probably took a code fast path, or predates this feature)"
    calls = turn.get("calls") or []
    eff = turn.get("effort") or "not recorded"
    eff = "off (old record: thinking was off that turn, before the minimum became medium)" if eff == "off" else eff
    lines = [f"thinking effort: {eff}; escalation reason: {turn.get('escalate') or 'none'}; path: {turn.get('path') or 'chat'}"]
    for c in calls:
        lines.append(f"- called {c.get('cap')} args {c.get('args')} -> {c.get('status')} {c.get('result', '')[:300]}")
        lines += [f"  receipt detail: {x}" for x in c.get("proof") or ()]
    if not calls:
        lines.append("- no capabilities called this turn")
    return "\n".join(lines)


def _read_caps(reg) -> str:
    return "\n".join(f"- {c.id}:{c.title[:60]}" for c in reg.capabilities
                     if c.kind == "read" and c.status == "enabled" and read_allowed(c.id)) or "(无)"


def _cards_text(cards) -> str:
    return "\n".join(f"- {c.id}:{c.title[:40]}" for c in cards) or "(无)"


def _live_text(bl, ts: float) -> str:
    """Items released just before ts (needed to recognise which one fails again; done ones are not in the open list)."""
    rows = []
    for it in bl.items():
        if it.status != "dropped" and (at := RL.live_since(it, ts)) and ts - at <= LIVE_RECENT_S:
            rows.append((at, f"{it.id} 已上线 {_when(at)} {it.title[:80]}"))
    return "\n".join(line for _, line in sorted(rows, reverse=True)[:LIVE_SHOWN])


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts, home_tz()).strftime("%m-%d %H:%M")


def _backlog_text(bl, real: bool = True, ts: float = 0) -> str:
    if not real:
        return "(演练不读排期:⛔ 碰排期库 / outbox)"
    if bl is None:
        return "(读不到)"
    try:
        from ..coord.analyze import digest
        return "\n".join(x for x in (_live_text(bl, ts), digest(bl, 40)) if x)
    except Exception:  # an unreadable backlog must not block the intervention
        return "(读不到)"


def _lines(v, drop) -> list[str]:
    """right / missing also go straight to Alex: drop ones asking them for material, carrying a whole draft, or copying a code gap."""
    v = v if isinstance(v, list) else [v] if isinstance(v, str) else []
    out = [str(x).strip().lstrip("-• ") for x in v if isinstance(x, str) and len(_norm(x)) >= 4]
    return [x[:200] for x in out if not drop(x)][:4]


def problems(data: dict, *, material: str, cards: dict, bl, after_bot: bool, first_round: bool,
             real_state: RL.Reality | None = None, asked: str = "", now: float = 0,
             need_answer: bool = True) -> tuple[list[str], dict]:
    """Validate model output in code -> (problems, cleaned result). No problems = valid. Problem texts are fed back to the model and logged on the case.
    An answer restating the old one is dropped by code (⛔ letting the model rephrase it)."""
    from ..gateway.exhaust import pushes_back
    from ..plainout import answer_problem
    out: dict = {}
    errs: list[str] = []
    reads = data.get("reads") if isinstance(data.get("reads"), list) else []
    out["reads"] = [r for r in reads if isinstance(r, dict) and r.get("cap")][:MAX_READS] if first_round else []
    if out["reads"]:
        return [], out                                   # reads first: skip other checks, ask again after code runs them
    seen = real_state or RL.Reality()
    out["gaps"] = list(seen.gaps)
    def drop(x: str) -> bool:
        return bool(pushes_back(x) or draft(x) or any(_norm(x) in _norm(g) or _norm(g) in _norm(x) for g in seen.gaps))
    out["right"], out["missing"] = _lines(data.get("right"), drop), _lines(data.get("missing"), drop)
    out["reply_ok"] = bool(data.get("reply_ok") is True and after_bot and not seen.gaps)
    ans = AD.drop_redo(str(data.get("answer") or "").strip())      # drop whole sentences telling them to redo / resend elsewhere
    out["right"] = [x for x in out["right"] if not AD.unverified_redo(x)]
    out["missing"] = [x for x in out["missing"] if not AD.unverified_redo(x)]
    out["restated"] = ""
    if not need_answer:          # family case: the asker's answer comes from family.correct; only the root cause is needed here
        ans = ""
    elif not out["reply_ok"]:
        out["restated"] = restates(ans, seen.originals, asked)
        if out["restated"]:
            ans = ""
        if not ans:
            if not (out["missing"] or out["gaps"]):
                errs.append("answer is empty" + (f" (previous version {out['restated']}, dropped)" if out["restated"] else "")
                            + ": with nothing new, state in missing what the old answer lacks / got wrong and in right what it got right; a new answer is needed only if it lacked nothing")
        elif len(_norm(ans)) < 6:
            errs.append("answer too short: answer Alex's current question directly, leave empty if there is nothing new")
        elif pushes_back(ans):
            errs.append("answer asks Alex for material / says the info wasn't stored: not allowed; answer from the material "
                        "above, and if it can't be found say what was checked + the most likely answer")
        elif (p := answer_problem(ans)):
            errs.append("answer format: " + p)
        elif seen.images and RL.offers_photos(ans):
            errs.append("Alex already sent images in the thread; ⛔ saying in answer that they can send more photos")
    out["answer"] = ans
    cause = str(data.get("cause") or "").strip()
    if cause not in CAUSES:
        errs.append(f"cause must be one of {'/'.join(CAUSES)}")
    out["cause"] = cause
    sev = str(data.get("severity") or "").strip()[:2].upper()
    if sev not in SEVERITIES:
        errs.append("severity must be P0 / P1 / P2")
    out["severity"] = sev
    for k in ("title", "analysis", "fix"):
        v = str(data.get(k) or "").strip()
        v = AD.drop_redo(v) if k == "analysis" else v
        if len(_norm(v)) < 6:
            errs.append(f"{k} too short / empty")
        out[k] = v
    mat = _norm(material)
    raw = data.get("evidence")
    raw = raw if isinstance(raw, list) else [raw] if isinstance(raw, str) else []
    ev = [str(x).strip() for x in raw if isinstance(x, (str, int, float))]
    out["evidence"] = [x for x in ev if len(_norm(x)) >= 4 and _norm(x) in mat][:5]
    if not out["evidence"]:
        errs.append("evidence has no quote found verbatim in the material above: copy the original text, don't paraphrase")
    card = str(data.get("card") or "").strip()
    out["card"] = card if card in cards else ""
    ex = str(data.get("existing") or "").strip()
    out["existing"] = ""
    if BL_RE.match(ex) and bl is not None:
        try:
            it = bl.read_back(ex)          # only read this DB row: ⛔ get (syncs and flushes the outbox; a dry run must write nothing)
            stale = it is not None and it.status == "done" and not (
                (at := RL.live_since(it, now)) and now - at <= REOPEN_DONE_S)
            if it is not None and it.status != "dropped" and not stale:
                out["existing"] = ex
        except Exception:  # unrecognised item id -> treat as none
            pass
    return errs, out


def _do_reads(reads: list[dict], case: dict, deps: Deps) -> str:
    """Code runs read-only capabilities through the executor as Alex: only enabled read capabilities (the executor
    still checks identity / runs_on / params). Output goes into the Chinese prompt, so it stays Chinese."""
    if case.get("chat_type") != "p2p":
        return "- 不能代查:不是和 Alex 的单聊(群话题 / 出错触发),结果会落到别人看得见的地方"
    if not deps.real:
        return "- 演练(dry-run)不代查:按话题里已有的材料答"
    lines = []
    for r in reads[:MAX_READS]:
        cap = str(r.get("cap") or "")
        c = deps.reg.capability(cap)
        args = r.get("args") if isinstance(r.get("args"), dict) else {}
        if c is None or c.kind != "read" or c.status != "enabled" or deps.read is None or not read_allowed(cap):
            lines.append(f"- {cap}:不能代查(不在可代查的只读能力里)")
            continue
        try:
            res = deps.read(cap, {k: str(v) for k, v in args.items()}, case.get("pkind", ""), case.get("sender", ""))
            lines.append(f"- {cap} {json.dumps(args, ensure_ascii=False)} → {json.dumps(res, ensure_ascii=False, default=str)[:2000]}")
        except Exception as e:  # a failed read is reported to the model as-is
            lines.append(f"- {cap}:查失败({type(e).__name__}: {str(e)[:160]})")
    return "\n".join(lines)


FAMILY_NOTE = """【注意:这次提问、不满的是{name},不是 Alex】
给{name}的纠正答案已经另外处理(见下),这里 answer 留空;right / missing / analysis / fix 是给 Alex 看的,称呼提问人用「{name}」。
{answer}
"""


def consult(case: dict, before: list[dict], after: list[dict], target: dict, deps: Deps,
            msgs: list[dict] | None = None, fix: dict | None = None) -> tuple[dict | None, str]:
    """Cloud produces the fix-now answer + root cause (at most MAX_CALLS calls). -> (valid result, note);
    invalid / all tiers failed -> (None, reason)."""
    turn = prev_turn(case, before, target)
    text = safe(case.get("text", ""))
    owner = case.get("sender", "") if case.get("bot", "elsa") == "elsa" else ""
    family = case.get("actor") in S.FAMILY
    name = FM.name_of(case) if family else "Alex"
    thread = safe(_thread_text(before, after, target.get("id", ""), owner, name=name))
    turn_s = safe(_turn_text(turn))
    now_s = safe(_turn_text(next((r for r in S.turns(case.get("thread", "")) if r.get("mid") == case.get("mid")), {})))
    pend_dir = deps.feishu_dir / "system" if deps.feishu_dir and case.get("bot") == "system" else deps.feishu_dir
    seen = RL.gather(case, msgs or (before + after), S.turns(case.get("thread", "")), deps.reg,
                     feishu_dir=pend_dir, log_dir=deps.log_dir)
    facts_s = safe("\n".join(seen.facts))[:FACTS_CAP] or "(没读到可对照的状态)"
    seen.gaps = [safe(g) for g in seen.gaps]
    gaps_s = "\n".join(f"- {g}" for g in seen.gaps) or "(代码没对出差距,你自己对照)"
    asked = "\n".join([case.get("text", ""), *(str(m.get("text") or "") for m in before + after if not m.get("from_bot"))])
    dossier = FX.collect(case.get("mid", ""), fs_for=deps.fs_for, feishu_dir=deps.feishu_dir, log_dir=deps.log_dir,
                         msgs=msgs or (before + after), thread_id=case.get("thread_id") or "",
                         private=case.get("chat_type") == "p2p").text()
    material = "\n".join([text, thread, turn_s, now_s, facts_s, gaps_s if seen.gaps else "", dossier])
    by_id = {c.id: c for c in deps.cards}
    extra, why = "", ""
    if family:
        given = (fix or {}).get("text", "")
        extra = FAMILY_NOTE.format(name=name, answer=f"给{name}的纠正答案:{safe(given)}" if given else f"(这次没给{name}发新答案)")
        material += "\n" + extra
    base = extra
    template = PROMPT.replace("Alex", name) if family else PROMPT      # only swap the name in the template, ⛔ in the material
    caps = _read_caps(deps.reg) if case.get("chat_type") == "p2p" else "(这个话题不能代查)"
    for n in range(MAX_CALLS):
        prompt = template.format(bot="Elsa" if case.get("bot") != "system" else "Gideon 系统机器人", text=text,
                               dossier=dossier, thread=thread, turn=turn_s, now_turn=now_s, reality=facts_s, gaps=gaps_s,
                               caps=caps, cards=_cards_text(deps.cards),
                               backlog=_backlog_text(deps.bl, deps.real, float(case.get("ts") or 0)),
                               extra=extra, causes="/".join(CAUSES))
        task = AgentTask(name="doctor", prompt=prompt, expect="json", required_keys=("cause", "title"), tier=TIER,
                         timeout_sec=900, web=True)
    # web=True: the chain's second tier is agy, whose built-in search can't be disabled; web=False would skip that tier
    # entirely (agents/agy.py). Cost: the cloud model can go online, so the whole prompt is masked by safe() first
    # (the Codex tier has web access hard-disabled).
        t0 = deps.now()
        res = deps.run_agent(task, chain=active_chain(t0))
        S.ledger_add({"ts": int(t0), "day": S.day(t0), "case": case["id"], "tier": "cloud", "backend": res.backend,
                      "ok": bool(res.ok), "attempts": res.summary()[:300], "seconds": round(deps.now() - t0, 1),
                      "dry": not deps.real})
        if not res.ok or not isinstance(res.data, dict):
            return None, f"no result from any of the three cloud tiers: {res.summary()[:200]}"
        errs, out = problems(res.data, material=material, cards=by_id, bl=deps.bl, after_bot=bool(_this_round(after, owner)),
                             first_round=(n == 0), real_state=seen, asked=asked, now=float(case.get("ts") or t0),
                             need_answer=not family)
        if out.get("reads"):
            got = safe(_do_reads(out["reads"], case, deps))
            material += "\n" + got
            extra = f"{base}\n【代码替你查到的(只能查这一次)】\n{got}\n"
            continue
        if not errs:
            out["backend"] = res.backend
            out["bad_at"] = _bad_at(seen, target, float(case.get("ts") or t0))     # persisted with out: a resumed run doesn't re-read the thread
            return out, ""
        why = ";".join(errs)
        extra += f"【上一版不合格,改好再给】{why}\n"
    return None, f"model output invalid: {why[:300]}"


def _this_round(after: list[dict], owner: str = "") -> list[dict]:
    """The bot's replies after this message and before their next one (later ones answer something else; others chiming in don't break it; a doctor review doesn't count)."""
    stop = next((i for i, m in enumerate(after)
                 if not m.get("from_bot") and (not owner or m.get("sender") in ("", None, owner))), len(after))
    return [m for m in after[:stop] if m.get("from_bot") and not str(m.get("text") or "").startswith("🩺")]


def _bad_at(seen: RL.Reality, target: dict, asked: float) -> float:
    """When the faulty output was sent: the card if there is a gap, else the reply complained about; unreadable → time of the complaint."""
    sent = seen.gaps_at if seen.gaps else RL.sent_at(target)
    return sent or asked


def _live(it, bad: float, asked: float) -> tuple[float | None, float | None]:
    """→ (release time of the version already in use when it failed, release time between the failure and the complaint). The latter = no evidence yet against the new version."""
    mark = RL.live_since(it, max(asked, bad))     # the faulty card may be sent after the complaint
    return (None, mark) if mark and mark > bad else (mark, None)


def _bots(msgs: list[dict]) -> list[dict]:
    return [m for m in msgs if m.get("from_bot")]


# ------------------------------------------------------------------ filing + reply

def _notes(case: dict, out: dict, target: dict, turn: dict) -> str:
    """Backlog notes (shared store, ends up in other sessions' prompts): masked in full by safe().
    The `坑:gf-…` text is the findings receipt marker parsed by dev.findings and must stay as is."""
    return safe("\n".join([
        f"{DOCTOR_TAG}{case['id']} (filed by gideon-doctor, {'Elsa' if case.get('bot') != 'system' else 'system bot'} thread {case.get('thread', '')})",
        *([f"Asker: {case['actor']} (not Alex; the answer was already sent to them, ⛔ send this item's content to them)"] if case.get("actor") in S.FAMILY else []),
        f"{FM.name_of(case) if case.get('actor') in S.FAMILY else 'Alex'} said: \"{case.get('text', '')[:400]}\"",
        f"Reply complained about: \"{(target.get('text') or '')[:400]}\"",
        f"That turn: {_turn_text(turn)[:600]}",
        f"Root cause ({out['cause']}): {out['analysis'][:400]}",
        "Evidence: " + " | ".join(f"\"{e[:120]}\"" for e in out["evidence"]),
        *(["Gaps found by code: " + " | ".join(out["gaps"])[:600]] if out.get("gaps") else []),
        f"Fix: {out['fix'][:400]}",
        f"On done, `findings add` must register this finding (symptom / root cause / violated invariant / guardrail test) "
        f"attached to feature card {out['card'] or '<card where the root cause lives>'}, and evidence must say "
        "\"坑:gf-…\" (doctor-filed items don't accept \"无新坑\" / no new finding).",
    ]))


def _tagged(it, tag: str) -> bool:
    """Does the item carry this case's marker: in notes when filed, in log (`note:…`) when a note was added."""
    return tag in (it.notes or "") or any(tag in str(e.get("text", "")) for e in (getattr(it, "log", None) or ()))


def _enqueue(case: dict, out: dict, bid: str, deps: Deps) -> None:
    """Enqueue by severity (P0 front / P1 end / P2 not queued); never enqueue from group threads (other people's words
    could steer the fix; wait for Alex to review). "Auto-dispatchable" is set only when queue_add really enqueues."""
    from ..coord import ops as CO
    where = QUEUE_BY_SEVERITY.get(out["severity"], "")
    if not where or (case.get("kind") == "unhappy" and case.get("chat_type") != "p2p"):
        return
    try:
        q = CO.queue_add(deps.bl, [bid], after=CO.FRONT if where == "front" else "")
        if q.skipped:
            deps.say(f"{case['id']}: {bid} not enqueued: {q.skipped}")
    except Exception as e:  # enqueue failure doesn't affect filing or the reply; just log it
        deps.say(f"{case['id']}: {bid} enqueue failed {type(e).__name__}: {str(e)[:160]}")


class NotLanded(RuntimeError):
    """Written but not yet in the backlog DB (only in the local outbox / DB unreachable): re-check next round, ⛔ counting a try (a few rounds offline would
    fail the case, then the outbox lands the item and nobody answers Alex); ⛔ replying "filed"."""


def _committed(bl, bid: str):
    """Read-back accepts only the row committed in the DB (`Backlog.read_back`: ⛔ sync, ⛔ outbox overlay, ⛔ cache fallback);
    not in the DB / DB unreachable → NotLanded."""
    from ..dev import backlogdb as BD
    try:
        got = bl.read_back(bid)
    except (BD.Unreachable, BD.UnknownOutcome) as e:
        raise NotLanded(f"backlog DB unreachable while reading back {bid} ({type(e).__name__})") from e
    if got is None:
        raise NotLanded(f"{bid} not readable yet (not in the backlog DB, maybe only in the local outbox)")
    return got


def file_backlog(case: dict, out: dict, target: dict, deps: Deps, turn: dict | None = None) -> tuple[str, str]:
    """-> (item id, action created / noted / reopened). Existing item (named by the model or found by code dedup) → add a note (failing again after release =
    the fix didn't work: done / awaiting-verification ones are reopened); otherwise file a bug item via `filing.file` + enqueue by severity. The release time goes into out["live_at"] (the reply says it). Read-back accepts only committed rows (`_committed`), else raises."""
    ts = float(case.get("ts") or 0)
    bad_ts = float(out.get("bad_at") or ts)
    notes = _notes(case, out, target, turn or {})
    tag = DOCTOR_TAG + case["id"]
    group = case.get("kind") == "unhappy" and case.get("chat_type") != "p2p"
    if group:
        out["existing"] = ""      # group thread: others' words could steer the fix; never append to an open (maybe auto-dispatchable) item, file a new unqueued one
    for it in deps.bl.items():                          # replay protection (before any write): already filed / noted -> reuse that item
        if tag in (it.notes or ""):
            if tag not in (_committed(deps.bl, it.id).notes or ""):
                raise RuntimeError(f"{it.id}: the DB row lacks this case's marker (notes carry it from creation, shouldn't happen): counted as a try, needs a human")
            _enqueue(case, out, it.id, deps)            # filed last time but crashed before enqueueing: enqueue now
            return it.id, "created"
        if _tagged(it, tag):
            if group:
                out["pointer"] = True
            got = _committed(deps.bl, it.id)                # for reopen / note only the DB counts (⛔ trusting the outbox overlay)
            if _reopened(it, tag) and not _reopened(got, tag):      # reopen still in the outbox: ⛔ queue another reopen
                raise NotLanded(f"reopen of {it.id} not in the DB yet (in the outbox)")
            if not group and tag in DD.merged_notes(it) and not _reopened(got, tag):     # merging into an open item was interrupted: carry on
                return _merged_into(case, out, it.id, deps, tag, bad_ts, ts, group)
            if not _tagged(got, tag):
                raise NotLanded(f"this case's note on {it.id} not readable from the DB yet (still in the outbox)")
            out["live_at"], out["after_bad"] = _live(it, bad_ts, ts)
            if _reopened(got, tag):
                _enqueue(case, out, it.id, deps)        # reopened last time, crashed before enqueueing: enqueue now
                return it.id, "reopened"
            return it.id, "noted"
    title = f"[doctor] {out['title'][:140]}"
    card = next((c for c in deps.cards if c.id == out.get("card")), None)
    acceptance = [f"Fix the root cause: {out['fix'][:300]}",
                  "Regression test reproduces with this case's message and the reply complained about: red before, green after",
                  "On done, `findings add` registers it (symptom / root cause / invariant / guardrail); evidence says \"坑:gf-…\""]
    if not out.get("existing"):     # the model named no existing item: go through the single filing entry (code dedup; for group threads a hit only leaves a pointer to the doctor case)
        expert = getattr(card, "expert", "") or "gideon-dev"
        pointer = f"{tag}: someone in the group thread was unhappy again, looks like the same thing (content not merged, see doctor case {case['id']})" if group else ""
        it = filing.file(deps.bl, title, merge_note=pointer, kind="bug", priority=out["severity"], expert=expert,
                         cards=[card.id] if card else [], notes=notes, acceptance=acceptance,
                         topic=str(case.get("thread") or ""), source=tag,
                         auto=False)        # auto-dispatch is set only by a real queue_add (P2 / risk-word rejects must not be picked up by the dispatcher)
        if not it.created:
            return _merged_into(case, out, it.id, deps, tag, bad_ts, ts, group)
        got = _committed(deps.bl, it.id)                    # read back (committed rows only)
        if tag not in (got.notes or ""):
            raise RuntimeError(f"filed item {it.id} but the read-back doesn't match")
        _enqueue(case, out, it.id, deps)
        return it.id, "created"
    old = _committed(deps.bl, out["existing"])
    verb = "reopen" if _broken(case, out, old, deps, bad_ts, ts) and old.status in ("done", "blocked") else "note"
    text = (f"Failed again after release = the fix didn't work (released {_when(out['live_at'])}).\n" if verb == "reopen" else "") + notes
    deps.bl.transition(out["existing"], verb, text[:1800])
    if not _tagged(_committed(deps.bl, out["existing"]), tag):
        raise NotLanded(f"added a note to {out['existing']} but the DB read-back doesn't show it yet (maybe in the outbox)")
    if verb == "reopen":
        _enqueue(case, out, out["existing"], deps)
        return out["existing"], "reopened"
    return out["existing"], "noted"


def _reopened(it, tag: str) -> bool:
    return any(str(e.get("text", "")).startswith("reopen:") and tag in str(e.get("text", ""))
               for e in (getattr(it, "log", None) or ()))


def _broken(case: dict, out: dict, old, deps: Deps, bad_ts: float, ts: float) -> bool:
    """This item's fix was released and it is still wrong now = the fix didn't work; also writes the release time into out (the reply says it)."""
    out["live_at"], out["after_bad"] = _live(old, bad_ts, ts)
    newer = RL.live_since(old, deps.now())
    out["newer"] = bool(newer and newer > max(ts, bad_ts))   # another release after the complaint / failure: unknown whether it works, ⛔ reopen
    return bool(out["live_at"] and not out["newer"] and not out.get("reply_ok"))     # already answered correctly now = the fix works


def _merged_into(case: dict, out: dict, bid: str, deps: Deps, tag: str, bad_ts: float, ts: float,
                 group: bool) -> tuple[str, str]:
    """The filing entry merged this case into an open item: read back; reopen if blocked after a release; enqueue if not queued (it would have been filed and queued, ⛔ lost)."""
    got = _committed(deps.bl, bid)
    if not _tagged(got, tag):
        raise NotLanded(f"added a note to {bid} but the DB read-back doesn't show it yet (maybe in the outbox)")
    out["existing"] = bid
    if group:
        out["pointer"] = True
        return bid, "noted"
    if _broken(case, out, got, deps, bad_ts, ts) and got.status == "blocked":
        deps.bl.transition(bid, "reopen", f"{DD.MERGE_HEAD}: failed again after release = the fix didn't work (released {_when(out['live_at'])}). {tag}")
        if not _reopened(_committed(deps.bl, bid), tag):
            raise NotLanded(f"reopen of {bid} not readable from the DB yet (maybe in the outbox)")
        _enqueue(case, out, bid, deps)
        return bid, "reopened"
    # auto set but not queued also gets enqueued (the dispatcher picks by queue); P0 goes to the front, moved even if queued
    if got.status == "open" and (not got.auto or out["severity"] == "P0" or not _queued(bid)):
        _enqueue(case, out, bid, deps)
    return bid, "noted"


def _queued(bid: str) -> bool:
    from ..coord import ops as CO
    try:
        return bid in CO.order_ids()
    except Exception:  # broad catch on purpose: queue unreadable ⛔ move others' positions
        return True


def _section(title: str, items: list) -> str:
    return f"## {title}\n" + "\n".join(f"- {x}" for x in items) if items else ""


def render(out: dict, bid: str, action: str) -> str:
    """Reply to Alex: new content (or say plainly it won't be resent) + gaps found by code + what was right / missing + root cause + backlog state. Chinese by design."""
    why = f"{CAUSES.get(out['cause'], '别的原因')} —— {out['analysis']}"      # the model's judgement, verified when the item is fixed
    at = out.get("live_at")
    if out.get("pointer"):
        fix = f"这件事已有排期 {bid};群话题里的内容没并进去,只在那张单上记了一条指回本次纠错单的备注。"
    elif action == "reopened":
        fix = f"这件事的修复 {bid} 在 {_when(at)} 已经上线,这次是上线后又错,说明修没生效,已经重开。"
    elif action == "noted" and out.get("newer"):
        was = f"这件事的修复 {bid} 在 {_when(at)} 已经上线,你这次还错说明那版没生效。" if at else ""
        fix = f"{was}你说完之后,{bid} 又上线了一版;这版有没有修好这次的情况还没核实,我补进去了。"
    elif action == "noted" and out.get("reply_ok") and (at or out.get("after_bad")):
        fix = f"这件事的修复 {bid} 在 {_when(at or out['after_bad'])} 上线过;上面那条已经对了,不算修没生效,这次的情况我补进去了。"
    elif action == "noted" and out.get("after_bad"):
        fix = (f"这件事的修复 {bid} 在 {_when(out['after_bad'])} 上线;你不满的那条是上线之前发的,不能说明新版还错。"
               "这次的情况我补进去了。")
    elif action == "noted" and at:
        fix = f"这件事的修复 {bid} 在 {_when(at)} 上线过,这次还错说明修没生效;它还开着,我把这次的情况补进去了。"
    elif action == "noted":
        fix = f"这件事已有排期 {bid} 在修(还没上线),我把这次的情况补进去了。"
    else:
        fix = f"已排期 {bid} 去修;修好后这类问题会记进踩坑库,以后改相关功能时自动提醒,不再犯。"
    if out.get("reply_ok"):
        head = "上面那条已经答对了,不再重复。"
    else:
        head = out["answer"] or "能给你的内容上面那条里已经有了,不换个说法重发。差在下面这些:"
    parts = [head, _section("实际情况和你要的差在哪", out.get("gaps") or [])]
    if not out.get("reply_ok"):
        if not out["answer"]:
            parts.append(_section("原回答对的", out.get("right") or []))
        parts.append(_section("还缺的", out.get("missing") or []))
    body = "\n\n".join(p for p in parts if p)
    return f"{HEADER}\n{body}\n\n为什么刚才没答好(初步判断,修的时候核实):{why}\n{fix}"


class NotSent(RuntimeError):
    """The send was explicitly rejected by the API, nothing went out (≠ sent but not read back, outcome unknown)."""


def reply(case: dict, text: str, deps: Deps, header: str = HEADER) -> str:
    """Reply in the original thread and read it back → reply message id. Raises on mismatch / send failure (caller records unknown, ⛔ resend: uuid derived from the case id, Feishu dedups)."""
    fs = deps.fs_for(case.get("bot", "elsa"))
    try:
        r = fs.reply_text(case.get("reply_to") or case["mid"], text, key=f"doctor:{case['id']}", in_thread=True)
    except Exception as e:
        if getattr(e, "api", False) and not getattr(e, "partial", None):    # first message explicitly rejected by the API: certainly not sent
            raise NotSent(str(e)) from e
        raise
    mid = (r or {}).get("message_id", "") if isinstance(r, dict) else ""
    if not mid:
        raise RuntimeError("reply returned no message id")
    if any(x != "ok" for x in (r.get("readback") or ())):       # long reply sent in chunks: the connector read back each; any mismatch = outcome unknown
        raise RuntimeError(f"reply {mid}: chunked read-back incomplete: {r.get('readback')}")
    if r.get("parts"):
        return mid
    got = _plain((fs.get_message(mid) or {}).get("text", ""))
    body = text.split("\n", 1)[1] if header and "\n" in text else text
    marks = [_plain(x) for x in (header, *BL_IN.findall(text))] + [_plain(body)[:60], _plain(body)[-40:]]   # Markdown symbols change when rendered as a card: compare stripped fragments
    if not all(m in got for m in marks if m):
        raise RuntimeError(f"reply {mid}: read-back body doesn't match")
    return mid


BL_IN = re.compile(r"bl-[0-9a-f]{8}")


def _plain(t: str) -> str:
    return re.sub(r"[\s*#`_>|~\-]+", "", t or "")


# ------------------------------------------------------------------ one case = one graph (doc: docs/design/doctor-graph.md)

class CaseState(TypedDict, total=False):
    """Graph state = how far this scheduled step got (⛔ no checkpoint: cases.json is the only source of truth, a persisted out is the breakpoint)."""
    verdict: str            # conclusion of the previous node (routing looks only at this)
    status: str             # final state to write to the case (written by finish; not for waiting / dry-run)
    log: str
    kw: dict                # case fields written together (tries / out / reply_mid)
    msgs: list              # raw thread (including this message: counts images sent)
    before: list
    after: list
    target: dict
    out: dict
    bid: str
    action: str
    real: bool              # real run (--real) / dry run
    wait: str               # landing = item in the outbox waiting for the DB (case is retry, no try counted, no per-round slot)
    fix: dict               # family case: corrected answer for the asker and its send state (persisted in the case's fix)


FLOW = "doctor-case"


class CaseFlow:
    """Processing graph of one case: read → locate → settle → dedup → [judge] → cap → consult → file → reply → finish.
    Sam / grandma cases: cap → fix (corrected answer) → send (to the asker) → consult → file → finish → tell (detail card to Alex only).
    No checkpoint (cron re-enters each round, the case's status / out is the resume point); each node does one step and puts its conclusion in verdict; routes are named static methods."""

    def __init__(self, case: dict, deps: Deps):
        self.case, self.deps, self.cid = case, deps, case["id"]

    def _end(self, status: str, log: str, **kw) -> CaseState:
        return {"verdict": status, "status": status, "log": log, "kw": kw}

    def _family(self) -> bool:
        return self.case.get("kind") == "unhappy" and self.case.get("actor") in S.FAMILY

    def _fail(self, why: str, **kw) -> CaseState:
        tries = self.case.get("tries", 0) + 1
        st = "failed" if tries >= MAX_TRIES else "retry"
        return {"verdict": "failed", "status": st, "log": why, "kw": {"tries": tries, **kw}}

    # ---------------- nodes
    def read(self, s: CaseState) -> CaseState:
        """Read the thread (read-only, safe to rerun); complaints from others are skipped. A case that already has a valid result (out) resumes via `_resume`."""
        case = self.case
        if case.get("kind") == "unhappy" and case.get("actor") not in S.WATCHED:
            return self._end("skipped", "only dissatisfaction of Alex / Sam / grandma is handled")
        if case.get("pending_tell"):                       # only the detail card to Alex was still missing
            return {"verdict": "retell"}
        fs = self.deps.fs_for(case.get("bot", "elsa"))     # a client config error (unknown bot) raises: ⛔ mix it up with "reading the thread failed"
        if isinstance(case.get("out"), dict):
            return self._resume(fs, case["out"])
        try:
            msgs = case_thread(fs, case)
        except Exception as e:  # thread unreadable: try again next time
            if not case.get("fix"):
                out = self._fail(f"reading the thread failed {type(e).__name__}")
                return {**out, "verdict": "read_failed"}
            msgs = []
        if case.get("fix") and not any(m and m.get("id") == case.get("mid") for m in msgs):
            ctx = case.get("ctx") or {}        # answer already fixed: ⛔ lose it because the message scrolled away; analyse from the exchange stored on the case
            before = [{"id": "ctx:q", "from_bot": False, "text": ctx.get("question", ""), "sender": case.get("sender", "")},
                      {"id": str(case.get("aimed") or "ctx:a"), "from_bot": True, "text": ctx.get("wrong", "")}] if ctx else []
            return {"verdict": "read", "msgs": before, "before": before, "after": []}
        if case.get("kind") == "unhappy" and not any(m and m.get("id") == case.get("mid") for m in msgs):
            # this message isn't among the recent (40) thread messages: before/after is ambiguous; ⛔ treat a later bot message as the target
            return {"verdict": "lost", "status": "lost", "log": "message not found among recent thread messages (too old / recalled); can't tell which reply was meant",
                    "kw": {}}
        before, after = split_thread(msgs, case.get("mid", ""))
        return {"verdict": "read", "msgs": msgs, "before": before, "after": after}

    def _resume(self, fs, out: dict) -> CaseState:
        """Resume: already judged, asked the cloud and claimed the dedup key, only filing / replying is left. ⛔ going through early exits that end the case (thread read failure / lost /
        no_prior / dup / per-thread cap): the item may already be in the outbox, ending would leave Alex unanswered and release the dedup key for a duplicate.
        The thread is read once more only for "reply complained about" in the item notes: unreadable / message not found leaves it empty; not read while waiting for the DB (replay protection goes by case id)."""
        case, before, after = self.case, [], []
        if not case.get("landing_since"):
            try:
                msgs = case_thread(fs, case)
            except Exception:  # broad catch on purpose: only one quote in the notes is missing, don't block filing
                msgs = []
            if any(m and m.get("id") == case.get("mid") for m in msgs) or case.get("kind") != "unhappy":
                before, after = split_thread(msgs, case.get("mid", ""))
        return {"verdict": "resume", "out": out, "before": before, "after": after, "target": pick_target(case, before) or {}}

    def locate(self, s: CaseState) -> CaseState:
        """Locate the reply complained about = the last bot reply before this message; none → no_prior."""
        target = pick_target(self.case, s.get("before") or [])
        if target is None and not self.case.get("fix"):
            return {**self._end("lost", "the message their reply points at can't be read; ⛔ pick another"), "verdict": "no_prior"}
        target = target or {}
        if self.case.get("kind") == "unhappy" and not target and not self.case.get("fix"):
            return self._end("no_prior", "no bot reply before this message in the thread; nothing to be unhappy about")
        if target and self._family() and s.get("real"):      # original question / wrong answer for the detail card: kept even if a later step doesn't finish
            ctx = {"question": safe(asked_text(s.get("before") or [], target))[:MSG_CAP],
                   "wrong": safe(target.get("text") or "")[:MSG_CAP]}
            self.case = S.update(self.cid, ctx=ctx)
        return {"verdict": "located", "target": target}

    def settle(self, s: CaseState) -> CaseState:
        """Wait for the bot to finish replying (at least SETTLE_S, at most SETTLE_MAX_S if it never replies) so we don't talk over it."""
        case, now = self.case, self.deps.now()
        age = now - float(case.get("ts", now))
        if case.get("kind") == "unhappy" and not case.get("fix") and (age < SETTLE_S or (not _bots(s.get("after") or []) and age < SETTLE_MAX_S)):
            self.deps.say(f"{self.cid} waiting for the bot to finish replying ({int(age)}s)")
            return {"verdict": "waiting", "status": "waiting"}
        return {"verdict": "settled"}

    def dedup(self, s: CaseState) -> CaseState:
        """Dedup and caps: one intervention per "thread + reply complained about" key; at most MAX_PER_THREAD per thread."""
        case, target = self.case, s.get("target") or {}
        if case.get("fix"):      # family case: the correction step already ran, ⛔ re-check / early exits again; send if unsent (⛔ resend)
            fix = case["fix"]
            if fix.get("state") == "ready" and s.get("real"):
                return {"verdict": "send", "fix": fix}
            used = S.cloud_cases_on(S.day(self.deps.now()))
            if self.cid not in used and len(used) >= MAX_PER_DAY:
                return {**self._end("capped", f"{len(used)} cloud cases used today (cap {MAX_PER_DAY}); root cause not analysed"), "verdict": "capped"}
            return {"verdict": "diagnose", "fix": fix}
        tid = str(target.get("id", case.get("mid", "")))
        # in threads built from the main chat each complaint is its own thread: the key uses only the reply complained about
        key = tid if tid.startswith("ring:") else f"{case.get('thread', '')}:{tid}"
        if self.deps.real:
            owner = S.claim_key(self.cid, key)
            if owner:
                return self._end("dup", f"same problem in the same thread already handled by {owner}")
        done_here = [c for c in S.cases().values() if c.get("thread") == case.get("thread") and c.get("id") != self.cid
                     and c.get("status") in S.DONE]
        if len(done_here) >= MAX_PER_THREAD:
            return {**self._end("dup", f"already intervened {len(done_here)} times in this thread; stopping"), "verdict": "thread_cap"}
        if case.get("level") == T.WEAK and case.get("status") != "judged":
            return {"verdict": "judge"}
        return {"verdict": "fresh"}

    def judge(self, s: CaseState) -> CaseState:
        """Weak signals are re-checked by local Qwen first (unavailable = unhappy); once judged it is marked judged, ⛔ judged again."""
        now = self.deps.now()
        ok, why = judge(self.case, (s.get("target") or {}).get("text", ""), self.deps)
        S.ledger_add({"ts": int(now), "day": S.day(now), "case": self.cid, "tier": "local", "ok": ok, "why": why[:200],
                      "dry": not self.deps.real})
        if not ok:
            if self.deps.real:
                S.mark_complaint(self.case.get("thread", ""), self.case.get("mid", ""), False)   # not a complaint: that turn can be pointed at as usual
            return self._end("not_unhappy", why)
        if self.deps.real:
            S.update(self.cid, status="judged", log=why)
        return {"verdict": "unhappy"}

    def cap(self, s: CaseState) -> CaseState:
        """Daily cap: cases that used the cloud today (home date) >= MAX_PER_DAY → capped (a case that already used it today doesn't count again)."""
        used = S.cloud_cases_on(S.day(self.deps.now()))
        if self.cid not in used and len(used) >= MAX_PER_DAY:
            return self._end("capped", f"{len(used)} cloud cases used today (cap {MAX_PER_DAY}); no more cloud calls")
        return {"verdict": "under"}

    def fix(self, s: CaseState) -> CaseState:
        """Family case: a corrected answer for the asker only (from their own material). Still failing after MAX_TRIES → record none, still analyse and tell Alex."""
        d, before, target = self.deps, s.get("before") or [], s.get("target") or {}
        got, why = FM.correct(self.case, before, s.get("after") or [], target, d, prev_turn(self.case, before, target))
        if got is None:
            if self.case.get("tries", 0) + 1 < MAX_TRIES:
                return self._fail(why)
            got = {"state": "none", "why": why[:300]}
        if d.real:
            self.case = S.update(self.cid, fix=got, tries=0, log=f"corrected answer: {got['state']}")
        return {"verdict": "send" if got["state"] == "ready" else "diagnose", "fix": got}

    def send(self, s: CaseState) -> CaseState:
        """Send to the asker (original thread, no header) and read back. Persist sending first: unknown outcome ⛔ resend, but still analyse and still tell Alex."""
        fix = dict(s["fix"])
        self.case = S.update(self.cid, fix={**fix, "state": "sending"}, log="replying to the asker")
        try:
            fix.update(state="sent", mid=reply(self.case, fix["text"], self.deps, header=""))
        except Exception as e:  # sent but not read back = outcome unknown
            fix.update(state="unknown", why=f"{type(e).__name__}: {str(e)[:200]}")
        self.case = S.update(self.cid, fix=fix, log=f"reply to the asker: {fix['state']}")
        return {"verdict": "sent", "fix": fix}

    def consult(self, s: CaseState) -> CaseState:
        """Cloud fix-now + root cause; persist a valid result first (if filing crashes, the rerun ⛔ asks the cloud again: a new verdict might note a different item)."""
        d = self.deps
        out, why = consult(self.case, s.get("before") or [], s.get("after") or [], s.get("target") or {}, d, s.get("msgs"),
                           fix=s.get("fix"))
        if out is None:
            return self._fail(why)
        if d.real:
            S.update(self.cid, out=out, log="cloud result valid, filing")
        return {"verdict": "consulted", "out": out}

    def preview(self, s: CaseState) -> CaseState:
        """Dry run: only print the draft reply, ⛔ send / file / edit."""
        out = s["out"]
        if self._family():
            fix = s.get("fix") or self.case.get("fix") or {}
            draft_text = f"(to the asker) {fix.get('text') or fix.get('state', '')}"
        else:
            draft_text = render(out, "bl-????????", "noted" if out["existing"] else "created")
        self.deps.say(f"{self.cid} [dry-run] cause {out['cause']} {out['severity']} card {out['card'] or '-'} existing {out['existing'] or '-'}: "
                      f"{out['title']}\n--- draft reply ---\n{draft_text}")
        return {"verdict": "dry", "status": "dry-run"}

    def file(self, s: CaseState) -> CaseState:
        """File / add a note (replay protection by case id, read-back accepts committed rows only); on failure keep the valid result, next round retries filing only, ⛔ reply with a promise first."""
        case, out = self.case, s["out"]
        try:
            bid, action = file_backlog(case, out, s.get("target") or {}, self.deps,
                                       prev_turn(case, s.get("before") or [], s.get("target") or {}))
        except NotLanded as e:  # written to the outbox / DB down: wait, ⛔ count a try (replay protection finds it by case id next round); too long → failed
            now = self.deps.now()
            since = float(case.get("landing_since") or now)
            if now - since >= LAND_MAX_S:      # stuck: the item may land later, ⛔ release the dedup key to a new case (else filed twice)
                return {"verdict": "failed", "status": "stuck", "kw": {"out": out},
                        "log": f"item waited over {LAND_MAX_S // 3600} hours to reach the DB (check the local outbox / backlog DB): {str(e)[:160]}"}
            return {"verdict": "failed", "status": "retry", "wait": "landing", "log": f"waiting for the item to reach the DB: {str(e)[:200]}",
                    "kw": {"out": out, "landing_since": since}}
        except Exception as e:  # filing failed: keep the valid result, next round retries filing only (replay protection by case id)
            return self._fail(f"filing failed {type(e).__name__}: {str(e)[:200]}", out=out, landing_since=None)
        S.update(self.cid, result={k: out.get(k) for k in ("cause", "severity", "title", "analysis", "fix", "card", "existing",
                                                            "evidence", "backend", "reply_ok", "gaps", "restated", "bad_at", "live_at", "after_bad")},
                 backlog=bid, backlog_action=action, landing_since=None, log=f"item {bid} ({action})")
        if self._family():                                             # the asker ⛔ gets id / root cause: details go to Alex via tell
            return {**self._end("filed", f"item {bid} ({action})"), "verdict": "filed_only", "bid": bid, "action": action}
        if case.get("kind") == "error" and not case.get("reply_to"):     # error-triggered with no notification to reply to: file only
            return {**self._end("filed", f"item {bid} ({action})"), "verdict": "filed_only", "bid": bid, "action": action}
        return {"verdict": "filed", "bid": bid, "action": action}

    def reply(self, s: CaseState) -> CaseState:
        """Persist sending, then reply in the original thread and read back: if the process dies after sending, the next round ⛔ resends (not ACTIVE); not read back = unknown."""
        bid, action = s["bid"], s["action"]
        S.update(self.cid, status="sending", log="replying")
        try:
            rmid = reply(self.case, render(s["out"], bid, action), self.deps)
        except Exception as e:  # sent but not read back = outcome unknown: record unknown, ⛔ resend
            return self._end("unknown", f"reply outcome unknown {type(e).__name__}: {str(e)[:200]}")
        return self._end("filed", f"replied {rmid}, item {bid} ({action})", reply_mid=rmid)

    def finish(self, s: CaseState) -> CaseState:
        """Write the final state (dry run only prints). For family states Alex must hear about, record retry + pending_tell first and set the final state after tell: a crash in between is resent next round."""
        status = s["status"]
        self.deps.say(f"{self.cid} → {status}:{s.get('log', '')}")
        if not self.deps.real:
            return {}
        if self._family() and status in TELL_STATUSES:
            self.case = S.update(self.cid, **{**(s.get("kw") or {}), "status": "retry", "log": s.get("log", ""),
                                              "pending_tell": {"status": status, "log": s.get("log", "")[:300]}})
            return {"verdict": "tell"}
        S.update(self.cid, status=status, log=s.get("log", ""), **(s.get("kw") or {}))
        return {"verdict": "done"}

    def tell(self, s: CaseState) -> CaseState:
        """Detail card to Alex via the system bot (fixed request_id, replay doesn't resend). Certainly not sent → next round (new request_id); unknown ⛔ resend."""
        case = S.get(self.cid) or self.case
        if not self.deps.real:
            self.deps.say(f"{self.cid} [dry-run] detail card not yet sent to Alex")
            return {"status": "dry-run"}
        pending, n = case["pending_tell"], case.get("tell_tries", 0)
        title, body = FM.owner_card(case, pending)
        st = self.deps.tell(title, body, f"doctor:{self.cid}:tell:{n}") if self.deps.tell else "failed"
        waited = case.get("tell_errors", 0)
        if st == "running" and waited + 1 < MAX_TRIES:      # the same request is still sending: check its receipt with the same request_id next round
            S.update(self.cid, status="retry", tell_errors=waited + 1, log="detail card sending, check next round")
            return {"status": "retry"}
        if st not in ("succeeded", "unknown", "running") and n + 1 < MAX_TRIES:
            S.update(self.cid, status="retry", tell_tries=n + 1, log=f"detail card not sent ({st}), resend next round")
            return {"status": "retry"}
        S.update(self.cid, status=pending["status"], pending_tell=None, told=st, log=f"detail card to Alex: {st}")
        if pending["status"] == "filed":
            FM.record_mistake(case)
        return {"status": pending["status"]}

    # ---------------- routes (one test per edge: tests/test_doctor_graph.py)
    @staticmethod
    def after_read(s: CaseState) -> str:
        """Resume (case has a persisted valid result out) → file directly (dry run → preview), ⛔ re-check / spend cloud again / take early exits."""
        v = s.get("verdict") or "read_failed"
        if v == "resume" and not s.get("real"):
            return "resume_dry"
        return v

    @staticmethod
    def after_locate(s: CaseState) -> str:
        return "no_prior" if s.get("verdict") == "no_prior" else "located"

    @staticmethod
    def after_settle(s: CaseState) -> str:
        return "waiting" if s.get("verdict") == "waiting" else "settled"

    @staticmethod
    def after_fix(s: CaseState) -> str:
        """A dry run doesn't send: go straight to the root cause."""
        v = s.get("verdict")
        if v == "failed":
            return "failed"
        return "send" if v == "send" and s.get("real") else "diagnose"

    @staticmethod
    def after_finish(s: CaseState) -> str:
        return "tell" if s.get("verdict") == "tell" else "done"

    @staticmethod
    def after_dedup(s: CaseState) -> str:
        return s.get("verdict") or "fresh"

    @staticmethod
    def after_judge(s: CaseState) -> str:
        return "not_unhappy" if s.get("verdict") == "not_unhappy" else "unhappy"

    def after_cap(self, s: CaseState) -> str:
        if s.get("verdict") == "capped":
            return "capped"
        return "family" if self._family() else "under"

    @staticmethod
    def has_out(s: CaseState) -> str:
        """With a valid result: dry run → preview; real → file. consult failed → finish (retry / failed)."""
        if s.get("verdict") == "failed":
            return "failed"
        return "real" if s.get("real") else "dry"

    @staticmethod
    def after_file(s: CaseState) -> str:
        return s.get("verdict") if s.get("verdict") in ("failed", "filed_only") else "filed"

    def build(self) -> Any:
        nodes = {n: getattr(self, n) for n in ("read", "locate", "settle", "dedup", "judge", "cap", "fix", "send", "consult",
                                                "preview", "file", "reply", "finish", "tell")}
        return FG.build(CaseState, nodes, entry="read", name=FLOW,
                        edges=[("reply", "finish"), ("preview", FG.END), ("send", "consult"), ("tell", FG.END)],
                        branches={
                            "read": (self.after_read, {"skipped": "finish", "read_failed": "finish", "lost": "finish",
                                                       "read": "locate", "resume": "file", "resume_dry": "preview",
                                                       "retell": "tell"}),
                            "locate": (self.after_locate, {"no_prior": "finish", "located": "settle"}),
                            "settle": (self.after_settle, {"waiting": FG.END, "settled": "dedup"}),
                            "dedup": (self.after_dedup, {"dup": "finish", "thread_cap": "finish", "judge": "judge",
                                                         "fresh": "cap", "send": "send", "diagnose": "consult",
                                                         "capped": "finish"}),
                            "judge": (self.after_judge, {"not_unhappy": "finish", "unhappy": "cap"}),
                            "cap": (self.after_cap, {"capped": "finish", "under": "consult", "family": "fix"}),
                            "fix": (self.after_fix, {"failed": "finish", "send": "send", "diagnose": "consult"}),
                            "consult": (self.has_out, {"failed": "finish", "dry": "preview", "real": "file"}),
                            "file": (self.after_file, {"failed": "finish", "filed_only": "finish", "filed": "reply"}),
                            "finish": (self.after_finish, {"tell": "tell", "done": FG.END}),
                        })


def graph() -> Any:
    """The compiled graph (for doc reconciliation / tests; real runs go through process)."""
    return CaseFlow({"id": "dc-x"}, cast(Deps, None)).build()


def process(case: dict, deps: Deps) -> str:
    """Process one case → resulting status (written back to the case; dry-run only prints). Item in the outbox waiting for the DB → "landing" (case records retry)."""
    final = CaseFlow(case, deps).build().invoke({"real": bool(deps.real)})
    if not final.get("status"):     # the graph ended without a final state (a new edge bypasses finish): raise so tick counts it, ⛔ silently rerun every round
        raise RuntimeError(f"the graph for {case['id']} ended without a final state: {final.get('verdict')!r}")
    return "landing" if final.get("wait") == "landing" else final["status"]


def _family_exception(c: dict, st_now: str, e: Exception) -> bool:
    """A family case raised: the final state also goes to Alex via the detail card (whether the correction went out is in the case's fix, rerun ⛔ resends). → handled?"""
    if c.get("kind") != "unhappy" or c.get("actor") not in S.FAMILY or st_now in ("", "filed"):
        return False
    cur = S.get(c["id"]) or {}
    why = f"processing error {type(e).__name__}: {str(e)[:200]}"
    if cur.get("pending_tell"):                              # raised while sending the detail card: it may be accepted, ⛔ change request_id
        n = cur.get("tell_errors", 0) + 1
        if n >= MAX_TRIES:
            S.update(c["id"], status=cur["pending_tell"]["status"], pending_tell=None, told="unknown", log=why)
        else:
            S.update(c["id"], status="retry", tell_errors=n, log=why)
        return True
    tries = c.get("tries", 0) + 1
    if tries >= MAX_TRIES:
        S.update(c["id"], status="retry", tries=tries, log=why, pending_tell={"status": "failed", "log": why})
    else:
        S.update(c["id"], status="retry", tries=tries, log=why)
    return True


def tick(deps: Deps, *, only: str = "") -> list[str]:
    """Process due cases (oldest first, at most MAX_PER_TICK per run). -> printed lines.
    Cases waiting for the bot (waiting) / the DB (landing) take no slot: ⛔ a few old ones starving new ones while the DB is down."""
    todo = sorted((c for c in S.cases().values() if c.get("status") in S.ACTIVE and (not only or c["id"] == only)),
                  key=lambda c: c.get("ts", 0))
    n = 0
    for c in todo:
        if n >= MAX_PER_TICK:
            break
        try:
            st = process(c, deps)
        except Exception as e:  # one failing case doesn't block others; count tries so it never sits in the queue burning cloud every run
            deps.say(f"{c['id']} processing error {type(e).__name__}: {str(e)[:200]}")
            if deps.real:
                try:
                    st_now = (S.get(c["id"]) or {}).get("status", "")
                except Exception:  # can't read the case's current state: assume it may have been sent
                    st_now = "sending"
                if _family_exception(c, st_now, e):
                    pass
                elif st_now in ("sending", "unknown", "filed", ""):      # reply started / done / unreadable: ⛔ flip back to retry and resend
                    S.update(c["id"], status="unknown" if st_now in ("sending", "") else st_now,
                             log=f"error after replying {type(e).__name__}: {str(e)[:200]}")
                else:
                    tries = c.get("tries", 0) + 1
                    S.update(c["id"], status="failed" if tries >= MAX_TRIES else "retry", tries=tries,
                             log=f"processing error {type(e).__name__}: {str(e)[:200]}")
            n += 1
            continue
        if st not in ("waiting", "landing"):
            n += 1
    return deps.out


def _fs_factory() -> Callable:
    from .. import notifycat
    from ..connectors.feishu import Feishu, load_secret
    clients: dict = {}

    def fs_for(bot: str):
        if bot not in clients:
            if bot == "system":
                b = notifycat.load().bots["system"]
                clients[bot] = Feishu(app_id=b.app_id, secret_fn=lambda: load_secret(b.secret_name))
            else:
                clients[bot] = Feishu()
        return clients[bot]
    return fs_for


def _dirs() -> dict:
    return {"feishu_dir": state_dir() / "feishu", "log_dir": Path.home() / ".pm2" / "logs"}


def readonly_deps() -> Deps:
    """For `doctor facts` / `doctor post`: only the Feishu client and state dir, ⛔ opening a writable execution / backlog DB."""
    return Deps(fs_for=_fs_factory(), reg=None, **_dirs())


def default_deps(real: bool) -> Deps:
    from ..agents.runner import run_agent
    from ..config import REPO_ROOT, registry
    from ..core.executor import Executor
    from ..core.store import Store
    from ..dev import features as F
    from ..dev.backlog import Backlog
    reg = registry()
    fs_for = _fs_factory()

    ex = Executor(reg, Store())

    def read(cap, params, pkind, sender):
        o = ex.execute(cap, params, principal_kind=pkind, principal_id=sender)
        res = o.receipt.result if o.receipt else None
        if res is None:
            raise RuntimeError(f"{cap} returned no result ({o.status} {str(o.message)[:120]})")
        return res

    def tell(title, body, rid):
        from .. import notifyclient
        got: dict = {}
        st = notifyclient.push(title, body, TELL_CATEGORY, request_id=rid, result=got)
        if got.get("deduped") and got.get("dedup_status") not in ("", "succeeded", None):
            return "unknown"        # deduped against an old push with unknown outcome: ⛔ treat as delivered
        return st

    return Deps(fs_for=fs_for, reg=reg, bl=Backlog(), run_agent=run_agent, read=read, cards=F.load_cards(REPO_ROOT), real=real,
                tell=tell, **_dirs())


def main_tick(real: bool, only: str = "") -> int:
    if not S.cases():
        return 0
    if not any(c.get("status") in S.ACTIVE for c in S.cases().values()):
        return 0
    with S.run_lock() as got:
        if not got:
            print("previous doctor run still in progress; yielding", flush=True)
            return 0
        deps = default_deps(real)
        for line in tick(deps, only=only):
            print(line, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main_tick(True))
