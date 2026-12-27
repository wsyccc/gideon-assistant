# -*- coding: utf-8 -*-
"""HA "Gideon models" panel: page assembly, change forwarding, HA integration permissions, install script.
The change cases run against the real model API (loopback HTTP + throwaway PG, fixtures from test_model_api); HA itself is faked."""
from __future__ import annotations

import asyncio
import http.client
import importlib.util
import json
import re
import sys
import types
from pathlib import Path

import pytest
import yaml

from gideon.agents import modelpanel
from tests import test_model_api as API_T

db, call, pushed, lists, token_file = API_T.db, API_T.call, API_T.pushed, API_T.lists, API_T.token_file
ROOT = Path(__file__).resolve().parents[1]
SVC = ROOT / "services" / "ha_model_panel"
PKG = SVC / "custom_components" / "gideon_models"
TZ = "America/Vancouver"
NOW = 1_797_924_000.0
CONF = {"api_url": "http://api.test", "api_authorization": f"Bearer {API_T.TOKEN}",
        "usage_url": "http://usage.test/status", "usage_authorization": "Bearer usage"}


def _load(name: str, path: Path, **kw):
    spec = importlib.util.spec_from_file_location(name, path, **kw)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


core = _load("_t_gm_core", PKG / "core.py")


def run(coro):
    return asyncio.run(coro)


exporter = _load("_t_gm_exporter", ROOT / "services" / "ai_usage_exporter" / "exporter.py")


def quota(rows: dict, now: float = NOW) -> dict:
    """{account id: {window: pool cell}} → the quota section the exporter gives the panel (via the real quota_view; field mismatch is red)."""
    return exporter.quota_view({"accounts": [{"account": a, "family": a.split(":")[0], "plan": None, "windows": w}
                                             for a, w in rows.items()]}, error=None, now=now)


def level(page, lid):
    return next(x for x in page["levels"] if x["id"] == lid)


def engine(row, name):
    return next(x for x in row["engines"] if x["label"] == core.ENGINE_NAMES[name])


def make_view(models=("m-a", "m-b"), **over):
    row = {"engine": "codex", "label": "Codex", "tier": "codex.default", "model": "m-a", "effort": "high",
           "choices": list(models), "overridden": False}
    view = {"live": True, "levels": [{"id": "default", "label": "日常", "editable": True, "note": "", "source": "默认",
                                      "choices": ["qwen", "codex"], "engines": [row], "features": ["feature A"]}],
            "features": [{"label": "feature A", "level": "日常", "source": "默认", "engines": [row]}],
            "catalogs": {"codex": {"fetched_at": "2026-12-22T07:00:00Z", "note": "",
                                   "models": [{"id": m, "efforts": ["low", "high", "xhigh"]} for m in models]}},
            "undo": None}
    view.update(over)
    return view


def page_of(view, seen=None, status=None, view_error="", now=NOW):
    return core.build_page(view, view_error, status, "", seen or {}, now=now, tz=TZ)


# ───────── page ─────────

def test_dropdowns_come_from_the_catalog_and_new_models_are_marked():
    # Red if: options hard-coded; a model new in the catalog is missing from the dropdown or not marked 「新」; first install marks the whole catalog new
    first = make_view()
    seen, changed = core.update_seen({}, first["catalogs"], NOW)
    assert changed and set(seen.values()) == {0}
    later = make_view(("m-a", "m-b", "m-new"))
    seen, changed = core.update_seen(seen, later["catalogs"], NOW)
    pick = engine(level(page_of(later, seen), "default"), "codex")["model"]
    assert [o["value"] for o in pick["options"]] == ["m-a", "m-b", "m-new"]
    assert [o["label"] for o in pick["options"]] == ["m-a", "m-b", "m-new · 新"]
    assert pick["action"] == {"op": "set", "data": {"name": "codex.default"}} and pick["field"] == "model"
    stale = page_of(later, seen, now=NOW + 15 * 86400)
    assert engine(level(stale, "default"), "codex")["model"]["options"][2]["label"] == "m-new"


