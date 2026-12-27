# -*- coding: utf-8 -*-
"""Single entry graph for family messages (manual docs/design/msg-entry.md; rule code.langgraph-for-flows).

One matter (one e-mail / one chat thread / one Klasso push) goes through this graph only, and only one message is pushed:
  lookup (merge with the handled ledger, skip what was said) → claim (atomic claim in NAS PG: another source pushed it →
  claimed, no push; being pushed → busy, neither push nor close this round, check its outcome next round; ⛔ never treat
  it as pushed) → convo (conversation-calendar branch: calendar changes / questions / still waiting) → prepare (the source
  adds to its summary by the branch result: the auto event of a registered teacher mail yields to the conversation
  calendar) → caldiff (schedule comparison, with "changes Gideon made itself" and the days the conversation calendar
  handled) → compose (one message) → push → record (ledger, claims marked done).
Sources only "read" and summarise: Gmail watch per mail to push (entry node of `gmail_flow.MailFlow`, incl. the Klasso
notification mail fallback), each klasso-watch push unit, and the conversation calendar's scheduled run
(`convo_cal.watch.run`) all call `run()`; only the Gmail fallback carries claim keys for now (until klasso-watch claims
too, the claim table only works between two Gmail mails; cross-source overlap still relies on ledger fragments);
branches are injected functions (tests inject fakes; ⛔ never touch IMAP / calendar / Feishu in the graph).
Side-effect nodes: calendar writes of the convo branch carry request_id + readback inside it; the branch result is
recorded before push (a failed push is resent as is next round, ⛔ no branch rerun); no checkpointer (state is all in the
ledger and each source's own state files).
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any, Callable, TypedDict

from ..adapters import flowgraph as FG
from . import ledger as L

NAME = "msg-entry"


class EntryState(TypedDict, total=False):
    item: dict          # {"source", "keys": [ledger keys…], "msg_keys": [keys new this time…], "rid", "always" (never dup)}
    deps: dict          # injected: ledger (-> context manager), convo, caldiff, base_render, push
    base: dict | None   # the source's own summary (Gmail watch): {"title", "text"}; none for the conversation calendar's scheduled run
    convo: dict | None  # conversation-calendar result: {"done", "asks", "pend", "days", "label", "source"}; already said by another source = {"elsewhere": True, "days"}
    matter: str
    msg: dict | None    # the composed message: {"title", "body"}
    push_ok: bool
    result: str         # dup / claimed / busy / retry / pushed / silent / partial
    days: list          # on dup: days the conversation calendar handled last time (for the source to rerun the schedule comparison)
    claim: str          # claim: none (no claim key / DB unavailable / outcome unknown) / mine / taken (all pushed elsewhere) / busy (being pushed)
    claimed: list       # keys this graph claimed (done if pushed, released if not)
    card: dict | None   # this round's card result of the schedule comparison {"card": sent / unknown / …, "prop"}: the summary notes the confirm card


# ---------------------------------------------------------------- composing (pure functions, shared by both paths)
# Chinese by design: titles, bodies and card notes below are pushed to the family.

def convo_said(c: dict | None) -> bool:
    return bool(c and (c.get("done") or c.get("asks")))


def convo_render(label: str, done: list[str], asks: list[str], pend: list[str], source: str) -> tuple[str, str]:
    """The conversation calendar's own message (conclusion first: changed → unsure → waiting); convo_cal.core.render uses it too."""
    title = f"{label}:日程有变" + ("(已改家庭日历)" if done else "(需要你看一下)")
    return title, "\n\n".join([*convo_sections(done, asks, pend), f"依据:{source}"])


def convo_sections(done, asks, pend) -> list[str]:
    parts = []
    if done:
        parts.append("已改:\n" + "\n".join(f"- {x}" for x in done))
    if asks:
        parts.append("拿不准,没写日历,请看一下:\n" + "\n".join(f"- {x}" for x in asks))
    if pend:
        parts.append("还在等对方确认(没进日历):\n" + "\n".join(f"- {x}" for x in pend))
    return parts


