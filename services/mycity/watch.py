# -*- coding: utf-8 -*-
"""mycity-watch: Mia's City of Example City community courses -> family calendar / change alerts / new enrolments / spot alerts.
Feature card docs/features/mycity.md, design doc docs/design/mycity.md (calendar reconciliation: docs/design/mycity-calendar.md).

Runs from server cron every 15 minutes (`config/services.toml` mycity-watch):
- Spot subscriptions: checked every run (public PerfectMind course page, no login, no OTP); full -> spot opens -> one alert (`spots.py`).
- My courses: log in only once per local SLOTS hour (each login sends an OTP email to Alex's inbox, so be frugal); failures back off
  exponentially and alert once via the system bot after ALERT_AFTER consecutive failures. A rejected password is never retried until the stored secret changes (avoids account lockout).
  Login -> read courses -> log out -> trash the OTP email only if the code was accepted; diff against the last snapshot by course number -> changes go to Alex via Elsa; calendar is reconciled against the calendar ledger.
- Calendar writes go through the executor with a request_id; failed -> retry as -rN up to RETRY_MAX times; unknown / running are never re-run, Alex is told to check.
- Dev / dispatch sessions default to dry-run (no calendar writes, no pushes, no state saved); `--real` does it for real (a real login still sends an OTP email).
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT, ROOT / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from services.mycity import courses as K
from services.mycity import login as L
from services.mycity import otpmail as O
from services.mycity import spots as P

SERVICE = "mycity-watch"
CATEGORY, OPS_CATEGORY = "mycity", "mycity.ops"
SLOTS = (8, 13, 19)                       # local hours at which "my courses" is checked (one successful login per slot)
BACKOFF_MIN = (15, 30, 60, 120, 240)      # minutes to wait after the n-th consecutive failure (capped at the last step, never earlier than the next slot)
ALERT_AFTER = 2
RETRY_MAX = 3                             # max attempts for a failed calendar step (as -rN)
USED_KEEP = 50
TOLD_KEEP_DAYS = 60
PUSH_TRIES = 3
AGENT_RAW_MAX = 30_000
AGENT_WINDOW = 1500                       # an agent-read course: number / first date / start time must all appear within this many chars of the course number in the raw text
REUSED_MARK = "已用于另一个请求"  # executor's "request_id reused" marker (data, matched verbatim)
LOCK_BUSY = 75                            # spots command: the watcher holds the lock, nothing done (EX_TEMPFAIL, retry shortly)


def home_tz():
    from gideon.timeutil import home_tz as tz
    return tz()


# ---------------------------------------------------------------- state

def state_path() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "mycity" / "state.json"


def load_state(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:                                   # corrupt content: move aside as evidence and start fresh (own series are re-adopted from the calendar by UID)
        try:
            path.replace(path.with_name(path.name + f".bad-{int(time.time())}"))
        except OSError:
            pass
        return {}
    return d if isinstance(d, dict) else {}


def save_state(path: Path, st: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(st, ensure_ascii=False, indent=1) + "\n")
    os.replace(tmp, path)


def _h(*parts) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:12]


# ---------------------------------------------------------------- when to log in

def slot_start(now: datetime) -> datetime:
    """Start of the login slot containing now (family timezone); before today's first slot -> yesterday's last slot."""
    for h in sorted(SLOTS, reverse=True):
        s = now.replace(hour=h, minute=0, second=0, microsecond=0)
        if now >= s:
            return s
    return (now - timedelta(days=1)).replace(hour=max(SLOTS), minute=0, second=0, microsecond=0)


def login_due(lg: dict, now: datetime, pw_digest, *, force: bool = False) -> str:
    """-> "" (log in now) or the reason not to. After a rejected password: skip while the stored password sha is unchanged (or unreadable), even with --force (avoids lockout)."""
    if lg.get("bad_pw"):
        d = pw_digest()
        if not d or d == lg["bad_pw"]:
            return "password rejected; stored secret unchanged (or unreadable), waiting for a new password"
        if lg["bad_pw"] == "?" and now.timestamp() < float(lg.get("next_at") or 0):
            return "password rejected and the attempted version is unknown; retrying after a day"
    if force:
        return ""
    if float(lg.get("ok_at") or 0) >= slot_start(now).timestamp():
        return "already checked in this slot"
    if now.timestamp() < float(lg.get("next_at") or 0):
        return "last login failed, backing off"
    return ""


def on_fail(lg: dict, kind: str, why: str, now: float, digest: str) -> str:
    """Record a login / fetch failure -> alert line to send ("" = none this time). digest = password sha read before this login (so a password changed mid-login is never marked bad).
    Alert lines are Chinese by design (read by the owner in the system bot)."""
    lg["last_error"] = f"{kind}:{why}"[:200]
    if kind == "password":
        lg["fails"] = int(lg.get("fails") or 0) + 1
        lg["bad_pw"] = digest or "?"
        if not digest:
            lg["next_at"] = now + 24 * 3600              # sha unreadable, cannot tell whether it changed: retry after a day (--force waits too)
        if lg.get("alerted_pw") == lg["bad_pw"]:
            return ""
        lg["alerted_pw"] = lg["bad_pw"]
        return "MyCity 登录密码被拒了,为防锁号不再试;改好密码、存进秘密表后会自动恢复"
    n = lg["fails"] = int(lg.get("fails") or 0) + 1
    lg["next_at"] = now + 60 * BACKOFF_MIN[min(n, len(BACKOFF_MIN)) - 1]
    if n == ALERT_AFTER and not lg.get("alerted"):
        lg["alerted"] = True
        return f"MyCity 连续 {n} 次没登上读课程,我会退避后再试,登上了再告诉你"
    return ""


def on_ok(lg: dict, now: float) -> str:
    back = bool(lg.get("alerted") or lg.get("alerted_pw"))
    for k in ("fails", "next_at", "bad_pw", "alerted", "alerted_pw", "last_error", "tried_pw"):
        lg.pop(k, None)
    lg["ok_at"] = now
    return "MyCity 又能登上了,课程监控恢复" if back else ""


# ---------------------------------------------------------------- real login + fetch (login -> read courses -> logout -> trash OTP email)

def fetch_real(st: dict, *, log=print):
    user = O.mailbox_user()
    held: dict = {}

    def password() -> str:                               # record the sha of the password actually submitted (never re-read before login: a change in between would record the wrong version)
        pw = L.read_password()
        st.setdefault("login", {})["tried_pw"] = hashlib.sha256(pw.encode("utf-8")).hexdigest()
        return pw

    def otp(since: float) -> str:
        box = held["box"] = O.connect(user)
        code, ref = O.wait_code(box, since, used=st.get("used_otp") or [], log=log)
        held["ref"] = ref
        st["used_otp"] = ((st.get("used_otp") or []) + [O.used_key(ref)])[-USED_KEEP:]
        return code

    def read(http, token):
        held["accepted"] = True                          # got tokenId = OTP accepted (only then is this email "used" and safe to delete)
        return L.activities(http, token)
    try:
        return L.session(read, user=user, password=password, otp=otp, log=log)
    finally:
        box = held.get("box")
        if box is not None:
            if "ref" in held and held.get("accepted"):
                try:
                    r = box.trash(held["ref"])
                except Exception as e:                   # trashing the email must not affect this run's course result
                    r = f"unknown:{type(e).__name__}"
            elif "ref" in held:
                r = "kept: OTP not accepted, email kept (deleting it might hit a non-OTP email)"
            else:
                r = ""
            if r:
                st["last_trash"] = r
                log(f"OTP email: {r}")
            box.close()


# ---------------------------------------------------------------- calendar reconciliation (details in docs/design/mycity-calendar.md)

def run_op(op: K.Op, st: dict, execute) -> tuple[str, str, str]:
    """Run one step -> (status, raw capability message, request_id actually used). failed -> next run retries as -rN, up to RETRY_MAX; exhausted -> gave_up (no more calls).
    The retry count is kept after success: if the same step is scheduled again it replays the successful id (never falls back to the base id and an old failed receipt)."""
    tries = st.setdefault("tries", {})
    n = int(tries.get(op.rid) or 0)
    if n >= RETRY_MAX:
        return "gave_up", str(st.get("errors", {}).get(op.rid) or ""), op.rid
    used = op.rid if n == 0 else f"{op.rid}-r{n}"
    status, msg = execute(op.cap, op.params, used)
    msg = str(msg or "")
    if status not in ("succeeded", "dry-run", "unknown", "running") and not (status == "rejected" and REUSED_MARK in msg):
        tries[op.rid] = n + 1                            # failed / rejected / needs_clarification / unrecognised status: all treated as not written
        st.setdefault("errors", {})[op.rid] = f"{status}:{msg.strip().split(chr(10), 1)[0]}"[:120]
        return ("gave_up" if n + 1 >= RETRY_MAX else "failed"), st["errors"][op.rid], used
    return status, msg, used


def tell_once(st: dict, key: str, line: str, now: float) -> list[str]:
    told = st.setdefault("told", {})
    if key in told:
        return []
    told[key] = now
    return [line]


def _problem(st: dict, op: K.Op, status: str, msg: str, now: float) -> list[str]:
    """A calendar step did not succeed -> one line to tell (once per item). The raw capability message (may contain parameter names / ids) goes to the log only, never into the push body.
    running = previous execution was interrupted (receipt stuck at running); treated like unknown: never re-run."""
    if status in ("unknown", "running"):
        return tell_once(st, f"{op.rid}:unknown", f"日历:{op.what} 写了但没读回确认(不会重写),去家庭出行日历看一眼", now)
    if status == "gave_up":
        return tell_once(st, f"{op.rid}:gave_up", f"日历:{op.what} 试了 {RETRY_MAX} 次没写成", now)
    if status == "rejected" and REUSED_MARK in msg:
        return tell_once(st, f"{op.rid}:reused", f"日历:{op.what} 之前按同一份报名试过但内容对不上了,没再写,去日历看一眼", now)
    return []


def _next_gen(st: dict, no: str) -> int:
    return int((st.get("gens") or {}).get(no, -1)) + 1


def _bump_gen(st: dict, no: str, gen: int) -> None:
    g = st.setdefault("gens", {})
    g[no] = max(int(g.get(no, -1)), gen)


def _first_place(s: K.Session) -> str:
    return K._loc(s.venue, s.address)


def _decide(c: K.Course, cal: dict, st: dict, lookup, today: date, now: float) -> list[str] | None:
    """No own event for this course in the calendar ledger yet (or last time adopted / unsure): read the family calendar on the first upcoming session day and decide. Re-checked on every login,
    so it follows Alex deleting / editing his own entry. -> None = create our own (cal may already hold a re-adopted own series or covered); list = adopted / unsure (lines to tell)."""
    from gideon import calendar_same as CS
    key, prev = c.no, cal.get(c.no) or {}
    t = today.isoformat()
    s = next((x for x in c.sessions if x.day >= t), c.sessions[-1])
    evs = lookup(date.fromisoformat(s.day))
    if evs is None:                                      # calendar unreadable: keep last decision; first time seen -> create (the capability has its own near-name dedupe)
        return [] if prev.get("mode") in ("adopted", "hold") else None
    for e in evs:                                        # state lost but the calendar holds a series we created: re-adopt it (replaced below if the signature changed)
        m = K.SERIES_UID_RE.fullmatch(str(e.get("uid") or ""))
        if m and m.group(1) == c.no and str(e.get("summary") or "") == c.title:
            uid = str(e["uid"])
            cal[key] = {"mode": "own", "sig": m.group(2), "gen": int(m.group(3)), "uid": uid, "title": c.title,
                        "rid": re.sub(r"-r\d{1,2}$", "", uid[len("gideon-"):]),
                        "kind": "series" if CS.recurring(e) else "single", "course": None}   # take the kind from the calendar entry (never guess from the current session count)
            _bump_gen(st, c.no, int(m.group(3)))
            return None
    w = CS.Want(title=c.title, day=date.fromisoformat(s.day), start=s.start, end=s.end, location=_first_place(s) or c.location,
                source="MyCity 报名")  # event source label (family-visible)
    m = CS.match(w, evs)
    e = m.event or {}
    if m.kind == "none":
        cal.pop(key, None)
        return None
    if m.kind == "same" and CS.ev_hm(e) != s.start:     # all-day placeholder / different time: not this session
        m = CS.Match("hold", e, why="他那条是全天的或钟点对不上")
    if m.kind == "same" and (CS.recurring(e) or len(c.sessions) == 1):   # Alex added the whole course himself: adopt it, do not create or edit his
        short = _series_short(c, e, lookup)
        if not short:
            cal[key] = {"mode": "adopted", "uid": str(e.get("uid") or ""), "title": str(e.get("summary") or "")}
            return []
        m = CS.Match("hold", e, why=short)               # only matches the first few sessions: do not adopt (would report unscheduled sessions as in the calendar)
    if m.kind == "same":                                 # Alex added just this one session: still create the series, cancel this day on it (avoid duplicates)
        cal[key] = {"mode": "new", "covered": sorted(set(prev.get("covered") or []) | {f"{s.day}T{s.start}"})}
        return None
    cal[key] = {"mode": "hold", "uid": str(e.get("uid") or ""), "title": str(e.get("summary") or "")}
    return tell_once(st, f"hold:{key}:{K.sig(c)}", f"日历:家庭出行日历 {K.md(s.day)} 已有「{e.get('summary') or ''}」{CS.when(e)},"
                                                   f"像是报名的 {c.title} 但对不全({m.why}),没另加也没改", now)


def _series_short(c: K.Course, e: dict, lookup) -> str:
    """Before adopting a whole course, check the last session day: Alex's series covers it too -> ""; not covered (ends early / alternate weeks) -> reason it does not fully match. Unreadable -> "" (check at next login)."""
    if len(c.sessions) == 1:
        return ""
    evs = lookup(date.fromisoformat(c.last))
    if evs is None:
        return ""
    uid = str(e.get("uid") or "")
    if any(str(x.get("uid") or "") == uid for x in evs):
        return ""
    return f"他那条排不到最后一次 {K.md(c.last)}"


