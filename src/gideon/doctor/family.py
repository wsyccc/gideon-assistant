# -*- coding: utf-8 -*-
"""The branch of doctor for "a family member (Sam / Grandma) is unhappy" (design doc docs/design/doctor-family.md).

They only get the corrected answer; what went wrong, the root cause and the filed item go only to Alex via the system bot. So two steps, two sets of material:

- `correct`: the answer for the asker. The model sees only what they could see anyway (their thread, that turn's record, read-only capabilities queried as them),
  ⛔ no backlog / feature cards / capability gaps; code checks the output (`problems`: internal wording, claiming to have changed things, contradicting the school calendar, concluding without checking).
- `owner_card`: the detail card for Alex; `record_mistake`: mistake-book sample (tagged with actor).
Root cause / filing still go through `run.consult` / `run.file_backlog`.
"""
from __future__ import annotations

import json
import re
import sys
from typing import TypedDict

from ..adapters import flowgraph as FG
from ..agents.base import AgentTask
from ..config import REPO_ROOT
from ..timeutil import home_tz
from . import store as S

#: must not appear at all on the asker's side (correction process / ids)
FORBIDDEN_RE = re.compile(r"纠错|复核|doctor|根因|已排期|排期单|(?<![A-Za-z0-9])(?:bl|gf|dc)-[0-9a-f]{8}", re.I)
#: adults' private matters (whereabouts / money) not allowed in read-only-tier answers; a question of this kind (the tier's OFF_TOPIC) gets no answer at all
PRIVATE_RE = re.compile(r"(?:Alex|Sam|爸爸|妈妈)[^,,。\n]{0,8}(?:在家|不在家|去了|出门|出差|回来|在公司)|工资|存款|房贷|账单|信用卡|股票|定投|密码|验证码")
#: clock times; honest "don't know" wording
CLOCK_RE = re.compile(r"\d{1,2}\s*(?:点|[::]\d{2})|[一二三四五六七八九十两]{1,3}点(?:半|钟)")
UNKNOWN_RE = re.compile(r"没(?:能)?(?:查到|找到)|查不到|找不到|不清楚|不确定|还不知道")
#: only these are kept from a school calendar lookup in group threads (`conflicts` / `fallback` carry pickup titles from the family calendar)
GROUP_FIELDS = ("date", "grade", "campus", "open", "basis", "events", "weekend")
#: the quoted sentence for "already answered correctly" must not be a placeholder like this
HOLDING_RE = re.compile(r"再看看|看一下|查一下|我想想|稍等|稍后|等一下")
#: what may be looked up in group threads (non read-only-tier askers): everyone sees the result, so only school-public things
GROUP_SAFE = ("school.day_status", "school.calendar_snapshot")
QUOTE_CAP = 600

# Chinese by design: the prompt and texts below produce replies the family reads.
PROMPT = """你是 Elsa,Alex 家的管家。家里的{name}对你刚才的回答不满意。请给出**正确的答案**,这段话会原样发给{name}。
规则:
- 只写答案本身:⛔ 提「纠错」「复核」、⛔ 说之前答错了或为什么错、⛔ 排期、编号、系统、代码这些;
- {voice}
- 事实只能来自下面的话题、代查结果和公认常识;家里的事(上学、课程、日历、通知)要用代查到的,查不到就直说没查到,⛔ 猜;
- 你什么都改不了、发不了、记不了,⛔ 说「帮您记下了 / 改好了 / 到时候提醒」;
- ⛔ 向{name}要材料、⛔ 让{name}去问别人{scope}。
【{name}原来问的】
{asked}
【被不满的那条回复】
{wrong}
【{name}的不满原话】
{text}
【话题里的消息(旧→新,标 * 的是被不满的那条回复)】
{thread}
【被不满那一轮的处理记录(代码记的)】
{turn}
【可代查的只读能力(要实时数据就写进 reads,代码以{name}的身份替你查完再问你一次;只有第一轮能查)】
{caps}
{extra}
只输出一个 JSON 对象:{{"answer": "给{name}的正确答案", "already_correct": false, "reads": [{{"cap": "能力 id", "args": {{}}}}]}}
already_correct:话题里不满那句**之后**机器人已经给了正确答案才写 true(那就不用再发),这时 answer 逐字摘那条回复里给出答案的原句。
不需要代查时 reads 写 []。"""

