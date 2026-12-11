# -*- coding: utf-8 -*-
"""Expert capability catalog storage / search: one table gideon.catalog_item in the same gideon DB as the backlog.
The DB is always a throwaway PG started by tests/pgtmp.py (⛔ never the real NAS).
"""
from __future__ import annotations

import pytest

from gideon.dev import backlogdb as BD
from gideon.dev import catalog as CT
from gideon.dev import catalog_aliases as AL


@pytest.fixture
def db(pgdb) -> CT.CatalogDb:
    """Freshly migrated DB; returns a ready CatalogDb (gideon_rw)."""
    c, name = pgdb
    pending, problems = BD.migrate(c.pg("gideon_admin", name), execute=True)
    assert problems == []
    assert "0004_catalog.sql" in pending
    return CT.CatalogDb(c.pg("gideon_rw", name))


TESLA_FLEET = CT.CatalogItem(id="ha:tesla_fleet", expert="gideon-ha", item="Tesla Fleet",
                              summary="Official Tesla cloud API", category="vehicles_transport.cars_evs",
                              status="available", requires="OAuth · developer account",
                              source_url="https://www.home-assistant.io/integrations/tesla_fleet/")
TESLEMETRY = CT.CatalogItem(id="ha:teslemetry", expert="gideon-ha", item="Teslemetry",
                             summary="Third-party Tesla cloud proxy", category="vehicles_transport.cars_evs",
                             status="available", requires="OAuth · paid subscription")
HUE = CT.CatalogItem(id="ha:hue", expert="gideon-ha", item="Philips Hue", summary="Lighting integration", category="lighting",
                      status="configured")


# ---------------- write / full-prefix refresh ----------------

def test_replace_rejects_item_outside_prefix():
    # Fails if: a collector writes the wrong prefix (e.g. ha: rows from the nas collector) and it silently lands
    db_obj = CT.CatalogDb(BD.Pg(["/nonexistent"]))
    with pytest.raises(ValueError, match="prefix"):
        db_obj.replace("ha:", [CT.CatalogItem(id="nas:x", expert="gideon-nas", item="x")])


def test_replace_rejects_bad_status():
    db_obj = CT.CatalogDb(BD.Pg(["/nonexistent"]))
    with pytest.raises(ValueError, match="status"):
        db_obj.replace("ha:", [CT.CatalogItem(id="ha:x", expert="gideon-ha", item="x", status="maybe")])


def test_replace_then_count_and_get(db):
    # Fails if: replace does not write the whole batch / get returns wrong fields
    n = db.replace("ha:", [TESLA_FLEET, HUE])
    assert n == 2
    assert db.count("ha:") == 2
    row = db.get("ha:tesla_fleet")
    assert row["item"] == "Tesla Fleet" and row["status"] == "available" and row["requires"] == "OAuth · developer account"
    assert row["source_url"].endswith("/tesla_fleet/")
    assert db.get("ha:nope") is None


def test_last_checked_none_when_empty_then_set_after_replace(db):
    # Fails if: the "last verified" time for catalog status cannot be read (promised by the CLI help)
    assert db.last_checked("ha:") is None
    db.replace("ha:", [TESLA_FLEET])
    assert db.last_checked("ha:") is not None


def test_replace_is_a_full_refresh_drops_missing(db):
    # Fails if: rows missing from the new collector run are not removed (re-runs would not be a real refresh)
    db.replace("ha:", [TESLA_FLEET, HUE])
    db.replace("ha:", [TESLA_FLEET])          # this run no longer yields hue
    assert db.count("ha:") == 1
    assert db.get("ha:hue") is None
    assert db.get("ha:tesla_fleet") is not None


def test_replace_scoped_to_prefix_does_not_touch_other_experts(db):
    # Fails if: refreshing gideon-ha also deletes gideon-nas rows (wrong prefix / missing WHERE)
    db.replace("ha:", [TESLA_FLEET])
    db.replace("nas:", [CT.CatalogItem(id="nas:docker", expert="gideon-nas", item="Container Manager",
                                        status="configured")])
    db.replace("ha:", [])                     # ha yielded nothing this run
    assert db.count("ha:") == 0
    assert db.count("nas:") == 1


# ---------------- search ----------------

def test_search_empty_terms_returns_nothing(db):
    db.replace("ha:", [TESLA_FLEET])
    assert db.search([]) == []


def test_search_tesla_zh_query_hits_tesla_fleet_and_teslemetry(db):
    # Acceptance: searching 「特斯拉电量」 ("Tesla battery level") hits Tesla Fleet / Teslemetry (brand linked via the alias table)
    db.replace("ha:", [TESLA_FLEET, TESLEMETRY, HUE])
    terms = AL.expand("特斯拉电量")
    rows = db.search(terms)
    ids = {r["id"] for r in rows}
    assert {"ha:tesla_fleet", "ha:teslemetry"} <= ids
    assert "ha:hue" not in ids