def _delete_op(rec: dict, rid_tail: str) -> K.Op:
    if rec.get("kind") == "single":
        return K.Op("calendar.delete_event", {"uid": rec["uid"]}, f"{rec['rid']}-{rid_tail}", f"删掉旧的「{rec.get('title')}」")
    return K.Op("calendar.delete_series", {"uid": rec["uid"], "title": rec.get("title") or ""}, f"{rec['rid']}-{rid_tail}",
                f"删掉旧的「{rec.get('title')}」系列")


def _old_of(rec: dict) -> dict:
    return {k: rec[k] for k in ("rid", "uid", "title", "kind", "extra", "main_gone") if k in rec}


def _clean_old(rec: dict, st: dict, execute, now: float, log) -> list[str]:
    """After a series replacement, delete the old ones (possibly several generations) and their extra single events; anything not deleted is retried next run."""
    out, left = [], []
    for old in rec.get("old") or []:
        ops = ([] if old.get("main_gone") else [_delete_op(old, "del")]) + [   # main series already deleted on unenrol: only extras left
            K.Op("calendar.delete_event", {"uid": u, "start": f"{k}:00"}, f"{old['rid']}-del{re.sub(r'[^0-9]', '', k)}",
                 f"删掉旧的「{old.get('title')}」{K.md(k[:10])} 单加的那次") for k, u in (old.get("extra") or {}).items()]
        ok = True
        for op in ops:
            stt, msg, _ = run_op(op, st, execute)
            log(f"  {op.cap} {op.rid}: {stt}")
            if stt != "succeeded":
                ok = False
                out += _problem(st, op, stt, msg, now)
        if not ok:
            left.append(old)
    rec["old"] = left
    return out


