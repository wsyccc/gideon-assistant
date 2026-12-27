# -*- coding: utf-8 -*-
"""Comparing schedule-change mail with the family calendar = LangGraph graph `gmail-caldiff` (only through adapters/flowgraph). Manual docs/design/gmail-caldiff-flow.md.

    screen (code prefilter) → lookup (this mail's confirm-card thread / old proposal store) → course (course providers' mail: course-change subgraph)
    → read (family calendar) → extract (thinking-tier model) → widen (read further if needed) → diff (deterministic difference minus what is handled elsewhere) → ask (start the confirm-card thread)

- all criteria are pure functions in `caldiff.py` (`is_schedule_candidate` / `diff_calendar` / `drop_handled_days`); this graph only handles steps and branches;
- course provider / teacher mail (a provider name registered in `config/course_change.toml` appears in the sender): the subgraph changes the calendar directly for definite lessons / cancellations + notifies afterwards (with undo),
  and sends a decision card for vague ones; changes on those days that match that course, and questions whose days all fall within them (course name not checked), are removed from this graph's confirm card (⛔ two cards for one thing).
- the only side effect is ask (sending the confirm card): all of it lives in the `caldiff_cards` decision thread, record (sending) → send → wait; thread id = proposal id;
  an existing thread → no resend (lookup blocks first, run_thread inside start catches it again). The main graph has no checkpoint: everything before is read-only / rerunnable.
→ `run(...)` returns (status, proposal): skip / sent / retry / unknown / dry_run, same meaning as the old `caldiff.process` (gmail-watch marks done by it).
"""
from __future__ import annotations

import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TypedDict

from gideon.adapters import flowgraph as FG

from services.gmail_watch import caldiff as CD

FLOW = "gmail-caldiff"


class State(TypedDict, total=False):
    h: dict
    body: dict
    child_sender: bool
    child_model: bool
    today: str
    now_ts: float
    known: dict          # {own, days, keywords} from the entry graph
    already_created: list
    dry_run: bool
    pid: str
    events: list
    alias: dict
    extracted: dict      # result of parse_extraction (the main graph has no checkpoint, dates stored as is)
    course_out: dict     # final state of the course-change subgraph (empty if not taken)
    prop: dict
    status: str          # skip / sent / retry / unknown / dry_run
    detail: str


@dataclass
class Deps:
    """External actions (production `real_deps`; tests inject fakes)."""
    read_events: Callable[[date, int], list | None]
    extract: Callable[[str], dict | None]
    start_card: Callable[[dict], dict]                 # start the confirm-card thread → {state, sent, message_id, detail}
    existing: Callable[[str], str] = lambda pid: "none"   # state of this mail's confirm-card thread: none / sent / unknown
    legacy_seen: Callable[[str], bool] = lambda pid: False   # this mail is in the old proposal store (caldiff_proposals.json) → counts as sent
    course: Callable[[dict, date], dict] | None = None   # course-change subgraph run(notice, today) → final state; None = not attached (old tests / off)
    courses: list = field(default_factory=list)        # [[course]] of config/course_change.toml
    conf: dict = field(default_factory=dict)           # config/gmail_watch.toml
    own: Callable[[], list] | None = None              # calendar changes Gideon itself made, from the shared processing record (read when the entry graph gave no known.own)


def _sc(conf: dict) -> dict:
    return (conf or {}).get("schedule_diff") or {}


def sent_day(h: dict) -> str:
    try:
        return parsedate_to_datetime(str(h.get("date") or "")).astimezone(CD.TZ).date().isoformat()
    except (TypeError, ValueError, IndexError):
        return ""


def _span(ch: dict) -> list[date]:
    """Days mentioned by one subgraph change: a cancellation range expands to every day (≤ MAX_RANGE_DAYS), otherwise the original / new date."""
    lo, hi = CD._d(ch.get("date_from")), CD._d(ch.get("date_to"))
    if ch.get("kind") == "cancel_range" and lo and hi and 0 <= (hi - lo).days <= CD.MAX_RANGE_DAYS:
        return [lo + timedelta(days=i) for i in range((hi - lo).days + 1)]
    return [d for d in (CD._d(ch.get(k)) for k in ("date", "date_from", "date_to", "new_date")) if d]


