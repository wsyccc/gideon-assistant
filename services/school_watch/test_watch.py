# -*- coding: utf-8 -*-
"""school-calendar-watch job: the first run only builds a baseline; only closures / reschedules relevant to Mia's
campus are pushed, once per diff (stable request_id); other campuses' changes are not pushed; the new-school-year
reminder fires once per June-August. Chinese test data mirrors the family-facing pushes and LLM verdicts."""
from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location("school_watch", Path(__file__).with_name("watch.py"))
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)

EC_CLOSURE = {"uid": "u1", "summary": "EC: Pro-D (no school)", "start": "2026-11-27", "end": "2026-11-28",
              "description": ""}
MC_CLOSURE = {"uid": "u2", "summary": "MC: Pro-D (no school)", "start": "2026-11-27", "end": "2026-11-28",
              "description": ""}
INFO_ONLY = {"uid": "u3", "summary": "MC Grandparents Day", "start": "2026-11-06", "end": "2026-11-07",
             "description": ""}

TODAY = date(2026, 10, 20)   # K,campus EC


def fake_execute(events_list, status="succeeded"):
    return lambda cap, params, rid: SimpleNamespace(
        status=status, message="x", receipt=SimpleNamespace(result={"events": events_list}))


def test_first_run_builds_baseline_without_push(tmp_path):
    # Fails if: the first deploy reports every event as "added" in one Bark push
    pushed = []
    state_path = tmp_path / "school_snapshot.json"
    rc = W.run(fake_execute([EC_CLOSURE, INFO_ONLY]), lambda *a: pushed.append(a) or "succeeded",
               state_path=state_path, today=TODAY)
    assert rc == 0 and pushed == []
    assert W.load_state(state_path)["digest"]


def test_second_run_no_change_means_no_push(tmp_path):
    pushed = []
    state_path = tmp_path / "school_snapshot.json"
    push = lambda *a: pushed.append(a) or "succeeded"
    ex = fake_execute([EC_CLOSURE])
    assert W.run(ex, push, state_path=state_path, today=TODAY) == 0
    assert W.run(ex, push, state_path=state_path, today=TODAY) == 0
    assert pushed == []


def test_new_closure_for_mia_campus_pushes_once_with_stable_request_id(tmp_path):
    pushed = []
    state_path = tmp_path / "school_snapshot.json"
    push = lambda t, b, rid: pushed.append((t, b, rid)) or "succeeded"
    W.run(fake_execute([]), push, state_path=state_path, today=TODAY)   # baseline: no EC_CLOSURE
    assert W.run(fake_execute([EC_CLOSURE]), push, state_path=state_path, today=TODAY) == 0
    assert W.run(fake_execute([EC_CLOSURE]), push, state_path=state_path, today=TODAY) == 0   # unchanged content, no re-push
    assert len(pushed) == 1 and "EC: Pro-D" in pushed[0][1]
    assert W.request_id_for({"added": [EC_CLOSURE], "removed": [], "changed": []}) == pushed[0][2]


def test_other_campus_change_does_not_push():
    # Fails if: MC-only changes are pushed for Mia (EC)
    pushed = []
    push = lambda *a: pushed.append(a) or "succeeded"
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        state_path = Path(d) / "school_snapshot.json"
        W.run(fake_execute([]), push, state_path=state_path, today=TODAY)
        W.run(fake_execute([MC_CLOSURE, INFO_ONLY]), push, state_path=state_path, today=TODAY)
    assert pushed == []


def test_fetch_failure_exits_nonzero_without_push(tmp_path):
    pushed = []
    rc = W.run(fake_execute([], status="failed"), lambda *a: pushed.append(a),
               state_path=tmp_path / "school_snapshot.json", today=TODAY)
    assert rc == 1 and pushed == []


def test_year_reminder_fires_once_per_year_in_june_to_august(tmp_path):
    pushed = []
    push = lambda t, b, rid: pushed.append((t, b, rid)) or "succeeded"
    state_path = tmp_path / "school_snapshot.json"
    summer = date(2027, 6, 1)
    assert W.run(fake_execute([]), push, state_path=state_path, today=summer) == 0
    assert any("学年前确认" in t for t, _, _ in pushed)
    n = len(pushed)
    assert W.run(fake_execute([]), push, state_path=state_path, today=date(2027, 7, 15)) == 0
    assert len(pushed) == n   # Fails if: reminded every day in June-August


