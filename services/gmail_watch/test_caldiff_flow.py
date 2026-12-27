# -*- coding: utf-8 -*-
"""Schedule comparison graph gmail-caldiff: one test per conditional edge, full-graph path coverage (missing_edges == []), flowchart checked against the manual,
course providers' mail goes to the course-change subgraph (lessons it handles leave the confirm card, the rest still get cards), old proposal store counts as sent (no resend on a rule change)."""
from __future__ import annotations

import contextlib
from datetime import date
from pathlib import Path

import pytest

from gideon.adapters import flowgraph as FG
from services.gmail_watch import caldiff_cards as CC
from services.gmail_watch import caldiff_flow as CF
from services.gmail_watch.test_caldiff import JAMIE_BODY, JAMIE_HEADER, PIANO_UID, _piano_ev, _reader

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2026, 12, 1)
EMS = {"key": "ems-piano", "label": "钢琴(EMS)", "org": ["Example Music School", "Jamie Hart"], "keywords": ["钢琴", "piano"]}
EVENTS = [_piano_ev("2026-12-19", "2026-12-20 00:15:00+00:00"), _piano_ev("2026-12-26", "2026-12-27 00:15:00+00:00")]
RANGE = {"kind": "cancel_range", "series_id": "S1", "target_summary": "钢琴课", "date_from": "2026-12-19", "date_to": "2027-01-01",
         "quote": "winter break at the music school runs from Saturday, December 19th, to Friday, January 1st", "confidence": "high"}
RECITAL = {"kind": "add", "title": "Winter Music Gala 演出", "date": "2026-12-06", "new_start": "15:45",
           "quote": "Our winter recital is this Sunday, December 6th, starting at 3:45 PM", "confidence": "high"}


@pytest.fixture(autouse=True)
def _mem(monkeypatch):
    cp = FG.memory_checkpointer()
    monkeypatch.setattr(CC, "CHECKPOINTS", lambda flow: contextlib.nullcontext(cp))


def deps(*, changes=(RANGE, RECITAL), questions=(), extract=None, read=None, course=None, courses=(EMS,), cards=None,
         existing=None, legacy=False, start=None):
    cards = cards if cards is not None else []
    hooks = CC.CardHooks(sender=lambda c, k: cards.append(c) or "om_1")
    return CF.Deps(read_events=read or _reader(EVENTS)[0],
                   extract=extract or (lambda p: {"has_schedule_change": True, "topic": "钢琴", "summary": "s",
                                                  "changes": list(changes), "questions": list(questions)}),
                   start_card=start or (lambda prop: CC.start(hooks, prop)), existing=existing or CC.existing,
                   legacy_seen=lambda pid: legacy, course=course, courses=list(courses), conf={})


def go(d, h=JAMIE_HEADER, **kw):
    return FG.trace(CF.CalDiffFlow(d).build(), {"h": dict(h), "body": dict(JAMIE_BODY), "child_sender": True, "today": TODAY.isoformat(),
                                                "now_ts": 1000.0, "known": {}, "already_created": [], "dry_run": False, **kw})


# ---------------------------------------------------------------- each conditional edge

def test_each_branch_label():
    # Red if: any route changes destination / label (changing one edge turns one test red)
    app = CF.CalDiffFlow(deps()).build()
    E = FG.END
    cases = [("screen", {"status": "skip"}, E), ("screen", {"status": ""}, "lookup"),
             ("lookup", {"status": "sent"}, E), ("lookup", {"status": "unknown"}, E),
             ("lookup", {"status": "retry"}, E), ("lookup", {"status": ""}, "course"),
             ("course", {"status": "retry"}, E), ("course", {}, "read"),
             ("read", {"status": "retry"}, E), ("read", {}, "extract"),
             ("extract", {"status": "retry"}, E), ("extract", {"status": "skip"}, E), ("extract", {}, "widen"),
             ("widen", {"status": "retry"}, E), ("widen", {}, "diff"),
             ("diff", {"status": "skip"}, E), ("diff", {"status": "dry_run"}, E), ("diff", {"status": ""}, "ask")]
    for src, st, want in cases:
        assert FG.route(app, src, st) == want, (src, st)
    flow = CF.CalDiffFlow(deps())                    # several labels to one destination: the labels are pinned too (missing_edges checks by label)
    assert [flow.after_lookup({"status": x}) for x in ("sent", "unknown", "retry", "")] == ["sent", "unknown", "retry", "fresh"]
    assert [flow.after_extract({"status": x}) for x in ("retry", "skip", "")] == ["retry", "skip", "go"]
    assert [flow.after_diff({"status": x}) for x in ("skip", "dry_run", "")] == ["skip", "dry", "ask"]


