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
   Claude (claude.doctor: opus-5-5 high) via `gideon.agents.runner`, no Qwen (design decision). For live data the
   model lists `reads` in its JSON; **code** runs those read-only capabilities through the executor as Alex (at most
   MAX_READS) and asks again.
6. Code validation (`problems`): the fix-now answer passes (Q&A format via plainout.answer_problem, never asks Alex
   for material), cause / severity are enums, evidence quotes appear verbatim in the material, feature card / existing
   item id are checked in code. On failure the problems are fed back for another round (at most MAX_CALLS cloud
   calls per case).
7. File a backlog item (kind=bug, with feature card, original message and evidence; notes carry
   `doctor-case:<case>` so the findings receipt gate demands a real finding on done) or add a note to an open item;
   enqueue by severity (P0 front, P1 end, P2 file only).
8. Reply in the original thread (fix-now answer + why the earlier answer failed + item id); only a matching read-back
   counts as filed.
Without --real = dry-run: classify / call models / validate and print, but never send to Feishu, file items or edit
cases (cron passes --real).
"""
from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Callable

from ..agents.base import AgentTask
from ..dev.findings import DOCTOR_TAG       # backlog notes marker: on done the findings receipt gate demands a real finding (no "no new finding")
from . import store as S
from . import trigger as T

CHAIN = ("codex", "agy", "claude")       # design decision: codex-sol 6.2 high -> neon 4 high -> opus 5.5 high (tiers *.doctor)
TIER = "doctor"
JUDGE_CHAIN = ("qwen",)                  # weak-signal re-check uses only the local model (saves cloud tokens)
OWNER = "alex"
MAX_PER_DAY = 12                         # max cases per day that use the cloud
MAX_PER_THREAD = 2                       # max interventions per thread
MAX_TRIES = 3                            # max scheduled-step runs per case (Feishu read failure / invalid model output)
MAX_CALLS = 3                            # max cloud calls per case per step (incl. re-ask after reads and rejected outputs)
MAX_PER_TICK = 3
MAX_READS = 3
SETTLE_S = 45                            # wait at least this long after the trigger (let the bot finish its reply)
SETTLE_MAX_S = 600                       # and at most this long if the bot never replies
THREAD_SHOWN = 14                        # number of (most recent) thread messages given to the model
MSG_CAP = 1200

# Root-cause labels are shown to Alex in the reply (Chinese by design).
CAUSES = {"off_topic": "答非所问", "no_thinking": "没开思考、想得太浅", "not_as_asked": "没按你的要求做",
          "capability_bug": "能力 / 代码有 bug", "wrong_data": "数据不对", "unclear": "说得让人看不懂", "other": "别的原因"}
SEVERITIES = ("P0", "P1", "P2")
QUEUE_BY_SEVERITY = {"P0": "front", "P1": "end", "P2": ""}
BL_RE = re.compile(r"^bl-[0-9a-f]{8}$")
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
    return next((r for r in rows if r.get("mid") == asked.get("id")), {})


# ------------------------------------------------------------------ local re-check

# LLM prompts below judge / answer Chinese family conversations and stay Chinese by design.
JUDGE_PROMPT = """判断:Alex(家里的主人)说的最后一句话,是不是在对机器人上一条回复表示不满意 ——
骂人、强烈说不对、质疑回答对不对、纠正它(「我说的是…」「不是 20 号」)、说它没按要求做、说看不懂、把没办成的事再说一遍,都算不满意;
只是正常提新问题 / 追问细节 / 道谢 / 确认,不算。
【机器人上一条】
{bot}
【Alex 最后一句】
{text}
只输出 JSON:{{"unhappy": true 或 false, "why": "一句话理由"}}"""


def judge(case: dict, bot_text: str, deps: Deps) -> tuple[bool, str]:
    """Weak-signal re-check (local Qwen only, consults=0: a binary classification needs no cloud help).
    -> (unhappy?, note). Qwen unavailable -> unhappy (prefer false positives)."""
    task = AgentTask(name="doctor-judge", prompt=JUDGE_PROMPT.format(bot=bot_text[:MSG_CAP], text=case.get("text", "")[:600]),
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
① 直接回答他现在的问题,止血(说人话,给具体信息;认真想清楚再答;⛔ 向他要材料、⛔ 说「去问别人」);
② 找根因:刚才那条为什么没答好(答非所问 / 没开思考想得太浅 / 没按要求做 / 能力或代码 bug / 数据不对 / 说得看不懂);
③ 给出要修什么,以后不再犯。

【Alex 的不满原话】
{text}
【话题里的消息(旧→新,标 * 的是被不满的那条机器人回复)】
{thread}
【被不满那一轮的处理记录(代码记的)】
{turn}
【可代查的只读能力(要实时数据就写进 reads,代码替你查完再问你一次;只有第一轮能查)】
{caps}
【功能卡(根因落在哪块功能,card 填 id)】
{cards}
【在办排期(同一件事已有排期就填 existing,不另建)】
{backlog}
{extra}
只输出一个 JSON 对象:
{{"answer": "给 Alex 的回答:先一段话直接答,需要细节再用 ## 小标题分段;⛔ 用「结论 / 发生了什么 / 要你做什么」三段;⛔ 写文件名 / 函数名 / 编号",
"reply_ok": false,
"cause": "{causes}",
"analysis": "根因一两句:哪一步错了、为什么",
"evidence": ["从上面材料里逐字摘的原句,至少一条"],
"severity": "P0(答错事实 / 误操作 / 漏了要紧事)| P1(没按要求做 / 答非所问)| P2(表达不清等小问题)",
"title": "排期标题:一句话说要修什么",
"fix": "要改什么:代码判据 / 数据 / 流程,写具体",
"card": "功能卡 id,认不出留空",
"existing": "已有在办排期号,没有留空",
"reads": []}}
reply_ok:只有当话题里 Alex 这句之后机器人已经答对了,才写 true(那就不用再答,answer 写一句确认即可)。"""