def test_over_cap_efforts_stay_out_and_a_delisted_model_is_flagged():
    # Red if: xhigh gets into the dropdown; a delisted model in use is invisible on the panel (dropdown silently jumps to another)
    view = make_view(("m-b",))
    pick = engine(level(page_of(view), "default"), "codex")
    assert pick["model"]["value"] == "m-a" and "下架" in pick["model"]["options"][0]["label"]
    assert pick["model"]["warn"]
    ok = engine(level(page_of(make_view()), "default"), "codex")
    assert [o["value"] for o in ok["effort"]["options"]] == ["low", "high"]


@pytest.mark.parametrize("view,error", [(None, "读不到:连不上"), (make_view(live=False), "")])
def test_offline_or_stale_backend_shows_no_values_at_all(view, error):
    # Red if: backend offline / DB unreachable and cached or default values are drawn as current
    page = page_of(view, view_error=error)
    assert "读不到" in page["error"] and page["levels"] == [] and page["groups"] == []
    assert page["undo"] is None and page["refresh"] is None and "m-a" not in json.dumps(page, ensure_ascii=False)


def test_read_only_level_has_no_controls_and_shared_tiers_are_named():
    # Red if: the cloud-takeover level can be edited; two levels sharing one model set do not show they change together
    view = make_view()
    cloud = {**view["levels"][0], "id": "cloud", "label": "云端接手", "editable": False, "source": "默认"}
    view["levels"].append(cloud)
    page = page_of(view)
    row = level(page, "cloud")
    assert row["add"] == [] and row["engines"][0]["model"] is None
    assert all(o["up"] is None and o["down"] is None and o["remove"] is None for o in row["order"])
    assert engine(level(page, "default"), "codex")["shared"] == ["云端接手"]


def test_accounts_show_quota_and_enable_state():
    # Red if: a disabled account shows enabled; unreadable quota shows 0 or 100; an 「启用」 is made up when the pool gives no enabled flag
    status = {"model_accounts": {"accounts": {
        "codex:codex_b": {}, "agy:google": {},
        "claude-api:claude": {"credits": [{"credit_kind": "gift", "status": "active", "balance": 3,
                                           "currency": "USD", "expires_at": NOW + 86400}]}}},
        "quota": quota({
            "codex:codex_b": {"5h": {"used_pct": 24.0, "resets_at": NOW + 3600, "captured_at": NOW - 600},
                                 "7d": {"used_pct": None, "resets_at": NOW - 60, "captured_at": NOW - 7200}},
            "agy:google": {"7d@gemini": {"used_pct": 9.4, "resets_at": NOW + 99999, "captured_at": NOW - 5}}}),
        "pool_accounts": {"accounts": [{"family": "codex", "name": "codex_b", "enabled": False},
                                       {"family": "claude", "name": "claude", "enabled": True, "login_ok": True}]}}
    page = page_of(make_view(), status=status)
    rows = {a["id"]: a for a in page["accounts"]}
    sam = rows["codex:codex_b"]
    assert sam["state"] == "停用"
    five, week = sam["windows"]
    assert five["text"] == "已用 24%" and five["read"] == "10 分钟前读的" and five["reset"].endswith(" 重置")
    assert week["text"] == "重置后还没有新读数" and week["reset"].startswith("已于 ") and week["read"] == "2 小时前读的"
    assert rows["agy:google"]["windows"][0]["read"] == "刚刚读的"
    assert "剩" not in json.dumps([r["windows"] for r in rows.values()], ensure_ascii=False)
    assert sam["models"] == ["日常:m-a high"]
    assert rows["agy:google"]["state"] == "启停号池没给"
    assert rows["claude:claude"]["state"] == "启用"
    assert rows["claude-api:claude"]["lots"][0].startswith("送的额度剩 $3")
    assert page["accounts_error"] == ""


def test_retiring_account_without_a_readable_time_follows_usable():
    # Red if: the pool already treats it as disabled (retire scheduled, time unreadable, unusable) but the panel shows enabled
    status = {"model_accounts": {"accounts": {}}, "pool_accounts": {"accounts": [
        {"family": "claude", "name": "a", "enabled": True, "retiring": True, "usable": False},
        {"family": "claude", "name": "b", "enabled": True, "retiring": False, "usable": False}]}}
    assert [a["state"] for a in page_of(make_view(), status=status)["accounts"]] == ["停用", "启用"]


