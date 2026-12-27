# -*- coding: utf-8 -*-
"""Online cloud model settings: a level's order takes effect on the next call, checks, trail / undo, panel view, catalog. A throwaway PG; pool / models are all fakes."""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

from gideon.agents import claude as CL, codex as CX, agy as AG, modelcatalog as MC, modelpanel as PN, modelprefs as MP
from gideon.agents import modeltiers as MT, poolclient as PC, poolpick as PP, runner as R
from gideon.agents.base import AgentTask, Attempt
from gideon.dev import agentuse, backlogdb as BD, devengine as DE

ROOT = Path(__file__).resolve().parents[1]
QUIET = {"notify": lambda *a: None}


@pytest.fixture
def db(pgdb, monkeypatch):
    """Throwaway PG, with every settings read / write in the process connected to it (= what another process / the next call sees)."""
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    rw = c.pg("gideon_rw", name)
    monkeypatch.setattr(MT, "_db", lambda root=None: (rw, "gideon", "friday"))
    monkeypatch.setattr(PC, "family_usable", lambda family, **kw: None)
    return c, name


MODELS = {
    "claude": [{"id": "claude-sonnet-5-6", "efforts": ["low", "medium", "high"], "vision": True, "context": 1_000_000},
               {"id": "claude-haiku-4-5", "efforts": [], "vision": True, "context": 200_000},
               {"id": "claude-opus-5-6", "efforts": ["low", "medium", "high"], "vision": True, "context": 1_000_000},
               {"id": "claude-blind-1", "efforts": ["high"], "vision": False, "context": 1_000_000},
               {"id": "claude-tiny-1", "efforts": ["high"], "vision": True, "context": 32_000}],
    "codex": [{"id": "gpt-6.2-sol", "efforts": ["low", "high"], "vision": True, "context": 500_000},
              {"id": "gpt-6.2-astra", "efforts": ["high"], "vision": True, "context": 500_000}],
    "agy": [{"id": "gemini-helium-medium", "efforts": [], "vision": None, "context": None},
            {"id": "gemini-helium-xhigh", "efforts": [], "vision": None, "context": None},
            {"id": "gemini-pro-orchestrator", "efforts": [], "vision": None, "context": None},
            {"id": "claude-opus-5-5-high", "efforts": [], "vision": None, "context": None}],
}


# Chinese by design: level / feature labels and PrefError texts are shown on the owner's model panel.
def catalog(models=MODELS):
    def fetch(engine):
        if engine not in models:
            raise ValueError("取不到")
        return models[engine]
    return MC.Catalog(MP.ModelPrefs(), fetch_fn=fetch)


class Fake:
    def __init__(self, name, seen):
        self.name, self.seen = name, seen

    def run(self, task, **kw):
        self.seen.append(self.name)
        return Attempt(self.name, "failed", "x")


def ran(chain=R.CHAIN, **task) -> list[str]:
    seen: list[str] = []
    R.run_agent(AgentTask(name="t", prompt="p", **task), {n: Fake(n, seen) for n in ("qwen", "codex", "agy", "claude")}, chain=chain)
    return seen


def test_new_order_applies_on_the_very_next_call_and_reset_restores_default(db):
    # Red if: an order change needs a restart / code change to take effect; restoring the default does not work
    before = ran()
    old, new = MP.ModelPrefs().set_order("default", ["claude", "qwen"], **QUIET)
    assert old is None and new == ("claude", "qwen")
    assert ran() == ["claude", "qwen"]
    assert ran(R.CLOUD_CHAIN) == ["claude"]                       # cloud takeover follows default, minus local
    MP.ModelPrefs().set_order("default", None, **QUIET)
    assert ran() == before


def test_levels_are_independent_and_reach_every_consumer(db):
    # Red if: some call path bypasses the setting (review chain / correction / dispatch engine order / consult / deals Q&A / popup ladder)
    from gideon.agents import consult
    from gideon.connectors import musepopup
    from gideon.doctor import run as DR
    p = MP.ModelPrefs()
    p.set_order("review", ["claude"], **QUIET)
    p.set_order("doctor", ["agy"], **QUIET)
    p.set_order("dev", ["codex"], **QUIET)
    p.set_order("ops", ["agy"], **QUIET)
    assert ran(R.REVIEW_CHAIN) == ["claude"] and ran(DR.CHAIN) == ["agy"] and list(DR.active_chain()) == ["agy"]
    assert DE.order_for() == ("codex",) and DE.order_for(ops=True) == ("agy",)
    assert ran()[0] == "qwen"                                     # the unchanged "default" level follows the default
    p.set_order("default", ["claude", "qwen"], **QUIET)
    assert list(consult.consult_chain()) == ["claude"] and list(musepopup.active_ladder()) == ["claude", "qwen"]


def test_changed_order_is_not_reshuffled_by_the_claude_first_window(db):
    # Red if: Alex put agy first and a window moves claude ahead (slicing / re-sorting must not either)
    MP.ModelPrefs().set_order("default", ["agy", "codex"], **QUIET)
    MP.ModelPrefs().set_order("review", ["agy", "claude"], **QUIET)
    got = R.active_chain(R.REVIEW_CHAIN, now=0.0)
    assert list(got) == ["agy", "claude"] and list(R.active_chain(got, now=0.0)) == ["agy", "claude"]
    assert list(R.active_chain(got[0:], now=0.0)) == ["agy", "claude"]


