# -*- coding: utf-8 -*-
"""The three LangGraph graphs of the Gmail watch (design doc docs/design/gmail-watch-flow.md, flowgraph blocks gmail-round / gmail-mail / gmail-defer).

The former big functions `watch.run` / `handle_one` / `resolve_deferred` split into graphs, behaviour unchanged (old tests green + replay comparison), criteria still in watch.py:
- **gmail-round** (one cron round): read state → weekly reminder → add calendar lines / Klasso mails waiting for klasso-watch (gmail-defer) → connect IMAP [login expired / unreadable]
  → baseline → per mail: read headers [gone / seen / at cap] → read body → one mail (gmail-mail) → bookkeeping → wrap up.
- **gmail-mail** (one mail): bookkeeping gate → triage [own / muted / Klasso / normal] → classify → route → family day → calendar decision [write / check existing / don't write]
  → summary [covered by Klasso → add a calendar line / wait → defer / push] → entry graph (atomic claim; registered teachers take the chat-calendar branch) → DM → schedule compare → settle.
- **gmail-defer** (Klasso mails waiting for klasso-watch, one by one): check [covered / still waiting / grace expired] → fallback: write calendar → push via entry graph (atomic claim)
  → DM → schedule compare → settle.
One cron run, no checkpoint: cross-round state only in gmail/seen.json (saved after each mail = the former commit); push idempotency = executor request_id +
the entry graph's processing records + the NAS PG claim table; recipients are persisted before pushing (crash after push, before marking seen: the rerun reuses, doesn't re-judge).
Helpers are always taken through the watch module object W (test monkeypatch of W.xxx still applies); never import langgraph directly (only via adapters/flowgraph).
"""
from __future__ import annotations

import hashlib
import imaplib
import shutil
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TypedDict

from gideon.adapters import flowgraph as GR

ROUND, MAIL, DEFER = "gmail-round", "gmail-mail", "gmail-defer"
# Chinese by design: pushed titles, bodies, alerts and calendar lines are read by the family.
RECURSION = 600                 # base for one mail / defer (each defer item adds 12 steps)
ROUND_LIMIT = 10 ** 7           # step cap for the round graph: loops only walk this round's UID list (bounded), skipped UIDs still take 2 steps each —
                                # a UIDVALIDITY change backfills hundreds or thousands of mails by date; hitting the cap would crash the round and lose uidvalidity


class FlowState(TypedDict, total=False):
    go: str                     # next step (routing reads it)
    res: str                    # one mail's result (pushed / skipped_* / deferred / retry / partial)
    note: str
    rc: int


def _noop() -> None:
    return None


# ================================================================ one mail (gmail-mail)

