# -*- coding: utf-8 -*-
"""Idle registration + pricing research + listing drafts. The DB is the throwaway PG from tests/pgtmp.py; search / model / FX / ssh are all fake, no network.
Owner messages, card text, scrub category labels and pricing basis strings are Chinese by design (family-facing I/O)."""
from __future__ import annotations

import json

import pytest

from gideon.agents.base import AgentResult
from gideon.dev import backlogdb as BD
from gideon.idle import cli as C
from gideon.idle import draft as D
from gideon.idle import fx as FX
from gideon.idle import media as M
from gideon.idle import pricing as P
from gideon.idle import research as R
from gideon.idle import revise as RV
from gideon.idle import scrub as S
from gideon.idle.store import Conflict, IdleError, Store


@pytest.fixture
def store(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return Store(c.pg("gideon_rw", name))


def fx_fetch(url):
    cur = url.split("base=")[1].split("&")[0]
    return json.dumps({"date": "2026-10-30", "rates": {"CAD": {"CNY": 0.21, "USD": 1.4}.get(cur, 1.0)}})


# ---------- FX ----------
def test_fx_carries_source_and_date_and_refuses_garbage():
    # Fails if: FX rate lacks source / date, or a broken endpoint still yields an invented number
    r = FX.rate("RMB", "CAD", fx_fetch)
    assert r["rate"] == 0.21 and r["date"] == "2026-10-30" and "frankfurter" in r["source"]
    assert FX.rate("CAD", "CAD")["rate"] == 1.0
    with pytest.raises(FX.FxError):
        FX.rate("RMB", "CAD", lambda u: "not json")
    with pytest.raises(FX.FxError):
        FX.rate("RMB", "CAD", lambda u: json.dumps({"date": "x", "rates": {"CAD": 0}}))
    with pytest.raises(FX.FxError):
        FX.rate("EUR2", "CAD", fx_fetch)


# ---------- pricing ----------
def comp(src, p, sold=False):
    return {"source": src, "price_cad": p, "sold": sold, "url": "u"}


def test_pricing_prefers_sold_then_listing_and_never_invents():
    # Fails if: a price is given without data / sold prices aren't preferred / asking prices aren't discounted
    s = P.suggest([comp("ebay_sold", 100, True), comp("ebay_sold", 120, True), comp("kijiji", 300)], orig_cad=400, condition="good", floor_cad=None)
    assert s["ok"] and s["list_cad"] == 110 and "已成交" in s["basis"] and s["floor_cad"] == 95
    s = P.suggest([comp("kijiji", 100), comp("facebook", 120)], orig_cad=None, condition="good", floor_cad=None)
    assert s["list_cad"] == 100 and "在售" in s["basis"]            # 110 × 0.9 = 99 -> rounded to 100
    bad = P.suggest([comp("kijiji", 100)], orig_cad=300, condition="good", floor_cad=None)
    assert bad["ok"] is False and "list_cad" not in bad


def test_pricing_official_only_is_low_confidence_and_cap_and_floor_conflict():
    s = P.suggest([comp("official", 1000)], orig_cad=None, condition="good", floor_cad=None)
    assert s["ok"] and s["list_cad"] == 510 and any("可信度低" in w for w in s["warnings"])
    capped = P.suggest([comp("kijiji", 500), comp("kijiji", 520)], orig_cad=300, condition="good", floor_cad=None)
    assert capped["list_cad"] <= 300 and any("封顶" in w for w in capped["warnings"])
    hi = P.suggest([comp("kijiji", 100), comp("kijiji", 100)], orig_cad=None, condition="good", floor_cad=200)
    assert hi["list_cad"] >= 200 and hi["floor_cad"] == 200 and any("底价" in w for w in hi["warnings"])


# ---------- privacy gate ----------
@pytest.mark.parametrize("text,kind", [
    ("Pickup at 1234 Main Street", "门牌街道"), ("V0X 1A1 area", "邮编"), ("call 604-555-1234", "电话"),
    ("mail me a@b.com", "邮箱"), ("come to my house", "在家"), ("我在家等你", "在家"), ("Mia says hi", "家人名")])
def test_scrub_catches_private_info(text, kind):
    # Fails if: any category of private info slips through
    assert kind in S.check(text, ("Mia",))


def test_scrub_lets_normal_ad_through():
    assert S.check("Sony WH-1000XM4 headphones, 3 years old, comes with case and cable. 4 stars. $120.", ("Mia",)) == []


def test_public_pickup_and_private_address_are_separate(monkeypatch, tmp_path):
    # Fails if: the configured street address becomes a global exception for ordinary messages, or is spliced into the public pickup line.
    from gideon.connectors.idle import scrub_text

    old = "1234 Pine Road, Example City"
    assert scrub_text({"text": f"Pickup at {old}"}, None)["clean"] is False
    for variant in ("1234 Pine", "1234 PineRd", "１２３４ Pine Rd., Example City", "**1234** **Pine** Road",
                    "1234—Pine Road", "1234–Pine Road"):
        assert S.DEAL_PICKUP in S.check(f"Pickup at {variant}.")
    assert scrub_text({"text": "Pickup near Example Mall, Example City."}, None)["clean"] is True
    assert S.pickup_line() == "Pickup near Example Mall, Example City."
    assert "门牌街道" in S.check(f"Pickup at 432 - {old}")
    assert "门牌街道" in S.check(f"Pickup at {old} #432.")
    for text, category in (("9041 Example Road", "门牌街道"), ("604-555-1234", "电话"), ("6045551234", "电话"),
                           ("contact@example.com", "邮箱"), ("unit 432", "单元号")):
        assert category in S.check(f"Pickup at {old}, {text}")
    (tmp_path / "idle.toml").write_text('public_pickup = "Central Library"\ndeal_pickup = "9041 Example Road, Riverton"')
    monkeypatch.setattr(S, "config_dir", lambda: tmp_path)
    assert S.check(old) == ["门牌街道"]
    assert S.check("Pickup at 9041 Example Road, Riverton.")
    assert S.pickup_line() == "Pickup near Central Library, Riverton."
    (tmp_path / "idle.toml").write_text('public_pickup = "Central Library"\ndeal_pickup = "9041 Example Road"')
    assert S.check(S.pickup_line()) == []
    assert S.check("Pickup at 9041 Example Road.", approved_pickup="9041 Example Road") == []
    (tmp_path / "idle.toml").write_text('pickup_address = "9041 Example Road, Riverton"')
    assert S.check("Pickup at 9041 Example Road, Riverton")
    assert not S.check(S.pickup_line()) and "9041" not in S.pickup_line()


def test_model_inputs_keep_field_names_and_omit_deal_pickup():
    # Fails if: the home address from registration notes or revision text reaches the model request, or redaction breaks JSON field names.
    address = "1234 Pine Road, Example City"
    item = {"name": f"Lamp near {address}", "notes": f"Located at {address}", "draft": {}}
    tasks = []

    def runner(task):
        tasks.append(task)
        return AgentResult(ok=True, data={"title": "Lamp", "description_en": "Working lamp.",
                                          "description_zh": "可用台灯", "model": "Generic", "category": "Lighting"})

    R.identify(item, [], runner=runner)
    D._model_text(item, {}, runner)
    RV.rewrite(item, f"Trim the description. Pickup: {address}.", runner=runner)
    assert all(address not in task.prompt for task in tasks)
    assert all('"description_en"' in task.prompt and '"description_zh"' in task.prompt for task in tasks[1:])


# ---------- store / state flow ----------
def test_store_flow_readback_and_illegal_transition(store):
    # Fails if: an illegal transition is allowed / a later concurrent write overwrites an earlier one
    it = store.add(name="Sony headphones", orig_price=300, orig_currency="CAD", orig_cad=300)
    assert it["status"] == "registered" and it["id"].startswith("idle-")
    with pytest.raises(Conflict):
        store.transition(it["id"], "approved")
    r = store.transition(it["id"], "researched", research={"a": 1})
    assert r["status"] == "researched" and r["research"] == {"a": 1} and r["rev"] == it["rev"] + 1
    with pytest.raises(Conflict):
        store.transition(it["id"], "drafted", expect="registered")       # no longer registered
    with pytest.raises(IdleError):
        store.add(name="x", orig_currency="EUR")
    with pytest.raises(IdleError):
        store.transition(it["id"], "drafted", bogus=1)


def test_register_stores_fx_with_source_and_rejects_without_rate(store):
    it = C.register(store, name="Rice cooker", folder="rice", price=1000, currency="RMB", condition="good", floor_cad=60, fetch=fx_fetch)
    assert it["orig_cad"] == 210 and it["fx"]["date"] == "2026-10-30" and it["folder"] == "/volume1/家/闲置/rice"
    n = len(store.list())
    with pytest.raises(FX.FxError):
        C.register(store, name="y", price=10, currency="RMB", fetch=lambda u: "bad")
    assert len(store.list()) == n                       # FX unavailable -> nothing written
    with pytest.raises(M.MediaError):
        C.register(store, name="z", folder="../etc", fetch=fx_fetch)


# ---------- research verification ----------
POOL = {
    "https://ebay.ca/1": {"title": "Sony XM4 SOLD $110.00", "content": "Sold Oct 2"},
    "https://ebay.ca/2": {"title": "Sony XM4", "content": "Sold for $130 on Oct 5"},
    "https://kijiji.ca/3": {"title": "Sony XM4 headphones", "content": "Asking $150"},
    "https://sony.ca/p": {"title": "Sony XM4", "content": "Now $399.99 new"},
}


def test_verify_drops_invented_prices_urls_and_classifies_by_domain():
    # Fails if: model-invented prices / URLs are accepted; source category follows the model instead of the domain
    raw = [{"url": "https://ebay.ca/1", "price": 110, "currency": "CAD", "sold": True},
           {"url": "https://kijiji.ca/3", "price": 99, "currency": "CAD"},          # price not in the text -> dropped
           {"url": "https://made.up/x", "price": 50, "currency": "CAD"},           # URL not returned by search -> dropped
           {"url": "https://kijiji.ca/3", "price": 150, "currency": "USD", "sold": True},   # domain decides: kijiji is never "sold"
           {"url": "https://sony.ca/p", "price": 399.99, "currency": "CAD", "official": True},
           {"url": "https://ebay.ca/2", "price": 130, "currency": "CAD", "sold": False}]  # eBay without a sold marker -> other
    out, dropped, rates = R.verify_comps(raw, POOL, fx_fetch)
    assert dropped == 2
    by = {(c["url"], c["source"]) for c in out}
    assert ("https://ebay.ca/1", "ebay_sold") in by and ("https://sony.ca/p", "official") in by
    k = [c for c in out if c["url"] == "https://kijiji.ca/3"][0]
    assert k["source"] == "kijiji" and not k["sold"] and k["price_cad"] == 210.0       # USD 1.4
    assert ("https://ebay.ca/2", "other") in by and rates["USD"]["rate"] == 1.4


def fake_runner(ident=None, comps=None, draft=None, fail=()):
    def run(task, **kw):
        if task.name in fail:
            return AgentResult(ok=False)
        data = {"idle-identify": ident or {"brand": "Sony", "model": "WH-1000XM4", "category": "Electronics", "confidence": 0.9},
                "idle-comps": {"comps": comps if comps is not None else [
                    {"url": "https://ebay.ca/1", "price": 110, "currency": "CAD", "sold": True},
                    {"url": "https://ebay.ca/2", "price": 130, "currency": "CAD", "sold": True},
                    {"url": "https://kijiji.ca/3", "price": 150, "currency": "CAD"}]},
                "idle-draft": draft or {"title": "Sony WH-1000XM4 Headphones", "description_en": "Great ANC headphones, lightly used.",
                                        "description_zh": "降噪耳机,轻度使用。"}}[task.name]
        return AgentResult(ok=True, data=data, backend="fake")
    return run


def fake_search(q):
    return {"results": [{"url": u, "title": v["title"], "content": v["content"]} for u, v in POOL.items()]}


def fake_ssh(argv, timeout=30):
    cmd = argv[-1]
    if cmd.startswith("ls"):
        return 0, "a.jpg\nb.png\nclip.mp4\nnote.txt\n".encode()
    return 0, b"IMG"


def test_process_end_to_end_makes_draft_card_and_persists(store):
    # Fails if: draft price doesn't come from research / pickup includes an address / state not persisted / card has no buttons / basis has no links
    it = C.register(store, name="Sony headphones", folder="sony", price=300, currency="CAD", condition="good", fetch=fx_fetch)
    sent = []
    out = C.process(store, it["id"], send=lambda card, item: sent.append(card), runner=fake_runner(), search=fake_search, fetch=fx_fetch, run=fake_ssh)
    row = store.get(it["id"])
    d = row["draft"]
    assert row["status"] == "drafted" and d["price_cad"] == out["price_cad"] == 120
    assert d["images"] == ["a.jpg", "b.png"] and d["pickup_en"] == S.pickup_line()
    assert S.check(json.dumps(d, ensure_ascii=False)) == []
    assert len(row["research"]["comps"]) == 3 and row["research"]["suggestion"]["ok"]
    acts = [a for e in sent[0]["elements"] if e.get("tag") == "action" for a in e["actions"]]
    assert [a["value"]["act"] for a in acts] == ["approve", "revise"] and all(a["value"]["idle"] == it["id"] for a in acts)
    assert "https://ebay.ca/1" in json.dumps(sent[0], ensure_ascii=False)
    assert "schema" not in sent[0] and "collapsible_panel" not in json.dumps(sent[0])      # cards with buttons must use the legacy structure; schema 2.0 is rejected by Feishu (230099)


def test_draft_falls_back_to_template_when_model_fails_or_leaks_address(store):
    # Fails if: model copy containing an address is still used / model failure means no draft
    it = store.add(name="Lamp", condition="good", orig_cad=50)
    research = {"identified": {"category": "Home"}, "suggestion": {"ok": True, "list_cad": 20, "low_cad": 15, "high_cad": 25, "floor_cad": 15}}
    d = D.build(store.get(it["id"]), research, [], runner=fake_runner(draft={"title": "Lamp", "description_en": "Pick up at 12 Oak Street", "description_zh": "好"}))
    assert d["template_used"] and S.check(d["description_en"]) == []
    d = D.build(store.get(it["id"]), research, [], runner=fake_runner(fail=("idle-draft",)))
    assert d["template_used"] and d["price_cad"] == 20
    with pytest.raises(D.DraftError):
        D.build(store.get(it["id"]), {"suggestion": {"ok": False, "basis": "不足"}}, [], runner=fake_runner())


def test_legacy_draft_card_requires_refresh_before_approval(store):
    # With an old card and a privately-sent address still in the DB, the old approve button must not push the draft to publishing.
    it = store.add(name="Lamp")
    store.transition(it["id"], "researched")
    draft = {"title": "Lamp", "price_cad": 20, "price_range_cad": [15, 25], "floor_cad": 15, "category": "Home",
             "condition": "Good", "description_en": "A lamp.", "description_zh": "台灯。",
             "pickup_en": "Pickup at 1234 Pine Road, Example City.", "images": []}
    row = store.transition(it["id"], "drafted", draft=draft)
    card = json.dumps(D.draft_card(row, draft, {}), ensure_ascii=False)
    assert "Pickup near Example Mall, Example City." in card and "1234 Pine Road" not in card and "approve" not in card
    toast, _ = D.handle_action(store, {"idle": it["id"], "act": "approve"}, is_owner=True)
    assert "取货地点已更新" in str(toast) and store.get(it["id"])["status"] == "drafted"


def test_process_stops_without_comps_and_leaves_status(store):
    # Fails if: a draft is forced out without comparables
    it = store.add(name="Mystery box")
    with pytest.raises(D.DraftError):
        C.process(store, it["id"], runner=fake_runner(comps=[]), search=fake_search, fetch=fx_fetch, run=fake_ssh)
    assert store.get(it["id"])["status"] == "researched"         # research kept; no draft, no invented price


def test_search_all_failing_aborts_before_state_change(store):
    # Fails if: state advances even though every search failed
    from gideon.connectors import web as W
    it = store.add(name="Thing")

    def boom(q):
        raise W.SearchError("down")
    with pytest.raises(R.ResearchError):
        R.run(store, it["id"], [], runner=fake_runner(), search=boom)
    assert store.get(it["id"])["status"] == "registered"


# ---------- buttons ----------
def test_card_buttons_owner_only_idempotent_and_state(store):
    # Fails if: a non-owner can tap / a double tap takes effect twice / a non-draft state can be changed
    it = store.add(name="Lamp")
    store.transition(it["id"], "researched", research={})
    store.transition(it["id"], "drafted", draft={"title": "Lamp", "price_cad": 20})
    v = {"idle": it["id"], "act": "approve"}
    resp, card = D.handle_action(store, v, is_owner=False)
    assert resp["toast"]["type"] == "error" and store.get(it["id"])["status"] == "drafted"
    resp, card = D.handle_action(store, v, is_owner=True)
    assert resp["toast"]["type"] == "success" and store.get(it["id"])["status"] == "approved" and card
    resp, card = D.handle_action(store, v, is_owner=True)
    assert resp["toast"]["type"] == "info" and card is None
    resp, _ = D.handle_action(store, {"idle": it["id"], "act": "revise"}, is_owner=True)
    assert resp["toast"]["type"] == "info" and store.get(it["id"])["status"] == "approved"


# ---------- folders ----------
def test_media_paths_confined_to_root():
    # Fails if: a folder name with .. escapes the idle root
    assert M.folder_of("x/y") == "/volume1/家/闲置/x/y"
    for bad in ("", "..", "a/../b", "/etc"):
        with pytest.raises(M.MediaError):
            M.folder_of(bad)
    with pytest.raises(M.MediaError):
        M.list_media("/volume1/other", fake_ssh)
    got = M.list_media("/volume1/家/闲置/sony", fake_ssh)
    assert got == {"images": ["a.jpg", "b.png"], "videos": ["clip.mp4"]}


# ---------- capability ----------
class Ctx:
    def __init__(self, st):
        self.idle_store = st


def test_capability_register_before_effect_failures_and_readback(store, monkeypatch):
    # Fails if: registration proceeds without an FX rate / non-numeric prices are swallowed / no read-back check
    from gideon.connectors import idle as CI
    from gideon.core.executor import BeforeEffectError
    monkeypatch.setattr(FX, "_http", fx_fetch)
    monkeypatch.setattr(C, "FX", FX)
    ctx = Ctx(store)
    # fetch's default is bound at def time, so use a path other than the injected register: CAD needs no FX rate
    out = CI.register({"name": "Lamp", "price": "40", "currency": "CAD", "condition": "good"}, ctx)
    assert out["orig_cad"] == 40 and CI.verify_register({"name": "Lamp"}, out, ctx)[0] is True
    assert CI.verify_register({"name": "Other"}, out, ctx)[0] is False
    for bad in ({"name": ""}, {"name": "x", "price": "abc"}, {"name": "x", "price": "5", "currency": "EUR"},
                {"name": "x", "folder": "../up"}):
        with pytest.raises(BeforeEffectError):
            CI.register(bad, ctx)
    assert [i["name"] for i in CI.list_items({}, ctx)["items"]] == ["Lamp"]


def test_idle_run_service_points_at_a_real_entry_script_and_runs_empty(store):
    # Fails if: the idle-run scheduled command points to a missing script (it once couldn't start because -m gideon.idle.cli wasn't found under bin/gideon-python); exit 0 when nothing is pending
    import tomllib
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    sv = [s for s in tomllib.loads((root / "config/services.toml").read_text())["service"] if s["id"] == "idle-run"][0]
    script = sv["command"].split()[1]
    assert (root / script).is_file() and sv["host"] == "server" and sv["kind"] == "cron"
    assert C.main(["run"], store=store) == 0


# ---------- revise loop ----------
def _revising(store, mid="om_card"):
    it = C.register(store, name="Lamp", price=50, currency="CAD", fetch=fx_fetch)
    store.transition(it["id"], "researched", research={"suggestion": {"ok": True}})
    d = {"title": "Lamp - used", "price_cad": 40, "description_en": "A lamp.", "description_zh": "台灯。", "floor_cad": 20,
         "price_range_cad": [30, 50], "category": "Home", "condition": "Used", "pickup_en": "x", "pickup_zh": "y", "images": []}
    store.transition(it["id"], "drafted", draft=d)
    resp, _ = D.handle_action(store, {"idle": it["id"], "act": "revise"}, is_owner=True, message_id=mid)
    assert resp["toast"]["type"] == "success"
    return it["id"]


class RvFs:
    def __init__(self):
        self.sent, self.updated = [], []

    def reply_card(self, mid, card, key, in_thread=True):
        self.sent.append((mid, card))

    def update_card(self, mid, card):
        self.updated.append((mid, card))


def _rv_runner(data):
    return lambda task, **kw: AgentResult(ok=True, data=data, backend="fake")


def test_revise_price_reply_returns_to_drafted_with_new_price(store):
    # Fails if: after a price-change reply the state doesn't return to drafted / price isn't the number in the feedback / old card not marked replaced / no new card
    iid = _revising(store)
    assert store.get(iid)["draft"]["revise_card_mid"] == "om_card"
    fs = RvFs()
    ev = {"message_id": "om_r1", "root_id": "om_card", "text": "价格改成 35"}
    out = RV.handle_reply(store, ev, is_owner=True, fs=fs, runner=_rv_runner(
        {"title": "Lamp - used", "description_en": "A lamp.", "description_zh": "台灯。", "price_cad": 35}))
    row = store.get(iid)
    assert row["status"] == "drafted" and row["draft"]["price_cad"] == 35 and "已按意见改好" in out
    assert fs.updated[0][0] == "om_card" and "已被新版替换" in json.dumps(fs.updated[0][1], ensure_ascii=False)
    assert fs.sent and "action" in json.dumps(fs.sent[0][1])


def test_revise_description_reply_changes_text_and_ignores_invented_price(store):
    # Fails if: a model-invented price (not in the feedback) is adopted / description doesn't follow the feedback
    iid = _revising(store)
    out = RV.handle_reply(store, {"message_id": "om_r2", "root_id": "om_card", "text": "描述里加上带原装盒子"}, is_owner=True, fs=RvFs(),
                          runner=_rv_runner({"title": "Lamp - used", "description_en": "A lamp, comes with original box.",
                                             "description_zh": "台灯,带原装盒子。", "price_cad": 10}))
    d = store.get(iid)["draft"]
    assert "original box" in d["description_en"] and d["price_cad"] == 40 and store.get(iid)["status"] == "drafted" and out


def test_revise_not_a_reply_to_draft_is_not_misrecognized(store):
    # Fails if: other threads / non-owner / small talk without revision intent is taken as feedback
    iid = _revising(store)
    def boom(task, **kw):
        raise AssertionError("model should not be called")
    for ev, owner in (({"message_id": "m", "root_id": "om_other", "text": "价格改成 35"}, True),
                      ({"message_id": "m", "text": "今天天气怎么样"}, True),
                      ({"message_id": "m", "root_id": "om_card", "text": "价格改成 35"}, False)):
        assert RV.handle_reply(store, ev, is_owner=owner, fs=RvFs(), runner=boom) is None
    assert store.get(iid)["status"] == "revising"


def test_revise_new_topic_never_hijacked_by_unlinked_revising(store):
    # Fails if: with one revising draft and no card id, a new thread containing revision words (a calendar request) gets hijacked
    iid = _revising(store, mid="")
    def boom(task, **kw):
        raise AssertionError("model should not be called")
    ev = {"message_id": "m", "text": "Learn to Skate 课程确认了,帮我更新日历 11月 20 日"}
    assert RV.handle_reply(store, ev, is_owner=True, fs=RvFs(), runner=boom) is None
    assert store.get(iid)["status"] == "revising"


def test_revise_model_failure_or_leak_keeps_revising(store):
    # Fails if: model failure / copy leaking a phone number still gets persisted
    iid = _revising(store)
    ev = {"message_id": "m", "root_id": "om_card", "text": "改描述"}
    assert "⛔" in RV.handle_reply(store, ev, is_owner=True, fs=RvFs(), runner=lambda t, **k: AgentResult(ok=False))
    leak = {"title": "Lamp", "description_en": "Call me at 604-555-1234", "description_zh": "台灯", "price_cad": None}
    assert "⛔" in RV.handle_reply(store, ev, is_owner=True, fs=RvFs(), runner=_rv_runner(leak))
    assert store.get(iid)["status"] == "revising"


def test_refresh_market_reuses_identification_and_ignores_floor():
    # Fails if: keepalive re-research does image recognition again (wasteful, crashes without images) / passes the floor into pricing.suggest (floor inflates market price) / total search failure isn't reported
    item = {"name": "Sony headphones", "condition": "good", "orig_cad": 400, "floor_cad": 500,
            "research": {"identified": {"brand": "Sony", "model": "WH-1000XM4"}, "queries": ["sony xm4 kijiji"]}}
    seen = []
    out = R.refresh_market(item, runner=fake_runner(fail=("idle-identify",)),
                           search=lambda q: seen.append(q) or fake_search(q), fetch=fx_fetch)
    assert seen == ["sony xm4 kijiji"] and out["suggestion"]["ok"] and out["suggestion"]["list_cad"] == 120
    assert {c["url"] for c in out["comps"]} == {"https://ebay.ca/1", "https://ebay.ca/2", "https://kijiji.ca/3"} and out["at"]

    def boom(q):
        raise R.W.SearchError("down")
    with pytest.raises(R.ResearchError):
        R.refresh_market(item, runner=fake_runner(), search=boom, fetch=fx_fetch)
    with pytest.raises(R.ResearchError):
        R.refresh_market({"name": "x", "research": {}}, runner=fake_runner(), search=fake_search, fetch=fx_fetch)
    with pytest.raises(R.ResearchError):     # nothing verified: not treated as market price; caller keeps the old research
        R.refresh_market(item, runner=fake_runner(comps=[{"url": "https://made.up/x", "price": 5}]), search=fake_search,
                         fetch=fx_fetch)
