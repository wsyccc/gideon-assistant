# -*- coding: utf-8 -*-
"""school-calendar-watch: pulls the official EXS school calendar daily and diffs it against the last snapshot;
only closures / date changes relevant to Mia's campus trigger one Bark push. In June-August it also reminds Alex to
confirm next year's grade / class / school hours.

Report only, never fixes. `request_id` is derived from the notification-relevant diff (same convention as
`calendar_tz_audit.request_id_for`): re-running the same diff never re-pushes; a changed diff is a new event. The
snapshot is a standalone JSON state file (`~/.local/state/gideon/calendar/school_snapshot.json`, overridable via
`GIDEON_STATE_DIR`), not the 24h dedupe of `notify.owner_push` (that is a safety gate); this is plain operational
state, and losing it costs at most one extra push. If the check itself cannot read (HA down) -> non-zero exit,
left to service-health.

User-facing push titles / bodies in this module are Chinese by design.
"""
from __future__ import annotations

import functools
import getpass
import hashlib
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

REMINDER_MONTHS = {6, 7, 8}


def default_state_path() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "calendar" / "school_snapshot.json"


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, path)


def _sig(e: dict) -> str:
    # Include description: _same_event() treats a description change as a change; if the request_id signature
    # omitted it, two different description edits on one uid would reuse one idempotency key and the Executor
    # would silently swallow the second real change.
    return f"{e.get('uid')}@{e.get('start')}@{e.get('end')}@{e.get('summary')}@{e.get('description')}"


def request_id_for(worthy: dict, fallback: dict | None = None, fallback_events: list[dict] | None = None) -> str:
    parts = ["added:" + _sig(e) for e in sorted(worthy["added"], key=_sig)]
    parts += ["removed:" + _sig(e) for e in sorted(worthy["removed"], key=_sig)]
    parts += ["changed:" + _sig(o) + ">" + _sig(n) for o, n in sorted(worthy["changed"], key=lambda t: _sig(t[0]))]
    if fallback is not None:
        # fallback['situation'] is often just a coarse "N items look like closures but weren't recognized"
        # (the real content is in fallback_events). Using only situation would make request_id depend on the
        # count alone: with worthy empty, different events with the same count would collide and the Executor's
        # request_id idempotency would reject the second real change (same pitfall _sig() guards against).
        # Hash the concrete event signatures too, so different content always yields a different id.
        parts.append("fallback:" + fallback.get("situation", ""))
        parts += ["fallback_event:" + _sig(e) for e in sorted(fallback_events or [], key=_sig)]
    key = "|".join(parts)
    return "school-watch-" + hashlib.sha256(key.encode()).hexdigest()[:16]


def message(worthy: dict, fallback: dict | None = None) -> tuple[str, str]:
    lines = [f"新增:{e['summary']}({(e.get('start') or '')[:10]})" for e in worthy["added"]]
    lines += [f"取消:{e['summary']}({(e.get('start') or '')[:10]})" for e in worthy["removed"]]
    lines += [f"改期:{n['summary']}({(o.get('start') or '')[:10]} → {(n.get('start') or '')[:10]})"
              for o, n in worthy["changed"]]
    parts = list(lines)
    if fallback is not None:
        parts.append(f"{fallback['label']}:{fallback['verdict']}")
    title = f"EXS 校历变化:{len(lines)} 条跟 Mia 有关" + ("" if fallback is None else "(另有看不懂的改动)")
    body = "；".join(parts) + "。查:bin/gideon run school.day_status"
    return title, body


def year_reminder_message(upcoming_year: int, published: bool) -> tuple[str, str]:
    title = f"{upcoming_year}-{upcoming_year + 1} 学年前确认一下"
    status = "已经看到" if published else "还没看到"
    body = (f"6-8 月例行提醒:跟学校确认 Mia 新学年年级 / 班级 / 上下学时间;{status} EXS 发布 "
            f"{upcoming_year} 年 9 月起的新学年校历。查:bin/gideon run school.day_status")
    return title, body


def family_state_path() -> Path:
    return default_state_path().with_name("school_familyday.json")