def test_year_reminder_reports_whether_next_calendar_published(tmp_path):
    pushed = []
    push = lambda t, b, rid: pushed.append((t, b, rid)) or "succeeded"
    state_path = tmp_path / "school_snapshot.json"
    published = {"uid": "u9", "summary": "First Day", "start": "2027-09-07", "end": "2027-09-08", "description": ""}
    W.run(fake_execute([published]), push, state_path=state_path, today=date(2027, 6, 1))
    assert any("已经看到" in b for _, b, _ in pushed)


def test_failed_push_does_not_advance_snapshot_so_it_retries(tmp_path):
    # Fails if: an unconfirmed push still saves the new digest as baseline, so the notice is lost forever
    pushed = []
    state_path = tmp_path / "school_snapshot.json"
    fail_push = lambda *a: pushed.append(a) or "failed"
    W.run(fake_execute([]), fail_push, state_path=state_path, today=TODAY)   # baseline
    rc1 = W.run(fake_execute([EC_CLOSURE]), fail_push, state_path=state_path, today=TODAY)
    assert rc1 == 1 and len(pushed) == 1
    ok_push = lambda t, b, rid: pushed.append((t, b, rid)) or "succeeded"
    rc2 = W.run(fake_execute([EC_CLOSURE]), ok_push, state_path=state_path, today=TODAY)
    assert rc2 == 0 and len(pushed) == 2   # can push again (not treated as confirmed)


def test_event_dropping_out_of_window_by_date_passing_is_not_reported_as_cancelled():
    # Fails if: yesterday's closure sliding out of the 400-day window is misreported as an EXS cancellation
    past_closure = {"uid": "u5", "summary": "EC: Pro-D (no school)", "start": "2026-10-01",
                     "end": "2026-10-02", "description": ""}
    pushed = []
    push = lambda *a: pushed.append(a) or "succeeded"
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        state_path = Path(d) / "school_snapshot.json"
        W.run(fake_execute([past_closure, EC_CLOSURE]), push, state_path=state_path, today=TODAY)
        # advance time until past_closure has ended and naturally left the window
        W.run(fake_execute([EC_CLOSURE]), push, state_path=state_path, today=date(2026, 12, 1))
    assert pushed == []


def test_campus_change_catches_up_on_events_already_in_snapshot():
    # Fails if: after a campus change, events already in the snapshot that become relevant are never found (diff unchanged)
    pushed = []
    push = lambda t, b, rid: pushed.append((t, b, rid)) or "succeeded"
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        state_path = Path(d) / "school_snapshot.json"
        # baseline: still EC today; MC_CLOSURE is irrelevant, not in worthy, but already in the snapshot digest
        W.run(fake_execute([MC_CLOSURE]), push, state_path=state_path, today=TODAY)
        assert pushed == []
        # the day of moving to MC (only exercises the campus-switch branch): digest unchanged, campus changed
        W.run(fake_execute([MC_CLOSURE]), push, state_path=state_path, today=date(2032, 9, 1))
    assert len(pushed) == 1 and "MC: Pro-D" in pushed[0][1]


def test_request_id_changes_when_only_description_changes():
    # Fails if: the request_id signature omits description, so two different description edits on one uid reuse a key
    # and the Executor silently swallows the second (tested directly via request_id_for)
    v1 = {**EC_CLOSURE, "description": "Early dismissal at noon"}
    v2 = {**EC_CLOSURE, "description": "Early dismissal at 1pm"}
    rid1 = W.request_id_for({"added": [], "removed": [], "changed": [(EC_CLOSURE, v1)]})
    rid2 = W.request_id_for({"added": [], "removed": [], "changed": [(EC_CLOSURE, v2)]})
    assert rid1 != rid2


def test_default_state_path_honors_gideon_state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    assert W.default_state_path() == tmp_path / "calendar" / "school_snapshot.json"


