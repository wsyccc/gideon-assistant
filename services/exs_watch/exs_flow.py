# -*- coding: utf-8 -*-
"""The LangGraph graph of one exs-watch round (manual: the flowgraph:exs-watch block of docs/design/exs-watch-flow.md).

The former `watch.run` monolith split into a source subgraph of the entry graph: fetch[retry / alert] → baseline → (per new announcement) same-text dedupe → attachments → summary → family day → drop existing suggestions
→ links → entry-graph push (`gideon.msgentry.flow`, one message per thing) → record seen.
- Same-text dedupe: this announcement's body is **wholly identical** to a Klasso message klasso-watch pushed / a Klasso notification mail Gmail pushed as fallback
  (`ledger.same_hit`; school notices get pasted verbatim into Klasso conversations) → not pushed, recorded seen; conversely, after EXS pushes, the body goes into the processing record (by=exs),
  so klasso-watch recognises it before pushing (`klasso_watch.watch.exs_covered`). Announcements with attachments / images are not compared (Klasso's copy has no PDF / images; rather push more).
- Not delivered (failed): re-push next round with a new request_id (`exs-<id>~<n>`; the executor only replays the last result per request_id); unknown is not re-pushed.
- One cron run is one graph run, ⛔ no checkpoints: cross-round state lives only in seen.json (saved after each item); push idempotency comes from the entry graph's processing record + executor request_id.
- Helpers are always taken through the watch module object W (tests load watch.py by file path); ⛔ no direct langgraph import (only via adapters/flowgraph)."""
from __future__ import annotations

import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TypedDict

from gideon.adapters import flowgraph as GR

FLOW = "exs-watch"
RECURSION = 200                 # about 9 steps per announcement, at most MAX_UNITS per round
SAME_BY = ("klasso", "gmail-fallback")      # whose wholly identical pushes count


class ExsState(TypedDict, total=False):
    rc: int                     # exit code (fetch failed / push failed / not summarised = 1)
    fetch: str                  # ok / failed
    scan: str                   # baseline / idle / work
    more: bool                  # another new announcement left
    same: str                   # who else pushed the identical text (for logs); "" = nobody
    summary: str                # ok / retry
    st: str                     # entry-graph push result succeeded / unknown / failed