class MailFlow:
    """Graph version of handle_one; self.m holds this mail's intermediates (summary, recipients, calendar line…), the graph state only what routing reads."""

    def __init__(self, W, h: dict, body: dict, conf: dict, state: dict, today: date, *, c, classify, web, push, cal_write,
                 invest=None, klasso=None, now_ts: float = 0.0, defer_dir: Path | None = None, family_cal=None, cal_lookup=None,
                 convo: dict | None = None, cal_diff=None, convo_branch=None, ledger=None, claims=None, save=None):
        self.W, self.h, self.body, self.conf, self.state, self.today = W, h, body, conf, state, today
        self.c, self.classify, self.web, self.push, self.cal_write, self.invest = c, classify, web, push, cal_write, invest
        self.klasso, self.now_ts, self.defer_dir, self.family_cal, self.cal_lookup = klasso, now_ts, defer_dir, family_cal, cal_lookup
        self.convo, self.cal_diff, self.convo_branch, self.ledger, self.claims = convo, cal_diff, convo_branch, ledger, claims
        self.save = save or _noop
        self.mid = h["message_id"]
        self.m = SimpleNamespace(sv="", sent_ts=0.0, ids=[], held=None, pend_cal=None, cal_line="", contact=False, resumed=False,
                                 res={}, known_box={}, r="", msg=None, claim_keys=[])
        self.td: tempfile.TemporaryDirectory | None = None

    def cleanup(self) -> None:
        td, self.td = self.td, None
        if td is not None:
            td.cleanup()

    def end(self, res: str, note: str) -> dict:
        return {"go": "end", "res": res, "note": note}

    def subj(self) -> str:
        return self.h["subject"][:40]

    # ---------------------------------------------------------------- bookkeeping gate / resume confirm card

    def invest_gate(self, s: FlowState) -> FlowState:
        """Sale bookkeeping comes before muting: muted sale confirmations are still recorded; retry = not recorded, same mail again next round.
        Summary and DMs delivered last round, only the schedule confirm card left to retry → resume (no re-classify, or a rerun flipping to ad / muted would drop the card)."""
        if self.invest is not None:
            ist, n = self.invest(self.h, self.body)
            if ist == "retry":
                return self.end("retry", "sale not recorded (model / DB unavailable)")
            if ist == "recorded":
                print(f"sale bookkeeping: {self.subj()} → {n} rows")
        meta = (self.state.get("cd_meta") or {}).get(self.mid)
        return {"go": "resume" if self.cal_diff is not None and isinstance(meta, dict) else "triage"}

    def cd_resume(self, s: FlowState) -> FlowState:
        W, state, mid = self.W, self.state, self.mid
        meta = state["cd_meta"][mid]
        done = list(state["sent"].get(mid, []))
        W._run_caldiff(self.cal_diff, self.h, self.body, child_sender=bool(meta.get("child_sender")),
                       child_model=bool(meta.get("child_model")), conf=self.conf, today=self.today,
                       already_created=[tuple(x) for x in meta.get("already_created") or ()], done=done,
                       known=meta.get("known") or None)
        if W.CALDIFF_MARK in done:
            state["sent"].pop(mid, None)
            state.setdefault("cd_meta", {}).pop(mid, None)
            state.setdefault("cd_created", {}).pop(mid, None)
            state.setdefault("route", {}).pop(mid, None)    # as settle does: this mail is finished, drop recipients (--forget replay routes anew)
            return self.end("skipped_klasso" if meta.get("klasso") else "pushed", f"{self.subj()} (schedule confirm card completed)")
        state["sent"][mid] = done
        return self.end("partial", f"{self.subj()} (schedule confirm card pending retry)")

    # ---------------------------------------------------------------- triage / classify

    def triage(self, s: FlowState) -> FlowState:
        """⓪ own mail ① never-push list ①b PayPower routine: no model; Klasso notification mails are checked against klasso-watch (handled / pending / down)."""
        W, h, body, conf, m = self.W, self.h, self.body, self.conf, self.m
        if W.is_self_mail(h, conf):
            return self.end("skipped_self", f"{self.subj()} (From is our own mailbox)")
        mu = W.mute_hit(h, conf)
        if mu:
            return self.end("skipped_mute", f"{self.subj()}(mute:{mu})")
        ppc = conf.get("paypower", {})
        m.pp_sender = W.PP.is_sender(W.from_domain(h["from_addr"]), ppc)   # from PayPower: push everything except routine
        m.text_raw = str(body.get("text") or "")
        pp = (W.PP.routine_hit(W.from_domain(h["from_addr"]), m.text_raw, ppc)
              if len(m.text_raw) < W.BODY_CHARS and not body.get("truncated") else "")   # body truncated: not fully visible, don't mute
        if pp and not W.exception_hit(h, body, conf):
            return self.end("skipped_mute", f"{self.subj()} (paypower routine: {pp})")
        klasso = self.klasso
        if klasso is not None and W.is_klasso_mail(h, body, conf):
            m.sent_ts = min(W._ts(h["date"]) or self.now_ts, self.now_ts or float("inf"))   # unreadable date / Date in the future: treat as just received
            m.ids = W.klasso_ids(body)
            m.sv = klasso(m.sent_ts, m.ids)                  # handled = klasso-watch already processed the same one: body not pushed, calendar still judged
            if m.sv != "handled" and hasattr(klasso, "seen_mail") and klasso.seen_mail(m.text_raw, m.ids, m.sent_ts):
                m.sv = "handled"                             # time-window check failed but every message / update was pushed per the processing records
        m.by_sender = "school" if m.sv else W.child_group_by_sender(h, conf)
        m.child_sender = bool(m.by_sender)
        sent = self.state["known"].setdefault(h["from_addr"], None)
        if sent is None:
            sent = self.state["known"][h["from_addr"]] = bool(self.c is not None and W.IM.has_sent_to(self.c, h["from_addr"]))
        m.hints = {"child_sender": m.child_sender, "child_kw": W.child_keyword(h, conf), "known_org": W.known_org(h, conf),
                   "sent_before": bool(sent)}
        return {"go": "classify"}

    def classify_node(self, s: FlowState) -> FlowState:
        """Model summary (standard chain); ③ preference mute quiet, ads not on the list → no push. Children (by list or model), PayPower and exception keywords come before muting."""
        W, h, body, conf, m = self.W, self.h, self.body, self.conf, self.m
        self.td = tempfile.TemporaryDirectory(prefix="gmail-att-")
        m.files = W._imgs_to_files(body, Path(self.td.name), int(conf.get("limits", {}).get("max_images", 4)))
        prefs = [str(p.get("text", "")).strip() for p in conf.get("preference", []) if str(p.get("text", "")).strip()]
        sm = W.analyze(h, body, m.hints, self.today, m.files, classify=self.classify, web=self.web, prefs=prefs)
        if sm is None:
            return self.end("retry", "Qwen unavailable")
        sm = W.owner_fix(sm, h, body)                        # recipient is judged by account: a mail addressed to Sam Lee is Alex's
        if m.sv == "handled" and hasattr(self.klasso, "claim"):   # this mail won't be redone: claim the evidence now
            self.klasso.claim(m.sent_ts, m.ids)
        for e in conf.get("expect", []):                     # basis for the weekly reminder: this domain sent mail today
            dom = str(e.get("domain", "")).lower()
            if dom and W._dom_match(W.from_domain(h["from_addr"]), [dom]) and self.today.isoformat() not in self.state["seen_dom"].setdefault(dom, []):
                self.state["seen_dom"][dom] = (self.state["seen_dom"][dom] + [self.today.isoformat()])[-20:]
        m.child_model = str(sm.get("child_related")).lower() == "true"
        if prefs and not m.child_sender and not m.child_model and not m.pp_sender and str(sm.get("verdict")).lower() == "quiet":
            if not W.exception_hit(h, body, conf):
                return self.end("skipped_routine", f"{str(sm.get('title') or h['subject'])[:40]}(quiet:{str(sm.get('reason') or '')[:80]})")
        m.kind = W._norm_kind(sm)
        if m.kind == "ad" and not m.child_sender and not m.pp_sender:   # ads from unlisted senders not pushed; listed / Klasso pushed marked as suspected ad
            return self.end("skipped_ad", str(sm.get("title") or h["subject"])[:40])
        m.s = sm
        return {"go": "route"}

    def route_node(self, s: FlowState) -> FlowState:
        """Routing: child-related goes to school group / class group / only Alex by list / model. Pushed last round (not finished) → keep last round's recipients, don't re-judge
        (crash after push, before marking seen; a model flip to another group would send the same mail twice). Links with personal credentials go to DM."""
        W, h, m = self.W, self.h, self.m
        m.child = m.child_sender or m.child_model
        m.actors = W.child_route(m.by_sender, m.s, W.alex_only_sender(h, self.conf)) if m.child else W.ACTORS_ALEX
        saved = (self.state.get("route") or {}).get(self.mid)
        if saved and tuple(saved) != tuple(m.actors):
            print(f"reusing last round's recipients ({'+'.join(saved)}; this round judged {'+'.join(m.actors)}): {self.subj()}")
            m.actors = tuple(saved)
        m.rid = f"gmail-{hashlib.sha256(self.mid.encode()).hexdigest()[:16]}"
        m.s, m.held_links = W.AL.attach(m.s, list(self.body.get("actions") or []), allow_private=False)
        if m.held_links:
            m.s["_held"] = len(m.held_links)
        m.decision, m.val = W.calendar_decision(m.s, m.child, self.today)
        return {"go": "family"}

    def family_day(self, s: FlowState) -> FlowState:
        """Family days in school mails (the ones going to the EXS group) are written to the calendar automatically (several sources, same request_id, written once); errors don't block the push."""
        W, m = self.W, self.m
        m.fam = []
        if self.family_cal is not None and m.child and "group" in m.actors:
            try:   # summaries whose date check failed: don't use the date as evidence for a family day
                m.fam = self.family_cal(self.h["subject"] + "\n" + str(self.body.get("text") or ""),
                                        "" if m.s.get("_date_problems") else W.SW.model_text(m.s), self.today)
            except W.SW.FD.ERRORS as e:
                print(f"family day calendar write failed: {type(e).__name__}: {e}")
        fam_ok = [r for r in m.fam if r.status in W.SW.FD.WRITTEN]
        if m.decision == "create" and m.val["date"] in {r.day.isoformat() for r in fam_ok}:   # family day already written all-day, don't create a second
            m.decision, m.val = "none", ""
        elif m.decision == "suggest" and fam_ok:
            m.val = W.SW.FD.drop_from_suggestion(m.val)
            m.decision = "suggest" if m.val else "none"
        return {"go": "decide"}

    def cal_decide(self, s: FlowState) -> FlowState:
        """Calendar decision: create writes directly; Klasso waiting ones are stored and written once concluded; registered teachers' mails yield to the chat-calendar branch of the entry graph (creating the new slot
        from the summary and then moving the original class there = two entries); the entry graph's prepare node decides by the branch result."""
        W, m = self.W, self.m
        m.contact = not m.sv and self.convo_branch is not None and bool(W.convo_contact(self.h, self.convo))
        if m.decision == "create" and m.sv == "pending":
            m.pend_cal = m.val
            return {"go": "none"}
        if m.decision == "create" and m.contact:
            m.held = m.val
            return {"go": "none"}
        return {"go": m.decision if m.decision in ("create", "suggest") else "none"}

    def write_cal(self, s: FlowState) -> FlowState:
        self.write_held(self.m.val)
        return {"go": "summarize"}

    def write_held(self, val: dict) -> str:
        """Write the calendar via the executor (request_id + read-back inside); written ones go into cd_created (schedule compare treats them as ours)."""
        W, m = self.W, self.m
        m.cal_line = W.cal_apply(val, self.state, self.cal_write)
        if m.cal_line.startswith(W.CAL_DONE):
            rec_ac = [val["title"], val["date"], val["start"], False]
            saved_ac = self.state.setdefault("cd_created", {}).setdefault(self.mid, [])
            if rec_ac not in saved_ac:
                saved_ac.append(rec_ac)
        return m.cal_line

    def cal_check(self, s: FlowState) -> FlowState:
        """Before suggesting a calendar entry, check that day in the family calendar: already written (convo-cal / manual / other source) → say it exists, don't ask again."""
        W, m = self.W, self.m
        kws = W.convo_keywords(self.h["from_addr"], self.convo or {})
        evs = None
        if self.cal_lookup is not None:
            try:
                evs = self.cal_lookup(date.fromisoformat(str(m.s["calendar"].get("date") or "").strip()))
            except ValueError:                              # model gave no valid date: can't check, ask as usual
                evs = None
        hit = W.cal_already(m.s, evs, kws)
        if hit is not None:
            m.cal_line, m.s = W.cal_known_line(hit), W.drop_cal_todo(m.s, W._ev_day_start(hit)[0])
        else:
            m.cal_line = f"建议加入家庭出行日历(未自动写入,需你确认):{m.val}" + (
                "\n(这位老师的改课往来由对话日历跟着,谈定了会自动写)" if kws else "")
        return {"go": "summarize"}

    # ---------------------------------------------------------------- summary / destination

    def summarize(self, s: FlowState) -> FlowState:
        W, h, m = self.W, self.h, self.m
        left = W.days_left(m.s, self.today)
        if not m.cal_line and m.pend_cal is None and m.held is None and left is not None and 0 <= left <= W.SOON_DAYS:
            m.cal_line = (f"建议加日历提醒(截止还有 {left} 天,未自动写入,需你确认):{str(m.s.get('title') or h['subject'])[:40]} "
                          f"截止 {m.s['deadline']}")
        m.fam_line = "\n".join(x for x in W.SW.FD.lines([r for r in m.fam if r.status not in ("replayed", "exists")]) if x)
        if m.sv == "handled":
            return {"go": "handled"}
        m.s["_pay"] = W.PL.facts(h["subject"], m.text_raw)
        m.title, m.text = self.render_base()
        m.priv = W.private_text(m.title, m.held_links)
        verdicts = W.SW.image_verdicts(m.s, len(m.files)) if m.files else []
        m.attach = [(p, cap) for p, (cap, ok) in zip(m.files, verdicts) if ok]
        return {"go": "defer" if m.sv == "pending" and not m.contact else "push"}

    def render_base(self, days=()) -> tuple[str, str]:
        W, m = self.W, self.m
        m.cal_all = "\n".join(x for x in (*W.SW.FD.lines(m.fam), m.cal_line) if x)
        sm = W.drop_todo_days(m.s, days) if days else m.s
        title, text = W.render(self.h, sm, m.cal_all, self.today)
        return ("[疑似广告] " + title if m.kind == "ad" and m.child_sender else title), text

    def klasso_note(self, s: FlowState) -> FlowState:
        """klasso-watch already pushed the body (or is claiming the same one): add one calendar result / suggestion line to the group, schedule compare as usual."""
        W, h, m, state, mid = self.W, self.h, self.m, self.state, self.mid
        W.cal_note(state, self.push, "\n".join(x for x in (m.fam_line, m.cal_line) if x), str(m.s.get("title") or h["subject"]),
                   m.rid, m.actors)
        state.setdefault("route", {}).pop(mid, None)
        if self.cal_diff is not None:
            done = list(state["sent"].get(mid, []))
            ac = [tuple(x) for x in (state.get("cd_created") or {}).get(mid, ())]
            W._run_caldiff(self.cal_diff, h, self.body, child_sender=m.child_sender, child_model=m.child_model, conf=self.conf,
                           today=self.today, already_created=ac, done=done)
            if W.CALDIFF_MARK not in done:
                state["sent"][mid] = done
                state.setdefault("cd_meta", {})[mid] = {"child_sender": m.child_sender, "child_model": m.child_model,
                                                         "already_created": [list(x) for x in ac], "klasso": True}
                return self.end("partial", f"{self.subj()} (Klasso mail schedule confirm card pending retry)")
            state["sent"].pop(mid, None)
            state.setdefault("cd_created", {}).pop(mid, None)
        return self.end("skipped_klasso", f"{self.subj()} (klasso-watch already processed the same one)")

    def defer(self, s: FlowState) -> FlowState:
        """Waiting for klasso-watch: summary stored in state["defer"], pushed only if still uncovered after the grace period (gmail-defer); images copied into defer_dir.
        No schedule compare during the grace period (deferred to fallback / cover, with the real already_created)."""
        W, h, m, body = self.W, self.h, self.m, self.body
        kept = []
        if m.attach and self.defer_dir is not None:
            d = self.defer_dir / m.rid
            d.mkdir(parents=True, exist_ok=True)
            for p, cap in m.attach:
                shutil.copy2(p, d / p.name)
                kept.append([str(d / p.name), cap])
        cd_snap = ({"h": {"message_id": h["message_id"], "subject": h.get("subject", ""), "from_addr": h.get("from_addr", ""),
                          "from_name": h.get("from_name", ""), "date": h.get("date", "")},
                    "text": str(body.get("text") or "")[:W.BODY_CHARS], "child_sender": m.child_sender, "child_model": m.child_model}
                   if self.cal_diff is not None else None)
        self.state["defer"][h["message_id"]] = {
            "ts": m.sent_ts, "ids": m.ids, "title": m.title, "text": m.text, "actors": list(m.actors), "rid": m.rid,
            "images": kept, "cal": m.pend_cal, "cal_line": m.cal_line, "mail": W.mail_meta(h),
            "fam_line": m.fam_line,                          # family day written: must add this line even if klasso-watch covers it later
            "priv": m.priv, "note": "", "cd": cd_snap,       # "note" key present = created after the upgrade; the fallback decides which note once
            "date_ok": bool(W._ts(h.get("date") or "")),     # Date readable: ts is the mail's time (the fallback uses it for mt)
            "body": str(body.get("text") or "")[:W.BODY_CHARS]}
        return self.end("deferred", f"{m.title} (Klasso notification mail, waiting for klasso-watch first)")

    # ---------------------------------------------------------------- entry graph / DM / schedule compare / settle

    def entry(self, s: FlowState) -> FlowState:
        """Push via the family message entry graph (every mail to push goes this way; registered teachers' mails carry the chat-calendar branch + prepare;
        the Klasso fallback carries the klasso.body: claim key). Recipients are persisted before pushing."""
        from gideon.msgentry import flow as MF, ledger as L
        W, h, m, state, mid = self.W, self.h, self.m, self.state, self.mid
        if state.setdefault("route", {}).get(mid) != list(m.actors):
            state["route"][mid] = list(m.actors)
            self.save()
        if m.sv == "down":
            m.text += "\n" + (self.klasso.note(m.sent_ts, m.ids) if hasattr(self.klasso, "note") else W.FALLBACK_NOTE)
            m.claim_keys = W.mail_claim_keys(m.text_raw)
        m.done = list(state["sent"].get(mid, []))
        tries = state.setdefault("convo_tries", {})
        use_convo = m.contact and int(tries.get(mid) or 0) < W.CONVO_TRIES
        if m.contact and not use_convo:
            print(f"chat-calendar branch undecided after {W.CONVO_TRIES} tries, pushing this summary anyway: {self.subj()}")
        item = {"source": "gmail-watch", "keys": [f"gmail.msg:{mid}"], "msg_keys": [f"gmail.msg:{mid}"], "rid": m.rid,
                **({"claims": m.claim_keys} if m.claim_keys else {})}
        try:
            out = MF.run(item, base={"title": m.title, "text": m.text},
                         convo_fn=self.convo_fn if use_convo else None,
                         caldiff_fn=self.caldiff_one if m.contact and self.cal_diff is not None else None,
                         base_render=self.render_base if m.contact else None, push=self.push_one,
                         ledger=self.ledger or L.memory_ledger(), claims=self.claims if m.claim_keys else None,
                         prepare=self.prepare if m.held else None)
            r = out.get("result")
            if r == "dup":                                   # pushed last round (crashed before recording gmail state): continue with DM / confirm card, don't drop as dup
                m.done.extend(a for a in m.actors if a not in m.done)
                m.known_box.setdefault("days", list(out.get("days") or []))
                if self.ledger is not None:
                    with self.ledger() as lg:
                        m.known_box.setdefault("own", lg.own())
                r, m.resumed = "pushed", True
        except L.LedgerBusy as e:                            # ledger lock unavailable: whole mail again next round (never push bypassing records)
            return self.end("retry", f"{self.subj()} (processing records busy: {e})")
        if r == "busy":                                      # klasso-watch / another mail is pushing the same one: don't push or settle this round
            return self.end("retry", f"{self.subj()} (another source is pushing the same one, check next round)")
        if r == "retry":
            tries[mid] = int(tries.get(mid) or 0) + 1
            return self.end("retry", f"{self.subj()} (chat-calendar branch not finished, try {tries[mid]})")
        tries.pop(mid, None)
        if r == "claimed":                                   # klasso-watch pushed the same one: body not pushed, add a calendar line; consume the time-window evidence (as handled)
            if hasattr(self.klasso, "claim"):
                self.klasso.claim(m.sent_ts, m.ids)
            return {"go": "claimed"}
        m.r, m.msg = r, out.get("msg") or {"title": m.title}
        if m.sv == "down" and hasattr(self.klasso, "fallback") and (m.resumed or any(st == "succeeded" for st in m.res.values())):
            self.klasso.fallback(m.text_raw, " ".join(m.ids), at=m.sent_ts if W._ts(h.get("date") or "") else None)
        return {"go": "pushed"}

    def convo_fn(self, item: dict):
        return self.convo_branch(self.h)

    def push_one(self, t: str, b: str) -> bool:
        W, m = self.W, self.m
        res = self.push(t, b, m.rid, m.attach, m.done, m.actors, mail=W.mail_meta(self.h))
        m.res.update(res)
        m.done.extend(a for a, st in res.items() if st in ("succeeded", "unknown") and a not in m.done)
        return all(a in m.done for a in m.actors)

    def caldiff_one(self, known: dict) -> dict | None:
        """The entry graph's schedule compare branch; → {"card", "prop"} (summary notes a separate confirm card) | None (not run this round)."""
        m = self.m
        m.known_box.update(known)
        ac = [tuple(x) for x in (self.state.get("cd_created") or {}).get(self.mid, ())]
        return self.W._run_caldiff(self.cal_diff, self.h, self.body, child_sender=m.child_sender, child_model=m.child_model, conf=self.conf,
                            today=self.today, already_created=ac, done=m.done, known=known)

    def prepare(self, convo: dict | None) -> dict:
        """Entry graph prepare: auto-creating for registered teachers' mails waits for the chat-calendar branch — a day the branch handled is not created."""
        m = self.m
        days = {str(d) for d in (convo or {}).get("days") or ()}
        if str(m.held.get("date")) in days:
            print(f"chat-calendar already handled {m.held.get('date')}: summary no longer auto-creates from the suggestion")
            m.cal_line = ""
        else:
            self.write_held(m.held)
        m.title, m.text = self.render_base()
        return {"title": m.title, "text": m.text}

    def private(self, s: FlowState) -> FlowState:
        m = self.m
        self.W.push_private(self.push, m.msg["title"], m.priv, m.rid, m.done, self.W.mail_meta(self.h))
        return {}

    def caldiff_node(self, s: FlowState) -> FlowState:
        """Schedule compare (caldiff.process, deduped by its own card ledger): registered teachers' ran inside the entry graph with the chat-calendar result; dup completions run it here."""
        W, m = self.W, self.m
        base_marks = [*m.actors, *([W.PRIV_MARK] if m.priv else [])]
        if m.contact:
            if m.resumed and self.cal_diff is not None and W.CALDIFF_MARK not in m.done and all(a in m.done for a in base_marks):
                self.caldiff_one(dict(m.known_box))
            return {}
        m.already_created = [tuple(x) for x in (self.state.get("cd_created") or {}).get(self.mid, ())]
        W._run_caldiff(self.cal_diff, self.h, self.body, child_sender=m.child_sender, child_model=m.child_model, conf=self.conf,
                       today=self.today, already_created=m.already_created, done=m.done)
        return {}

    def settle(self, s: FlowState) -> FlowState:
        """All delivered (group / DM / confirm card) → pushed, resend ledger cleared; not finished → partial, record who got it (next round only sends the missing ones)."""
        W, m, state, mid = self.W, self.m, self.state, self.mid
        base_marks = [*m.actors, *([W.PRIV_MARK] if m.priv else [])]
        need = [*base_marks, *([W.CALDIFF_MARK] if self.cal_diff is not None else [])]
        title = m.msg["title"]
        if all(a in m.done for a in need):
            for k in ("sent", "cd_meta", "cd_created", "route"):
                state.setdefault(k, {}).pop(mid, None)
            tail = "; merged into one by the entry graph" if m.contact else ""
            return self.end("pushed", f"{title} (→ {'+'.join(m.actors)}; {m.kind}{tail})")
        state["sent"][mid] = m.done
        if self.cal_diff is not None and W.CALDIFF_MARK not in m.done and all(a in m.done for a in base_marks):
            if not m.contact:
                state.setdefault("cd_meta", {})[mid] = {"child_sender": m.child_sender, "child_model": m.child_model,
                                                         "already_created": [list(x) for x in m.already_created]}
            elif m.r == "pushed":                            # completing last round's (dup → pushed): don't overwrite the known recorded last round
                state.setdefault("cd_meta", {}).setdefault(mid, {
                    "child_sender": m.child_sender, "child_model": m.child_model,
                    "already_created": [list(x) for x in (state.get("cd_created") or {}).get(mid, ())],
                    "known": m.known_box or None})
        return self.end("partial", f"{title} (entry graph: {m.r})" if m.contact else f"{title} (delivery {m.res})")

    # ---------------------------------------------------------------- routing (named conditional edges)

    def after_invest(self, s: FlowState) -> str:
        return s["go"]

    def after_triage(self, s: FlowState) -> str:
        return s["go"]

    def after_classify(self, s: FlowState) -> str:
        return s["go"]

    def after_decide(self, s: FlowState) -> str:
        return s["go"]

    def after_summarize(self, s: FlowState) -> str:
        return s["go"]

    def after_entry(self, s: FlowState) -> str:
        return s["go"]

    def build(self):
        nodes = {"invest_gate": self.invest_gate, "cd_resume": self.cd_resume, "triage": self.triage, "classify": self.classify_node,
                 "route": self.route_node, "family_day": self.family_day, "cal_decide": self.cal_decide, "write_cal": self.write_cal,
                 "cal_check": self.cal_check, "summarize": self.summarize, "klasso_note": self.klasso_note, "defer": self.defer,
                 "entry": self.entry, "private": self.private, "caldiff": self.caldiff_node, "settle": self.settle}
        return GR.build(FlowState, nodes, entry="invest_gate", name=MAIL,
                        edges=[("cd_resume", GR.END), ("route", "family_day"), ("family_day", "cal_decide"),
                               ("write_cal", "summarize"), ("cal_check", "summarize"), ("defer", GR.END),
                               ("private", "caldiff"), ("caldiff", "settle"), ("settle", GR.END), ("klasso_note", GR.END)],
                        branches={
                            "invest_gate": (self.after_invest, {"end": GR.END, "resume": "cd_resume", "triage": "triage"}),
                            "triage": (self.after_triage, {"end": GR.END, "classify": "classify"}),
                            "classify": (self.after_classify, {"end": GR.END, "route": "route"}),
                            "cal_decide": (self.after_decide, {"create": "write_cal", "suggest": "cal_check", "none": "summarize"}),
                            "summarize": (self.after_summarize, {"handled": "klasso_note", "defer": "defer", "push": "entry"}),
                            "entry": (self.after_entry, {"end": GR.END, "claimed": "klasso_note", "pushed": "private"}),
                        })


