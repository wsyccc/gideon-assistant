"""Self-healing for stuck dispatch items (ideas borrowed from dev-harness fault-selfheal-gate / review-stall-gate, not imported).

When an item isn't verified (blocked / unverified), **code** classifies the cause (⛔ never left to the model) and self-heals quietly when possible:
  REVIEW    review still has unfixed high/medium → redispatch the same item to "keep fixing + re-review" (convergence gate: 2 consecutive rounds with zero commits or no decrease → stop and report)
  TRANSIENT rate limit / timeout / network / flakiness → back off and retry next tick (persistence gate: report once only after the same fault identity persists N ticks)
  DEPLOY    finishing deploy steps (restart services / generated files) → run automatically, read back, then dispatch a finishing round
  SESSION   the block says it's something the main / repair session can do ("需主会话…", needs the main session) → hand to a repair session, ⛔ don't push the owner
  AWAIT_LIVE code is live and only real-event acceptance remains ("等实测:" awaiting live test, "下次充电时看…" check at the next charge) → no "stuck" card; one plain sentence on what to check next time
  HUMAN     needs the owner (login / authorization / payment / public exposure / a decision, and anything unrecognized) → push a plain-language card right away
This module holds only criteria and bookkeeping (pure functions + state-dir JSON); starting sessions and pushing are done by dispatch.py.
The ledger lives in `<dispatch state dir>/heal/`: ledger.json (per fault identity), daily.jsonl (self-heals / recoveries, daily summary only).
"""
# Parsers below match Chinese block / verification text written by dev sessions and dispatch, and the card texts are Chinese
from __future__ import annotations
# pushes read by the owner on Lark (plain-language rule) — both Chinese by design. Comments and docstrings are English.

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

REVIEW, TRANSIENT, DEPLOY, HUMAN = "review", "transient", "deploy", "human"
SESSION, AWAIT_LIVE = "session", "await_live"       # bl-aefcd7cb
WAIT = "waiting"                                    # waiting on another item / another repo, not the owner's business
#: A domain dev session landed changes it doesn't own (dispatch verification failure kind, criterion landcheck): no text classification, hand straight to the main session + block
FOREIGN = "foreign_landed"
#: Self-heal path categories (every push point in the declaration gate config/selfheal_declarations.toml must pick one)
DECLARED_KINDS = ("persist", "own", "human", "known")

MAX_STALL_ROUNDS = 2          # this many consecutive rounds with zero commits / no decrease in unfixed count → stop self-healing and report
MAX_HEAL_ROUNDS = 6           # hard cap on self-heal rounds for one item (prevents infinite loops)
PERSIST_BEATS = 3             # report only after the same fault identity persists this many ticks
BACKOFF_MIN = (5, 15, 45)     # transient-fault backoff (minutes) by consecutive failed ticks; the last step repeats
#: With these verification failures present ⛔ never judge "awaiting live test" (code isn't really live / not cleanly landed); values reconcile with dispatch failure kinds (tests/test_selfheal_route.py)
#: (blocked items always carry "未 done / 缺实测" (not done / no live test); those two don't count)
LIVE_BLOCKERS = ("dirty", "not_pushed", "git_error", "service_stale", "review_blockers")
MAX_FIX_TRIES = 2             # max repair-session handoffs per item; still stuck on the main-session side → hand to the main session (leave a note, ⛔ don't push the owner)

_HUMAN = re.compile(r"登录|授权|付费|购买|订阅|公网暴露|暴露到公网|拍板|控制台|需要\s*alex|要\s*alex|alex\s*(?:决定|确认|在场|点)|"
                    r"手机上点|设备上点|密码|验证码|2fa|captcha|人工|权限(?:申请|开通|不足|缺)|要.{0,8}权限|permission denied|forbidden|"
                    r"login required|sign[ -]?in|不可回滚|通知到\s*sam", re.I)
_TRANSIENT = re.compile(r"限流|rate[ -]?limit|\b429\b|\b50[234]\b|超时|timed? ?out|timeout|网络|连不上|connection (?:reset|refused|error)|"
                        r"temporar|抖动|flaky|会话没起来|overloaded|稍后重试|try again|unavailable|被掐", re.I)
_REVIEW = re.compile(r"(?:dev-?review|审查|复审|review).{0,40}(?:high|medium|未修)|未修的?\s*high|high/medium|review_blockers", re.I)
_DEPLOY = re.compile(r"service_stale|常驻服务还在跑旧版本|重启(?:服务|bot|pm2|feishu)?|pm2 restart|deploy reload|"
                     r"生成物(?:漂移|没生成|过期)|gen --check|autosync|迁移|migrate", re.I)
#: "Hard" things only the owner can do (generic phrases like "需要 Alex / 人工" (needs Alex / a human) removed): a hit means no repair-session handoff and no awaiting-live
_HUMAN_STRONG = re.compile(r"登录|授权|付费|购买|订阅|公网暴露|暴露到公网|拍板|控制台|手机上点|设备上点|密码|验证码|2fa|captcha|"
                           r"权限(?:申请|开通|不足|缺)|要.{0,8}权限|permission denied|forbidden|login required|sign[ -]?in|"
                           r"不可回滚|通知到\s*sam|花钱|控车|公网|对外(?:启用|开放)|打扰家人", re.I)
#: Text explicitly asks the owner to act (SESSION is not handed to a repair session; the awaiting-live "需要 Alex 下次充电时看" (Alex to check at the next charge) doesn't count — it goes to AWAIT_LIVE)
_ALEX_ASK = re.compile(r"(?:需|需要|要|请|必须|等)\s*alex|alex\s*(?:本人|决定|确认|在场|点|登)", re.I)
#: The block says it's something the main / repair session can do (convention: block text starts with "主会话:", main session:)
_SESSION = re.compile(r"(?:需|需要|要|请|交给?|等|由)\s*(?:主会话|修复会话)|主会话(?:来|去)?(?:执行|做|处理|切换|操作|补|跑|重启)"
                      r"|主会话才能|(?:^|block:\s*|[;\uff1b]\s*)主会话[:\uff1a]", re.I | re.M)
#: Only real-event acceptance remains (convention: block text "等实测:<one plain sentence>")
_LIVE = re.compile(r"等实测[:\uff1a]|真插枪|真实(?:事件|使用|场景)(?:验收|发生)|等(?:下次|真实).{0,12}(?:验收|发生)"
                   r"|下次.{0,12}(?:时|的时候).{0,8}(?:看|留意|对照|确认)|只差.{0,10}(?:真实|实测|实机)")
_LIVE_ASK = (re.compile(r"等实测[:\uff1a]\s*([^\u3002;\uff1b\n]+)"),
             re.compile(r"(下次.{0,12}(?:时|的时候).{0,8}(?:看|留意|对照|确认)[^,\uff0c\u3002;\uff1b(\uff08\n\u2014]*)"))
#: Waiting for another item / repo to finish first (such text used to be pushed as "unrecognized → needs the owner"):
#: "依赖 / 等 / 先" before an item id, "之后 / done 后" after it, "前置没清完", waiting on some repo. Owner named / hard human action / awaiting-live are judged separately, not here
_WAITING = re.compile(r"(?:依赖|等待?|排在|需先|要先|先等)\s*[^,\uff0c;\uff1b\u3002\n]{0,12}?bl-[0-9a-f]{8}"
                      r"|bl-[0-9a-f]{8}[^,\uff0c;\uff1b\u3002\n]{0,12}?(?:之后|做完后|完成后|落地后|done\s*后)"
                      r"|前置(?:事项|条件)?\s*(?:没|未|还没|尚未)\s*(?:清|做|完|好)"
                      r"|(?:等|待|依赖)[^,\uff0c;\uff1b\u3002\n]{0,16}?(?:号池仓|本地模型仓|公开仓|别的仓|另一个仓|外部仓|model_accounts|local_llm|agent-dev-harness|dev-harness\s*(?:那边|的仓))")