def notice_of(h: dict, body: dict) -> dict:
    """Mail → the course-change subgraph's notice (the only adaptation for this source)."""
    subj = str(h.get("subject") or "")
    return {"source": "gmail", "ref": str(h.get("message_id") or ""), "sent": sent_day(h), "subject": subj,
            "text": str((body or {}).get("text") or "")[:CD.BODY_CHARS],
            "sender": f"{h.get('from_name') or ''} <{h.get('from_addr') or ''}>".strip(),
            "label": f"邮件「{subj[:60]}」"}


class CalDiffFlow:
    """One call binds one set of Deps; the graph structure is the same for every mail."""

    def __init__(self, deps: Deps):
        self.d = deps
        sc = _sc(deps.conf)
        self.init_days = int(sc.get("initial_days", CD.DEFAULT_INITIAL_DAYS))
        self.win_days = int(sc.get("window_days", CD.DEFAULT_WINDOW_DAYS))
        self.ttl_days = int(sc.get("ttl_days", CD.DEFAULT_TTL_DAYS))

    def _today(self, s: dict) -> date:
        return date.fromisoformat(s["today"])

    def _own(self, s: dict) -> list:
        """Calendar changes Gideon itself made = those from the entry graph (teacher mail; possibly last round's snapshot when replaying) ∪ the processing record read now (deduped by request_id) —
        what a confirm card / chat calendar wrote ⛔ is asked again as an external change. Record unreadable → use only the given ones (at worst one extra question, ⛔ block the comparison)."""
        out = list((s.get("known") or {}).get("own") or ())
        if self.d.own is None:
            return out
        try:
            fresh = list(self.d.own() or ())
        except Exception as e:  # broad catch on purpose — processing record broken / unreadable: compare as usual
            print(f"caldiff: cannot read the processing record, this mail carries only the entry graph's own_cal: {type(e).__name__}")
            return out
        have = {o.get("rid") for o in out if o.get("rid")}
        return out + [o for o in fresh if not o.get("rid") or o.get("rid") not in have]

    # ---- nodes ----
    def screen(self, s: dict) -> dict:
        """Code prefilter: non-schedule mail calls no model, reads no calendar, disturbs nobody."""
        h = s["h"]
        if not CD.is_schedule_candidate(h, s.get("body") or {}, child_sender=bool(s.get("child_sender")),
                                        child_model=bool(s.get("child_model")), conf=self.d.conf):
            return {"status": "skip", "detail": "not a schedule mail"}
        mid = str(h.get("message_id") or f"subj:{h.get('subject') or ''}:{h.get('date') or ''}")
        return {"pid": CD.proposal_id(mid), "status": ""}

    def lookup(self, s: dict) -> dict:
        """Has a confirm card been sent for this mail (thread / old proposal store). Not checked in dry-run. Unreadable → retry (⛔ treating it as unsent)."""
        if s.get("dry_run"):
            return {}
        pid = s["pid"]
        try:
            if self.d.legacy_seen(pid):
                return {"status": "sent", "detail": "already in the old proposal store"}
            seen = self.d.existing(pid)
        except Exception as e:  # broad catch on purpose — checkpoint DB unreadable: send nothing this round, gmail-watch retries
            return {"status": "retry", "detail": f"cannot read the confirm-card thread: {type(e).__name__}"}
        return {"status": seen if seen in ("sent", "unknown") else ""}

    def course(self, s: dict) -> dict:
        """Course provider mail → course-change subgraph (definite ones change the calendar + notify afterwards, vague ones get a decision card). Extraction / calendar read failed → retry."""
        if self.d.course is None:
            return {"course_out": {}}
        notice = notice_of(s["h"], s.get("body") or {})
        try:
            from services.course_change import core as K
            ours = K.courses_for({}, notice, self.d.courses)
        except Exception as e:  # broad catch on purpose — course registry broken: handle this mail the old way (card keeps everything), ⛔ blocking unrelated changes
            print(f"caldiff: course registry unreadable, not attaching the course subgraph: {type(e).__name__}")
            return {"course_out": {}}
        if not ours:
            return {"course_out": {}}
        try:
            out = self.d.course(notice, self._today(s)) or {}     # same today: both judge "already past" / windows on the same day
        except Exception as e:  # broad catch on purpose — subgraph raised: not finished this round, gmail-watch retries (its calendar writes are idempotent by event rid)
            return {"status": "retry", "detail": f"course-change subgraph error: {type(e).__name__}: {str(e)[:120]}"}
        if out.get("status") in ("extract_failed", "unreadable"):
            return {"status": "retry", "detail": f"course-change subgraph: {out.get('detail') or out['status']}", "course_out": {}}
        asked = out.get("asked") or {}
        if asked.get("error") or "rejected" in (asked.get("state"), asked.get("sent")):   # decision card not sent / rejected: ⛔ drop those days with nobody asked → retry the whole mail
            return {"status": "retry", "detail": f"course-change subgraph decision card not sent: {asked.get('error') or asked.get('detail') or 'rejected'}"[:200],
                    "course_out": {}}
        keep = ("status", "changes", "plans", "fresh", "unknown", "dups", "asks", "notified", "asked", "undo")
        return {"course_out": {k: out.get(k) for k in keep if k in out}}

    def read(self, s: dict) -> dict:
        events = CD.fetch_calendar(self.d.read_events, self._today(s), self.init_days)
        if events is None:
            return {"status": "retry", "detail": "cannot read the family calendar"}
        _, alias = CD.format_calendar_for_prompt(events, self._today(s))
        return {"events": events, "alias": alias}

    def extract(self, s: dict) -> dict:
        today = self._today(s)
        cal_text, _ = CD.format_calendar_for_prompt(s["events"], today)
        cal_text += CD.own_changes_text(self._own(s), today)
        raw = self.d.extract(CD.build_prompt(s["h"], s.get("body") or {}, today, cal_text))
        if raw is None:
            return {"status": "retry", "detail": "none of the three model tiers gave a valid result"}
        ex = CD.parse_extraction(raw)
        if not ex["has_schedule_change"]:
            return {"status": "skip", "detail": "model says no schedule change"}
        return {"extracted": ex}

    def widen(self, s: dict) -> dict:
        """Mail mentions dates outside the initial window, or a cancel / move target is not found in it (maybe moved far) → read further."""
        today, ex = self._today(s), s["extracted"]
        events, alias = s["events"], s["alias"]
        need_until = CD.max_needed_date(ex, today, self.win_days)
        init_end = today + timedelta(days=self.init_days)
        want_wide = CD._needs_wide_lookup(ex, events, alias, today)
        if not (need_until >= init_end or (want_wide and self.win_days > self.init_days)):
            return {}
        cap = today + timedelta(days=self.win_days)
        target_end = cap if want_wide else min(cap, need_until + timedelta(days=7))
        extra = (target_end - init_end).days + 1
        if extra <= 0:
            return {}
        more = CD.fetch_calendar(self.d.read_events, init_end, extra)
        if more is None:
            return {"status": "retry", "detail": "failed to read further in the family calendar"}
        events = CD._merge_events(events, more)
        _, alias = CD.format_calendar_for_prompt(events, today)
        return {"events": events, "alias": alias}

    def diff(self, s: dict) -> dict:
        """Deterministic difference minus what is handled elsewhere (days the chat calendar already handled / lessons the course-change subgraph owns) → proposal; nothing left → skip."""
        today, h, pid = self._today(s), s["h"], s["pid"]
        diff = CD.diff_calendar(s["extracted"], h, s.get("body") or {}, s["events"], s["alias"], today,
                                window_days=self.win_days, already_created=s.get("already_created") or (), scope_tag=pid[4:12])
        known = s.get("known") or {}
        diff = CD.drop_handled_days(diff, known.get("days") or (), today, known.get("keywords") or ())
        diff = self._drop_course(diff, s, today)
        if not diff["actions"] and not diff["questions"]:
            return {"status": "skip", "detail": "family calendar already consistent / handled elsewhere"}
        now_t = float(s.get("now_ts") or time.time())
        who = f"{h.get('from_name') or ''} <{h.get('from_addr') or ''}>".strip()
        prop = {"id": pid, "nonce": secrets.token_hex(6), "status": "pending", "created_ts": now_t,
                "expires_ts": now_t + self.ttl_days * 86400, "message_id_mail": str(h.get("message_id") or ""),
                "subject": str(h.get("subject") or "")[:160], "from": who[:160], "topic": diff["topic"],
                "summary": diff["summary"], "actions": diff["actions"], "questions": diff["questions"]}
        return {"prop": prop, "status": "dry_run" if s.get("dry_run") else ""}

    def _drop_course(self, diff: dict, s: dict, today: date) -> dict:
        """For each auto / ask item of the subgraph: drop changes on that item's days that match its course (series uid / course keywords); a question is dropped if all its days fall within (course name not checked)."""
        from services.course_change import core as K
        notice, events = notice_of(s["h"], s.get("body") or {}), s.get("events") or []
        for p in (s.get("course_out") or {}).get("plans") or []:
            if p.get("verdict") not in ("auto", "ask"):    # noop (no lesson that day / already consistent): the subgraph neither changed nor asked, ⛔ drop
                continue
            ch = p.get("change") or {}
            cs = K.courses_for(ch, notice, self.d.courses)   # identify by this item's own course (as the subgraph does; a mail naming another provider's lesson counts that one)
            days = sorted({d.isoformat() for d in _span(ch)})
            if not cs or not days:
                continue
            kws = [*(k for c in cs for k in c.get("keywords") or []), *K.series_of(cs, events).keys()]
            diff = CD.drop_handled_days(diff, days, today, kws)
        return diff

    def ask(self, s: dict) -> dict:
        """Start the confirm-card thread (decidegraph: record sending → send → wait). Sent → sent; unknown result → unknown (⛔ resend); not sent → retry."""
        try:
            r = self.d.start_card(s["prop"]) or {}
        except Exception as e:  # broad catch on purpose — checkpoint DB unreachable: card not sent, gmail-watch retries (thread id = proposal id, no duplicates)
            return {"status": "retry", "detail": f"cannot start the confirm-card thread: {type(e).__name__}: {str(e)[:120]}"}
        if r.get("state") == "rejected" or (not r.get("state") and not r.get("message_id")):
            return {"status": "retry", "detail": f"confirm card not sent: {r.get('detail') or ''}"[:200]}
        if r.get("sent") == "unknown" or r.get("state") == "sending":
            return {"status": "unknown", "detail": f"confirm card send result unknown (⛔ resend): {r.get('detail') or ''}"[:200]}
        return {"status": "sent", "prop": {**s["prop"], "card_message_id": r.get("message_id", "")}}

    # ---- routing ----
    def after_screen(self, s: dict) -> str:
        return "skip" if s.get("status") == "skip" else "go"

    def after_lookup(self, s: dict) -> str:
        return {"sent": "sent", "unknown": "unknown", "retry": "retry"}.get(s.get("status", ""), "fresh")

    def after_course(self, s: dict) -> str:
        return "retry" if s.get("status") == "retry" else "go"

    def after_read(self, s: dict) -> str:
        return "retry" if s.get("status") == "retry" else "go"

    def after_extract(self, s: dict) -> str:
        return {"retry": "retry", "skip": "skip"}.get(s.get("status", ""), "go")

    def after_widen(self, s: dict) -> str:
        return "retry" if s.get("status") == "retry" else "go"

    def after_diff(self, s: dict) -> str:
        return {"skip": "skip", "dry_run": "dry"}.get(s.get("status", ""), "ask")

    def build(self):
        nodes = {"screen": self.screen, "lookup": self.lookup, "course": self.course, "read": self.read,
                 "extract": self.extract, "widen": self.widen, "diff": self.diff, "ask": self.ask}
        branches = {
            "screen": (self.after_screen, {"go": "lookup", "skip": FG.END}),
            "lookup": (self.after_lookup, {"fresh": "course", "sent": FG.END, "unknown": FG.END, "retry": FG.END}),
            "course": (self.after_course, {"go": "read", "retry": FG.END}),
            "read": (self.after_read, {"go": "extract", "retry": FG.END}),
            "extract": (self.after_extract, {"go": "widen", "retry": FG.END, "skip": FG.END}),
            "widen": (self.after_widen, {"go": "diff", "retry": FG.END}),
            "diff": (self.after_diff, {"ask": "ask", "skip": FG.END, "dry": FG.END}),
        }
        return FG.build(State, nodes, entry="screen", edges=[("ask", FG.END)], branches=branches, name=FLOW)