def handle_mail(W, h: dict, body: dict, conf: dict, state: dict, today: date, **kw) -> tuple[str, str]:
    """Run one mail through the gmail-mail graph (called by the thin shell watch.handle_one) → (result, note). The attachment temp dir is removed however it ends."""
    flow = MailFlow(W, h, body, conf, state, today, **kw)
    try:
        final = flow.build().invoke({}, {"recursion_limit": RECURSION})
    finally:
        flow.cleanup()
    return final["res"], final["note"]


# ================================================================ Klasso mails waiting for klasso-watch (gmail-defer)

class DeferFlow:
    """Graph version of resolve_deferred: check one by one → covered (add a calendar line, run the confirm card, drop) / still waiting / grace expired, fallback push."""

    def __init__(self, W, state: dict, klasso, push, cal_write=None, save=_noop, today: date | None = None, cal_diff=None,
                 conf: dict | None = None, ledger=None, claims=None):
        self.W, self.state, self.klasso, self.push, self.cal_write, self.save = W, state, klasso, push, cal_write, save
        self.today, self.cal_diff, self.conf, self.ledger, self.claims = today, cal_diff, conf, ledger, claims
        self.queue = list(state["defer"].items())
        self.left = 0
        self.cur = SimpleNamespace()

    def next_rec(self, s: FlowState) -> FlowState:
        if not self.queue:
            return {"go": "done"}
        mid, rec = self.queue.pop(0)
        self.cur = SimpleNamespace(mid=mid, rec=rec, cal=None, done=[], res={})
        return {"go": "more"}

    def verdict(self, s: FlowState) -> FlowState:
        from gideon.msgentry import ledger as L
        W, rec, klasso = self.W, self.cur.rec, self.klasso
        if "ids" not in rec:                                 # records stored before the upgrade have no ids: recover from the stored body links
            rec["ids"] = sorted(set(W.KLASSO_ID.findall(rec.get("text", ""))))
        ts, ids = float(rec.get("ts") or 0), rec.get("ids") or ()
        v = "handled" if rec.get("klasso_done") else klasso(ts, ids)
        try:
            if v != "handled" and rec.get("body") and hasattr(klasso, "seen_mail") and klasso.seen_mail(rec["body"], ids, ts or None):
                v = "handled"                                # per processing records every message / update was pushed by klasso-watch
        except L.LedgerBusy as e:                            # processing records busy: can't check = keep for next round (don't treat as uncovered and fall back)
            print(f"processing records busy, Klasso notification mail checked again next round: {e}")
            v = "pending"
        self.cur.cal = W._cal_still_valid(rec.get("cal"), self.today) if self.cal_write is not None else None
        return {"go": v if v in ("handled", "pending") else "down"}

    def _caldiff(self) -> bool:
        """Run the schedule compare (only if a snapshot was stored before deferring); → whether the confirm card is fully delivered."""
        W, cur = self.W, self.cur
        cd = cur.rec.get("cd")
        if self.cal_diff is None or not isinstance(cd, dict):
            return True
        ac = [tuple(x) for x in cur.rec.get("cd_created") or ()]
        W._run_caldiff(self.cal_diff, cd["h"], {"text": cd.get("text", "")}, child_sender=bool(cd.get("child_sender")),
                       child_model=bool(cd.get("child_model")), conf=self.conf or {},
                       today=self.today or datetime.now(W.TZ).date(), already_created=ac, done=cur.done)
        return W.CALDIFF_MARK in cur.done

    def handled(self, s: FlowState) -> FlowState:
        """klasso-watch covered it (or is claiming the same one): add a calendar result line to the group (record in notes first, then clear cal; a crash rerun replays by request_id), drop the wait."""
        W, cur, state = self.W, self.cur, self.state
        rec, mid, cal = cur.rec, cur.mid, cur.cal
        if not rec.get("klasso_done"):
            line = W.cal_apply(cal, state, self.cal_write) if cal else rec.get("cal_line", "")
            if cal and line.startswith(W.CAL_DONE):
                rec.setdefault("cd_created", []).append([cal["title"], cal["date"], cal["start"], False])
            line = "\n".join(x for x in (rec.get("fam_line", ""), line) if x)
            W.cal_note(state, self.push, line, (cal or {}).get("title") or rec.get("title", ""), rec["rid"], rec.get("actors") or W.ACTORS_CHILD)
            rec["cal"] = None
            if hasattr(self.klasso, "claim"):
                self.klasso.claim(float(rec.get("ts") or 0), rec.get("ids") or ())
            rec["klasso_done"] = True
            self.save()
        cur.done = list(state["sent"].get(mid, []))
        if not self._caldiff():
            state["sent"][mid] = cur.done
            self.left += 1
            return {}
        W._drop_defer(state, mid, rec)
        print(f"Klasso notification mail not pushed (klasso-watch already covered it): {rec.get('title', '')[:40]}")
        return {}

    def fb_cal(self, s: FlowState) -> FlowState:
        """Fallback push: write the calendar first (not if the activity date passed), result goes into the body; cleared from the record so a resend doesn't write again."""
        W, cur, rec = self.W, self.cur, self.cur.rec
        if cur.cal:
            rec["cal_line"] = W.cal_apply(cur.cal, self.state, self.cal_write)
            if rec["cal_line"].startswith(W.CAL_DONE):
                rec.setdefault("cd_created", []).append([cur.cal["title"], cur.cal["date"], cur.cal["start"], False])
            rec["text"] += "\n" + rec["cal_line"]
            rec["cal"] = cur.cal = None                      # when the claim turns handled it uses cal_line, don't write the calendar again
            self.save()
        return {}

    def fb_push(self, s: FlowState) -> FlowState:
        """Push once via the entry graph (Klasso body claim key: klasso-watch pushing the same one concurrently → don't push, add the calendar line as covered).
        Which note to add is decided once and persisted first: body unchanged on resend / crash rerun, the executor replays by request_id."""
        from gideon.msgentry import flow as MF, ledger as L
        W, cur, rec, mid = self.W, self.cur, self.cur.rec, self.cur.mid
        actors = cur.actors = tuple(rec.get("actors") or W.ACTORS_CHILD)
        cur.done = list(self.state["sent"].get(mid, []))
        imgs = [(Path(p), cap) for p, cap in rec.get("images") or [] if Path(p).exists()]
        if not rec.get("note"):
            legacy = "note" not in rec                       # created before the upgrade (may have been fallback-pushed, receipt has the old note): keep FALLBACK_NOTE
            rec["note"] = (W.FALLBACK_NOTE if legacy or not hasattr(self.klasso, "note")
                           else self.klasso.note(float(rec.get("ts") or 0), rec.get("ids") or ()))
            self.save()
        mail = {"mail": rec["mail"]} if rec.get("mail") else {}

        def push_one(t: str, b: str) -> bool:
            res = self.push(t, b, rec["rid"], imgs, cur.done, actors, **mail)
            cur.res.update(res)
            cur.done += [a for a, st in res.items() if st in ("succeeded", "unknown") and a not in cur.done]
            return all(a in cur.done for a in actors)
        keys = W.mail_claim_keys(rec.get("body") or "")
        try:
            out = MF.run({"source": "gmail-watch", "keys": [f"gmail.msg:{mid}"], "msg_keys": [f"gmail.msg:{mid}"], "rid": rec["rid"],
                          **({"claims": keys} if keys else {})},
                         base={"title": rec["title"], "text": rec["text"] + "\n" + rec["note"]}, push=push_one,
                         ledger=self.ledger or L.memory_ledger(), claims=self.claims if keys else None)
        except L.LedgerBusy as e:
            print(f"processing records busy, Klasso notification mail fallback pushed next round: {e}")
            self.state["sent"][mid] = cur.done
            self.left += 1
            return {"go": "busy"}
        if out.get("result") == "busy":                      # another source is pushing the same one: keep, check its conclusion next round (don't treat as pushed)
            print(f"Klasso notification mail fallback: another source is pushing the same one, check next round: {rec.get('title', '')[:40]}")
            self.state["sent"][mid] = cur.done
            self.left += 1
            return {"go": "busy"}
        if out.get("result") == "claimed":
            return {"go": "claimed"}
        dup = out.get("result") == "dup"                     # pushed last round, crashed before wrap-up: record the body snippet too (add_body merges same text, idempotent)
        if dup:
            cur.done += [a for a in actors if a not in cur.done]
        if rec.get("body") and hasattr(self.klasso, "fallback") and (dup or any(st == "succeeded" for st in cur.res.values())):
            self.klasso.fallback(rec["body"], " ".join(rec.get("ids") or ()),
                                 at=(float(rec.get("ts") or 0) or None) if rec.get("date_ok") else None)
        return {"go": "pushed"}

    def fb_private(self, s: FlowState) -> FlowState:
        rec = self.cur.rec
        self.W.push_private(self.push, rec["title"], rec.get("priv", ""), rec["rid"], self.cur.done, rec.get("mail"))
        return {}

    def fb_caldiff(self, s: FlowState) -> FlowState:
        self._caldiff()
        return {}

    def fb_settle(self, s: FlowState) -> FlowState:
        W, cur, rec, mid = self.W, self.cur, self.cur.rec, self.cur.mid
        cd = rec.get("cd")
        need = [*cur.actors, *([W.PRIV_MARK] if rec.get("priv") else []),
                *([W.CALDIFF_MARK] if (self.cal_diff is not None and isinstance(cd, dict)) else [])]
        if all(a in cur.done for a in need):
            W._drop_defer(self.state, mid, rec)
            print(f"Klasso notification mail fallback push (not matched within the grace period; {'the watch saw a message from that time' if rec['note'] == W.MAYBE_DUP_NOTE else 'the watch did not catch it'}): {rec['title'][:40]}")
        else:
            self.state["sent"][mid] = cur.done
            self.left += 1
            print(f"Klasso notification mail fallback push not finished ({cur.res}), rest next round")
        return {}

    def after_next(self, s: FlowState) -> str:
        return s["go"]

    def after_verdict(self, s: FlowState) -> str:
        return s["go"]

    def after_fb_push(self, s: FlowState) -> str:
        return s["go"]

    def build(self):
        nodes = {"next_rec": self.next_rec, "verdict": self.verdict, "handled": self.handled, "fb_cal": self.fb_cal,
                 "fb_push": self.fb_push, "fb_private": self.fb_private, "fb_caldiff": self.fb_caldiff, "fb_settle": self.fb_settle}
        return GR.build(FlowState, nodes, entry="next_rec", name=DEFER,
                        edges=[("handled", "next_rec"), ("fb_cal", "fb_push"), ("fb_private", "fb_caldiff"),
                               ("fb_caldiff", "fb_settle"), ("fb_settle", "next_rec")],
                        branches={
                            "next_rec": (self.after_next, {"more": "verdict", "done": GR.END}),
                            "verdict": (self.after_verdict, {"handled": "handled", "pending": "next_rec", "down": "fb_cal"}),
                            "fb_push": (self.after_fb_push, {"claimed": "handled", "busy": "next_rec", "pushed": "fb_private"}),
                        })