def family_days(execute, push, events_list: list[dict], today: date, campus, *, path: Path, get=None, real: bool = True) -> int:
    """School family days for Mia's campus in the school calendar -> all-day calendar events (school_family_day;
    request_id shared with Klasso / Gmail / EXS so it is written once). Only a fresh write gets a push line; writes by
    other sources (replays) are not announced.
    "Fresh" = the request_id was absent from the receipt store before writing; it is persisted to path's pending
    before writing (so a crash after writing still pushes). A failed push stays pending and retries next run with a
    new request_id. A failed write is not pushed, is removed from pending, exits 1 and retries next run. -> exit code."""
    from gideon import school_family_day as FD
    from gideon.connectors import school as S
    st = load_state(path)
    pending: dict = {d: s for d, s in (st.get("pending") or {}).items() if d >= today.isoformat()}
    n_try = int(st.get("note_try") or 0)

    def save():
        save_state(path, {"pending": pending, "note_try": n_try})
    days = FD.days_from_events(events_list, today, lambda e: S.applies_to_campus(e, campus))
    fresh = [d for d in days if real and get is not None and get(FD.request_id(d)) is None and d.isoformat() not in pending]
    for d in fresh:                                            # record "to push" before writing: crash after write = still pending next run
        pending[d.isoformat()] = "writing"
    save()
    failed = 0
    for r in (FD.write(days, execute, get=get, real=real) if days else []):
        k = f"{r.day:%Y-%m-%d}"
        if r.status == "failed":
            failed += 1
            print(f"family day not written: {r.line()}")
            pending.pop(k, None)
        elif k in pending:
            pending[k] = r.status                              # succeeded / replayed (crashed after last write) / unknown / exists
    save()
    if not pending or any(s == "writing" for s in pending.values()):
        return 1 if failed else 0
    res = [FD.Result(date.fromisoformat(d), s if s != "replayed" else "succeeded") for d, s in sorted(pending.items())]
    added, unsure = FD.lines(res)
    body = "\n".join(x for x in (added, unsure) if x)
    stp = push("EXS 校历:学校家庭日", body, "school-familyday-note-" + "-".join(d.replace("-", "") for d in sorted(pending))
               + (f"-t{n_try}" if n_try else ""))
    print(f"family day: {body} (push {stp})")
    if stp in ("succeeded", "unknown"):
        pending.clear()
        n_try = 0
        save()
        return 1 if failed else 0
    n_try += 1
    save()
    return 1


def activity_days(execute, events_list: list[dict], today: date, campus, *, path: Path, get=None, real: bool = True,
                  newsletters=None, look=None) -> int:
    """School activity days (Hero Day / Field Trip / Concert / Grandparents Day ...) -> all-day calendar events
    (school_activity): school calendar ∪ newsletter Key Dates; follow changes, delete when withdrawn (and not moved).
    Newsletter unreadable / unrecognized lines -> create only, never update or delete.
    Before creating, read that day's family calendar (calendar.events, read-only); skip if someone already created the
    same all-day event (e.g. a manual "Grandparents Day"). No separate push (the shared calendar notifies phones).
    newsletters(today, campus) -> (events, incomplete issues) is injectable; look(d) -> that day's family calendar
    events, injectable (default via executor calendar.events). -> exit code (1 if any write failed)."""
    from gideon import school_activity as A
    from gideon.connectors import school_keydates as KD
    from gideon.connectors import school as S
    fetch = newsletters or KD.fetch_issues
    campuses = [campus]                                         # campus changes across school years within the window: read the new campus's newsletters too
    for d in (today + timedelta(days=n) for n in range(0, A.WINDOW_DAYS + 1, 30)):
        try:
            c = S.campus_for_grade(S.grade_for_date(d))
        except ValueError:
            continue
        if c not in campuses:
            campuses.append(c)
    news, full = [], True
    for c in campuses:
        try:
            got, incomplete = fetch(today, c)
            news += got
            full = full and not incomplete
        except KD.Unavailable as e:
            print(f"activity days: {c} newsletters unreadable ({e}); create-only this run")
            full = False

    def existing(d: date) -> list[dict]:                      # existing family-calendar events that day (read-only): skip if already created
        import uuid
        o = execute("calendar.events", {"start": d.isoformat(), "days": 1},
                    f"school-activity-look-{d:%Y%m%d}-{uuid.uuid4().hex[:8]}")
        if o.status != "succeeded":
            raise RuntimeError(f"calendar.events {o.status}")
        return list(o.receipt.result.get("events") or [])
    rep = A.sync(list(events_list) + list(news), today, execute, path=path, get=get, news_full=full, real=real,
                 existing=look or existing)
    for x in rep.lines:
        print(f"activity days: {x}")
    if not rep.lines:
        print("activity days: nothing to change")
    return 1 if rep.failed else 0