def _mark(rec: dict, op: K.Op, used: str) -> None:
    """A follow-up step succeeded -> record it in the calendar ledger (not scheduled again next run); bump this identity's generation."""
    k = rec.setdefault("k", {})
    k[op.ident] = int(k.get(op.ident) or 0) + 1
    what = op.mark[0] if op.mark else ""
    if what == "notes":
        rec["notes"] = op.mark[1]
    elif what == "cancel":
        rec["cancelled"] = sorted(set(rec.get("cancelled") or []) | {op.mark[1]})
    elif what == "over":
        rec.setdefault("over", {})[op.mark[1]] = list(op.mark[2])
    elif what == "extra":
        rec.setdefault("extra", {})[op.mark[1]] = K.uid_of(used)
        rec.setdefault("extra_h", {})[op.mark[1]] = op.mark[2]
    elif what == "extra_h":
        rec.setdefault("extra_h", {})[op.mark[1]] = op.mark[2]
    elif what == "unextra":
        rec.setdefault("extra", {}).pop(op.mark[1], None)
        rec.setdefault("extra_h", {}).pop(op.mark[1], None)


def _course(c: K.Course, cal: dict, st: dict, *, execute, lookup, today: date, now: float, real: bool, log) -> tuple[list[str], str]:
    """One course not yet finished -> (calendar problems to tell, calendar result: created / replaced / same / adopted / hold / "" (not fully written this run))."""
    key = c.no
    rec = cal.get(key)
    if rec is None or rec.get("mode") in ("adopted", "hold", "new"):
        said = _decide(c, cal, st, lookup, today, now)
        if said is not None:
            return said, cal[key]["mode"]
        rec = cal.get(key)
    own = rec if rec and rec.get("mode") == "own" else None
    result = "same"
    if own is None or own.get("sig") != K.sig(c) or own.get("main_gone"):   # main_gone: main deleted on unenrol and the course came back -> new generation
        covered = list((rec or {}).get("covered") or [])
        gen = _next_gen(st, c.no)
        op = K.create_op(c, gen, force=bool(own) or bool(covered))
        if op is None:
            return [], ""
        stt, msg, used = run_op(op, st, execute)
        log(f"  {op.cap} {op.rid}: {stt}")
        if stt != "succeeded":
            if stt == "dry-run" and not real:            # dev session: list the remaining steps after creation (against an empty ledger); nothing is written
                draft = {"rid": op.rid, "uid": K.uid_of(op.rid), "kind": "series" if op.cap != "calendar.create_event" else "single",
                         "covered": covered}
                for o in K.follow_ops(c, draft, today=today, fresh=True):
                    log(f"  {o.cap} {o.rid}: dry-run")
            return _problem(st, op, stt, msg, now), ""
        _bump_gen(st, c.no, gen)
        cal[key] = rec = {"mode": "own", "sig": K.sig(c), "gen": gen, "rid": op.rid, "uid": K.uid_of(used), "title": c.title,
                          "kind": "single" if op.cap == "calendar.create_event" else "series", "course": c.snapshot(),
                          "cancelled": [], "over": {}, "extra": {}, "k": {}, "covered": covered,
                          "old": list((own or {}).get("old") or []) + ([_old_of(own)] if own else [])}
        rec["backfill"] = True                           # a new series also backfills past sessions; if incomplete, continue next run (not only in the creating run)
        result = "replaced" if own and not own.get("main_gone") else "created"
    else:
        rec["course"] = c.snapshot()
    out: list[str] = []
    behind = False
    bad_days: set[str] = set()
    for op in K.follow_ops(c, rec, today=today, fresh=bool(rec.get("backfill"))):   # write the new series' follow-up steps first, then delete the old one
        if op.mark and op.mark[0] == "unextra" and op.mark[1][:10] in bad_days:
            behind = True                                # the new session for that day was not created: keep the old one (never let the session vanish)
            continue
        stt, msg, used = run_op(op, st, execute)
        log(f"  {op.cap} {op.rid}: {stt}")
        if stt == "succeeded":
            _mark(rec, op, used)
        else:
            behind = True
            if op.mark and op.mark[0] == "extra":
                bad_days.add(op.mark[1][:10])
            out += _problem(st, op, stt, msg, now)
    if not behind:
        rec.pop("backfill", None)
    if rec.get("old") and not behind:                    # a new-series step not confirmed (failed / unknown / gave up): keep the old one (never lose sessions on both sides)
        out += _clean_old(rec, st, execute, now, log)
    behind = behind or bool(rec.get("old"))
    return out, ("" if behind else result)