def test_order_with_no_usable_account_falls_back_to_default(db, monkeypatch):
    # Red if: every account of the only engine in a changed order is disabled → the feature has no model left
    MP.ModelPrefs().set_order("review", ["claude"], **QUIET)
    monkeypatch.setattr(PC, "family_usable", lambda family, **kw: False if family == "claude" else None)
    assert list(R.active_chain(R.REVIEW_CHAIN)) == ["codex", "agy"]


def test_search_task_keeps_the_local_tier(db):
    # Red if: after removing local from the order, search work only local can do has no model left
    MP.ModelPrefs().set_order("default", ["claude"], **QUIET)
    assert ran(tools="search") == ["qwen"]


@pytest.mark.parametrize("level,engines,why", [
    ("review", [], "至少要留一个"), ("review", ["qwen"], "不能用"), ("review", ["codex", "codex"], "重复"),
    ("default", ["qwen"], "Codex 或 Claude"), ("default", ["qwen", "agy"], "Codex 或 Claude"), ("code_review", ["agy"], "Codex 或 Claude"), ("cloud", ["codex"], "不单独设"), ("nope", ["codex"], "没有这一档"),
    ("ops", ["codex"], "不能用")])
def test_bad_orders_are_rejected_before_writing(level, engines, why):
    with pytest.raises(MP.PrefError, match=why):
        MP.ModelPrefs().set_order(level, engines, **QUIET)


def test_history_records_who_and_undo_walks_back_across_orders_and_models(db):
    # Red if: not recording who / from what to what; only one kind can be undone; repeated undo goes in circles
    p = MP.ModelPrefs()
    p.set_order("review", ["claude", "codex"], actor="alex", **QUIET)
    MC.set_model("claude.default", model="claude-opus-5-6", actor="alex", catalog=catalog(), notify=QUIET["notify"])
    log = p.history()
    assert log[0]["key"] == "claude.default" and log[0]["by"] == "alex@friday" and log[0]["new"]["model"] == "claude-opus-5-6"
    assert log[1]["key"] == "order:review" and log[1]["new"] == {"engines": ["claude", "codex"]} and log[1]["old"] is None
    assert p.undo(notify=QUIET["notify"], notify_tier=QUIET["notify"])["key"] == "claude.default"
    assert MT.resolve("claude").model == MT.seed()["claude.default"].model      # nothing in the DB before → back to the seed value
    assert p.undo(notify=QUIET["notify"])["key"] == "order:review" and p.orders() == {}
    with pytest.raises(MP.PrefError, match="没有可撤回"):
        p.undo(**QUIET)


class Proxy:
    """Wrap the DB connection to interfere around the settings transaction (drop it / someone else writes first / reply lost)."""

    def __init__(self, pg, before=None, drop=False, lose_reply=False):
        self.pg, self.before, self.drop, self.lose_reply = pg, before, drop, lose_reply

    def __getattr__(self, k):
        return getattr(self.pg, k)

    def __setattr__(self, k, v):
        object.__setattr__(self, k, v) if k in ("pg", "before", "drop", "lose_reply") else setattr(self.pg, k, v)

    def run(self, sql, *a, **kw):
        if not sql.startswith("BEGIN;"):
            return self.pg.run(sql, *a, **kw)
        if self.before:
            hook, self.before = self.before, None
            hook()
        out = "" if self.drop else self.pg.run(sql, *a, **kw)
        if self.drop or self.lose_reply:
            raise BD.UnknownOutcome("reply lost")
        return out


def proxied(monkeypatch, **kw):
    rw, schema, host = MT._db()
    monkeypatch.setattr(MT, "_db", lambda root=None: (Proxy(rw, **kw), schema, host))


def test_a_write_that_never_committed_is_not_reported_as_success(db, monkeypatch):
    # Red if: success reported although the write did not land (including an undo where "the value was already the same")
    proxied(monkeypatch, drop=True)
    with pytest.raises(MP.PrefError, match="no record of the write"):
        MP.ModelPrefs().set_order("review", ["claude"], **QUIET)
    with pytest.raises(MT.ModelTierError, match="no record of the write"):
        MT.tiers().set_tier("claude.review", effort="low", **QUIET)


def test_lost_reply_is_settled_by_readback_without_rewriting(db, monkeypatch):
    # Red if: rewriting on unknown outcome, or reporting failure although it was written
    proxied(monkeypatch, lose_reply=True)
    assert MP.ModelPrefs().set_order("review", ["claude"], **QUIET) == (None, ("claude",))
    assert [r["key"] for r in MP.ModelPrefs().history()] == ["order:review"]