def invoke(h: dict, body: dict, deps: Deps, *, today: date, child_sender: bool = False, child_model: bool = False,
           now_ts: float | None = None, already_created=(), dry_run: bool = False, known: dict | None = None) -> dict:
    """Run one mail through the graph → final state (status / detail / prop / course_out …; printed by CLI replay)."""
    return CalDiffFlow(deps).build().invoke({
        "h": dict(h), "body": dict(body or {}), "child_sender": child_sender, "child_model": child_model,
        "today": today.isoformat(), "now_ts": float(now_ts if now_ts is not None else time.time()),
        "known": dict(known or {}), "already_created": list(already_created or ()), "dry_run": dry_run})


def run(h: dict, body: dict, deps: Deps, **kw) -> tuple[str, dict | None]:
    """→ (status, proposal or None). Status meanings: see the module docstring."""
    out = invoke(h, body, deps, **kw)
    st = out.get("status") or "skip"
    if out.get("detail") and st in ("retry", "unknown"):
        print(f"caldiff {st}:{out['detail']}")
    return st, out.get("prop") if st != "skip" else None


# ---------------------------------------------------------------- production dependencies (server)

def legacy_seen_real(pid: str) -> bool:
    """Old file proposal store (read-only now): a mail in it was already carded, ⛔ resend on the first round after the rule change."""
    p = CD.default_proposals_path()
    try:
        return pid in json.loads(Path(p).read_text("utf-8"))
    except (OSError, ValueError, TypeError):
        return False


