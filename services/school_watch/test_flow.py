# -*- coding: utf-8 -*-
"""Graphs `school-watch` / `school-familyday`: every conditional edge, the paths taken, the flowcharts in the manual. Business rules are in test_watch.py."""
from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon.adapters import flowgraph as FG
from services.school_watch import family_flow as FF
from services.school_watch import school_flow as F
from services.school_watch import watch as W

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2026, 10, 20)        # K / EC
SUMMER = date(2027, 6, 1)


def ev(uid, summary, start="2026-11-27"):
    return {"uid": uid, "summary": summary, "start": start, "end": start[:8] + "28", "description": ""}


CLOSED = ev("u1", "EC: Pro-D (no school)")
ODD = ev("u2", "EC: Early Dismissal at noon")
MC = ev("u3", "MC: Pro-D (no school)")


def deps(tmp_path, events, *, pushed=None, push="succeeded", old=None, judge=None, fetch="succeeded", **hooks):
    path = tmp_path / "s.json"
    if old is not None:
        W.save_state(path, old)

    def execute(cap, params, rid):
        return SimpleNamespace(status=fetch, message="x", receipt=SimpleNamespace(result={"events": events}))

    def send(t, b, rid):
        (pushed if pushed is not None else []).append(rid)
        return push
    return F.Deps(execute=execute, push=send, state_path=path, get=lambda rid: None,
                  judge=judge or (lambda **kw: {"verdict": "v", "label": "l", "situation": kw["situation"]}), **hooks)


def old(*events, campus="EC", **kw):
    return {"digest": {e["uid"]: e for e in events}, "last_campus": campus, "last_reminder_year": None, **kw}


def walk(d, today=TODAY):
    return FG.trace(F.SchoolWatch(d).build(), F.initial(today))


BASE = ["fetch", "family", "activity", "school_day", "compare"]
CASES = [
    ("fetch_failed", dict(events=[], fetch="failed"), TODAY, ["fetch"]),
    ("first_run", dict(events=[CLOSED]), TODAY, BASE + ["baseline"]),
    ("first_run_summer", dict(events=[CLOSED]), SUMMER, BASE + ["baseline", "remind"]),
    ("quiet", dict(events=[CLOSED], old=old(CLOSED)), TODAY, BASE + ["screen", "advance"]),
    ("quiet_summer", dict(events=[], old=old()), SUMMER, BASE + ["screen", "advance", "remind"]),
    ("push_ok", dict(events=[CLOSED], old=old()), TODAY, BASE + ["screen", "push", "advance"]),
    ("push_failed", dict(events=[CLOSED], old=old(), push="failed"), TODAY, BASE + ["screen", "push", "hold"]),
    ("push_failed_summer", dict(events=[ev("u1", "EC: Pro-D (no school)", "2027-09-27")], old=old(), push="failed"), SUMMER,
     BASE + ["screen", "push", "hold", "remind"]),
    ("judge_push", dict(events=[ODD], old=old()), TODAY, BASE + ["screen", "judge", "push", "advance"]),
    ("judge_quiet", dict(events=[ODD], old=old(), judge=lambda **kw: None), TODAY, BASE + ["screen", "judge", "advance"]),
    ("campus_moved", dict(events=[CLOSED], old=old(CLOSED, campus="MC")), TODAY, BASE + ["rescan", "screen", "push", "advance"]),
]


@pytest.mark.parametrize("name,kw,today,want", CASES, ids=[c[0] for c in CASES])
def test_each_case_walks_its_path(tmp_path, name, kw, today, want):
    # Red if: any route changes its destination
    _, path = walk(deps(tmp_path, **kw), today)
    assert list(path) == want


def test_every_conditional_edge_covered_and_mermaid_in_doc(tmp_path):
    # Red if: some edge is taken by no case / the graph changed and the mermaid in the manual did not follow
    paths = []
    for name, kw, today, _ in CASES:
        sub = tmp_path / name
        sub.mkdir()
        paths.append(walk(deps(sub, **kw), today)[1])
    app = F.SchoolWatch(deps(tmp_path, [])).build()
    assert FG.missing_edges(app, paths) == []
    assert FG.doc_problem(app, ROOT / "docs/design/school-watch-flow.md", "school-watch") is None


def test_routes(tmp_path):
    # Red if: a routing rule changes (first run / campus switch / unrecognised closure asks first / unknown counts as sent / no repeat once reminded this year)
    app = F.SchoolWatch(deps(tmp_path, [])).build()
    empty = {"added": [], "removed": [], "changed": []}
    some = {**empty, "added": [CLOSED]}
    for src, state, want in [
            ("compare", {"old": {}, "campus": "EC"}, "baseline"),
            ("compare", {"old": old(campus=None), "campus": "EC"}, "screen"),
            ("compare", {"old": old(campus="MC"), "campus": "EC"}, "rescan"),
            ("screen", {"maybe": [ODD], "worthy": some}, "judge"),
            ("screen", {"maybe": [], "worthy": some}, "push"),
            ("screen", {"maybe": [], "worthy": empty}, "advance"),
            ("judge", {"worthy": empty, "verdict": {}}, "push"),
            ("push", {"sent": "unknown"}, "advance"),
            ("push", {"sent": "failed"}, "hold"),
            ("push", {"sent": "running"}, "hold"),
            ("advance", {"today": "2027-06-01", "saved": {"last_reminder_year": 2027}}, FG.END),
            ("hold", {"today": "2027-08-31", "saved": {"last_reminder_year": 2026}}, "remind"),
            ("baseline", {"today": "2027-09-01", "saved": {"last_reminder_year": None}}, FG.END)]:
        assert FG.route(app, src, state) == want, (src, state)


