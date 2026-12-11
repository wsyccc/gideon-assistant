# -*- coding: utf-8 -*-
"""On-demand onboarding: for catalog hits that are available/configured/unsupported (not yet a Gideon capability), code decides
who acts next; ⛔ never left to an expert LLM to guess. Executors are all fakes; no real Bark / DB (tests/conftest.py seals the network).
Catalog rows, Bark texts and spoken replies below are owner-facing Chinese by design."""
from __future__ import annotations

import threading
import time

from gideon.core.executor import Outcome
from gideon.dev import onboard as OB

TESLA_FLEET = {"id": "ha:tesla_fleet", "expert": "gideon-ha", "item": "Tesla Fleet", "status": "available",
              "category": "vehicle,energy", "requires": "云账号(多数走 OAuth 或 API key,具体看该集成文档)"}
HACS_TESLA = {"id": "ha:hacs_integration_alandtse_tesla", "expert": "gideon-ha", "item": "alandtse/tesla",
             "status": "available", "category": "hacs.integration",
             "requires": "先装 HACS 商店 · 该仓库自己可能还要 API key / OAuth(看仓库文档)"}
NAS_CONFIGURED = {"id": "nas:ActiveBackup", "expert": "gideon-nas", "item": "Active Backup for Business",
                  "status": "configured", "category": "dsm_package", "requires": ""}
UNSUPPORTED_ROW = {"id": "calendar:find_my_sharing", "expert": "gideon-calendar", "item": "Find My 位置共享",
                   "status": "unsupported", "category": "", "requires": "没有官方 API,只能逆向私有协议,风险高不建议接"}
ENABLED_ROW = {"id": "hosts:netsec.status", "expert": "gideon-hosts", "item": "netsec.status", "status": "enabled",
              "category": "gideon_capability", "requires": ""}


# ---------------- plan(): four statuses → four actions ----------------

def test_plan_available_ha_integration_needs_human_with_generic_steps():
    p = OB.plan(TESLA_FLEET)
    assert p.action == "needs_human"
    # Red when: the precise tesla_fleet steps in KNOWN_STEPS aren't used (falls back to a vague "see the docs")
    assert "developer.tesla.com" in p.bark_body and "好了" in p.bark_body


def test_plan_unknown_domain_falls_back_to_generic_requires_text():
    # Red when: for integrations without hand-written steps, the generic text omits the requires field computed by the catalog
    row = {"id": "ha:powerwall", "item": "Tesla Powerwall", "status": "available", "category": "energy",
          "requires": "同一局域网内的硬件/设备"}
    p = OB.plan(row)
    assert p.action == "needs_human" and "同一局域网内的硬件/设备" in p.bark_body
    assert "developer.tesla.com" not in p.bark_body       # Tesla Fleet-specific steps must not leak into other integrations


def test_plan_hacs_item_mentions_hacs_store_not_the_generic_integration_text():
    p = OB.plan(HACS_TESLA)
    assert p.action == "needs_human" and "HACS" in p.bark_body
    assert "设备与服务" not in p.bark_body                 # the official-integration path ("Devices & services") must not appear in HACS steps


def test_plan_configured_needs_dev_not_alex():
    # Red when: status=configured (already configured in the system) is pushed to the owner via Bark — that's gideon-dev's job
    p = OB.plan(NAS_CONFIGURED)
    assert p.action == "needs_dev" and p.bark_body == "" and "gideon-dev" in p.summary


def test_plan_unsupported_explains_why_not_asking_alex_to_do_anything():
    p = OB.plan(UNSUPPORTED_ROW)
    assert p.action == "unsupported" and p.bark_body == ""
    assert "没有官方 API" in p.summary


def test_plan_enabled_is_a_defensive_noop_branch():
    # Normally unreachable (say() already excludes by category), but plan() should still give a sensible answer
    p = OB.plan(ENABLED_ROW)
    assert p.action == "connected"


# ---------------- request(): really pushes Bark, with dedup ----------------

class FakeExecutor:
    def __init__(self, status="succeeded"):
        self.status = status
        self.calls: list[tuple] = []

    def execute(self, cap_id, params, *, principal_kind, principal_id, request_id=None):
        self.calls.append((cap_id, params, principal_kind, principal_id, request_id))
        return Outcome(self.status, cap_id)