def test_search_scores_brand_match_above_generic_concept_match(db):
    # Fails if: ranking ignores term weight and the generic "energy" term pushes the Tesla row down
    solar = CT.CatalogItem(id="ha:solaredge", expert="gideon-ha", item="SolarEdge", summary="Solar inverter",
                            category="energy.solar_batteries", status="available")
    db.replace("ha:", [TESLA_FLEET, solar])
    rows = db.search(AL.expand("特斯拉"))
    assert rows[0]["id"] == "ha:tesla_fleet"


def test_search_filters_by_expert(db):
    db.replace("ha:", [TESLA_FLEET])
    db.replace("nas:", [CT.CatalogItem(id="nas:tesla_backup", expert="gideon-nas", item="tesla backup task",
                                        status="configured")])
    rows = db.search([("tesla", 1)], expert="gideon-nas")
    assert {r["id"] for r in rows} == {"nas:tesla_backup"}


def test_search_ranks_enabled_and_configured_above_available(db):
    enabled = CT.CatalogItem(id="ha:cap_x", expert="gideon-ha", item="light x", summary="tesla-related",
                              status="enabled")
    db.replace("ha:", [TESLA_FLEET, enabled])
    rows = db.search([("tesla", 1)])
    assert rows[0]["id"] == "ha:cap_x"


def test_search_per_expert_cap_prevents_one_expert_from_starving_limit(db):
    # Fails if: per_expert has no effect. gideon-ha has ~5000 rows vs a few dozen for others, and zero-weight
    # recall terms (gateway.say n-grams) match broadly; without a per-expert cap the largest expert fills `limit`
    # and small experts never appear (used by gateway.say.candidate_experts).
    ha_items = [CT.CatalogItem(id=f"ha:x{i}", expert="gideon-ha", item=f"x{i}", summary="network", status="available")
                for i in range(10)]
    db.replace("ha:", ha_items)
    db.replace("nas:", [CT.CatalogItem(id="nas:y", expert="gideon-nas", item="y", summary="network",
                                        status="available")])
    rows = db.search([("network", 0)], limit=4)                     # no grouping: all 4 slots taken by ha:
    assert {r["expert"] for r in rows} == {"gideon-ha"}
    rows = db.search([("network", 0)], limit=4, per_expert=1)        # cap 1 per expert: both experts appear
    assert {r["expert"] for r in rows} == {"gideon-ha", "gideon-nas"}


# ---------------- alias expansion ----------------

def test_aliases_expand_blank_is_empty():
    assert AL.expand("") == []
    assert AL.expand("   ") == []


def test_aliases_expand_includes_raw_and_whitespace_tokens_with_weight():
    out = dict(AL.expand("tesla battery"))
    assert out["tesla battery"] == AL.RAW_WEIGHT
    assert out["tesla"] == AL.TOKEN_WEIGHT and out["battery"] == AL.TOKEN_WEIGHT


def test_aliases_expand_brand_outweighs_concept():
    out = dict(AL.expand("特斯拉电量"))
    assert out["tesla"] == AL.BRAND_WEIGHT
    assert out["battery"] == AL.CONCEPT_WEIGHT
    assert out["tesla"] > out["battery"]


def test_aliases_expand_takes_max_weight_when_term_hit_twice():
    # "car" comes from two concept aliases (汽车 / 车, both "car") and is also typed by the user — take the max weight, not the sum
    out = dict(AL.expand("汽车 car"))
    assert out["car"] == max(AL.TOKEN_WEIGHT, AL.CONCEPT_WEIGHT)


# ---------------- rendering ----------------

def test_render_search_no_rows():
    assert "No matches" in CT.render_search([])


def test_render_search_respects_byte_budget_and_notes_truncation():
    # Fails if: rendering does not truncate and blows the 2KB budget Qwen reads
    rows = [{"id": f"ha:item_{i}", "expert": "gideon-ha", "item": f"Item {i}" * 5, "summary": "x" * 60,
             "status": "available", "requires": ""} for i in range(200)]
    out = CT.render_search(rows, budget_bytes=500)
    assert len(out.encode("utf-8")) <= 520          # budget + slack for the truncation note line
    assert "not shown" in out


def test_render_show_missing_id():
    assert "No such item" in CT.render_show(None, "ha:nope")


def test_render_show_includes_core_fields():
    row = {"id": "ha:tesla_fleet", "expert": "gideon-ha", "item": "Tesla Fleet", "status": "available",
           "category": "vehicles_transport.cars_evs", "summary": "x", "requires": "OAuth", "source_url": "u",
           "checked_at": "2026-10-19T00:00:00+00:00", "extra": {"domain": "tesla_fleet"}}
    out = CT.render_show(row, "ha:tesla_fleet")
    assert "Tesla Fleet" in out and "OAuth" in out and "tesla_fleet" in out


# ---------------- load_db ----------------

def test_load_db_file_mode_returns_none(tmp_path, monkeypatch):
    # Fails if: load_db still tries to connect without config/backlog.toml (store=db)
    monkeypatch.delenv("GIDEON_BACKLOG_STORE", raising=False)
    monkeypatch.setenv("GIDEON_BACKLOG_STORE", "file")
    db_obj, host = CT.load_db(tmp_path)
    assert db_obj is None and host == ""