def _gone(rec: dict, st: dict, *, execute, at: datetime, log) -> tuple[list[str], bool, str]:
    """Course disappeared from "my courses" (unenrolled / cancelled / finished) -> (lines, cleaned up, result). Only our own events are cleaned up:
    never started -> delete the whole entry (and extras); started -> cancel only sessions after now (never delete past ones). Adopted / unsure entries are left alone."""
    now = at.timestamp()
    if rec.get("mode") != "own":
        return [], True, ("theirs" if rec.get("mode") == "adopted" else "")
    out = _clean_old(rec, st, execute, now, log) if rec.get("old") else []
    c = K.Course.from_snapshot(rec["course"]) if rec.get("course") else None
    if c is None or not c.sessions or not c.hours[0]:
        return out, not rec.get("old"), ""

    def begins(day: str, hm: str) -> datetime:
        return datetime.fromisoformat(f"{day}T{hm}").replace(tzinfo=at.tzinfo)
    st_ = c.hours[0]
    over, extras = dict(rec.get("over") or {}), dict(rec.get("extra") or {})
    main = [] if rec.get("main_gone") else [_delete_op(rec, "gone")]
    if rec.get("kind") == "single":
        s = c.sessions[0]
        todo = main if begins(s.day, s.start) > at else []
    else:
        cancelled = set(rec.get("cancelled") or [])
        days = [d for d in K.series_days(c) if d not in cancelled]
        when = {d: begins(d, (over.get(d) or [st_])[0]) for d in days}
        started = any(v <= at for v in when.values()) or any(begins(k[:10], k[11:16]) <= at for k in extras)
        gone = bool(rec.get("main_gone"))
        dels = [K.Op("calendar.delete_event", p, K.step_rid(rec, "d" + re.sub(r"[^0-9]", "", k), p),
                     f"{rec.get('title')} {K.md(k[:10])} 单加的那次撤掉", "d" + re.sub(r"[^0-9]", "", k), ("unextra", k))
                for k, u in extras.items() if started is False or gone or begins(k[:10], k[11:16]) > at
                for p in [{"uid": u, "start": f"{k}:00"}]]
        if not started or gone:
            todo = main + dels
        else:
            todo = [K.Op("calendar.cancel_occurrence", p, K.step_rid(rec, "x" + d.replace("-", ""), p), f"{rec.get('title')} {K.md(d)} 不上了",
                         "x" + d.replace("-", ""), ("cancel", d))
                    for d in days if when[d] > at for p in [{"uid": rec["uid"], "occurrence": f"{d}T{st_}:00"}]] + dels
    ok = True
    for op in todo:
        stt, msg, used = run_op(op, st, execute)
        log(f"  {op.cap} {op.rid}: {stt}")
        if stt == "succeeded":
            if op.ident:
                _mark(rec, op, used)
            elif op in main:
                rec["main_gone"] = True                  # remember the main entry is gone: if extras remain and the course returns, do not treat it as still present
        else:
            ok = False
            out += _problem(st, op, stt, msg, now)
    done = ok and not rec.get("old")
    return out, done, ("removed" if done and todo else "")


PRUNE_KEEP = 300


def _prune(st: dict, keep_nos) -> None:
    """Retry ledger: keep everything for tracked courses; for others (temporarily missing from the API) keep the latest PRUNE_KEEP. Never drop on disappearance: when the course returns n restarts at 0,
    the three old failed receipts would be replayed and it would give up without a single fresh attempt."""
    nos = set(keep_nos)
    for k in ("tries", "errors"):
        d = st.get(k) or {}
        mine = {r: v for r, v in d.items() if r.split("-")[1:2] and r.split("-")[1] in nos}
        rest = [(r, v) for r, v in d.items() if r not in mine][-PRUNE_KEEP:]
        st[k] = {**dict(rest), **mine}