class ReplayingFakeExecutor:
    """Closer to the real `core.executor.Executor` than `FakeExecutor`: the same `request_id` a second time returns
    the first receipt unchanged, ⛔ without rerunning the handler (the real executor is idempotent by request_id; `store.begin()` returns
    the existing receipt for a known request_id). `results` are the statuses returned by the real handler calls, in order."""

    def __init__(self, results):
        self.results = list(results)
        self.seen: dict[str, Outcome] = {}
        self.calls: list[tuple] = []

    def execute(self, cap_id, params, *, principal_kind, principal_id, request_id=None):
        self.calls.append((cap_id, params, principal_kind, principal_id, request_id))
        if request_id in self.seen:
            return self.seen[request_id]
        out = Outcome(self.results.pop(0), cap_id)
        self.seen[request_id] = out
        return out


def test_request_sends_bark_for_a_needs_human_item(tmp_path):
    ex = FakeExecutor()
    out = OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert out.action == "needs_human" and out.bark_sent and not out.already_asked
    assert len(ex.calls) == 1
    cap_id, params, pk, pid, rid = ex.calls[0]
    assert cap_id == "notify.owner_push" and pk == "cli" and pid == "alex"
    assert "Tesla Fleet" in params["title"] and rid.startswith("onboard-ha:tesla_fleet-")


def test_request_does_not_repush_the_same_unresolved_question(tmp_path):
    ex = FakeExecutor()
    OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    out2 = OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    # Red when: the same unresolved problem (bark_body unchanged) is pushed again — once recorded locally, the executor must not be called again
    assert len(ex.calls) == 1
    assert out2.already_asked and not out2.bark_sent


def test_request_repushes_when_the_steps_text_changes(tmp_path, monkeypatch):
    ex = FakeExecutor()
    OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    # Simulate "more precise steps were later added for this domain": KNOWN_STEPS changed → bark_body changed → re-pushed as a new question
    monkeypatch.setitem(OB.KNOWN_STEPS, "tesla_fleet", "新的更精确的步骤,好了")
    out2 = OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert len(ex.calls) == 2 and out2.bark_sent and not out2.already_asked