def resolve(W, state: dict, klasso, push, **kw) -> int:
    """Run the gmail-defer graph (called by the thin shell watch.resolve_deferred) → number of items not yet delivered."""
    flow = DeferFlow(W, state, klasso, push, **kw)
    flow.build().invoke({}, {"recursion_limit": RECURSION + 12 * len(flow.queue)})
    return flow.left


# ================================================================ one round (gmail-round)

class RoundFlow:
    """Graph version of run. self.r holds this round's bookkeeping (state dict, IMAP connection, pending UIDs…)."""

    def __init__(self, W, *, connect, classify, web, push, alert_push, cal_write, state_path: Path, today: date,
                 conf: dict | None = None, now: datetime | None = None, invest=None, klasso_state=None, family_cal=None,
                 cal_lookup=None, convo: dict | None = None, cal_diff=None, convo_branch=None, ledger=None, claims=None):
        self.W = W
        self.connect, self.classify, self.web, self.push, self.alert_push = connect, classify, web, push, alert_push
        self.cal_write, self.state_path, self.today, self.conf, self.now, self.invest = cal_write, state_path, today, conf, now, invest
        self.klasso_state, self.family_cal, self.cal_lookup, self.convo = klasso_state, family_cal, cal_lookup, convo
        self.cal_diff, self.convo_branch, self.ledger, self.claims = cal_diff, convo_branch, ledger, claims
        self.r = SimpleNamespace(c=None)

    def commit(self) -> None:
        W, state = self.W, self.r.state
        state["seen"] = state["seen"][-W.SEEN_CAP:]
        state["cal"] = dict(list(state["cal"].items())[-W.CAL_CAP:])
        state["route"] = dict(list(state["route"].items())[-W.ROUTE_CAP:])
        W.save_state(self.state_path, {**state})

    def logout(self) -> None:
        c, self.r.c = self.r.c, None
        if c is not None:
            try:
                c.logout()
            except (OSError, imaplib.IMAP4.error):           # a failed logout doesn't affect the result
                pass

    def load(self, s: FlowState) -> FlowState:
        from gideon.msgentry import ledger as L
        W, r = self.W, self.r
        self.conf = self.conf or W.load_conf()
        if self.convo is None:
            try:
                self.convo = W.load_conf(W.CONVO_CONF)
            except (OSError, ValueError):
                self.convo = {}
        st = W.load_state(self.state_path)
        r.state = {"seen": list(st.get("seen", [])), "sent": dict(st.get("sent", {})), "known": dict(st.get("known", {})),
                   "cal": dict(st.get("cal", {})), "uidvalidity": st.get("uidvalidity"), "last_uid": int(st.get("last_uid", 0)),
                   "last_ok_ts": float(st.get("last_ok_ts", 0)), "fails": int(st.get("fails", 0)), "alerted": dict(st.get("alerted", {})),
                   "login_alerted": bool(st.get("login_alerted")), "seen_dom": dict(st.get("seen_dom", {})),
                   "reminded": dict(st.get("reminded", {})), "defer": dict(st.get("defer", {})), "notes": dict(st.get("notes", {})),
                   "ss_claimed": list(st.get("ss_claimed", [])), "trash": list(st.get("trash", [])),
                   "refetch": dict(st.get("refetch", {})), "cd_meta": dict(st.get("cd_meta", {})),
                   "cd_created": dict(st.get("cd_created", {})), "convo_tries": dict(st.get("convo_tries", {})),
                   "route": dict(st.get("route", {}))}
        r.first = "last_uid" not in st
        self.now = self.now or datetime.now(W.TZ)
        sst = (self.klasso_state or W.klasso_state_real)()
        grace_s = float(self.conf.get("klasso", {}).get("grace_min", W.KLASSO_GRACE_MIN)) * 60
        r.lg_open = self.ledger or L.memory_ledger()
        r.klasso = KlassoGate(W, r.state, sst, self.now.timestamp(), grace_s, r.lg_open)
        return {"rc": 0}

    def expect(self, s: FlowState) -> FlowState:
        self.W.check_expect(self.conf, self.r.state, self.now, lambda t, b, rid: self.push(t, b, rid).get("alex"))
        return {}

    def deferred(self, s: FlowState) -> FlowState:
        """Resend calendar additions + Klasso mails waiting for klasso-watch (gmail-defer graph); delete copied images only after persisting."""
        W, r = self.W, self.r
        r.defer_left = W.flush_notes(r.state, self.push) + W.resolve_deferred(
            r.state, r.klasso, self.push, self.cal_write, save=self.commit, today=self.now.date(), cal_diff=self.cal_diff,
            conf=self.conf, ledger=r.lg_open, claims=self.claims)
        self.commit()
        W.empty_trash(r.state)
        return {}

    def connect_node(self, s: FlowState) -> FlowState:
        W, r = self.W, self.r
        try:
            r.c = self.connect()
            r.uv, r.nxt = W.IM.select_inbox(r.c)
        except W.IM.MailError as e:
            r.err = e
            return {"go": "login" if e.kind == "login" else "fail"}
        return {"go": "ok"}

    def login_fail(self, s: FlowState) -> FlowState:
        r = self.r
        if not r.state["login_alerted"]:
            st = self.alert_push("Gmail 监看登录失效", "Gmail 应用专用密码被拒(可能改了密码或删了应用密码)。重新生成后在 server 存回:\n"
                                 "bin/gideon secret put gmail.app_password --from-file <600 权限的文件>\n(Gideon 只读这个邮箱,不会发信。)",
                                 "gmail-alert-login")
            print(f"login-expired alert: {st}")
            if st in ("succeeded", "unknown"):
                r.state["login_alerted"] = True
        self.commit()
        return {"rc": 1}

    def fetch_fail(self, s: FlowState) -> FlowState:
        W, r = self.W, self.r
        r.state["fails"] += 1
        print(f"Gmail read failed (round {r.state['fails']} in a row): {r.err}")
        if r.state["fails"] >= W.FAIL_ALERT_AFTER and r.state["alerted"].get("fetch") != self.today.isoformat():
            st = self.alert_push("Gmail 监看连续读不到", f"已连续 {r.state['fails']} 轮连不上 Gmail IMAP:{str(r.err)[:100]}",
                                 f"gmail-alert-fetch-{self.today.isoformat()}")
            if st in ("succeeded", "unknown"):
                r.state["alerted"]["fetch"] = self.today.isoformat()
        self.commit()
        return {"rc": 1}

    def list_uids(self, s: FlowState) -> FlowState:
        """First run only builds the baseline; on a UIDVALIDITY change backfill by date (dedup by Message-ID); include ones read but unfinished last round (refetch)."""
        W, r, state, now = self.W, self.r, self.r.state, self.now
        state["fails"], state["login_alerted"] = 0, False
        r.backfill_after = state["last_ok_ts"]               # on a UIDVALIDITY change only backfill mails received after this
        state["last_ok_ts"] = now.timestamp()
        r.backfill = False
        if r.first:                                          # baseline: record the current max UID, no push
            state.update(uidvalidity=r.uv, last_uid=r.nxt - 1)
            print(f"first run, baseline built (UID≤{r.nxt - 1}), no push")
            self.commit()
            return {"go": "baseline"}
        if state["uidvalidity"] != r.uv:
            since = (now - timedelta(days=int(self.conf.get("limits", {}).get("baseline_days", 3)))).strftime("%d-%b-%Y")
            print(f"UIDVALIDITY changed ({state['uidvalidity']}→{r.uv}), backfilling SINCE {since}")
            uids = W.IM.uids_since(r.c, since)
            state["uidvalidity"], r.backfill, state["refetch"] = r.uv, True, {}
        else:
            uids = W.IM.uids_after(r.c, state["last_uid"])
        r.uids = sorted(set(uids) | {int(k) for k in state["refetch"]})
        r.queue = list(r.uids)
        r.limit = int(self.conf.get("limits", {}).get("max_per_run", 6))
        r.handled, r.broken = 0, False
        return {"go": "scan", "rc": 1 if r.defer_left else 0}

    def next_uid(self, s: FlowState) -> FlowState:
        r = self.r
        if not r.queue:
            return {"go": "done"}
        r.uid = r.queue.pop(0)
        return {"go": "more"}

    def _advance(self, uid: int, seen_mid: str = "") -> None:
        state = self.r.state
        if seen_mid:
            state["seen"].append(seen_mid)
        state["refetch"].pop(str(uid), None)
        state["last_uid"] = max(state["last_uid"], uid)

    def head(self, s: FlowState) -> FlowState:
        """Read headers: left the inbox (gone) / all-empty headers not pushed; old mails in backfill mode and seen ones skipped; stop at this round's cap (rest next round)."""
        W, r, state, uid = self.W, self.r, self.r.state, self.r.uid
        h = W.IM.fetch_headers(r.c, uid)
        if h["gone"] and str(uid) in state["refetch"]:      # headers read last round, archived before finishing: use the saved headers, re-read the body from All Mail
            h = {**state["refetch"][str(uid)], "uid": uid, "gone": False}
        if h["gone"] or W.IM.headers_blank(h):
            print(f"UID {uid}: gone — {'no longer in the inbox at fetch time (archived / deleted), not pushed' if h['gone'] else 'all headers empty (no From / Subject / Date / Message-ID / Received), not pushed'}")
            self._advance(uid)
            self.commit()
            return {"go": "skip"}
        mid = h["message_id"] or f"uid-{r.uv}-{uid}"
        h["message_id"] = mid
        if r.backfill and W._ts(h["date"]) < r.backfill_after - 3600:   # backfill mode: old mails in the baseline aren't new mail
            return {"go": "skip"}
        if mid in state["seen"]:
            self._advance(uid)
            return {"go": "skip"}
        if r.handled >= r.limit:
            r.broken = True
            return {"go": "stop"}
        r.handled += 1
        r.h = h
        return {"go": "body"}

    def body(self, s: FlowState) -> FlowState:
        W, r, state, uid, h = self.W, self.r, self.r.state, self.r.uid, self.r.h
        try:
            r.body = W.IM.fetch_body_any(r.c, uid, h)        # archived after headers were read: re-read the original from All Mail
        except W.IM.MailError as e:                          # a failed re-read ≠ the mail is gone: don't advance UID, same mail again next round
            print(f"UID {uid}:retry —— {e}")
            state["refetch"][str(uid)] = h
            self.commit()
            r.broken = True
            return {"go": "stop", "rc": 1}
        if r.body["gone"]:
            print(f"UID {uid}: gone — {h['subject'][:40]} (not in the inbox when reading the body, not in All Mail either), not pushed")
            self._advance(uid, h["message_id"])
            self.commit()
            return {"go": "skip"}
        return {"go": "mail"}

    def mail(self, s: FlowState) -> FlowState:
        """One mail (gmail-mail graph); advance UID when done, retry / partial stop at this mail (redo next round, partial only sends to those missed)."""
        from gideon.msgentry import ledger as L
        W, r, state, uid, h = self.W, self.r, self.r.state, self.r.uid, self.r.h
        mid = h["message_id"]
        try:
            res, note = W.handle_one(h, r.body, self.conf, state, self.today, c=r.c, classify=self.classify, web=self.web,
                                     push=self.push, cal_write=self.cal_write, invest=self.invest, klasso=r.klasso,
                                     now_ts=self.now.timestamp(), defer_dir=self.state_path.parent / "defer", family_cal=self.family_cal,
                                     cal_lookup=self.cal_lookup, convo=self.convo, cal_diff=self.cal_diff,
                                     convo_branch=self.convo_branch, ledger=r.lg_open, claims=self.claims, save=self.commit)
            print(f"UID {uid}:{res} —— {note}")
        except L.LedgerBusy as e:                            # processing records lock unavailable (check / bookkeeping): stop here, redo next round (pushed ones continue as dup)
            res = "retry"
            print(f"UID {uid}: retry — processing records busy: {e}")
        if res != "retry" and W.convo_contact(h, self.convo):   # teacher's mail seen via Gmail: the chat-calendar timed round needn't wait for it
            try:
                with r.lg_open() as lg:
                    if not lg.status(f"gmail.msg:{mid}"):
                        lg.mark(f"gmail.msg:{mid}", "seen", by="gmail-watch")
            except L.LedgerBusy as e:                        # this mail is done: only the "seen via Gmail" mark is missing (timed round waits longer), don't downgrade to retry
                print(f"UID {uid}: processing records busy, Gmail seen mark not recorded: {e}")
        if res in ("pushed", "skipped_ad", "skipped_self", "skipped_mute", "skipped_routine", "skipped_klasso", "skipped_convo", "deferred"):
            self._advance(uid, mid)
            self.commit()
            return {"go": "next"}
        state["refetch"][str(uid)] = h                       # even if archived before next round, the headers allow re-reading from All Mail
        self.commit()
        r.broken = True
        return {"go": "stop", "rc": 1}

    def finish(self, s: FlowState) -> FlowState:
        r, state = self.r, self.r.state
        if not r.broken and r.uids:
            state["last_uid"] = max(state["last_uid"], max(r.uids))
        self.commit()
        return {"rc": 1 if state["notes"] else s.get("rc", 0)}   # calendar addition not yet sent (including new ones this round): exit code 1

    def after_connect(self, s: FlowState) -> str:
        return s["go"]

    def after_list(self, s: FlowState) -> str:
        return s["go"]

    def after_next(self, s: FlowState) -> str:
        return s["go"]

    def after_head(self, s: FlowState) -> str:
        return s["go"]

    def after_body(self, s: FlowState) -> str:
        return s["go"]

    def after_mail(self, s: FlowState) -> str:
        return s["go"]

    def build(self):
        nodes = {"load": self.load, "expect": self.expect, "deferred": self.deferred, "connect": self.connect_node,
                 "login_fail": self.login_fail, "fetch_fail": self.fetch_fail, "list_uids": self.list_uids, "next_uid": self.next_uid,
                 "head": self.head, "body": self.body, "mail": self.mail, "finish": self.finish}
        return GR.build(FlowState, nodes, entry="load", name=ROUND,
                        edges=[("load", "expect"), ("expect", "deferred"), ("deferred", "connect"), ("login_fail", GR.END),
                               ("fetch_fail", GR.END), ("finish", GR.END)],
                        branches={
                            "connect": (self.after_connect, {"ok": "list_uids", "login": "login_fail", "fail": "fetch_fail"}),
                            "list_uids": (self.after_list, {"baseline": GR.END, "scan": "next_uid"}),
                            "next_uid": (self.after_next, {"more": "head", "done": "finish"}),
                            "head": (self.after_head, {"skip": "next_uid", "stop": "finish", "body": "body"}),
                            "body": (self.after_body, {"stop": "finish", "skip": "next_uid", "mail": "mail"}),
                            "mail": (self.after_mail, {"next": "next_uid", "stop": "finish"}),
                        })


