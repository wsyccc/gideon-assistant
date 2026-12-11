# -*- coding: utf-8 -*-
"""Schedule changes in conversations -> keep the family calendar up to date (server cron; see docs/design/convo-cal.md).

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
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
from gideon.core.executor import DISPATCH_SESSION_ENV
from services.convo_cal import core as K
from services.gmail_watch import imapfetch as IM

CONF = ROOT / "config" / "convo_cal.toml"
ALL_MAIL = "[Gmail]/All Mail"
SELF_EMAILS = (IM.USER,)
NOTIFY_CAT = {"course": "gmail.course", "school": "school"}
MAX_TRIES = 3
SPOOL_KEEP_DAYS = 60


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


def gmail_threads(c, conf: dict) -> list[dict]:
    """Per contact -> threads active in the last lookback_days, whole (received + sent), sorted by time."""
    IM.select_inbox(c, ALL_MAIL)
    days, cap, chars = int(conf.get("lookback_days", 45)), int(conf.get("max_messages", 20)), int(conf.get("msg_chars", 2500))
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
            if msgs:          # "source" is shown in the family notification (Chinese by design)
                out.append({"key": f"gmail:{t}", "contact": ct, "msgs": msgs,
                            "source": f"Gmail 线程「{msgs[0]['subject'][:60]}」(共 {len(msgs)} 封,最新 {msgs[-1]['when']})"})
    return out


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


def klasso_side(who: str, sid: str, selfn: list[str], selfids: set[str], teachers: list[str]) -> str:
    """Identify a Klasso sender by person id (sender_id): display names change, and matching by name alone would turn
    our own proposal into "their announcement" after we rename. id in self_ids = us; "them" requires all of: self_ids
    registered, an id not in it, a display name of a registered teacher (contact.klasso_names), and a name that does not
    look like us -- so even with only Alex registered, a renamed Sam is never "them". Everything else is unsure (gate
    refuses to write, only asks)."""
    if sid and sid in selfids:
        return "us"
    low = (who or "").lower()
    if sid and selfids and low and any(t in low for t in teachers) and not any(n in low for n in selfn):
        return "them"
    return "?"


def klasso_threads(conf: dict, d: Path | None = None) -> list[dict]:
    d = d or spool_dir()
    sw = conf.get("klasso", {})
    selfn = [n.lower() for n in sw.get("self_names", []) if n]
    selfids = {str(x) for x in sw.get("self_ids", []) if x}
    teachers = [n.lower() for c in conf.get("contact", []) for n in c.get("klasso_names") or [] if n]
    chars = int(conf.get("msg_chars", 2500))
    out = []
    for p in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            j = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        raw = sorted(j.get("msgs") or [], key=lambda m: str(m.get("created") or ""))[-int(conf.get("max_messages", 20)):]
        if not raw:
            continue
        msgs = []
        for i, m in enumerate(raw, 1):
            who, sid = str(m.get("sender") or ""), str(m.get("sender_id") or "")
            side = klasso_side(who, sid, selfn, selfids, teachers)
            if side == "?" and sid and who and any(n in who.lower() for n in selfn):
                print(f"Klasso sender {who!r} looks like us but person id {sid} is not registered; marked unsure. If it is us, add it to klasso.self_ids in config/convo_cal.toml")
            msgs.append({"idx": i, "id": str(m.get("id")), "side": side, "who": who, "when": _klasso_when(m.get("created")),
                         "subject": "", "text": str(m.get("text") or "")[:chars]})
        teacher = next((m["who"] for m in msgs if m["side"] == "them"), "") or next(
            (m["who"] for m in msgs if m["side"] != "us" and m["who"] and not any(n in m["who"].lower() for n in selfn)), "")
        ct = next((c for c in conf.get("contact", []) if any(n and n.lower() in teacher.lower() for n in c.get("klasso_names") or [])), None)
        # label / source below appear in family notifications (Chinese by design).
        ct = ct or {"key": f"klasso-{j.get('cid')}", "label": f"Klasso {teacher or '老师'}", "keywords": [],
                    "notify": sw.get("notify", "school")}
        out.append({"key": f"klasso:{j.get('cid')}", "contact": ct, "msgs": msgs,
                    "source": f"Klasso 跟 {teacher or '老师'} 的会话(共 {len(msgs)} 条,最新 {msgs[-1]['when']})"})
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
    # include side: after registering klasso.self_ids the detected sender side changes = must re-classify
    return hashlib.sha256("\n".join(f"{m['id']}:{len(m['text'])}:{m.get('side', '')}" for m in th["msgs"]).encode()).hexdigest()[:16]


WIDE_CHUNK = 62                                               # calendar.events days limit (config/capabilities.toml)


def _wide_starts(today: date, window: int) -> list[date]:
    return [today + timedelta(days=i) for i in range(0, window + 1, WIDE_CHUNK)]


def _merge(*lists) -> list[dict]:
    out, seen = [], set()
    for lst in lists:
        for e in lst:
            k = (e.get("uid"), e.get("start"), e.get("recurrence_id"))   # two instances of a series moved to the same time must both be kept
            if k not in seen:
                seen.add(k)
                out.append(e)
    return out


def _rid(p: dict, rec: dict | None) -> str:
    n = int((rec or {}).get("tries") or 0)
    return p["rid"] + (f"-r{n + 1}" if n else "")


def process(th: dict, st: dict, conf: dict, today: date, *, classify, read_events, execute, write: bool, save=lambda: None) -> bool:
    """Changes / questions are appended to the thread's `note` (persisted after each successful write: if we crash
    mid-thread, next round still reports the change); pending items go to note["pend"].
    -> ok; False = model / calendar read failed, retry next round (signature not updated). A calendar read failure only
    skips that item; items already written still make it into the notification.
    The asks / done lines are family-facing (Chinese by design)."""
    rec = st["threads"].setdefault(th["key"], {"sig": "", "items": {}})
    note = rec.setdefault("note", {})
    note.setdefault("done", [])
    note.setdefault("asks", [])
    items_st = rec["items"]
    applied_list = [{"kind": "new", "date": v.get("slot", "")[:10], "new_start": v.get("slot", "")[11:]}
                    for v in items_st.values() if v.get("status") == "succeeded" and v.get("slot")]
    prompt = K.build_prompt(th["contact"].get("label", ""), th["msgs"], today, [], applied_list)
    data = classify(prompt)
    if data is None:
        return False
    items = K.parse_items(data)
    for it in items:                                          # log each classification (for replay / debugging; no message bodies)
        print(f"{th['key']} classified: {it['kind']}/{it['status']}/{it['basis']} #{it['proposal_msg']}→#{it['final_msg']} "
              f"{it['date']} {it['orig_start']}→{it['new_date'] or ''} {it['new_start']}-{it['new_end']}:{it['summary_zh'][:60]}")
    done, asks, pend = note["done"], note["asks"], []
    complete = True
    cache: dict[date, list[dict]] = {}

    def events_for(*ds) -> list[dict] | None:
        out, seen = [], set()
        for d in ds:
            if d is None:
                continue
            if d not in cache:
                ev = read_events(d - timedelta(days=7))      # one week either side: same uid on other days = recurring series (core.plan)
                if ev is None:
                    return None
                cache[d] = ev
            for e in cache[d]:
                k = (e.get("uid"), e.get("start"), e.get("recurrence_id"))   # two instances of a series moved to the same time must both be kept
                if k not in seen:
                    seen.add(k)
                    out.append(e)
        return out

    window = int(conf.get("window_days", 400))
    wide_cache: list[list[dict]] = []

    def events_wide() -> list[dict] | None:
        """The whole [today, today + window] (calendar.events allows max 62 days per call, so read in chunks; once per thread, cleared with the cache after a write)."""
        if not wide_cache:
            out = []
            for d in _wide_starts(today, window):
                ev = read_events(d, WIDE_CHUNK)
                if ev is None:
                    return None
                out += ev
            wide_cache.append(out)
        return wide_cache[0]

    for it in items:
        k = K.item_key(it)
        r = items_st.get(k) or {}
        summ = it["summary_zh"] or k
        ds = [d for d in (it["date"], it["new_date"]) if d is not None]
        if ds and max(ds) < today:                            # already in the past (old threads seen on the first round): record silently, never ask or push
            if not r:
                items_st[k] = {"status": "past", "summary": summ}
            continue
        if it["status"] == "pending":
            if r.get("status") not in ("succeeded", "already"):
                items_st[k] = {**r, "status": "pending", "summary": summ}
                pend.append(summ)
            continue
        if it["status"] in ("withdrawn", "unsure"):
            if it["status"] == "withdrawn" and not any(v.get("status") == "succeeded" for v in items_st.values()):
                continue                                      # withdrawn item we never wrote: nothing to do
            if not r.get("asked"):
                asks.append(f"{summ}({'对方 / 双方又撤了,没自动改回' if it['status'] == 'withdrawn' else '模型拿不准'})")
                items_st[k] = {**r, "status": r.get("status") or it["status"], "asked": True, "summary": summ}
            continue
        if r.get("status") in ("succeeded", "already"):
            continue
        if r.get("status") == "unknown":
            continue                                          # outcome unknown: never retried, already asked
        if r.get("status") == "failed" and int(r.get("tries") or 0) >= MAX_TRIES:
            continue                                          # max failures reached and already asked: never write again even if the thread changes
        skip = K.not_ours(it, th["contact"])
        if skip:                                              # structurally not ours: record silently, do not ask (Klasso broadcasts would flood the group)
            print(f"  not owned by this service, no write / no ask: {skip}")
            items_st[k] = {**r, "status": "skip", "summary": summ, "why": skip}
            continue
        why = K.gate(it, th["msgs"], today, window)            # re-gate previously asked items when the thread changes: new messages may complete the confirmation / date
        if why:
            if r.get("why") != why:                           # ask once per reason
                asks.append(f"{summ}(没自动改:{why})")
            items_st[k] = {**r, "status": "ask", "asked": True, "summary": summ, "why": why}
            continue
        evs = events_for(it["date"], it["new_date"])
        if evs is None:
            complete = False                                  # calendar unreadable: re-evaluate this item next round
            continue
        if it["kind"] in ("cancel", "move"):                  # the original may have been moved far (moved instances keep the original recurrence_id): always read the whole editable window.
            wide = events_wide()                              # with only one week, cancelling a far-moved instance would record already, or edit the wrong same-keyword event
            if wide is None:
                complete = False
                continue
            evs = _merge(evs, wide)
        p = K.plan(it, th["contact"], evs, items_st)
        if p["op"] == "already":
            print(f"  already so, not writing: {p['reason']}")
            items_st[k] = {**r, "status": "already", "summary": summ, "why": p["reason"]}
            continue
        if p["op"] == "ask":
            if r.get("why") != p["reason"]:
                asks.append(f"{summ}({p['reason']})")
            items_st[k] = {**r, "status": "ask", "asked": True, "summary": summ, "why": p["reason"]}
            continue
        rid = _rid(p, r)
        if not write:
            print(f"[dry-run] {p['cap']} {json.dumps(p['params'], ensure_ascii=False)} request_id={rid}")
            done.append(p["line"] + " (dry-run, not written)")
            continue
        status, res, msg = execute(p["cap"], p["params"], rid)
        base = {**r, "op": p["op"], "rid": rid, "summary": summ, "status": status}
        if p.get("slot"):
            base["slot"] = p["slot"]
        if status == "succeeded":
            if p["op"] == "create":
                base["uid"] = res.get("uid", "")
            elif p.get("uid"):
                base["uid"] = p["uid"]
            items_st[k] = base
            done.append(p["line"])
            cache.clear()                                     # calendar changed: later items in this thread re-read instead of using the pre-write calendar
            wide_cache.clear()
            save()
        elif status == "unknown":
            items_st[k] = {**base, "asked": True}
            asks.append(f"{summ}(已提交改日历但没确认结果,⛔ 没重试,请看一下家庭日历:{msg[:80]})")
            cache.clear()
            wide_cache.clear()
            save()
        else:
            tries = int(r.get("tries") or 0) + 1
            items_st[k] = {**base, "status": "failed", "tries": tries, "why": msg}
            if tries >= MAX_TRIES:                            # at the limit always tell a human (even if asked before for another reason); never write again
                items_st[k]["asked"] = True
                asks.append(f"{summ}(改日历失败 {tries} 次:{msg[:80]})")
    note["pend"] = pend
    return complete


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


def run(*, threads, st: dict, conf: dict, today: date, classify, read_events, execute, push, save, write: bool) -> int:
    rc = 0
    flush_outbox(st, push)
    save()
    for th in threads:
        rec = st["threads"].get(th["key"]) or {}
        sig = thread_sig(th)
        if rec.get("sig") != sig or _needs_retry(rec):
            ok = process(th, st, conf, today, classify=classify, read_events=read_events, execute=execute, write=write, save=save)
            rec = st["threads"][th["key"]]
            if ok:
                rec["sig"] = sig
            else:
                print(f"{th['key']}: not finished this round (model / calendar read failed), retrying next round")
                rc = 1
        note = rec.get("note") or {}
        done, asks, pend = note.get("done") or [], note.get("asks") or [], note.get("pend") or []
        if done or asks:                                      # report what was written even if unfinished / crashed last round (written items are skipped as succeeded next round, no repeats)
            title, body = K.render(th["contact"].get("label", ""), done, asks, pend, th["source"])
            cat = NOTIFY_CAT.get(th["contact"].get("notify", "course"), "gmail.course")
            rid = "convo-note-" + hashlib.sha256(f"{th['key']}\n{body}".encode()).hexdigest()[:16]
            print(f"notify {cat}: {title}\n{body}")
            if write:
                mail = mail_meta(th)
                st["outbox"].append({"title": title, "body": body, "category": cat, "rid": rid, **({"mail": mail} if mail else {})})
            rec["note"] = {}
        save()
    if write:
        flush_outbox(st, push)
        save()
    if st["outbox"]:
        rc = 1
    return rc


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
    a = ap.parse_args(argv)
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

        def push(title, body, category, rid, mail=None):
            from gideon import notifyclient
            return notifyclient.push(title, body, category, rid, service="convo-cal", real=a.real, mail=mail)
        r = run(threads=threads, st=st, conf=conf, today=today, classify=classify_real, read_events=read_events_real,
                execute=execute_real, push=push, save=(lambda: save_state(path, st)) if write else (lambda: None), write=write)
        return max(rc, r)


if __name__ == "__main__":
    sys.exit(main())