def test_request_clears_the_record_once_it_stops_needing_a_human(tmp_path):
    ex = FakeExecutor()
    OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert OB._read(OB._asked_path(tmp_path))          # recorded
    # The owner finished; on the next catalog refresh this entry's status becomes configured
    configured_now = {**TESLA_FLEET, "status": "configured"}
    OB.request(configured_now, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert not OB._read(OB._asked_path(tmp_path))      # cleared; switching back to available is a new question
    out3 = OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert out3.bark_sent and len(ex.calls) == 2        # first + this one; the configured round didn't push


def test_request_unknown_push_result_still_counts_as_asked_not_retried(tmp_path):
    # As in svchealth: an unclear result (unknown) is also recorded as "already asked", ⛔ not rerun — not proof it wasn't delivered, just no repeat nagging
    ex = FakeExecutor(status="unknown")
    out = OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert out.bark_sent  # unknown also counts as "handled this time"
    out2 = OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert len(ex.calls) == 1 and out2.already_asked


def test_request_failed_push_is_not_recorded_so_it_can_retry_next_time(tmp_path):
    ex = FakeExecutor(status="failed")
    out = OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert not out.bark_sent
    out2 = OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert len(ex.calls) == 2 and not out2.already_asked      # not delivered → try again next time


def test_request_retry_after_a_real_failure_uses_a_fresh_request_id_and_actually_retries(tmp_path):
    # Red when: a retry after failure reuses the same request_id — the real Executor is idempotent by request_id and replays the first
    # failed receipt, the handler never really reruns, and "not delivered → not recorded → retry next time" is decoration
    # (FakeExecutor was too fake — it always called the handler — which hid this)
    ex = ReplayingFakeExecutor(["failed", "succeeded"])
    out1 = OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert not out1.bark_sent
    out2 = OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert out2.bark_sent      # really rerun (not a replay of the first failed receipt)
    rid1, rid2 = ex.calls[0][-1], ex.calls[1][-1]
    assert rid1 != rid2


def test_request_reuses_the_pending_rid_after_a_crash_instead_of_resending(tmp_path):
    # Simulate "process killed after Bark was really pushed but before the final result was recorded in asked.json": the state file keeps the pending rid
    # pre-written before the executor call, and the executor already recorded succeeded for that rid. Red when: this call generates
    # a brand-new random rid (ignoring the pending rid) — a new request to the executor, which would really push again
    # (the crash window opened by the random-rid fix itself).
    ex = ReplayingFakeExecutor([])          # empty list: reaching the "first call" branch would fail on .pop(0)
    p = OB.plan(TESLA_FLEET)
    pending_rid = "onboard-ha:tesla_fleet-deadbeef-cafef00d"
    ex.seen[pending_rid] = Outcome("succeeded", "notify.owner_push")   # the executor recorded this long ago
    OB._write(OB._asked_path(tmp_path), {"ha:tesla_fleet": {"body": p.bark_body, "rid": pending_rid}})
    out = OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert out.bark_sent
    assert ex.calls[0][-1] == pending_rid   # reused the same rid instead of a new one


def test_request_does_not_discard_a_pending_rid_that_is_still_running(tmp_path):
    # Red when: an executor `running` result (process crashed while the handler was really executing; receipt undecided) is treated as "confirmed failure"
    # and the pending rid is cleared — the next call would generate a new rid, and if that attempt later succeeded, the same thing would be pushed twice
    # (found in a later review round).
    ex = ReplayingFakeExecutor(["running"])
    out = OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert not out.bark_sent
    state = OB._read(OB._asked_path(tmp_path))
    rid_after_running = state["ha:tesla_fleet"]["rid"]
    # Call again: should reuse the same pending rid (not cleared as a failure), not generate a new one
    ex.results.append("succeeded")
    ex.seen.pop(rid_after_running, None)        # make this call really ask the executor again (simulating that it now has a verdict)
    out2 = OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert out2.bark_sent
    assert ex.calls[1][-1] == rid_after_running


def test_request_treats_a_non_dict_state_entry_as_never_asked(tmp_path):
    # Red when: the state file entry for this item_id is an old format (a plain string) or a broken value and reading it
    # raises AttributeError on `.get("body")` instead of treating it as "never asked".
    OB._write(OB._asked_path(tmp_path), {"ha:tesla_fleet": "一个旧格式/坏掉的字符串值"})
    ex = FakeExecutor()
    out = OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert out.bark_sent and not out.already_asked


def test_request_configured_and_unsupported_never_touch_the_executor(tmp_path):
    ex = FakeExecutor()
    OB.request(NAS_CONFIGURED, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    OB.request(UNSUPPORTED_ROW, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path)
    assert ex.calls == []


class SlowFakeExecutor:
    """`.execute()` sleeps deliberately to widen the window where two calls both read "not asked yet"."""

    def __init__(self):
        self.calls: list[str] = []

    def execute(self, cap_id, params, *, principal_kind, principal_id, request_id=None):
        time.sleep(0.05)
        self.calls.append(request_id)
        return Outcome("succeeded", cap_id)


def test_request_is_safe_under_concurrent_calls_for_the_same_item(tmp_path):
    # Red when: two nearly simultaneous calls both read "this item hasn't been asked" and each really push Bark —
    # the random request_id fix (previous test) opened this concurrency window; the old
    # deterministic request_id accidentally relied on executor idempotency to block it, so with a random suffix `_file_lock` must
    # serialize "read state → push → write state" itself, without counting on the executor layer.
    ex = SlowFakeExecutor()
    results: list[OB.OnboardOutcome] = []

    def run():
        results.append(OB.request(TESLA_FLEET, executor=ex, principal_kind="cli", principal_id="alex", d=tmp_path))

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ex.calls) == 1                                     # really pushed only once
    assert sum(1 for r in results if r.bark_sent) == 1
    assert sum(1 for r in results if r.already_asked) == 1        # the other should queue behind and see "already asked"


# ---------------- narrate(): the sentence spoken to the owner ----------------

def test_narrate_includes_the_concrete_steps_not_just_a_push_confirmation():
    # Red when: the reply only says "pushed" without the steps — the owner is often waiting for exactly this; Bark is only a backup channel
    out = OB.OnboardOutcome("ha:tesla_fleet", "needs_human", "Tesla Fleet 官方支持,但系统里还没配。",
                            detail="去 developer.tesla.com……", bark_sent=True)
    text = OB.narrate(out)
    assert "developer.tesla.com" in text and "已经推送" in text


def test_narrate_says_push_failed_when_it_did():
    out = OB.OnboardOutcome("ha:tesla_fleet", "needs_human", "Tesla Fleet 官方支持,但系统里还没配。",
                            detail="去 developer.tesla.com……", bark_sent=False)
    text = OB.narrate(out)
    assert "没发出去" in text and "developer.tesla.com" in text


def test_narrate_already_asked_says_still_waiting():
    out = OB.OnboardOutcome("ha:tesla_fleet", "needs_human", "Tesla Fleet 官方支持,但系统里还没配。",
                            detail="去 developer.tesla.com……", already_asked=True)
    assert "还在等" in OB.narrate(out)


def test_narrate_non_human_actions_are_just_the_summary():
    for action in ("connected", "needs_dev", "unsupported"):
        out = OB.OnboardOutcome("x", action, "一句话状态")
        assert OB.narrate(out) == "一句话状态"