# ---------- agent fallback: unrecognized (closure-like) entries / final fallback when all tiers fail ----------

UNRECOGNIZED_WORDING = {"uid": "u10", "summary": "EC: Early Dismissal at noon", "start": "2026-11-27",
                         "end": "2026-11-28", "description": ""}


def test_unrecognized_closure_wording_triggers_agent_judge_and_is_included_in_push(tmp_path):
    # Fails if: a closure-like wording matching no keyword is silently dropped instead of going to the agent
    pushed = []
    push = lambda t, b, rid: pushed.append((t, b, rid)) or "succeeded"
    calls = []

    def fake_judge(**kw):
        calls.append(kw)
        return {"situation": kw["situation"], "judged": True, "verdict": "这应该算停课,建议按停课处理",
                "label": "agent 判读+依据", "attempts": "codex:ok"}

    state_path = tmp_path / "school_snapshot.json"
    W.run(fake_execute([]), push, state_path=state_path, today=TODAY, agent_judge=fake_judge)   # baseline
    rc = W.run(fake_execute([UNRECOGNIZED_WORDING]), push, state_path=state_path, today=TODAY,
               agent_judge=fake_judge)
    assert rc == 0 and len(calls) == 1 and "没匹配到已知关键词" in calls[0]["situation"]
    assert len(pushed) == 1
    title, body, rid = pushed[0]
    assert "看不懂" in title
    assert "agent 判读+依据" in body and "这应该算停课" in body


def test_unrecognized_closure_wording_for_other_campus_does_not_trigger(tmp_path):
    # Fails if: an MC-only new wording triggers the agent fallback for Mia (EC)
    calls = []
    push = lambda *a: "succeeded"

    def fake_judge(**kw):
        calls.append(kw)
        return {"situation": kw["situation"], "judged": True, "verdict": "v", "label": "l", "attempts": "a"}

    mc_wording = {**UNRECOGNIZED_WORDING, "uid": "u11", "summary": "MC: Early Dismissal at noon"}
    state_path = tmp_path / "school_snapshot.json"
    W.run(fake_execute([]), push, state_path=state_path, today=TODAY, agent_judge=fake_judge)
    W.run(fake_execute([mc_wording]), push, state_path=state_path, today=TODAY, agent_judge=fake_judge)
    assert calls == []


def test_unrecognized_closure_wording_removed_also_triggers_fallback(tmp_path):
    # Fails if: a withdrawn closure-like but unrecognized event is in neither worthy["removed"] nor the candidates,
    # so the cancellation is silently swallowed while the snapshot advances.
    calls = []
    push = lambda *a: "succeeded"

    def fake_judge(**kw):
        calls.append(kw)
        return {"situation": kw["situation"], "judged": True, "verdict": "这应该是撤回了之前的安排",
                "label": "agent 判读+依据", "attempts": "codex:ok"}

    state_path = tmp_path / "school_snapshot.json"
    W.run(fake_execute([UNRECOGNIZED_WORDING]), push, state_path=state_path, today=TODAY,
          agent_judge=fake_judge)   # baseline: item exists; first run neither pushes nor asks
    assert calls == []
    rc = W.run(fake_execute([]), push, state_path=state_path, today=TODAY, agent_judge=fake_judge)   # withdrawn
    assert rc == 0 and len(calls) == 1


def test_unrecognized_closure_wording_edited_away_still_triggers_fallback(tmp_path):
    # Fails if: a closure-like event edited into a normal event (old version closure-like, new one not) is missed
    # because candidates only check the new version (same hole as deletion, via edit).
    calls = []
    push = lambda *a: "succeeded"

    def fake_judge(**kw):
        calls.append(kw)
        return {"situation": kw["situation"], "judged": True, "verdict": "改没了之前的早退安排",
                "label": "agent 判读+依据", "attempts": "codex:ok"}

    edited_away = {**UNRECOGNIZED_WORDING, "summary": "EC: Assembly"}   # edited into a normal event, no longer closure-like
    state_path = tmp_path / "school_snapshot.json"
    W.run(fake_execute([UNRECOGNIZED_WORDING]), push, state_path=state_path, today=TODAY,
          agent_judge=fake_judge)   # baseline
    assert calls == []
    rc = W.run(fake_execute([edited_away]), push, state_path=state_path, today=TODAY, agent_judge=fake_judge)
    assert rc == 0 and len(calls) == 1