def card_note(card: dict | None) -> str:
    """Confirm card sent by this round's schedule comparison → one sentence at the end of the summary (one matter: one summary
    + one card); no card → "". sent with a proposal = newly sent (count actions / questions); unknown = outcome unknown (say
    check the DM, ⛔ never say no card)."""
    st, prop = str((card or {}).get("card") or ""), (card or {}).get("prop") or {}
    if st == "unknown":
        return "📌 日程确认卡:已尝试由 Elsa 私信 Alex,发送结果不明,请看一下 Elsa 私信(这封信里还有日历没覆盖的变动)。"
    if st != "sent" or not prop:
        return ""
    acts, qs = len(prop.get("actions") or ()), len(prop.get("questions") or ())
    what = "、".join(x for x in (f"{acts} 项家庭日历改动待你确认" if acts else "", f"{qs} 个日程疑问" if qs else "") if x)
    if not what:
        return ""
    tail = "在卡上点「确认写入日历」才会改日历" if acts else "看过点「知道了」"
    return f"📌 日程确认卡:{what},已由 Elsa 单独私信 Alex({tail})。"


def with_card(msg: dict | None, card: dict | None) -> dict | None:
    """Append the card sentence to the composed message; no summary (nothing to say) → None as before (the card is the message)."""
    note = card_note(card)
    if msg is None or not note:
        return msg
    return {**msg, "body": f"{msg.get('body') or ''}\n\n{note}"}


def compose(base: dict | None, convo: dict | None, base_render: Callable | None = None) -> dict | None:
    """-> {"title", "body"} | None (nothing to say).
    With both a summary and conversation-calendar items: summary first (base_render drops to-do entries for days already
    handled: listed once), then the changes / questions / waiting; the summary's title, plus "· 已改日历" if it changed."""
    if convo and convo.get("elsewhere"):                  # the conversation calendar already said it: push the summary, drop those days' to-dos
        if base is None:
            return None
        days = tuple(convo.get("days") or ())
        title, text = base_render(days) if base_render is not None and days else (base["title"], base["text"])
        return {"title": title, "body": f"{text}\n\n(这段往来里的日历改动,对话日历已经单独说过)"}
    said = convo_said(convo)
    if base is None:
        if not said:
            return None
        t, b = convo_render(convo.get("label", ""), convo.get("done") or [], convo.get("asks") or [],
                            convo.get("pend") or [], convo.get("source", ""))
        return {"title": t, "body": b}
    title, text = base["title"], base["text"]
    if said and base_render is not None:
        title, text = base_render(tuple(convo.get("days") or ()))
    if not said:
        return {"title": title, "body": text}
    block = "\n\n".join(convo_sections(convo.get("done") or [], convo.get("asks") or [], convo.get("pend") or []))
    if convo.get("done"):
        title = f"{title} · 已改日历"
    return {"title": title, "body": f"{text}\n\n日历(对话日历跟着这段往来):\n{block}"}


_TODO_DAY = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})|(\d{1,2})\s*月\s*(\d{1,2})\s*日|\b(\d{1,2})/(\d{1,2})\b")
_TODO_YEAR = re.compile(r"(\d{4})\s*年")
_SCHED_WORDS = re.compile(r"课|请假|停课|改期|改时间|几点|时间|日程|日历|安排|lesson|class|makeup|make-up|reschedul|cancel|absent", re.I)
_OTHER_TODO = re.compile(r"交|带|填|签|付|缴|买|准备|报名|表格|表|form|bring|pay|submit|sign", re.I)   # another matter the same day (hand in a form / bring things): keep


def todo_days(t: str) -> set[tuple[int, int, int]]:
    """Dates mentioned in a sentence as (year, month, day); year = 0 if not written (compare month and day only)."""
    out = set()
    yrs = [int(y) for y in _TODO_YEAR.findall(t)]
    for m in _TODO_DAY.finditer(t):
        g = m.groups()
        y, mo, d = (int(g[0]), g[1], g[2]) if g[0] else (yrs[0] if len(yrs) == 1 else 0, g[3], g[4]) if g[3] else (0, g[5], g[6])
        out.add((y, int(mo), int(d)))
    return out


def all_days_handled(text: str, days) -> bool:
    """True if text mentions dates and all of them are in days (handled by the conversation calendar, ISO) (3-5 and 3-12 with only 3-5 handled → False)."""
    want = set()
    for d in days or ():
        try:
            want.add(date.fromisoformat(str(d)))
        except ValueError:
            continue
    ds = todo_days(text)
    return bool(ds) and all(any((y in (0, d.year)) and (mo, dd) == (d.month, d.day) for d in want) for y, mo, dd in ds)


