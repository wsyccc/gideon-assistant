# -*- coding: utf-8 -*-
"""calendar-tz-audit cron: push only on mismatch, once per batch (stable request_id); audit failure exits non-zero."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location("tz_audit", Path(__file__).with_name("audit.py"))
A = importlib.util.module_from_spec(spec)
spec.loader.exec_module(A)

# Test data: family event titles (Chinese by design).
BAD = [{"uid": "u1", "summary": "钢琴课", "diverges_at": "2026-11-01T09:00:00+00:00"},
       {"uid": "u2", "summary": "接 Mia 放学", "diverges_at": "2026-11-01T09:00:00+00:00"}]


def fake_exec(result=None, status="succeeded", fixed=False):
    """fixed=True: the recheck after to_utc is empty. calls records the capabilities invoked."""
    calls = []

    def ex(cap, params, rid):
        calls.append((cap, params))
        r = result
        if fixed and cap == "calendar.audit_timezone" and any(c[0] == "calendar.to_utc" for c in calls):
            r = {"checked_vtimezones": 3, "mismatched": []}
        return SimpleNamespace(status=status, message="x", receipt=SimpleNamespace(result=r))
    ex.calls = calls
    return ex


def test_no_mismatch_means_no_push():
    # Fails if: Bark is pushed even with no issues (daily noise for the owner)
    pushed = []
    rc = A.run(fake_exec({"checked_vtimezones": 3, "mismatched": []}), lambda *a: pushed.append(a) or "succeeded")
    assert rc == 0 and pushed == []


def test_mismatch_pushes_once_per_distinct_set_with_stable_request_id():
    # Fails if: request_id carries a timestamp (same batch pushed daily), or a changed set reuses the old id (new issues missed)
    pushed = []
    push = lambda t, b, rid: pushed.append((t, b, rid)) or "succeeded"
    ex = fake_exec({"checked_vtimezones": 3, "mismatched": BAD})
    assert A.run(ex, push) == 0 and A.run(ex, push) == 0
    assert pushed[0][2] == pushed[1][2] and "钢琴课" in pushed[0][1] and "2026-11-01" in pushed[0][1]
    assert A.request_id_for(BAD[:1]) != A.request_id_for(BAD)
    assert A.request_id_for(BAD) == A.request_id_for(list(reversed(BAD)))


def test_audit_failure_exits_nonzero_without_push():
    # Fails if: the audit itself fails (HA / iCloud unreachable) yet returns 0, hiding it from service-health
    pushed = []
    assert A.run(fake_exec(None, "failed"), lambda *a: pushed.append(a)) == 1 and pushed == []


def test_registered_service_calendar_tz_audit():
    # Fails if: the calendar-tz-audit cron is not registered in config/services.toml (default host: server)
    from gideon.dev import deploy as D
    sv = {s.id: s for s in D.load_services(Path(__file__).resolve().parents[2])}["calendar-tz-audit"]
    assert sv.host == "server" and sv.kind == "cron" and "services/calendar_tz_audit/audit.py" in sv.command


def test_replayed_request_id_counts_as_notified(capsys):
    # Fails if: a used request_id is treated as failure -> rc=1 and service-health stays red
    ex = fake_exec({"checked_vtimezones": 3, "mismatched": BAD})
    assert A.run(ex, lambda *a: "replayed") == 0
    assert "already notified" in capsys.readouterr().out
    assert A.run(ex, lambda *a: "rejected") == 1       # other rejections still count as failure


def test_auto_converts_to_utc_and_skips_push_when_fixed():
    # Fails if: old-timezone events are only pushed, not converted; or pushed after a successful conversion
    pushed = []
    ex = fake_exec({"checked_vtimezones": 3, "mismatched": BAD}, fixed=True)
    assert A.run(ex, lambda *a: pushed.append(a) or "succeeded") == 0 and pushed == []
    assert sorted(p["uid"] for c, p in ex.calls if c == "calendar.to_utc") == ["u1", "u2"]


def test_conversion_failure_still_pushes():
    # Fails if: still mismatched after conversion but not pushed
    pushed = []
    assert A.run(fake_exec({"checked_vtimezones": 3, "mismatched": BAD}), lambda *a: pushed.append(a) or "succeeded") == 0
    assert pushed


def test_replay_detection_accepts_original_and_translated_text():
    assert A._is_replay("request_id r 已用于另一个请求") and A._is_replay("request_id r already used by another request")
    assert not A._is_replay("x") and not A._is_replay(None)
