# -*- coding: utf-8 -*-
"""Notification funnel: category table loading / owner_push looks up the category / the client only goes through the executor.

Fails if the category->level lookup is removed (callers pick their own level), unregistered categories pass,
feishu mode silently falls back to Bark, or push_cli omits request_id / category. Fake ctx / fake subprocess, no network.
"""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from gideon import notifyclient, notifycat
from gideon.connectors import notify
from gideon.core.executor import BeforeEffectError


class _Ctx:
    store = None
    request_id = None


def _capture(monkeypatch):
    seen = []
    monkeypatch.setattr(notify, "send", lambda ctx, title, body, *, level="passive", group="gideon":
                        seen.append((title, level, group)) or {"ok": True, "status": 200, "code": 200})
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    return seen


def test_table_loads_and_every_category_is_well_formed():
    t = notifycat.load()
    assert t.mode == "bark"
    assert {"checkin.failed", "klasso", "dispatch", "usage.dashboard", "netsec.risk"} <= set(t.categories)
    for c in t.categories.values():
        assert c.tier in notifycat.TIERS and c.expert
        assert c.feishu_to == "dm" or c.thread or c.chat_id   # dedicated-group categories do not use a thread


def test_tiers_map_to_bark_levels():
    assert notifycat.get("checkin.failed").bark_level == "timeSensitive"
    assert notifycat.get("klasso").bark_level == "active"
    assert notifycat.get("dispatch").bark_level == "passive"


def test_kid_school_categories_go_to_exs_group_default_is_alex_only():
    # Fails if klasso / gmail.child / school go back to DMing Alex + Sam, or non-child gmail is sent to Sam
    exs = notifycat.get("exs").chat_id
    assert exs.startswith("oc_")
    for cid in ("klasso", "gmail.child", "school"):
        c = notifycat.get(cid)
        assert c.chat_id == exs and not c.notify_sam and c.bot == "elsa"
    assert notifycat.get("gmail").chat_id == "" and notifycat.get("gmail").notify_sam is False
    # Fails if the extracurricular-course category does not point at the child's course-notice group, points at the EXS group, switches bot, or DMs again
    course = notifycat.get("gmail.course")
    assert course.chat_id == "oc_example_course_group" != exs and not course.notify_sam and course.bot == "elsa"
    assert notifycat.get("dispatch").notify_sam is False


def test_owner_push_category_decides_level_and_group(monkeypatch):
    seen = _capture(monkeypatch)
    out = notify.owner_push({"title": "t", "body": "b", "category": "checkin.failed", "level": "passive"}, _Ctx())
    assert seen == [("t", "timeSensitive", "gideon-android")]     # the caller's level is overridden by the category table
    assert out["category"] == "checkin.failed" and out["tier"] == "urgent"


def test_owner_push_unknown_category_is_before_effect(monkeypatch):
    seen = _capture(monkeypatch)
    with pytest.raises(BeforeEffectError):
        notify.owner_push({"title": "t", "category": "nope"}, _Ctx())
    assert not seen


def test_feishu_mode_dm_missing_open_id_refuses_instead_of_silently_using_bark(monkeypatch, tmp_path):
    # With global mode=feishu and no Alex open_id configured for the system bot -> refuse (BeforeEffect); no Bark fallback, no guessing
    seen = _capture(monkeypatch)
    from dataclasses import replace
    t = notifycat.load()
    bots = {**t.bots, "system": replace(t.bots["system"], alex_union_id="", alex_open_id="")}
    monkeypatch.setattr(notifycat, "load", lambda d=None: replace(t, mode="feishu", bots=bots))
    monkeypatch.setattr("gideon.config.registry", lambda: SimpleNamespace(principals=[]))
    with pytest.raises(BeforeEffectError):
        notify.owner_push({"title": "t", "category": "dispatch"}, _Ctx())
    assert not seen


def test_bad_table_is_rejected(tmp_path):
    (tmp_path / "notify.toml").write_text('[channel]\nmode="bark"\n[tier.urgent]\nbark_level="x"\n', encoding="utf-8")
    with pytest.raises(notifycat.NotifyConfigError):
        notifycat.load(tmp_path)


def test_push_cli_runs_executor_capability_with_request_id_and_category():
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return SimpleNamespace(returncode=0)
    # Chinese title/body: push content is Chinese for the family.
    r = notifyclient.push_cli("title", "body", "usage.dashboard", "rid-1", force=True, run=run)
    assert r["ok"] and r["request_id"] == "rid-1"
    argv = calls[0]
    assert argv[1:3] == ["run", "notify.owner_push"] and argv[0].endswith("bin/gideon")
    assert {"title=title", "body=body", "category=usage.dashboard", "force=true"} <= set(argv)
    assert argv[-2:] == ["--request-id", "rid-1"]


def test_push_cli_never_raises():
    def boom(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)
    r = notifyclient.push_cli("t", "b", "dispatch", run=boom)
    assert r["ok"] is False and r["status"] == "error"


def test_relay_push_passive_goes_through_client_with_category(monkeypatch):
    from gideon.dev import relay
    seen = []
    monkeypatch.setattr(notifyclient, "push", lambda title, body, category, **k: seen.append(category) or "succeeded")
    assert relay.push_passive("t", "b") == "" and relay.push_passive("t", "b", "dispatch") == ""
    assert seen == ["dev.session", "dispatch"]
    monkeypatch.setattr(notifyclient, "push", lambda *a, **k: "failed")
    assert "failed" in relay.push_passive("t", "b")


def test_push_forwards_feishu_params(monkeypatch):
    # Fails if service / images / to / real are dropped in the client layer (breaks klasso images and per-person EXS resends)
    from gideon import config as C
    from gideon.core import executor as E
    seen = {}

    class Ex:
        def __init__(self, *a):
            pass

        def execute(self, cap, params, **kw):
            seen.update(params, rid=kw["request_id"])
            return SimpleNamespace(status="succeeded", message="")
    monkeypatch.setattr(E, "Executor", Ex)
    monkeypatch.setattr(C, "load", lambda: None)
    monkeypatch.setattr("gideon.core.store.Store", lambda: None)
    assert notifyclient.push("t", "b", "klasso", "r", service="s", images=[("/p.jpg", "c")], to="sam", real=True, alias="") == "succeeded"
    assert seen["service"] == "s" and seen["to"] == "sam" and seen["real"] is True and seen["images"] == '[["/p.jpg", "c"]]'


def test_production_table_mode_is_feishu():
    """The production table uses Feishu (conftest pins the default load to bark, so read the real table by passing the dir); fails if switched back to bark."""
    from gideon import config as C
    assert notifycat.load(C.config_dir()).mode == "feishu"


def test_push_cli_passes_evidence_files_as_json():
    # Fails if the check-in run's screenshots are not passed to the executor (notify_ctx would lack evidence_sha, so screenshots never count as fix evidence)
    import json
    calls = []
    notifyclient.push_cli("t", "b", "checkin.failed", "rid-2", run=lambda argv, **kw: calls.append(argv) or SimpleNamespace(returncode=0),
                          evidence_files=["/s/wandou_a.png"])
    arg = next(a for a in calls[0] if a.startswith("evidence_files="))
    assert json.loads(arg.split("=", 1)[1]) == ["/s/wandou_a.png"]
    notifyclient.push_cli("t", "b", "checkin.failed", "rid-3", run=lambda argv, **kw: calls.append(argv) or SimpleNamespace(returncode=0))
    assert not any(a.startswith("evidence_files=") for a in calls[1])