def test_concurrent_changes_keep_the_audit_true_and_never_overwrite(db, monkeypatch):
    # Red if: someone else writes first and the audit records the wrong old value; a model change / undo overwrites what they just wrote
    MT.tiers().set_tier("claude.default", model="claude-sonnet-5-6", **QUIET)
    MP.ModelPrefs().set_order("review", ["claude"], **QUIET)
    rw, schema, host = MT._db()
    other = MP.ModelPrefs(pg=rw, schema=schema, host="other")
    proxied(monkeypatch, before=lambda: other.set_order("review", ["agy"], **QUIET))
    old, new = MP.ModelPrefs().set_order("review", ["codex"], **QUIET)
    assert (old, new) == (("agy",), ("codex",))                   # old value read inside the lock
    proxied(monkeypatch, before=lambda: other.tiers.set_tier("claude.default", model="claude-opus-5-6", **QUIET))
    with pytest.raises(MT.ModelTierError, match="just changed by someone else"):
        MT.tiers().set_tier("claude.default", effort="low", **QUIET)
    monkeypatch.setattr(MT, "_db", lambda root=None: (rw, schema, host))
    assert MT.resolve("claude").model == "claude-opus-5-6"
    proxied(monkeypatch, before=lambda: other.set_order("review", ["claude", "agy"], **QUIET))
    with pytest.raises((MP.PrefError, MT.ModelTierError), match="just changed by someone else"):
        MP.ModelPrefs().undo(notify=QUIET["notify"], notify_tier=QUIET["notify"])
    monkeypatch.setattr(MT, "_db", lambda root=None: (rw, schema, host))
    assert MP.ModelPrefs().orders()["review"] == ("claude", "agy")


def test_effort_only_change_refuses_if_the_model_moved_during_the_catalog_refresh(db):
    # Red if: changing only the effort restores the old model over one swapped in during the catalog refresh
    MT.tiers().set_tier("claude.default", model="claude-sonnet-5-6", **QUIET)

    def slow(engine):
        MT.tiers().set_tier("claude.default", model="claude-opus-5-6", **QUIET)
        return MODELS[engine]
    with pytest.raises(MT.ModelTierError, match="just changed by someone else"):
        MC.set_model("claude.default", effort="low", catalog=MC.Catalog(MP.ModelPrefs(), fetch_fn=slow), notify=QUIET["notify"])
    assert MT.resolve("claude").model == "claude-opus-5-6"


def test_undoing_the_first_ever_change_returns_to_the_value_that_was_in_use(db):
    # Red if: the value was not put in the DB before the first change, so undo can only delete the row and fall back to the repo copy, not the pre-change value
    p = MP.ModelPrefs()
    before = MT.tiers().get("claude.review")
    MT.tiers().set_tier("claude.review", effort="low", **QUIET)
    assert p.history()[0]["old"]["effort"] == before.effort
    p.undo(notify=QUIET["notify"], notify_tier=QUIET["notify"])
    t = MT.tiers()
    assert t.get("claude.review") == before and "claude.review" in t.in_db


def test_undoing_a_first_setting_from_the_old_log_restores_the_value_in_one_transaction(db, monkeypatch):
    # Red if: for an old audit row with empty old, undo deletes the row and leaves a later read to refill it → refill fails with the undo booked and the tier missing
    rw, schema, host = MT._db()
    MT.tiers().set_tier("claude.review", effort="low", **QUIET)
    rw.run(f"UPDATE {schema}.model_tier_log SET old = NULL;")
    reads = []
    monkeypatch.setattr(MT.ModelTiers, "_init_rows", lambda self, *a: reads.append(1) or a[-1])   # cannot be refilled afterwards
    MP.ModelPrefs().undo(notify=QUIET["notify"], notify_tier=QUIET["notify"])
    assert MT.resolve("claude", "review") == MT.seed()["claude.review"]
    assert MP.ModelPrefs().history()[0]["new"]["model"] == MT.seed()["claude.review"].model


def test_a_row_withdrawn_between_the_two_reads_is_not_written_back(db, monkeypatch):
    # Red if: the row is undone after the full-table read, and changing only the model writes the undone effort back
    rw, schema, host = MT._db()
    MT.tiers().set_tier("codex.custom", model="gpt-x", effort="low", **QUIET)
    real = MT.ModelTiers.table

    def then_withdrawn(self):
        got = real(self)
        rw.run(f"DELETE FROM {schema}.model_tier WHERE tier = 'codex.custom';")
        return got
    monkeypatch.setattr(MT.ModelTiers, "table", then_withdrawn)
    old, new = MT.tiers().set_tier("codex.custom", model="gpt-y", **QUIET)
    assert old is None and new.effort == ""


def test_db_down_uses_last_cache_then_repo_default_and_refuses_writes(db, monkeypatch, caplog):
    # Red if: a dead DB raises / silently drops Alex's order / writes a local substitute
    MP.ModelPrefs().set_order("review", ["claude"], **QUIET)
    assert ran(R.REVIEW_CHAIN) == ["claude"]                      # read once → cached

    class Dead:
        timeout = 1

        def run(self, sql):
            raise BD.Unreachable("unreachable")
    monkeypatch.setattr(MT, "_db", lambda root=None: (Dead(), "gideon", "friday"))
    assert ran(R.REVIEW_CHAIN) == ["claude"] and "local cache" in caplog.text
    with pytest.raises((MP.PrefError, BD.DbError)):
        MP.ModelPrefs().set_order("review", ["codex"], **QUIET)
    MP._cache_path().unlink()
    assert ran(R.REVIEW_CHAIN)[0] == "codex" and "repo default" in caplog.text