def reconcile(cur: dict, st: dict, *, execute, lookup, at: datetime, real: bool, log=print) -> tuple[list[str], dict]:
    """-> (calendar problems to tell, {course number: created / replaced / same / adopted / hold / removed / theirs / ""})."""
    today, now = at.date(), at.timestamp()
    cal = st.setdefault("cal", {})
    lines: list[str] = []
    res: dict[str, str] = {}
    for no, c in cur.items():
        said, r = _course(c, cal, st, execute=execute, lookup=lookup, today=today, now=now, real=real, log=log)
        lines += said
        res[no] = r
    for no in [n for n in cal if n not in cur]:
        said, done, r = _gone(cal[no], st, execute=execute, at=at, log=log)
        lines += said
        res[no] = r if done else ""
        if done:
            cal.pop(no, None)
    _prune(st, set(cur) | set(cal))
    return lines, res


# ---------------------------------------------------------------- messages to Alex (three plain-language sections, must pass the plain-language gate)

# User-facing push templates below are Chinese by design (read by the family).
TAIL = {"created": "已加进家庭出行日历", "replaced": "日历已改", "removed": "日历里已去掉", "same": "日历已对上",
        "adopted": "日历里本来就有,没重复加", "hold": "日历里有个像的,没动", "theirs": "日历里那条是你自己加的,没替你删",
        "": "日历这轮还没写上"}
BEHIND = ("", "hold")                    # these results mean the calendar has not caught up (headline must not say it has)
TOLD_KINDS = ("new", "gone", "time", "venue", "room", "moved", "spot")


def course_message(chs: list[K.Change], res: dict, problems: list[str]) -> tuple[str, str] | None:
    """Changes + per-course calendar results (res, only courses reconciled this run) + calendar problems -> (title, three-section body)."""
    if not chs and not problems:
        return None
    new = [c for c in chs if c.kind == "new"]
    lines, behind = [], 0
    for c in chs:
        r = res.get(c.no, "")
        tail = TAIL.get(r, "") if c.kind in TOLD_KINDS and c.no in res else ""
        behind += bool(c.no in res and r in BEHIND)
        lines.append(c.line + (f",{tail}" if tail else ""))
    if len(lines) > 4:
        lines = lines[:3] + [f"…另有 {len(lines) - 3} 处变动"]
    cal_ok = not problems and not behind
    if chs and len(new) == len(chs):
        head = f"{len(new)} 门新报名的社区课" + ("已在家庭出行日历里" if cal_ok else ",日历还有没弄好的")
        title = "社区课新报名" + ("已进日历" if cal_ok else "")
    elif chs:
        head = f"社区课有 {len(chs)} 处变动" + (",日历已跟上" if cal_ok else ",日历还有没弄好的")
        title = "社区课有变动"
    else:
        head, title = f"社区课日历有 {len(problems)} 处没弄好", "社区课日历没弄好"
    todo = ("去家庭出行日历看一眼:" + ";".join(problems[:2]) if problems
            else "不用你做,日历下一轮会再写" if not cal_ok else "不用你做")
    body = "\n".join([f"结论:{head}", "发生了什么:" + (lines[0] if lines else problems[0]), *lines[1:], f"要你做什么:{todo}"])
    return title, body


def spot_message(line: str, url: str, seen: str = "") -> tuple[str, str]:
    if line.startswith("有空位了"):
        return ("社区课有空位了",
                f"结论:{line}\n发生了什么:你订了这门课的空位提醒,课程页上{f' {seen} ' if seen else ''}刚变成有名额\n"
                f"要你做什么:要报就尽快去报名(名额可能很快被抢走)\n细节:{url}")
    return "社区课空位提醒结束", f"结论:{line}\n发生了什么:课程页显示不能再报名了,这门课的空位提醒已自动取消\n要你做什么:不用你做"


def ops_message(line: str, detail: str = "") -> tuple[str, str]:
    """One system-bot message: line is plain language; detail (raw error, may be technical) goes only in the trailing detail line."""
    head = line.split(";", 1)[0]
    todo = "改好 MyCity 密码后存进秘密表(名字 mycity.password)" if "密码被拒" in line else "不用你做,我会继续盯"
    body = [f"结论:{head[:78]}", f"发生了什么:{line}", f"要你做什么:{todo}"]
    if detail:
        body.append("细节:" + " ".join(str(detail).split())[:200])
    return "MyCity 社区课监控", "\n".join(body)


def agent_message(lines: list[str]) -> tuple[str, str]:
    body = ["结论:MyCity 课程数据的格式变了,先让 AI 读了一遍(日历这次没动)",
            "发生了什么:agent 判读,依据 MyCity 我的课程原文:" + (lines[0] if lines else "读不出课程"), *lines[1:4],
            "要你做什么:不用你做,我会修;想核对就去 MyCity 看一眼"]
    return "社区课数据格式变了", "\n".join(body)


# ---------------------------------------------------------------- API format changed: unwrap in code first, agent fallback only if that fails

def _lists(v, depth: int, out: list) -> list:
    """All lists in the object (down to depth levels) -> [(list, recognised by code?)]."""
    if depth < 0 or not isinstance(v, dict):
        return out
    for x in v.values():
        if isinstance(x, list):
            try:
                ok = bool(x) and all(isinstance(i, dict) for i in x) and bool(K.parse(x))
            except K.ParseError:
                ok = False
            out.append((x, ok))
        elif isinstance(x, dict):
            _lists(x, depth - 1, out)
    return out


def unwrap(payload, depth: int = 3):
    """API wrapped in an extra layer ({"data": [...]} etc.) -> the inner course list. Only a unique one is accepted: if two are recognised (current + history)
    -> return as is (parse reports unrecognised; never treat the wrong one as all enrolments and delete calendar entries); none recognised and the whole object holds a single empty list -> empty list (all dropped)."""
    if not isinstance(payload, dict):
        return payload
    found = _lists(payload, depth, [])
    good = [x for x, ok in found if ok]
    others = [x for x, ok in found if not ok and x]      # unrecognised non-empty lists: possibly current enrolments in a new format
    if len(good) == 1 and not others:
        return good[0]
    if not good and len(found) == 1 and found[0][0] == []:
        return []
    return payload