def test_paths_cover_every_edge_and_mermaid_in_doc():
    # Red if: some edge is not walked by any case / the graph changed but the manual's mermaid did not
    paths = []
    _, p = go(deps(), h={**JAMIE_HEADER, "subject": "hello", "from_addr": "a@b.c"}, child_sender=False,
              body={"text": "nothing"}); paths.append(p)                                   # screen → skip
    _, p = go(deps(existing=lambda pid: "sent")); paths.append(p)                          # lookup → sent
    _, p = go(deps(existing=lambda pid: "unknown")); paths.append(p)                       # lookup → unknown
    _, p = go(deps(existing=lambda pid: (_ for _ in ()).throw(OSError("pg")))); paths.append(p)   # lookup → retry
    _, p = go(deps(course=lambda n, t: {"status": "extract_failed"})); paths.append(p)        # course → retry
    _, p = go(deps(read=lambda s, d: None)); paths.append(p)                               # read → retry
    _, p = go(deps(extract=lambda pr: None)); paths.append(p)                              # extract → retry
    _, p = go(deps(extract=lambda pr: {"has_schedule_change": False})); paths.append(p)    # extract → skip
    _, p = go(deps(read=lambda s, d: EVENTS if s < date(2027, 3, 1) else None,
                   changes=[{**RANGE, "date_from": "2027-06-01", "date_to": "2027-06-05",
                             "quote": "June 1 to June 5"}])); paths.append(p)              # widen → retry
    _, p = go(deps(changes=[])); paths.append(p)                                           # diff → skip
    _, p = go(deps(), dry_run=True); paths.append(p)                                       # diff → dry
    _, p = go(deps()); paths.append(p)                                                     # diff → ask → END
    assert FG.missing_edges(CF.CalDiffFlow(deps()).build(), paths) == []
    assert FG.doc_problem(CF.CalDiffFlow(deps()).build(), ROOT / "docs/design/gmail-caldiff-flow.md", "gmail-caldiff") is None
    with CC.checkpoints() as cp:
        assert FG.doc_problem(CC.build(CC.CardHooks(), cp), ROOT / "docs/design/gmail-caldiff-flow.md", "caldiff") is None


# ---------------------------------------------------------------- course providers' mail goes to the course-change subgraph

def test_course_mail_goes_to_course_subgraph_and_card_keeps_only_the_rest():
    # Red if: mail from a provider (EMS / Jamie) is not handed to the subgraph / a cancellation the subgraph handles still gets a confirm card (two cards for one thing) / a non-course event is removed too
    seen, cards = [], []

    def course(notice, today):
        seen.append((notice, today))
        ch = {"kind": "cancel_range", "date_from": "2026-12-19", "date_to": "2027-01-01", "course": ""}
        return {"status": "done", "changes": [ch], "plans": [{"verdict": "auto", "change": ch}], "fresh": [{"rid": "course-chg:cancel:x"}]}
    final, path = go(deps(course=course, cards=cards))
    ((n, t),) = seen
    assert t == TODAY                                            # the main graph's today is passed to the subgraph (replay / catch-up judge the same day)
    assert n["source"] == "gmail" and "Jamie Hart" in n["sender"] and n["sent"] == "2026-12-01" and "winter break" in n["text"]
    assert final["status"] == "sent" and [a["op"] for a in final["prop"]["actions"]] == ["add"]
    assert "Gala" in final["prop"]["actions"][0]["label"] and len(cards) == 1
    assert final["course_out"]["fresh"]


def test_course_subgraph_owns_course_days_only_when_it_saw_them():
    # Red if: days the subgraph did not extract (empty changes) still drop the course change from the confirm card (missing a real cancellation)
    final, _ = go(deps(course=lambda n, t: {"status": "none", "changes": []}))
    assert {a["op"] for a in final["prop"]["actions"]} == {"cancel", "add"}
    assert any(a["params"].get("uid") == PIANO_UID for a in final["prop"]["actions"])


def _plan(verdict, course=""):
    ch = {"kind": "cancel_range", "date_from": "2026-12-19", "date_to": "2027-01-01", "course": course}
    return {"status": "done", "changes": [ch], "plans": [{"verdict": verdict, "change": ch}]}


