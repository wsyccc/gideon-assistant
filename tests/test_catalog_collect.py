# -*- coding: utf-8 -*-
"""Catalog collectors: pure logic, every external dependency (HTTP / ctx.run / files) is faked.
⛔ No real network / machines — real defaults are wired only at `bin/gideon-dev catalog refresh`, not tested here.
Catalog row text asserted below is Chinese by design (it is the search corpus for Chinese questions).
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon import config as C
from gideon.core.executor import BeforeEffectError
from gideon.dev import catalog_collect as CC

HA_MANIFEST = {
    "integration": {
        # Shape of the real HA integrations.json: the "tesla" brand bundle has no iot_class/categories; the
        # configurable units are the sub domains under "integrations". Without expanding this nesting,
        # ha:tesla_fleet would be missing and searching 「特斯拉」 (Tesla) would only find the empty brand wrapper.
        "tesla": {"name": "Tesla", "integrations": {
            "tesla_fleet": {"name": "Tesla Fleet", "integration_type": "hub", "config_flow": True,
                             "iot_class": "cloud_polling", "categories": ["vehicles_transport.cars_evs"]},
            "powerwall": {"name": "Tesla Powerwall", "integration_type": "device", "config_flow": True,
                          "iot_class": "local_polling", "categories": ["energy.solar_batteries"]},
        }},
        "teslemetry": {"name": "Teslemetry", "integration_type": "hub", "config_flow": True,
                       "iot_class": "cloud_polling", "categories": ["vehicles_transport.cars_evs"]},
        "hue": {"name": "Philips Hue", "integration_type": "hub", "config_flow": True,
                "iot_class": "local_push", "categories": ["lighting"]},
        "yaml_only": {"name": "Old YAML Thing", "integration_type": "hub", "config_flow": False,
                      "iot_class": "local_polling", "categories": []},
        "3_day_blinds": {"name": "3 Day Blinds", "integration_type": "virtual", "supported_by": "motion_blinds"},
    },
    "helper": {},
}


def _fetch(pages: dict):
    def fetch(url: str) -> bytes:
        if url not in pages:
            raise OSError(f"no fixture for {url}")
        return json.dumps(pages[url]).encode()
    return fetch


# ---------------- gideon-ha ----------------

def test_collect_ha_marks_configured_from_real_config_entries():
    fetch = _fetch({CC.HA_INTEGRATIONS_URL: HA_MANIFEST})
    items = CC.collect_ha(fetch=fetch, configured={"hue"}, include_hacs=False)
    by_id = {i.id: i for i in items}
    assert by_id["ha:hue"].status == "configured"
    assert by_id["ha:tesla_fleet"].status == "available"


def test_collect_ha_dedupes_sub_domain_shared_by_two_brand_bundles():
    # Fails if: a sub domain referenced by two brand bundles (real example "nexia" under "american_standard"
    # and "trane") is expanded twice and the insert hits a duplicate primary key.
    manifest = {"integration": {
        "american_standard": {"name": "American Standard", "integrations": {
            "nexia": {"name": "Nexia/American Standard/Trane", "integration_type": "hub",
                      "iot_class": "cloud_polling", "categories": ["climate.thermostats_heating"]}}},
        "trane": {"name": "Trane", "integrations": {
            "nexia": {"name": "Nexia/American Standard/Trane", "integration_type": "hub",
                      "iot_class": "cloud_polling", "categories": ["climate.thermostats_heating"]}}},
    }}
    items = CC.collect_ha(fetch=_fetch({CC.HA_INTEGRATIONS_URL: manifest}), include_hacs=False, registry=_reg([]))
    assert [i.id for i in items] == ["ha:nexia"]          # one row, not two


def test_collect_ha_expands_brand_bundle_integrations_and_drops_the_wrapper():
    # Fails if: the "tesla" bundle itself becomes a row and tesla_fleet/powerwall are not expanded into their
    # own rows (see the HA_MANIFEST comment above).
    fetch = _fetch({CC.HA_INTEGRATIONS_URL: HA_MANIFEST})
    items = {i.id: i for i in CC.collect_ha(fetch=fetch, configured={"powerwall"}, include_hacs=False)}
    assert "ha:tesla" not in items
    assert items["ha:tesla_fleet"].item == "Tesla Fleet" and items["ha:tesla_fleet"].status == "available"
    assert items["ha:powerwall"].item == "Tesla Powerwall" and items["ha:powerwall"].status == "configured"


def test_collect_ha_skips_virtual_integration_type():
    fetch = _fetch({CC.HA_INTEGRATIONS_URL: HA_MANIFEST})
    items = CC.collect_ha(fetch=fetch, include_hacs=False)
    assert "ha:3_day_blinds" not in {i.id for i in items}


def test_collect_ha_summary_and_requires_reflect_category_and_iot_class():
    fetch = _fetch({CC.HA_INTEGRATIONS_URL: HA_MANIFEST})
    items = {i.id: i for i in CC.collect_ha(fetch=fetch, include_hacs=False)}
    tesla = items["ha:tesla_fleet"]
    assert "车辆" in tesla.summary and "云端轮询" in tesla.summary
    assert "OAuth" in tesla.requires or "账号" in tesla.requires
    assert "YAML" in items["ha:yaml_only"].requires


def test_collect_ha_includes_hacs_when_fetchable():
    pages = {CC.HA_INTEGRATIONS_URL: HA_MANIFEST,
             CC.HACS_LIST_URL.format(kind="integration"): ["custom-components/tesla_custom"],
             CC.HACS_LIST_URL.format(kind="appdaemon"): [], CC.HACS_LIST_URL.format(kind="netdaemon"): []}
    items = CC.collect_ha(fetch=_fetch(pages), include_hacs=True)
    hacs = [i for i in items if i.category.startswith("hacs.")]
    assert len(hacs) == 1 and "tesla_custom" in hacs[0].item
    assert hacs[0].status == "available"


def test_collect_ha_hacs_fetch_failure_raises_instead_of_silently_dropping_data():
    # Fails if: an unfetchable HACS kind (rate limit / network blip) is silently skipped and `refresh()`
    # overwrites the ha: prefix with a partial list, deleting thousands of HACS rows while reporting success.
    with pytest.raises(OSError):
        CC.collect_ha(fetch=_fetch({CC.HA_INTEGRATIONS_URL: HA_MANIFEST}), include_hacs=True)


# ---------------- gideon-nas ----------------

SYNOPKG_OUTPUT = (
    "FileStation-1.4.3-1610: File Station description\n"
    "Node.js_v20-20.20.2-1018: Node runtime\n"
    "SupportService-2.0.5-21076: \n"
    "SynoOnlinePack_v2-99991071\n"          # no version-build pair and no colon: parse must not crash
)


def test_parse_synopkg_list_handles_dotted_names_and_missing_fields():
    rows = {n: (v, d) for n, v, d in CC._parse_synopkg_list(SYNOPKG_OUTPUT)}
    assert rows["FileStation"] == ("1.4.3", "File Station description")
    assert rows["Node.js_v20"] == ("20.20.2", "Node runtime")
    assert rows["SupportService"] == ("2.0.5", "")
    assert "SynoOnlinePack_v2" in rows        # no version match must not drop the row


def test_collect_nas_installed_is_configured_and_extra_table_dedupes():
    items = {i.id: i for i in CC.collect_nas("ActiveBackup-1.0.0-1: installed backup package\n", registry=_reg([]))}
    assert items["nas:ActiveBackup"].status == "configured"
    assert items["nas:ActiveBackup"].summary == "installed backup package"
    assert "nas:VirtualizationStation" in items          # static-table rows for uninstalled packages remain
    assert items["nas:VirtualizationStation"].status == "available"


def test_collect_nas_empty_installed_still_has_static_table():
    items = CC.collect_nas("", registry=_reg([]))
    assert all(i.status == "available" for i in items)
    assert len(items) == len(CC.NAS_AVAILABLE_EXTRA)


def test_collect_nas_includes_gideon_capability_items():
    # Fails if: gideon-nas capabilities already enabled in Gideon (e.g. nas.health) are missing from the catalog
    cap = C.Capability(id="nas.health", expert="gideon-nas", title="NAS health", kind="read", status="enabled")
    items = {i.id: i for i in CC.collect_nas("", registry=_reg([cap]))}
    assert items["nas:cap_nas.health"].status == "enabled"


# ---------------- gideon-calendar ----------------

def _reg(caps):
    return C.Registry(experts=(), capabilities=tuple(caps), machines=(), actors=())


def test_collect_calendar_maps_capability_status_and_adds_static_items():
    caps = [C.Capability(id="calendar.events", expert="gideon-calendar", title="Calendar read", kind="read",
                          status="enabled"),
            C.Capability(id="calendar.update_series", expert="gideon-calendar", title="Edit series", kind="write",
                         status="disabled"),
            C.Capability(id="ha.entity_state", expert="gideon-ha", title="Other expert", kind="read", status="enabled")]
    items = {i.id: i for i in CC.collect_calendar(registry=_reg(caps))}
    assert items["calendar:cap_calendar.events"].status == "enabled"
    assert items["calendar:cap_calendar.update_series"].status == "available"
    assert items["calendar:cap_calendar.update_series"].requires == "已实现,等实机验收"
    assert "calendar:cap_ha.entity_state" not in items        # other experts' capabilities are not mixed in
    assert items["calendar:find_my_sharing"].status == "unsupported"


# ---------------- gideon-android ----------------

def test_collect_android_reads_app_json_and_cross_references_installed(tmp_path):
    apps_dir = tmp_path / "apps"
    apps_dir.mkdir()
    (apps_dir / "wukong.json").write_text(json.dumps({"package": "com.wukongacademy.studentportal"}))
    (apps_dir / "wandou.json").write_text(json.dumps({"package": "cn.vipthink.wonderparent.pro"}))
    (apps_dir / "_wechat.json").write_text(json.dumps({"package": "com.tencent.mm"}))   # leading underscore: skipped
    items = {i.id: i for i in CC.collect_android(registry=_reg([]), apps_dir=apps_dir,
                                                  installed_packages={"com.wukongacademy.studentportal"})}
    assert items["android:app_wukong"].status == "configured" and items["android:app_wukong"].item == "悟空学院(打卡)"
    assert items["android:app_wandou"].status == "available"
    assert "android:app__wechat" not in items


def test_collect_android_missing_apps_dir_still_returns_static_items(tmp_path):
    items = CC.collect_android(registry=_reg([]), apps_dir=tmp_path / "nope")
    assert items and all(i.category == "adb_surface" for i in items)


# ---------------- gideon-ubuntu ----------------

def test_collect_ubuntu_running_is_configured_and_extra_table_dedupes():
    containers = [{"name": "nginx_proxy", "state": "running", "image": "nginx:latest"},
                  {"name": "gitea", "state": "running", "image": "gitea/gitea"}]
    items = {i.id: i for i in CC.collect_ubuntu(containers)}
    assert items["ubuntu:nginx_proxy"].status == "configured"
    assert items["ubuntu:gitea"].status == "configured"         # actually running, not the static "not installed" row
    assert items["ubuntu:portainer"].status == "available"      # static rows not running remain


def test_collect_ubuntu_exited_container_is_available_not_configured():
    items = {i.id: i for i in CC.collect_ubuntu([{"name": "old", "state": "exited", "image": "x"}])}
    assert items["ubuntu:old"].status == "available"


def test_collect_ubuntu_includes_gideon_capability_items():
    cap = C.Capability(id="ubuntu.containers", expert="gideon-ubuntu", title="Container status", kind="read",
                        status="enabled")
    items = {i.id: i for i in CC.collect_ubuntu([], registry=_reg([cap]))}
    assert items["ubuntu:cap_ubuntu.containers"].status == "enabled"


# ---------------- gideon-hosts ----------------

def test_collect_hosts_reads_fleet_snapshot_and_skips_unprobed(tmp_path):
    snap = tmp_path / "fleet.json"
    snap.write_text(json.dumps({"machines": {
        "server": {"capabilities": {"adb": False, "claude": True, "python": "3.12"}, "last_probe_ok": True},
        "mac": {"capabilities": None, "last_probe_ok": None},
    }}))
    items = {i.id: i for i in CC.collect_hosts(snap, registry=_reg([]))}
    assert items["hosts:server:claude"].status == "configured"
    assert items["hosts:server:adb"].status == "available"
    assert not any(k.startswith("hosts:mac:") for k in items)          # never probed: ⛔ not "unsupported"
    assert not any(k.startswith("hosts:server:python") for k in items)  # text fields are not boolean capabilities


def test_collect_hosts_missing_snapshot_still_has_capability_items(tmp_path):
    # Fails if: a missing snapshot returns [] and gideon-hosts capabilities already enabled
    # (hosts.reachability…) disappear from the catalog
    cap = C.Capability(id="hosts.reachability", expert="gideon-hosts", title="Host reachability", kind="read",
                        status="enabled")
    items = CC.collect_hosts(tmp_path / "nope.json", registry=_reg([cap]))
    assert [i.id for i in items] == ["hosts:cap_hosts.reachability"]
    assert items[0].status == "enabled"


# ---------------- gideon-muse ----------------

def test_collect_muse_three_states(tmp_path):
    # Fails if: connector tools are not read from mcp_gateway.toml (a hand copy drifts) / the unsupported side is lost
    gw = tmp_path / "gw.toml"
    gw.write_text('[profile.muse]\ntools = ["check_floor", "ask_owner"]\n[profile.grok]\ntools = ["curtain"]\n')
    cap = C.Capability(id="muse.chat", expert="gideon-muse", title="Talk to Muse", kind="write", status="enabled")
    items = {i.id: i for i in CC.collect_muse(registry=_reg([cap]), gateway_toml=gw)}
    assert items["muse:cap_muse.chat"].status == "enabled"
    assert items["muse:connector_check_floor"].status == "configured" and "muse:connector_curtain" not in items
    assert items["muse:marketplace_post"].status == "available"
    assert items["muse:official_api"].status == "unsupported"


def test_refresh_muse_dispatches_to_its_collector(monkeypatch):
    # Fails if: gideon-muse is in PREFIX without a refresh() branch → falls into the catch-all else as host capabilities
    monkeypatch.setattr(CC, "collect_muse", lambda **kw: [])
    db = _FakeDb()
    assert CC.refresh("gideon-muse", db) == 0
    assert [c[0] for c in db.calls] == ["muse:"]


# ---------------- gideon-deals ----------------

def test_collect_deals_three_states(tmp_path):
    # Fails if: sources are not read from deals.toml / disabled sources count as configured / services not selected by owner / unsupported side lost
    dt = tmp_path / "deals.toml"
    dt.write_text('[[source]]\nid = "on"\ntitle = "Forum"\nurl = "https://x/f"\n'
                  '[[source]]\nid = "off"\nurl = "https://x/g"\nenabled = false\n', encoding="utf-8")
    svc = SimpleNamespace(id="deals-watch", owner="gideon-deals", title="Deals watch", host="server", kind="cron",
                          schedule="7,37 * * * *")
    other = SimpleNamespace(id="x", owner="gideon-ubuntu", title="x", host="server", kind="cron", schedule="")
    items = {i.id: i for i in CC.collect_deals(registry=_reg([]), services=[svc, other], deals_toml=dt)}
    assert items["deals:svc_deals-watch"].status == "enabled" and "deals:svc_x" not in items
    assert items["deals:src_on"].status == "configured" and "deals:src_off" not in items
    assert items["deals:hotmail"].status == "available"
    assert items["deals:wechat_protocol"].status == "unsupported"


def test_refresh_deals_dispatches_to_its_collector(monkeypatch):
    # Fails if: gideon-deals is in PREFIX without a refresh() branch → falls into the catch-all else as host capabilities
    monkeypatch.setattr(CC, "collect_deals", lambda **kw: [])
    db = _FakeDb()
    assert CC.refresh("gideon-deals", db) == 0
    assert [c[0] for c in db.calls] == ["deals:"]


# ---------------- refresh() dispatch ----------------

class _FakeDb:
    def __init__(self):
        self.calls = []

    def replace(self, prefix, items):
        self.calls.append((prefix, items))
        return len(items)


def test_refresh_unknown_expert_raises():
    with pytest.raises(ValueError, match="no collector for expert"):
        CC.refresh("gideon-nope", _FakeDb())


def test_refresh_android_adb_unreachable_fails_loud_and_does_not_write(monkeypatch):
    # Fails if: without Wi-Fi ADB the refresh silently degrades to "everything available" and overwrites the
    # last verified configured state (worse than failing outright)
    from gideon.connectors import android as AND

    def boom(ctx, **kw):
        raise BeforeEffectError("adb devices: no phone connected in device state")

    monkeypatch.setattr(AND, "adb_packages", boom)
    db = _FakeDb()
    with pytest.raises(BeforeEffectError):
        CC.refresh("gideon-android", db, ctx=object())
    assert db.calls == []          # nothing written: the DB keeps the last verified data


def test_refresh_hosts_and_calendar_do_not_need_ctx(monkeypatch, tmp_path):
    # hosts/calendar collectors touch no network/ssh, so refresh must not require ctx
    monkeypatch.setattr(CC, "collect_hosts", lambda: [])
    monkeypatch.setattr(CC, "collect_calendar", lambda **kw: [])
    db = _FakeDb()
    assert CC.refresh("gideon-hosts", db) == 0
    assert CC.refresh("gideon-calendar", db) == 0
    assert [c[0] for c in db.calls] == ["hosts:", "calendar:"]


# ---------------- expert coverage snapshot / coverage_problems ----------------

def _specialist_reg(ids: list[str]) -> C.Registry:
    experts = tuple(C.Expert(id=i, title="t", mode="specialist", summary="s") for i in ids)
    return C.Registry(experts=experts, capabilities=(), machines=(), actors=())


def test_load_coverage_snapshot_missing_file_returns_empty_dict(tmp_path):
    assert CC.load_coverage_snapshot(tmp_path) == {}


def test_load_coverage_snapshot_malformed_json_returns_empty_dict(tmp_path):
    CC.coverage_snapshot_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    CC.coverage_snapshot_path(tmp_path).write_text("not json{", encoding="utf-8")
    assert CC.load_coverage_snapshot(tmp_path) == {}


class _FakeCoverageDb:
    def __init__(self, counts: dict[str, int], checked: dict[str, str]):
        self.counts, self.checked = counts, checked

    def count(self, prefix):
        return self.counts.get(prefix, 0)

    def last_checked(self, prefix):
        return self.checked.get(prefix)


def test_save_coverage_snapshot_writes_counts_and_checked_at(tmp_path):
    db = _FakeCoverageDb({"muse:": 12}, {"muse:": "2026-10-19 07:06:13.38762-07"})
    data = CC.save_coverage_snapshot(tmp_path, db)
    assert data["gideon-muse"] == {"prefix": "muse:", "count": 12, "checked_at": "2026-10-19 07:06:13.38762-07"}
    assert CC.load_coverage_snapshot(tmp_path) == data


def test_coverage_problems_flags_missing_collector():
    reg = _specialist_reg(["gideon-ha", "gideon-made-up"])      # a new expert not registered in PREFIX
    problems = CC.coverage_problems(Path("/nonexistent-root-xyz"), reg=reg)
    assert any("gideon-made-up" in p and "no capability collector registered" in p for p in problems)


def test_coverage_problems_flags_empty_snapshot_entry(tmp_path):
    CC.save_coverage_snapshot(tmp_path, _FakeCoverageDb({}, {}))   # every expert has 0 rows
    reg = _specialist_reg(["gideon-ha"])
    problems = CC.coverage_problems(tmp_path, reg=reg)
    assert any("gideon-ha" in p and "no rows" in p for p in problems)


def test_coverage_problems_flags_stale_checked_at(tmp_path):
    from datetime import datetime, timezone
    CC.save_coverage_snapshot(tmp_path, _FakeCoverageDb({"ha:": 5}, {"ha:": "2026-01-01 00:00:00+00"}))
    reg = _specialist_reg(["gideon-ha"])
    problems = CC.coverage_problems(tmp_path, reg=reg, now=datetime(2026, 10, 19, tzinfo=timezone.utc))
    assert any("gideon-ha" in p and "older than" in p and "days" in p for p in problems)


def test_coverage_problems_clean_when_fresh_and_present(tmp_path):
    from datetime import datetime, timezone
    CC.save_coverage_snapshot(tmp_path, _FakeCoverageDb({"ha:": 5}, {"ha:": "2026-10-18 00:00:00+00"}))
    reg = _specialist_reg(["gideon-ha"])
    problems = CC.coverage_problems(tmp_path, reg=reg, now=datetime(2026, 10, 19, tzinfo=timezone.utc))
    assert problems == []


def test_coverage_problems_ignores_non_specialist_experts(tmp_path):
    # gideon / gideon-dev are outside this gate (same scope as the size gate); no collector is fine
    experts = (C.Expert(id="gideon-dev", title="t", mode="development", summary="s"),
               C.Expert(id="gideon", title="t", mode="daily", summary="s"))
    reg = C.Registry(experts=experts, capabilities=(), machines=(), actors=())
    assert CC.coverage_problems(tmp_path, reg=reg) == []


def test_subdomain_sentence_routes_to_ubuntu_and_hits_howto_card():
    # "create a subdomain for xxx" (Chinese input) → top candidate gideon-ubuntu, and recall hits the
    # domains-and-subdomain-howto card. Fails if: UBUNTU_NPM_ANCHOR is removed from collect_ubuntu.
    from gideon.dev import knowledge as K
    from gideon.gateway import say as SAY
    rows = []
    for i in CC.collect_ubuntu([]):
        d = dict(i.__dict__)
        rows.append({**d, "search_text": f"{d['item']} {d['summary']}"})

    class Db:
        def search(self, terms, *, limit=60, per_expert=None):
            return [r for r in rows if any(t in r["search_text"] for t, _ in terms)]
    cands = SAY.candidate_experts(Db(), "给 blog 建个子域名")
    assert cands and cands[0][0] == "gideon-ubuntu"
    if not (Path(__file__).resolve().parents[1] / "knowledge").is_dir():
        return                                       # this repository ships without knowledge cards (README)
    top = K.recall("给 blog 建个子域名", expert="gideon-ubuntu", top=1)
    assert top and top[0][1].slug == "domains-and-subdomain-howto"


def test_experts_toml_ubuntu_owns_subdomain():
    from gideon import config as CF
    e = CF.registry().expert("gideon-ubuntu")
    assert any("subdomain" in o.lower() for o in e.owns)