@pytest.mark.parametrize("name,model,effort,why", [
    ("claude.default", "claude-nope-9", None, "没有"), ("codex.default", "gpt-6.2-astra", None, "astra"),
    ("agy.dev", "gemini-helium-xhigh", None, "xhigh"), ("claude.default", "claude-sonnet-5-6", "max", "xhigh"),
    ("claude.default", "claude-blind-1", None, "看图"), ("claude.dev", "claude-tiny-1", None, "上下文"),
    ("codex.default", "gpt-6.2-sol", "medium", "不支持思考档"), ("agy.dev", "gemini-helium-medium", "high", "名字里"),
    ("claude.default", "claude-haiku-4-5", None, "带不了思考档"), ("agy.default", "gemini-pro-orchestrator", None, "带不了思考档"),
    ("agy.dev", "claude-opus-5-5-high", None, "没有能用的")])
def test_model_writes_are_checked_against_the_real_catalog(db, name, model, effort, why):
    # Red if: a model not in the list / disabled / above the cap / lacking capability is written to the DB
    with pytest.raises(MP.PrefError, match=why):
        MC.set_model(name, model=model, effort=effort, catalog=catalog(), notify=QUIET["notify"])
    assert MP.ModelPrefs().history() == []


def test_effort_follows_what_the_model_supports(db):
    _, new = MC.set_model("claude.default", model="claude-opus-5-6", catalog=catalog(), notify=QUIET["notify"])
    assert new.effort == "high"
    _, new = MC.set_model("claude.default", effort="low", catalog=catalog(), notify=QUIET["notify"])
    assert (new.model, new.effort) == ("claude-opus-5-6", "low")
    _, new = MC.set_model("agy.dev", model="gemini-helium-medium", catalog=catalog(), notify=QUIET["notify"])
    assert new.effort == ""


def test_catalog_falls_back_to_the_stored_copy_and_refuses_when_there_is_none(db):
    # Red if: any model name passes when the list cannot be fetched; or another machine (without that CLI) cannot make changes
    with pytest.raises(MP.PrefError, match="清单取不到"):
        MC.set_model("claude.default", model="claude-sonnet-5-6", catalog=catalog({}), notify=QUIET["notify"])
    assert catalog().get("claude")["note"] == ""                  # fetched → stored
    got = catalog({}).get("claude")
    assert [m["id"] for m in got["models"]][0] == "claude-sonnet-5-6" and "取不到" in got["note"]
    MC.set_model("claude.default", model="claude-opus-5-6", catalog=catalog({}), notify=QUIET["notify"])
    assert MT.resolve("claude").model == "claude-opus-5-6"


def test_a_model_new_in_the_catalog_is_selectable_without_code_change(db):
    # Red if: the selectable list is hardcoded
    models = {**MODELS, "agy": [*MODELS["agy"], {"id": "gemini-9-brandnew-high", "efforts": [], "vision": None, "context": None}]}
    MC.set_model("agy.default", model="gemini-9-brandnew-high", catalog=catalog(models), notify=QUIET["notify"])
    assert MT.resolve("agy").model == "gemini-9-brandnew-high"


def _order_show(table, site, category="", **kw):
    row = table["sites"].get(PP.site_key(site, category)) or table["sites"].get(site)
    chain = row and row["chain"]
    return [chain] if isinstance(chain, str) else chain


def test_pool_order_is_generated_from_the_tier_table(db, monkeypatch):
    # Red if: the tier changed but the pool ticket still uses a separately stored old model (dispatch settles as failed, runner runs the old model)
    monkeypatch.setattr(PP.PC, "order_show", _order_show)
    PP._ORDER_MEMO.clear()
    assert [e.text() for e in PP.order_for("gideon/dispatch", "claude")] == ["claude-sonnet-5-6 high"]
    MT.tiers().set_tier("claude.dev", model="claude-opus-5-6", notify=QUIET["notify"])
    assert [e.text() for e in PP.order_for("gideon/dispatch", "claude")] == ["claude-opus-5-6 high"]
    assert CL.ClaudeBackend()._order_for_task(AgentTask(name="t", prompt="p", tier="dev"))[0].model == "claude-opus-5-6"


def test_pool_sites_hold_structure_only_and_cannot_be_written_from_the_command_line(db, capsys):
    # Red if: the repo grows another handwritten order table / a model-calling site that bypasses the store; a call site in code is unregistered (would ask the owner)
    from gideon.dev import cli
    assert not (ROOT / "src/gideon/modelorders.json").exists()
    table = PP.load_table()["sites"]
    assert set(table) == set(PP.SITE_TIERS)
    for site in (CL.SessionAuth.SITE, CL.OneShotAuth.SITE):
        assert site in PP.SITE_TIERS
    with pytest.raises(SystemExit):
        cli.main(["pool", "order-set", "--site", "gideon/dispatch", "--chain", "claude-opus-5-6 high"])
    assert "invalid choice" in capsys.readouterr().err