def _thread_text(before: list[dict], after: list[dict], target_id: str, owner: str = "") -> str:
    """owner = Alex's open_id in this app: other people's messages in group threads are labelled 别人 ("someone
    else") so they never pass as Alex. System-bot cases store a union_id sender (doesn't match the message API's
    open_id) -> the caller passes "" and all human messages are labelled Alex (the system bot only has Alex's 1:1 chat).
    Labels are part of the Chinese prompt."""
    rows = []
    for m in (before + after)[-THREAD_SHOWN:]:
        who = "机器人" if m.get("from_bot") else ("Alex" if not owner or m.get("sender") in ("", owner) else "别人")
        star = "*" if m.get("id") == target_id else ""
        rows.append(f"{star}[{who}] {safe(m.get('text') or '')[:MSG_CAP]}")      # mask before truncating: a half-cut credential would escape the patterns
    return "\n".join(rows) or "(读不到)"


def _turn_text(turn: dict) -> str:
    if not turn:
        return "(no record: that turn probably took a code fast path, or predates this feature)"
    calls = turn.get("calls") or []
    lines = [f"thinking effort: {turn.get('effort') or 'off'} (off = thinking disabled); escalation reason: "
             f"{turn.get('escalate') or 'none'}; path: {turn.get('path') or 'chat'}"]
    for c in calls:
        lines.append(f"- called {c.get('cap')} args {c.get('args')} -> {c.get('status')} {c.get('result', '')[:300]}")
    if not calls:
        lines.append("- no capabilities called this turn")
    return "\n".join(lines)


def _read_caps(reg) -> str:
    return "\n".join(f"- {c.id}:{c.title[:60]}" for c in reg.capabilities
                     if c.kind == "read" and c.status == "enabled" and read_allowed(c.id)) or "(无)"


def _cards_text(cards) -> str:
    return "\n".join(f"- {c.id}:{c.title[:40]}" for c in cards) or "(无)"


def _backlog_text(bl) -> str:
    if bl is None:
        return "(读不到)"
    try:
        from ..coord.analyze import digest
        return digest(bl, 40)
    except Exception:  # an unreadable backlog must not block the intervention
        return "(读不到)"


