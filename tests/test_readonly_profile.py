# -*- coding: utf-8 -*-
"""Read-only family member profile: hard block in the executor, calendar shows only the child's events, config validation. Real registry, all handlers faked."""
from __future__ import annotations

import dataclasses
import shutil
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon import config as C
from gideon.connectors import calendar as CAL
from gideon.connectors import course_find as CF
from gideon.core import executor as EX
from gideon import readonly
from gideon.core import identity
from gideon.core.store import Store
from gideon.timeutil import home_tz

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config"
GRANDMA = "ou_example04"
# Chinese by design: event titles and replies are family-facing.
ALEX = "ou_example01"
SAM = "ou_example02"
#: Every capability grandma can read. Adding to the allow-list must change this on purpose (each item only about Mia, read-only)
ALLOWED = {"school.day_status", "school.calendar_snapshot", "school.routine", "school.cache_search", "school.exs_search",
           "school.klasso_search", "calendar.events", "calendar.course_find"}


@pytest.fixture
def reg():
    return C.load(check_handlers=False)


def _ex(reg, tmp_path, monkeypatch, ran):
    def fake_resolve(path):
        return lambda params, ctx: ran.append((path, ctx.actor)) or {"ok": True}
    monkeypatch.setattr(EX, "resolve_handler", fake_resolve)
    return EX.Executor(reg, Store(tmp_path / "r.db"), allow_any_host=True)


def test_allowlist_is_exactly_these_enabled_reads(reg):
    # a write capability / typo / one extra item in the list (e.g. gmail.course_notices, ha.presence) → red
    p = reg.profile("mia_readonly")
    assert set(p.capabilities) == ALLOWED
    for cid in p.capabilities:
        c = reg.capability(cid)
        assert c is not None and c.kind == "read" and c.status == "enabled", cid


def test_grandma_registered_readonly_only(reg):
    # grandma given can_invoke / unregistered principal → red; the default entry (not saying it limits by profile) must still refuse
    with pytest.raises(identity.IdentityError):
        identity.actor_for_principal(reg, "feishu", GRANDMA)
    a = identity.actor_for_principal(reg, "feishu", GRANDMA, readonly_ok=True)
    assert a.id == "grandma" and not a.can_invoke and a.profile == "mia_readonly"
    with_mia = dataclasses.replace(reg, principals=reg.principals + (C.Principal("feishu", "ou_mia", "mia"),))
    with pytest.raises(identity.IdentityError):       # Mia has no profile: still cannot give orders
        identity.actor_for_principal(with_mia, "feishu", "ou_mia", readonly_ok=True)


def test_every_write_and_every_other_read_is_refused_by_executor(reg, tmp_path, monkeypatch):
    # the read-only check removed from the executor / judged as "block writes only" → red: grandma can read mail, backlog, hosts. No handler may run
    ran = []
    ex = _ex(reg, tmp_path, monkeypatch, ran)
    others = [c for c in reg.capabilities if c.status == "enabled" and c.id not in ALLOWED]
    assert any(c.kind == "write" for c in others) and {"gmail.search", "backlog.list", "deals.search", "idle.list",
                                                       "ha.presence", "dispatch.status", "web.search"} <= {c.id for c in others}
    for c in others:
        out = ex.execute(c.id, {}, principal_kind="feishu", principal_id=GRANDMA, request_id=f"g-{c.id}")
        assert out.status == "rejected" and "这个要问 Alex" in out.message, c.id
    assert ran == []


def test_grandma_may_run_listed_reads(reg, tmp_path, monkeypatch):
    # allow-list reversed / the identity step ignoring the profile → red
    ran = []
    ex = _ex(reg, tmp_path, monkeypatch, ran)
    out = ex.execute("school.day_status", {"date": "tomorrow"}, principal_kind="feishu", principal_id=GRANDMA)
    assert out.status == "succeeded" and ran == [("gideon.connectors.school:day_status", "grandma")]


@pytest.mark.parametrize("pid", [ALEX, SAM])
def test_alex_and_sam_unchanged(reg, pid):
    # the profile rule hitting people who can give orders → red
    a = identity.actor_for_principal(reg, "feishu", pid)
    assert all(readonly.denial(reg, a, c) == "" for c in reg.capabilities)