def test_course_noop_plan_does_not_drop_and_each_change_uses_its_own_course():
    # Red if: days the subgraph judges noop (no lesson that day, neither changed nor asked) are also removed from the card; a change naming another provider's lesson is still removed by sender
    edc = {"key": "edc", "label": "芭蕾(EDC)", "org": ["EDC"], "keywords": ["ballet", "芭蕾"]}
    final, _ = go(deps(course=lambda n, t: _plan("noop"), courses=(EMS, edc)))
    assert any(a["params"].get("uid") == PIANO_UID for a in final["prop"]["actions"])
    final2, _ = go(deps(course=lambda n, t: _plan("ask", course="EDC ballet"), courses=(EMS, edc)), h={**JAMIE_HEADER, "message_id": "<b@x>"})
    assert any(a["params"].get("uid") == PIANO_UID for a in final2["prop"]["actions"])     # the subgraph asked about ballet, piano stays
    final3, _ = go(deps(course=lambda n, t: _plan("ask"), courses=(EMS, edc)), h={**JAMIE_HEADER, "message_id": "<c@x>"})
    assert not any(a["params"].get("uid") == PIANO_UID for a in final3["prop"]["actions"])


def test_course_ask_not_sent_retries_and_bad_course_conf_falls_back():
    # Red if: the subgraph's decision card was not sent (asked.error) yet those days are removed from the confirm card and the mail marked done → nobody asks; a broken course registry takes down the whole comparison
    final, _ = go(deps(course=lambda n, t: {**_plan("ask"), "asked": {"error": "PGError: down"}}))
    assert final["status"] == "retry" and "decision card not sent" in final["detail"] and not final.get("prop")
    final_r, _ = go(deps(course=lambda n, t: {**_plan("ask"), "asked": {"state": "rejected", "sent": "rejected", "detail": "api rejected it"}}))
    assert final_r["status"] == "retry" and "api rejected it" in final_r["detail"]
    called = []
    final2, _ = go(deps(course=lambda n, t: called.append(n) or _plan("auto"), courses=({"key": "bad", "org": 5},)),
                   h={**JAMIE_HEADER, "message_id": "<d@x>"})
    assert called == [] and final2["status"] == "sent"
    assert any(a["params"].get("uid") == PIANO_UID for a in final2["prop"]["actions"])


def test_non_course_sender_skips_subgraph_and_course_failure_retries():
    # Red if: mail from an unregistered provider (dentist) also enters the course subgraph / a failed subgraph extraction counts as done (gmail-watch stops retrying)
    called = []
    dent = {**JAMIE_HEADER, "from_name": "Smile Dental", "from_addr": "front@smile.ca", "message_id": "<d@x>"}
    final, path = go(deps(course=lambda n, t: called.append(n) or {"status": "done"}), h=dent)
    assert called == [] and "course" in path and final["status"] == "sent"
    final2, _ = go(deps(course=lambda n, t: {"status": "unreadable", "detail": "cannot read the family calendar"}))
    assert final2["status"] == "retry" and "cannot read the family calendar" in final2["detail"] and not final2.get("prop")


# ---------------------------------------------------------------- dedup: no resend on a rule change

def test_legacy_store_counts_as_sent_and_dry_run_skips_lookup():
    # Red if: a mail already carded by the old file proposal store gets another on the first round after migration / dry-run also checks / starts a thread
    cards = []
    final, path = go(deps(legacy=True, cards=cards))
    assert final["status"] == "sent" and cards == [] and "read" not in path
    final2, _ = go(deps(existing=lambda pid: (_ for _ in ()).throw(AssertionError("dry-run 不查"))), dry_run=True)
    assert final2["status"] == "dry_run"


def test_legacy_seen_real_reads_old_store(tmp_path, monkeypatch):
    # Red if: an unreadable old proposal store / bad file raises and blocks the whole mail
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    p = tmp_path / "gmail" / "caldiff_proposals.json"
    assert CF.legacy_seen_real("mcd-x") is False
    p.parent.mkdir(parents=True)
    p.write_text('{"mcd-x": {"status": "pending"}}', "utf-8")
    assert CF.legacy_seen_real("mcd-x") is True and CF.legacy_seen_real("mcd-y") is False
    p.write_text("{broken", "utf-8")
    assert CF.legacy_seen_real("mcd-x") is False


def test_start_card_failure_maps_to_retry_or_unknown():
    # Red if: checkpoint DB unreachable / card not sent is taken as sent (gmail-watch stops retrying) / an unknown send result is resent
    final, _ = go(deps(start=lambda prop: (_ for _ in ()).throw(RuntimeError("pg down"))))
    assert final["status"] == "retry"
    final2, _ = go(deps(start=lambda prop: {"state": "rejected", "detail": "rejected"}))
    assert final2["status"] == "retry"
    final3, _ = go(deps(start=lambda prop: {"state": "pending", "sent": "unknown"}))
    assert final3["status"] == "unknown"
