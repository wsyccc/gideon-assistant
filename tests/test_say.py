# -*- coding: utf-8 -*-
"""Concierge one-sentence routing: candidate experts come from catalog search (code decides), run_agent picks one
of them and a real session is dispatched (same as bin/gideon-dev ask); if none can be picked, reply directly.
All fake db / fake run_agent / fake ask; no real model.

Chinese sentences and replies below are test inputs/outputs of the Chinese concierge (Chinese by design)."""
from __future__ import annotations

import tomllib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon import config as C
from gideon.adapters import flowgraph as FG
from gideon.agents.runner import AgentResult, Attempt
from gideon.core.executor import Outcome
from gideon.dev import ask as ASK
from gideon.dev import backlogdb as BD
from gideon.dev import catalog_aliases as AL
from gideon.dev import onboard as OB
from gideon.gateway import say as SAY

ROOT = Path(__file__).resolve().parents[1]


def _reg():
    return C.Registry(
        experts=(), capabilities=(), machines=(),
        actors=(C.Actor(id="alex", name="Alex", role="owner", aliases=("Alex",), can_invoke=True),
                C.Actor(id="mia", name="Mia", role="child", aliases=("Mia",), can_invoke=False)),
        principals=(C.Principal(kind="cli", id="alex", actor="alex"),
                    C.Principal(kind="cli", id="mia", actor="mia")))


# ---------------- search_terms / n-grams (a natural sentence has no spaces; catalog_aliases.expand alone finds no literal words) ----------------

def test_ngram_surfaces_literal_words_from_a_plain_sentence():
    # Fails if: for a sentence without spaces, literal catalog words (网络 "network", 打卡 "check-in") are not search terms.
    # (Weight must be 0: recall only, no ranking; see test_ngram_noise_does_not_outrank_a_real_enabled_hit.)
    terms = dict(SAY.search_terms("家里网络有没有异常"))
    assert terms.get("网络") == 0
    terms2 = dict(SAY.search_terms("下周二打卡跑了吗"))
    assert terms2.get("打卡") == 0


def test_search_terms_keeps_higher_weight_from_alias_expand():
    # Fails if: n-grams override brand / concept weights computed by catalog_aliases.expand
    terms = dict(SAY.search_terms("特斯拉电量"))
    assert terms["tesla"] == AL.BRAND_WEIGHT          # brand weight far above the n-gram weight of 0


def test_empty_text_has_no_terms():
    assert SAY.search_terms("") == []


# ---------------- candidate_experts: dedupe, ordering, per-expert / total caps ----------------

STATUS_RANK = {"enabled": 0, "configured": 1, "available": 2, "unsupported": 3}