def school_day_state_path() -> Path:
    return default_state_path().with_name("school_day.json")


SCHOOL_DAY_TITLE = "家庭日历已按 EXS 校历更新"


SD_MAX_ATTEMPTS = 3                                            # max request_ids to try after the same plan failed (not written)


def _sd_rid(plan: dict, get) -> str | None:
    """The real-write request_id comes from the plan signature (sig: plan content + current segment ETags): re-running
    the same situation = replay, no rewrite; previous failed (not written) -> -r2 / -r3; succeeded / unknown -> keep
    (never re-run on unknown). All used up -> None."""
    base = "schoolday-sync-" + plan["sig"]
    for n in range(1, SD_MAX_ATTEMPTS + 1):
        rid = base if n == 1 else f"{base}-r{n}"
        rec = get(rid) if get is not None else None
        if rec is None or rec.status != "failed":
            return rid
    return None


def _settle(pending: list, get) -> list[dict]:
    """Verify last run's pending against receipts: never executed (crashed before the call) / failed -> drop;
    succeeded -> confirmed; anything else -> unconfirmed. Legacy string entries count as confirmed. Without a receipt
    store (get=None) entries are kept as-is."""
    out = []
    for p in pending:
        if isinstance(p, str):
            out.append({"line": p, "rid": "", "sure": True})
            continue
        if not isinstance(p, dict) or "line" not in p:
            continue
        if p.get("sure") or get is None or not p.get("rid"):
            out.append(p)
            continue
        rec = get(p["rid"])
        if rec is None or rec.status == "failed":
            continue
        out.append({**p, "sure": rec.status == "succeeded"})
    return out


def school_days(execute, push, today: date, *, path: Path, real: bool = True, get=None, nonce=None) -> int:
    """School-day time-block reconciliation (connectors/school_day.py).
    1. dry-run computes the plan (fresh request_id each time, no write); 2. per-day changes -> persist to path's
    pending first (crash after write still pushes); 3. real write (request_id from _sd_rid, expect=plan signature:
    if the situation changed it fails without writing); succeeded -> push as planned, unknown -> push marked
    unconfirmed, failed -> drop this pending; 4. push to the EXS group; a failed push retries next run with -t<n>.
    Newly created segments (first run) have no "before" and are not announced.
    real=False (dev / dispatch session): print the plan only; no write, no pending, no push. -> exit code."""
    import uuid
    st = load_state(path)
    n_try = int(st.get("note_try") or 0)
    pending: list[dict] = list(st.get("pending") or []) if not real else _settle(st.get("pending") or [], get)

    def save():
        save_state(path, {"pending": pending, "note_try": n_try})
    plan_rid = f"schoolday-plan-{today:%Y%m%d}-{nonce or uuid.uuid4().hex[:10]}"
    # observe: only the daily reconciliation counts toward "exception revert needs two consecutive days" (manual runs don't); dev sessions don't record
    po = execute("calendar.school_day_sync", {"dry_run": True, "observe": real}, plan_rid)
    rc = 0
    if po.status != "succeeded":
        print(f"school-day blocks: no plan computed: {po.status} {po.message}")
        if not real:
            return 1
        rc = 1
    else:
        plan = po.receipt.result
        made = [x["key"] for x in plan["segments"] if x["action"] == "create"]
        todo = [x["key"] for x in plan["segments"] if x["action"] != "same"]
        lines = [c["line"] for c in plan["changes"]]
        print(f"school-day blocks plan: write {todo or 'none'}" + (f" (create {made})" if made else "")
              + ("; " + "; ".join(lines) if lines else "; no per-day changes"))
        for inc in plan.get("newsletter_incomplete") or []:       # reverts frozen: log which issue and line (fix LINE_RE)
            print(f"school-day blocks: newsletter '{inc.get('title')}' has unrecognized Key Dates lines; issue incomplete -> reverts frozen, not used to widen bounds: "
                  + " | ".join(inc.get("lines") or []))
        if not real:
            return 0
        rid = _sd_rid(plan, get) if todo else None
        if todo and rid is None:
            print("school-day blocks: same plan failed 3 times; not retrying until the situation changes")
            rc = 1
        elif todo:
            pending += [{"line": x, "rid": rid, "sure": False} for x in lines
                        if not any(p["line"] == x and p["rid"] == rid for p in pending)]
            save()                                                 # record before writing: crash after write still pushes next run
            out = execute("calendar.school_day_sync", {"expect": plan["sig"], "observe": True}, rid)
            print(f"school-day blocks write: {out.status} {out.message}")
            if out.status == "succeeded":
                for p in pending:
                    if p["rid"] == rid:
                        p["sure"] = True
            elif out.status == "failed":
                pending = [p for p in pending if p["rid"] != rid]  # failed before any side effect: calendar unchanged, say nothing
                rc = 1
            else:
                rc = 1                                             # unknown: may have changed; push but mark unconfirmed
            save()
    if not pending:
        return rc
    body = "\n".join(p["line"] if p["sure"] else f"{p['line']}(可能已改,没读回确认)" for p in pending)
    # include which real writes this batch came from (rid has plan sig + ETag): a repeated A->B with identical text is still a new push
    key = hashlib.sha256((body + "|" + ",".join(sorted({p.get("rid", "") for p in pending}))).encode()).hexdigest()[:12]
    stp = push(SCHOOL_DAY_TITLE, body, f"schoolday-note-{key}" + (f"-t{n_try}" if n_try else ""))
    print(f"school-day blocks change notice: {stp}")
    if stp in ("succeeded", "unknown"):
        pending.clear()
        n_try = 0
        save()
        return rc
    n_try += 1
    save()
    return 1