class ExsFlow:
    def __init__(self, W, *, fetch, summarize, push, alert_push, state_path: Path, today, sleep=time.sleep, gather=None,
                 family_cal=None, cal_lookup=None, ledger=None, now=None):
        self.W = W
        self.fetch, self.summarize, self.push, self.alert_push = fetch, summarize, push, alert_push
        self.state_path, self.today, self.sleep = state_path, today, sleep
        self.gather = gather or W.gather_attachments
        self.family_cal, self.cal_lookup, self.ledger = family_cal, cal_lookup, ledger
        self.now = now or time.time
        self.r = SimpleNamespace()
        self.u: SimpleNamespace | None = None

    # ---------------------------------------------------------------- helpers

    def cleanup(self) -> None:
        u, self.u = self.u, None
        if u is not None and getattr(u, "tmp", None) is not None:
            u.tmp.cleanup()

    def commit(self) -> None:
        r = self.r
        self.W.save_state(self.state_path, {"seen": r.seen[-self.W.SEEN_CAP:], "sent": r.sent, "tries": r.tries, "replay": r.replay, "fails": 0,
                                            "alerted": r.alerted})

    def alert(self, kind: str, title: str, body: str) -> None:
        """Ops alerts go to Alex only, one per kind per day (not delivered: retried next round with the same id)."""
        r = self.r
        if r.alerted.get(kind) == r.day:
            return
        st = self.alert_push(title, body, f"exs-alert-{kind}-{r.day}")
        print(f"alert push: {st} -- {title}")
        if st in ("succeeded", "unknown"):
            r.alerted[kind] = r.day

    # ---------------------------------------------------------------- read state / fetch / baseline

    def load(self, s: ExsState) -> ExsState:
        from gideon.msgentry import ledger as L
        W, r = self.W, self.r
        r.lg_open = self.ledger or L.memory_ledger()
        r.state = W.load_state(self.state_path)
        r.seen = list(r.state.get("seen", []))
        r.sent = dict(r.state.get("sent", {}))             # {announcement id: [delivered actors]} — only those not reached are retried
        r.tries = {str(k): int(v) for k, v in dict(r.state.get("tries", {})).items() if str(v).isdigit()}
        r.replay = {str(k): str(v) for k, v in dict(r.state.get("replay", {})).items()}     # id segment for --forget manual replay (a new request_id really resends)
        r.first = "seen" not in r.state
        r.fails = int(r.state.get("fails", 0))
        r.alerted = dict(r.state.get("alerted", {}))
        r.day = self.today.isoformat()
        return {"rc": 0}

    def fetch_node(self, s: ExsState) -> ExsState:
        W, r = self.W, self.r
        try:
            r.items = W.SW.fetch_with_retry(set(), fetch=lambda _k: self.fetch(), sleep=self.sleep)
        except W.FetchError as e:
            r.err = e
            return {"fetch": "failed"}
        return {"fetch": "ok"}

    def after_fetch(self, s: ExsState) -> str:
        return s["fetch"]

    def fetch_failed(self, s: ExsState) -> ExsState:
        """Alert only after FAIL_ALERT_AFTER rounds in a row (login lost / fetch failed tracked separately), once a day; the failure count is persisted."""
        W, r = self.W, self.r
        e = r.err
        r.fails += 1
        print(f"EXS fetch failed ({r.fails} consecutive runs): {e}")
        if r.fails >= W.FAIL_ALERT_AFTER:
            if e.kind == "login":
                self.alert("login", "EXS 门户登录失效",
                           "friday 上 Gideon 专用窗口需要重新登录 EXS 家长门户(自动重登没成功或已到当日上限,需人工)。" + str(e)[:80])
            else:
                self.alert("fetch", "EXS 监看连续抓不到", f"已连续 {r.fails} 轮抓取失败:{str(e)[:120]}")
        W.save_state(self.state_path, {**r.state, "fails": r.fails, "alerted": r.alerted})
        return {"rc": 1}

    def scan(self, s: ExsState) -> ExsState:
        """New announcements (by id, oldest first, at most MAX_UNITS per round); those seen each round go into the school content cache (new ones after attachments are read)."""
        W, r = self.W, self.r
        seen = set(r.seen)
        r.fresh = [] if r.first else sorted((i for i in r.items if i["id"] not in seen), key=lambda i: i["published"])[:W.MAX_UNITS]
        new_ids = {it["id"] for it in r.fresh}
        W._cache([it for it in r.items if it["id"] not in new_ids], {})
        if r.first:
            return {"scan": "baseline"}
        return {"scan": "work" if r.fresh else "idle"}

    def after_scan(self, s: ExsState) -> str:
        return s["scan"]

    def baseline(self, s: ExsState) -> ExsState:
        r = self.r
        print(f"first run: baseline of {len(r.items)} items, nothing pushed")
        self.W.save_state(self.state_path, {"seen": [it["id"] for it in r.items][-self.W.SEEN_CAP:], "sent": {}, "tries": {}, "replay": {}, "fails": 0,
                                            "alerted": r.alerted})
        return {}

    def idle(self, s: ExsState) -> ExsState:
        print("EXS: no new announcements")
        self.commit()
        return {}

    # ---------------------------------------------------------------- per announcement

    def next_item(self, s: ExsState) -> ExsState:
        self.cleanup()
        r = self.r
        if not r.fresh:
            return {"more": False}
        self.u = SimpleNamespace(it=r.fresh.pop(0), tmp=None)
        return {"more": True, "same": "", "summary": "", "st": ""}

    def after_next(self, s: ExsState) -> str:
        return "more" if s.get("more") else "done"

    def same_node(self, s: ExsState) -> ExsState:
        """Another source (klasso-watch / Gmail fallback) pushed the identical text → do not push. Text-only announcements only; busy ledger = treat as not pushed (rather push more)."""
        from gideon.msgentry import ledger as L
        W, it = self.W, self.u.it
        if it.get("attachments") or W.html_to_text(it.get("body") or "")[1]:
            return {"same": ""}
        try:
            with self.r.lg_open() as lg:
                rec = lg.same_hit(W.plain_body(it.get("body") or ""), by=SAME_BY, at=float(self.now()))
        except L.LedgerBusy as e:
            print(f"processing record busy, announcement {it['id'][:8]} not checked against Klasso, pushing anyway: {e}")
            return {"same": ""}
        return {"same": str(rec.get("by") or "?") if rec else ""}

    def after_same(self, s: ExsState) -> str:
        return "same" if s.get("same") else "new"

    def skip_same(self, s: ExsState) -> ExsState:
        """The Klasso path already pushed this notice: record seen + mark seen in the processing record (with who pushed), cache it; ⛔ push again."""
        from gideon.msgentry import ledger as L
        W, r, it = self.W, self.r, self.u.it
        print(f"announcement {it['id'][:8]} '{it['subject'][:30]}' is wholly identical to one pushed by {s['same']}; not pushing again")
        W._cache([it], {})
        try:
            with r.lg_open() as lg:
                lg.mark(f"exs.item:{it['id']}", "seen", by="exs-watch", same_as=s["same"])
        except L.LedgerBusy as e:
            print(f"processing record busy, announcement {it['id'][:8]} not marked seen: {e}")
        r.seen.append(it["id"])
        for d in (r.sent, r.tries, r.replay):
            d.pop(it["id"], None)
        self.commit()
        return {}

    def gather_node(self, s: ExsState) -> ExsState:
        """Download attachments to a temp dir (deleted at the next item / at the end); PDF text is cached; an unread attachment = partial."""
        W, u = self.W, self.u
        u.tmp = tempfile.TemporaryDirectory(prefix="exs-att-")
        u.att = self.gather(u.it, Path(u.tmp.name))
        W._cache([u.it], {str(u.it["id"]): "\n".join(f"[{n}] {t}" for n, t in u.att.get("pdfs", []))}, partial=bool(u.att.get("skipped")))
        return {}

    def summarize_node(self, s: ExsState) -> ExsState:
        u = self.u
        u.summary = self.summarize(u.it, u.att, self.today)
        if u.summary is None:                              # whole model chain down: no raw-text push, not marked read; retry next round
            print(f"announcement {u.it['id'][:8]} '{u.it['subject'][:20]}' not summarized (Qwen unavailable?); retrying next run")
            return {"summary": "retry"}
        return {"summary": "ok"}

    def after_summary(self, s: ExsState) -> str:
        return s["summary"]

    def item_failed(self, s: ExsState) -> ExsState:
        return {"rc": 1}

    def family(self, s: ExsState) -> ExsState:
        """School family day → write the calendar first (same request_id across sources writes once), the push says "added to calendar"; errors do not block the push."""
        W, u = self.W, self.u
        u.fam = ("", "")
        if self.family_cal is not None:
            try:
                u.fam = self.family_cal(W.raw_text(u.it, u.att), W.SW.model_text(u.summary), self.today)
            except W.SW.FD.ERRORS as e:
                print(f"family-day calendar write failed: {type(e).__name__}: {e}")
        return {}

    def known(self, s: ExsState) -> ExsState:
        """Do not suggest what is already on the calendar; an EXS deadline is a due date, and the date in the summary is not used as fallback either."""
        u = self.u
        u.summary = self.W.SW.drop_known_cal(u.summary, self.today, self.cal_lookup, deadline_is_day=False)
        return {}

    def links(self, s: ExsState) -> ExsState:
        """Links of key points are extracted by code from the announcement HTML (tracking redirects resolved, unsubscribe / logos not sent), attached to todos / a "links" section; personal credential links ⛔ into groups."""
        W, u = self.W, self.u
        u.summary, held = W.AL.attach(u.summary, W.AL.collect(html=u.it.get("body") or ""), allow_private=False)
        if held:
            u.summary["_held"] = len(held)
        return {}

    def compose(self, s: ExsState) -> ExsState:
        W, u = self.W, self.u
        u.title, u.body = W.render(u.it, u.summary, u.att, family=u.fam)
        verdicts = W.SW.image_verdicts(u.summary, len(u.att["images"])) if u.att["images"] else []
        u.attach = [(p, c) for p, (c, ok) in zip(u.att["images"], verdicts) if ok]
        return {}

    def entry(self, s: ExsState) -> ExsState:
        """Push one through the entry graph (gideon.msgentry.flow, source exs-watch, key exs.item:<id>). Executor request_id: never undelivered = exs-<id>,
        failed n times before = exs-<id>~<n> (with the same id the executor only replays failed). Entry graph says dup (pushed, crashed before recording seen) = delivered."""
        from gideon.msgentry import flow as MF
        from gideon.msgentry import ledger as L
        W, r, u = self.W, self.r, self.u
        iid = u.it["id"]
        n, rp = int(r.tries.get(iid) or 0), r.replay.get(iid, "")
        xrid = f"exs-{iid}" + (f"~r{rp}" if rp else "") + (f"~{n}" if n else "")
        done = list(r.sent.get(iid, []))
        box = {"st": ""}

        def push_one(t: str, b: str) -> bool:
            res = self.push(t, b, xrid, u.attach, done)
            print(f"push: {res} -- {t} ({len(u.attach)} images)")
            for a, st in res.items():
                if st in ("succeeded", "unknown") and a not in done:
                    done.append(a)
            box["st"] = "succeeded" if all(a in done for a in W.ACTORS) else "failed"
            if box["st"] == "succeeded" and any(v == "unknown" for v in res.values()):
                box["st"] = "unknown"
            u.proof = box["st"] == "succeeded"            # a busy ledger after pushing (MF.run raises LedgerBusy) still keeps this confirmed delivery
            return box["st"] != "failed"
        u.done, u.proof = done, False
        key = f"exs.item:{iid}"
        try:
            out = MF.run({"source": "exs-watch", "keys": [key], "msg_keys": [key], "rid": f"exs-{iid}"},
                         base={"title": u.title, "text": u.body}, push=push_one, ledger=r.lg_open)
        except L.LedgerBusy as e:                          # busy before push = not pushed (next round); busy recording after push = go by the push result
            print(f"processing record busy: {e}")
            return {"st": box["st"] or "failed"}
        if out.get("result") == "dup":                     # last round's push result is unknown here (maybe unknown): ⛔ record snippets as delivery evidence
            print(f"entry graph: announcement {iid[:8]} already pushed last round (crashed before recording seen), not re-pushing")
            return {"st": "succeeded"}
        return {"st": box["st"] or ("unknown" if out.get("result") == "pushed" else "failed")}

    def record(self, s: ExsState) -> ExsState:
        """Delivered (succeeded / unknown) → record seen; only confirmed delivery (succeeded) puts the body into the processing record (by=exs, so klasso-watch skips the same text —
        unknown may not have arrived, ⛔ must not be evidence that also stops the Klasso copy, same rule as klasso-watch's unpushed);
        failed → record who was reached + retry count, rc 1."""
        from gideon.msgentry import ledger as L
        W, r, u = self.W, self.r, self.u
        iid = u.it["id"]
        rc = s.get("rc", 0)
        if s["st"] in ("succeeded", "unknown"):
            r.seen.append(iid)
            for d in (r.sent, r.tries, r.replay):
                d.pop(iid, None)
            try:
                if u.proof:
                    with r.lg_open() as lg:
                        lg.add_snips([W.plain_body(u.it.get("body") or "")], by="exs")
            except L.LedgerBusy as e:
                print(f"processing record busy, body of announcement {iid[:8]} not recorded (klasso-watch may push the same text again): {e}")
        else:
            r.sent[iid] = [a for a in u.done if a in W.ACTORS]
            r.tries[iid] = int(r.tries.get(iid) or 0) + 1   # new id next round (a busy record before pushing counts too: nothing was sent, a new id is harmless)
            rc = 1
        self.commit()
        return {"rc": rc}

    def finish(self, s: ExsState) -> ExsState:
        self.commit()
        return {}

    def build(self):
        nodes = {"load": self.load, "fetch": self.fetch_node, "fetch_failed": self.fetch_failed, "scan": self.scan,
                 "baseline": self.baseline, "idle": self.idle, "next_item": self.next_item, "same": self.same_node,
                 "skip_same": self.skip_same, "gather": self.gather_node, "summarize": self.summarize_node,
                 "item_failed": self.item_failed, "family": self.family, "known": self.known, "links": self.links,
                 "compose": self.compose, "entry": self.entry, "record": self.record, "finish": self.finish}
        return GR.build(ExsState, nodes, entry="load", name=FLOW,
                        edges=[("load", "fetch"), ("fetch_failed", GR.END), ("baseline", GR.END), ("idle", GR.END),
                               ("skip_same", "next_item"), ("gather", "summarize"), ("item_failed", "next_item"),
                               ("family", "known"), ("known", "links"), ("links", "compose"), ("compose", "entry"),
                               ("entry", "record"), ("record", "next_item"), ("finish", GR.END)],
                        branches={
                            "fetch": (self.after_fetch, {"ok": "scan", "failed": "fetch_failed"}),
                            "scan": (self.after_scan, {"baseline": "baseline", "idle": "idle", "work": "next_item"}),
                            "next_item": (self.after_next, {"more": "same", "done": "finish"}),
                            "same": (self.after_same, {"same": "skip_same", "new": "gather"}),
                            "summarize": (self.after_summary, {"ok": "family", "retry": "item_failed"}),
                        })


def run_round(W, **kw) -> int:
    """Run one round (called by the thin watch.run). Returns the exit code. The attachment temp dir is deleted however it ends."""
    flow = ExsFlow(W, **kw)
    try:
        final = flow.build().invoke({}, {"recursion_limit": RECURSION})
    finally:
        flow.cleanup()
    return int(final.get("rc", 0))