_NUM = re.compile(r"/\S*|[0-9a-f]{8}-[0-9a-f-]{27}|\S*\d\S*")      # paths / uuids / words with digits change every retry and are excluded from the fault identity
_BLOCKERS = re.compile(r"还有\s*(\d+)\s*条未修")

#: The dev workflow gates' own blockers (design decision: a gate tripping isn't a reason to stop — keep fixing; don't report to the owner):
#: (gate name, criterion). A session block / failed verification mentioning these ≠ the owner must act → auto-redispatch with the original text; report only after PROCESS_REPORT_AT times
PROCESS = "process_gate"
PROCESS_REPORT_AT = 3
NOT_PUSHED = "没推上主线"         # gate name in plain words (shown on owner cards; ⛔ not "origin/main", which the notification outlet would mask as jargon / send for rewriting)
#: "Not pushed" only counts definite cases like rc 1 / not-landed; unjudgeable landed (rc 2 / unknown) ⛔ doesn't — the redispatch prompt will tell it to push again
PROCESS_GATES = (
    ("dev-review 计轮", re.compile(r"只计.{0,4}轮|计为完整复审|计轮|才复审\s*\S{0,3}\s*轮|满\s*\S{0,2}\s*轮后才能|复审(?:轮数|次数)不够"
                                 r"|审查(?:轮数|计轮)", re.I)),
    ("backlog defer 被拒", re.compile(r"defer.{0,12}(?:拒|不让|不放|失败|refus|reject)|(?:拒绝?|不让).{0,6}defer", re.I)),
    ("done 闸不放", re.compile(r"done\s*闸.{0,6}(?:拒|不放|没放|不过|拦)|(?:不能|无法|没法|不让).{0,24}?(?:报|标|写)\s*done"
                              r"|(?:backlog\s*)?done.{0,8}(?:被拒|拒绝|拒收|不放行|没放行|过不了)", re.I)),
    (NOT_PUSHED, re.compile(r"not-?landed|landed.{0,12}?(?:未(?!知)|没(?:有|推|进|在|上)|不在|rc\s*=?\s*1\b)"
                            r"|未(?:进|在|推到?|推送到?)\s*origin|没推(?:到|上)?\s*origin|origin/\S+\s*上没有"
                            r"|push.{0,10}(?:被拒|rejected)", re.I)),
    ("pre-push 没过", re.compile(r"pre-?push.{0,30}(?:flaky|偶发|不稳|超时|红|失败|没过|排队|等锁|rc\s*75)", re.I)),
)
#: Unjudgeable push state (landed rc 2 / unknown): even with "push 被拒" (push rejected) in the same text ⛔ it doesn't count as not pushed — the redispatch prompt tells it to push again
_PUSH_UNKNOWN = re.compile(r"landed.{0,16}?(?:rc\s*=?\s*2\b|判不了|unknown)|\bunknown\b.{0,16}判不了", re.I)
#: Sessions blocked on these gates often have zero commits (only round count / handoff / done missing): judged before the REVIEW convergence gate, ⛔ never reported as "not converging"
REVIEW_GATES = ("dev-review 计轮", "backlog defer 被拒", "done 闸不放")
#: A human-action word immediately preceded by these = describing a defect / saying it's not needed ("旧预览误授权" old preview wrongly authorized, "无需登录" no login needed), not asking the owner to act
_NOT_ASK = re.compile(r"(?:误|错|越|免|无需|无须|不需要?|不用|不必|绕过|防止?|避免)\s*$")
#: Stated to happen after go-live / release ("待发布后验收", accept after release): not a blocker now. Only the comma clause containing the human-action word is considered (⛔ across commas: in "旧功能待发布后
#: 验收，但现在需要 Alex 登录授权" (old feature accepted after release, but Alex must log in now) the second half is a real ask); across clauses only an immediately adjacent "…上线后，再 / 才…" (after go-live, then) lead-in counts
_LATER = re.compile(r"待\s*(?:上线|发布|推送|合并|部署)|(?:上线|发布|推送|合并|部署|修完)(?:并\S{0,4}?)?(?:之?后|以后)\s*(?:再|才)")
_LATER_LEAD = re.compile(r"(?:上线|发布|推送|合并|部署|修完)(?:并\S{0,4}?)?(?:之?后|以后)\s*$")
_THEN = re.compile(r"^\s*(?:再|才)")


@dataclass(frozen=True)
class Cause:
    kind: str
    why: str            # matched fragment (for humans / bookkeeping)


def classify(text: str, problem_kinds: tuple[str, ...] = ()) -> list[Cause]:
    """Block / verification-failure text + failure kinds → list of causes (order = REVIEW, DEPLOY, SESSION, AWAIT_LIVE, TRANSIENT, HUMAN).
    One text can match several classes (e.g. needs a Lark permission + a restart) — the self-healable parts run automatically, and HUMAN decides whether a report is still needed.
    Nothing matched → [HUMAN] (unrecognized isn't guessed; reported right away)."""
    out: list[Cause] = []

    def hit(kind: str, rx: re.Pattern, extra: bool = False) -> None:
        m = rx.search(text or "")
        if m or extra:
            out.append(Cause(kind, (m.group(0) if m else kind)[:60]))
    hit(REVIEW, _REVIEW, "review_blockers" in problem_kinds)
    hit(DEPLOY, _DEPLOY, "service_stale" in problem_kinds)
    hit(SESSION, _SESSION)
    hit(AWAIT_LIVE, _LIVE)
    hit(TRANSIENT, _TRANSIENT)
    hit(HUMAN, _HUMAN)
    return out or [Cause(HUMAN, "unclassified")]


def waiting_on(text: str) -> str:
    """The blocker is waiting for another item / repo to finish first (→ the matched span, empty = no). Text that also names the owner / a hard human action (login / authorization / decision…) /
    awaiting-live does not count (those still need a look). Pure code, ⛔ no model guessing."""
    m = _WAITING.search(text or "")
    if not m or _HUMAN_STRONG.search(text or "") or _ALEX_ASK.search(text or "") or _LIVE.search(text or ""):
        return ""
    return m.group(0)[:60]


def process_gates(text: str) -> list[str]:
    """Dev workflow gate names stuck in the text (in PROCESS_GATES order; empty = none)."""
    return [name for name, rx in PROCESS_GATES if rx.search(text or "")]


def gates_for(text: str, problem_kinds: tuple[str, ...] = ()) -> list[str]:
    """Text + verification failures (`not_pushed` = not pushed) → stuck workflow gate names (deduped, order kept; shared by decide and the dispatch redispatch prompt).
    If the push state is unjudgeable (text `_PUSH_UNKNOWN` / verification `git_error`), "not pushed" is removed: unjudgeable ≠ not pushed, ⛔ give the correct path of pushing again."""
    gates = process_gates(text) + ([NOT_PUSHED] if "not_pushed" in problem_kinds else [])
    if "git_error" in problem_kinds or _PUSH_UNKNOWN.search(text or ""):
        gates = [g for g in gates if g != NOT_PUSHED]
    return list(dict.fromkeys(gates))


_ASK_ANY = re.compile("|".join(f"(?:{rx.pattern})" for rx in (_HUMAN, _HUMAN_STRONG, _ALEX_ASK)), re.I)


