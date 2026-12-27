# -*- coding: utf-8 -*-
"""One exs-watch round split into the entry graph's source subgraph (exs_flow.ExsFlow) + pushes via the family message entry graph + identical whole text across sources.
Replay: a school notice pasted verbatim into a Klasso thread (a Criminal Record Check notice: Klasso 9 minutes earlier, exactly equal after normalising) → pushed once;
the reverse, EXS first and Klasso later, is also once. Also: a failed push gets a new request_id, the summary date is not backfilled,
and on the EXS side links are unwrapped and personal links stay out of the group. Fake fetch / summary / push / clock throughout, no network. Red conditions are in each comment."""
from __future__ import annotations

import importlib.util
import json
from datetime import date
from pathlib import Path

import pytest

from gideon.adapters import flowgraph as GR
from gideon.msgentry import ledger as L
from services.exs_watch import exs_flow as RF
from services.klasso_watch import test_api as SA

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("exs_watch_flowtest", HERE / "watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)

ROOT = HERE.parents[1]
DOC = ROOT / "docs" / "design" / "exs-watch-flow.md"
TODAY = date(2026, 10, 31)
T0 = SA.NOW.timestamp()

CRC = ("Dear EXS Families, as part of our commitment to student safety, all parents who volunteer on field trips or in classrooms "
       "must complete a new Criminal Record Check this school year. Please submit your completed form to the school office by "
       "October 30. Volunteers without a current check will not be able to attend upcoming field trips. Thank you for your support.")
SIGNOFF = "If you have any questions or concerns please don't hesitate to contact me. Many blessings Ms Morgan"


def ann(i, body=f"<p>{CRC}</p>", atts=(), subject="Important Update Regarding Parent Criminal Record Checks"):
    return {"id": i, "subject": subject, "body": body, "attachments": list(atts), "author": "EXS Office",
            "published": "2026-10-31T10:00:00-07:00", "tags": []}


class Exs:
    """A fake set of exs-watch dependencies; push mimics the executor: the same request_id only replays the previous result (the root of the stuck failed push)."""

    def __init__(self, tmp_path, items, ledger, now=T0, push_status=None):
        self.state = tmp_path / "exs-seen.json"
        self.items, self.ledger, self.now = items, ledger, now
        self.pushes: list = []
        self.alerts: list = []
        self.receipts: dict = {}
        self.push_status = push_status or (lambda rid: "succeeded")
        self.summary = {"title": "家长无犯罪记录核查", "summary": "所有志愿家长要在 10 月 30 日前交新的无犯罪记录核查表", "todo": ["交表"],
                        "deadline": "2026-10-30", "calendar": ""}

    def push(self, title, body, rid, images=(), skip=()):
        out = {}
        for a in W.ACTORS:
            if a in skip:
                continue
            k = f"{rid}:{a}"
            if k not in self.receipts:                  # executor: only a new request_id really sends
                self.receipts[k] = self.push_status(k)
                self.pushes.append((title, body, k))
            out[a] = self.receipts[k]
        return out

    def alert_push(self, title, body, rid):
        self.alerts.append((title, rid))
        return "succeeded"

    def summarize(self, item, att, today):
        return dict(self.summary)

    def run(self, **kw):
        return W.run(fetch=lambda: self.items, summarize=self.summarize, push=self.push, alert_push=self.alert_push,
                     state_path=self.state, today=TODAY, sleep=lambda s: None, ledger=self.ledger, now=lambda: self.now,
                     gather=kw.pop("gather", lambda it, d: {"text": W.html_to_text(it["body"])[0], "pdfs": [], "images": [], "skipped": 0}),
                     **kw)

    def baseline(self):
        items, self.items = self.items, [ann("old", "<p>old</p>")]
        assert self.run() == 0 and self.pushes == []
        self.items = items


def ledger_at(path, t):
    return lambda: L.open_ledger(path, now=t)


def klasso_round(tmp_path, lg, text):
    """Run klasso-watch for real, three rounds (baseline → old message → new message text); return how many it pushed."""
    e = SA.Env(tmp_path)
    msg = SA.gmsg("msg.CRC", text, "2026-10-31T01:00:00.100")
    for convs in ([SA.conv("A", None)], [SA.conv("B", [SA.OLD])], [SA.conv("C", [SA.OLD, msg])]):
        SA._run_with_ledger(e, convs, lg)
    return e


# ---------------------------------------------------------------- replay: same notice on EXS + Klasso pushes once

def test_replay_klasso_first_then_exs_same_announcement_one_push(tmp_path):
    # Red if: exs-watch does not look up the whole text Klasso already pushed in the ledger (or klasso-watch records no excerpt) → one school notice pushed by Klasso, then again by EXS next day
    led = tmp_path / "ledger.json"
    e = klasso_round(tmp_path, ledger_at(led, T0), CRC)
    assert len(e.pushed) == 1
    r = Exs(tmp_path, [ann("old", "<p>old</p>"), ann("crc")], ledger_at(led, T0 + 22 * 3600), now=T0 + 22 * 3600)
    r.baseline()
    assert r.run() == 0 and r.pushes == []
    assert "crc" in json.loads(r.state.read_text())["seen"]
    with ledger_at(led, T0 + 22 * 3600)() as lg:
        assert lg.item("exs.item:crc") == {**lg.item("exs.item:crc"), "status": "seen", "by": "exs-watch", "same_as": "klasso"}
    assert r.run() == 0 and r.pushes == []           # no push on rerun either


def test_control_without_shared_ledger_pushes_two(tmp_path):
    # control: the two not sharing a ledger = before the change, one notice pushed twice (proves the single push above is the ledger's doing)
    e = klasso_round(tmp_path, ledger_at(tmp_path / "a.json", T0), CRC)
    r = Exs(tmp_path, [ann("old", "<p>old</p>"), ann("crc")], ledger_at(tmp_path / "b.json", T0), now=T0)
    r.baseline()
    assert r.run() == 0 and len(e.pushed) + len(r.pushes) == 2


def test_replay_exs_first_then_klasso_same_text_one_push(tmp_path):
    # Red if: after EXS pushes, the body is not recorded in the ledger (by=exs), or klasso-watch does not check EXS text before pushing → the teacher later pasting it into Klasso pushes again
    led = tmp_path / "ledger.json"
    r = Exs(tmp_path, [ann("old", "<p>old</p>"), ann("crc")], ledger_at(led, T0 - 3 * 86400), now=T0 - 3 * 86400)
    r.baseline()
    assert r.run() == 0 and len(r.pushes) == 1
    e = klasso_round(tmp_path, ledger_at(led, T0), CRC)
    assert e.pushed == []


@pytest.mark.parametrize("klasso_text", [
    CRC[:140] + " Our class will also share photos from the pumpkin patch trip next week, so please check the feed often.",   # partial paste + the teacher's own words
    "Reminder from me: " + SIGNOFF,                                                                                       # signature boilerplate
])
def test_partial_paste_or_boilerplate_is_another_matter(tmp_path, klasso_text):
    # Red if: matching by excerpt / longest common substring → the teacher quoting one paragraph, or merely the same signature, swallows this EXS announcement (missed push)
    led = tmp_path / "ledger.json"
    klasso_round(tmp_path, ledger_at(led, T0), klasso_text)
    r = Exs(tmp_path, [ann("old", "<p>old</p>"), ann("crc", f"<p>{CRC}</p><p>{SIGNOFF}</p>")], ledger_at(led, T0), now=T0)
    r.baseline()
    assert r.run() == 0 and len(r.pushes) == 1


def test_announcement_with_attachment_or_image_not_compared(tmp_path):
    # Red if: an announcement with PDF / images is "covered" by the text-only Klasso one (the deadline in the PDF / the images are lost)
    led = tmp_path / "ledger.json"
    klasso_round(tmp_path, ledger_at(led, T0), CRC)
    for i, a in enumerate((ann("p", atts=[{"name": "form.pdf", "url": "https://files.portal.example/f.pdf"}]),
                           ann("g", body=f'<p>{CRC}</p><img src="https://files.portal.example/a.png">'))):
        d = tmp_path / str(i)
        d.mkdir()
        r = Exs(d, [ann("old", "<p>old</p>"), a], ledger_at(led, T0), now=T0)
        r.baseline()
        assert r.run() == 0 and len(r.pushes) == 1


def test_same_text_outside_window_is_pushed(tmp_path):
    # Red if: cross-source identical text has no time limit → the same notice as last year (sent yearly) is swallowed this year
    led = tmp_path / "ledger.json"
    klasso_round(tmp_path, ledger_at(led, T0), CRC)
    later = T0 + L.CROSS_S + 3600
    r = Exs(tmp_path, [ann("old", "<p>old</p>"), ann("crc")], ledger_at(led, later), now=later)
    r.baseline()
    assert r.run() == 0 and len(r.pushes) == 1


def test_same_text_rule():
    # Red if: SAME_RATIO / SAME_MIN loosened to substring-is-same (a long newsletter containing one reminder) or tightened to verbatim equality (mail wrapper not recognised)
    n = L.norm(CRC)
    assert L.same_text(n, n) and L.same_text(n, L.norm("Klasso: Ms. Morgan: " + CRC))
    assert not L.same_text(L.norm(CRC[:150]), n)                 # only a paragraph
    assert not L.same_text(L.norm(SIGNOFF), L.norm(SIGNOFF))     # too short
    assert not L.same_text(n, L.norm(CRC.replace("October 30", "November 6")))
    long = L.norm(CRC * 25)                                      # a long newsletter over BODY_CAP: only the start can be compared, ⛔ not accepted
    assert len(long) > L.BODY_CAP and not L.same_text(long, long[:L.BODY_CAP]) and not L.same_text(long, long)


# ---------------------------------------------------------------- entry graph: push, re-push, no re-push after a crash

def test_push_goes_through_entry_graph_and_records_pushed(tmp_path):
    # Red if: exs-watch pushes around the entry graph (no exs.item key / body excerpt in the ledger, other sources cannot recognise it)
    led = tmp_path / "ledger.json"
    r = Exs(tmp_path, [ann("old", "<p>old</p>"), ann("crc")], ledger_at(led, T0), now=T0)
    r.baseline()
    assert r.run() == 0 and len(r.pushes) == 1
    with ledger_at(led, T0)() as lg:
        assert lg.status("exs.item:crc") == "pushed" and lg.item("exs.item:crc")["by"] == "exs-watch"
        assert lg.same_hit(CRC, by="exs", at=T0)


def test_failed_push_retried_with_new_request_id_unknown_not_retried(tmp_path):
    # Red if: after a failed push the next round reuses the request_id, the executor only replays failed and it never goes out; or unknown is re-pushed too
    led = tmp_path / "ledger.json"
    fails = {"n": 1}

    def status(k):
        if fails["n"]:
            fails["n"] -= 1
            return "failed"
        return "succeeded"
    r = Exs(tmp_path, [ann("old", "<p>old</p>"), ann("crc")], ledger_at(led, T0), now=T0, push_status=status)
    r.baseline()
    assert r.run() == 1 and "crc" not in json.loads(r.state.read_text())["seen"]
    assert r.run() == 0
    rids = [k for _, _, k in r.pushes]
    assert rids == ["exs-crc:group", "exs-crc~1:group"] and r.pushes[0][:2] == r.pushes[1][:2]   # new id, the same item pushed again unchanged
    st = json.loads(r.state.read_text())
    assert "crc" in st["seen"] and st["tries"] == {}

    d = tmp_path / "u"
    d.mkdir()
    u = Exs(d, [ann("old", "<p>old</p>"), ann("x")], ledger_at(d / "l.json", T0), now=T0, push_status=lambda k: "unknown")
    u.baseline()
    assert u.run() == 0 and u.run() == 0 and len(u.pushes) == 1


def test_unknown_push_is_not_proof_for_klasso(tmp_path):
    # Red if: an EXS push with unknown outcome records the by=exs excerpt too → klasso-watch swallows the identical one, and neither may have arrived
    led = tmp_path / "ledger.json"
    r = Exs(tmp_path, [ann("old", "<p>old</p>"), ann("crc")], ledger_at(led, T0 - 3600), now=T0 - 3600, push_status=lambda k: "unknown")
    r.baseline()
    assert r.run() == 0 and len(r.pushes) == 1 and "crc" in json.loads(r.state.read_text())["seen"]
    e = klasso_round(tmp_path, ledger_at(led, T0), CRC)
    assert len(e.pushed) == 1


def test_forget_clears_ledger_key_so_rerun_pushes(tmp_path, monkeypatch):
    # Red if: --forget deletes only seen, the exs.item key stays in the ledger → the rerun of the entry graph says dup and the acceptance replay cannot push
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    led = L.default_path()
    led.parent.mkdir(parents=True)
    st = W.default_state_path()
    st.parent.mkdir(parents=True)
    r = Exs(tmp_path, [ann("old", "<p>old</p>"), ann("crc")], lambda: L.open_ledger(led, now=T0), now=T0)
    r.state = st
    r.baseline()
    assert r.run() == 0 and len(r.pushes) == 1
    assert W.main(["--forget", "crc"]) == 0
    assert r.run() == 0 and len(r.pushes) == 2           # the executor receipt remains (same id only replays): a replay needs a new request_id to really resend
    assert r.pushes[1][2].startswith("exs-crc~r") and "crc" in json.loads(st.read_text())["seen"]
    with L.open_ledger(led, now=T0) as lg:
        assert lg.status("exs.item:crc") == "pushed"


def test_forget_by_short_prefix_clears_everything(tmp_path):
    # Red if: with the 8-char id from the log only seen and the ledger are cleared, sent / tries are keyed by full id and stay, so the rerun uses the old id / old skip list
    st = tmp_path / "seen.json"
    full = "27307f3d-7c44-4a1b-9c2e-000000000001"
    W.save_state(st, {"seen": [full, "other"], "sent": {full: []}, "tries": {full: 2}, "fails": 0, "alerted": {}})
    lg = L.memory_ledger(now=T0)
    with lg() as led:
        led.mark(f"exs.item:{full}", "pushed", by="exs-watch")
        led.put_part(led.find([f"exs.item:{full}"]), "msg@exs-watch#x", {"title": "t"})
    assert W.forget(st, full[:8], ledger=lg, now=lambda: 1234) == 0
    s = json.loads(st.read_text())
    assert s["seen"] == ["other"] and s["sent"] == {} and s["tries"] == {} and s["replay"] == {full: "1234"}
    with lg() as led:
        assert led.status(f"exs.item:{full}") == "" and led.d["matters"] == {}      # items without keys are deleted too


def test_ledger_busy_after_confirmed_push_still_records_proof(tmp_path, monkeypatch):
    # Red if: pushed, but the ledger was busy at bookkeeping → the delivered body excerpt is not recorded and klasso-watch pushes the same text again
    from gideon.msgentry import flow as MF
    led = tmp_path / "ledger.json"
    r = Exs(tmp_path, [ann("old", "<p>old</p>"), ann("crc")], ledger_at(led, T0 - 3600), now=T0 - 3600)
    r.baseline()
    real = MF.run

    def busy_after_push(item, **kw):
        kw["push"]("t", "b")
        raise L.LedgerBusy("x")
    monkeypatch.setattr(MF, "run", busy_after_push)
    assert r.run() == 0 and "crc" in json.loads(r.state.read_text())["seen"]
    monkeypatch.setattr(MF, "run", real)
    e = klasso_round(tmp_path, ledger_at(led, T0), CRC)
    assert e.pushed == []


def test_crash_after_push_before_seen_not_repushed(tmp_path, monkeypatch):
    # Red if: pushed, crashed before writing seen.json, and the next round's entry graph does not say dup → one announcement pushed twice
    led = tmp_path / "ledger.json"
    r = Exs(tmp_path, [ann("old", "<p>old</p>"), ann("crc")], ledger_at(led, T0), now=T0)
    r.baseline()
    real = W.save_state

    def boom(path, st):
        if "crc" in st.get("seen", []):
            raise OSError("disk full")
        real(path, st)
    monkeypatch.setattr(W, "save_state", boom)
    with pytest.raises(OSError):
        r.run()
    monkeypatch.setattr(W, "save_state", real)
    r.receipts.clear()                               # another executor cannot rely on request_id replay either: the entry graph itself must know it was pushed
    assert r.run() == 0 and len(r.pushes) == 1 and "crc" in json.loads(r.state.read_text())["seen"]


# ---------------------------------------------------------------- side fixes

def test_summary_only_date_is_deadline_not_event_day(tmp_path):
    # Red if: when the suggestion line has no date, the only date in the summary ("hand the slip in by Dec 2", a deadline) is taken as the event date, and a same-named entry that day deletes the suggestion
    trip = {"summary": "Mia 校外活动 Field trip", "start": "2026-12-02T09:00:00-08:00", "end": "2026-12-02T14:00:00-08:00",
            "all_day": False, "location": "", "uid": "u-trip", "recurrence_id": ""}
    s = {"summary": "校外活动日期待定,12 月 2 日前交回条", "deadline": "", "calendar": "9:00 Mia 校外活动 Field trip"}

    def look(d):
        return [trip] if d == date(2026, 12, 2) else []
    assert W.SW.drop_known_cal(s, TODAY, look, deadline_is_day=False)["calendar"] == s["calendar"]
    assert W.SW.drop_known_cal(s, TODAY, look)["calendar"] == ""                        # klasso behaviour still backfills (control)


def test_links_unwrapped_and_private_link_not_sent_to_group(tmp_path):
    # Red if: the sign-up link is left to the model to copy (omitted / tracking string copied); a personal link with a token is posted to the EXS group
    track = "https://awstrack.me/L0/https:%2F%2Fforms.example.org%2Fcrc-signup/1/abc/def"
    priv = "https://pay.example.org/invoice/7f3a9c2b1d4e5f60718293a4b5c6d7e8?token=a8f7d6c5b4a39281"
    body = f'<p>{CRC}</p><p><a href="{track}">Sign up here</a></p><p><a href="{priv}">Pay your invoice</a></p>'
    r = Exs(tmp_path, [ann("old", "<p>old</p>"), ann("crc", body)], ledger_at(tmp_path / "l.json", T0), now=T0)
    r.summary = {**r.summary, "todo": ["点链接报名"], "links": [priv]}
    r.baseline()
    assert r.run() == 0
    text = r.pushes[0][1]
    assert "https://forms.example.org/crc-signup" in text and "awstrack" not in text
    assert "invoice" not in text and "token" not in text and "个人凭据的链接没发群" in text
    t, _ = W.html_to_text(body)
    assert "https://forms.example.org/crc-signup" in t and "awstrack" not in t
    assert "(个人链接)" in W.build_prompt(ann("x", body), {"text": t, "pdfs": []}, TODAY, 0)


# ---------------------------------------------------------------- graph: every conditional edge, manual flowchart, thin shell

def _walk(r, **kw):
    f = RF.ExsFlow(W._Here(), fetch=lambda: r.items, summarize=kw.get("summarize", r.summarize), push=r.push, alert_push=r.alert_push,
                   state_path=r.state, today=TODAY, sleep=lambda s: None, ledger=r.ledger, now=lambda: r.now,
                   gather=lambda it, d: {"text": "t", "pdfs": [], "images": [], "skipped": 0})
    if "fetch" in kw:
        f.fetch = kw["fetch"]
    try:
        return GR.trace(f.build(), {}, {"recursion_limit": RF.RECURSION})
    finally:
        f.cleanup()


def test_every_conditional_edge_walked(tmp_path):
    # Red if: a conditional edge changed (or added) with no replay walking it; or a scenario's path changed
    led = tmp_path / "ledger.json"
    klasso_round(tmp_path, ledger_at(led, T0), CRC)
    r = Exs(tmp_path, [ann("old", "<p>old</p>")], ledger_at(led, T0), now=T0)
    paths = []
    _, p = _walk(r)
    assert p == ["load", "fetch", "scan", "baseline"]
    paths.append(p)
    _, p = _walk(r)
    assert p[-1] == "idle"
    paths.append(p)
    r.items = [ann("old", "<p>old</p>"), ann("crc"), ann("new", "<p>Hot lunch order closes Friday.</p>")]
    _, p = _walk(r, summarize=lambda it, att, today: None if it["id"] == "new" else r.summarize(it, att, today))
    assert p[3:] == ["next_item", "same", "skip_same", "next_item", "same", "gather", "summarize", "item_failed", "next_item", "finish"]
    paths.append(p)
    final, p = _walk(r)
    assert p[3:] == ["next_item", "same", "gather", "summarize", "family", "known", "links", "compose", "entry", "record",
                     "next_item", "finish"] and final["rc"] == 0
    paths.append(p)

    def bad():
        raise W.FetchError("x", "login")
    final, p = _walk(r, fetch=bad)
    assert p[-1] == "fetch_failed" and final["rc"] == 1
    paths.append(p)
    app = RF.ExsFlow(W._Here(), fetch=None, summarize=None, push=None, alert_push=None, state_path=tmp_path / "x", today=TODAY).build()
    assert GR.missing_edges(app, paths) == []


def test_flowchart_in_design_doc(tmp_path):
    # Red if: the graph (nodes / edges) changed and the mermaid block in the manual did not
    app = RF.ExsFlow(W._Here(), fetch=None, summarize=None, push=None, alert_push=None, state_path=tmp_path / "x", today=TODAY).build()
    assert GR.doc_problem(app, DOC, "exs-watch") is None


def test_watch_run_is_thin_shell_over_graph():
    # Red if: someone stuffs the flow back into watch.run (monolith again), or it no longer runs through the graph
    import inspect
    src = inspect.getsource(W.run)
    assert "RF.run_round" in src and len(src.splitlines()) < 20


def test_dry_run_main_uses_ledger_snapshot(monkeypatch, tmp_path):
    # Red if: a dev / dispatch session dry-run also writes the real ledger (the next production round treats unsent items as sent and skips them)
    from gideon.core.executor import DISPATCH_SESSION_ENV
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    monkeypatch.setenv(DISPATCH_SESSION_ENV, "s1")
    seen = {}
    monkeypatch.setattr(W, "run", lambda **kw: seen.update(kw) or 0)
    assert W.main(["--force"]) == 0
    assert seen["ledger"] is not L.open_ledger