def test_effort_from_a_stale_page_is_not_applied_to_a_newer_model(db, call, pushed, lists):
    # Red if: the model was changed elsewhere and an old page's effort choice is still applied and reported ok
    assert run(core.change(CONF, real_request(call), "catalog", {}, API_T.ALEX))["ok"]
    row = engine(level(real_page(call), "default"), "claude")        # in the fixture only claude has two selectable models
    other = next(o["value"] for o in row["model"]["options"] if o["value"] != row["model"]["value"])
    assert run(core.change(CONF, real_request(call), "set", {"name": "claude.default", "model": other},
                           API_T.ALEX))["ok"]
    act = row["effort"]["action"]
    out = run(core.change(CONF, real_request(call), act["op"], {**act["data"], "effort": "low"}, API_T.ALEX))
    assert not out["ok"] and "换过" in out["message"]
    fresh = engine(level(real_page(call), "default"), "claude")["effort"]["action"]
    assert run(core.change(CONF, real_request(call), fresh["op"], {**fresh["data"], "effort": "low"},
                           API_T.ALEX))["ok"]
    assert engine(level(real_page(call), "default"), "claude")["effort"]["value"] == "low"


def test_old_exporter_or_pool_outage_is_said_out_loud():
    # Red if: unreadable enabled flag / quota leaves a silent blank
    old = page_of(make_view(), status={"model_accounts": {"accounts": {}}})["accounts_error"]
    assert "启停" in old and "额度数字" in old
    broken = {"model_accounts": {"error": "号池读不到", "accounts": {}}, "pool_accounts": {"error": "号池读不到"},
              "quota": {"error": "号池读不到", "accounts": {}}}
    assert page_of(make_view(), status=broken)["accounts_error"] == "号池读不到"


@pytest.mark.parametrize("seconds", [0, 119, 120, 3599, 3600, 172799, 172800, 900000])
def test_panel_and_exporter_tell_the_age_of_a_reading_the_same_way(seconds):
    # Red if: the panel's "read N minutes ago" buckets differ from the exporter / studio card
    assert core._age(seconds) == exporter.age_text(seconds)


def test_one_bad_number_from_the_pool_does_not_blank_the_page():
    # Red if: a non-finite percentage / out-of-range timestamp makes the whole view raise, hiding model settings too
    status = {"model_accounts": {"accounts": {"codex:codex": {
        "limits": [{"state": "rate_limited", "until": "soon"}]}}}, "pool_accounts": {"accounts": []},
        "quota": {"accounts": {"codex:codex": {"windows": [
            {"label": "5 小时", "text": None, "reset_at": float("inf"), "read_at": "x"}, None,
            {"label": "7 天", "text": "已用 10%", "reset_at": 1e20, "read_at": 10 ** 400}]}}}}
    page = page_of(make_view(), status=status)
    five, week = page["accounts"][0]["windows"]
    assert page["levels"] and five == {"label": "5 小时", "text": "", "reset": "", "read": ""}
    assert week["reset"] == "时间不明 重置" and week["read"] == ""


def test_api_balance_uses_the_pools_estimated_lots_first():
    # Red if: a balance given only in credit_lots hides the whole card; old billed figure shown although an estimate exists
    status = {"model_accounts": {"accounts": {"codex-api:k": {"credits": [
        {"credit_kind": "gift", "status": "active", "balance": 40, "currency": "USD"}]}}},
        "credit_lots": {"codex-api:k": [{"kind": "gift", "remaining": 12.5, "currency": "USD"}]},
        "pool_accounts": {"accounts": []}}
    assert page_of(make_view(), status=status)["accounts"][0]["lots"] == ["送的额度剩 $12.5"]


def test_an_integer_beyond_float_range_does_not_blank_the_page():
    # Red if: an integer beyond float range from the pool raises OverflowError for the whole page
    huge = 10 ** 400
    status = {"quota": quota({"codex:codex": {"5h": {"used_pct": huge}, "7d": {"used_pct": 10, "resets_at": huge}}}),
              "model_accounts": {"accounts": {"codex:codex": {
        "limits": [{"state": "rate_limited", "until": huge}]},
        "codex-api:k": {"credits": [{"credit_kind": "gift", "status": "active", "balance": huge}]}}},
        "pool_accounts": {"accounts": []}}
    page = page_of(make_view(), status=status)
    five, week = page["accounts"][0]["windows"]
    assert page["levels"] and five["text"] == "还没有读数" and week["text"] == "已用 10%"