def sched_on_days(text: str, days) -> bool:
    """The sentence is about the schedule (class / leave / makeup / time…) of days already handled: all days handled + schedule words + not another matter that day."""
    t = str(text)
    return all_days_handled(t, days) and bool(_SCHED_WORDS.search(t)) and not _OTHER_TODO.search(t)


def drop_todo_days(s: dict, days) -> dict:
    """Drop to-do entries mentioning handled days and about the schedule (listed once: the conversation-calendar part says changed / waiting).
    Entries without a date and other matters the same day (hand in a form / bring things) stay. Shared by base_render of Gmail watch and klasso-watch."""
    return {**s, "todo": [x for x in (s.get("todo") or []) if not sched_on_days(str(x), days)]}


# ---------------------------------------------------------------- nodes

def part_name(name: str, source: str, rid: str = "") -> str:
    """Stored branch results are kept per source, the composed message also per request_id (one stored after a failed Gmail push must not be overwritten, cleared or pushed by the scheduled run / another mail of the thread)."""
    return f"{name}@{source}" + (f"#{rid}" if rid else "")


def _mid(lg, s: EntryState) -> str:
    """Re-merge by key every time: the branch (conversation-calendar mail_branch) may merge a thread key in and change the item id; ⛔ never write with lookup's old id."""
    return lg.matter(s["item"]["keys"], source=s["item"]["source"])


def lookup(s: EntryState) -> dict:
    """Merge into one item. All keys new this time already said (convo-said / pushed):
      - all by the same source → dup (with the previous title, so the source can finish its own unsent DM / confirm card);
      - another source (scheduled run said the calendar before Gmail) → convo = elsewhere: ⛔ don't rerun it; push the summary, drop those days' to-dos.
    A stored unpushed conversation result / composed message is reused (resent as is after a failed push, ⛔ no recompose). always = scheduled run, never dup."""
    it, deps = s["item"], s["deps"]
    src = it["source"]
    with deps["ledger"]() as lg:
        mid = lg.matter(it["keys"], source=src)
        recs = [lg.item(k) for k in it.get("msg_keys") or []]
        kept, kept_msg = lg.part(mid, part_name("convo", src)), lg.part(mid, part_name("msg", src, it.get("rid", "")))
    out: dict = {"matter": mid, "result": ""}
    said = bool(recs) and all(r.get("status") in ("convo-said", "pushed") for r in recs)
    if said and not it.get("always"):
        if all(r.get("by") == src for r in recs):
            t = next((r["title"] for r in reversed(recs) if r.get("title")), "")
            days = sorted({d for r in recs for d in r.get("days") or ()})
            return {**out, "result": "dup", "days": days, **({"msg": {"title": t, "body": ""}} if t else {})}
        if s.get("convo") is None and kept is None:
            out["convo"] = _elsewhere(recs, src)
    if kept is not None and s.get("convo") is None:
        out["convo"] = kept
    if kept_msg is not None and not it.get("always") and kept_msg.get("rid") == it.get("rid"):
        out["msg"] = {k: kept_msg[k] for k in ("title", "body", "handoffs") if k in kept_msg}   # only this mail's own old draft (the scheduled run judges anew; other mails have another rid)
    return out


def _elsewhere(recs: list[dict], src: str) -> dict | None:
    """All these keys were said, some by another source → an elsewhere result (with the days they handled); else None."""
    if not recs or not all(r.get("status") in ("convo-said", "pushed") for r in recs) or all(r.get("by") == src for r in recs):
        return None
    days = sorted({d for r in recs if r.get("by") != src for d in r.get("days") or ()})
    kws = sorted({k for r in recs if r.get("by") != src for k in r.get("keywords") or ()})
    return {"elsewhere": True, "days": days, "keywords": kws, "done": [], "asks": [], "pend": []}


def after_lookup(s: EntryState) -> str:
    return "dup" if s.get("result") == "dup" else "new"