def real_asks(text: str) -> list[str]:
    """Clauses where the owner really must act / decide now (login and authorization, physical actions, product trade-offs, spending money / public exposure / irreversible actions).
    Each human-action word (`_HUMAN` / `_HUMAN_STRONG` / `_ALEX_ASK`) is checked, excluding: an immediately preceding negation / defect word (`_NOT_ASK`: "误授权", wrongly authorized);
    a comma clause stating it happens after go-live / release (`_LATER`), or one starting with "再 / 才" (then) right after "…上线后，" (after go-live; `_LATER_LEAD`) —
    only acceptance-type items are exempt; clauses with strong asks like login / authorization / decisions (`_HUMAN_STRONG`) still count: "需要 Alex 登录以便发布后再验收" (Alex must log in for post-release acceptance)
    needs a login now.
    At most one per sentence (。/ ; / newline); returns the containing comma clause."""
    out: list[str] = []
    for sent in re.split(r"[。;；\n!?！？]", text or ""):
        for m in _ASK_ANY.finditer(sent):
            if _NOT_ASK.search(sent[:m.start()]):
                continue
            a = max(sent.rfind(",", 0, m.start()), sent.rfind("，", 0, m.start())) + 1
            ends = [i for i in (sent.find(",", m.end()), sent.find("，", m.end())) if i >= 0]
            clause = sent[a:min(ends) if ends else len(sent)]
            later = _LATER.search(clause) or (_THEN.search(clause) and _LATER_LEAD.search(sent[:max(a - 1, 0)]))
            if later and not _HUMAN_STRONG.search(clause):   # "later" only exempts acceptance; login / authorization / decisions are still reported
                continue
            out.append(clause.strip())
            break
    return out


def blocker_count(text: str) -> int | None:
    m = _BLOCKERS.search(text or "")
    return int(m.group(1)) if m else None


def fault_id(item: str, kind: str, text: str) -> str:
    """Fault identity = item id + class + hash of the text with digits removed (same fault with changed counters / timestamps stays the same identity)."""
    norm = _NUM.sub("#", (text or "").strip())[:200]
    return f"{item}:{kind}:{hashlib.sha1(norm.encode()).hexdigest()[:8]}"


def now() -> datetime:
    return datetime.now(timezone.utc)