# keys removed before sending to a model (person names / contact info / account); course name (EventName) and venue (Venue*) are kept
PERSONAL_KEY_RE = re.compile(r"client|customer|member|participant|person|e-?mail|phone|mobile|birth|dob|guardian|parent|contact|"
                             r"user|login|account|kid|child|student|attendee|registrant|enrol|household|family|"
                             r"cell|tel|fax|addr|street|postal|zip|home|guest|owner|payer|emergency|note|comment|"
                             r"^(first|last|full|given|display)_?name$|^name$", re.I)
VENUE_KEY_RE = re.compile(r"venue|facility|location|site", re.I)   # venue address is course info, keep it
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def redact(payload, names) -> str:
    """Raw API payload -> text sent to a cloud model: drop name / contact keys, replace known family names with a placeholder, mask emails, then the runner's generic scrubbing."""
    def walk(v):
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items() if not PERSONAL_KEY_RE.search(str(k)) or VENUE_KEY_RE.search(str(k))}
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, str):
            s = EMAIL_RE.sub("<邮箱>", v)
            for n in names:
                s = re.sub(rf"(?i)\b{re.escape(n)}\b", "孩子", s)
            return s
        return v
    text = json.dumps(walk(payload), ensure_ascii=False)[:AGENT_RAW_MAX]
    from gideon.agents.high import scrub_for_cloud
    return scrub_for_cloud(text)


def family_names() -> set[str]:
    """Family member names / Latin aliases / account display names from the registry (available on first run or after state loss; not only from the last snapshot). Unreadable -> empty."""
    try:
        from gideon import config as C
        reg = C.load_people()
    except Exception:
        return set()
    out: set[str] = set()
    for a in reg.actors:
        if a.role in ("owner", "adult", "child", "family"):
            out.update(x for x in (a.name, *a.aliases) if re.fullmatch(r"[A-Za-z][A-Za-z .'-]{1,40}", x or ""))
    for acc in reg.accounts:
        out.update(acc.names)
    return {w for x in out for w in [x, *x.split()] if len(w) >= 2}


def known_names(st: dict, family=family_names) -> list[str]:
    out = set(family())
    for d in (st.get("courses") or {}).values():
        for w in re.split(r"[\s&]+", str((d or {}).get("client") or "")):
            if len(w) >= 2:
                out.add(w)
    return sorted(out, key=len, reverse=True)


# Agent prompt: Chinese by design (its output lines are shown to the family verbatim).
AGENT_PROMPT = """下面是 City of Example City 社区课报名系统「我的课程」接口的原文(JSON,格式和以前不一样了,程序认不出;人名已去掉)。
今天是 {today}(本地)。请找出今天及以后还要上的课,只输出 JSON:
{{"courses": [{{"no": "课号(原文里的数字串)", "name": "课名", "weekday": "周几", "start": "HH:MM", "end": "HH:MM",
"first": "YYYY-MM-DD", "last": "YYYY-MM-DD", "venue": "场馆"}}]}}
只写原文里有的,⛔ 编;没有还要上的课就给空列表。
【原文】
{raw}
"""


def agent_read_real(raw: str, today: date) -> list[str] | None:
    from gideon.agents.runner import AgentTask, run_agent
    res = run_agent(AgentTask(name=SERVICE, prompt=AGENT_PROMPT.format(today=today.isoformat(), raw=raw), expect="json",
                              required_keys=("courses",), tools="none", timeout_sec=600, priority="background"))
    if not res.ok:
        print("agent fallback also failed to read: " + res.summary())
        return None
    return agent_lines(res.data, raw, today)


def _window(raw: str, no: str, needles) -> str | None:
    """All needles within AGENT_WINDOW chars around one occurrence of the course number -> that window (never stitch fields from different courses into one)."""
    for m in re.finditer(re.escape(no), raw):
        win = raw[max(0, m.start() - AGENT_WINDOW): m.end() + AGENT_WINDOW]
        if all(n in win for n in needles):
            return win
    return None


def agent_lines(data, raw: str, today: date | None = None) -> list[str] | None:
    """Validate model output: course number / first session / start time must be in the same window of the raw text; end / last session / venue are dropped if not in that window (no fabrication);
    a course whose last session (or first, if none) is before today is finished and not listed. -> one line per course; none valid -> None."""
    items = data.get("courses") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    out = []
    for it in items[:10]:
        if not isinstance(it, dict):
            continue
        v = {k: " ".join(str(it.get(k) or "").split())[:80] for k in ("no", "name", "weekday", "start", "end", "first", "last", "venue")}
        if not (K.NO_RE.fullmatch(v["no"]) and K.HM_RE.fullmatch(v["start"]) and K.DAY_RE.fullmatch(v["first"])):
            continue
        win = _window(raw, v["no"], (v["first"], v["start"]))
        if win is None:
            continue
        for k in ("end", "last", "venue", "name"):
            if v[k] and v[k] not in win:
                v[k] = ""
        if today is not None and (v["last"] if K.DAY_RE.fullmatch(v["last"]) else v["first"]) < today.isoformat():
            continue
        try:
            v["weekday"] = K.CN_WEEK[date.fromisoformat(v["first"]).weekday()]
        except ValueError:
            continue
        out.append(f"{v['name'] or '课'}(课号 {v['no']}):{v['weekday']} {v['start']}{('–' + v['end']) if v['end'] else ''},"
                   f"{v['first']} 起" + (f"到 {v['last']}" if v["last"] else "") + (f",{v['venue']}" if v["venue"] else ""))
    return out or None


# ---------------------------------------------------------------- one run