def test_null_records_from_the_pool_do_not_blank_the_page():
    # Red if: one null (or wrong type) in quota / rate-limit / balance records raises for the whole page, hiding model settings too
    status = {"model_accounts": {"accounts": {
        "codex:codex": {"limits": [None, "x"], "windows": None, "credits": [None]},
        "claude:claude": None, "codex-api:k": {"credits": 7}}},
        "credit_lots": {"codex-api:k": [None]},
        "pool_accounts": {"accounts": [None, {"family": "codex", "name": "codex", "enabled": True}]}}
    page = page_of(make_view(), status=status)
    assert page["levels"] and [a["id"] for a in page["accounts"]] == ["claude:claude", "codex:codex", "codex-api:k"]
    assert page["accounts"][1]["state"] == "启用"


def test_a_temporary_default_order_cannot_be_saved_over_the_stored_one():
    # Red if: with every configured engine disabled, the page offers move up / delete on the temporary default order and one click overwrites the configured order
    view = make_view()
    view["levels"][0].update(source=modelpanel.SOURCE_IDLE)
    view["levels"][0]["engines"].append({**view["levels"][0]["engines"][0], "engine": "claude"})
    row = level(page_of(view), "default")
    assert [(o["up"], o["down"], o["remove"]) for o in row["order"]] == [(None, None, None)] * 2
    assert row["add"] == [] and row["reset_order"]["data"] == {"level": "default"}
    assert row["engines"][0]["model"]                       # the model can still be changed


# ───────── change forwarding ─────────

def requester(reply=None, raises=None):
    sent: list = []

    async def request(method, url, headers, body, timeout):
        sent.append((method, url, headers, body, timeout))
        if raises:
            raise raises
        return reply
    return request, sent


def test_user_id_is_from_ha_login_and_page_cannot_supply_it_or_extra_fields():
    # Red if: user_id / extra fields from the page are passed to the API as is (anyone could impersonate Alex)
    request, sent = requester((200, {"ok": True, "changed": True}))
    out = run(core.change(CONF, request, "set", {"name": "codex.default", "model": "m-b", "user_id": API_T.ALEX,
                                                 "extra": 1}, "someone-else"))
    assert out["ok"] and sent[0][3] == {"name": "codex.default", "model": "m-b", "user_id": "someone-else"}
    assert sent[0][1] == "http://api.test/models/set" and sent[0][4] == 90
    bad, none = requester((200, {"ok": True}))
    assert not run(core.change(CONF, bad, "../x", {}, "u"))["ok"] and none == []


@pytest.mark.parametrize("reply,raises,needle", [
    ((409, {"error": "一档不能改到空"}), None, "一档不能改到空"),
    ((403, {"error": "只认 Alex 的 HA 账号,这次没改"}), None, "只认 Alex"),
    ((401, {"error": "未授权"}), None, "钥匙不对"),
    ((502, {"error": "结果不明(提交后没读到记录)"}), None, "结果不明"),
    ((500, None), None, "结果不明"),
    (None, core.Unreachable("ConnectTimeout"), "没改"),
    (None, core.Unclear("TimeoutError"), "结果不明"),
])
def test_failures_are_explained_and_sent_only_once(reply, raises, needle):
    # Red if: the refusal reason is lost; unknown outcome reported as success or auto-resent
    request, sent = requester(reply, raises)
    out = run(core.change(CONF, request, "order", {"level": "dev", "engines": []}, "u"))
    assert out["ok"] is False and needle in out["message"] and len(sent) == 1


def test_partial_catalog_refresh_says_which_family_failed():
    # Red if: one catalog failed to refresh but 「已刷新」 is reported
    body = {"ok": True, "readback": {"claude": {"refreshed": True}, "agy": {"refreshed": False, "note": "超时"}}}
    request, _ = requester((200, body))
    out = run(core.change(CONF, request, "catalog", {}, "u"))
    assert not out["ok"] and "agy(超时)" in out["message"]


def test_one_side_down_does_not_take_the_other():
    # Red if: a dead model API also makes quota unreadable (or the reverse)
    async def request(method, url, headers, body, timeout):
        if url.startswith("http://api.test"):
            raise core.Unreachable("ConnectTimeout")
        return 200, {"model_accounts": {}}
    view, ve, status, se = run(core.load(CONF, request))
    assert view is None and "连不上" in ve and status == {"model_accounts": {}} and se == ""