class Ledger:
    """One JSON in the state dir: bookkeeping per fault identity."""

    def __init__(self, sdir: Path, clock: Callable[[], datetime] = now):
        self.dir = Path(sdir) / "heal"
        self.path = self.dir / "ledger.json"
        self.clock = clock

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save(self, d: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")       # per-pid name so concurrent writes don't share a temp file
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def _rmw(self, fn):
        """The whole read-modify-write runs under one blocking lock (the ledger is shared across processes: dispatch queue / tick resend). fn(d) → return value."""
        with self.lock("ledger", block=True):
            d = self._load()
            out = fn(d)
            self._save(d)
            return out

    def get(self, fid: str) -> dict:
        return self._load().get(fid, {})

    def _rec(self, d: dict, fid: str) -> dict:
        return d.setdefault(fid, {"first": self.clock().isoformat(timespec="seconds"), "beats": 0, "reported": False,
                                  "rounds": []})

    def update(self, fid: str, **kw) -> dict:
        def f(d):
            rec = self._rec(d, fid)
            rec.update(kw)
            return dict(rec)
        return self._rmw(f)

    def beat(self, fid: str, item: str, kind: str, note: str) -> dict:
        """Record one "still not fine" tick: beats+1, return the record."""
        def f(d):
            rec = self._rec(d, fid)
            rec.update(item=item, kind=kind, note=note[:200], beats=rec.get("beats", 0) + 1,
                       last=self.clock().isoformat(timespec="seconds"))
            return dict(rec)
        return self._rmw(f)

    def busy_beat(self, fid: str) -> dict:
        """This tick was "service busy, not restarted": roll back the tick decide just recorded (doesn't count as a deploy failure), record busy+1 instead, return the record."""
        def f(d):
            rec = self._rec(d, fid)
            rec.update(beats=max(0, rec.get("beats", 0) - 1), busy=rec.get("busy", 0) + 1)
            return dict(rec)
        return self._rmw(f)

    def add_round(self, fid: str, item: str, head: str, blockers: int | None) -> dict:
        def f(d):
            rec = self._rec(d, fid)
            rec["rounds"] = list(rec.get("rounds", [])) + [
                {"at": self.clock().isoformat(timespec="seconds"), "head": head, "blockers": blockers}]
            rec.update(item=item, kind=REVIEW, beats=len(rec["rounds"]) - 1)
            return dict(rec)
        return self._rmw(f)

    def drop(self, fid: str) -> None:
        """Delete one fault record (no-op without writing if absent)."""
        if fid not in self._load():
            return

        def f(d):
            d.pop(fid, None)
        self._rmw(f)

    def mark_reported(self, fid: str) -> None:
        self.update(fid, reported=True)

    def clear_item(self, item: str, how: str = "recovered") -> list[str]:
        """This item is fine (verified): all its fault records → written to daily (recovered) and removed from the ledger. Returns the cleared identities."""
        def f(d):
            gone = [x for x in d if x.startswith(item + ":")]
            for x in gone:
                self.daily(how, item=item, fault=x, beats=d[x].get("beats", 0), rounds=max(len(d[x].get("rounds", [])) - 1, 0))
                d.pop(x)
            return gone
        return self._rmw(f)

    def lock(self, name: str, block: bool = False):
        """Cross-process mutex: `with ledger.lock("summary") as got:` (non-blocking; got=False means another process is doing it, skip);
        block=True waits until acquired."""
        import contextlib
        import fcntl

        @contextlib.contextmanager
        def cm():
            self.dir.mkdir(parents=True, exist_ok=True)
            fh = (self.dir / f"{name}.lock").open("w")
            try:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | (0 if block else fcntl.LOCK_NB))
                except BlockingIOError:
                    yield False
                    return
                yield True
            finally:
                fh.close()
        return cm()

    # ---- Human-action notifications that failed to send (resent on the next tick; must never be silently lost)
    def unsent_add(self, item: str, fid: str, head: str, body: str) -> None:
        with self.lock("unsent", block=True):            # same lock as flush_unsent's read-push-rewrite: newly appended entries are never overwritten
            with (self.dir / "unsent.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"item": item, "fid": fid, "head": head, "body": body}, ensure_ascii=False) + "\n")

    def unsent_all(self) -> list[dict]:
        try:
            return [json.loads(x) for x in (self.dir / "unsent.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        except OSError:
            return []

    def unsent_set(self, rows: list[dict]) -> None:
        (self.dir / "unsent.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")

    # ---- Daily summary (self-heals / recoveries only go here, never as direct messages)
    def daily(self, kind: str, **fields) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        rec = {"at": self.clock().isoformat(timespec="seconds"), "kind": kind, **fields}
        with (self.dir / "daily.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _sent_lines(self) -> int:
        try:
            return int((self.dir / "daily.sent").read_text().strip())
        except (OSError, ValueError):
            return 0

    def daily_pending(self) -> list[dict]:
        """Watermark = number of rows already summarized (not a timestamp: new rows appended within the same second aren't filtered by mistake)."""
        p = self.dir / "daily.jsonl"
        if not p.exists():
            return []
        lines = [x for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
        return [json.loads(x) for x in lines[self._sent_lines():]]

    def daily_mark_sent(self, rows: list[dict]) -> None:
        """Advance only by "the number of rows read in this batch"; rows appended between reading and marking stay for next time."""
        if rows:
            (self.dir / "daily.sent").write_text(str(self._sent_lines() + len(rows)), encoding="utf-8")


@dataclass
class Decision:
    action: str                 # redispatch / retry_later / deploy / human / stall / quiet / handoff (to the main session, no owner push)
    #                             fix (to a repair session) / await_live (awaiting live test, no "stuck" card)
    kind: str                   # REVIEW / TRANSIENT / DEPLOY / HUMAN
    note: str = ""
    retry_at: str = ""          # retry_later: earliest redispatch time (ISO)
    tried: list[str] = field(default_factory=list)
    fid: str = ""               # for pushes: "report a period only once"
    edge: bool = False          # egress-network blocker (Cloudflare block): not counted as a consecutive queue failure
    ask: str = ""               # the plain "what you need to do" sentence in owner pushes (empty = taken from the blocker)
    who: str = ""               # the "who is handling it" sentence in owner pushes (empty = default per class)
    reported: bool = False      # await_live: the awaiting-live reminder for this item was already pushed → not again


def stalled(rounds: list[dict]) -> bool:
    """Convergence gate: MAX_STALL_ROUNDS consecutive rounds with "no new commits" or "unfixed count not decreasing" → True.
    rounds[0] is the baseline before self-healing; one snapshot per round after (head, blockers), compared pairwise."""
    bad = 0
    for prev, cur in zip(rounds, rounds[1:]):
        pb, cb = prev.get("blockers"), cur.get("blockers")
        no_progress = cur.get("head") == prev.get("head") or (pb is not None and cb is not None and cb >= pb)
        bad = bad + 1 if no_progress else 0
    return bad >= MAX_STALL_ROUNDS


def backoff_minutes(beats: int) -> int:
    return BACKOFF_MIN[min(max(beats, 1), len(BACKOFF_MIN)) - 1]


#: how park text shows a Cloudflare block page: the fixed marker relay writes + a few sentences of the page itself. ⛔ This is not account-fault judgement (account / rate limit / auth criteria live in the pool,
#: `quota.is_cloudflare` / `classify_text.cloudflare`): it reads blocker text dispatch assembled itself and must be synchronous, offline and independent of pool reachability (mistaking it for a human
#: action while the pool is down would push the owner), so this copy stays, used only by self-heal to judge "is the blocker a block page" and strip boilerplate.
_CF_PAGE = (r"attention\s+required!?\s*\|\s*cloudflare|just\s+a\s+moment\.\.\.|sorry,\s+you\s+have\s+been\s+blocked"
            r"|cloudflare\s+ray\s+id")


def is_cloudflare_block(text: str) -> bool:
    """The blocker is a Cloudflare 403 block page (marker written by relay after backoff / raw text) → True."""
    from . import quota as Q
    t = text or ""
    return bool(re.search(re.escape(Q.CF_BLOCK_TAG) + "|" + _CF_PAGE, t, re.I)
                or (re.search(r"cf-ray|cf[-_]chl", t, re.I) and re.search(r"\b403\b", t)))     # a bare cf-ray / cf-chl counts only with 403 (401 with cf-ray is still an auth failure)


#: Clauses of the blocker text containing Cloudflare (split on ; / ； / newline): removed before judging "are there other real blockers" (words like captcha in the block page HTML aren't human actions)
#: Boilerplate from the block page itself (⛔ not deleted by whole clause: a real ask like "同时需要 Alex 授权" (also needs Alex's authorization) in the same clause must stay)
_CF_PAGE_NOISE = (r"<[^>]*>|cf-ray:?\s*[0-9a-f]+(?:-\w+)?|cf[-_]chl\S*|\bfailed\s+to\s+authenticate\.?|\bapi\s+error:?\s*403\b"
                  r"|(?:please\s+)?(?:complete|solve|pass)\s+(?:the\s+)?(?:captcha|security\s+check|challenge)"
                  r"|(?:please\s+)?enable\s+(?:javascript|cookies)(?:\s+and\s+(?:javascript|cookies))?")


def _cf_noise() -> re.Pattern:
    """What to strip from block-page clauses: the same block-page criterion as `is_cloudflare_block` + block-page boilerplate."""
    from . import quota as Q
    return re.compile(re.escape(Q.CF_BLOCK_TAG) + "|" + _CF_PAGE + "|" + _CF_PAGE_NOISE + r"|cloudflare", re.I)


def _relay_note() -> re.Pattern:
    """Fixed reason written by relay: the parenthesis is removed only for exactly the `Q.CF_BLOCK_WHY` sentence; if it contains anything else (a human ask) the whole segment stays."""
    from . import quota as Q
    why = "|".join(re.escape(w) for w in (Q.CF_BLOCK_WHY, _LEGACY_CF_WHY))
    return re.compile(re.escape(Q.CF_BLOCK_TAG) + r"(?:[:\uff1a]\s*(?:still blocked after \d+ backoff retries|退避重试\s*\d+\s*次仍被拦)(?:\s*[(\uff08](?:" + why + r")[)\uff09])?)?")


#: Parenthetical sentence written by an older relay version (followed by block-page text); still present in old park records
_LEGACY_CF_WHY = "不是号的问题,稍后重试"


#: Boilerplate dispatch puts into blockers: verification failures like "item not done / dirty tree / not pushed" are consequences of the block, not separate causes
#: (labels reconcile with dispatch.KIND_LABEL; tests/test_cloudflare_block.py locks drift). git failures / unreadable backlog etc. aren't here → count as other causes.
CONSEQ_LABELS = ("未 done", "工作树脏", "未在 origin", "缺实测", "缺知识回执")
_CONSEQ = re.compile(r"^(?:(?:" + "|".join(map(re.escape, CONSEQ_LABELS)) + r")[:\uff1a](?!读不到排期)"
                     r"|工作树不干净[:\uff1a]|有\s*\d+\s*个提交没推到|排期(?:状态是|没\s*done))")
_BOILER = re.compile(r"[(\uff08]worktree 留着[:\uff1a][^)\uff09]*[)\uff09]|核验没过(?:,修复\s*\d+\s*轮仍不过)?[:\uff1a]"
                     r"|\bblocked:\s*(?:auth\b)?|认证失败,需要人处理[:\uff1a]")   # an older relay wrote the block page as an auth failure
#: Hard errors that count as real faults in any clause (never in block-page boilerplate)
_HARD_FAULT = re.compile(r"no space left|enospc|disk (?:is )?full|磁盘(?:已经?)?(?:满|空间)|out of memory|\boom\b|内存不足"
                         r"|read-only file system|只读文件系统|i/o error|input/output error|segmentation fault", re.I)
_CJK = re.compile(r"[\u4e00-\u9fff]")
_CLAUSE = re.compile(r"[;；]|[(（]另[:：]")      # ⛔ don't split on newlines: lines of a multi-line block page carry no marker
_EMPTY = re.compile(r"[\s\W_]*")
#: Older dispatch joined dirty-tree porcelain lines with "; ": a clause right after a dirty-tree clause that is exactly one porcelain line counts as the same consequence
#: Unquoted paths only match whole ASCII runs without spaces (git quotes spaces / non-ASCII by default). Anything uncertain is never swallowed = over-report human asks (the safe direction):
#: "A required permission is missing for config.py" and "?? 待授权" (pending authorization) are still reported; old records with quotePath off over-report
_PATH = r'(?:"(?:[^"\\]|\\.)*"|[!#-:<-~]+)'
_PORCELAIN = re.compile(r"[ MTADRCU?!]{1,2}\s+" + _PATH + r"(?:\s+->\s+" + _PATH + r")?")
_DIRTY = re.compile(r"(?:工作树脏[:\uff1a]\s*)?工作树不干净[:\uff1a]")


#: Openers of recognized wrap-up boilerplate clauses in awaiting-live text: code is live / tests / live test / knowledge / tell me when you've looked…; unrecognized clauses = human asks
_LIVE_OK_HEAD = re.compile(r"(?:代码|改动|修复|提交|第.块)?(?:已|都已|全部已)(?:上线|推|合|部署|在\s*origin|收口)|代码在\s*origin"
                           r"|测试|单测|回归|mutate|变异|实测|知识|部署|提交|commit|evidence|证据|说明书|功能卡|progress"
                           r"|dev-?review|其[余它他]|看完|对就|就可以收口|收口|待\s*alex[:\uff1a]\s*无|对照|留意|确认|核对", re.I)
#: Fault words that disqualify a boilerplate clause (the "红绿" (red/green) in "mutate 15 处红绿" doesn't count)
_LIVE_FAULT = re.compile(r"尚未|未完成|没完成|还没|没有?(?:跑|做|写|推|上线|部署|完成|通过)|未(?:跑|做|写|推|上线|部署|通过)|待补|待修|不全"
                         r"|失败|报错|出错|错误|异常|崩|不通|没过|不过|挂了|卡住|卡死|损坏|丢失|不可用|没起来|断开|中断|红(?!\s*[/\uff0f]?\s*绿)"
                         r"|error|fail|exception|traceback|corrupt|broken|denied|refused|missing", re.I)
#: Lead-ins allowed before the hit in the awaiting-live sentence (like "卡在验收要的真插枪:需要 Alex " = stuck on the real plug-in acceptance: needs Alex; only naming the acceptance itself)
_LIVE_PREFIX = re.compile(r"(?:卡在|只差|还差|剩)?[^,\uff0c]{0,12}(?:验收|实测)[^,\uff0c]{0,8}[:\uff1a]?\s*(?:需要?\s*alex)?\s*", re.I)
#: Owner actions in the awaiting-live continuation ("看过原文回「做」" reply "do it" after reading, "在话题里让 Elsa…" have Elsa … in the thread); comma segments without these ("数据库连接断开", DB disconnected) = unrecognized
#: Only a segment-initial action (optionally with "再 / 然后", then) or "在…里让 / 看 / 点" (in … have / look / tap); ⛔ not single characters mid-segment (the "回" (reply) in "数据库回滚到旧版本", DB rolled back, doesn't count)
_LIVE_ACT = re.compile(r"^\s*(?:再|然后|并|顺便|之后)?\s*(?:(?:需要|要|请|麻烦)\s*)?(?:(?:alex|你|您)\s*)?(?:看|回复?|说|让|对照|留意|确认|核对|检查|比对|注意|听|点|试|问)"
                       r"|^\s*在[^,\uff0c]{0,24}(?:里|上|中)\s*(?:让|看|点|回|说|问)", re.I)
#: The consequence sentence dispatch always adds for blocked items ("未 done:排期状态是 blocked,不是 done", not done: the item is blocked), matched only verbatim
_LIVE_CONSEQ = re.compile(r"(?:未 done[:\uff1a])?排期状态是\s*[a-z_]+\s*[,\uff0c]\s*不是\s*done")
#: Fault words surrounded by these = questions the owner is asked to check ("看是否报错" check for errors, "有没有推送" was it pushed), not faults
_LIVE_ASKQ = re.compile(r"是否|有没有|会不会|是不是|有无|能不能|对不对|还会不会")
#: "需要 / 要 / 待…" (need / pending) in the continuation not followed by the owner / an action for him = another task to do ("看结果数据库需要迁回旧版本", check results; DB must be migrated back)
_LIVE_NEED = re.compile(r"(?:需要|必须|需(?!要)|(?<![需必只])要)(?!\s*(?:alex|你|您|看|回|说|让|对照|留意|确认|核对|检查|比对|注意|听|点|试|问))", re.I)


def _live_fault(text: str, pos: int = 0) -> re.Match | None:
    """First real fault word (skipping "看是否报错"-style (check for errors) observation questions for the owner)."""
    for m in _LIVE_FAULT.finditer(text, pos):
        if not _LIVE_ASKQ.search(text[max(m.start() - 6, 0):m.end()]):
            return m
    return None


_BLOCK_TAG = re.compile(r"^block(?:ed)?\s*[:：]\s*", re.I)      # prefix of backlog block text / relay end reasons
_ANOTHER = re.compile(r"[(（]另[:：]")      # dispatch's "(另:…)" (also: …) = a new sentence


def _sentences(text: str, seps: str = ";\uff1b\u3002\n") -> list[str]:
    """Split sentences on `;` / `。` / newline / `(另:`, ⛔ never inside parentheses: "(…会被拒、请你自己发;之后的新通知才能代发)" (a parenthetical "will be refused, send it yourself; later notices can be sent for you") is one sentence's supplement."""
    out, buf, depth = [], [], 0
    text = _ANOTHER.sub("\n", text or "")
    for ch in text:
        if ch in "(\uff08":
            depth += 1
        elif ch in ")\uff09":
            depth = max(depth - 1, 0)
        if depth == 0 and ch in seps:
            out.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    return out + ["".join(buf)]


def live_unrecognised(text: str) -> str:
    """Unrecognized clauses in awaiting-live text (empty string = all recognized). Awaiting-live holds only when every other clause is wrap-up boilerplate:
    split by sentence (`;` / `。` / newline / `(另:`), not inside parentheses; in the sentence hitting `_LIVE`: the continuation after the hit may not contain fault words, and comma segments before it must be recognized;
    comma segments after it outside parentheses must contain an owner action (`_LIVE_ACT`); other sentences must start with `_LIVE_OK_HEAD` and contain no fault words;
    of dispatch's consequences only the verbatim "未 done:排期状态是 blocked,不是 done" that blocked items always carry passes.
    Unrecognized ("数据库连接失败", DB connection failed) is treated as a human ask, like `_other_causes` — over-report rather than ⛔ stop dispatching as "only acceptance left" or hand to a repair session."""
    def ok(part: str) -> bool:
        return bool(_LIVE_OK_HEAD.match(part)) and not _live_fault(part)
    for sent in _sentences(text):
        c = _BLOCK_TAG.sub("", _BOILER.sub(" ", sent).strip())
        if _EMPTY.fullmatch(c) or _LIVE_CONSEQ.fullmatch(c):
            continue
        if not _LIVE.search(c):
            if not ok(c):
                return c[:50]
            continue
        m = _LIVE.search(c)                          # after the awaiting-live marker = continuation of one plain sentence ("…时,在那条话题里让 Elsa…", when …, have Elsa … in that thread): no fault words allowed
        bad = _live_fault(c, m.end()) or _LIVE_NEED.search(c, m.end())
        if bad:
            return c[max(bad.start() - 20, m.end()):bad.end() + 10]
        for part in _sentences(c[m.end():], ",，")[1:]:   # every comma segment outside parentheses must be an action for the owner (look / reply / tell…)
            if not (_EMPTY.fullmatch(part) or _LIVE_ACT.match(part)):
                return part.strip()[:50]
        head = c[:m.start()]
        if not _EMPTY.fullmatch(head):               # comma segments before it ("数据库连接失败,等实测:…", DB connection failed, awaiting live test) must be recognized
            for part in re.split(r"[,\uff0c]", head):
                part = part.strip()
                if not (_EMPTY.fullmatch(part) or ok(part) or _LIVE_PREFIX.fullmatch(part)):
                    return part[:50]
    return ""


def _other_causes(text: str, problem_kinds: tuple[str, ...]) -> list[Cause]:
    """Blockers left after removing Cloudflare markers / block pages / dispatch boilerplate. Judged per clause (`;` / `(另:`):
    - boilerplate clauses ("未 done…", not done) and block-page clauses (English text and try again are boilerplate): only recognized review / deploy / human asks count, except block-page clauses with leftover Chinese;
    - other clauses: any text counts — recognized as such (including other transient faults → normal transient path, reported after backoff), unrecognized → human;
    - hard errors (`_HARD_FAULT`) count in any clause. Empty = a pure Cloudflare block."""
    noise, note = _cf_noise(), _relay_note()
    out = [c for c in classify("", problem_kinds) if c.why != "unclassified"]   # causes brought by problem_kinds (review_blockers etc.)
    dirty = False                                     # the previous clause (or attached file lines) was a dirty-tree consequence
    for clause in _CLAUSE.split(text or ""):
        c = note.sub(" ", clause)
        page = bool(noise.search(c))
        c = _BOILER.sub(" ", noise.sub(" ", c)).strip()
        if dirty and _PORCELAIN.fullmatch(c):
            continue
        dirty = bool(_DIRTY.match(c))
        if _EMPTY.fullmatch(c):
            continue
        tolerant = bool(_CONSEQ.match(c)) or (page and not _CJK.search(c))
        found = [x for x in classify(c) if x.why != "unclassified" and not (tolerant and x.kind == TRANSIENT)]
        out += found
        hard = _HARD_FAULT.search(c)
        if hard or (not found and not tolerant):
            out.append(Cause(HUMAN, f"unrecognised:{(hard.group(0) if hard else c)[:50]}"))
    return out


def decide(item: str, text: str, ledger: Ledger, *, problem_kinds: tuple[str, ...] = (), head: str = "",
           human_probe: Callable[[str], bool] | None = None) -> Decision:
    """What to do after an item isn't verified. Based purely on text + ledger; head = current branch HEAD (convergence criterion).
    human_probe(text) → True means "what the owner needed to do is already done" (e.g. the permission exists), so nothing is reported."""
    if FOREIGN in problem_kinds:
        # A domain session landed changes it doesn't own: before any classification — ⛔ no redispatch (the session can't and shouldn't be trusted to fix it), ⛔ no owner push;
        # the main session checks the commits (revert if its own, reopen if pushed concurrently by someone else); dispatch sets the item to blocked.
        fid = fault_id(item, FOREIGN, "foreign")
        ledger.beat(fid, item, FOREIGN, text)
        return Decision("handoff", FOREIGN, "领域开发会话落地了不归它的改动(派活核验按落地 diff 查归属)",
                        tried=["派活核验按开工时那版功能卡判"], fid=fid)
    if is_cloudflare_block(text) and not _other_causes(text, problem_kinds):
        # Cloudflare block: egress temporarily blocked and the owner can't do anything → back off and redispatch; still blocked after PERSIST_BEATS consecutive ticks
        # → hand to the main / repair session (handoff: leave a backlog note, ⛔ no owner push). "Failed to authenticate" in the raw text doesn't go to HUMAN.
        fid = fault_id(item, TRANSIENT, "cloudflare")             # fixed identity: the raw text carries a different cf-ray / time each time
        rec = ledger.beat(fid, item, TRANSIENT, text)
        if rec["beats"] >= PERSIST_BEATS:
            return Decision("handoff", TRANSIENT, f"Cloudflare 持续拦截,连续 {rec['beats']} 拍退避重派仍不行,交主会话查出口网络",
                            tried=[f"退避重派 {rec['beats'] - 1} 次"], fid=fid, edge=True)
        mins = backoff_minutes(rec["beats"])
        at = (ledger.clock() + timedelta(minutes=mins)).isoformat(timespec="seconds")
        return Decision("retry_later", TRANSIENT, f"Cloudflare 临时拦截,{mins} 分钟后退避重派", retry_at=at, fid=fid, edge=True)
    ledger.drop(fault_id(item, TRANSIENT, "cloudflare"))     # another fault happened in between: the Cloudflare block is no longer consecutive
    causes = classify(text, problem_kinds)
    if is_cloudflare_block(text) and not {HUMAN, REVIEW, DEPLOY, SESSION, AWAIT_LIVE} & {c.kind for c in causes}:
        # Cloudflare + other unrecognized causes: relay's "稍后重试" (retry later) would make the whole text transient → backoff only; unrecognized isn't guessed, report as human
        causes += [c for c in _other_causes(text, problem_kinds) if c.why.startswith("unrecognised:")]
    kinds = [c.kind for c in causes]
    probed = bool(human_probe and human_probe(text))
    hard = bool(_HARD_FAULT.search(text or ""))       # hard errors like a full disk present: can't be covered up as "only live test left / main session can do it"
    gates = gates_for(text, problem_kinds)
    process = bool(gates) and not hard and not real_asks(text)
    if REVIEW in kinds and not (process and set(gates) & set(REVIEW_GATES)):
        fid = fault_id(item, REVIEW, "review")
        rec = ledger.get(fid)
        if not rec.get("rounds"):                       # baseline: state before self-healing
            rec = ledger.add_round(fid, item, head, blocker_count(text))
            return Decision("redispatch", REVIEW, "审查还有 high/medium 未修,自动再派同一单接着修 + 复审", fid=fid)
        rec = ledger.add_round(fid, item, head, blocker_count(text))
        rounds = rec["rounds"]
        tried = [f"第{i}轮:HEAD {(r.get('head') or '?')[:8]},未修 {r.get('blockers', '?')} 条" for i, r in enumerate(rounds)]
        if stalled(rounds):
            return Decision("stall", REVIEW, f"连续 {MAX_STALL_ROUNDS} 轮零提交或未修数不降,没在收敛", tried=tried, fid=fid)
        if len(rounds) - 1 >= MAX_HEAL_ROUNDS:
            return Decision("stall", REVIEW, f"自动接着修已达上限 {MAX_HEAL_ROUNDS} 轮", tried=tried, fid=fid)
        return Decision("redispatch", REVIEW, "审查还有 high/medium 未修,自动再派同一单接着修 + 复审", fid=fid)
    strong = bool(_HUMAN_STRONG.search(text or ""))
    live_blocked = bool(set(problem_kinds) & set(LIVE_BLOCKERS))   # still unpushed / dirty tree etc.: can't claim "code is live"
    # Other human asks disqualify it (a "需要人工处理" (needs manual handling) in the same text can't be suppressed): awaiting-live only exempts the "需要 Alex 下次…看" (Alex checks next time) mention itself
    # Per clause (commas split too): the part hitting awaiting-live only exempts the "需要 Alex 下次…看" mention itself;
    # other clauses (including "另外需要人工处理" (also needs manual handling) after a comma in the same sentence) naming the owner / human actions still block
    parts = re.split(r"[;\uff1b\u3002\n,\uff0c]", text or "")
    rest = " ".join(c for c in parts if not _LIVE.search(c)) + " " + \
        " ".join(_ALEX_ASK.sub(" ", c) for c in parts if _LIVE.search(c))
    unknown = live_unrecognised(text) if AWAIT_LIVE in kinds else ""     # unrecognized text alongside awaiting-live → human
    if unknown:
        causes.append(Cause(HUMAN, f"unrecognised:{unknown}"))
        kinds.append(HUMAN)
    live = (AWAIT_LIVE in kinds and not strong and not hard and TRANSIENT not in kinds and not _HUMAN.search(rest)
            and not _ALEX_ASK.search(rest) and not live_blocked and not unknown)
    owned = live or (SESSION in kinds and not strong and not hard and not unknown and not _HUMAN.search(text or "")
                     and not _ALEX_ASK.search(text or ""))
    if DEPLOY in kinds and ("service_stale" in problem_kinds or not owned):   # incidental mentions of autosync etc. in the text don't override a main-session blocker
        fid = fault_id(item, DEPLOY, "deploy")
        rec = ledger.beat(fid, item, DEPLOY, text)
        if rec["beats"] > PERSIST_BEATS:
            return Decision("human", DEPLOY, "收尾部署步骤自动执行多次仍没过", tried=[f"自动执行 {rec['beats'] - 1} 次"], fid=fid)
        pending = [c.why for c in causes if c.kind == HUMAN and c.why != "unclassified"]
        note = "收尾部署步骤(重启 / 生成物)自动执行并读回"
        if pending and not probed:
            note += ";另有要 Alex 做的:" + pending[0]
        return Decision("deploy", DEPLOY, note, fid=fid)
    if live:
        # Code is live and only real-event acceptance remains: not stuck, ⛔ no "stuck" card; remind once per item what to check next time
        fid = fault_id(item, AWAIT_LIVE, "live")
        rec = ledger.get(fid)
        ledger.beat(fid, item, AWAIT_LIVE, text)
        return Decision("await_live", AWAIT_LIVE, "代码已上线,只差真实事件验收", ask=live_ask(text), fid=fid,
                        reported=bool(rec.get("reported")))
    if process and (not owned or [g for g in gates if g != NOT_PUSHED]):
        # Only "not pushed" (often the not_pushed verification failure) ⛔ overrides the main-session blocker: a session blocked on main-session prerequisites naturally didn't push
        # The dev workflow gates' own problems: review round count / defer refused / done gate / not pushed / pre-push — not the owner's job;
        # judged before "主会话:" (sessions often phrase these as "主会话:…"); redispatch a dev session with the previous text to follow the gate's correct path;
        # round count / defer / done are also judged before the REVIEW convergence gate (zero commits while only rounds / handoff are missing, ⛔ reported as not converging);
        # reported only after PROCESS_REPORT_AT times for the same item (cleared when dispatch verification passes), then the count restarts (another allowance after the owner reopens)
        fid = fault_id(item, PROCESS, "process")              # identity fixed per item: different wording / a different gate is the same period
        rec = ledger.beat(fid, item, PROCESS, text)
        label = "、".join(gates)
        if rec["beats"] >= PROCESS_REPORT_AT:
            ledger.update(fid, beats=0)
            return Decision("human", PROCESS, f"开发流程闸「{label}」连续 {rec['beats']} 次自动续修仍过不去",
                            tried=[f"带上次 block 原文自动续派 {rec['beats'] - 1} 次"], fid=fid,
                            ask="这是开发流程闸自己的问题,不用你登录或动手;要它接着试就说「重开这单」,觉得闸判错了就说一声改闸",
                            who="派活器自动续修了几轮都没过,这单已暂停")
        return Decision("redispatch", PROCESS, f"卡在开发流程闸「{label}」,不是要 Alex 做的事,带原文自动续派"
                        f"(第 {rec['beats']} 次,满 {PROCESS_REPORT_AT} 次才报)", fid=fid)
    if owned:
        # The blocker is something the main / repair session can do: hand to a repair session, ⛔ no owner push; after MAX_FIX_TRIES hand to the main session
        fid = fault_id(item, SESSION, "session")              # identity fixed per item: getting stuck the same way after a repair is the same period
        rec = ledger.beat(fid, item, SESSION, text)
        if rec["beats"] > MAX_FIX_TRIES:
            return Decision("handoff", SESSION, f"修复会话已接手 {rec['beats'] - 1} 次,仍卡在主会话侧",
                            tried=[f"交修复会话 {rec['beats'] - 1} 次"], fid=fid)
        return Decision("fix", SESSION, "卡点是主会话能做的事,交修复会话自己做", fid=fid)
    if TRANSIENT in kinds and HUMAN not in kinds:
        fid = fault_id(item, TRANSIENT, text)
        rec = ledger.beat(fid, item, TRANSIENT, text)
        if rec["beats"] >= PERSIST_BEATS:
            return Decision("quiet" if rec.get("reported") else "human", TRANSIENT,
                            f"同一瞬时故障连续 {rec['beats']} 拍仍不好", tried=[f"退避重试 {rec['beats'] - 1} 次"], fid=fid)
        mins = backoff_minutes(rec["beats"])
        at = (ledger.clock() + timedelta(minutes=mins)).isoformat(timespec="seconds")
        return Decision("retry_later", TRANSIENT, f"瞬时故障,{mins} 分钟后退避重试", retry_at=at, fid=fid)
    if set(kinds) <= {HUMAN} and (dep := waiting_on(text)):
        # waiting on another item / repo: not the owner's business → note for the main session, ⛔ no push; reopen after the prerequisite is done to redispatch
        return Decision("handoff", WAIT, f"在等前置先做完({dep}),不是要 Alex 做的事", fid=fault_id(item, WAIT, "waiting"))
    fid = fault_id(item, HUMAN, text)
    if probed and kinds == [HUMAN]:
        return Decision("redispatch", HUMAN, "要 Alex 做的那件事已经满足(探测通过),自动接着派", fid=fid)
    rec = ledger.get(fid)
    ledger.beat(fid, item, HUMAN, text)
    return Decision("quiet" if rec.get("reported") else "human", HUMAN, "需要 Alex", fid=fid)


#: Known blockers → fixed plain-language text (raw text like "service_stale:…跑的是 8a388f1c" (…running 8a388f1c) used to land on the card)
PLAIN_KNOWN = (
    (re.compile(r"拉不到新代码|主工作树有没收进仓|主工作树落后"), "运行机上的代码目录被改过或没跟上最新版,自动更新拉不到新代码,所以没重启服务"),
    (re.compile(r"service_stale|常驻服务还在跑旧版本|重启服务读回仍旧版本"), "常驻服务(飞书机器人等)还在跑旧代码,自动重启后读回仍是旧版本"),
    (re.compile(r"生成物|gen --check|gen 没过"), "自动生成的文件和配置对不上,重新生成没过"),
    (re.compile(r"迁移没过|migrate"), "数据库升级步骤没过"),
)


def _plain_parts(text: str) -> list[str]:
    """Raw blocker text → list of plain clauses: per clause (;/ ;/ +/ newline), clauses hitting a known blocker get the fixed wording, the rest drop technical parentheticals and go through
    `plainout.scrub`; ⛔ never replace the whole text (human asks like authorization in the same text must not be swallowed). Human asks inside parentheses / in the same clause as a known blocker
    (`_HUMAN`: authorization, login, decisions…) are kept as separate clauses."""
    from .. import plainout as PO

    def paren(m: re.Match) -> str:          # parentheses: drop technical notes, keep human asks as separate clauses
        asks = [c for c in re.split(r"[,,、;;]", m.group(0)[1:-1]) if _HUMAN.search(c)]
        return f";{';'.join(asks)};" if asks else ""

    def clean(t: str) -> str:               # commands / backticks / flags aren't shown to the owner either
        t = re.sub(r"`[^`]*`|(?<!\S)--?[A-Za-z][\w-]*(?:=\S+)?|\bbin/\S+|<[^>]*>", " ", t)
        t = re.sub(r"(?:^|\s)(?:block|blocked)\s*:", " ", PO.scrub(t), flags=re.I)
        return re.sub(r"\s{2,}", " ", t).strip(" :\uff1a,\uff0c;\uff1b\u3001")

    out: list[str] = []
    for seg in re.split(r"[;;\n]|\s*\+\s*", re.sub(r"[((][^))]*[))]", paren, text or "")):
        say = next((s for rx, s in PLAIN_KNOWN if rx.search(seg)), None)
        parts = [say] if say else [clean(_drop_holed(seg))]
        if say and _HUMAN.search(seg):      # a human ask mixed into a known-blocker clause: split by commas and keep the ask parts
            parts += [clean(c) for c in re.split(r"[,,、。]", seg) if _HUMAN.search(c)]
        out += [t for t in parts if t and not _EMPTY.fullmatch(t) and t not in out]
    return out


_PIECE = re.compile(r"([,，。!?！？])")
_TECH = re.compile(r"`[^`]*`|(?<!\S)--?[A-Za-z][\w-]*|\bbin/\S+|<[^>]*>")


def _drop_holed(seg: str) -> str:
    """Drop whole comma clauses that would be left with holes after masking hashes / paths / codenames / internal terms (e.g. "发布前从独立 worktree 的 e23d9208
    接续,代码版本 922f835a" would become the broken "从独立 worktree 的 接续,代码版本"; roughly "continue from the separate worktree's e23d9208 before release, code version 922f835a"); clauses the owner really must act on (`real_asks`)
    and hard errors (`_HARD_FAULT`: "磁盘空间不足 /var/log/syslog", disk full) are kept in masked form — what he must do and the fault cause must not be lost."""
    from .. import plainout as PO
    pieces = _PIECE.split(seg)
    keep: list[str] = []
    for i in range(0, len(pieces), 2):
        c, p = pieces[i], (pieces[i + 1] if i + 1 < len(pieces) else "")
        body = re.sub(r"(?:^|\s)(?:block|blocked)\s*:", " ", c, flags=re.I)
        holed = bool(_TECH.search(body) or PO.JARGON_RE.search(" ".join(body.split())) or PO.INTERNAL_RE.search(body))
        if holed and not real_asks(c) and not _HARD_FAULT.search(c):    # fault causes like a full disk are kept after masking
            if p in "。!?！？" and p and keep and keep[-1][-1:] in ",，":
                keep[-1] = keep[-1][:-1] + p          # dropped the sentence-final segment: give the period back to the previous one, ⛔ don't glue two sentences with a comma
            continue
        keep.append(c + p)
    return "".join(keep)


def _plain(text: str, n: int) -> str:
    return ";".join(_plain_parts(text))[:n]


def _one(text: str, n: int = 60) -> str:
    """One sentence: up to the first period / question mark / dash, then truncated to n characters (the card says where it's stuck in one plain sentence)."""
    t = re.split(r"[\u3002!?\uff01\uff1f\n]|\u2014\u2014", text or "", maxsplit=1)[0].strip(" :\uff1a,\uff0c;\uff1b")
    return t if len(t) <= n else t[:n - 1].rstrip(" ,\uff0c\u3001") + "…"


_ALEX_PREFIX = re.compile(r"^(?:需要|要|请|等)?\s*alex\s*(?:在|去|来)?\s*", re.I)


def live_ask(text: str) -> str:
    """Awaiting live test: the sentence for the owner ("下次充电时看 Elsa 私信", check Elsa's DM at the next charge). Block convention "等实测:<one plain sentence>", otherwise "下次…时看…" (next time …, check …);
    neither → fixed wording. Paths / codenames removed; one sentence."""
    from .. import plainout as PO
    for rx in _LIVE_ASK:
        m = rx.search(text or "")
        if m:
            ask = _one(_ALEX_PREFIX.sub("", PO.scrub(m.group(1)).strip()), 50)
            if ask and not _EMPTY.fullmatch(ask):
                return ask
    return "下次真实用到它的时候看一眼结果对不对"


def human_text(item: str, title: str, d: Decision, detail: str) -> tuple[str, str]:
    """Plain-language owner push: first line = item id + human title; body in the "plain language" three parts (conclusion / what happened / what you need to do).
    ⛔ No raw block text / commands / paths — "stuck at" is one plain sentence (fixed wording for known blockers / the first non-ask clause),
    plus "who is handling it"; what the owner must do goes alone into "what you need to do". Codenames, hashes and paths are always scrubbed."""
    head = f"{item}「{title or '?'}」卡住了,要你看"
    if d.kind == PROCESS:            # workflow gate stuck repeatedly: only say which gate, ⛔ never pick "what you need to do" from the session text
        body = "\n".join([
            "结论:这单卡在开发流程闸上,自动续修几轮都没过,先停下了",
            "发生了什么:" + "。".join([f"卡在:{d.note}", "已自动试过:" + ";".join(d.tried),
                                     f"谁在处理:{d.who or '这单已暂停'}"]),
            f"要你做什么:{d.ask}。",
        ])
        return head, body
    parts = _plain_parts(detail)
    known = {s for _, s in PLAIN_KNOWN}
    asks = [p for p in parts if _HUMAN.search(p) and p not in known and real_asks(p)]
    stuck = next((p for p in parts if p in known), "") or \
        next((p for p in parts if p not in asks and len(p) >= 5), "") or (asks[0] if asks else "")   # fragments left after removing paths aren't blockers
    ask = _one(_ALEX_PREFIX.sub("", d.ask or (asks[0] if asks else "")), 60)
    stuck_s = ("有一步要你亲手做(见下)" if stuck and stuck in asks and ask else _one(stuck)) or "核验没过(原文太技术,已略)"
    what = [f"卡在:{stuck_s}"]
    if d.tried:
        what.append("已自动试过:" + ";".join(_one(_plain(t, 120), 40) for t in d.tried))
    if d.kind != HUMAN and d.note:
        what.append(f"为什么停止自愈:{_one(_plain(d.note, 120), 40)}")
    what.append("谁在处理:" + (d.who or "没人在接着做,这单已暂停等你"))
    todo = ask or "看一眼上面卡在哪并拍板"
    body = "\n".join([
        "结论:这单自动修不下去了,要你看一眼",
        "发生了什么:" + "。".join(what),
        f"要你做什么:{todo};处理好后说一声「重开这单」再接着派。",
    ])
    return head, body


def live_text(item: str, title: str, d: Decision) -> tuple[str, str]:
    """Awaiting live test: ⛔ never say "stuck"; one sentence on what to check next time, then confirm whether it's right."""
    head = f"{item}「{title or '?'}」已上线,等你下次用时看一眼"
    body = "\n".join([
        "结论:这单代码已经上线,只差一次真实使用来验收,不是卡住了",
        "发生了什么:自动测试和回放都过了,剩下的要等真实事件发生才看得到。谁在处理:派活先把它放着,不会自己重派",
        f"要你做什么:{d.ask or live_ask('')};看完说一声对不对,对就收口,不对我接着修。",
    ])
    return head, body


def daily_text(rows: list[dict]) -> tuple[str, str]:
    body = [f"自动处理 / 恢复 {len(rows)} 件(没打扰你):"]
    body += [f"- {r.get('item', '?')} {r['kind']}:{r.get('what') or r.get('fault', '')}" for r in rows[:20]]
    return "Gideon 派活:自愈汇总", "\n".join(body)[:900]


# ---------------------------------------------------------------- Declaration gate (borrowed from fault-selfheal-declaration)

def load_declarations(root: Path) -> list[dict]:
    import tomllib
    p = root / "config" / "selfheal_declarations.toml"
    return tomllib.loads(p.read_text(encoding="utf-8")).get("send", []) if p.exists() else []


def push_sites(path: Path) -> list[str]:
    """Names of functions in a source file that call push_passive (AST; comments / strings don't count)."""
    import ast
    sites: list[str] = []
    for fn in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for n in ast.walk(fn):
            if isinstance(n, ast.Call):
                f = n.func
                name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                if name == "push_passive" and fn.name not in sites:
                    sites.append(fn.name)
    return sites


def declaration_problems(root: Path, files: list[str]) -> list[str]:
    """Push point unregistered / invalid category / known without a backlog ref / registered but gone from the code → list of problems."""
    decl = {(d.get("file"), d.get("func")): d for d in load_declarations(root)}
    probs: list[str] = []
    seen = set()
    for rel in files:
        for fn in push_sites(root / rel):
            seen.add((rel, fn))
            d = decl.get((rel, fn))
            if d is None:
                probs.append(f"{rel}:{fn} pushes to the owner but has no self-heal path category in config/selfheal_declarations.toml")
            elif d.get("kind") not in DECLARED_KINDS:
                probs.append(f"{rel}:{fn} category {d.get('kind')!r} is not in {DECLARED_KINDS}")
            elif d["kind"] == "known" and not re.fullmatch(r"bl-[0-9a-f]{8}", d.get("ref", "")):
                probs.append(f"{rel}:{fn} is known but has no backlog ref (bl-xxxxxxxx)")
    probs += [f"{f}:{fn} is registered but the push point no longer exists in code (remove the entry)" for (f, fn) in decl if (f, fn) not in seen and f in files]
    return probs