class FakeDb:
    """Simulates catalog.CatalogDb.search(): a row is selected if any term is a substring of row['search_text'] (the
    real one is an ILIKE WHERE, independent of weight); score = sum of matched term weights (weight-0 terms select
    but add nothing). With `per_expert`, rows are first grouped per expert keeping the top N by tie-break, then sorted
    and truncated, matching the window-function behaviour of `catalog.CatalogDb.search`
    (see test_candidate_experts_big_expert_does_not_starve_a_small_one)."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    @staticmethod
    def _tie(r):
        return (STATUS_RANK.get(r["status"], 9), r["expert"], r["item"])

    def search(self, terms, *, limit=60, per_expert=None):
        self.calls.append((terms, per_expert))
        scored = []
        for r in self.rows:
            hit = [w for t, w in terms if t in r["search_text"]]
            if hit:
                scored.append((sum(hit), r))
        if per_expert:
            by_expert: dict[str, list] = {}
            for sr in scored:
                by_expert.setdefault(sr[1]["expert"], []).append(sr)
            scored = []
            for group in by_expert.values():
                group.sort(key=lambda sr: (-sr[0], self._tie(sr[1])))
                scored += group[:per_expert]
        scored.sort(key=lambda sr: (-sr[0], self._tie(sr[1])))
        return [{k: v for k, v in r.items() if k != "search_text"} for _, r in scored[:limit]]


NETSEC_ROW = {"id": "hosts:cap_netsec.status", "expert": "gideon-hosts", "item": "netsec.status",
              "summary": "家庭网络安全巡检现状", "status": "enabled", "requires": "",
              "search_text": "netsec.status 家庭网络安全巡检现状"}
CHECKIN_ROW = {"id": "android:cap_android.checkin_status", "expert": "gideon-android",
               "item": "android.checkin_status", "summary": "豌豆/悟空打卡现状", "status": "enabled",
               "requires": "", "search_text": "android.checkin_status 豌豆/悟空打卡现状"}
#: Real-world noise: many HA integrations' `requires` text contains boilerplate, and the generic bigram 没有 ("none") from the
#: sentence matches it. If n-grams scored, this configured noise row (matching 网络 + 没有) would outrank the enabled
#: row that should be first (matching only 网络).
NOISE_ROW = {"id": "ha:backup", "expert": "gideon-ha", "item": "Backup", "status": "configured",
             "requires": "", "search_text": "Backup 网络设备 · 本地计算 只能 YAML 配置(没有图形向导)"}


def test_candidate_experts_none_db_is_empty_not_an_error():
    assert SAY.candidate_experts(None, "随便问点什么") == []


def test_candidate_experts_routes_network_question_to_hosts():
    # Reference: a live search for 网络 异常 ("network error") ranks hosts:cap_netsec.status first
    db = FakeDb([NETSEC_ROW, CHECKIN_ROW])
    cands = SAY.candidate_experts(db, "家里网络有没有异常")
    assert cands and cands[0][0] == "gideon-hosts"
    assert cands[0][1][0]["id"] == "hosts:cap_netsec.status"


def test_candidate_experts_routes_checkin_question_to_android():
    db = FakeDb([NETSEC_ROW, CHECKIN_ROW])
    cands = SAY.candidate_experts(db, "下周二打卡跑了吗")
    assert cands and cands[0][0] == "gideon-android"


def test_candidate_experts_no_hits_is_empty():
    db = FakeDb([NETSEC_ROW, CHECKIN_ROW])
    assert SAY.candidate_experts(db, "完全不相关的词組合zzz") == []


def test_ngram_noise_does_not_outrank_a_real_enabled_hit():
    # Fails if: n-grams contribute to the score (set the n-gram weight back to non-zero and this fails): the generic
    # bigram 没有 hits an unrelated configured noise row which then outranks the enabled row that should be first.
    db = FakeDb([NETSEC_ROW, NOISE_ROW])
    cands = SAY.candidate_experts(db, "家里网络有没有异常")
    assert cands[0][0] == "gideon-hosts"


def test_candidate_experts_passes_per_expert_cap_to_search():
    # Fails if: candidate_experts stops passing per_expert to db.search (back to only the outer limit)
    db = FakeDb([NETSEC_ROW])
    SAY.candidate_experts(db, "家里网络有没有异常")
    assert db.calls[-1][1] == SAY.HITS_PER_CANDIDATE


def test_candidate_experts_big_expert_does_not_starve_a_small_one():
    # Fails if: db.search does not cap per expert. Entry counts are very uneven (gideon-ha has thousands, others
    # dozens); weight-0 recall terms match widely, so a plain LIMIT is filled by the largest expert and small relevant
    # experts never get in.
    ha_rows = [{"id": f"ha:x{i}", "expert": "gideon-ha", "item": f"x{i}", "status": "available",
                "search_text": "网络 x"} for i in range(10)]
    nas_row = {"id": "nas:y", "expert": "gideon-nas", "item": "y", "status": "available",
               "search_text": "网络 y"}
    db = FakeDb(ha_rows + [nas_row])
    cands = SAY.candidate_experts(db, "家里网络异常", limit=4)
    assert "gideon-nas" in [e for e, _ in cands]


class BrokenDb:
    def search(self, terms, *, limit=60, per_expert=None):
        raise BD.Unreachable("db unreachable")


def test_candidate_experts_db_error_propagates_not_swallowed_here():
    # Fails if: candidate_experts swallows DbError itself. say() must report it with a reason distinct from
    # "really nothing found" (an outage must not read as "no expert for this"), not silently turn it into [] here.
    with pytest.raises(BD.DbError):
        SAY.candidate_experts(BrokenDb(), "随便问点什么")


class ListDb:
    def __init__(self, rows):
        self.rows = rows

    def search(self, terms, *, limit=60, per_expert=None):
        return self.rows[:limit]


def test_candidate_experts_caps_hits_per_expert_and_max_candidates():
    # Fails if: hits per expert are not capped (prompt blow-up), or candidates exceed MAX_CANDIDATES
    rows = [{"id": f"e{i}:x{j}", "expert": f"e{i}", "item": f"item{j}"} for i in range(4) for j in range(5)]
    cands = SAY.candidate_experts(ListDb(rows), "x", max_candidates=2)
    assert [e for e, _ in cands] == ["e0", "e1"]
    assert len(cands[0][1]) == SAY.HITS_PER_CANDIDATE == 3


def test_default_max_candidates_fits_every_real_specialist_expert_even_when_all_tie():
    # Fails if: MAX_CANDIDATES is too close to the number of experts. With only noise hits (n-gram weight 0) many
    # experts tie on (score, status) and ties are cut alphabetically, so a tight cap systematically drops experts late
    # in the alphabet (gideon-ubuntu) regardless of relevance.
    specialist_ids = [e.id for e in C.registry().experts if e.mode == "specialist"]
    assert len(specialist_ids) >= 7                       # lower bound from the actual repo, not made up
    rows = [{"id": f"{eid}:x", "expert": eid, "item": "x", "status": "available",
             "search_text": "网络"} for eid in specialist_ids]
    cands = SAY.candidate_experts(ListDb(rows), "x")
    assert set(e for e, _ in cands) == set(specialist_ids)


# ---------------- live_snapshots: live data comes from code querying the executor; experts never get Bash ----------------

def _reg_with_caps():
    base = _reg()
    caps = (
        C.Capability(id="netsec.status", expert="gideon-hosts", title="Security sweep", kind="read", status="enabled",
                     runs_on=("server",)),
        C.Capability(id="ha.entity_state", expert="gideon-ha", title="Entity", kind="read", status="enabled",
                     runs_on=("server",), params=(C.Param(name="entity_id", type="str", required=True),)),
        C.Capability(id="notify.owner_push", expert="gideon-ha", title="Push", kind="write", status="enabled",
                     runs_on=("server",)),
        C.Capability(id="nas.health", expert="gideon-nas", title="NAS", kind="read", status="disabled",
                     runs_on=("server",)),
    )
    return C.Registry(experts=base.experts, capabilities=caps, machines=base.machines, actors=base.actors,
                      principals=base.principals)


class FakeExecutor:
    def __init__(self, outcomes: dict[str, Outcome]):
        self.outcomes = outcomes
        self.calls: list[tuple] = []

    def execute(self, cap_id, params, *, principal_kind, principal_id, request_id=None):
        self.calls.append((cap_id, params, principal_kind, principal_id))
        if cap_id not in self.outcomes:
            raise AssertionError(f"should not query this capability: {cap_id}")
        return self.outcomes[cap_id]


#: Entries like those produced by the real _capability_items(): category is always "gideon_capability" and expert is
#: the capability's own registered expert. live_snapshots relies on both fields, not just a "cap_" substring in the id.
def _cap_hit(item_id, expert):
    return {"id": item_id, "expert": expert, "category": "gideon_capability"}


def test_live_snapshots_only_calls_enabled_read_capabilities_without_required_params():
    # Fails if: a write capability / disabled / has required params (cannot be filled safely) / not a catalog cap_
    # entry is treated as safe to prefetch and the executor is called
    reg = _reg_with_caps()
    hits = [_cap_hit("hosts:cap_netsec.status", "gideon-hosts"), _cap_hit("ha:cap_ha.entity_state", "gideon-ha"),
            _cap_hit("ha:cap_notify.owner_push", "gideon-ha"), _cap_hit("nas:cap_nas.health", "gideon-nas"),
            _cap_hit("hosts:not_a_capability", "gideon-hosts")]
    ex = FakeExecutor({"netsec.status": Outcome("succeeded", "netsec.status", receipt=None)})
    snaps = SAY.live_snapshots(reg, hits, principal_kind="cli", principal_id="alex", executor=ex)
    assert [c for c, _, _, _ in ex.calls] == ["netsec.status"]
    assert [cap_id for cap_id, _ in snaps] == ["netsec.status"]


def test_live_snapshots_requires_the_gideon_capability_marker_not_just_an_id_match():
    # Fails if: any id containing "cap_" is treated as a capability entry. Other collectors / stale rows may produce
    # an id with "cap_<real capability id>"; that must not start the executor
    reg = _reg_with_caps()
    hits = [{"id": "ha:some_recap_netsec.status", "expert": "gideon-hosts", "category": "integration"},
            {"id": "hosts:cap_netsec.status", "expert": "gideon-nas", "category": "gideon_capability"}]  # expert mismatch
    ex = FakeExecutor({})
    snaps = SAY.live_snapshots(reg, hits, principal_kind="cli", principal_id="alex", executor=ex)
    assert snaps == [] and ex.calls == []


def test_live_snapshots_uses_the_real_authenticated_principal_not_a_default():
    # Fails if: prefetch runs under some default identity (e.g. the local user) instead of the principal say() actually
    # authenticated, misattributing the spouse's question to the owner
    reg = _reg_with_caps()
    ex = FakeExecutor({"netsec.status": Outcome("succeeded", "netsec.status")})
    SAY.live_snapshots(reg, [_cap_hit("hosts:cap_netsec.status", "gideon-hosts")], principal_kind="ha_user",
                       principal_id="sam-id-123", executor=ex)
    assert ex.calls[0][2:] == ("ha_user", "sam-id-123")


def test_live_snapshots_skips_a_failed_lookup_without_raising():
    # Fails if: one capability failing (wrong host / crash) propagates and breaks the whole say()
    reg = _reg_with_caps()
    ex = FakeExecutor({"netsec.status": Outcome("rejected", "netsec.status", "not on server")})
    snaps = SAY.live_snapshots(reg, [_cap_hit("hosts:cap_netsec.status", "gideon-hosts")], principal_kind="cli",
                               principal_id="alex", executor=ex)
    assert snaps == []


def test_expert_task_embeds_snapshots_and_says_no_bash():
    task = SAY._expert_task("Alex", "家里网络有没有异常",
                            [("netsec.status", {"status": "succeeded", "capability": "netsec.status"})])
    assert "netsec.status" in task and "没有 Bash" in task
    assert "Alex" in task and "家里网络有没有异常" in task
    # Fails if: the prompt does not warn that a snapshot only covers the params used for the query (e.g. a date range).
    # (calendar.events with empty params only covers 7 days from today; a question about next month would be misanswered.)
    assert "receipt.params" in task and "别假设它覆盖了这句话问的整个范围" in task


def test_render_snapshot_omits_oversized_result_instead_of_truncating_mid_json():
    # Fails if: an over-budget snapshot is hard-truncated (JSON cut mid-array makes the model think "nothing more").
    # It must be omitted entirely with a note, never fed as possibly-incomplete JSON.
    big = {"events": ["x" * 10] * 1000}
    rendered = SAY._render_snapshot("calendar.events", big)
    assert "没有收进来" in rendered
    # literal raw data must not appear in the output (nothing silently truncated in)
    assert '"x' * 5 not in rendered


def test_render_snapshot_keeps_small_result_verbatim():
    rendered = SAY._render_snapshot("netsec.status", {"status": "succeeded"})
    assert '"status": "succeeded"' in rendered


def test_expert_task_says_no_live_data_when_nothing_was_fetched():
    task = SAY._expert_task("Alex", "随便问点什么", [])
    assert "没有能自动查到的实时数据" in task


# ---------------- onboard_pool: pick hits that are in the catalog but not yet capabilities ----------------

TESLA_FLEET_HIT = {"id": "ha:tesla_fleet", "expert": "gideon-ha", "item": "Tesla Fleet", "status": "available",
                   "category": "vehicle,energy", "requires": "云账号(多数走 OAuth 或 API key)"}
HACS_TESLA_HIT = {"id": "ha:hacs_integration_alandtse_tesla", "expert": "gideon-ha", "item": "alandtse/tesla",
                  "status": "available", "category": "hacs.integration", "requires": ""}


def test_onboard_pool_prefers_official_integrations_over_hacs():
    # Reference: a live search for tesla also hits HACS repos; when an official integration exists, community repos
    # must not join the pool
    assert SAY.onboard_pool([HACS_TESLA_HIT, TESLA_FLEET_HIT]) == [TESLA_FLEET_HIT]


def test_onboard_pool_falls_back_to_hacs_when_nothing_official_is_in_the_hits():
    assert SAY.onboard_pool([HACS_TESLA_HIT]) == [HACS_TESLA_HIT]


def test_onboard_pool_keeps_multiple_official_candidates_instead_of_picking_one():
    # Fails if: `onboard_pool` picks a single entry itself (e.g. preferring `KNOWN_STEPS`). Asking how to set up a
    # Tesla Powerwall correctly ranks Powerwall first, but tesla_fleet is also hit (same brand word). Choosing is
    # `say()`'s job (many -> ask); `onboard_pool` only hands over the official pool as-is. Guessing wrong and actually
    # sending a notification cannot be undone, which is worse than imprecise ranking.
    powerwall = {"id": "ha:powerwall", "expert": "gideon-ha", "item": "Tesla Powerwall", "status": "available",
                "category": "energy.solar_batteries"}
    tesla_fleet = {"id": "ha:tesla_fleet", "expert": "gideon-ha", "item": "Tesla Fleet", "status": "available",
                  "category": "vehicles_transport.cars_evs,energy.solar_batteries"}
    assert SAY.onboard_pool([powerwall, tesla_fleet]) == [powerwall, tesla_fleet]


def test_onboard_pool_ignores_already_connected_capability_hits():
    cap_hit = {"id": "hosts:cap_netsec.status", "expert": "gideon-hosts", "status": "enabled",
              "category": "gideon_capability"}
    assert SAY.onboard_pool([cap_hit]) == []


def test_onboard_pool_does_not_hijack_when_an_enabled_capability_is_also_a_hit():
    # Fails if: hits mixing an existing capability (which live_snapshots/ask_fn should answer) and a not-yet-onboarded
    # catalog entry (seen live: gideon-muse's muse_feature static entries appear alongside real capabilities) cause a
    # preemptive answer like "go set up something unrelated" for an answerable question
    cap_hit = {"id": "muse:cap_muse.chat", "expert": "gideon-muse", "status": "enabled",
              "category": "gideon_capability"}
    unrelated = {"id": "muse:auto_publish", "expert": "gideon-muse", "item": "自动发布",
                "status": "unsupported", "category": "muse_feature"}
    assert SAY.onboard_pool([cap_hit, unrelated]) == []


def test_onboard_pool_empty_for_empty_hits():
    assert SAY.onboard_pool([]) == []


# ---------------- route(): the model picks only among candidates; an id outside them counts as no pick ----------------

CANDS = [("gideon-hosts", [NETSEC_ROW]), ("gideon-android", [CHECKIN_ROW])]
NOW = datetime(2026, 10, 19, 9, 0)


def _res(ok, data=None):
    r = AgentResult(ok=ok, backend="qwen" if ok else "", data=data)
    r.attempts.append(Attempt("qwen", "ok" if ok else "failed"))
    return r


def _text_result(text):
    r = AgentResult(ok=True, backend="qwen", text=text)
    r.attempts.append(Attempt("qwen", "ok"))
    return r


def test_route_accepts_a_valid_candidate():
    picked, reason, _ = SAY.route("x", cands=CANDS, speaker="Alex", now=NOW,
                                  run_agent=lambda task: _res(True, {"expert": "gideon-hosts"}))
    assert picked == "gideon-hosts" and reason == ""


def test_route_rejects_an_id_outside_the_candidate_set():
    # Fails if: an id invented by the model (not a candidate) is used to start a session
    picked, reason, _ = SAY.route("x", cands=CANDS, speaker="Alex", now=NOW,
                                  run_agent=lambda task: _res(True, {"expert": "gideon-totally-made-up"}))
    assert picked == "" and reason == "invalid_route"


def test_route_treats_explicit_none_as_no_match():
    picked, reason, _ = SAY.route("x", cands=CANDS, speaker="Alex", now=NOW,
                                  run_agent=lambda task: _res(True, {"expert": "none"}))
    assert picked == "" and reason == "no_match"


def test_route_model_unavailable_is_reported_not_guessed():
    picked, reason, _ = SAY.route("x", cands=CANDS, speaker="Alex", now=NOW, run_agent=lambda task: _res(False))
    assert picked == "" and reason == "route_unavailable"


# ---------------- say(): full round - identity / no candidates / dispatch ok / dispatch failed / no pick / all unavailable ----------------

class FakeRunAgent:
    """Dispatch by AgentTask.name; unregistered names raise (an unexpected run_agent call)."""

    def __init__(self, by_name):
        self.by_name = by_name
        self.calls = []

    def __call__(self, task):
        self.calls.append(task.name)
        if task.name not in self.by_name:
            raise AssertionError(f"unexpected run_agent call (name={task.name!r})")
        return self.by_name[task.name]


def _never_ask(*a, **k):
    raise AssertionError("must not dispatch an expert session")


def test_unknown_principal_is_rejected_before_touching_any_agent():
    # Fails if: an unrecognized identity still calls the model / dispatches a session (never trust the source)
    run_agent = FakeRunAgent({})
    r = SAY.say("随便", principal_kind="cli", principal_id="nobody", reg=_reg(), db=None,
               run_agent=run_agent, ask_fn=_never_ask)
    assert not r.ok and r.degraded == "identity" and run_agent.calls == []


def test_no_catalog_configured_skips_route_and_answers_directly():
    # db=None (no catalog configured) -> no candidates, the routing model must not be asked; degraded must be
    # catalog_unavailable: the catalog was never searched, which differs from "searched, no candidates"
    run_agent = FakeRunAgent({"say-fallback": _text_result("这个我还不太清楚,建议开一条排期看看。")})
    r = SAY.say("今天天气怎么样", principal_kind="cli", principal_id="alex", reg=_reg(), db=None,
               run_agent=run_agent, ask_fn=_never_ask)
    assert r.ok and r.expert == "" and r.degraded == "catalog_unavailable"
    assert run_agent.calls == ["say-fallback"]
    assert "排期" in r.text


def test_catalog_db_error_is_a_distinct_degraded_reason_not_no_candidate():
    # Fails if: a db outage is reported as no_candidate like "really no matching expert"; the two mean very
    # different things to the user and must be reported separately
    run_agent = FakeRunAgent({"say-fallback": _text_result("库连不上,先凭已知信息说两句。")})
    r = SAY.say("家里网络有没有异常", principal_kind="cli", principal_id="alex", reg=_reg(), db=BrokenDb(),
               run_agent=run_agent, ask_fn=_never_ask)
    assert r.degraded == "catalog_unavailable" and r.degraded != "no_candidate"
    assert run_agent.calls == ["say-fallback"]            # no candidates, routing model not asked


def test_catalog_load_db_itself_failing_is_also_catalog_unavailable(monkeypatch):
    # Fails if: only db.search() inside candidate_experts() is guarded but not CT.load_db() itself. Errors while
    # load_db() parses config/backlog.toml or identifies the host must also report catalog_unavailable, not crash say()
    def broken_load_db(root=None):
        raise BD.DbError("failed to parse config/backlog.toml")

    monkeypatch.setattr(SAY.CT, "load_db", broken_load_db)
    run_agent = FakeRunAgent({"say-fallback": _text_result("库连不上,先凭已知信息说两句。")})
    r = SAY.say("家里网络有没有异常", principal_kind="cli", principal_id="alex", reg=_reg(),
               run_agent=run_agent, ask_fn=_never_ask)        # no db passed: use the default CT.load_db()
    assert r.degraded == "catalog_unavailable"


@pytest.mark.parametrize("exc", [tomllib.TOMLDecodeError("bad TOML", "", 0), ValueError("port is not a number"),
                                 TypeError("port has the wrong type (e.g. a list)"),
                                 PermissionError("no permission to read config/backlog.toml")])
def test_catalog_load_db_toml_or_value_errors_are_also_catalog_unavailable(monkeypatch, exc):
    # Fails if: only DbError/HostUnknown are caught, missing exceptions load_conf really raises when
    # config/backlog.toml is malformed (tomllib.TOMLDecodeError) or has wrong field types (ValueError, e.g. non-numeric port)
    def broken_load_db(root=None):
        raise exc

    monkeypatch.setattr(SAY.CT, "load_db", broken_load_db)
    run_agent = FakeRunAgent({"say-fallback": _text_result("库连不上,先凭已知信息说两句。")})
    r = SAY.say("家里网络有没有异常", principal_kind="cli", principal_id="alex", reg=_reg(),
               run_agent=run_agent, ask_fn=_never_ask)
    assert r.degraded == "catalog_unavailable"


def test_fallback_unavailable_message_distinguishes_catalog_down_from_no_match():
    # Fails if: catalog unavailable (with the fallback reply also failing) shares the "没有对应的专家" ("no matching expert") text with a real
    # no-candidate result; we never searched, so we must not assert that
    run_agent = FakeRunAgent({"say-fallback": _res(False)})
    r_down = SAY.say("家里网络有没有异常", principal_kind="cli", principal_id="alex", reg=_reg(),
                     db=BrokenDb(), run_agent=run_agent, ask_fn=_never_ask)
    assert not r_down.ok and "查不到" in r_down.text and "没有对应的专家" not in r_down.text

    # only after really searching the catalog with no hit (not db=None) may we say "没有对应的专家"
    run_agent2 = FakeRunAgent({"say-fallback": _res(False)})
    r_none = SAY.say("完全不相关的词組合zzz", principal_kind="cli", principal_id="alex", reg=_reg(),
                     db=FakeDb([NETSEC_ROW, CHECKIN_ROW]), run_agent=run_agent2, ask_fn=_never_ask)
    assert not r_none.ok and "没有对应的专家" in r_none.text


def test_fallback_prompt_tells_the_truth_about_why_there_is_no_expert():
    # Fails if: the prompt treats "db unreachable" like "really no suitable expert"; saying "no matching expert" for the
    # former would mislead the user into thinking nobody handles this
    down = SAY._fallback_prompt("Alex", NOW, "x", (), "catalog_unavailable")
    assert "连不上" in down or "查不到" in down
    assert "没有对应的专家" not in down and "没有找到足够合适的专家" not in down

    # with reason=no_candidate, tried is always empty (that reason only occurs with an empty candidate list)
    missing = SAY._fallback_prompt("Alex", NOW, "x", (), "no_candidate")
    assert "没找到足够合适的专家" in missing


@pytest.mark.parametrize("reason", SAY.ROUTE_FAILED_REASONS)
def test_fallback_prompt_distinguishes_route_failure_from_truly_no_candidate(reason):
    # Fails if: "candidates found but routing unconfirmed" (model rejected all / invented an id / routing model down)
    # is worded the same as "catalog searched, no candidates at all"; the former did find plausible directions
    prompt = SAY._fallback_prompt("Alex", NOW, "x", ("gideon-hosts", "gideon-ha"), reason)
    assert "gideon-hosts" in prompt and "沾边的方向" in prompt
    assert "没找到足够合适的专家" not in prompt


def test_final_failure_message_also_distinguishes_route_failure_from_no_candidate():
    run_agent = FakeRunAgent({"say-route": _res(True, {"expert": "none"}), "say-fallback": _res(False)})
    r = SAY.say("家里网络有没有异常", principal_kind="cli", principal_id="alex", reg=_reg(),
               db=FakeDb([NETSEC_ROW]), run_agent=run_agent, ask_fn=_never_ask)
    assert not r.ok and "沾边的候选" in r.text and "gideon-hosts" in r.text
    assert "这句话没有对应的专家" not in r.text


def test_live_snapshots_fn_raising_degrades_to_no_snapshot_not_a_crash():
    # Fails if: prefetch itself raises (bug in Store init / injected implementation) and escapes say(), preventing
    # dispatch; live_snapshots only guarded single-capability failures, not the call itself
    db = FakeDb([NETSEC_ROW])
    run_agent = FakeRunAgent({"say-route": _res(True, {"expert": "gideon-hosts"})})
    seen = {}

    def broken_live_snapshots(reg, hits, **kw):
        raise RuntimeError("Store init failed")

    def fake_ask(expert, task, **kw):
        seen["task"] = task
        return ASK.AskResult(True, expert, "a9", text="好的")

    r = SAY.say("家里网络有没有异常", principal_kind="cli", principal_id="alex", reg=_reg(), db=db,
               run_agent=run_agent, ask_fn=fake_ask, live_snapshots_fn=broken_live_snapshots)
    assert r.ok and r.expert == "gideon-hosts"
    assert "没有能自动查到的实时数据" in seen["task"]


def test_candidate_picked_dispatches_via_ask_and_reports_its_answer():
    db = FakeDb([NETSEC_ROW])
    run_agent = FakeRunAgent({"say-route": _res(True, {"expert": "gideon-hosts"})})
    seen = {}

    def fake_ask(expert, task, **kw):
        seen["expert"], seen["task"], seen["kw"] = expert, task, kw
        return ASK.AskResult(True, expert, "a1", text="网络没有异常,都正常。", path=Path("/x/a1.md"))

    r = SAY.say("家里网络有没有异常", principal_kind="cli", principal_id="alex", reg=_reg(), db=db,
               run_agent=run_agent, ask_fn=fake_ask,
               live_snapshots_fn=lambda *a, **k: [])
    assert r.ok and r.expert == "gideon-hosts" and r.text == "网络没有异常,都正常。"
    assert r.ask_path == Path("/x/a1.md")
    assert seen["expert"] == "gideon-hosts" and "家里网络有没有异常" in seen["task"] and "Alex" in seen["task"]
    # Fails if: dispatch does not pin read-only tools. This call has no request_id / idempotency protection, so we
    # cannot rely on the expert behaving, and must never grant Bash (even "only bin/gideon run" lets it invent a
    # request_id and run a write capability)
    assert seen["kw"]["tools"] == SAY.DISPATCH_TOOLS and "Bash" not in SAY.DISPATCH_TOOLS


def test_say_passes_the_picked_experts_hits_to_live_snapshots_and_embeds_the_result():
    # Fails if: say() does not feed the picked expert's hits to live_snapshots_fn, or the snapshots are missing from the
    # expert task text
    db = FakeDb([NETSEC_ROW])
    run_agent = FakeRunAgent({"say-route": _res(True, {"expert": "gideon-hosts"})})
    seen = {}

    def fake_live_snapshots(reg, hits, *, principal_kind, principal_id):
        seen["hits"], seen["principal"] = hits, (principal_kind, principal_id)
        return [("netsec.status", {"status": "succeeded", "receipt": {"result": "0 告警"}})]

    def fake_ask(expert, task, **kw):
        seen["task"] = task
        return ASK.AskResult(True, expert, "a9", text="好的")

    r = SAY.say("家里网络有没有异常", principal_kind="cli", principal_id="alex", reg=_reg(), db=db,
               run_agent=run_agent, ask_fn=fake_ask, live_snapshots_fn=fake_live_snapshots)
    assert r.ok
    expected_hit = {k: v for k, v in NETSEC_ROW.items() if k != "search_text"}
    assert seen["hits"] == [expected_hit] and seen["principal"] == ("cli", "alex")
    assert "netsec.status" in seen["task"] and "0 告警" in seen["task"]


def test_dispatch_failure_is_reported_not_swallowed():
    db = FakeDb([NETSEC_ROW])
    run_agent = FakeRunAgent({"say-route": _res(True, {"expert": "gideon-hosts"})})
    r = SAY.say("家里网络有没有异常", principal_kind="cli", principal_id="alex", reg=_reg(), db=db,
               run_agent=run_agent,
               ask_fn=lambda expert, task, **kw: ASK.AskResult(False, expert, "a2", detail="all accounts cooling down"),
               live_snapshots_fn=lambda *a, **k: [])
    assert not r.ok and r.degraded == "dispatch_failed" and r.expert == "gideon-hosts" and "all accounts cooling down" in r.text


def test_ask_fn_signature_mismatch_is_reported_not_raised():
    # Fails if: an ask_fn that does not accept the tools kwarg raises TypeError out of say()
    db = FakeDb([NETSEC_ROW])
    run_agent = FakeRunAgent({"say-route": _res(True, {"expert": "gideon-hosts"})})

    def old_style_ask(expert, task):          # old contract: two positional args only
        return ASK.AskResult(True, expert, "a3", text="should not get here")

    r = SAY.say("家里网络有没有异常", principal_kind="cli", principal_id="alex", reg=_reg(), db=db,
               run_agent=run_agent, ask_fn=old_style_ask,
               live_snapshots_fn=lambda *a, **k: [])
    assert not r.ok and r.degraded == "dispatch_failed" and r.expert == "gideon-hosts"


def test_model_picks_none_falls_back_to_semantic_reply_not_a_guess():
    db = FakeDb([NETSEC_ROW])
    run_agent = FakeRunAgent({"say-route": _res(True, {"expert": "none"}),
                              "say-fallback": _text_result("这个我答不上来,建议开排期。")})
    r = SAY.say("家里网络有没有异常", principal_kind="cli", principal_id="alex", reg=_reg(), db=db,
               run_agent=run_agent, ask_fn=_never_ask)
    assert r.ok and r.expert == "" and r.degraded == "no_match"
    assert run_agent.calls == ["say-route", "say-fallback"]


def test_everything_unavailable_reports_honest_failure_not_a_fake_answer():
    db = FakeDb([NETSEC_ROW])
    run_agent = FakeRunAgent({"say-route": _res(False), "say-fallback": _res(False)})
    r = SAY.say("家里网络有没有异常", principal_kind="cli", principal_id="alex", reg=_reg(), db=db,
               run_agent=run_agent, ask_fn=_never_ask)
    assert not r.ok and r.degraded == "fallback_unavailable"
    assert "暂时" in r.text or "不可用" in r.text


# ---------------- say(): on-demand onboarding - a hit on a not-yet-onboarded catalog entry skips the read-only expert ----------------

TESLA_ROW = {"id": "ha:tesla_fleet", "expert": "gideon-ha", "item": "Tesla Fleet", "status": "available",
            "category": "vehicle,energy", "requires": "云账号(多数走 OAuth 或 API key)",
            "search_text": "Tesla Fleet 特斯拉电量"}
POWERWALL_ROW = {"id": "ha:powerwall", "expert": "gideon-ha", "item": "Tesla Powerwall", "status": "available",
                 "category": "energy", "requires": "", "search_text": "Tesla Powerwall 特斯拉电量"}


def test_say_dispatches_to_onboarding_instead_of_asking_the_expert():
    # Fails if: the hit is an integration not onboarded yet, yet a read-only expert Q&A is still dispatched (useless, an extra round)
    db = FakeDb([TESLA_ROW])
    run_agent = FakeRunAgent({"say-route": _res(True, {"expert": "gideon-ha"})})
    seen_outcome = OB.OnboardOutcome("ha:tesla_fleet", "needs_human", "Tesla Fleet 官方支持,但系统里还没配。",
                                     detail="去 developer.tesla.com……", bark_sent=True)

    def fake_onboard(reg, item, **kw):
        assert item["id"] == "ha:tesla_fleet"
        return seen_outcome

    r = SAY.say("特斯拉电量", principal_kind="cli", principal_id="alex", reg=_reg(), db=db,
               run_agent=run_agent, ask_fn=_never_ask, onboard_fn=fake_onboard)
    assert r.ok and r.expert == "gideon-ha" and r.degraded == "onboard_needs_human"
    assert "developer.tesla.com" in r.text and "已经推送" in r.text


def test_say_asks_to_clarify_instead_of_guessing_when_multiple_candidates_tie():
    # Fails if: when the pick is ambiguous (several similar not-yet-onboarded entries), one is guessed and onboard_fn
    # actually sends a notification. That side effect cannot be undone; ask first and leave onboard_fn / executor
    # untouched this round (asserted with the same must-not-be-called pattern as _never_ask).
    db = FakeDb([POWERWALL_ROW, TESLA_ROW])
    run_agent = FakeRunAgent({"say-route": _res(True, {"expert": "gideon-ha"})})

    def never_onboard(reg, item, **kw):
        raise AssertionError("ambiguous pick must not guess and send a notification")

    r = SAY.say("特斯拉电量", principal_kind="cli", principal_id="alex", reg=_reg(), db=db,
               run_agent=run_agent, ask_fn=_never_ask, onboard_fn=never_onboard)
    assert r.ok and r.degraded == "onboard_ambiguous"
    assert "Tesla Fleet" in r.text and "Tesla Powerwall" in r.text and "哪一个" in r.text


def test_say_onboard_fn_passes_through_the_authenticated_principal():
    db = FakeDb([TESLA_ROW])
    run_agent = FakeRunAgent({"say-route": _res(True, {"expert": "gideon-ha"})})
    seen = {}

    def fake_onboard(reg, item, *, principal_kind, principal_id):
        seen["principal"] = (principal_kind, principal_id)
        return OB.OnboardOutcome("ha:tesla_fleet", "needs_dev", "已经配好了")

    SAY.say("特斯拉电量", principal_kind="cli", principal_id="alex", reg=_reg(), db=db,
           run_agent=run_agent, ask_fn=_never_ask, onboard_fn=fake_onboard)
    assert seen["principal"] == ("cli", "alex")


def test_say_onboard_fn_exception_is_reported_not_raised():
    # Fails if: onboard_fn (wiring problem / executor crash) raises out of say(); like ask_fn's TypeError guard,
    # report it via the dispatch-failure path
    db = FakeDb([TESLA_ROW])
    run_agent = FakeRunAgent({"say-route": _res(True, {"expert": "gideon-ha"})})

    def broken_onboard(reg, item, **kw):
        raise RuntimeError("Executor init failed")

    r = SAY.say("特斯拉电量", principal_kind="cli", principal_id="alex", reg=_reg(), db=db,
               run_agent=run_agent, ask_fn=_never_ask, onboard_fn=broken_onboard)
    assert not r.ok and r.degraded == "dispatch_failed" and r.expert == "gideon-ha"


# ---------------- CLI(bin/gideon say) ----------------

def test_cli_say_prints_text_and_reports_expert_to_stderr(monkeypatch, capsys):
    from gideon import cli as GCLI
    seen = {}

    def fake_say(text, **kw):
        seen["text"], seen["kw"] = text, kw
        return SAY.SayResult(True, "都挺好,没有异常。", expert="gideon-hosts")

    monkeypatch.setattr(SAY, "say", fake_say)
    rc = GCLI.main(["say", "家里网络怎么样", "--as", "cli:alex"])
    out, err = capsys.readouterr()
    assert rc == 0 and seen["text"] == "家里网络怎么样"
    assert seen["kw"]["principal_kind"] == "cli" and seen["kw"]["principal_id"] == "alex"
    assert "都挺好" in out and "gideon-hosts" in err


def test_cli_say_nonzero_exit_on_failure(monkeypatch, capsys):
    from gideon import cli as GCLI
    monkeypatch.setattr(SAY, "say", lambda text, **kw: SAY.SayResult(False, "模型暂时不可用。",
                                                                      degraded="fallback_unavailable"))
    rc = GCLI.main(["say", "随便问点什么"])
    out, _ = capsys.readouterr()
    assert rc == 1 and "模型暂时不可用" in out


# ---------------------------------------------------------------- the `say` graph: edge by edge + full walk + diagram check

@pytest.mark.parametrize("src,verdict,dst", [
    ("identify", "ok", "search_catalog"), ("identify", "denied", "__end__"),
    ("search_catalog", "candidates", "pick_expert"), ("search_catalog", "none", "fallback_reply"),
    ("pick_expert", "expert", "triage"), ("pick_expert", "none", "fallback_reply"),
    ("triage", "ambiguous", "ask_which"), ("triage", "onboard", "onboard_item"), ("triage", "ask", "snapshot"),
])
def test_say_edges(src, verdict, dst):
    # Red if: a branch is wired wrong (asking the routing model with no candidates, onboarding directly on ambiguity …)
    assert FG.route(SAY.APP, src, {"verdict": verdict}) == dst


def test_say_graph_walks_every_edge():
    # Red if: an edge is unreachable in a real run, or it still dispatches on ambiguity / identity refusal
    paths = []

    def go(db, run_agent=None, principal=("cli", "alex"), **kw):
        turn = SAY.SayTurn(text="特斯拉电量", principal_kind=principal[0], principal_id=principal[1], reg=C.load(ROOT / "config"),
                           db=db, now=None, run_agent=run_agent or (lambda task: AgentResult(ok=False)),
                           ask_fn=lambda e, t, **k: SimpleNamespace(ok=True, text="专家说", path=None, detail=""),
                           live_snapshots_fn=lambda *a, **k: [],
                           onboard_fn=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        _, path = FG.trace(SAY.APP, {"turn": turn})
        paths.append(path)
        return turn.out

    def db_of(*items):
        rows = [{"id": f"i{n}", "expert": "gideon-ha", "item": f"项{n}", "summary": "s", "status": st, "category": cat}
                for n, (st, cat) in enumerate(items)]
        return SimpleNamespace(search=lambda *a, **k: rows)

    def pick(task):
        return AgentResult(ok=True, data={"expert": "gideon-ha"}, text="{}")

    assert go(None, principal=("ha_user", "stranger")).degraded == "identity"
    assert go(None).degraded == "fallback_unavailable"
    assert go(db_of(("enabled", "gideon_capability")), lambda task: AgentResult(ok=False)).degraded == "fallback_unavailable"
    assert go(db_of(("enabled", "gideon_capability")), pick).text == "专家说"
    assert go(db_of(("available", "x"), ("available", "x")), pick).degraded == "onboard_ambiguous"
    assert go(db_of(("available", "x")), pick).degraded == "dispatch_failed"
    assert FG.missing_edges(SAY.APP, paths) == []


def test_say_flow_doc_matches_graph():
    # Red if: the graph changed but the doc did not
    assert FG.doc_problem(SAY.APP, ROOT / "docs/design/say-graph.md", SAY.FLOW) is None