def claim(s: EntryState) -> dict:
    """Atomic claim before pushing: keys of item["claims"] go into the NAS PG claim table with INSERT … ON CONFLICT DO NOTHING;
    all held by another source / request_id: all pushed (done) → taken, no push; some still pushing (may fail and release) →
    busy, neither push nor close this round (the source comes back, takes over after expiry), ⛔ never treat as pushed: push
    twice rather than miss; table unavailable / unknown → none (old path)."""
    from . import claims as C
    it, store = s["item"], s["deps"].get("claims")
    keys = list(dict.fromkeys(it.get("claims") or ()))
    if not keys or store is None:
        return {"claim": "none", "claimed": []}
    got = store.claim(keys, owner=it["source"], rid=it.get("rid", ""))
    if got is None:                                        # outcome unknown (INSERT may have committed): settle by these keys too on an exception (as _settle_claims)
        s["deps"].setdefault("held", {})["keys"] = keys
        return {"claim": "none", "claimed": []}
    others = C.taken_by_others(got, keys, it["source"], it.get("rid", ""))
    mine = [k for k in keys if C.mine(got.get(k), it["source"], it.get("rid", ""))]
    s["deps"].setdefault("held", {})["keys"] = mine           # if a node raises midway, run() closes by this (see _settle_crash)
    if others and len(others) == len(keys):
        busy = [k for k in others if (got.get(k) or {}).get("state") != "done"]
        holder = got.get((busy or others)[0]) or {}
        if busy:
            print(f"entry graph: {it['source']}: {holder.get('owner')} is pushing this, not pushing now, checking its outcome next round")
            return {"claim": "busy", "claimed": []}
        print(f"entry graph: {it['source']}: already pushed by {holder.get('owner')}, not pushing")
        return {"claim": "taken", "claimed": []}
    return {"claim": "mine", "claimed": mine}


def after_claim(s: EntryState) -> str:
    return s["claim"] if s.get("claim") in ("taken", "busy") else "go"


def _settle_crash(deps: dict, it: dict) -> None:
    """A node raised after claiming (ledger busy / injected branch / push): pushed → done; unknown midway → leave pushing (own next
    round continues); not pushed → release. ⛔ Never leave others busy until expiry, nor let a pushed one expire and be pushed again."""
    held, store = deps.get("held") or {}, deps.get("claims")
    keys, src, rid = list(held.get("keys") or ()), it.get("source", ""), it.get("rid", "")
    if store is None or not keys:
        return
    try:
        if held.get("pushed"):
            store.done(keys, owner=src, rid=rid)
        elif not held.get("pushing"):
            store.release(keys, owner=src, rid=rid)
    except Exception as e:                                 # a failed close doesn't mask the original exception; pushing is taken over after expiry
        print(f"entry graph: closing the claim failed ({type(e).__name__}): {str(e)[:120]}")


def skip_claimed(s: EntryState) -> dict:
    return {"result": "claimed"}


def skip_busy(s: EntryState) -> dict:
    return {"result": "busy"}


def _settle_claims(s: EntryState, how: str) -> None:
    """Pushed → done; not pushed → release; half pushed → stays pushing (own next round finishes; others take over only after expiry).
    Claim outcome unknown (claim = none but there is a table: psql timeout, INSERT may have committed) and pushed → record done under our id: no orphan pushing."""
    store, keys, it = s["deps"].get("claims"), list(s.get("claimed") or ()), s["item"]
    if how == "done" and not keys and s.get("claim") == "none":
        keys = list(dict.fromkeys(it.get("claims") or ()))
    if store is None or not keys:
        return
    if how == "done":
        store.done(keys, owner=it["source"], rid=it.get("rid", ""))
    elif how == "release":
        store.release(keys, owner=it["source"], rid=it.get("rid", ""))


def convo(s: EntryState) -> dict:
    """Conversation-calendar branch: the source brought a result (scheduled run) or one is stored → don't rerun; else run the injected convo(item) → part | None (undecided, next round)."""
    fn = s["deps"].get("convo")
    if s.get("convo") is not None or fn is None:
        return {}
    part = fn(s["item"])
    if part is None:
        return {"result": "retry"}
    it = s["item"]
    with s["deps"]["ledger"]() as lg:
        if convo_said(part):
            lg.put_part(_mid(lg, s), part_name("convo", it["source"]), part)
            return {"convo": part, "msg": None}           # the branch has something new (not in the draft stored after a failed push): recompose
        other = None if it.get("always") else _elsewhere([lg.item(k) for k in it.get("msg_keys") or []], it["source"])
    return {"convo": other or part}                       # the scheduled run said it while we waited for the lock (note cleared): take as elsewhere, ⛔ not silence