def test_request_id_for_distinguishes_different_fallback_events_with_same_count():
    # Fails if: the fallback situation is only a count ("N items look like closures"), so different events with the
    # same count collide on one request_id and the Executor rejects the second real closure notice as a duplicate.
    fb = {"situation": "1 条校历改动看着像停课类但没匹配到已知关键词(可能是新说法)"}
    e1 = {"uid": "u1", "summary": "EC: Early Dismissal", "start": "2026-11-11", "end": "2026-11-12",
          "description": ""}
    e2 = {"uid": "u2", "summary": "EC: Late Start", "start": "2026-12-01", "end": "2026-12-02", "description": ""}
    empty = {"added": [], "removed": [], "changed": []}
    assert W.request_id_for(empty, fb, [e1]) != W.request_id_for(empty, fb, [e2])


def test_all_three_agent_tiers_failing_falls_back_to_bark(tmp_path, monkeypatch):
    # Fails if: when all three agent tiers fail, "cannot judge" is not reported honestly or Alex is not alerted.
    # Uses the real calendar_fallback.judge() with only run_agent_fn faked to fail, verifying the full chain.
    from gideon.agents.runner import AgentResult, Attempt
    from gideon.connectors import calendar_fallback as CF

    bark_calls = []

    def fake_bark_push(title, body, rid):
        bark_calls.append((title, body, rid))
        return "succeeded"

    def all_fail(task):
        return AgentResult(ok=False, attempts=[Attempt("qwen", "unavailable", "not deployed"),
                                               Attempt("codex", "failed", "x"), Attempt("claude", "failed", "x")])

    def judge_with_fake_agent(**kw):
        return CF.judge(**kw, run_agent_fn=all_fail, push=fake_bark_push)

    watch_pushed = []
    watch_push = lambda t, b, rid: watch_pushed.append((t, b, rid)) or "succeeded"
    state_path = tmp_path / "school_snapshot.json"
    W.run(fake_execute([]), watch_push, state_path=state_path, today=TODAY, agent_judge=judge_with_fake_agent)
    rc = W.run(fake_execute([UNRECOGNIZED_WORDING]), watch_push, state_path=state_path, today=TODAY,
               agent_judge=judge_with_fake_agent)
    assert rc == 0
    assert len(bark_calls) == 1 and "判不了" in bark_calls[0][0]           # calendar_fallback's own final fallback
    assert len(watch_pushed) == 1 and "如实未判" in watch_pushed[0][1]     # the watch's own push carries the diagnosis too


def test_registered_service_school_calendar_watch():
    # Fails if: the school-calendar-watch job is not registered in config/services.toml (default server)
    from gideon.dev import deploy as D
    sv = {s.id: s for s in D.load_services(Path(__file__).resolve().parents[2])}["school-calendar-watch"]
    assert sv.host == "server" and sv.kind == "cron" and "services/school_watch/watch.py" in sv.command


class FamCal:
    """Fake executor + receipt store: second call with the same request_id = replayed; status configurable (unknown / failed)."""
    def __init__(self, status="succeeded"):
        self.recs, self.writes, self.status = {}, [], status

    def execute(self, cap, params, rid):
        self.writes.append((cap, params["date"], params["all_day"], rid))
        if rid in self.recs:
            return SimpleNamespace(status=self.recs[rid], message="", receipt=SimpleNamespace(replayed=True, error=""))
        self.recs[rid] = self.status
        return SimpleNamespace(status=self.status, message="x", receipt=SimpleNamespace(replayed=False, error=""))

    def get(self, rid):
        return SimpleNamespace(status=self.recs[rid], error="") if rid in self.recs else None


FAM = {"uid": "f1", "summary": "EC: Family Morning", "start": "2026-11-25", "end": "2026-11-26", "description": ""}


