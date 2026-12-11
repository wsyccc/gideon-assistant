# -*- coding: utf-8 -*-
"""Deals buy planning · scheduled tracking subscriptions (design docs/design/deals-buy-track.md).

Subscriptions live in `<state dir>/deals/buy-track.json` (registered as deals-buy-track in config/records.toml); every change is
read -> modify -> atomic replace under the `buy-track.lock` file lock; a present but corrupt file -> `TrackError` (never rebuild
as empty, which would lose subscriptions).
- `add` / `cancel`: called by the three capabilities (connectors/deals_buy.py); an active one for the same item + country + spec
  only gets frequency / end date updated (never a second copy);
  an item word matching several -> report them for the owner to pick (never cancel all).
- `due` / `should_push` / `begin_push` / `finish_run`: used by the scheduler (services/deals_kb/buy.py track-due): the first run
  always pushes, afterwards only on a drop >= threshold or a new tactic; "pushing + request_id" is persisted before pushing, so
  a push that exits before being recorded is booked as unknown next run and never re-pushed.
TrackError texts and reply templates are relayed to the owner, so they are Chinese by design.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ..timeutil import home_tz
from . import buy as B

EVERY = {"daily": 1, "weekly": 7}
EVERY_WORD = {"daily": "每天", "weekly": "每周"}
ID_RE = re.compile(r"[Tt](\d{1,6})")
FAIL_RETRY = timedelta(hours=1)
KEEP_GONE_DAYS = 7  # how many days cancelled / expired ones stay in the listing


class TrackError(ValueError):
    """Corrupt subscription file / bad params / nothing to cancel (nothing was changed)."""


def state_file() -> Path:
    from ..agents.base import state_dir
    return state_dir() / "deals" / "buy-track.json"


class Store:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else state_file()

    @contextmanager
    def lock(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_name("buy-track.lock"), "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)

    def load(self) -> dict:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"next": 1, "subs": []}
        except OSError as e:
            raise TrackError(f"追踪记录读不了:{type(e).__name__}") from None
        try:
            d = json.loads(raw)
        except ValueError:
            raise TrackError("追踪记录不是 JSON(坏了,没动它)") from None
        if not isinstance(d, dict) or not isinstance(d.get("subs"), list) or not isinstance(d.get("next"), int) \
                or not all(isinstance(s, dict) and isinstance(s.get("id"), str) and isinstance(s.get("ask"), dict) for s in d["subs"]):
            raise TrackError("追踪记录格式不对(坏了,没动它)")  # a corrupt entry counts too (otherwise the scheduler would hit a different error and bypass the alert)
        return d

    def save(self, d: dict) -> None:
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def _ts(v) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(v)) if v else None
    except ValueError:
        return None
    return t.replace(tzinfo=timezone.utc) if t is not None and t.tzinfo is None else t


def _until(v: str) -> str:
    v = (v or "").strip()
    if not v:
        return ""
    try:
        return date.fromisoformat(v).isoformat()
    except ValueError:
        raise TrackError(f"到期日要写成 YYYY-MM-DD:{v!r}") from None


def find(d: dict, sid: str) -> dict | None:
    return next((s for s in d["subs"] if s.get("id") == sid), None)


def add(store: Store, ask: B.Ask, *, every: str, until: str, now: datetime, rid: str, actor: str, cfg: B.Config) -> tuple[dict, bool]:
    """-> (subscription, newly created?). An active one with the same key: update frequency / end date, return its id."""
    if every not in EVERY:
        raise TrackError(f"频率只能是 daily / weekly:{every!r}")
    if ask.country not in B.COUNTRIES:
        raise TrackError("要先说在哪国买(加拿大 / 美国 / 中国)")
    p = cfg.product(ask.product)
    if p.spec_re is not None and not ask.spec:
        raise TrackError(f"要先说{p.spec_label}({p.spec_examples})")
    until = _until(until)
    key = B.key_of(ask)
    with store.lock():
        d = store.load()
        old = next((s for s in d["subs"] if s.get("status") == "active" and s.get("key") == key), None)
        if old is not None:
            if old.get("every") != every:  # frequency changed: reschedule from now with the new period (weekly -> daily must not wait a week)
                old["next_due"] = _iso(now)
            old.update(every=every, until=until, updated_at=_iso(now), updated_rid=rid)
            store.save(d)
            return dict(old), False
        sid = f"T{d['next']}"
        sub = {"id": sid, "key": key, "ask": ask.as_dict(), "label": B.label(ask, cfg), "every": every, "until": until,
               "status": "active", "actor": actor, "created_at": _iso(now), "created_rid": rid, "next_due": _iso(now),
               "runs": 0, "fails": 0, "pushes": 0, "last": None, "seen_sig": [], "last_run_at": "", "last_note": "", "pending": None}
        d["next"] += 1
        d["subs"].append(sub)
        store.save(d)
        return dict(sub), True


def match(d: dict, *, sid: str = "", item: str = "") -> list[dict]:
    """Subscriptions to cancel: the active one matching the id; without an id, match by item word (whitespace-stripped,
    lowercased, either containing the other)."""
    act = [s for s in d["subs"] if s.get("status") == "active"]
    if sid:
        m = ID_RE.fullmatch(sid.strip())
        if not m:
            raise TrackError(f"追踪编号不对:{sid!r}(要像 T3)")
        return [s for s in act if s["id"] == f"T{int(m.group(1))}"]
    w = re.sub(r"[\W_]+", "", (item or "").lower())
    w = re.sub(r"那个|这个|追踪|的", "", w)
    if not w:
        raise TrackError("要说取消哪个(编号如 T3,或商品名)")
    return [s for s in act if w in re.sub(r"[\W_]+", "", s["label"].lower()) or re.sub(r"[\W_]+", "", s["ask"]["item"].lower()) in w]


def cancel(store: Store, *, sid: str = "", item: str = "", now: datetime, rid: str) -> list[dict]:
    """-> the cancelled subscription (one). No match / several -> TrackError (nothing changed). A retry with the same
    request_id (already cancelled) returns it again."""
    with store.lock():
        d = store.load()
        done = [s for s in d["subs"] if s.get("cancel_rid") == rid and s.get("status") == "cancelled"]
        if done:
            return [dict(s) for s in done]
        hits = match(d, sid=sid, item=item)
        if not hits:
            act = [f"{s['id']} {s['label']}" for s in d["subs"] if s.get("status") == "active"]
            raise TrackError("没找到要取消的追踪" + (f";现在在盯:{';'.join(act)}" if act else ";现在没有在盯的"))
        if len(hits) > 1:
            raise TrackError("对上了好几个:" + ";".join(f"{s['id']} {s['label']}" for s in hits) + ",说编号")
        s = hits[0]
        s.update(status="cancelled", cancelled_at=_iso(now), cancel_rid=rid)
        store.save(d)
        return [dict(s)]


def listing(d: dict, now: datetime) -> list[dict]:
    """Active ones + those cancelled / expired within KEEP_GONE_DAYS days."""
    out = []
    for s in d["subs"]:
        if s.get("status") == "active":
            out.append(s)
            continue
        t = _ts(s.get("cancelled_at") or s.get("expired_at"))
        if t is not None and now - t < timedelta(days=KEEP_GONE_DAYS):
            out.append(s)
    return out


# ---------------------------------------------------------------- scheduling

def expired(s: dict, now: datetime) -> bool:
    u = s.get("until") or ""
    return bool(u) and now.astimezone(home_tz()).date() > date.fromisoformat(u)


def due(d: dict, now: datetime) -> list[dict]:
    """Due active subscriptions (sorted by next due time)."""
    out = [s for s in d["subs"] if s.get("status") == "active" and (_ts(s.get("next_due")) or now) <= now]
    return sorted(out, key=lambda s: s.get("next_due") or "")


def next_due(s: dict, now: datetime) -> str:
    """Last due + period (wall-clock add in the household time zone, DST handled by tzdata); if far behind (host was down),
    start from now."""
    days = EVERY.get(s.get("every") or "daily", 1)
    base = (_ts(s.get("next_due")) or now).astimezone(home_tz())
    nxt = base + timedelta(days=days)
    while nxt <= now:
        nxt += timedelta(days=days)
    return _iso(nxt)


def should_push(s: dict, summ: dict, track_cfg: dict) -> tuple[bool, str]:
    """First run always pushes; afterwards only if cheaper by >= max(drop_abs, last x drop_pct) or a new tactic appears; a
    downgraded baseline path counts as unchanged. Reasons are owner-facing (Chinese)."""
    best = summ.get("best")
    if not best:
        return False, "没算出路径"
    last = s.get("last")
    if not last:
        return True, "第一次"
    if summ.get("degraded"):
        return False, "这次是保底路径,当没变"
    drop = round(float(last["final"]) - float(best["final"]), 2)  # compare in cents (a float difference could miss a drop exactly at the threshold)
    need = round(max(float(track_cfg.get("drop_abs") or 0), float(last["final"]) * float(track_cfg.get("drop_pct") or 0)), 2)
    if drop >= need and drop > 0:
        return True, f"便宜了 {drop:,.2f}"
    new = sorted(set(summ.get("sig") or ()) - set(s.get("seen_sig") or ()))
    if new:
        return True, "有新手段"
    return False, "没变"


def begin_push(store: Store, sid: str, rid: str, now: datetime, summ: dict | None = None) -> dict | None:
    """Persist "pushing" before the push (including this plan's summary: if the process exits before recording, the next run
    books it as pushed-unknown); cancelled / missing subscription -> None (don't push)."""
    with store.lock():
        d = store.load()
        s = find(d, sid)
        if s is None or s.get("status") != "active":
            return None
        s["pending"] = {"rid": rid, "at": _iso(now), "summ": summ}
        store.save(d)
        return dict(s)


def finish_run(store: Store, sid: str, *, now: datetime, summ: dict | None, pushed: str, note: str, track_cfg: dict) -> dict | None:
    """Record this run: pushed = succeeded / unknown / failed / none. Computed and pushed (or unknown) -> becomes the last push,
    next period; failed -> retry in an hour; nothing computed -> retry in an hour, after max_fail in a row move to next period."""
    with store.lock():
        d = store.load()
        s = find(d, sid)
        if s is None:
            return None
        s.update(last_run_at=_iso(now), last_note=note[:200], pending=None, runs=int(s.get("runs") or 0) + 1)
        if pushed in ("succeeded", "unknown") and summ and summ.get("best"):
            s.update(last={**summ["best"], "at": _iso(now)}, fails=0, push_fails=0, pushes=int(s.get("pushes") or 0) + 1,
                     seen_sig=sorted(set(s.get("seen_sig") or ()) | set(summ.get("sig") or ())), next_due=next_due(s, now),
                     last_push=pushed)
        elif pushed != "none":  # failed / rejected / other: not delivered, retry in an hour
            s.update(next_due=_iso(now + FAIL_RETRY), push_fails=int(s.get("push_fails") or 0) + 1)
            if s["push_fails"] >= 3:
                s.update(next_due=next_due(s, now), push_fails=0)
        elif summ and summ.get("best"):
            s.update(fails=0, next_due=next_due(s, now))  # computed but unchanged: next period
        else:
            s["fails"] = int(s.get("fails") or 0) + 1
            s["next_due"] = next_due(s, now) if s["fails"] >= int(track_cfg.get("max_fail") or 3) else _iso(now + FAIL_RETRY)
            if s["fails"] >= int(track_cfg.get("max_fail") or 3):
                s["fails"] = 0
        store.save(d)
        return dict(s)


def stale_pending(store: Store, now: datetime) -> list[str]:
    """Runs that pushed but exited before recording (pending still set) -> finish as unknown (never re-push), move to the next
    period; returns those ids."""
    out = []
    with store.lock():
        d = store.load()
        for s in d["subs"]:
            if s.get("pending"):
                # book as pushed-unknown: record that plan, advance the attempt counter (next request_id is new; never re-push the same change or reuse the old request_id)
                summ = (s["pending"] or {}).get("summ") or {}
                if summ.get("best"):
                    s.update(last={**summ["best"], "at": _iso(now)}, seen_sig=sorted(set(s.get("seen_sig") or ()) | set(summ.get("sig") or ())),
                             pushes=int(s.get("pushes") or 0) + 1)
                s.update(pending=None, last_note="上一轮推送结果不明(推了没记上),没重推", next_due=next_due(s, now), last_push="unknown",
                         runs=int(s.get("runs") or 0) + 1)
                out.append(s["id"])
        if out:
            store.save(d)
    return out


def expire(store: Store, now: datetime) -> list[dict]:
    """Active ones past their end date -> expired (returned; the scheduler pushes one "no longer tracking" note each)."""
    out = []
    with store.lock():
        d = store.load()
        for s in d["subs"]:
            if s.get("status") == "active" and expired(s, now):
                s.update(status="expired", expired_at=_iso(now))
                out.append(dict(s))
        if out:
            store.save(d)
    return out


# ---------------------------------------------------------------- replies (the capabilities' `answer`, code-built; Chinese by design)

def answer_added(s: dict, created: bool) -> str:
    w = EVERY_WORD.get(s["every"], s["every"])
    till = f",到 {s['until']} 为止" if s.get("until") else ",盯到你买到或取消为止"
    if created:
        return (f"结论:已开始{w}帮你盯「{s['label']}」的最便宜路径,追踪〔{s['id']}〕。\n"
                f"发生了什么:{w}到点按各来源重新查一遍{till};第一次结果一定推给你,之后只在变便宜或出现新手段时才推。\n"
                f"要你做什么:不用做什么;不想要了说「取消 {s['id']}」或在推送下面回「取消」,再回「做」确认。")
    return (f"结论:「{s['label']}」本来就在盯,追踪〔{s['id']}〕,改成{w}{till}。\n"
            "发生了什么:没有新建第二份,只改了频率和到期日。\n"
            f"要你做什么:不用做什么;不想要了说「取消 {s['id']}」。")


def answer_cancelled(s: dict) -> str:
    return (f"结论:已取消追踪〔{s['id']}〕「{s['label']}」,以后不再推。\n"
            "发生了什么:读回确认这条追踪已作废。\n"
            "要你做什么:不用做什么;想再盯随时跟我说。")


def answer_list(subs: list[dict], now: datetime) -> str:
    act = [s for s in subs if s.get("status") == "active"]
    gone = [s for s in subs if s.get("status") != "active"]
    if not act:
        head = "结论:现在没有在盯的最便宜路径追踪。"
    else:
        head = f"结论:现在在盯 {len(act)} 个:" + "、".join(f"〔{s['id']}〕" for s in act) + "。"
    rows = []
    for s in act:
        last = s.get("last") or {}
        rows.append(f"〔{s['id']}〕{s['label']}({EVERY_WORD.get(s['every'], s['every'])}"
                    + (f",上次推的到手约 {B.SYMBOL.get(s['ask'].get('country'), '$')}{float(last['final']):,.2f}"
                       if last.get("final") is not None else ",还没推过")
                    + (f",到 {s['until']} 为止" if s.get("until") else "") + ")")
    rows += [f"〔{s['id']}〕{s['label']}(已{'取消' if s['status'] == 'cancelled' else '到期'})" for s in gone]
    return (head + "\n发生了什么:读的是本机的追踪记录。\n要你做什么:" + ("取消哪个就说「取消 T编号」。" if act else "想盯什么就说「每天帮我盯 X 的最便宜路径」。")
            + ("\n细节:" + ";".join(rows) if rows else ""))