VOICE_RESTRICTED = "用简单的中文、口语,像当面跟老人家说话:称呼「您」,句子短,⛔ 表格、小标题、技术词;"
VOICE_ADULT = "用中文,先一句话直接回答,需要细节再分段;"
SCOPE_RESTRICTED = "(家里大人的私事、钱、邮件、在不在家这类例外:直接说「这个要问 Alex 哦」)"


def rules():
    """The read-only tier's output criteria live in services/feishu_bot/familyread (shared with the bot); scheduled-job processes must add the path themselves."""
    svc = str(REPO_ROOT / "services")
    if svc not in sys.path:
        sys.path.insert(0, svc)
    from feishu_bot import familyread as FR
    return FR


def name_of(case: dict) -> str:
    return S.NAMES.get(case.get("actor", ""), "家里人")


def profile(reg, actor_id: str):
    """Read-only-tier person → their tier; someone who can give commands → None. Unrecognized people get the strictest (empty list)."""
    a = reg.actor(actor_id)
    if a is not None and a.can_invoke:
        return None
    return reg.profile(a.profile) if a is not None else None


def is_restricted(reg, actor_id: str) -> bool:
    a = reg.actor(actor_id)
    return a is None or not a.can_invoke


def read_caps(reg, case: dict) -> list[str]:
    """Read-only capabilities that may be queried as the asker: doctor's allowlist ∩ (read-only tier list / school-public only in groups). The executor enforces by identity again."""
    from . import run as R
    ids = [c.id for c in reg.capabilities if c.kind == "read" and c.status == "enabled" and R.read_allowed(c.id)]
    if is_restricted(reg, case.get("actor", "")):
        p = profile(reg, case.get("actor", ""))
        return [i for i in ids if p is not None and i in p.capabilities]
    if case.get("chat_type") != "p2p":
        return [i for i in ids if i in GROUP_SAFE]
    return ids


def visible_turn(reg, case: dict, turn: dict) -> dict:
    """The part of that turn's record the asker may see: only their own turn (⛔ another person's turn in a group thread), capabilities limited to what they may query;
    in groups receipts / params are omitted entirely (they carry family calendar titles etc.)."""
    if not turn or turn.get("actor") != case.get("actor"):
        return {}
    caps = read_caps(reg, case)
    calls = [c for c in turn.get("calls") or () if c.get("cap") in caps]
    if case.get("chat_type") != "p2p" and not is_restricted(reg, case.get("actor", "")):
        calls = [{"cap": c.get("cap"), "status": c.get("status")} for c in calls]
    return {**turn, "calls": calls}


def scoped(res, reg, case: dict):
    """Trim lookup results to the visible scope before the asker step: in group threads (not read-only tier) keep only the school-public calendar fields."""
    if case.get("chat_type") == "p2p" or is_restricted(reg, case.get("actor", "")) or not isinstance(res, dict):
        return res
    inner = (res.get("receipt") or {}).get("result") if isinstance(res.get("receipt"), dict) else None
    body = inner if isinstance(inner, dict) else res
    return {k: v for k, v in body.items() if k in GROUP_FIELDS}


def outlet(text: str) -> str:
    """Plain-language exit, code templates only (⛔ no model rewrite, same path as Grandma's)."""
    from .. import plainout
    return plainout.answer_gate(text, rewrite=lambda _ask: "")


def unsupported(text: str) -> bool:
    """Clauses stating times / arrangements of family matters (honest "couldn't find whether there is school" doesn't count)."""
    FR = rules()
    return any(FR.FACT_CLAIM_RE.search(c) and not (UNKNOWN_RE.search(c) and not CLOCK_RE.search(c))
               for c in re.split(r"[,,。!!??;;\n]", text))