def test_family_day_on_school_calendar_written_once_note_only_when_new(tmp_path):
    # Fails if: Mia's campus family day is not written / another campus (MC) is written / a replay from another source
    # is pushed again / the calendar request_id is not the school+date key shared with Klasso / Gmail
    mc = {"uid": "f2", "summary": "MC: Family Day Picnic", "start": "2026-11-20", "end": "2026-11-21", "description": ""}
    c, pushed = FamCal(), []

    def push(t, b, rid):
        pushed.append((t, b, rid))
        return "succeeded"
    for _ in range(2):
        assert W.family_days(c.execute, push, [FAM, mc, EC_CLOSURE], TODAY, "EC", path=tmp_path / "f.json", get=c.get) == 0
    assert [w[1:] for w in c.writes] == [("2026-11-25", True, "school-familyday-exs-20261125")] * 2
    assert len(pushed) == 1 and "已加日历:2026-11-25" in pushed[0][1]
    c2 = FamCal()
    c2.recs["school-familyday-exs-20261125"] = "succeeded"                 # Klasso wrote it first
    assert W.family_days(c2.execute, push, [FAM], TODAY, "EC", path=tmp_path / "g.json", get=c2.get) == 0
    assert len(pushed) == 1


def test_family_note_push_failure_retried_next_run_with_new_id(tmp_path):
    # Fails if: calendar write succeeds but push fails -> next run's write is a replay and gets filtered, so the group
    # never hears; or the re-push reuses the same request_id (the failed receipt replays forever)
    c, pushed, results = FamCal(), [], iter(["failed", "succeeded"])
    p = tmp_path / "s.json"

    def push(t, b, rid):
        pushed.append(rid)
        return next(results)

    def hook(evs, td, campus):
        return W.family_days(c.execute, push, evs, td, campus, path=tmp_path / "f.json", get=c.get)
    assert W.run(fake_execute([FAM]), lambda *a: "succeeded", state_path=p, today=TODAY, family=hook) == 1
    assert W.run(fake_execute([FAM]), lambda *a: "succeeded", state_path=p, today=TODAY, family=hook) == 0
    assert len(pushed) == 2 and pushed[0] != pushed[1] and W.load_state(tmp_path / "f.json")["pending"] == {}


def test_family_note_survives_crash_between_write_and_save(tmp_path, monkeypatch):
    # Fails if: a crash after writing but before persisting makes the next run see a replay from "another source" -> notice lost
    c, pushed = FamCal(), []
    real_write = W.load_state

    def crash(*a, **k):
        raise SystemExit("crash")
    import gideon.school_family_day as FD
    orig = FD.write
    monkeypatch.setattr(FD, "write", lambda *a, **k: (orig(*a, **k), crash())[0])

    def push(t, b, rid):
        pushed.append(b)
        return "succeeded"
    try:
        W.family_days(c.execute, push, [FAM], TODAY, "EC", path=tmp_path / "f.json", get=c.get)
    except SystemExit:
        pass
    monkeypatch.setattr(FD, "write", orig)
    assert real_write(tmp_path / "f.json")["pending"] == {"2026-11-25": "writing"}
    assert W.family_days(c.execute, push, [FAM], TODAY, "EC", path=tmp_path / "f.json", get=c.get) == 0
    assert len(pushed) == 1 and "已加日历:2026-11-25" in pushed[0]


def test_family_unknown_write_not_announced_as_added(tmp_path):
    # Fails if: an unknown write result is still pushed as "added"
    c, pushed = FamCal("unknown"), []
    W.family_days(c.execute, lambda t, b, rid: pushed.append(b) or "succeeded", [FAM], TODAY, "EC", path=tmp_path / "f.json", get=c.get)
    assert len(pushed) == 1 and "已加日历" not in pushed[0] and "没读回确认" in pushed[0]


def test_run_calls_family_hook_with_campus(tmp_path):
    # Fails if: run does not pass calendar entries / current campus to the family-day hook
    got = []
    W.run(fake_execute([EC_CLOSURE]), lambda *a: "succeeded", state_path=tmp_path / "s.json", today=TODAY,
          family=lambda evs, td, campus: got.append((len(evs), td, campus)) or 0)
    assert got == [(1, TODAY, "EC")]