def test_seed_and_model_docs_do_not_state_which_model_is_current():
    # Red if: seed comments / tier docs repeat "which model is in use now" and drift from the DB
    named = re.compile(r"claude-(opus|sonnet|haiku|fable)-\d|gpt-\d|gemini-[a-z0-9]+-")
    seed = (ROOT / "config/models.toml").read_text(encoding="utf-8").splitlines()
    assert not [x for x in seed if "#" in x and named.search(x.split("#", 1)[1])]
    for doc in ("model-panel.md", "model-tiers.md", "agents.md", "agy-dev.md"):
        assert not named.search((ROOT / "docs/design" / doc).read_text(encoding="utf-8")), doc


def test_seed_only_initializes_and_the_database_is_the_only_value_afterwards(db, monkeypatch):
    # Red if: missing tiers are not written to the DB (runtime keeps reading seeds); existing rows are overwritten by seeds; editing seeds still changes runtime
    rw, schema, host = MT._db()
    first = MT.tiers().table()
    assert set(MT.seed()) <= set(rw.run(f"SELECT tier FROM {schema}.model_tier;").split())
    edited = {n: MT.Tier(n, t.backend, "seed-edited-model", t.effort) for n, t in MT.seed().items()}
    monkeypatch.setattr(MT, "seed", lambda root=None: edited)
    assert MT.tiers().table() == first
    assert MP.ModelPrefs().history() == []                        # initialisation is not a change and is not in the undo chain


def test_a_failed_initialization_does_not_fail_the_read(db, monkeypatch):
    # Red if: with a read-only account / write timeout, a failed initialisation fails the whole tier read, or a seed poses as the DB value
    rw, schema, host = MT._db()

    class NoInsert(Proxy):
        def run(self, sql, *a, **kw):
            if sql.startswith(f"INSERT INTO {schema}.model_tier "):
                raise BD.DbError("permission denied")
            return self.pg.run(sql, *a, **kw)
    warns = []
    mt = MT.ModelTiers(pg=NoInsert(rw), schema=schema, host=host, warn=warns.append)
    table = mt.table()
    assert mt.source == "db" and "codex.doctor" not in table and table["qwen.default"].model == ""
    with pytest.raises(MT.ModelTierError, match="no such tier"):
        mt.get("codex.doctor")
    assert mt.seeded == [] and "initialisation not written" in warns[0]


def test_unreadable_database_uses_the_last_snapshot_and_without_one_no_cloud_model(db, monkeypatch):
    # Red if: a dead DB is replaced by old repo values; without a snapshot a registered call site is treated as "undefined" and the owner is asked
    monkeypatch.setattr(PP.PC, "order_show", _order_show)
    PP._ORDER_MEMO.clear()
    MT.tiers().set_tier("claude.dev", model="claude-opus-5-6", notify=QUIET["notify"])

    class Dead:
        timeout = 1

        def run(self, sql):
            raise BD.Unreachable("unreachable")
    monkeypatch.setattr(MT, "_db", lambda root=None: (Dead(), "gideon", "friday"))
    assert [e.text() for e in PP.order_for("gideon/dispatch", "claude")] == ["claude-opus-5-6 high"]
    MT._cache_path().unlink()
    with pytest.raises(PP.OrderError, match="no readable model"):
        PP.order_for("gideon/dispatch", "claude")
    asked = []
    monkeypatch.setattr(PP, "ask_owner_for_order", lambda *a, **k: asked.append(a))
    monkeypatch.setattr(CL, "which", lambda *a: "/x/claude")
    got = CL.ClaudeBackend().run(AgentTask(name="t", prompt="p"), cwd=ROOT)
    assert got.status == "unavailable" and "no readable model" in got.detail and asked == []


def test_panel_lists_every_registered_feature_with_chinese_name_order_and_source(db):
    # Red if: a feature is missing / an internal id leaks / order and source are wrong / the local model's position is invisible
    MP.ModelPrefs().set_order("review", ["claude", "codex"], **QUIET)
    view = PN.build(ROOT)
    uses = agentuse.load_uses(ROOT)
    rows = {f["label"]: f for f in view["features"]}
    assert {u.label for u in uses} <= set(rows) and not {u.id for u in uses} & set(rows)
    assert rows["撸毛帖子内容抽取"]["source"] == PN.SOURCE_CHANGED
    assert [e["engine"] for e in rows["撸毛帖子内容抽取"]["engines"]] == ["claude", "codex"]
    assert rows["撸毛帖子内容抽取"]["engines"][0]["tier"] == "claude.default"      # order follows the review level, models come from the default group
    assert rows["打卡失败监工"]["source"] == PN.SOURCE_EXCEPTION
    assert rows["学校公告总结"]["source"] == PN.SOURCE_DEFAULT and rows["学校公告总结"]["engines"][0]["engine"] == "qwen"
    assert rows["派活开发会话"]["level"] == "写代码"
    assert "审稿与深度分析" in PN.render(view)


def test_missing_label_or_level_turns_the_registry_gate_red():
    # Red if: a new feature passes without a Chinese name / level
    use = agentuse.load_uses(ROOT)[0]
    import dataclasses
    assert agentuse.panel_problems(use) == []
    assert agentuse.panel_problems(dataclasses.replace(use, label=use.id))
    assert agentuse.panel_problems(dataclasses.replace(use, level=""))