def real_request(call):
    """Against the real API: call = the loopback server from test_model_api."""
    async def request(method, url, headers, body, timeout):
        code, reply, _ = call(method, url.removeprefix("http://api.test"), body, auth=headers["Authorization"])
        return code, reply
    return request


def real_page(call):
    async def request(method, url, headers, body, timeout):
        if url.startswith("http://usage.test"):
            return 200, {"model_accounts": {"accounts": {}}, "pool_accounts": {"accounts": []}}
        return await real_request(call)(method, url, headers, body, timeout)
    view, ve, status, se = run(core.load(CONF, request))
    seen, _ = core.update_seen({}, (view or {}).get("catalogs") or {}, NOW)
    return core.build_page(view, ve, status, se, seen, now=NOW, tz=TZ)


def test_controls_from_the_page_work_against_the_real_api(db, call, pushed, lists):
    # Red if: API fields change and the panel no longer matches; readback after a click is not the new value; undo button cannot revert
    assert run(core.change(CONF, real_request(call), "catalog", {}, API_T.ALEX))["ok"]
    before = real_page(call)
    default = level(before, "default")
    pick = engine(level(before, "doctor"), "claude")["model"]              # this one has two choices in the fake catalog
    other = next(o["value"] for o in pick["options"] if o["value"] != pick["value"])
    act = pick["action"]
    out = run(core.change(CONF, real_request(call), act["op"], {**act["data"], "model": other}, API_T.ALEX))
    assert out["ok"], out
    assert engine(level(real_page(call), "doctor"), "claude")["model"]["value"] == other
    down = level(real_page(call), "default")["order"][0]["down"]
    assert run(core.change(CONF, real_request(call), down["op"], down["data"], API_T.ALEX))["ok"]
    after = real_page(call)
    assert [o["engine"] for o in level(after, "default")["order"]] == down["data"]["engines"]
    assert level(after, "default")["source"] == "改过" and "顺序" in after["undo"]["text"]
    undo = after["undo"]["action"]
    assert run(core.change(CONF, real_request(call), undo["op"], undo["data"], API_T.ALEX))["ok"]
    assert level(real_page(call), "default")["order"][0]["engine"] == default["order"][0]["engine"]


def test_order_click_from_a_stale_page_does_not_overwrite_a_newer_order(db, call, pushed, lists):
    # Red if: clicking move down on an old tab overwrites an order just changed elsewhere / adds back a removed engine
    old = level(real_page(call), "default")["order"]
    remove, down = old[-1]["remove"], old[0]["down"]
    assert run(core.change(CONF, real_request(call), remove["op"], remove["data"], API_T.ALEX))["ok"]
    out = run(core.change(CONF, real_request(call), down["op"], down["data"], API_T.ALEX))
    assert not out["ok"] and "别处改过" in out["message"]
    assert [o["engine"] for o in level(real_page(call), "default")["order"]] == remove["data"]["engines"]


def test_someone_else_is_refused_by_the_real_api_and_nothing_changes(db, call, pushed, lists):
    # Red if: a HA user other than Alex can change it
    before = real_page(call)
    down = level(before, "default")["order"][0]["down"]
    out = run(core.change(CONF, real_request(call), down["op"], down["data"], API_T.SAM))
    assert not out["ok"] and "Alex" in out["message"]
    assert level(real_page(call), "default")["order"][0]["engine"] == level(before, "default")["order"][0]["engine"]


# ───────── HA integration (HA faked) ─────────

