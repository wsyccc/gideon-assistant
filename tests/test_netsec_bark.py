# -*- coding: utf-8 -*-
"""Sweep Bark delivery goes through Gideon's own bark_push (no dev-harness dependency); behaviour (title / body / level /
ok=False on failure so the sweep and triage keep retrying) is unchanged, and the device key never appears in return values.

Fake urlopen + temporary env files throughout; no network (conftest network seal).
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

from gideon.node import bark_push

ROOT = Path(__file__).resolve().parents[1]
SVC = ROOT / "services" / "home_network_monitor"
KEY = "DEVKEY-must-not-leak"
BASE = "http://127.0.0.1:18080"
ALERT = {"level": "WARNING", "kind": "ssh_success_outside_baseline", "details": {"source": "1.2.3.4"}}


def _load(name):
    sys.path.insert(0, str(SVC))
    spec = importlib.util.spec_from_file_location(f"_tb_{name}", SVC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BN = _load("bark_notify")
TR = _load("triage")


class _Resp(io.BytesIO):
    def __init__(self, data, status=200):
        super().__init__(json.dumps(data).encode())
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(code=200, status=200, exc=None):
    calls = []

    def urlopen(req, timeout=None):
        calls.append({"url": req.full_url, "payload": json.loads(req.data.decode()), "timeout": timeout})
        if exc:
            raise exc
        return _Resp({"code": code}, status)
    urlopen.calls = calls
    return urlopen


@pytest.fixture
def env_file(tmp_path):
    f = tmp_path / "bark.env"
    f.write_text(f"# x\nBARK_BASE='{BASE}/'\nBARK_DEVICE_KEY={KEY}\n")
    return f


# ---------- bark_push.push (called directly on the server) ----------

def test_push_posts_to_own_bark_server(env_file):
    # Fails when: request format changes / group or level missing / trailing slash not stripped from the URL
    uo = fake_urlopen()
    r = bark_push.push("标题", "正文", group="home-network", level="active", env_file=str(env_file), timeout=8, urlopen=uo)
    assert r["ok"] is True
    c = uo.calls[0]
    assert c["url"] == BASE + "/push" and c["timeout"] == 8
    assert c["payload"] == {"device_key": KEY, "title": "标题", "body": "正文", "group": "home-network", "level": "active"}
    assert KEY not in json.dumps(r)


def test_push_rejected_is_not_ok(env_file):
    # Fails when: a non-200 from bark-server counts as success (the sweep would mark undelivered alerts as pushed)
    r = bark_push.push("t", "b", level="passive", env_file=str(env_file), urlopen=fake_urlopen(code=400))
    assert r["ok"] is False and r["reason"]


def test_push_transport_error_never_leaks_key(env_file):
    # Fails when: the exception string (may contain URL / key) is returned verbatim
    r = bark_push.push("t", "b", level="active", env_file=str(env_file),
                       urlopen=fake_urlopen(exc=OSError(f"connect {BASE}/{KEY} failed")))
    assert r == {"ok": False, "reason": "OSError"}


def test_push_missing_config_or_file_is_ok_false(tmp_path):
    # Fails when: missing config raises or counts as success
    empty = tmp_path / "e.env"
    empty.write_text("BARK_BASE=\n")
    uo = fake_urlopen()
    assert bark_push.push("t", "b", env_file=str(empty), urlopen=uo) == {"ok": False, "reason": bark_push.NO_CONFIG}
    r = bark_push.push("t", "b", env_file=str(tmp_path / "nope.env"), urlopen=uo)
    assert r["ok"] is False and "FileNotFoundError" in r["reason"]
    assert uo.calls == []


def test_push_rejects_bad_level(env_file):
    uo = fake_urlopen()
    assert bark_push.push("t", "b", level="loud", env_file=str(env_file), urlopen=uo)["ok"] is False
    assert uo.calls == []


# ---------- Sweep wiring (via the executor's notify.owner_push, not bark_push directly) ----------

def _fake_push(monkeypatch, status="succeeded"):
    from gideon import notifyclient
    seen = []
    monkeypatch.setattr(notifyclient, "push",
                        lambda title, body, category, request_id=None, force=False: seen.append((title, category, force)) or status)
    return seen


def test_gideon_sender_goes_through_executor_with_category(monkeypatch):
    # Fails when: the sweep calls bark_push directly again, passes the wrong category (active = real risk / passive = recovery or
    # uncertain), or drops force
    seen = _fake_push(monkeypatch)
    send = BN.gideon_sender({})
    assert send("T", "B", "passive") == {"ok": True, "reason": None}
    assert send("T", "B", "active")["ok"] is True
    assert seen == [("T", "netsec.minor", True), ("T", "netsec.risk", True)]


def test_gideon_sender_failure_is_not_ok(monkeypatch):
    _fake_push(monkeypatch, status="failed")
    assert BN.gideon_sender({})("T", "B", "active") == {"ok": False, "reason": "owner_push failed"}


def test_dispatch_default_sender_end_to_end(monkeypatch):
    # Fails when: without an injected sender (the real server path) nothing is sent, or a failure is marked pushed and never retried
    from gideon import notifyclient
    seen = _fake_push(monkeypatch, status="failed")
    delivery, state = BN.dispatch([ALERT], {}, {}, 1000.0)
    assert seen[0][1] == "netsec.risk"
    assert delivery["delivery_failed"] and not next(iter(state["incidents"].values()))["notified"]
    monkeypatch.setattr(notifyclient, "push", lambda *a, **k: "succeeded")
    delivery, state = BN.dispatch([ALERT], state, {}, 1300.0)         # delivered on the next round's retry
    assert not delivery["delivery_failed"] and next(iter(state["incidents"].values()))["notified"]


def test_triage_default_sender_failure_keeps_queue(monkeypatch, tmp_path):
    # Fails when: a failed push after triage deletes the queue (alert lost)
    from gideon.agents.runner import AgentResult, Attempt
    (tmp_path / "state").mkdir()
    (tmp_path / "config.json").write_text(json.dumps({"bark": {"enabled": True}}))
    tri = {"triage": {"enabled": True, "queue_dir": str(tmp_path / "state" / "triage-queue"),
                      "decisions_file": str(tmp_path / "state" / "triage-decisions.json")}}
    BN.dispatch([ALERT], {}, tri, 1000.0, sender=lambda *a: {"ok": True})
    down = lambda task: AgentResult(ok=False, attempts=[Attempt("qwen", "unavailable")])  # noqa: E731
    _fake_push(monkeypatch, status="failed")
    assert TR.process(tmp_path, agent=down) == []
    assert len(list((tmp_path / "state" / "triage-queue").glob("*.json"))) == 1


def test_netsec_no_longer_references_dev_harness():
    # Fails when: sweep code / runtime config borrows dev-harness's barkpush again
    for f in ("bark_notify.py", "monitor.py", "triage.py", "config.json", "rules-reference.json"):
        text = (SVC / f).read_text()
        for bad in ("acme_auto", "barkpush", "DEV_HARNESS_", "helper_file"):
            assert bad not in text, (f, bad)


# ---------- Read only the local bark.env cache of the secrets table; no fallback to the legacy ai_usage/.env ----------
def test_default_config_reads_only_secret_cache(tmp_path, monkeypatch):
    # Fails when: config() does not read the cache by default, or falls back to retired originals such as ai_usage/.env when
    # the cache is missing (a fallback = a second source of truth besides the secrets table, hiding a lost cache)
    new = tmp_path / "bark.env"
    new.write_text("BARK_BASE=http://new\nBARK_DEVICE_KEY=knew\n")
    monkeypatch.setattr(bark_push, "ENV_FILE", str(new))
    assert bark_push.config() == ("http://new", "knew")
    assert not hasattr(bark_push, "LEGACY_ENV_FILE")
    assert "services/ai_usage/.env" not in Path(bark_push.__file__).read_text()
    new.unlink()
    r = bark_push.push("t", "b", urlopen=lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not send")))
    assert r["ok"] is False and "FileNotFoundError" in r["reason"]


def test_bark_env_is_known_secret():
    from gideon import secretstore as SS
    assert SS.KNOWN["bark.env"].endswith("/.config/gideon/bark.env")