def test_hooks_run_in_order_before_compare_and_errors_do_not_block(tmp_path):
    # Red if: hook order breaks (school day must come after family day) / one hook raising blocks the calendar comparison / exit code priority changes
    seen, pushed = [], []

    def boom(*a):
        seen.append("activity")
        raise ValueError("x")
    d = deps(tmp_path, [CLOSED], pushed=pushed, old=old(), family=lambda *a: seen.append("family") or 0,
             activity=boom, school_day=lambda td: seen.append("school_day") or 3)
    final, _ = walk(d)
    assert seen == ["family", "activity", "school_day"] and len(pushed) == 1
    assert F.exit_code(final) == 3
    assert F.exit_code({"rc": 1, "fam_rc": 2}) == 1 and F.exit_code({"fam_rc": 2, "sd_rc": 3}) == 2
    assert F.exit_code({"sd_rc": 3, "act_rc": 4}) == 3 and F.exit_code({"act_rc": 4}) == 4 and F.exit_code({}) == 0


def test_saved_state_file_keeps_old_shape(tmp_path):
    # Red if: the snapshot file gains / loses a field (old versions reading new files and the reverse must behave the same)
    walk(deps(tmp_path, [CLOSED], old=old()))
    assert set(W.load_state(tmp_path / "s.json")) == {"digest", "last_campus", "last_reminder_year"}


def test_importing_watch_does_not_import_langgraph():
    # Red if: watch.py imports the graph at top level → callers that only use its helpers also pay the few seconds of langgraph import on server
    import subprocess
    import sys
    code = (f"import sys, importlib.util as u; s = u.spec_from_file_location('w', {str(ROOT / 'services/school_watch/watch.py')!r});"
            "m = u.module_from_spec(s); s.loader.exec_module(m); print('langgraph' in sys.modules)")
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip() == "False"


# ---- graph `school-familyday` ----
HOLIDAY = ev("f1", "EC: Family Day Assembly (no school)", "2026-11-25")
CLAIM = {"rid": "school-familyday-note-20261125", "body": "已加日历:x", "dates": ["2026-11-25"]}
FAM_BASE = ["load", "intend", "write", "settle"]
FAM_CASES = [
    ("nothing", dict(events=[]), FAM_BASE),
    ("sent", dict(events=[HOLIDAY]), FAM_BASE + ["compose", "send", "clear"]),
    ("dropped", dict(events=[HOLIDAY], push="failed"), FAM_BASE + ["compose", "send", "renumber"]),
    ("running", dict(events=[HOLIDAY], push="running"), FAM_BASE + ["compose", "send"]),
    ("replay_claim", dict(events=[], state={"pending": {"2026-11-25": "succeeded"}, "note_try": 0, "claim": CLAIM}),
     FAM_BASE + ["send", "clear"]),
]


def fam_walk(tmp_path, events, *, state=None, push="succeeded"):
    path = tmp_path / "f.json"
    if state is not None:
        W.save_state(path, state)

    def execute(cap, params, rid):
        return SimpleNamespace(status="succeeded", message="", receipt=SimpleNamespace(replayed=False, error=""))
    app = FF.FamilyNote(FF.Deps(execute=execute, push=lambda t, b, rid: push, path=path, get=lambda rid: None)).build()
    return (app, *FG.trace(app, FF.initial(events, TODAY, "EC")))


@pytest.mark.parametrize("name,kw,want", FAM_CASES, ids=[c[0] for c in FAM_CASES])
def test_family_each_case_walks_its_path(tmp_path, name, kw, want):
    # Red if: any route changes its destination (including: a half-sent notice must be replayed as is, ⛔ never rebuilt)
    _, _, path = fam_walk(tmp_path, **kw)
    assert list(path) == want


def test_family_edges_covered_and_mermaid_in_doc(tmp_path):
    # Red if: some edge is taken by no case / the graph changed and the mermaid in the manual did not follow
    paths = []
    for name, kw, _ in FAM_CASES:
        sub = tmp_path / name
        sub.mkdir()
        app, _, path = fam_walk(sub, **kw)
        paths.append(path)
    assert FG.missing_edges(app, paths) == []
    assert FG.doc_problem(app, ROOT / "docs/design/school-watch-flow.md", "school-familyday") is None
