# -*- coding: utf-8 -*-
"""Schedule changes in conversations -> keep the family calendar up to date (server cron; see docs/design/convo-cal.md).
The flow is two LangGraph graphs (flow.py, manual docs/design/convo-cal-flow.md); this file reads Gmail / Klasso, wires production dependencies and is the process entry.

Each round:
1. Collect whole threads: Gmail = each contact address in config/convo_cal.toml, assembled per X-GM-THRID from All Mail
   (received + sent; IMAP always readonly, BODY.PEEK); Klasso = klasso-watch spools the whole conversation whenever it
   sees a new message (`<state>/convo_cal/klasso/`).
2. Thread unchanged (same message-id set) and nothing pending retry -> skip, no model call.
3. Changed -> runner (reasoning tier, Qwen -> Codex -> Claude) lists each change and its status; the code gate
   (core.gate) decides "is it settled", core.plan finds the target; confirmed + gated -> write via the executor
   (calendar.cancel_occurrence / move_occurrence / create_event / update_event, with request_id; read-back lives in the
   capability). pending is only recorded, not written; unsure / gate failure -> no write, ask in the notification.
4. Any change or question -> one push on the contact's route (course = the course-notice group, gmail.course;
   school = the family group, school). Failed pushes go to an outbox and are resent next round (stable request_id,
   executor replay).
Idempotency: each change's result is kept in state (succeeded / already: never rewritten; unknown: never retried, asked
once; failed: retried with -rN, asked after 3). request_id depends only on event identity, so Gmail and Klasso reporting
the same change write once. Dev / dispatch sessions default to dry-run (no calendar writes, no pushes, no state).
"""
from __future__ import annotations

import fcntl
import hashlib
import imaplib
import json
import os
import re
import sys
import tomllib
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
from gideon.core.executor import DISPATCH_SESSION_ENV
from services.convo_cal import core as K
from services.convo_cal import flow as F
from services.convo_cal import replace as RP
from services.gmail_watch import imapfetch as IM

CONF = ROOT / "config" / "convo_cal.toml"
ALL_MAIL = "[Gmail]/All Mail"
SELF_EMAILS = (IM.USER,)
NOTIFY_CAT = {"course": "gmail.course", "school": "school"}
MAX_TRIES = F.MAX_TRIES
SPOOL_KEEP_DAYS = 60
GMAIL_WAIT_MIN = 45                                          # how long a new teacher mail waits for Gmail watch (it runs every 10 min; the entry graph merges it with the summary)
KLASSO_WAIT_MIN = 45                                         # how long a new teacher message in a Klasso thread waits for klasso-watch (every 15 min, same)


def state_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "convo_cal"


def load_conf(path: Path = CONF) -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


def load_state(path: Path) -> dict:
    try:
        st = json.loads(path.read_text())
    except (OSError, ValueError):
        st = {}
    st.setdefault("threads", {})
    st.setdefault("outbox", [])
    return st


def save_state(path: Path, st: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1, default=str))
    os.replace(tmp, path)


# ---------------------------------------------------------------- Gmail threads

def _search(c, *crit) -> list[int]:
    typ, data = c.uid("SEARCH", None, *crit)
    if typ != "OK":
        raise IM.MailError("SEARCH failed")
    return sorted(int(x) for x in (data[0] or b"").split())


def _thrid(c, uid: int) -> str:
    typ, data = c.uid("FETCH", str(uid), "(X-GM-THRID)")
    if typ != "OK":
        raise IM.MailError(f"FETCH {uid} X-GM-THRID failed")
    for d in data:
        s = d[0] if isinstance(d, tuple) else d
        s = s.decode() if isinstance(s, bytes) else str(s or "")
        if "X-GM-THRID" in s:
            return s.split("X-GM-THRID", 1)[1].split()[0].strip("()")
    return ""


def _when(date_hdr: str) -> str:
    try:
        return parsedate_to_datetime(date_hdr).astimezone(K.TZ).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return ""


def side_of(addr: str, contact: dict) -> str:
    a = (addr or "").lower()
    if a in SELF_EMAILS:
        return "us"
    if a in [x.lower() for x in contact.get("emails") or []]:
        return "them"
    return "?"