def run(execute, push, *, state_path: Path, today: date, agent_judge=None, family=None, school_day=None,
        activity=None) -> int:
    """execute(cap_id, params, request_id) -> Outcome-like; push(title, body, request_id) -> status.
    `agent_judge` defaults to `calendar_fallback.judge` (injectable for tests).
    family(events_list, today, campus) -> exit code: write school family days to the calendar (None = skip).
    school_day(today) -> exit code: school-day time-block reconciliation (None = skip).
    activity(events_list, today, campus) -> exit code: write school activity days as all-day events (None = skip).
    Returns the exit code."""
    from gideon.connectors import calendar_fallback as CF   # deferred import inside the function: same convention as
    from gideon.connectors import school as S                # calendar_tz_audit/audit.py, avoiding module-level imports after
                                                               # sys.path.insert hitting E402 (no noqa exceptions)
    judge = agent_judge or CF.judge
    out = execute("school.calendar_snapshot", {}, "school-watch-fetch-" + today.isoformat())
    if out.status != "succeeded":
        print(f"school calendar fetch failed: {out.status} {out.message}")
        return 1
    events_list = out.receipt.result["events"]
    new_digest = S.events_digest(events_list)
    campus = S.campus_for_grade(S.grade_for_date(today))

    state = load_state(state_path)
    fam_rc = 0
    if family is not None:
        from gideon import school_family_day as FD
        try:
            fam_rc = family(events_list, today, campus)
        except FD.ERRORS as e:                                 # family-day calendar errors don't block the calendar diff
            print(f"family-day calendar write failed: {type(e).__name__}: {e}")
            fam_rc = 1
    act_rc = 0
    if activity is not None:
        from gideon import school_family_day as FD
        try:
            act_rc = activity(events_list, today, campus)
        except FD.ERRORS as e:                                 # activity-day calendar errors don't block the calendar diff
            print(f"activity-day calendar write failed: {type(e).__name__}: {e}")
            act_rc = 1
    sd_rc = 0
    if school_day is not None:                                 # family days first (their all-day events feed the school-day family-day hours)
        try:
            sd_rc = school_day(today)
        except (OSError, ValueError, LookupError, RuntimeError, TypeError) as e:   # never blocks the calendar diff
            print(f"school-day blocks error: {type(e).__name__}: {e}")
            sd_rc = 1
    old_digest = state.get("digest")
    last_campus = state.get("last_campus")
    rc = 0

    if old_digest is None:
        print(f"first run: baseline snapshot of {len(new_digest)} events, nothing pushed")
        digest_to_save, campus_to_save = new_digest, campus
    else:
        diff = S.diff_digests(old_digest, new_digest)
        # The 400-day window slides daily: past events dropping out is normal, not an EXS cancellation.
        diff["removed"] = [e for e in diff["removed"] if not S.is_past(e, today)]
        worthy = S.notify_worthy(diff, campus)
        if last_campus is not None and last_campus != campus:
            # Campus changed (moving up a grade across campuses): the diff only sees what changed in this run;
            # events already in the snapshot that become relevant only via the new campus would be missed, so rescan all.
            seen_uids = {e["uid"] for e in worthy["added"]} | {o["uid"] for o, _ in worthy["changed"]}
            catch_up = [e for e in new_digest.values() if e.get("uid") not in seen_uids
                        and S.applies_to_campus(e, campus) and S.is_closure_event(e)]
            worthy = {**worthy, "added": worthy["added"] + catch_up}
        # Unrecognized entries: added / moved / removed items that look like closures but match no known keyword
        # and are relevant to Mia's campus go to an agent for judgment instead of being silently dropped. Items
        # already in worthy (known closures) are skipped. Removed items are checked too: an unrecognized wording
        # withdrawn by EXS would otherwise never reach worthy["removed"] nor the candidates, losing the cancellation
        # (same scenario notify_worthy handles for known closures).
        def _maybe(e):
            return S.applies_to_campus(e, campus) and S.possibly_closure_event(e)

        worthy_uids = ({e["uid"] for e in worthy["added"]} | {n["uid"] for _, n in worthy["changed"]}
                      | {e["uid"] for e in worthy["removed"]})
        maybe_closure = [e for e in diff["added"] + diff["removed"] if e.get("uid") not in worthy_uids and _maybe(e)]
        # Check both sides of changed: if a closure-like wording is edited into a normal event, the old version o
        # must still trigger the fallback or the withdrawal is never reported (mirrors notify_worthy's
        # relevant(o) or relevant(n)).
        maybe_closure += [n for o, n in diff["changed"] if n.get("uid") not in worthy_uids and (_maybe(o) or _maybe(n))]
        fallback = None
        if maybe_closure:
            fallback = judge(
                name="school-calendar-watch", today=today,
                # situation feeds a Chinese LLM prompt and the owner's Bark fallback (Chinese by design)
                situation=f"{len(maybe_closure)} 条校历改动看着像停课类但没匹配到已知关键词(可能是新说法)",
                evidence=json.dumps(maybe_closure, ensure_ascii=False))
        if S.notify_worthy_empty(worthy) and fallback is None:
            print("school calendar: no new changes relevant to Mia")
            digest_to_save, campus_to_save = new_digest, campus
        else:
            title, body = message(worthy, fallback)
            st = push(title, body, request_id_for(worthy, fallback, maybe_closure))
            print(f"push: {st} -- {title}")
            if st in ("succeeded", "unknown"):
                digest_to_save, campus_to_save = new_digest, campus
            else:
                # push not confirmed: don't fold this diff into the baseline; keep the old digest / campus so the
                # same diff is recomputed and retried next run (otherwise a failed push is lost forever).
                digest_to_save, campus_to_save = old_digest, last_campus
                rc = 1

    last_reminder_year = state.get("last_reminder_year")
    if today.month in REMINDER_MONTHS and last_reminder_year != today.year:
        upcoming = S.school_year_start(today) + 1
        published = S.calendar_published_for_school_year(events_list, upcoming)
        title, body = year_reminder_message(upcoming, published)
        st = push(title, body, f"school-year-reminder-{upcoming}")
        print(f"new school year reminder: {st}")
        if st in ("succeeded", "unknown"):
            last_reminder_year = today.year
        elif rc == 0:
            rc = 1

    save_state(state_path, {"digest": digest_to_save, "last_campus": campus_to_save,
                             "last_reminder_year": last_reminder_year})
    return rc or fam_rc or sd_rc or act_rc


def main() -> int:
    from gideon import config as C
    from gideon.core.executor import Executor
    from gideon.core.store import Store
    from gideon.dev.svchealth import executor_push
    from gideon.core.executor import DISPATCH_SESSION_ENV
    from gideon import school_activity as A
    store = Store()
    ex = Executor(C.load(), store)

    def execute(cap, params, rid):
        return ex.execute(cap, params, principal_kind="cli", principal_id=getpass.getuser(), request_id=rid)

    today = datetime.now(timezone.utc).astimezone().date()
    push = functools.partial(executor_push, category="school")
    real = not os.environ.get(DISPATCH_SESSION_ENV)                       # dev / dispatch sessions don't write the calendar (same as gmail-watch)
    return run(execute, push, state_path=default_state_path(), today=today,
               family=lambda evs, td, campus: family_days(execute, push, evs, td, campus, path=family_state_path(), get=store.get, real=real),
               activity=lambda evs, td, campus: activity_days(execute, evs, td, campus, path=A.state_path(), get=store.get, real=real),
               school_day=lambda td: school_days(execute, push, td, path=school_day_state_path(), real=real, get=store.get))


if __name__ == "__main__":
    sys.exit(main())