def own_real() -> list:
    """Calendar changes Gideon itself made, from the processing record (read-only snapshot: ⛔ no lock / write; the record is written by atomic replace, a read always gets a whole version)."""
    from gideon.msgentry import ledger as L
    with L.snapshot_ledger()() as lg:
        return lg.own()


def real_deps(conf: dict, *, real: bool, read_events=None, extract=None, send_card=None) -> Deps:
    from services.course_change import flow as CF
    from services.gmail_watch import caldiff_cards as CC
    hooks = CC.CardHooks(sender=send_card or (lambda card, key: CD.send_card_real(card, key, real=real)))
    try:
        cconf = CF.load_conf()
    except Exception as e:  # broad catch on purpose — course registry unreadable: do not attach the subgraph, the mail gets the old confirm card (⛔ taking down the whole comparison)
        print(f"caldiff: cannot read config/course_change.toml, not attaching the course subgraph this round: {type(e).__name__}")
        cconf = None
    return Deps(read_events=read_events or CD.read_events_real, extract=extract or CD.extract_real,
                start_card=lambda prop: CC.start(hooks, prop), existing=CC.existing, legacy_seen=legacy_seen_real,
                course=None if cconf is None else (lambda notice, today: CF.run(notice, CF.real_deps(write=real), today=today)),
                courses=list((cconf or {}).get("course") or []), conf=conf, own=own_real)