def problems(data: dict, *, material: str, cards: dict, bl, after_bot: bool, first_round: bool) -> tuple[list[str], dict]:
    """Validate model output in code -> (problems, cleaned result). No problems = valid.
    Problem texts are fed back to the model and logged on the case."""
    from ..gateway.exhaust import pushes_back
    from ..plainout import answer_problem
    out: dict = {}
    errs: list[str] = []
    reads = data.get("reads") if isinstance(data.get("reads"), list) else []
    out["reads"] = [r for r in reads if isinstance(r, dict) and r.get("cap")][:MAX_READS] if first_round else []
    if out["reads"]:
        return [], out                                   # reads first: skip other checks, ask again after code runs them
    out["reply_ok"] = bool(data.get("reply_ok") is True and after_bot)
    ans = str(data.get("answer") or "").strip()
    if not out["reply_ok"]:
        if len(_norm(ans)) < 6:
            errs.append("answer is empty: answer Alex's current question directly")
        elif pushes_back(ans):
            errs.append("answer asks Alex for material / says the info wasn't stored: not allowed; answer from the material "
                        "above, and if it can't be found say what was checked + the most likely answer")
        elif (p := answer_problem(ans)):
            errs.append("answer format: " + p)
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
            it = bl.get(ex)
            if it.status not in ("done", "dropped"):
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


def consult(case: dict, before: list[dict], after: list[dict], target: dict, deps: Deps) -> tuple[dict | None, str]:
    """Cloud produces the fix-now answer + root cause (at most MAX_CALLS calls). -> (valid result, note);
    invalid / all tiers failed -> (None, reason)."""
    turn = prev_turn(case, before, target)
    text = safe(case.get("text", ""))
    owner = case.get("sender", "") if case.get("bot", "elsa") == "elsa" else ""
    thread = safe(_thread_text(before, after, target.get("id", ""), owner))
    turn_s = safe(_turn_text(turn))
    material = "\n".join([text, thread, turn_s])
    by_id = {c.id: c for c in deps.cards}
    extra, why = "", ""
    caps = _read_caps(deps.reg) if case.get("chat_type") == "p2p" else "(这个话题不能代查)"
    for n in range(MAX_CALLS):
        prompt = PROMPT.format(bot="Elsa" if case.get("bot") != "system" else "Gideon 系统机器人", text=text,
                               thread=thread, turn=turn_s,
                               caps=caps, cards=_cards_text(deps.cards), backlog=_backlog_text(deps.bl),
                               extra=extra, causes="/".join(CAUSES))
        task = AgentTask(name="doctor", prompt=prompt, expect="json", required_keys=("cause", "title"), tier=TIER,
                         timeout_sec=900, web=True)
    # web=True: the chain's second tier is agy, whose built-in search can't be disabled; web=False would skip that tier
    # entirely (agents/agy.py). Cost: the cloud model can go online, so the whole prompt is masked by safe() first
    # (the Codex tier has web access hard-disabled).
        t0 = deps.now()
        res = deps.run_agent(task, chain=CHAIN)
        S.ledger_add({"ts": int(t0), "day": S.day(t0), "case": case["id"], "tier": "cloud", "backend": res.backend,
                      "ok": bool(res.ok), "attempts": res.summary()[:300], "seconds": round(deps.now() - t0, 1),
                      "dry": not deps.real})
        if not res.ok or not isinstance(res.data, dict):
            return None, f"no result from any of the three cloud tiers: {res.summary()[:200]}"
        errs, out = problems(res.data, material=material, cards=by_id, bl=deps.bl, after_bot=bool(_bots(after)),
                             first_round=(n == 0))
        if out.get("reads"):
            got = safe(_do_reads(out["reads"], case, deps))
            material += "\n" + got
            extra = f"【代码替你查到的(只能查这一次)】\n{got}\n"
            continue
        if not errs:
            out["backend"] = res.backend
            return out, ""
        why = ";".join(errs)
        extra += f"【上一版不合格,改好再给】{why}\n"
    return None, f"model output invalid: {why[:300]}"


def _bots(msgs: list[dict]) -> list[dict]:
    return [m for m in msgs if m.get("from_bot")]


# ------------------------------------------------------------------ filing + reply