def problems(text: str, *, question: str, status: dict | None, day, today, basis: bool, restricted: bool = False,
             detail: bool = True) -> str:
    """Is the answer for the asker acceptable → "" / reason (fed back to the model)."""
    from ..gateway.exhaust import pushes_back
    from ..plainout import answer_problem
    from .advice import unverified_redo
    FR = rules()
    if len(re.sub(r"\s+", "", text)) < 2:
        return "answer 为空:直接回答问题"
    if m := FORBIDDEN_RE.search(text):
        return f"出现了「{m.group(0)}」:只写答案本身,⛔ 提纠错过程和编号"
    if restricted and (m := PRIVATE_RE.search(text)):
        return f"出现了大人的私事「{m.group(0)}」:⛔,这类只说「这个要问 Alex 哦」"
    if FR.DONE_CLAIM_RE.search(text):
        return "你什么都改不了:⛔ 说帮他记下 / 改好 / 到时候提醒"
    if hit := unverified_redo(text):
        return f"「{hit}」是叫他重做 / 换地方重发,没法复核能走通:⛔,只给答案"
    if pushes_back(text):
        return "answer 在向提问人要材料 / 说信息没存到:⛔,查不到就直说没查到"
    if FR.contradicts(text, status, day, today):
        return "和学校校历读到的上不上学反着说了:以校历为准"
    about = FR.family_data(question) or FR.FAMILY_DATA_RE.search(text)
    if not basis and about and unsupported(text):
        return "说了家里的事的时间 / 安排,但什么都没查到过:先用 reads 查;查不到就直说没查到"
    if not detail and about and CLOCK_RE.search(text):
        return "给了钟点,但查到的东西里没有出处:用 reads 查具体安排;查不到就直说几点没查到"
    return answer_problem(text) or ""


def _do_reads(reads: list, case: dict, deps, caps: list[str], course: bool = False) -> tuple[str, bool]:
    """Run as the asker → (text for the model, whether anything was read)."""
    if not deps.real:
        return "- 演练(dry-run)不代查", False
    from . import run as R
    lines, got = [], False
    for r in reads[:R.MAX_READS]:
        cap = str(r.get("cap") or "")
        args = r.get("args") if isinstance(r.get("args"), dict) else {}
        if cap not in caps or deps.read is None:
            lines.append(f"- {cap}:不能代查")
            continue
        try:
            res = deps.read(cap, {k: str(v) for k, v in args.items()}, case.get("pkind", ""), case.get("sender", ""))
        except Exception as e:  # tell the model honestly when one lookup fails
            lines.append(f"- {cap}:查失败({type(e).__name__})")
            continue
        res = scoped(res, deps.reg, case)
        # a school-day verdict is no basis for questions like "what time is class"
        got = got or (has_content(res) and not (cap == "school.day_status" and course))
        lines.append(f"- {cap} {json.dumps(args, ensure_ascii=False)} → {json.dumps(res, ensure_ascii=False, default=str)[:2000]}")
    return "\n".join(lines), got


def has_content(res) -> bool:
    """Real content was read (empty list / found=false doesn't count)."""
    if isinstance(res, dict) and isinstance(res.get("receipt"), dict):
        res = res["receipt"].get("result")
    if not isinstance(res, dict):
        return False
    lists = [res[k] for k in ("results", "events", "items", "messages", "matches") if k in res]
    return any(lists) if lists else res.get("found") is not False and bool(res)


def _school_status(question: str, case: dict, deps, caps: list[str], today):
    """Question about a given day → read the school calendar for school / no school (for code-checking the answer). Unrecognized campus note / calendar not published that far = unclear, ⛔ no conclusion."""
    FR = rules()
    day = FR.asked_day(question, today)
    if not day or "school.day_status" not in caps or deps.read is None or not deps.real:
        return day, None

    def read(cap: str, params: dict):
        res = deps.read(cap, params, case.get("pkind", ""), case.get("sender", ""))
        return scoped(res, deps.reg, case) if isinstance(res, dict) else {}
    try:
        res = read("school.day_status", {"date": day.isoformat()})
        if "open" not in res or FR.unsure_marker(res):
            return day, None
        if res["open"] and not FR.published(read("school.calendar_snapshot", {}), day):
            return day, None
    except Exception:  # broad catch is intentional -- unreadable = skip this check
        return day, None
    return day, res