def run_round(W, **kw) -> int:
    """Run one round (called by the thin shell watch.run). IMAP is logged out however it ends."""
    flow = RoundFlow(W, **kw)
    try:
        final = flow.build().invoke({}, {"recursion_limit": ROUND_LIMIT})
    finally:
        flow.logout()
    return int(final.get("rc", 0))


# ================================================================ cross-source check of Klasso notification mails (shared per round)

class KlassoGate:
    """klasso(sent_ts, ids) → handled / pending / down; also the fallback note, claiming evidence, per-record check, fallback bookkeeping."""

    def __init__(self, W, state: dict, sst: dict, now_ts: float, grace_s: float, lg_open):
        self.W, self.state, self.sst, self.now_ts, self.grace_s, self.lg_open = W, state, sst, now_ts, grace_s, lg_open

    def __call__(self, sent_ts: float, ids=()) -> str:
        return self.W.klasso_verdict(sent_ts, self.sst, self.now_ts, self.grace_s, ids, self.state["ss_claimed"])

    def note(self, sent_ts: float, ids=()) -> str:          # which note on the fallback push: check msg_seen, only say "not caught" when really not caught
        return self.W.fallback_note(sent_ts, self.sst, ids)

    def claim(self, sent_ts: float, ids=()) -> None:        # claim only when the mail's processing really ends: one Klasso message covers one mail
        W = self.W                                          # no evidence ("" — claim / record-recognised path) is not recorded: don't push real evidence out of the 500 cap
        ev = [W.klasso_evidence(i, sent_ts, self.sst, self.state["ss_claimed"]) for i in ids]
        self.state["ss_claimed"] = (self.state["ss_claimed"] + [e for e in ev if e])[-500:]

    def seen_mail(self, text: str, ids=(), at: float | None = None) -> bool:
        """Every message and update in the mail was pushed by klasso-watch (processing records) → same one (criterion watch.mail_seen)."""
        with self.lg_open() as lg:
            hit = self.W.mail_seen(lg, text, ids, at)
        if hit:
            print(f"Klasso notification mail: processing records show every message / update was pushed by klasso-watch ({hit[:40]}), recognised from records")
        return bool(hit)

    def fallback(self, text: str, ref: str = "", at: float | None = None) -> None:   # mail fallback pushed: record the body in the processing records
        from gideon.msgentry import ledger as L
        try:
            with self.lg_open() as lg:                       # at = mail time: klasso-watch checks by the message's send time
                lg.add_body(text, by="gmail-fallback", ref=ref, at=at)
        except L.LedgerBusy as e:                            # already pushed (entry graph recorded it): only a body snippet missing, don't abort the round
            print(f"processing records busy, fallback body snippet not recorded (klasso-watch can only check by entry graph records): {e}")