def test_exception_orders_in_the_registry_match_the_code():
    # Red if: a dedicated order changes in code but the panel still shows the old one
    declared = {u.id: u.order for u in agentuse.load_uses(ROOT) if u.order}

    def literal(path, name):
        for node in ast.parse((ROOT / path).read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == name:
                return ast.literal_eval(node.value)
    assert declared["alex-agent"] == literal("services/android_checkin/auto_checkin/autocheckin/alex_agent.py", "SUPERVISOR_CHAIN")
    assert declared["fix-session"] == literal("services/feishu_bot/fixsession.py", "CHAIN")
    for uid, path in (("moments-posted-check", "services/android_checkin/auto_checkin/autocheckin/moments_check.py"),
                      ("elsa-investigate", "services/feishu_bot/elsainv.py"),
                      ("voice-rewrite", "src/gideon/voice/rewrite.py")):
        text = (ROOT / path).read_text(encoding="utf-8")
        assert "chain=(" + ", ".join(f'"{x}"' for x in declared[uid]) + ("," if len(declared[uid]) == 1 else "") + ")" in text, uid
    assert set(declared) == {"alex-agent", "fix-session", "moments-posted-check", "elsa-investigate", "voice-rewrite"}


MODEL_NAME = re.compile(r"(claude-(opus|sonnet|haiku|fable)-\d[\w.-]*|gpt-\d[\w.-]*|gemini-[\w.-]*\d[\w.-]*|gemini-[a-z]+-(low|medium|high))")


def test_no_cloud_model_name_is_hardcoded_in_runtime_code():
    # Red if: a call site hardcodes a model / shorthand again (panel changes would not reach it)
    hits = []
    for base in ("src", "services"):
        for p in (ROOT / base).rglob("*.py"):
            rel = p.relative_to(ROOT).as_posix()
            if p.name.startswith("test_") or "/tests/" in rel or p.name == "conftest.py":
                continue
            for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
                if isinstance(n, ast.Constant) and isinstance(n.value, str) and MODEL_NAME.fullmatch(n.value.strip()):
                    hits.append(f"{rel}:{n.lineno} {n.value}")
                if isinstance(n, ast.keyword) and n.arg in ("claude_model", "codex_model") \
                        and isinstance(n.value, ast.Constant) and n.value.value:
                    hits.append(f"{rel}:{n.value.lineno} {n.arg}={n.value.value}")
                if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and n.value.value in CL.CLI_ALIASES:
                    hits.append(f"{rel}:{n.lineno} ={n.value.value}")
    assert not hits, hits


def _proc(stdout, rc=0):
    import subprocess
    return lambda argv, **kw: subprocess.CompletedProcess(argv, rc, stdout, "")


def test_each_backend_lists_its_own_models():
    codex = {"models": [{"slug": "gpt-a", "visibility": "list", "input_modalities": ["text", "image"], "context_window": 9,
                         "supported_reasoning_levels": [{"effort": "high"}, {"effort": "ultra"}]},
                        {"slug": "gpt-hidden", "visibility": "hide"}]}
    assert CX.list_models(_proc(json.dumps(codex)), exe="x") == [
        {"id": "gpt-a", "label": "gpt-a", "efforts": ["high"], "vision": True, "context": 9}]
    got = AG.list_models(_proc("Fetching available models...\ngemini-x-high\tGemini X (High)\n"), exe="x")
    assert [m["id"] for m in got] == ["gemini-x-high"]
    page = {"data": [{"id": "claude-z", "display_name": "Z", "max_input_tokens": 5,
                      "capabilities": {"image_input": {"supported": True}, "effort": {"high": {"supported": True},
                                                                                     "max": {"supported": True}}}}]}
    assert CL.list_models(tokens_fn=lambda: ["tok"], get=lambda url, headers: page) == [
        {"id": "claude-z", "label": "Z", "efforts": ["high"], "vision": True, "context": 5}]
    for broken in (lambda: CX.list_models(_proc("", 1), exe="x"), lambda: AG.list_models(_proc(""), exe="x")):
        with pytest.raises(ValueError, match="取不到|cannot get"):
            broken()

    def boom(url, headers):
        raise OSError(f"401 {headers['Authorization']}")
    with pytest.raises(ValueError) as e:
        CL.list_models(tokens_fn=lambda: ["sekret"], get=boom)
    assert "sekret" not in str(e.value)                           # credentials stay out of the exception


def test_cli_changes_order_shows_panel_and_undoes(db, capsys, monkeypatch):
    from gideon.dev import cli
    monkeypatch.setattr(MP, "_notify_order", lambda *a: None)
    assert cli.main(["models", "order", "review", "claude,codex"]) == 0
    assert cli.main(["models", "panel", "--json"]) == 0
    out = capsys.readouterr().out
    assert '"改过"' in out
    assert cli.main(["models", "log"]) == 0 and "order:review" in capsys.readouterr().out
    assert cli.main(["models", "undo"]) == 0 and MP.ModelPrefs().orders() == {}
    assert cli.main(["models", "order", "review", "qwen"]) == 1 and "不能用" in capsys.readouterr().err


def test_every_reader_falls_back_to_default_when_the_changed_order_has_no_usable_account(db, monkeypatch):
    # Red if: after switching to Claude only, all Claude accounts disabled → correction / review / dispatch has no model left
    from gideon.agents import consult
    from gideon.doctor import run as DR
    p = MP.ModelPrefs()
    for level in ("doctor", "code_review", "dev", "default"):
        p.set_order(level, ["claude"], **QUIET)
    monkeypatch.setattr(PC, "family_usable", lambda family, **kw: False if family == "claude" else None)
    assert MP.override("code_review") is None
    assert set(ran(DR.active_chain())) == {"codex", "agy"}        # a chain already taken and fed to run_agent behaves the same
    assert set(DE.order_for()) - {"claude"} and set(consult.consult_chain()) - {"claude"}


def test_order_is_read_once_per_call(db, monkeypatch):
    # Red if: one call reads the setting twice and a reorder midway reports the just removed engine as "disabled in the pool"
    MP.ModelPrefs().set_order("review", ["claude", "codex"], **QUIET)
    reads = []
    real = MP.ModelPrefs.orders
    monkeypatch.setattr(MP.ModelPrefs, "orders", lambda self: reads.append(1) or real(self))
    assert ran(R.REVIEW_CHAIN) == ["claude", "codex"] and len(reads) == 1


def test_panel_never_claims_a_local_model_the_runtime_does_not_use(db):
    MT.tiers().set_tier("qwen.default", model="some-local-model", **QUIET)
    local = [e for lv in PN.build(ROOT)["levels"] for e in lv["engines"] if e["engine"] == "qwen"]
    assert local and all(e["model"] == "本地网关默认" for e in local)


def test_token_request_never_follows_a_redirect():
    # Red if: the model list endpoint returns a cross-origin redirect and the subscription token follows it elsewhere
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    seen = []

    class Target(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    class Redirect(Target):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_address[1]}/x")
            self.end_headers()
    target, src = (ThreadingHTTPServer(("127.0.0.1", 0), h) for h in (Target, Redirect))
    for s in (target, src):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        with pytest.raises(OSError):
            CL._http_json(f"http://127.0.0.1:{src.server_address[1]}/", {"Authorization": "Bearer t"})
        assert seen == []
    finally:
        for s in (target, src):
            s.shutdown()
            s.server_close()


def test_catalog_token_tries_the_next_account_when_one_has_no_credential(monkeypatch):
    from gideon.agents import poolflow as PF
    monkeypatch.setattr(PC, "account_list", lambda family: [{"name": n, "enabled": True, "usable": True} for n in ("a", "b")])
    monkeypatch.setattr(PC, "call", lambda tool, args: args["name"])
    monkeypatch.setattr(PF, "machine_key", lambda: "friday")
    monkeypatch.setattr(PF, "load_env", lambda name: ({"CLAUDE_CODE_OAUTH_TOKEN": "tok-b"}, "") if name == "b" else ({}, "not delivered"))
    assert list(CL._pool_tokens()) == ["tok-b"]


def test_rows_holding_an_over_ceiling_value_can_still_be_changed_and_undone(db):
    # Red if: an old xhigh in the DB reads as high, the concurrency check compares the capped value with the raw one → never changeable; undo stuck on the same
    rw, schema, host = MT._db()
    rw.run(f"INSERT INTO {schema}.model_tier (tier, backend, model, effort, changed_by) VALUES "
           f"('codex.review', 'codex', 'gpt-6.2-sol', 'xhigh', 'old');")
    _, new = MT.tiers().set_tier("codex.review", effort="low", **QUIET)
    assert new.effort == "low"
    rw.run(f"UPDATE {schema}.model_tier_log SET old = old || '{{\"effort\": \"xhigh\"}}'::jsonb;")
    MP.ModelPrefs().undo(notify=QUIET["notify"], notify_tier=QUIET["notify"])
    assert MT.resolve("codex", "review").effort == "high"


def test_two_requests_for_the_same_order_record_one_change(db, monkeypatch):
    rw, schema, host = MT._db()
    other = MP.ModelPrefs(pg=rw, schema=schema, host="other")
    proxied(monkeypatch, before=lambda: other.set_order("review", ["claude"], **QUIET))
    with pytest.raises(MP.PrefError, match="just changed by someone else"):
        MP.ModelPrefs().set_order("review", ["claude"], **QUIET)
    assert len(other.history()) == 1


def test_undo_does_not_claim_success_when_the_database_cannot_be_read(db, monkeypatch):
    # Red if: a failed DB read treats the cache as current, undo "succeeds" but the override row remains
    MT.tiers().set_tier("claude.review", effort="low", **QUIET)
    rw, schema, host = MT._db()

    class Flaky(Proxy):
        def run(self, sql, *a, **kw):
            if sql.startswith("SELECT jsonb_build_object('model'"):
                raise BD.Unreachable("unreachable")
            return self.pg.run(sql, *a, **kw)
    monkeypatch.setattr(MT, "_db", lambda root=None: (Flaky(rw), schema, host))
    with pytest.raises(MT.ModelTierError, match="no blind edit"):
        MP.ModelPrefs().undo(notify=QUIET["notify"], notify_tier=QUIET["notify"])


def test_a_write_refreshes_the_local_copy_used_when_the_database_drops(db, monkeypatch):
    MP.ModelPrefs().set_order("review", ["claude"], **QUIET)
    MT.tiers().set_tier("claude.review", effort="low", **QUIET)

    class Dead:
        timeout = 1

        def run(self, sql):
            raise BD.Unreachable("unreachable")
    monkeypatch.setattr(MT, "_db", lambda root=None: (Dead(), "gideon", "friday"))
    assert MP.ModelPrefs().orders() == {"review": ("claude",)} and MT.resolve("claude", "review").effort == "low"


def test_search_does_not_add_the_local_model_to_an_explicit_cloud_only_chain(db):
    assert "qwen" not in ran(("claude",), tools="search")


def test_panel_shows_what_actually_runs_when_the_changed_order_is_unusable(db, monkeypatch):
    MP.ModelPrefs().set_order("doctor", ["claude"], **QUIET)
    monkeypatch.setattr(PC, "family_usable", lambda family, **kw: False if family == "claude" else None)
    row = next(x for x in PN.build(ROOT)["levels"] if x["id"] == "doctor")
    assert row["source"] == PN.SOURCE_IDLE and len(row["engines"]) == 3


def test_interrupted_catalog_response_falls_back_to_the_stored_copy():
    import http.client

    def cut(url, headers):
        raise http.client.IncompleteRead(b"x")
    with pytest.raises(ValueError, match="cannot get the Claude model list"):
        CL.list_models(tokens_fn=lambda: ["tok"], get=cut)


def test_changing_only_the_model_keeps_the_effort_alex_set(db):
    MC.set_model("claude.default", model="claude-sonnet-5-6", effort="low", catalog=catalog(), notify=QUIET["notify"])
    _, new = MC.set_model("claude.default", model="claude-opus-5-6", catalog=catalog(), notify=QUIET["notify"])
    assert new.effort == "low"


@pytest.mark.parametrize("boom", [RuntimeError, OSError, KeyError])
def test_a_broken_settings_read_never_fails_the_model_call(db, monkeypatch, boom):
    # Red if: an error reading settings fails the whole model call
    def raiser(self):
        raise boom("x")
    monkeypatch.setattr(MP.ModelPrefs, "orders", raiser)
    assert MP.override("review") is None and ran(R.REVIEW_CHAIN)


def test_removing_claude_from_the_dev_order_means_dispatch_does_not_wait_for_it(db, monkeypatch, tmp_path):
    # Red if: with no Claude in the order, dispatch still waits for its accounts / falls back to it
    from gideon.dev import dispatch as D
    monkeypatch.setattr(DE, "claude_gone", lambda: "")
    MP.ModelPrefs().set_order("ops", ["agy"], **QUIET)
    MP.ModelPrefs().set_order("dev", ["codex"], **QUIET)
    from types import SimpleNamespace
    fake = SimpleNamespace(engine=DE.AUTO, _now=lambda: 0.0)
    assert D.Dispatcher.needs_claude(fake, None) is False


def test_changed_dev_order_is_not_overridden_by_the_claude_first_fallback(db):
    MP.ModelPrefs().set_order("dev", ["agy", "claude", "codex"], **QUIET)
    got = DE.choose(DE.AUTO, ops=False, usage=None, accounts=None, agy_ready=lambda: (False, "cooling down"),
                    codex_ready=lambda: (False, "cooling down"), claude_ready=lambda: (False, "cooling down"), now=0.0)
    assert got.engine == DE.CODEX


def test_undo_of_a_row_already_removed_by_someone_else_is_not_reported_as_success(db):
    MT.tiers().set_tier("claude.review", effort="low", **QUIET)
    row = MP.ModelPrefs().last_change()
    MP.ModelPrefs().undo(notify=QUIET["notify"], notify_tier=QUIET["notify"])
    with pytest.raises(MT.ModelTierError, match="just changed by someone else"):
        MT.tiers().unset_tier("claude.review", undo_of=int(row["id"]), **QUIET)


def test_model_change_refuses_if_someone_changed_the_effort_during_the_catalog_refresh(db):
    MT.tiers().set_tier("claude.default", model="claude-sonnet-5-6", **QUIET)

    def slow(engine):
        MT.tiers().set_tier("claude.default", effort="low", **QUIET)
        return MODELS[engine]
    with pytest.raises(MT.ModelTierError, match="just changed by someone else"):
        MC.set_model("claude.default", model="claude-opus-5-6", catalog=MC.Catalog(MP.ModelPrefs(), fetch_fn=slow),
                     notify=QUIET["notify"])


def test_catalog_moves_on_when_the_first_account_is_rejected():
    import urllib.error

    def get(url, headers):
        if headers["Authorization"].endswith("a"):
            raise urllib.error.HTTPError(url, 401, "no", {}, None)
        return {"data": [{"id": "claude-z"}]}
    assert [m["id"] for m in CL.list_models(tokens_fn=lambda: ["a", "b"], get=get)] == ["claude-z"]


def test_a_malformed_token_never_shows_up_in_the_error():
    # Red if: with an invalid header, http.client's ValueError text carries the token and the catalog note prints it on the command line
    with pytest.raises(ValueError) as e:
        CL.list_models(tokens_fn=lambda: ["sekret\nx"], get=CL._http_json)
    assert "sekret" not in str(e.value) and e.value.__context__ is None          # the original exception is not chained either