def _evs(*titles, desc=""):
    return [{"summary": t, "description": desc, "start": "2026-12-25T10:00:00-08:00"} for t in titles]


def test_grandma_sees_only_mia_events(reg):
    # filter removed → red (adults' medical / trips reach grandma); filter too strict → red (Mia's classes hidden)
    mine = ["Mia 冬令营", "到达芭蕾课", "Mia Hip Hop", "钢琴课", "EXS", "Mia 滑冰课 Learn to Skate L3-5", "画画课", "女儿打疫苗",
            "爸爸送 Mia 去芭蕾", "K2 图书馆日(带图书馆袋+还书)", "钢琴补课", "祖父母日"]      # the last three were missed in a live test
    theirs = ["Sam 看牙", "Alex 出差", "到达教会", "Campus 面试", "体检",
              "Alex 放假", "学校聚会", "停课", "Sam 钢琴课", "Alex 去 EXS 开会",      # generic words / events naming an adult are not her own
              "House painting estimate", "Piano tuning", "游泳馆续费", "冰球比赛门票"]        # household items colliding on one character of a class name are not given
    ctx = SimpleNamespace(registry=reg, actor="grandma")
    assert [e["summary"] for e in readonly.visible_events(ctx, _evs(*mine, *theirs))] == mine
    assert readonly.visible_events(SimpleNamespace(registry=reg, actor="alex"), _evs(*theirs)) == _evs(*theirs)
    assert len(readonly.visible_events(ctx, _evs(*theirs), "school")) == len(theirs)      # the school calendar is given as is
    assert readonly.visible_events(ctx, _evs("Sam 看牙", desc="Mia 由奶奶接")) == []          # title only
    assert readonly.visible_events(SimpleNamespace(registry=reg, actor="mia"), _evs(*mine)) == []      # registered, no profile
    assert readonly.visible_events(SimpleNamespace(registry=reg, actor="gideon-ha"), _evs(*theirs)) == _evs(*theirs)   # scheduled job


def test_calendar_read_path_filters_for_grandma(reg, monkeypatch):
    # read_range not filtering → red: calendar.events / course_find / day_status all read from here
    raw = [{"summary": t, "start": {"dateTime": "2026-12-25T10:00:00-08:00"}, "end": {"dateTime": "2026-12-25T11:00:00-08:00"}}
           for t in ("Sam 看牙", "钢琴课")]
    monkeypatch.setattr(CAL.ha, "call", lambda ctx, payload: {"events": raw})
    now = datetime(2026, 12, 24, tzinfo=home_tz())
    got = CAL.read_range(SimpleNamespace(registry=reg, actor="grandma"), now, now, "family")
    assert [e["summary"] for e in got] == ["钢琴课"]
    assert len(CAL.read_range(SimpleNamespace(registry=reg, actor="alex"), now, now, "family")) == 2


def test_course_find_hides_adult_courses_and_mail(reg, monkeypatch):
    # course_find bypassing the MyCity snapshot / searching Gmail for grandma → red
    monkeypatch.setattr(CF, "read_family", lambda ctx: lambda lo, hi: [])
    snap = {"status": "ok", "courses": [{"no": "1", "title": "Sam Yoga", "name": "YOGA", "uid": "u1",
                                         "sessions": [{"date": "2026-12-27", "start": "10:00", "end": "11:00",
                                                       "location": "", "address": ""}]}]}
    ctx = SimpleNamespace(registry=reg, actor="grandma", now=lambda: datetime(2026, 12, 24, 12, 0, tzinfo=home_tz()))
    mail = []
    res = CF.find_for("社区课", None, ctx, mycity=lambda: snap, mail=lambda t, d: mail.append(t) or {})
    assert res["found"] is False and "Sam Yoga" not in str(res) and mail == []


def _cfg(tmp_path, edit):
    d = tmp_path / "cfg"
    d.mkdir()
    for f in ("experts.toml", "machines.toml", "capabilities.toml", "actors.toml"):
        shutil.copy(REPO_CONFIG / f, d / f)
    p = d / "actors.toml"
    old, new = edit
    text = p.read_text(encoding="utf-8")
    assert old in text
    p.write_text(text.replace(old, new, 1), encoding="utf-8")
    return d