def to_self_only(h: dict) -> bool:
    """Mail sent to ourselves (Gideon self-tests / notes to self): From and all recipients (To + Cc + Bcc) are our own
    addresses. It may hang in a teacher's thread (In-Reply-To points at theirs), but they never received it, so it is
    not evidence (does not count as "we confirmed")."""
    rcpt = [*(h.get("to") or []), *(h.get("cc") or [])]
    return (h.get("from_addr") or "").lower() in SELF_EMAILS and bool(rcpt) and all(r in SELF_EMAILS for r in rcpt)   # no readable recipient headers = not a self-test (prefer reading more)


def _thread(c, t: str, ct: dict, conf: dict) -> dict | None:
    """One whole Gmail thread (X-GM-THRID), received + sent in time order; the caller has selected All Mail. No real exchange → None."""
    cap, chars = int(conf.get("max_messages", 20)), int(conf.get("msg_chars", 2500))
    msgs = []
    for u in reversed(_search(c, "X-GM-THRID", t)):          # walk back from newest until cap real messages (self-tests do not count)
        if len(msgs) >= cap:
            break
        h = IM.fetch_headers(c, u)
        if to_self_only(h):
            continue
        b = IM.fetch_body(c, u)
        msgs.append({"id": h["message_id"] or f"uid:{u}", "side": side_of(h["from_addr"], ct), "who": h["from_name"] or h["from_addr"],
                     "from_addr": h["from_addr"],
                     "when": _when(h["date"]), "subject": h["subject"], "text": K.strip_quoted(b["text"])[:chars]})
    msgs.sort(key=lambda m: m["when"])
    for i, m in enumerate(msgs, 1):
        m["idx"] = i
    if not msgs:
        return None
    return {"key": f"gmail:{t}", "contact": ct, "msgs": msgs,       # "source" is shown in the family notification (Chinese by design)
            "source": f"Gmail 线程「{msgs[0]['subject'][:60]}」(共 {len(msgs)} 封,最新 {msgs[-1]['when']})"}