def after_convo(s: EntryState) -> str:
    return "retry" if s.get("result") == "retry" else "ok"


def prepare(s: EntryState) -> dict:
    """The source adds to its summary by the branch result (runs only if given; not while an unpushed composed draft exists,
    ⛔ no repeated side effects): registering a Gmail teacher mail moved "summary says auto-create the event" here, so days the
    branch handled aren't created (else one at the new time plus the original class moved there = two on the family calendar).
    prepare(convo) → {"title", "text"} (new summary) | None (unchanged)."""
    fn = s["deps"].get("prepare")
    if fn is None or s.get("msg"):
        return {}
    base = fn(s.get("convo"))
    return {"base": base} if base else {}


def caldiff(s: EntryState) -> dict:
    """Schedule-comparison branch (runs if given): hand it the changes Gideon made itself (⛔ not external changes) + days the
    conversation calendar handled (not asked again). Sending the card and retries are its own (gmail-watch's caldiff
    bookkeeping); here we only take this round's card result, which compose notes in the summary."""
    fn = s["deps"].get("caldiff")
    if fn is None:
        return {}
    with s["deps"]["ledger"]() as lg:
        own = lg.own()
    c = s.get("convo") or {}
    out = fn({"own": own, "days": list(c.get("days") or ()), "keywords": list(c.get("keywords") or ())})
    return {"card": out} if isinstance(out, dict) and out.get("card") else {}


def compose_node(s: EntryState) -> dict:
    if s.get("msg"):                                      # composed last round but not pushed: push as is
        return {}
    msg = with_card(compose(s.get("base"), s.get("convo"), s["deps"].get("base_render")), s.get("card"))
    hand = (s.get("convo") or {}).get("handoffs")
    return {"msg": {**msg, "handoffs": list(hand)} if msg and hand else msg}   # handoff ids travel with the body: a resent draft records only its own


def after_compose(s: EntryState) -> str:
    return "say" if s.get("msg") else "silent"


def push(s: EntryState) -> dict:
    """One message per matter: injected push(title, body) → True (delivered / unknown both count, ⛔ no resend) / False (resend as is next round)."""
    with s["deps"]["ledger"]() as lg:                     # record first: push failure / crash mid-push → next round pushes the same message (⛔ no recompose)
        lg.put_part(_mid(lg, s), part_name("msg", s["item"]["source"], s["item"].get("rid", "")),
                    {**s["msg"], "rid": s["item"].get("rid", "")})
    held = s["deps"].setdefault("held", {})
    held["pushing"] = True
    ok = bool(s["deps"]["push"](s["msg"]["title"], s["msg"]["body"]))
    held["pushed"] = ok
    return {"push_ok": ok, **({} if ok else {"result": "partial"})}


def after_push(s: EntryState) -> str:
    return "ok" if s.get("push_ok") else "fail"


def record(s: EntryState) -> dict:
    """Ledger: these keys → convo-said (its words went out with this message, with the days handled) / convo-quiet (judged, nothing
    to say) / pushed / seen; the scheduled run (always) records only unrecorded keys (⛔ never overwrite Gmail's records); stored
    branch result / composed message cleared."""
    it, c, msg = s["item"], s.get("convo"), s.get("msg")
    if convo_said(c):
        st = "convo-said"
    elif msg:
        st = "pushed"                                      # summary pushed (nothing from the conversation calendar): same source next = dup, ⛔ a regenerated summary would collide on request_id
    elif c is not None and not c.get("elsewhere"):
        st = "convo-quiet"
    else:
        st = "seen"
    info: dict = {}
    if c and c.get("days"):                               # also carried when pushing a summary with elsewhere: a later dup rerun of caldiff still knows the handled days
        info["days"] = list(c.get("days") or [])
    if c and c.get("keywords"):
        info["keywords"] = list(c.get("keywords") or [])
    if msg and msg.get("title"):
        info["title"] = str(msg["title"])[:200]
    with s["deps"]["ledger"]() as lg:
        for k in it.get("msg_keys") or []:
            old = lg.item(k)
            if it.get("always") and old.get("status") in ("convo-said", "pushed") and old.get("by") != it["source"]:
                continue                                  # the scheduled run doesn't overwrite Gmail's; its own earlier convo-quiet / seen may upgrade to convo-said
            lg.mark(k, st, by=it["source"], **info)
        for h in (msg or {}).get("handoffs") or []:       # the conversation results carried in this body have been pushed
            lg.mark(L.HANDOFF_PREFIX + h, "convo-said", by=it["source"])
        mid = _mid(lg, s)
        lg.drop_part(mid, part_name("convo", it["source"]))  # clear only what this source / mail stored (⛔ not another mail's unpushed draft)
        lg.drop_part(mid, part_name("msg", it["source"], it.get("rid", "")))
        if s.get("msg"):
            lg.record_push(mid, it.get("rid", ""), by=it["source"], status="pushed")
    _settle_claims(s, "done" if s.get("msg") else "release")
    return {"result": "pushed" if s.get("msg") else "silent"}