@pytest.mark.parametrize("edit,want", [
    (('"school.day_status",', '"school.day_status", "calendar.create_event",'), "may only hold kind=read"),
    (('profile = "mia_readonly"', 'profile = "nope"'), "profile nope is not registered"),
    (('can_invoke = false\nprofile', 'can_invoke = true\nprofile'), "must have can_invoke false"),
    (('child = "mia"', 'child = "ghost"'), "child ghost is not registered"),
])
def test_bad_profile_config_rejected(tmp_path, edit, want):
    # validation removed → red: write capabilities quietly enter the read-only profile
    with pytest.raises(C.ConfigError, match=want):
        C.load(_cfg(tmp_path, edit), check_handlers=False)


def test_load_people_reads_profiles():
    # load_people not reading profile → validation "not registered", mail sender recognition all breaks → red
    assert C.load_people().profile("mia_readonly") is not None


def test_design_doc_graph_matches():
    # graph changed without the docs → red
    import sys
    root = REPO_CONFIG.parent
    sys.path.insert(0, str(root / "services"))
    from feishu_bot import familyread
    from gideon.adapters import flowgraph as FG
    assert FG.doc_problem(familyread.build(), root / "docs/design/family-readonly.md", "family-read") is None


def test_replayed_request_id_never_hands_over_another_persons_result(reg, tmp_path, monkeypatch):
    # replay checks only capability and args → red: grandma reusing Alex's request_id gets the unfiltered result
    ex = _ex(reg, tmp_path, monkeypatch, [])
    args = {"start": "2026-12-25", "days": 1}
    first = ex.execute("calendar.events", args, principal_kind="feishu", principal_id=ALEX, request_id="r-1")
    assert first.status == "succeeded"
    stolen = ex.execute("calendar.events", args, principal_kind="feishu", principal_id=GRANDMA, request_id="r-1")
    assert stolen.status == "rejected" and stolen.receipt is None
    own = ex.execute("calendar.events", args, principal_kind="feishu", principal_id=GRANDMA, request_id="r-2")
    again = ex.execute("calendar.events", args, principal_kind="feishu", principal_id=GRANDMA, request_id="r-2")
    assert own.status == "succeeded" and again.status == "rejected"      # own ones are not replayed either: the receipt was filtered by the permissions of that time
    assert ex.execute("calendar.events", args, principal_kind="feishu", principal_id=ALEX,
                      request_id="r-1").receipt.replayed


@pytest.mark.parametrize("actor,harvests", [("grandma", 0), ("alex", 1)])
def test_routine_query_never_writes_shared_timetable_for_grandma(reg, monkeypatch, actor, harvests):
    # school.routine extracting and writing the timetable for the read-only profile → red: one question from grandma changes the table everyone reads
    from gideon.connectors import school_cache as SC
    from gideon.connectors import school_know as K
    ran = []
    monkeypatch.setattr(K, "default_routines", lambda: SimpleNamespace(find=lambda s: []))
    monkeypatch.setattr(SC, "default_cache", lambda: object())
    monkeypatch.setattr(K, "harvest", lambda *a, **k: ran.append(1) or {"searched": []})
    ctx = SimpleNamespace(registry=reg, actor=actor, now=lambda: datetime(2026, 12, 24, 12, 0, tzinfo=home_tz()))
    res = K.school_routine({"subject": "library"}, ctx)
    assert res["found"] is False and len(ran) == harvests
    assert ("learned automatically" in res["instruction"]) == (actor == "alex")


def test_course_snapshot_is_matched_by_who_is_registered(reg):
    # class name only in the snapshot → red: an adult's class reaches grandma, or Mia's English-titled class is hidden
    ctx = SimpleNamespace(registry=reg, actor="grandma")
    mine = {"summary": "Learn to Skate L3-5", "client": "Mia Lee"}
    theirs = {"summary": "钢琴课", "client": "Sam Lee"}
    assert readonly.visible_events(ctx, [mine, theirs]) == [mine]