@pytest.fixture
def ha(monkeypatch):
    seen: dict = {"commands": [], "panels": [], "static": []}

    def mod(name, **attrs):
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, m)
        return m

    def require_admin(fn):
        fn.admin_only = True
        return fn

    async def register_panel(hass, **kw):
        seen["panels"].append(kw)

    class Store:
        def __init__(self, *a):
            self.data = None

        async def async_load(self):
            return self.data

        async def async_save(self, data):
            self.data = data

    ws = types.SimpleNamespace(require_admin=require_admin, websocket_command=lambda schema: lambda fn: fn,
                               async_response=lambda fn: fn,
                               async_register_command=lambda hass, fn: seen["commands"].append(fn))
    mod("voluptuous", Schema=lambda *a, **k: None, Required=lambda k: k, ALLOW_EXTRA=1)
    mod("aiohttp", ClientTimeout=lambda **k: None, ClientConnectorError=OSError, ConnectionTimeoutError=TimeoutError,
        ClientError=Exception)
    mod("homeassistant")
    mod("homeassistant.components", panel_custom=types.SimpleNamespace(async_register_panel=register_panel),
        websocket_api=ws)
    mod("homeassistant.components.http", StaticPathConfig=lambda *a: a)
    mod("homeassistant.helpers", config_validation=types.SimpleNamespace(string=str))
    mod("homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda hass: None)
    mod("homeassistant.helpers.storage", Store=Store)
    for name in ("_t_gm", "_t_gm.core"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    seen["module"] = _load("_t_gm", PKG / "__init__.py", submodule_search_locations=[str(PKG)])
    yield seen
    for name in ("_t_gm", "_t_gm.core"):
        sys.modules.pop(name, None)


def test_panel_and_both_commands_are_admin_only_and_use_the_login_user(ha, monkeypatch):
    # Red if: panel / commands open to ordinary HA users; the change's user_id is not taken from the logged-in connection
    mod = ha["module"]

    async def static(paths):
        ha["static"] += paths
    hass = types.SimpleNamespace(data={}, http=types.SimpleNamespace(async_register_static_paths=static),
                                 config=types.SimpleNamespace(time_zone=TZ))
    assert run(mod.async_setup(hass, {"gideon_models": CONF}))
    assert len(ha["commands"]) == 2 and all(getattr(f, "admin_only", False) for f in ha["commands"])
    assert ha["panels"][0]["require_admin"] is True and ha["static"][0][1].endswith("panel.js")
    got: list = []

    async def change(conf, request, op, data, user_id):
        got.append((op, data, user_id))
        return {"ok": True, "message": "已改"}
    monkeypatch.setattr(mod.core, "change", change)
    monkeypatch.setattr(mod, "_requester", lambda hass: None)
    connection = types.SimpleNamespace(user=types.SimpleNamespace(id="login-user"),
                                       send_result=lambda i, r: got.append((i, r)))
    run(mod.ws_change(hass, connection, {"id": 7, "op": "undo", "data": {"id": 1, "user_id": "forged"}}))
    assert got[0][2] == "login-user" and got[1] == (7, {"ok": True, "message": "已改"})


def test_two_tabs_clicking_at_once_do_not_overwrite_each_other(ha, monkeypatch):
    # Red if: two pages click at once, both pass the current-value check before the other writes, and the later overwrites the earlier
    mod = ha["module"]
    state = make_view()
    state["levels"][0]["engines"].append({**state["levels"][0]["engines"][0], "engine": "claude"})
    posts: list = []
    results: list = []

    async def request(method, url, headers, body, timeout):
        await asyncio.sleep(0)                              # let the other request in
        if method == "GET":
            return 200, json.loads(json.dumps(state))
        posts.append(body["engines"])
        await asyncio.sleep(0)
        by = {e["engine"]: e for e in state["levels"][0]["engines"]}
        state["levels"][0]["engines"] = [by[n] for n in body["engines"]]
        return 200, {"ok": True, "changed": True}

    async def static(paths):
        pass
    hass = types.SimpleNamespace(data={}, http=types.SimpleNamespace(async_register_static_paths=static),
                                 config=types.SimpleNamespace(time_zone=TZ))
    monkeypatch.setattr(mod, "_requester", lambda hass: request)
    connection = types.SimpleNamespace(user=types.SimpleNamespace(id="u"),
                                       send_result=lambda i, r: results.append(r))
    base = ["codex", "claude"]

    async def both():
        await mod.async_setup(hass, {"gideon_models": CONF})
        await asyncio.gather(*(mod.ws_change(hass, connection, {
            "id": i, "op": "order", "data": {"level": "default", "engines": new, "base": base}})
            for i, new in enumerate((["claude", "codex"], ["codex"]))))
    run(both())
    assert posts == [["claude", "codex"]]
    assert sorted(r["ok"] for r in results) == [False, True]


def test_without_config_nothing_is_registered(ha):
    # Red if: panel mounted without a key / startup errors stall HA
    assert run(ha["module"].async_setup(types.SimpleNamespace(data={}), {}))
    assert ha["commands"] == [] and ha["panels"] == []


def test_frontend_and_logic_hardcode_no_model_names():
    # Red if: someone writes model names into the panel (a new model would need HA code changes)
    for f in ("panel.js", "core.py", "__init__.py"):
        text = (PKG / f).read_text(encoding="utf-8")
        assert not re.search(r"\b(gpt-\d|claude-(sonnet|opus|haiku|fable)|gemini-\d|gemini-helium)", text), f


# ───────── install script ─────────

@pytest.fixture
def installer(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services" / "ai_usage_exporter"))
    return _load("_t_gm_install", SVC / "install.py")


def test_install_backs_up_patches_once_and_reads_back(installer, tmp_path):
    # Red if: reinstall writes the config section twice; config changed without a backup
    (tmp_path / "custom_components").mkdir()
    (tmp_path / "configuration.yaml").write_text("homeassistant:\n", encoding="utf-8")
    first = installer.install_files(tmp_path, SVC)
    assert first["verified"] and first["config_changed"]
    assert (Path(first["backup"]) / "configuration.yaml").read_text() == "homeassistant:\n"
    assert (tmp_path / "custom_components" / "gideon_models" / "panel.js").exists()
    installer.time.strftime, real = (lambda fmt: "20990101_000000"), installer.time.strftime
    try:
        second = installer.install_files(tmp_path, SVC)
    finally:
        installer.time.strftime = real
    assert second["verified"] and not second["config_changed"]
    assert (tmp_path / "configuration.yaml").read_text().count("\ngideon_models:") == 1
    assert (Path(second["backup"]) / "gideon_models" / "core.py").exists()


def test_half_copied_stage_changes_nothing(installer, tmp_path):
    # Red if: installs despite an incomplete stage, deleting the live manifest / code and reporting success
    stage, config = tmp_path / "stage", tmp_path / "config"
    (stage / "custom_components" / "gideon_models").mkdir(parents=True)
    (stage / "custom_components" / "gideon_models" / "panel.js").write_text("x")
    live = config / "custom_components" / "gideon_models"
    live.mkdir(parents=True)
    (live / "manifest.json").write_text("{}")
    with pytest.raises(ValueError):
        installer.install_files(config, stage)
    assert [p.name for p in live.iterdir()] == ["manifest.json"]


def test_reinstall_within_the_same_second_keeps_both_backups(installer, tmp_path, monkeypatch):
    # Red if: reinstall / retry within the same second fails on a backup dir name clash
    monkeypatch.setattr(installer.time, "strftime", lambda fmt: "20990101_000000")
    (tmp_path / "configuration.yaml").write_text("homeassistant:\n", encoding="utf-8")
    runs = [installer.install_files(tmp_path, SVC) for _ in range(3)]
    assert all(r["verified"] for r in runs) and len({r["backup"] for r in runs}) == 3
    assert (Path(runs[2]["backup"]) / "gideon_models" / "core.py").exists()


def test_install_never_writes_through_a_planted_link(installer, tmp_path, monkeypatch):
    # Red if: temp file names are guessable and someone plants a symlink first, so root overwrites its target
    victim = tmp_path / "victim"
    victim.write_text("keep", encoding="utf-8")
    target = tmp_path / "custom_components" / "gideon_models"
    target.mkdir(parents=True)
    (tmp_path / "configuration.yaml").write_text("homeassistant:\n", encoding="utf-8")
    real = Path.unlink

    def plant_again(path, *a, **k):                         # a symlink is put back right after the old leftover is removed
        real(path, *a, **k)
        if path.name.endswith(".new"):
            path.symlink_to(victim)
    monkeypatch.setattr(Path, "unlink", plant_again)
    for name in installer.REQUIRED:
        (target / f"{name}.new").symlink_to(victim)
    out = installer.install_files(tmp_path, SVC)
    assert out["verified"] and victim.read_text(encoding="utf-8") == "keep"
    assert not any(p.is_symlink() for p in target.iterdir() if p.name in installer.REQUIRED)


@pytest.mark.parametrize("old", [
    'gideon_models_authorization: >-\n  Bearer old\n', 'gideon_models_authorization: |-\n\n  Bearer old\n',
    'gideon_models_authorization: "Bearer\n  old"\n', 'gideon_models_authorization: "Bearer old"\n'])
def test_rotating_a_multiline_secret_leaves_valid_yaml(installer, tmp_path, old):
    # Red if: an old multi-line key has only its first line replaced, leaving indented old values → secrets.yaml unparsable yet success reported
    path = tmp_path / "secrets.yaml"
    path.write_text('first: "1"\n' + old + '\n# other\nother: "x"\n', encoding="utf-8")
    out = installer.install_secret(API_T.TOKEN, tmp_path)
    assert out["verified"]
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
        "first": "1", "gideon_models_authorization": f"Bearer {API_T.TOKEN}", "other": "x"}
    assert not installer.install_secret(API_T.TOKEN, tmp_path)["secret_changed"]


@pytest.mark.parametrize("linked", ["custom_components", "custom_components/gideon_models"])
def test_install_refuses_to_follow_a_linked_directory(installer, tmp_path, linked):
    # Red if: component dir / a parent is a symlink and root overwrites the target dir, deleting other files in it
    config, outside = tmp_path / "config", tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep", encoding="utf-8")
    (config / linked).parent.mkdir(parents=True)
    (config / linked).symlink_to(outside, target_is_directory=True)
    (config / "configuration.yaml").write_text("homeassistant:\n", encoding="utf-8")
    with pytest.raises(ValueError):
        installer.install_files(config, SVC)
    assert [p.name for p in outside.iterdir()] == ["precious.txt"]
    assert (config / "configuration.yaml").read_text(encoding="utf-8") == "homeassistant:\n"


def test_patches_stay_inside_a_document_with_an_end_marker(installer, tmp_path):
    # Red if: keys appended after `...` → HA cannot parse, readback still reports success
    (tmp_path / "configuration.yaml").write_text("homeassistant:\n...\n", encoding="utf-8")
    (tmp_path / "secrets.yaml").write_text('other: "x"\n... # end\n', encoding="utf-8")
    assert installer.install_files(tmp_path, SVC)["verified"]
    assert installer.install_secret(API_T.TOKEN, tmp_path)["verified"]
    doc = yaml.compose((tmp_path / "configuration.yaml").read_text(encoding="utf-8"))   # two documents would raise
    assert [k.value for k, _ in doc.value] == ["homeassistant", "gideon_models"]
    assert yaml.safe_load((tmp_path / "secrets.yaml").read_text(encoding="utf-8"))[
        "gideon_models_authorization"] == f"Bearer {API_T.TOKEN}"


def test_an_install_that_cannot_write_leaves_the_old_version_whole(installer, tmp_path, monkeypatch):
    # Red if: disk fills mid-write and the live copy becomes a mix of old and new
    (tmp_path / "configuration.yaml").write_text("homeassistant:\n", encoding="utf-8")
    live = tmp_path / "custom_components" / "gideon_models"
    live.mkdir(parents=True)
    for name in installer.REQUIRED:
        (live / name).write_text("old", encoding="utf-8")
    real, calls = Path.read_bytes, []

    def full_disk(path):
        if path.parent == PKG:
            calls.append(path.name)
            if len(calls) == 3:
                raise OSError("No space left on device")
        return real(path)
    monkeypatch.setattr(Path, "read_bytes", full_disk)
    with pytest.raises(OSError):
        installer.install_files(tmp_path, SVC)
    assert {p.name: p.read_text(encoding="utf-8") for p in live.iterdir()} == {n: "old" for n in installer.REQUIRED}


def test_secret_is_written_from_stdin_without_echo(installer, tmp_path):
    # Red if: the key was not read yet an empty value is written to secrets.yaml; the response leaks the key
    (tmp_path / "secrets.yaml").write_text('other: "x"\n', encoding="utf-8")
    with pytest.raises(ValueError):
        installer.install_secret("", tmp_path)
    out = installer.install_secret(API_T.TOKEN + "\n", tmp_path)
    assert out["verified"] and out["secret_changed"] and API_T.TOKEN not in json.dumps(out)
    text = (tmp_path / "secrets.yaml").read_text()
    assert f'gideon_models_authorization: "Bearer {API_T.TOKEN}"' in text and 'other: "x"' in text