def stop(s: EntryState) -> dict:
    """Not finished (conversation calendar undecided = retry; push not delivered = partial): records untouched, redo the whole item next round.
    Claim: release if not pushed (retry), keep pushing if half pushed (partial) for our next round with the same id."""
    r = s.get("result") or "retry"
    _settle_claims(s, "release" if r == "retry" else "keep")
    return {"result": r}


def skip_dup(s: EntryState) -> dict:
    """The same source pushed it last round. Mark claim keys done under the same id (last round crashed after the ledger / done
    not written): only rows with our id, idempotent; ⛔ don't let a lingering pushing expire and be taken by another
    notification mail of the same matter."""
    store, it = s["deps"].get("claims"), s["item"]
    keys = list(dict.fromkeys(it.get("claims") or ()))
    if store is not None and keys:
        store.done(keys, owner=it["source"], rid=it.get("rid", ""))
    return {"result": "dup"}


APP = FG.build(
    EntryState,
    {"lookup": lookup, "skip_dup": skip_dup, "claim": claim, "skip_claimed": skip_claimed, "skip_busy": skip_busy, "convo": convo,
     "prepare": prepare, "caldiff": caldiff, "compose": compose_node, "push": push, "record": record, "stop": stop},
    entry="lookup",
    edges=[("skip_dup", FG.END), ("skip_claimed", FG.END), ("skip_busy", FG.END), ("prepare", "caldiff"), ("caldiff", "compose"),
           ("record", FG.END), ("stop", FG.END)],
    branches={
        "lookup": (after_lookup, {"dup": "skip_dup", "new": "claim"}),
        "claim": (after_claim, {"taken": "skip_claimed", "busy": "skip_busy", "go": "convo"}),
        "convo": (after_convo, {"retry": "stop", "ok": "prepare"}),
        "compose": (after_compose, {"say": "push", "silent": "record"}),
        "push": (after_push, {"ok": "record", "fail": "stop"}),
    },
    name=NAME,
)


def run(item: dict, *, push: Callable[[str, str], bool], base: dict | None = None, convo: dict | None = None,
        convo_fn: Callable | None = None, caldiff_fn: Callable | None = None, base_render: Callable | None = None,
        ledger: Callable[[], Any] | None = None, claims=None, prepare: Callable | None = None) -> dict:
    """Run one matter. → final state (result ∈ dup / claimed / busy / retry / pushed / silent / partial; msg = what was pushed).
    ledger: no-arg → context manager (default `ledger.open_ledger`); dry-run passes `ledger.snapshot_ledger()` (read-only, never writes).
    claims: claim table (`claims.PgClaims` / `MemoryClaims`; None = no claiming), keys in item["claims"];
    prepare(convo) → new summary | None: the source adds to its summary after the conversation branch and before the comparison (see the prepare node)."""
    deps = {"ledger": ledger or L.open_ledger, "convo": convo_fn, "caldiff": caldiff_fn, "base_render": base_render, "push": push,
            "claims": claims, "prepare": prepare, "held": {}}
    state: EntryState = {"item": item, "deps": deps, "base": base, "convo": convo, "msg": None, "result": ""}
    try:
        return APP.invoke(state)
    except BaseException:
        _settle_crash(deps, item)
        raise