@pytest.mark.parametrize("actor,judged", [("grandma", 0), ("alex", 1)])
def test_calendar_failure_does_not_page_alex_for_grandma(reg, monkeypatch, actor, judged):
    # a failed read for the read-only profile starting an agent diagnosis + Bark push → red
    seen = []
    monkeypatch.setattr(CAL.ha, "call", lambda ctx, payload: (_ for _ in ()).throw(OSError("down")))
    monkeypatch.setattr(CAL.CF, "judge", lambda **k: seen.append(1) or {"label": "x", "verdict": "y"})
    ctx = SimpleNamespace(registry=reg, actor=actor, now=lambda: datetime(2026, 12, 24, 12, 0, tzinfo=home_tz()))
    with pytest.raises((OSError, RuntimeError)):
        CAL.events({"start": datetime(2026, 12, 25).date(), "days": 1}, ctx)
    assert len(seen) == judged


def test_all_day_events_tell_the_model_the_last_day(reg, monkeypatch):
    # pitfall seen live: winter break end=01-06 (exclusive) read by the model as off through Jan 6 → red
    raw = [{"summary": "EC: Christmas Break", "start": {"date": "2026-12-16"}, "end": {"date": "2027-01-06"}}]
    monkeypatch.setattr(CAL.ha, "call", lambda ctx, payload: {"events": raw})
    now = datetime(2026, 12, 24, tzinfo=home_tz())
    [got] = CAL.read_range(SimpleNamespace(registry=reg, actor="grandma"), now, now, "school")
    assert got["last_day_inclusive"] == "2027-01-05" and got["end"][:10] == "2027-01-06"
    [plain] = CAL.read_range(SimpleNamespace(registry=reg, actor="alex"), now, now, "school")
    assert "last_day_inclusive" not in plain


def test_notes_are_dropped_from_events_matched_only_by_keyword(reg):
    # a class without a name handed out with its notes → red: an adult's own same-named class reaches grandma, notes included
    ctx = SimpleNamespace(registry=reg, actor="grandma")
    got = readonly.visible_events(ctx, _evs("钢琴课", "Mia 钢琴课", desc="private note"))
    assert [("description" in e) for e in got] == [False, True]


def test_llm_client_skips_catalog_when_told(monkeypatch):
    # catalog=False having no effect → red
    from gideon.gateway import capcatalog
    from gideon.gateway import llm as L
    calls = []
    monkeypatch.setattr(capcatalog, "inject", lambda m, **k: calls.append(1) or m)
    client = L.LocalLLM(SimpleNamespace(), client=object())
    monkeypatch.setattr(client, "_chat_once", lambda *a, **k: {"content": "好"})
    client.chat([{"role": "user", "content": "x"}], [], catalog=False)
    assert calls == []
    client.chat([{"role": "user", "content": "x"}], [])
    assert calls == [1]


def test_cache_search_does_not_transcribe_for_grandma(reg, monkeypatch):
    # the read-only profile's cached search converting images and writing the cache on the spot → red
    from gideon.connectors import school_cache as SC
    seen = []
    monkeypatch.setattr(SC, "lookup", lambda params, **k: seen.append(k["enrich"]) or {})
    for actor in ("grandma", "alex"):
        SC.cache_search({}, SimpleNamespace(registry=reg, actor=actor), cache=object(), enrich="fn")
    assert seen == [None, "fn"]


def test_routine_only_calls_listed_helpers_for_grandma(reg, monkeypatch):
    # still reachable via school.routine after removing course_find / day_status from the list → red
    narrowed = dataclasses.replace(reg, profiles=(dataclasses.replace(reg.profiles[0], capabilities=("school.routine",)),))
    ctx = SimpleNamespace(registry=narrowed, actor="grandma")
    assert not readonly.allows(ctx, "calendar.course_find") and not readonly.allows(ctx, "school.day_status")
    full = SimpleNamespace(registry=reg, actor="grandma")
    assert readonly.allows(full, "calendar.course_find") and not readonly.allows(full, "gmail.search")
    assert readonly.allows(SimpleNamespace(registry=narrowed, actor="alex"), "gmail.search")
