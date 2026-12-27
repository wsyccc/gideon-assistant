# -*- coding: utf-8 -*-
"""Gideon model tier table: DB read/write, cache fallback, edits apply immediately, runner's codex argv always has -m. DB = a throwaway pgdb PG."""
from __future__ import annotations

import pytest

from gideon.agents import base, modeltiers as MT
from gideon.dev import backlogdb as BD


@pytest.fixture
def tbl(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    sent = []
    mt = MT.ModelTiers(pg=c.pg("gideon_rw", name), schema="gideon", host="mac", warn=sent.append)
    return mt, sent, c, name


def test_seed_values_are_high_capped_and_review_tiers_exist():
    s = MT.seed()
    assert s["codex.default"].model == "gpt-6.2-sol" and s["codex.review"].model == "gpt-6.2-sol"
    assert s["codex.dev"].model == "gpt-6.2-sol"
    assert {"claude.default", "claude.review", "claude.dev", "qwen.default", "agy.default"} <= set(s)


def test_file_store_uses_seed_silently(tmp_path):
    warns = []
    mt = MT.ModelTiers(warn=warns.append)            # conftest pins GIDEON_BACKLOG_STORE=file
    assert mt.get("codex.default").model == "gpt-6.2-sol" and mt.source == "seed" and not warns


def test_set_roundtrip_audit_notify_and_takes_effect_next_read(tbl):
    # Fails if: set does not write the DB / read back / audit / notify, or the next get still returns the old value
    mt, _, c, name = tbl
    pushed = []
    assert mt.get("codex.default").model == "gpt-6.2-sol" and mt.source == "db"     # empty DB -> seeds written into it
    old, new = mt.set_tier("codex.default", model="gpt-x", effort="low", notify=lambda *a: pushed.append(a))
    assert old.model == "gpt-6.2-sol" and new.model == "gpt-x"
    assert mt.get("codex.default").model == "gpt-x" and mt.in_db == set(MT.seed())
    old, new = mt.set_tier("codex.default", model="gpt-y", notify=lambda *a: pushed.append(a))
    assert old.model == "gpt-x" and new.model == "gpt-y" and new.effort == "low"
    assert len(pushed) == 2
    log = BD.Pg.run(c.pg("gideon_admin", name), "SELECT count(*) FROM gideon.model_tier_log;").strip()
    assert log == "2"


def test_agy_tier_can_be_written_to_the_db(tbl):
    # Fails if: migration 0029 did not widen model_tier's CHECK, or the cloud high cap lets xhigh through
    mt, *_ = tbl
    old, new = mt.set_tier("agy.default", model="gemini-4-neon-high", notify=lambda *a: None)
    assert new.backend == "agy" and mt.get("agy.default").model == "gemini-4-neon-high" and "agy.default" in mt.in_db
    with pytest.raises(MT.ModelTierError, match="permanently capped at high"):
        mt.set_tier("agy.default", model="gemini-4-neon-xhigh", notify=lambda *a: None)
    with pytest.raises(MT.ModelTierError, match="does not accept effort"):
        mt.set_tier("agy.default", effort="ultra", notify=lambda *a: None)


def test_set_rejects_bad_name_and_empty(tbl):
    mt, *_ = tbl
    with pytest.raises(MT.ModelTierError):
        mt.set_tier("gpt.default", model="x")
    with pytest.raises(MT.ModelTierError):
        mt.set_tier("codex.default")


def test_db_unreachable_uses_cache_with_warning_not_global_default(tbl, tmp_path):
    # Fails if: a dead DB falls back silently (no warning) / the cache is not used
    mt, warns, c, name = tbl
    mt.set_tier("codex.default", model="gpt-cached", notify=lambda *a: None)
    mt.table()                                           # refresh the cache
    class Dead:
        timeout = 1
        def run(self, sql):
            raise BD.Unreachable("unreachable")
    bad = MT.ModelTiers(pg=Dead(), warn=warns.append)
    t = bad.get("codex.default")
    assert t.model == "gpt-cached" and bad.source == "cache" and warns and "using local snapshot (read at " in warns[-1]


def test_db_unreachable_without_a_snapshot_gives_no_cloud_model_from_the_repo():
    # Red if: DB unreadable and no local snapshot, yet repo seeds are substituted (a second set of values); local tiers become unavailable too
    warns = []
    class Dead:
        timeout = 1
        def run(self, sql):
            raise BD.Unreachable("unreachable")
    mt = MT.ModelTiers(pg=Dead(), warn=warns.append)
    with pytest.raises(MT.ModelTierError, match="no local snapshot either"):
        mt.get("codex.default")
    assert mt.source == "none" and warns and mt.get("qwen.default").model == ""
    MT._cache_path().write_text('{"fetched_at": 1, "tiers": {}}', encoding="utf-8")   # an old snapshot without local tiers
    assert mt.get("qwen.default").model == "" and mt.source == "cache"


def test_resolve_reads_table_each_call(monkeypatch):
    # Fails if: tiers are cached in-process -> edits need a restart to apply
    seq = iter(["m1", "m2"])
    def fake_table(self):
        return {"codex.default": MT.Tier("codex.default", "codex", next(seq), "high")}
    monkeypatch.setattr(MT.ModelTiers, "table", fake_table)
    monkeypatch.setattr(MT, "_default", None)
    assert MT.resolve("codex").model == "m1" and MT.resolve("codex").model == "m2"


def test_agent_task_has_no_hardcoded_review_models():
    assert not hasattr(base, "REVIEW_CODEX_MODEL") and base.AgentTask(name="x", prompt="p").tier == "default"
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    hits = [str(p) for p in list((root / "src").rglob("*.py")) + list((root / "services").rglob("*.py"))
            if "gpt-6.1-sol" in p.read_text(encoding="utf-8")]
    assert not hits


def test_seed_runtime_tiers_think_high_and_qwen_untouched():
    """Every cloud reasoning tier is permanently capped at high (no xhigh/max), astra is never used;
    Qwen thinking stays at runner.THINK_EFFORT = medium.
    Fails if: a seed sets some cloud tier to xhigh / max / astra, or raises Qwen's default thinking."""
    from gideon.agents import runner
    s = MT.seed()
    for name, t in s.items():
        if t.backend in ("codex", "claude"):
            assert t.effort == "high", name
            assert t.effort in MT.EFFORTS[t.backend], name
            assert "astra" not in t.model.lower(), name
    assert s["claude.default"].model == "claude-sonnet-5-6" and s["claude.dev"].model == "claude-sonnet-5-6"
    assert s["claude.review"].model == "claude-opus-5-6" and s["claude.doctor"].model == "claude-opus-5-6"
    assert s["codex.default"].model == "gpt-6.2-sol" and s["codex.dev"].model == "gpt-6.2-sol"
    assert s["qwen.default"].effort == "" and runner.THINK_EFFORT == "medium"


def test_claude_aliases_resolve_to_5_6():
    """bl-b7bc457e. Red if: the `sonnet` / `opus` shorthands still map to the previous generation."""
    from gideon.agents import claude as CL
    assert CL._normalize_claude_model("sonnet") == "claude-sonnet-5-6"
    assert CL._normalize_claude_model("Opus") == "claude-opus-5-6"
    assert CL._normalize_claude_model("claude-opus-5-5") == "claude-opus-5-5"   # an explicit full name is untouched


def test_set_rejects_effort_the_backend_does_not_know_and_above_ceiling(tbl):
    # Fails if: an unknown effort / above the permanent high cap (xhigh/max) / banned model astra gets into the DB
    mt, *_ = tbl
    for name, bad in (("claude.default", "none"), ("claude.default", "bogus"), ("codex.default", "ultra"),
                      ("qwen.default", "xhigh")):
        with pytest.raises(MT.ModelTierError, match="does not accept effort"):
            mt.set_tier(name, effort=bad, notify=lambda *a: None)
    for name, high_bad in (("claude.default", "xhigh"), ("codex.default", "max"), ("agy.default", "xhigh")):
        with pytest.raises(MT.ModelTierError, match="permanently capped at high"):
            mt.set_tier(name, effort=high_bad, notify=lambda *a: None)
    with pytest.raises(MT.ModelTierError, match="astra"):
        mt.set_tier("codex.dev", model="gpt-6.2-astra", notify=lambda *a: None)
    assert mt.set_tier("claude.default", effort="high", notify=lambda *a: None)[1].effort == "high"
    assert mt.set_tier("codex.default", effort="high", notify=lambda *a: None)[1].effort == "high"
    assert mt.set_tier("claude.dev", model="claude-opus-5-5", effort="", notify=lambda *a: None)[1].effort == ""