FLOW = "doctor-answer"


class AnswerState(TypedDict, total=False):
    n: int                  # model calls so far
    verdict: str            # previous step's verdict (routing only looks at this)
    basis: bool             # usable basis was freshly read this time
    extra: str              # addition for the next model call (lookup results / rejection reason)
    why: str                # why no answer was produced
    data: dict              # this model call's output
    got: dict               # result {"state": "ready" / "already" / "none", …}; unset if none


class AnswerFlow:
    """Produce the corrected answer (graph doctor-answer): prepare → ask model ⇄ one lookup / send back for rewrite (at most MAX_CALLS) → sendable / already correct / none."""

    def __init__(self, case: dict, before: list, after: list, target: dict, deps, turn: dict):
        self.case, self.before, self.after = case, before, after
        self.target, self.deps, self.turn = target, deps, turn
        self.mat: dict = {}     # prepared material (this run only, ⛔ not in graph state)

    def prepare(self, s: AnswerState) -> AnswerState:
        from . import run as R
        FR, case, deps = rules(), self.case, self.deps
        name, restricted = name_of(case), is_restricted(deps.reg, case.get("actor", ""))
        asked = R.asked_text(self.before, self.target)
        question = "\n".join([asked, case.get("text", "")])
        if restricted and (FR.OFF_TOPIC_RE.search(question) or FR.wants_write(asked)):
            return {"verdict": "refused", "got": {"state": "none", "why": "问的是只读档不给看 / 办不了的事"}}
        owner = case.get("sender", "")
        caps = read_caps(deps.reg, case)
        first = next((m for m in reversed(self.before) if not m.get("from_bot")), {})
        when = R.RL.sent_at(first) or R.RL.sent_at(self.target) or float(case.get("ts") or deps.now())
        today = R.datetime.fromtimestamp(when, home_tz()).date()      # "tomorrow" is relative to the day they asked
        day, status = _school_status(question, case, deps, caps, today)
        course = FR.CF.is_course_question(question)
        self.mat = {"restricted": restricted, "question": question, "caps": caps, "today": today, "day": day,
                    "status": status, "course": course, "detail": False,
                    "history": "\n".join(str(m.get("text") or "") for m in self.before),
                    "later": "".join(str(m.get("text") or "") for m in R._this_round(self.after, owner)),
                    "prompt": {"name": name, "voice": VOICE_RESTRICTED if restricted else VOICE_ADULT,
                               "scope": SCOPE_RESTRICTED if restricted else "", "text": R.safe(case.get("text", "")),
                               "asked": R.safe(asked)[:QUOTE_CAP] or "(没读到)",
                               "wrong": R.safe(str(self.target.get("text") or ""))[:QUOTE_CAP] or "(没读到)",
                               "thread": R.safe(R._thread_text(self.before, self.after, self.target.get("id", ""), owner,
                                                               name=name)),
                               "turn": R.safe(R._turn_text(visible_turn(deps.reg, case, self.turn))),
                               "caps": "\n".join(f"- {c}:{deps.reg.capability(c).title[:60]}" for c in caps) or "(无)"}}
        extra = ("" if status is None
                 else f"【代码查到的校历】{day.isoformat()} {'要上学' if status.get('open') else '不上学'}\n")
        # basis is only what was freshly read now (the old turn is the one that got it wrong); a school-day verdict can't back other questions (what time is class)
        return {"verdict": "ready", "n": 0, "extra": extra, "basis": status is not None and not course}

    def ask(self, s: AnswerState) -> AnswerState:
        from . import run as R
        case, deps = self.case, self.deps
        task = AgentTask(name="doctor-answer", expect="json", required_keys=("answer",), tier=R.TIER, timeout_sec=600,
                         web=not self.mat["restricted"], no_search=self.mat["restricted"],   # Grandma's tier gets no web (agy skipped entirely)
                         prompt=PROMPT.format(**self.mat["prompt"], extra=s["extra"]))
        t0, n = deps.now(), s["n"] + 1
        res = deps.run_agent(task, chain=R.active_chain(t0))
        S.ledger_add({"ts": int(t0), "day": S.day(t0), "case": case["id"], "tier": "cloud", "backend": res.backend,
                      "ok": bool(res.ok), "attempts": res.summary()[:300], "seconds": round(deps.now() - t0, 1),
                      "what": "answer", "dry": not deps.real})
        if not res.ok or not isinstance(res.data, dict):
            return {"verdict": "failed", "n": n, "why": f"云端没出结果:{res.summary()[:200]}"}
        wants = n == 1 and bool(_wanted(res.data))
        return {"verdict": "reads" if wants else "said", "n": n, "data": res.data}

    def read(self, s: AnswerState) -> AnswerState:
        from . import run as R
        wanted = _wanted(s["data"])
        got, read_any = _do_reads(wanted, self.case, self.deps, self.mat["caps"], course=self.mat["course"])
        # clock times only count from reads other than school / no school and calendar lists: "there is school that day" ⛔ is no source for dismissal time
        self.mat["detail"] = read_any and any(r.get("cap") not in GROUP_SAFE for r in wanted)
        return {"extra": s["extra"] + f"【代码替你查到的(只能查这一次)】\n{R.safe(got)}\n",
                "basis": s["basis"] or read_any}

    def check(self, s: AnswerState) -> AnswerState:
        m, data = self.mat, s["data"]
        said = data["answer"].strip() if isinstance(data.get("answer"), str) else ""
        if data.get("already_correct") is True:      # then answer is a quoted sentence, ⛔ don't send it as a new answer
            if _quotes(said, m["later"]) and not rules().contradicts(said, m["status"], m["day"], m["today"]):
                return {"verdict": "done", "got": {"state": "already"}}
            why = "already_correct=true 但 answer 不是不满之后机器人那条里给出答案的原句:写 false,直接给正确答案"
        else:
            ans = outlet(said)
            why = problems(ans, question=f"{m['question']}\n{m['history']}", status=m["status"], day=m["day"],
                           today=m["today"], restricted=m["restricted"], detail=m["detail"] or not self.deps.real,
                           basis=s["basis"] or not self.deps.real)      # dry runs don't look up, ⛔ so don't judge "never checked"
            if not why:
                return {"verdict": "done", "got": {"state": "ready", "text": ans}}
        from . import run as R
        if s["n"] >= R.MAX_CALLS:
            return {"verdict": "done", "why": f"答案不合格:{why[:200]}"}
        return {"verdict": "retry", "extra": s["extra"] + f"【上一版不合格,改好再给】{why}\n"}

    @staticmethod
    def after_prepare(s: AnswerState) -> str:
        return "refused" if s.get("verdict") == "refused" else "ready"

    @staticmethod
    def after_ask(s: AnswerState) -> str:
        return s["verdict"] if s.get("verdict") in ("failed", "reads") else "said"

    @staticmethod
    def after_check(s: AnswerState) -> str:
        return "retry" if s.get("verdict") == "retry" else "done"

    def build(self):
        return FG.build(AnswerState, {n: getattr(self, n) for n in ("prepare", "ask", "read", "check")},
                        entry="prepare", name=FLOW, edges=[("read", "ask")],
                        branches={"prepare": (self.after_prepare, {"refused": FG.END, "ready": "ask"}),
                                  "ask": (self.after_ask, {"failed": FG.END, "reads": "read", "said": "check"}),
                                  "check": (self.after_check, {"retry": "ask", "done": FG.END})})