# ---------------- school-day time blocks ----------------

def _sd(lines, *, todo=("exs-fri",), action="update", real_status="succeeded", plan_status="succeeded", boom=False,
        extra=None):
    """Fake executor: dry_run -> plan (todo = segments to write, lines = per-day changes); real write -> real_status
    (boom = process crashes after writing)."""
    calls = []

    def ex(cap, params, rid):
        calls.append((params, rid))
        if params.get("dry_run"):
            segs = [{"key": k, "action": action, "etag": "e1", "want": {"k": k}} for k in todo]
            return SimpleNamespace(status=plan_status, message="x", receipt=SimpleNamespace(
                result={"segments": segs, "sig": "s1", "changes": [{"line": x} for x in lines], **(extra or {})}))
        if boom:
            raise KeyboardInterrupt
        return SimpleNamespace(status=real_status, message="x", receipt=SimpleNamespace(result={}))
    return ex, calls


def _push(log, sts=None):
    it = iter(sts or [])
    return lambda t, b, rid: log.append((t, b, rid)) or next(it, "succeeded")


def test_school_day_changes_written_then_pushed_once(tmp_path):
    # Fails if: calendar changed without notice / write without a dry-run plan / pending not cleared after push
    log, path = [], tmp_path / "sd.json"
    ex, calls = _sd(["11-27(周五):EXS 09:00–14:45 → 不上学,这天不出现(Pro-D)"])
    assert W.school_days(ex, _push(log), TODAY, path=path) == 0
    # only the production run counts as an observation toward "two consecutive days"
    assert calls[0][0] == {"dry_run": True, "observe": True} and calls[1] == ({"expect": "s1", "observe": True}, "schoolday-sync-s1")
    assert len(log) == 1 and log[0][0] == W.SCHOOL_DAY_TITLE and "11-27" in log[0][1] and "没读回确认" not in log[0][1]
    ex2, calls2 = _sd([], todo=())
    assert W.school_days(ex2, _push(log), TODAY, path=path) == 0 and len(log) == 1 and len(calls2) == 1


def test_school_day_first_creation_writes_but_does_not_push(tmp_path):
    # Fails if: creating the series for the first time is pushed as a change
    log = []
    ex, calls = _sd([], todo=("exs-mth", "after"), action="create")
    assert W.school_days(ex, _push(log), TODAY, path=tmp_path / "sd.json") == 0
    assert len(calls) == 2 and log == []


def test_school_day_note_survives_crash_after_write(tmp_path):
    # Fails if: a crash after writing but before persisting the notice means the change is never announced
    log, path = [], tmp_path / "sd.json"
    ex, _ = _sd(["11-27 改了"], boom=True)
    with pytest.raises(KeyboardInterrupt):
        W.school_days(ex, _push(log), TODAY, path=path)
    ex2, _ = _sd([], todo=())
    W.school_days(ex2, _push(log), TODAY, path=path, get=lambda r: SimpleNamespace(status="succeeded"))
    assert len(log) == 1 and "11-27 改了" in log[0][1] and "没读回确认" not in log[0][1]


def test_school_day_crash_before_write_call_not_announced(tmp_path):
    # Fails if: a crash between persisting pending and calling the executor pushes a never-run change as done; or legacy strings are lost
    log, path = [], tmp_path / "sd.json"
    W.save_state(path, {"pending": [{"line": "从没写", "rid": "schoolday-sync-x", "sure": False}, "旧格式待推"], "note_try": 0})
    ex, _ = _sd([], todo=())
    W.school_days(ex, _push(log), TODAY, path=path, get=lambda r: None)
    assert len(log) == 1 and "从没写" not in log[0][1] and "旧格式待推" in log[0][1]


def test_school_day_failed_write_not_announced_and_retried_with_new_id(tmp_path):
    # Fails if: a pre-side-effect failure is pushed as changed / a failed plan replays the failed receipt forever
    log, path = [], tmp_path / "sd.json"
    ex, calls = _sd(["11-27 改了"], real_status="failed")
    assert W.school_days(ex, _push(log), TODAY, path=path) == 1 and log == []
    rid = calls[1][1]
    ex2, calls2 = _sd(["11-27 改了"])
    W.school_days(ex2, _push(log), TODAY, path=path, get=lambda r: SimpleNamespace(status="failed") if r == rid else None)
    assert calls2[1][1] == rid + "-r2" and len(log) == 1