def _notes(case: dict, out: dict, target: dict, turn: dict) -> str:
    """Backlog notes (shared store, ends up in other sessions' prompts): masked in full by safe().
    The `坑:gf-…` text is the findings receipt marker parsed by dev.findings and must stay as is."""
    return safe("\n".join([
        f"{DOCTOR_TAG}{case['id']} (filed by gideon-doctor, {'Elsa' if case.get('bot') != 'system' else 'system bot'} thread {case.get('thread', '')})",
        f"Alex said: \"{case.get('text', '')[:400]}\"",
        f"Reply complained about: \"{(target.get('text') or '')[:400]}\"",
        f"That turn: {_turn_text(turn)[:600]}",
        f"Root cause ({out['cause']}): {out['analysis'][:400]}",
        "Evidence: " + " | ".join(f"\"{e[:120]}\"" for e in out["evidence"]),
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


def file_backlog(case: dict, out: dict, target: dict, deps: Deps, turn: dict | None = None) -> tuple[str, str]:
    """-> (item id, action created / noted). Open item exists -> add a note; otherwise file a bug item + enqueue by
    severity. Raises if the read-back fails."""
    notes = _notes(case, out, target, turn or {})
    tag = DOCTOR_TAG + case["id"]
    if case.get("kind") == "unhappy" and case.get("chat_type") != "p2p":
        out = {**out, "existing": ""}      # group thread: others' words could steer the fix; never append to an open (maybe auto-dispatchable) item, file a new unqueued one
    for it in deps.bl.items():                          # replay protection (before any write): already filed / noted -> reuse that item
        if tag in (it.notes or ""):
            _enqueue(case, out, it.id, deps)            # filed last time but crashed before enqueueing: enqueue now
            return it.id, "created"
        if _tagged(it, tag):
            return it.id, "noted"
    if out.get("existing"):
        deps.bl.transition(out["existing"], "note", notes[:1800])
        if not _tagged(deps.bl.get(out["existing"]), tag):
            raise RuntimeError(f"added a note to {out['existing']} but the read-back doesn't show it")
        return out["existing"], "noted"
    card = next((c for c in deps.cards if c.id == out.get("card")), None)
    expert = getattr(card, "expert", "") or "gideon-dev"
    it = deps.bl.add(f"[doctor] {out['title'][:140]}", kind="bug", priority=out["severity"], expert=expert,
                     cards=[card.id] if card else [], notes=notes,
                     acceptance=[f"Fix the root cause: {out['fix'][:300]}",
                                 "Regression test reproduces with this case's message and the reply complained about: red before, green after",
                                 "On done, `findings add` registers it (symptom / root cause / invariant / guardrail); evidence says \"坑:gf-…\""],
                     auto=False)        # auto-dispatch is set only by a real queue_add (P2 / risk-word rejects must not be picked up by the dispatcher)
    got = deps.bl.get(it.id)                            # read back
    if tag not in (got.notes or ""):
        raise RuntimeError(f"filed item {it.id} but the read-back doesn't match")
    _enqueue(case, out, it.id, deps)
    return it.id, "created"


def render(out: dict, bid: str, action: str) -> str:
    # Reply sent to Alex in the thread (Chinese by design).
    why = f"{CAUSES.get(out['cause'], '别的原因')} —— {out['analysis']}"
    fix = (f"这件事已有排期 {bid} 在修,我把这次的情况补进去了。" if action == "noted"
           else f"已排期 {bid} 去修;修好后这类问题会记进踩坑库,以后改相关功能时自动提醒,不再犯。")
    head = "上面那条已经答对了,不再重复。" if out.get("reply_ok") else out["answer"]
    return f"{HEADER}\n{head}\n\n为什么刚才没答好:{why}\n{fix}"


def reply(case: dict, text: str, deps: Deps) -> str:
    """Reply in the original thread and read it back -> reply message id. Raises on mismatch / send failure (caller
    records unknown and never resends; the uuid is derived from the case id, so Feishu dedups)."""
    fs = deps.fs_for(case.get("bot", "elsa"))
    r = fs.reply_text(case.get("reply_to") or case["mid"], text, key=f"doctor:{case['id']}", in_thread=True)
    mid = (r or {}).get("message_id", "") if isinstance(r, dict) else ""
    if not mid:
        raise RuntimeError("reply returned no message id")
    if any(x != "ok" for x in (r.get("readback") or ())):       # long reply sent in chunks: the connector read back each; any mismatch = outcome unknown
        raise RuntimeError(f"reply {mid}: chunked read-back incomplete: {r.get('readback')}")
    if r.get("parts"):
        return mid
    got = _plain((fs.get_message(mid) or {}).get("text", ""))
    body = text.split("\n", 1)[1] if "\n" in text else text
    marks = [_plain(x) for x in (HEADER, *BL_IN.findall(text))] + [_plain(body)[:60], _plain(body)[-40:]]   # Markdown symbols change when rendered as a card: compare stripped fragments
    if not all(m in got for m in marks if m):
        raise RuntimeError(f"reply {mid}: read-back body doesn't match")
    return mid


BL_IN = re.compile(r"bl-[0-9a-f]{8}")


def _plain(t: str) -> str:
    return re.sub(r"[\s*#`_>|~\-]+", "", t or "")


# ------------------------------------------------------------------ one case

def process(case: dict, deps: Deps) -> str:
    """Process one case -> resulting status (written back to the case; dry-run only prints)."""
    cid, now = case["id"], deps.now()

    def set_(status: str, log: str, **kw) -> str:
        deps.say(f"{cid} → {status}:{log}")
        if deps.real:
            S.update(cid, status=status, log=log, **kw)
        return status

    if case.get("kind") == "unhappy" and case.get("actor") != OWNER:
        return set_("skipped", "only Alex's dissatisfaction is handled")
    fs = deps.fs_for(case.get("bot", "elsa"))
    try:
        msgs = read_thread(fs, case)
    except Exception as e:  # thread unreadable: try again next time
        tries = case.get("tries", 0) + 1
        return set_("failed" if tries >= MAX_TRIES else "retry", f"reading the thread failed {type(e).__name__}", tries=tries)
    if case.get("kind") == "unhappy" and not any(m and m.get("id") == case.get("mid") for m in msgs):
        # Alex's message is not among the recent (40) thread messages: before/after is ambiguous; never treat a later bot message as the target
        return set_("lost", "message not found among recent thread messages (too old / recalled); can't tell which reply was meant")
    before, after = split_thread(msgs, case.get("mid", ""))
    bots_before = _bots(before)
    target = bots_before[-1] if bots_before else {}
    if case.get("kind") == "unhappy" and not target:
        return set_("no_prior", "no bot reply before this message in the thread; nothing to be unhappy about")
    age = now - float(case.get("ts", now))
    if case.get("kind") == "unhappy" and (age < SETTLE_S or (not _bots(after) and age < SETTLE_MAX_S)):
        deps.say(f"{cid} waiting for the bot to finish replying ({int(age)}s)")
        return "waiting"
    key = f"{case.get('thread', '')}:{target.get('id', case.get('mid', ''))}"
    if deps.real:
        owner = S.claim_key(cid, key)
        if owner:
            return set_("dup", f"same problem in the same thread already handled by {owner}")
    done_here = [c for c in S.cases().values() if c.get("thread") == case.get("thread") and c.get("id") != cid
                 and c.get("status") in S.DONE]
    if len(done_here) >= MAX_PER_THREAD:
        return set_("dup", f"already intervened {len(done_here)} times in this thread; stopping")
    if case.get("level") == T.WEAK and case.get("status") != "judged" and not isinstance(case.get("out"), dict):
        ok, why = judge(case, target.get("text", ""), deps)
        S.ledger_add({"ts": int(now), "day": S.day(now), "case": cid, "tier": "local", "ok": ok, "why": why[:200],
                      "dry": not deps.real})
        if not ok:
            return set_("not_unhappy", why)
        if deps.real:
            S.update(cid, status="judged", log=why)
    out = case.get("out") if isinstance(case.get("out"), dict) else None     # cloud already gave a valid result and only filing failed: don't pay for the cloud again
    if out is None:
        today = S.day(now)
        used = S.cloud_cases_on(today)
        if cid not in used and len(used) >= MAX_PER_DAY:
            return set_("capped", f"{len(used)} cloud cases used today (cap {MAX_PER_DAY}); no more cloud calls")
        out, why = consult(case, before, after, target, deps)
        if out is None:
            tries = case.get("tries", 0) + 1
            return set_("failed" if tries >= MAX_TRIES else "retry", why, tries=tries)
        if deps.real:
            S.update(cid, out=out, log="cloud result valid, filing")   # persist first: if filing crashes, the rerun must not ask the cloud again (a new verdict might note a different item)
    if not deps.real:
        deps.say(f"{cid} [dry-run] cause {out['cause']} {out['severity']} card {out['card'] or '-'} existing {out['existing'] or '-'}: "
                 f"{out['title']}\n--- draft reply ---\n{render(out, 'bl-????????', 'noted' if out['existing'] else 'created')}")
        return "dry-run"
    try:
        bid, action = file_backlog(case, out, target, deps, prev_turn(case, before, target))
    except Exception as e:  # filing failed: keep the valid result, next round retries filing only (replay protection by case id); never reply with a promise first
        tries = case.get("tries", 0) + 1
        return set_("failed" if tries >= MAX_TRIES else "retry", f"filing failed {type(e).__name__}: {str(e)[:200]}",
                    tries=tries, out=out)
    S.update(cid, result={k: out[k] for k in ("cause", "severity", "title", "analysis", "fix", "card", "existing",
                                               "evidence", "backend", "reply_ok")},
             backlog=bid, backlog_action=action, log=f"item {bid} ({action})")
    if case.get("kind") == "error" and not case.get("reply_to"):       # error-triggered with no notification to reply to: file only
        return set_("filed", f"item {bid} ({action})")
    S.update(cid, status="sending", log="replying")     # persist "sending" first: if the process dies after sending, the next round never resends (not ACTIVE)
    try:
        rmid = reply(case, render(out, bid, action), deps)
    except Exception as e:  # sent but not read back = outcome unknown: record unknown, never resend
        return set_("unknown", f"reply outcome unknown {type(e).__name__}: {str(e)[:200]}")
    return set_("filed", f"replied {rmid}, item {bid} ({action})", reply_mid=rmid)


def tick(deps: Deps, *, only: str = "") -> list[str]:
    """Process due cases (oldest first, at most MAX_PER_TICK per run). -> printed lines."""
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
                if st_now in ("sending", "unknown", "filed", ""):      # reply started / done / unreadable: never flip back to retry and resend
                    S.update(c["id"], status="unknown" if st_now in ("sending", "") else st_now,
                             log=f"error after replying {type(e).__name__}: {str(e)[:200]}")
                else:
                    tries = c.get("tries", 0) + 1
                    S.update(c["id"], status="failed" if tries >= MAX_TRIES else "retry", tries=tries,
                             log=f"processing error {type(e).__name__}: {str(e)[:200]}")
            n += 1
            continue
        if st != "waiting":
            n += 1
    return deps.out


def default_deps(real: bool) -> Deps:
    from ..agents.runner import run_agent
    from ..config import REPO_ROOT, registry
    from ..connectors.feishu import Feishu, load_secret
    from ..core.executor import Executor
    from ..core.store import Store
    from ..dev import features as F
    from ..dev.backlog import Backlog
    from .. import notifycat
    reg = registry()
    clients: dict = {}

    def fs_for(bot: str):
        if bot not in clients:
            if bot == "system":
                b = notifycat.load().bots["system"]
                clients[bot] = Feishu(app_id=b.app_id, secret_fn=lambda: load_secret(b.secret_name))
            else:
                clients[bot] = Feishu()
        return clients[bot]

    ex = Executor(reg, Store())

    def read(cap, params, pkind, sender):
        o = ex.execute(cap, params, principal_kind=pkind, principal_id=sender)
        res = o.receipt.result if o.receipt else None
        if res is None:
            raise RuntimeError(f"{cap} returned no result ({o.status} {str(o.message)[:120]})")
        return res

    return Deps(fs_for=fs_for, reg=reg, bl=Backlog(), run_agent=run_agent, read=read, cards=F.load_cards(REPO_ROOT), real=real)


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