def _wanted(data: dict) -> list:
    reads = data.get("reads")
    return [r for r in reads if isinstance(r, dict) and r.get("cap")] if isinstance(reads, list) else []


def graph():
    """Compiled graph (for doc reconciliation / tests; real runs go through correct)."""
    return AnswerFlow({"id": "dc-x"}, [], [], {}, None, {}).build()


def correct(case: dict, before: list, after: list, target: dict, deps, turn: dict) -> tuple[dict | None, str]:
    """→ ({"state": "ready", "text"} / {"state": "already"} / {"state": "none", "why"}, "") or (None, reason)."""
    final = AnswerFlow(case, before, after, target, deps, turn).build().invoke({})
    got = final.get("got")
    return (got, "") if got else (None, final.get("why", ""))


def _quotes(said: str, later: str) -> bool:
    """Model says "already answered correctly later": the quoted sentence really is in a bot reply after the complaint, and isn't a placeholder like "let me look again"."""
    q = re.sub(r"\s+", "", said)
    return len(q) >= 6 and not HOLDING_RE.search(q) and q in re.sub(r"\s+", "", later)


# ------------------------------------------------------------------ for Alex

FAILED_ZH = {"failed": "没处理成", "stuck": "排期一直没进库", "unknown": "结果不明", "capped": "今天纠错名额用完了,没处理",
             "lost": "话题里找不到那句,没处理"}