def run(st: dict, *, now: datetime, real: bool, force: bool, fetch, execute, lookup, push, alert, spot_fetch,
        pw_digest, agent, save=lambda: None, log=print) -> int:
    """One run: spot subscriptions -> (when due) courses -> send (including anything unsent from last run). push / alert(title, body, rid) -> status.
    save(): saved right after login bookkeeping / calendar reconciliation (so a push failure later never loses "password rejected" or "calendar written" records)."""
    rc = 0
    ts = now.timestamp()
    outbox: list[dict] = []
    pend = st.setdefault("pending", [])

    def flush() -> None:                                 # move this run's messages into the outbox first, then save: nothing is lost if the process exits midway
        pend.extend({**m, "tries": 0, "at": ts} for m in outbox)
        outbox.clear()
        save()

    # 1. spot subscriptions
    subs = st.setdefault("spots", {})
    for eid, sub in list(subs.items()):
        try:
            info, err = P.parse(spot_fetch(eid), eid), None
        except P.SpotError as e:
            info, err = None, e
        new, line, warn = P.step(sub, info, err, ts)
        if new is None:
            subs.pop(eid, None)
        else:
            subs[eid] = new
        if line:
            t, b = spot_message(line, P.url_of(eid), now.strftime("%H:%M"))
            outbox.append({"cat": CATEGORY, "title": t, "body": b, **({"spot": eid} if line.startswith("有空位了") else {})})
        if warn:
            t, b = ops_message(warn, f"课程页 {P.url_of(eid)} {(new or {}).get('last_error') or ''}")
            outbox.append({"cat": OPS_CATEGORY, "title": t, "body": b})

    # 2. my courses
    lg = st.setdefault("login", {})
    why = login_due(lg, now, pw_digest, force=force)
    if why:
        log(f"not logging in this run: {why}")
        if lg.get("bad_pw") and lg.get("alerted_pw") != lg["bad_pw"] and why.startswith("password rejected"):
            lg["alerted_pw"] = lg["bad_pw"]
            t, b = ops_message("MyCity 登录密码被拒了,为防锁号不再试;改好密码、存进秘密表后会自动恢复", lg.get("last_error") or "")
            outbox.append({"cat": OPS_CATEGORY, "title": t, "body": b})
    else:
        lg.pop("tried_pw", None)
        digest = pw_digest()                             # fallback; a real login records the sha actually submitted (tried_pw)
        try:
            payload = fetch(st)
        except (L.LoginError, O.OtpError) as e:
            rc = 1
            log(f"login / fetch failed: {e.kind} {e}")
            shape = getattr(e, "shape", None)
            if shape:
                log("login step shape: " + json.dumps(shape, ensure_ascii=False)[:600])
            warn = on_fail(lg, e.kind, str(e), ts, lg.pop("tried_pw", None) or digest)
            if warn:
                t, b = ops_message(warn, lg.get("last_error") or "")
                outbox.append({"cat": OPS_CATEGORY, "title": t, "body": b})
            flush()
        else:
            back = on_ok(lg, ts)
            if back:
                t, b = ops_message(back)
                outbox.append({"cat": OPS_CATEGORY, "title": t, "body": b})
            flush()
            rc = max(rc, _courses(st, payload, at=now, real=real, execute=execute, lookup=lookup, agent=agent,
                                  outbox=outbox, log=log))
            flush()

    # 3. send (unsent messages from last run first)
    flush()
    keep = []
    for m in pend:
        eid = m.get("spot")
        sub = subs.get(eid) or {} if eid else {}
        if eid and sub.get("armed", True):               # full again / unsubscribed before resend: never send a stale "spot open"
            log(f"not resending 《{m['title']}》: course is full again or unsubscribed")
            continue
        if eid and sub.get("last_error"):                # course page unreadable this run: spot status unknown, hold it
            keep.append(m)
            continue
        base = f"myr-push-{_h(m['cat'], m['title'], m['body'], m.get('at'))}"   # includes enqueue time: the same words on a later day are a new message
        rid = base if not m["tries"] else f"{base}-r{m['tries']}"
        fn = alert if m["cat"] == OPS_CATEGORY else push
        status = fn(m["title"], m["body"], rid)
        log(f"push 《{m['title']}》: {status}")
        if status == "failed" and m["tries"] + 1 < PUSH_TRIES:
            keep.append({**m, "tries": m["tries"] + 1})
            rc = max(rc, 1)
    st["pending"] = keep
    cut = ts - TOLD_KEEP_DAYS * 86400
    st["told"] = {k: v for k, v in (st.get("told") or {}).items() if isinstance(v, (int, float)) and v >= cut}
    return rc