def test_school_day_unknown_write_pushed_as_unconfirmed(tmp_path):
    # Fails if: unknown (possibly partial write) is not reported / reported as confirmed
    log = []
    ex, _ = _sd(["11-27 改了"], real_status="unknown")
    assert W.school_days(ex, _push(log), TODAY, path=tmp_path / "sd.json") == 1
    assert "没读回确认" in log[0][1]


def test_school_day_push_failure_kept_and_retried_with_new_id(tmp_path):
    # Fails if: a failed push drops the change notice (calendar already changed, next diff is empty)
    log, path = [], tmp_path / "sd.json"
    ex, _ = _sd(["11-27 改了"])
    assert W.school_days(ex, _push(log, ["failed"]), TODAY, path=path) == 1
    ex2, _ = _sd([], todo=())
    assert W.school_days(ex2, _push(log), TODAY, path=path) == 0
    assert len(log) == 2 and log[1][2] == log[0][2] + "-t1"


def test_school_day_dev_session_is_dry_run_and_silent(tmp_path):
    # Fails if: a dev / dispatch session writes the calendar, pushes to the EXS group, or flushes production pending
    log, path = [], tmp_path / "sd.json"
    W.save_state(path, {"pending": [{"line": "生产待推", "rid": "x", "sure": True}], "note_try": 0})
    ex, calls = _sd(["11-27 改了"])
    assert W.school_days(ex, _push(log), TODAY, path=path, real=False) == 0
    assert [c[0] for c in calls] == [{"dry_run": True, "observe": False}] and log == []   # dev sessions record no observation
    assert W.load_state(path)["pending"][0]["line"] == "生产待推"


def test_school_day_failure_nonzero_and_run_wires_hook(tmp_path):
    # Fails if: plan failure exits 0 (invisible to service-health) / run() does not call the school-day hook
    ex, _ = _sd([], plan_status="failed")
    assert W.school_days(ex, lambda *a: "succeeded", TODAY, path=tmp_path / "sd.json") == 1
    seen = []
    rc = W.run(fake_execute([]), lambda *a: "succeeded", state_path=tmp_path / "s.json", today=TODAY,
               school_day=lambda td: seen.append(td) or 1)
    assert seen == [TODAY] and rc == 1


def test_school_day_same_text_later_change_gets_new_note_id(tmp_path):
    # Fails if: the notice request_id uses only the body, so a repeated A->B replays the first receipt and never reaches the group
    log, path = [], tmp_path / "sd.json"
    ex, _ = _sd(["11-27 A→B"])
    W.school_days(ex, _push(log), TODAY, path=path)

    def ex2(cap, params, rid, _c=[]):
        if params.get("dry_run"):
            return SimpleNamespace(status="succeeded", message="", receipt=SimpleNamespace(result={
                "segments": [{"key": "exs-fri", "action": "update"}], "sig": "s2", "changes": [{"line": "11-27 A→B"}]}))
        return SimpleNamespace(status="succeeded", message="", receipt=SimpleNamespace(result={}))
    W.school_days(ex2, _push(log), TODAY, path=path)
    assert len(log) == 2 and log[0][1] == log[1][1] and log[0][2] != log[1][2]


def test_school_day_logs_incomplete_newsletter(tmp_path, capsys):
    # Fails if: unrecognized newsletter Key Dates lines (reverts frozen) are not named in the cron log -> nobody knows to fix LINE_RE
    ex, _ = _sd([], todo=(), extra={"newsletter_incomplete": [{"title": "EC News - Nov 10, 2026", "lines": ["Hero ~ 13/11"]}]})
    assert W.school_days(ex, _push([]), TODAY, path=tmp_path / "sd.json", real=False) == 0
    out = capsys.readouterr().out
    assert "EC News - Nov 10, 2026" in out and "Hero ~ 13/11" in out and "reverts frozen" in out