ACTION_ZH = {"created": "新建", "noted": "并进已有的单", "reopened": "重开"}


def _quote(text: str) -> str:
    from . import run as R
    t = R.safe(str(text or "")).replace("`", "'").strip()
    return (t[:QUOTE_CAP] + "…") if len(t) > QUOTE_CAP else t


def _answer_line(name: str, fix: dict) -> str:
    state = fix.get("state")
    if state == "sent":
        return f"已发给{name}:\n{_quote(fix.get('text'))}"
    if state == "already":
        return f"Elsa 后面那条已经答对了,没再给{name}发。"
    if state in ("sending", "unknown"):
        return f"发给{name}的结果不明(可能已送到,⛔ 没重发):\n{_quote(fix.get('text'))}"
    return f"没给出来,{name}那边什么都没收到" + (f"({_quote(fix.get('why'))})" if fix.get("why") else "") + "。"


def owner_card(case: dict, pending: dict) -> tuple[str, str]:
    """→ (title, body). pending = {"status": the item's final state, "log": reason}."""
    from . import run as R
    name, ctx, res = name_of(case), case.get("ctx") or {}, case.get("result") or {}
    where = "单聊" if case.get("chat_type") == "p2p" else "群里"
    cause = (f"{R.CAUSES.get(res.get('cause'), '别的原因')} —— {_quote(res.get('analysis'))}" if res.get("cause")
             else "没分析出来")
    bid = case.get("backlog")
    ticket = (f"{bid}({ACTION_ZH.get(case.get('backlog_action'), '已记')}):{_quote(res.get('title'))}" if bid else "没建")
    parts = [f"**谁问的**:{name}(Elsa {where})",
             f"**原问题**:{_quote(ctx.get('question')) or '(没读到)'}",
             f"**不满原话**:{_quote(case.get('text'))}",
             f"**错的回答**:{_quote(ctx.get('wrong')) or '(没读到)'}",
             f"**纠正后的回答**:{_answer_line(name, case.get('fix') or {})}",
             f"**根因**:{cause}",
             f"**建的单**:{ticket}"]
    if pending.get("status") != "filed":
        parts.append(f"**没走完**:{FAILED_ZH.get(pending.get('status'), pending.get('status'))} —— {_quote(pending.get('log'))}")
    return f"{name}问的事 Elsa 答错了", "\n\n".join(parts)


def record_mistake(case: dict) -> None:
    """Mistake-book sample (Grandma's messages used to be excluded; now sampled and tagged with actor). Only wrong answers that have a correction."""
    from ..agents import mistakebook as MB
    ctx, fix, res = case.get("ctx") or {}, case.get("fix") or {}, case.get("result") or {}
    if fix.get("state") != "sent" or not ctx.get("wrong") or not ctx.get("question"):
        return
    MB.safe_record(signal=MB.SIGNAL_PUSHBACK, source="doctor:family", question=ctx["question"],
                   messages=[{"role": "user", "content": ctx["question"]}], qwen_output=ctx["wrong"],
                   final_answer=fix.get("text", ""), reason=str(res.get("analysis") or "")[:300],
                   meta={"thread": case.get("thread", ""), "message_id": case.get("mid", ""),
                         "actor": case.get("actor", ""), "case": case["id"]})