def _courses(st: dict, payload, *, at: datetime, real: bool, execute, lookup, agent, outbox: list, log) -> int:
    ts, today = at.timestamp(), at.date()
    try:
        courses = K.parse(unwrap(payload))
    except K.ParseError as e:
        log(f"course data unrecognised: {e}")
        dig = _h(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        if st.get("agent_seen") != dig:
            st["agent_seen"] = dig
            lines = agent(redact(payload, known_names(st)), today)
            t, b = agent_message(lines or ["agent 也没读出课程"])
            outbox.append({"cat": CATEGORY, "title": t, "body": b})
            t, b = ops_message("MyCity 课程数据格式变了,日历暂停跟进,等修", str(e))
            outbox.append({"cat": OPS_CATEGORY, "title": t, "body": b})
        return 1
    cur = K.current(courses, today)
    old = {no: K.Course.from_snapshot(d) for no, d in (st.get("courses") or {}).items() if isinstance(d, dict)}
    alive = any(o.last >= today.isoformat() for o in old.values())
    if not cur and alive:                                # all unfinished courses vanished at once: assume an API glitch, only believe it if still empty next slot (never wipe the calendar on one empty read)
        prev = float(st.get("empty_seen") or 0)
        recent = prev > 0 and ts - prev < 24 * 3600
        if not (recent and prev < slot_start(at).timestamp()):
            if not recent:
                st["empty_seen"] = ts
            log("no courses read this time (there were some last time), checking again next slot")
            return 0
    st.pop("empty_seen", None)
    chs = K.changes(old, cur, today)
    problems, res = reconcile(cur, st, execute=execute, lookup=lookup, at=at, real=real, log=log)
    for ch in chs:
        log(ch.line)
    msg = course_message(chs, res, problems)
    if msg:
        outbox.append({"cat": CATEGORY, "title": msg[0], "body": msg[1]})
    st["courses"] = {no: c.snapshot() for no, c in cur.items()}
    st["checked_at"] = ts
    return 0


# ---------------------------------------------------------------- real dependencies

def execute_real(real: bool):
    def run_(cap: str, params: dict, rid: str) -> tuple[str, str]:
        if not real:
            return "dry-run", "dry-run: not written"
        import getpass
        from gideon import config as C
        from gideon.core.executor import Executor
        from gideon.core.store import Store
        out = Executor(C.load(), Store()).execute(cap, params, principal_kind="cli", principal_id=getpass.getuser(), request_id=rid)
        msg = str(out.message or "")
        if out.status == "failed" and out.receipt is not None and getattr(out.receipt, "error", ""):
            msg = str(out.receipt.error)
        return out.status, msg
    return run_


def pusher(real: bool, category: str, log=print):
    def push(title: str, body: str, rid: str) -> str:
        if not real:
            log(f"(dry-run, not pushed)[{category}]《{title}》\n{body}")
            return "dry-run"
        from gideon import notifyclient
        return notifyclient.push(title, body, category, rid, service=SERVICE, to="alex", real=True)
    return push


def is_dispatch() -> bool:
    from gideon.core.executor import DISPATCH_SESSION_ENV
    return bool(os.environ.get(DISPATCH_SESSION_ENV))


def known_ids(st: dict) -> dict:
    return {str(d.get("no") or no): str(d.get("id") or "") for no, d in (st.get("courses") or {}).items() if isinstance(d, dict)}


def spots_cmd(st: dict, action: str, what: str, *, fetch=P.fetch, now: float | None = None) -> tuple[bool, str]:
    """Spot subscriptions: add / remove / list -> (save state?, user-facing reply, Chinese by design). add reads the course page once (read-back) before recording."""
    subs = st.setdefault("spots", {})
    if action == "list":
        if not subs:
            return False, "现在没有在盯空位的课"
        return False, "\n".join(f"- {s.get('name') or eid}(课号 {s.get('no') or '?'}):上次看剩 {s.get('spots_left')} 个名额"
                                for eid, s in subs.items())
    try:
        eid = P.event_id_of(what, known_ids(st))
    except P.SpotError as e:
        if action == "remove":                           # unsubscribe by course number / name (must exist in subscriptions)
            hit = [k for k, s in subs.items() if what and what in (s.get("no"), s.get("name"))]
            if len(hit) == 1:
                eid = hit[0]
            else:
                return False, f"没认出要取消哪门:{e}"
        else:
            return False, f"没订上:{e}"
    if action == "remove":
        if eid not in subs:                              # course number maps to a different EventId now: look up by recorded number / name
            hit = [k for k, x in subs.items() if what and what in (x.get("no"), x.get("name"))]
            eid = hit[0] if len(hit) == 1 else eid
        s = subs.pop(eid, None)
        return (True, f"已取消 {s.get('name') or eid} 的空位提醒") if s else (False, "这门课本来就没在盯")
    if eid in subs:
        return False, f"{subs[eid].get('name') or eid} 已经在盯了"
    if len(subs) >= P.SUBS_MAX:
        return False, f"最多同时盯 {P.SUBS_MAX} 门,先取消一门"
    try:
        info = P.parse(fetch(eid), eid)
    except P.SpotError as e:
        return False, f"没订上:课程页读不出({e})"
    t = time.time() if now is None else now
    why = P.over(info, t)
    if why:
        return False, f"没订上:{info.get('name') or eid} {why}"
    now_room = P.has_room(info)
    subs[eid] = {"id": eid, "no": info.get("no"), "name": info.get("name"), "time": info.get("time"),
                 "spots_left": info.get("spots_left"), "armed": not now_room, "added_at": t}   # already has room at subscribe time: told now, never repeated next run
    return True, (f"已订:{info.get('name')}(课号 {info.get('no')})" +
                  (f";它现在就有 {info['spots_left']} 个名额,要报直接去报" if now_room else ";现在是满的,有空位我经 Elsa 告诉你"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="MyCity community course watcher")
    ap.add_argument("--real", action="store_true", help="also really write the calendar, push and save state in dev / dispatch sessions (default dry-run)")
    ap.add_argument("--force", action="store_true", help="ignore login slots / backoff and log in this run (for acceptance; sends an OTP email; still skipped after a rejected password)")
    sub = ap.add_subparsers(dest="cmd")
    sp = sub.add_parser("spots", help="spot-alert subscriptions: add / remove / list")
    sp.add_argument("action", choices=("add", "remove", "list"))
    sp.add_argument("what", nargs="?", default="", help="PerfectMind course page URL / EventId / course number of one of Mia's enrolled courses")
    a = ap.parse_args(argv)
    real = a.real or not is_dispatch()
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.parent / "watch.lock", "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if a.cmd == "spots":
                print("监控正在跑,这次没做;过一两分钟再来")  # reply relayed to the family (Chinese by design)
                return LOCK_BUSY
            print("previous run still in progress, skipping this run")
            return 0
        try:
            st = load_state(path)
        except OSError as e:                             # unreadable (permissions / I/O): never run with an empty ledger (saving would overwrite subscriptions and the password stop)
            print(f"state file unreadable ({type(e).__name__}), skipping this run")
            return 1
        if a.cmd == "spots":
            changed, text = spots_cmd(st, a.action, a.what)
            print(text)
            if changed and real:
                save_state(path, st)
            elif changed:
                print("(dry-run, not saved; add --real to record)")
            return 0
        from gideon import calendar_same as CS

        def save():
            if real:
                save_state(path, st)
                return
            lg = st.get("login") or {}                   # dev sessions log in for real too: record a rejected password / used OTP email (never resubmit a rejected password)
            if lg.get("bad_pw") or st.get("used_otp"):
                try:
                    disk = load_state(path)
                    dl = disk.setdefault("login", {})
                    for k in ("bad_pw", "next_at", "last_error"):
                        if lg.get(k):
                            dl[k] = lg[k]
                    disk["used_otp"] = st.get("used_otp") or disk.get("used_otp") or []
                    save_state(path, disk)
                except OSError as e:
                    print(f"dev session: login ledger not saved: {type(e).__name__}")
        rc = run(st, now=datetime.now(home_tz()), real=real, force=a.force, fetch=fetch_real, execute=execute_real(real),
                 lookup=CS.lookup_real, push=pusher(real, CATEGORY), alert=pusher(real, OPS_CATEGORY), spot_fetch=P.fetch,
                 pw_digest=L.password_digest, agent=agent_read_real, save=save)
        save()
        if not real:
            print("(dry-run: state not saved)")
        return rc


if __name__ == "__main__":
    sys.exit(main())