def gmail_threads(c, conf: dict) -> list[dict]:
    """Per contact -> threads active in the last lookback_days, whole (received + sent), sorted by time."""
    IM.select_inbox(c, ALL_MAIL)
    days = int(conf.get("lookback_days", 45))
    out = []
    for ct in conf.get("contact", []):
        tids: dict[str, None] = {}
        for addr in ct.get("emails") or []:
            if not re.fullmatch(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+", addr):
                continue
            for u in _search(c, "X-GM-RAW", f'"from:{addr} OR to:{addr} newer_than:{days}d"'):
                t = _thrid(c, u)
                if t.isdigit():
                    tids[t] = None
        for t in tids:
            th = _thread(c, t, ct, conf)
            if th:
                out.append(th)
    return out


def contact_for(addr: str, conf: dict) -> dict | None:
    """The sender address is a registered contact (teacher / provider) → that [[contact]]; otherwise → None."""
    a = (addr or "").lower()
    return next((ct for ct in conf.get("contact", []) if a and a in [x.lower() for x in ct.get("emails") or []]), None)


_MSGID = re.compile(r"<[^<>\s\"\\]{3,250}>")


def thread_for_message(c, message_id: str, from_addr: str, conf: dict) -> dict | None:
    """One teacher mail seen by Gmail watch → its whole thread (for the entry graph's conversation-calendar branch); not a registered contact / not found → None."""
    ct = contact_for(from_addr, conf)
    if ct is None or not _MSGID.fullmatch(message_id or ""):
        return None
    IM.select_inbox(c, ALL_MAIL)
    uids = _search(c, "HEADER", "Message-ID", f'"{message_id}"')     # IMAP HEADER matches substrings: check the built thread really holds this mail
    for u in reversed(uids[-3:]):
        t = _thrid(c, u)
        th = _thread(c, t, ct, conf) if t.isdigit() else None
        if th is not None and any(m.get("id") == message_id for m in th.get("msgs") or []):
            return th
    return None


# ---------------------------------------------------------------- Klasso conversations (spooled by klasso-watch)

def spool_dir() -> Path:
    return state_dir() / "klasso"


def spool_klasso(cid: str, msgs: list[dict], d: Path | None = None) -> None:
    """Called by klasso-watch: spool the whole conversation when it has new messages. Never raises (failure must not affect the watcher)."""
    try:
        d = d or spool_dir()
        d.mkdir(parents=True, exist_ok=True)
        keep = [{k: m.get(k) for k in ("id", "sender", "sender_id", "created", "when", "text")} for m in msgs if m.get("id")]
        cur = d / f"{cid}.json"
        try:
            if json.loads(cur.read_text()).get("msgs") == keep:
                return                                         # unchanged content is not rewritten (klasso-watch spools every round; mtime = last real change)
        except (OSError, ValueError):
            pass
        tmp = d / f".{cid}.tmp"
        tmp.write_text(json.dumps({"cid": cid, "msgs": keep, "at": datetime.now(K.TZ).isoformat()}, ensure_ascii=False))
        os.replace(tmp, d / f"{cid}.json")
    except Exception as e:                                   # a spool failure only loses one source; the watcher carries on
        print(f"convo-cal: spooling Klasso conversation failed: {type(e).__name__}")


def _klasso_when(created) -> str:
    """Klasso createDate (UTC, often without offset) -> family-timezone "YYYY-MM-DD HH:MM"; the `when` field is "Nov 7, 2026 9:00 AM", but datecheck needs ISO to expand relative phrases against the send date."""
    try:
        dt = datetime.fromisoformat(str(created or "").replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(K.TZ).strftime("%Y-%m-%d %H:%M")


def klasso_side(sid: str, selfids: set[str], teacher_ids: set[str]) -> str:
    """Identify a Klasso sender only by the stable person id (sender_id): in klasso.self_ids = us; in some [[contact]]'s klasso_ids = them;
    everything else (incl. an unregistered account with a teacher-like display name) is unsure (the gate refuses to write, only asks)."""
    if sid and sid in selfids:
        return "us"
    return "them" if sid and sid in teacher_ids else "?"


def _unregistered_hint(who: str, sid: str, selfn: list[str], teachers: list[str]) -> None:
    low = (who or "").lower()
    for names, what, key in ((selfn, "us", "klasso.self_ids"), (teachers, "a teacher", "that contact's klasso_ids")):
        if sid and low and any(n in low for n in names):
            print(f"Klasso sender {who!r} looks like {what} but person id {sid} is not registered; marked unsure. After checking, add it to {key} in config/convo_cal.toml")
            return


def klasso_thread(j: dict, conf: dict) -> dict | None:
    """One spool file (`{"cid", "msgs"}`) → thread; no messages → None. Shared by the scheduled round and klasso-watch's entry branch (`klasso_branch`), same signature."""
    sw = conf.get("klasso", {})
    selfn = [n.lower() for n in sw.get("self_names", []) if n]
    selfids = {str(x) for x in sw.get("self_ids", []) if x}
    contacts = conf.get("contact", [])
    owned = [str(x) for c in contacts for x in set(c.get("klasso_ids") or []) if x]
    tids = {x for x in owned if owned.count(x) == 1}          # one id on two contacts = misconfigured, ⛔ do not pick one
    teachers = [n.lower() for c in contacts for n in c.get("klasso_names") or [] if n]   # only for the "id not registered" hint
    chars = int(conf.get("msg_chars", 2500))
    raw = sorted(j.get("msgs") or [], key=lambda m: str(m.get("created") or ""))[-int(conf.get("max_messages", 20)):]
    if not raw:
        return None
    msgs, them_ids = [], set()
    for i, m in enumerate(raw, 1):
        who, sid = str(m.get("sender") or ""), str(m.get("sender_id") or "")
        side = klasso_side(sid, selfids, tids)
        if side == "them":
            them_ids.add(sid)
        elif side == "?":
            _unregistered_hint(who, sid, selfn, teachers)
        msgs.append({"idx": i, "id": str(m.get("id")), "side": side, "who": who, "when": _klasso_when(m.get("created")),
                     "subject": "", "text": str(m.get("text") or "")[:chars]})
    teacher = next((m["who"] for m in msgs if m["side"] == "them"), "") or next(
        (m["who"] for m in msgs if m["side"] != "us" and m["who"] and not any(n in m["who"].lower() for n in selfn)), "")
    ct = next((c for c in contacts if them_ids & {str(x) for x in c.get("klasso_ids") or []}), None)
    mine = {str(x) for x in (ct or {}).get("klasso_ids") or []}
    for m, src in zip(msgs, raw):                            # one conversation counts for one contact: what other registered teachers say ⛔ must not change their calendar
        if m["side"] == "them" and str(src.get("sender_id") or "") not in mine:
            m["side"] = "?"
    ct = ct or {"key": f"klasso-{j.get('cid')}", "label": f"Klasso {teacher or '老师'}", "keywords": [],    # label / source: family notifications (Chinese by design)
                "notify": sw.get("notify", "school")}
    return {"key": f"klasso:{j.get('cid')}", "contact": ct, "msgs": msgs,
            "source": f"Klasso 跟 {teacher or '老师'} 的会话(共 {len(msgs)} 条,最新 {msgs[-1]['when']})"}


def klasso_threads(conf: dict, d: Path | None = None) -> list[dict]:
    d = d or spool_dir()
    out = []
    for p in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            j = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        th = klasso_thread(j, conf)
        if th is not None:
            out.append(th)
    return out


# ---------------------------------------------------------------- model

def classify_real(prompt: str) -> dict | None:
    from gideon.agents.runner import AgentTask, run_agent
    res = run_agent(AgentTask(name="convo-cal", prompt=prompt, expect="json", required_keys=("items",), tools="none",
                              timeout_sec=600, priority="background", tier="review", think="xhigh"))   # reasoning tier
    if not res.ok:
        print("model classification failed: " + res.summary())
        return None
    return res.data


# ---------------------------------------------------------------- executor

def _executor():
    from gideon import config as C
    from gideon.core.executor import Executor
    from gideon.core.store import Store
    return Executor(C.load(), Store())


def execute_real(cap: str, params: dict, rid: str) -> tuple[str, dict, str]:
    import getpass
    out = _executor().execute(cap, params, principal_kind="cli", principal_id=getpass.getuser(), request_id=rid)
    res = (out.receipt.result if out.receipt is not None and isinstance(out.receipt.result, dict) else {}) or {}
    return out.status, res, str(out.message)[:300]


def read_events_real(day: date, days: int = 15) -> list[dict] | None:
    import getpass
    import uuid
    out = _executor().execute("calendar.events", {"calendar": "family", "start": day.isoformat(), "days": days},
                              principal_kind="cli", principal_id=getpass.getuser(), request_id=f"r-convo-{uuid.uuid4().hex[:12]}")
    if out.status != "succeeded" or out.receipt is None:
        return None
    return list((out.receipt.result or {}).get("events") or [])


# ---------------------------------------------------------------- one thread

def thread_sig(th: dict) -> str:
    # body hash: an equal-length Klasso edit must also re-judge; side: after registering ids the detected sender side changes = re-judge
    raw = "\n".join(f"{m['id']}:{hashlib.sha256(m['text'].encode()).hexdigest()}:{m.get('side', '')}" for m in th["msgs"])
    return "v2:" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def _sig_v1(th: dict) -> str:
    return hashlib.sha256("\n".join(f"{m['id']}:{len(m['text'])}:{m.get('side', '')}" for m in th["msgs"]).encode()).hexdigest()[:16]


def stale(th: dict, rec: dict, sig: str) -> bool:
    """Does this thread need (re)judging. A matching old-style (length) signature = content unchanged: swap in the new one in place, ⛔ no re-judging every old thread after deploy."""
    if rec.get("sig") and rec["sig"] == _sig_v1(th):
        rec["sig"] = sig
    return rec.get("sig") != sig or _needs_retry(rec)


process = F.process                                          # per-item processing = graph convo-cal (flow.py)
_merge, _rid, _clash = F.merge, F.request_id, F.clash_check
source_label, retry_closes, thread_keys = F.source_label, F.retry_closes, F.thread_keys


def close_real(ask: str, why: str) -> bool:
    from services.course_change import conflict as X
    ok, msg = X.close(ask, why, hooks=X.real_hooks(sender=False))
    print(f"  close clash card {ask}: {msg}")
    return ok or "已经处理过了" in msg or "找不到" in msg       # card already clicked / closed / cleared: counts as closed (⛔ no retry every round)


def conflict_real(write: bool):
    """Clash check subgraph (dev session / dry-run only judges, sends no card)."""
    def gate(new: dict, today: date) -> dict:
        from services.course_change import conflict as X
        return X.gate(new, X.real_deps(write=write), today=today)
    return gate


def _needs_retry(rec: dict) -> bool:
    return any(v.get("status") == "failed" and int(v.get("tries") or 0) < MAX_TRIES for v in rec.get("items", {}).values())


def mail_meta(th: dict) -> dict:
    """For Gmail threads, record the contact's latest message (sender address / Message-ID / subject) into notify_ctx so
    a "reply for me" in the chat thread can continue the mail thread. Klasso / no message from them = {}."""
    if not str(th.get("key", "")).startswith("gmail:"):
        return {}
    them = [m for m in th.get("msgs") or [] if m.get("side") == "them" and m.get("from_addr")]
    if not them:
        return {}
    m = them[-1]
    out = {"from_addr": m["from_addr"], "from_name": m.get("who") or "", "subject": m.get("subject") or ""}
    if str(m.get("id", "")).startswith("<"):
        out["message_id"] = m["id"]
    return {k: v for k, v in out.items() if v}


def flush_outbox(st: dict, push) -> None:
    keep = []
    for o in st["outbox"]:
        s = push(o["title"], o["body"], o["category"], o["rid"], **({"mail": o["mail"]} if o.get("mail") else {}))
        if s != "succeeded":
            keep.append(o)
    st["outbox"] = keep


def _when_ts(when: str) -> float | None:
    try:
        return datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=K.TZ).timestamp()
    except (TypeError, ValueError):
        return None


def wait_for_gmail(th: dict, lg, now_ts: float, wait_s: float) -> bool:
    """A new mail from a teacher (contact) not yet seen by Gmail watch and younger than wait_s → not judged this round: the Gmail round handles it in the entry graph together with
    the summary, as one notice. Gmail watch stopped / mail archived unread: after wait_s judge anyway, ⛔ never wait forever."""
    if not str(th.get("key", "")).startswith("gmail:"):
        return False
    for m in th.get("msgs") or []:
        if m.get("side") != "them" or not str(m.get("id", "")).startswith("<"):
            continue
        if lg.status(f"gmail.msg:{m['id']}"):
            continue
        ts = _when_ts(m.get("when", ""))
        if ts is not None and 0 <= now_ts - ts < wait_s:      # Date header in the future (wrong clock / zone): ⛔ do not wait, judge
            return True
    return False


def wait_for_klasso(th: dict, lg, now_ts: float, wait_s: float) -> bool:
    """A new message from the other side (not us) in a Klasso thread that klasso-watch has not handled (no status for `klasso.msg:<id>` in the ledger) and younger than wait_s →
    not judged this round: the klasso-watch round handles it in the entry graph with its summary, as one notice. It stopped / never pushed it: after wait_s judge anyway."""
    if not str(th.get("key", "")).startswith("klasso:"):
        return False
    for m in th.get("msgs") or []:
        if m.get("side") == "us" or not m.get("id") or lg.status(f"klasso.msg:{m['id']}"):
            continue
        ts = _when_ts(m.get("when", ""))
        if ts is not None and 0 <= now_ts - ts < wait_s:
            return True
    return False


def note_part(th: dict, note: dict) -> dict:
    """Thread note → the entry graph's conversation-calendar branch result."""
    return {"done": list(note.get("done") or []), "asks": list(note.get("asks") or []), "pend": list(note.get("pend") or []),
            "days": list(note.get("days") or []), "keywords": list(th["contact"].get("keywords") or []),
            "label": th["contact"].get("label", ""), "source": th["source"],
            "category": NOTIFY_CAT.get(th["contact"].get("notify", "course"), "gmail.course"), "mail": mail_meta(th)}


def own_writer(lg_open, by: str = "convo-cal"):
    """One conversation-calendar write → shared ledger "calendar changes made by Gideon" (so the calendar comparison ⛔ does not take it as external)."""
    def on_write(p: dict, rid: str, th: dict, it: dict) -> None:
        d = (it.get("new_date") or it.get("date")) if p.get("op") == "create" else it.get("date")
        with lg_open() as lg:
            lg.add_own(rid=rid, op=str(p.get("op") or ""), day=d.isoformat() if d else "", summary=str(p.get("line") or ""),
                       source=th.get("source", ""), by=by, uid=str(p.get("uid") or (p.get("params") or {}).get("uid") or ""),
                       start=str(it.get("orig_start") or it.get("new_start") or ""))
    return on_write


def take_over(st: dict, *, conf: dict, lg_open, now_ts: float, push_note, save, only: str = "") -> None:
    """Branch results handed to the entry graph: settled once delivered; not delivered after the wait-for-watcher period (push keeps failing / mail deleted / thread gone) → this service says it itself
    and drops that branch's draft in the ledger (the merged draft stays, re-pushed under the same request_id). The duty to notify lives only in state.json."""
    waits = {"gmail-watch": float(conf.get("gmail_wait_min", GMAIL_WAIT_MIN)) * 60,
             "klasso-watch": float(conf.get("klasso_wait_min", KLASSO_WAIT_MIN)) * 60}
    for key, rec in st["threads"].items():
        for h in [] if only and only not in key else list(rec.get("handed") or []):
            with lg_open() as lg:
                sent = F.delivered(h, lg)
            if not sent and now_ts - float(h.get("at") or 0) < waits.get(h.get("by"), GMAIL_WAIT_MIN * 60):
                continue
            if not sent:
                print(f"{key}: {h.get('by')} never reported the change, the conversation calendar pushes it itself")
                push_note(key, h["keys"], h["msg_keys"], {k: v for k, v in h["part"].items() if k != "handoffs"})
                with lg_open() as lg:
                    lg.drop_drafts(lg.matter(h["keys"], source="convo-cal"), h.get("by", ""))
            rec["handed"] = [x for x in rec.get("handed") or [] if x is not h]
            save()


def _pusher(st: dict, lg_open, save, write: bool):
    """→ push_note(thread key, ledger keys, message keys, part): composed into one via the entry graph, into the outbox."""
    from gideon.msgentry import flow as MF

    def push_note(key: str, keys: list, msg_keys: list, part: dict) -> None:
        def push_one(title: str, body: str) -> bool:
            rid = "convo-note-" + hashlib.sha256(f"{key}\n{body}".encode()).hexdigest()[:16]
            print(f"notify {part['category']}: {title}\n{body}")
            if write:
                st["outbox"].append({"title": title, "body": body, "category": part["category"], "rid": rid,
                                     **({"mail": part["mail"]} if part.get("mail") else {})})
                save()                                   # save to the outbox first, only then the entry graph records convo-said (⛔ crash would lose the notice while Gmail thinks it was said)
            return True                                  # in the outbox = handed over: a failed push is retried next round with the same request_id
        MF.run({"source": "convo-cal", "keys": keys, "msg_keys": msg_keys, "always": True, "rid": f"convo:{key}"},
               convo=part, push=push_one, ledger=lg_open)
    return push_note


def run(*, threads, st: dict, conf: dict, today: date, classify, read_events, execute, push, save, write: bool,
        ledger=None, now_ts: float | None = None, conflict=None, judge=None, close_clash=None, only: str = "") -> int:
    """Scheduled round: run graph convo-thread once per thread. ledger: no-arg → context manager of the shared ledger (default an in-process one, as for tests / old callers);
    production passes `open_ledger`. Changes / questions are merged via the entry graph (gideon.msgentry.flow) into the outbox; new teacher mail waits for Gmail watch first."""
    from gideon.msgentry import ledger as L
    lg_open = ledger or L.memory_ledger()
    now_ts = datetime.now(timezone.utc).timestamp() if now_ts is None else now_ts
    waits = {"Gmail watch": (wait_for_gmail, float(conf.get("gmail_wait_min", GMAIL_WAIT_MIN)) * 60),
             "klasso-watch": (wait_for_klasso, float(conf.get("klasso_wait_min", KLASSO_WAIT_MIN)) * 60)}
    rc = 0
    flush_outbox(st, push)
    save()
    push_note = _pusher(st, lg_open, save, write)
    if write:
        take_over(st, conf=conf, lg_open=lg_open, now_ts=now_ts, push_note=push_note, save=save, only=only)
    for th in threads:
        def wait(th=th) -> str:
            with lg_open() as lg:
                who = next((n for n, (fn, secs) in waits.items() if fn(th, lg, now_ts, secs)), "")
            if who:
                print(f"{th['key']}: new teacher message not yet through {who}, waiting to handle it together in the entry graph (at most {waits[who][1] / 60:.0f} minutes)")
            return who

        def judge_items(th=th) -> bool:
            return process(th, st, conf, today, classify=classify, read_events=read_events, execute=execute, write=write,
                           save=save, on_write=own_writer(lg_open), conflict=conflict, judge=judge, close_clash=close_clash)

        def notify(part: dict, th=th) -> None:
            push_note(th["key"], *thread_keys(th), part)

        sig = thread_sig(th)
        job = F.ThreadJob(th=th, st=st, sig=sig, stale=lambda rec, th=th, sig=sig: stale(th, rec, sig), wait=wait,
                          judge_items=judge_items, note_part=note_part, ledger=lg_open, save=save,
                          close_clash=close_clash if write else None, notify=notify)
        F.run_thread_round(job)
        if job.incomplete:
            print(f"{th['key']}: not finished this round (model / calendar read failed), retrying next round")
            rc = 1
        save()
    if write:
        flush_outbox(st, push)
        save()
    if st["outbox"]:
        rc = 1
    return rc


@contextmanager
def _branch_lock(path: Path, lock_timeout_s: float, sleep):
    """The entry branch locks the conversation calendar state (same watch.lock as the scheduled round) → yield True; no lock after lock_timeout_s → yield False."""
    with open(path.parent / "watch.lock", "w") as lk:
        waited = 0.0
        while True:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if waited >= lock_timeout_s:
                    print("conversation calendar is running, lock not obtained: this one comes again next round")
                    yield False
                    return
                sleep(1.0)
                waited += 1.0
        yield True


def _judge_branch(th: dict, *, path: Path, conf: dict, today: date, write: bool, classify, read_events, execute, ledger,
                  by: str, writer_by: str) -> dict | None:
    """Entry branch (lock held): run the entry path of graph convo-thread — judge and write the calendar only if the thread signature changed / something is due for retry → result recorded in
    state.json's handed (duty stays with this service until delivered) and the shared ledger (draft). → branch result; None = not finished (model / calendar failed), again next round."""
    from gideon.msgentry import flow as MF, ledger as L
    lg_open = ledger or (L.open_ledger if write else L.snapshot_ledger())   # dry-run ⛔ never writes the real ledger
    st = load_state(path)
    if not write:
        st = {"threads": {}, "outbox": []}
    save = (lambda: save_state(path, st)) if write else (lambda: None)

    def judge_items() -> bool:
        return process(th, st, conf, today, classify=classify or classify_real, read_events=read_events or read_events_real,
                       execute=execute or execute_real, write=write, save=save,
                       on_write=own_writer(lg_open, by=writer_by),
                       conflict=conflict_real(write) if read_events is None else None,   # clash check only in production (real calendar); tests with a fake calendar stay offline
                       judge=RP.judge_real if read_events is None else None,
                       close_clash=close_real if read_events is None and write else None)

    sig = thread_sig(th)
    job = F.ThreadJob(th=th, st=st, sig=sig, stale=lambda rec: stale(th, rec, sig), judge_items=judge_items, note_part=note_part,
                      ledger=lg_open, save=save, entry_by=by, part_name=MF.part_name("convo", by),
                      now_ts=datetime.now(timezone.utc).timestamp())
    return F.run_thread_round(job).get("out")


def mail_branch(h: dict, *, conf: dict, today: date, write: bool, connect=None, classify=None, read_events=None, execute=None,
                ledger=None, path: Path | None = None, lock_timeout_s: float = 120.0, sleep=None, by: str = "gmail-watch") -> dict | None:
    """The entry graph's conversation-calendar branch (called in the same round when Gmail watch receives a registered teacher's mail): lock state → read the whole thread of this mail →
    judge / write calendar → return the branch result (changed / asked / pending / days judged); signature recorded and note cleared (⛔ the scheduled round does not say it again).
    → result dict; None = not finished this round (lock / Gmail read / model or calendar failed), the whole mail comes again in Gmail's next round."""
    import time as _time
    connect = connect or IM.connect
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = path or d / "state.json"
    with _branch_lock(path, lock_timeout_s, sleep or _time.sleep) as got:
        if not got:
            return None
        try:
            c = connect()
            try:
                th = thread_for_message(c, h.get("message_id", ""), h.get("from_addr", ""), conf)
            finally:
                try:
                    c.logout()
                except (OSError, imaplib.IMAP4.error):
                    pass
        except (IM.MailError, imaplib.IMAP4.error, OSError) as e:
            print(f"conversation-calendar branch cannot read the Gmail thread: {e}")
            return None
        if th is None:
            print("conversation-calendar branch: thread of this mail not found in All Mail, again next round")
            return None
        return _judge_branch(th, path=path, conf=conf, today=today, write=write, classify=classify, read_events=read_events,
                             execute=execute, ledger=ledger, by=by, writer_by="gmail-entry")


def klasso_branch(cid: str, *, conf: dict, today: date, write: bool, classify=None, read_events=None, execute=None, ledger=None,
                  path: Path | None = None, spool: Path | None = None, lock_timeout_s: float = 30.0, sleep=None,
                  by: str = "klasso-watch") -> dict | None:
    """The entry graph's conversation-calendar branch (called in the same round when klasso-watch pushes a new message): lock state → read the whole conversation it just spooled
    (same as the scheduled round, same signature) → judge / write calendar → return the branch result; signature recorded, note cleared (⛔ not said again by the scheduled round).
    → result dict; {} = not judged (no lock / conversation not spooled): the summary is pushed anyway, the message is not held, the scheduled round takes the conversation (no signature recorded);
    None = judged but not finished (model or calendar failed), klasso-watch redoes the whole item next round."""
    import time as _time
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = path or d / "state.json"
    with _branch_lock(path, lock_timeout_s, sleep or _time.sleep) as got:
        if not got:
            return {}                                         # scheduled round running: ⛔ do not hold the teacher's message for it; push the summary, it judges the conversation itself
        try:
            j = json.loads(((spool or spool_dir()) / f"{cid}.json").read_text())
        except (OSError, ValueError) as e:
            print(f"conversation-calendar branch cannot read the spooled Klasso conversation {cid[:18]}: {type(e).__name__}, summary pushed anyway")
            return {}
        th = klasso_thread(j, conf)
        if th is None:
            return {}
        return _judge_branch(th, path=path, conf=conf, today=today, write=write, classify=classify, read_events=read_events,
                             execute=execute, ledger=ledger, by=by, writer_by="klasso-entry")


def prune_spool(d: Path, now: datetime) -> None:
    for p in d.glob("*.json") if d.is_dir() else []:
        try:
            if now.timestamp() - p.stat().st_mtime > SPOOL_KEEP_DAYS * 86400:
                p.unlink()
        except OSError:
            pass


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", action="store_true", help="really write the calendar / push / save state even in a dev session (dev / dispatch sessions default to dry-run; cron lacks that env var and runs for real)")
    ap.add_argument("--today", help="for dry-run replay: treat this date as today (YYYY-MM-DD); dry-run only")
    ap.add_argument("--only", default="", help="only process threads whose key contains this substring (e.g. gmail:1000000000000000001)")
    ap.add_argument("--rejudge", action="store_true", help="with --only: re-judge those threads even if unchanged (settle old items after a rule change; written ones are not rewritten)")
    a = ap.parse_args(argv)
    if a.rejudge and not a.only:
        print("--rejudge needs --only")
        return 2
    write = a.real or not os.environ.get(DISPATCH_SESSION_ENV)
    if a.today and write:
        print("--today is dry-run only")
        return 2
    today = date.fromisoformat(a.today) if a.today else datetime.now(K.TZ).date()
    conf = load_conf()
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / "state.json"
    with open(d / "watch.lock", "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("previous round still running; skipping this one")
            return 0
        st = load_state(path)
        if not write:
            st = {"threads": {}, "outbox": []}                 # dry-run: evaluate from empty state, nothing persisted
        threads: list[dict] = []
        rc = 0
        try:
            c = IM.connect()
            try:
                threads += gmail_threads(c, conf)
            finally:
                try:
                    c.logout()
                except (OSError, imaplib.IMAP4.error):
                    pass
        except (IM.MailError, imaplib.IMAP4.error, OSError) as e:
            print(f"Gmail unreadable: {e}")
            rc = 1
        threads += klasso_threads(conf)
        prune_spool(spool_dir(), datetime.now(K.TZ))
        if a.only:
            threads = [t for t in threads if a.only in t["key"]]
            if a.rejudge:
                for t in threads:
                    (st["threads"].get(t["key"]) or {})["sig"] = ""

        def push(title, body, category, rid, mail=None):
            from gideon import notifyclient
            return notifyclient.push(title, body, category, rid, service="convo-cal", real=a.real, mail=mail)
        from gideon.msgentry import ledger as L
        r = run(threads=threads, st=st, conf=conf, today=today, classify=classify_real, read_events=read_events_real,
                execute=execute_real, push=push, save=(lambda: save_state(path, st)) if write else (lambda: None), write=write,
                ledger=L.open_ledger if write else L.snapshot_ledger(), conflict=conflict_real(write), judge=RP.judge_real,
                close_clash=close_real if write else None, only=a.only)
        return max(rc, r)


if __name__ == "__main__":
    sys.exit(main())
