# -*- coding: utf-8 -*-
"""Triage: tightened "client retry" basis for benign.

An earlier prompt said "all targets are big cloud / mail / CDN on 443 + the device also has normal ESTABLISHED 443 -> may be benign".
Cloud / CDN (Azure, Google Cloud, Cloudflare, Akamai) host any tenant's services and connection metadata cannot prove Outlook is
the one retrying, so that line led both passes to silence real risks. Now code (client_retry_shape) verifies the shape (only
SYN_SENT alerts, single port 443, all targets seen and inside a vendor's **first-party service** ranges, no sweep / DROP / other
alerts, a current ESTABLISHED 443) before marking a device with a check in the prompt; only such devices may use this basis, stated explicitly.
Prompt strings asserted here are Chinese by design (the model answers the owner in Chinese).
"""
from __future__ import annotations

import importlib.util
import ipaddress
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SVC = ROOT / "services" / "home_network_monitor"


def _load(name):
    sys.path.insert(0, str(SVC))
    spec = importlib.util.spec_from_file_location(f"_rs_{name}", SVC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


NO = _load("netowner")
TR = _load("triage")
RM = _load("router_monitor")

MAC_AIR = "10.0.1.127"
O365 = [f"52.97.{i}.{i + 10}" for i in range(30)]          # Microsoft Office 365 / Outlook mail (first-party service range)
AZURE = [f"20.{i}.1.1" for i in range(30)]                  # Microsoft Azure (generic cloud, any tenant)
CF = [f"104.16.{i}.1" for i in range(30)]                   # Cloudflare (CDN, any customer)


def NOOP_RUN(args, timeout=6):
    """ASN lookups always fail; no network."""
    return 1, "", ""



def _alert(ips, port=443, total=None, ports_one_host=1, kind=TR.RETRY_KIND):
    return {"level": "REVIEW", "kind": kind,
            "details": {"client_ip": MAC_AIR, "ports_one_host": ports_one_host, "hosts_one_port": len(ips),
                        "syn_sent_targets": [{"ip": ip, "port": port} for ip in ips],
                        "syn_sent_total": len(ips) if total is None else total}}


def _ct_lines(est=("52.98.1.1",), syn=(), port=443):
    rows = [f"ipv4 2 tcp 6 300 ESTABLISHED src={MAC_AIR} dst={ip} sport={50000 + i} dport={port} "
            f"src={ip} dst=1.2.3.4 sport={port} dport={50000 + i} [ASSURED]" for i, ip in enumerate(est)]
    rows += [f"ipv4 2 tcp 6 100 SYN_SENT src={MAC_AIR} dst={ip} sport={51000 + i} dport={port} "
             f"src={ip} dst=1.2.3.4 sport={port} dport={51000 + i}" for i, ip in enumerate(syn)]
    return "\n".join(rows)


def _run(tmp_path, alerts, ct, recent=(), drop_nets=(), manifest=None):
    """recent = all visible alerts of the queued round (batch["round_alerts"], None = old batch without it); drop_nets None = unreadable."""
    home = tmp_path / "home"
    (home / "state").mkdir(parents=True)
    ev = tmp_path / "ev"
    ev.mkdir()
    (ev / "router-conntrack.txt").write_text(ct)
    entry = {"file": "router-conntrack.txt", "status": "ok", "bytes": len(ct.encode()), "truncated": False}
    (ev / "MANIFEST.json").write_text(json.dumps({"files": [entry] if manifest is None else manifest}))
    batch = {"incidents": [{"key": f"k{i}", "alert": a} for i, a in enumerate(alerts)]}
    if recent is not None:
        batch["round_alerts"] = list(recent)
    nets = None if drop_nets is None else [ipaddress.ip_network(n) for n in drop_nets]
    dest, text = TR.destinations(home, batch, ev, "10.0.1.0/24", NOOP_RUN, 1000.0, {MAC_AIR: "Macbook Air"}, nets)
    return dest[MAC_AIR]["client_retry"], text, TR.context_text({}, text)


def test_o365_retry_shape_marked_with_basis(tmp_path):
    # Fails when: the real-world shape (Outlook retrying O365 mail ranges on 443 + ESTABLISHED present) is not recognised, or the
    # prompt lacks the check mark / the stated basis
    cr, text, ctx = _run(tmp_path, [_alert(O365)], _ct_lines())
    assert cr == {"services": ["微软 Office 365 / Outlook 邮件"], "syn_sent": 30, "established": 1}
    assert "✓ 客户端重试形态(程序核过的):Macbook Air" in text and "30 条未握手" in text
    assert "只有上面标「✓ 客户端重试形态" in ctx and "要写明依据" in ctx


def test_hint_never_grants_benign_for_cloud_or_established_alone(tmp_path):
    # Fails when: the prompt again allows "big cloud / CDN 443 + ESTABLISHED -> benign" unconditionally
    _, _, ctx = _run(tmp_path, [_alert(AZURE)], _ct_lines(est=("20.99.1.1",)))
    assert "✓ 客户端重试形态" not in ctx.split("判读提示")[0]
    assert "可判 benign" not in ctx and "多半是客户端" not in ctx
    assert "⛔ 不能只凭「目标是大厂云 / CDN" in ctx and "给 uncertain" in ctx
    # the review prompt carries the same context: no unconditional basis there either
    rp = TR.build_review_prompt({"incidents": []}, [], "codex", [], ctx)
    assert "⛔ 不能只凭「目标是大厂云 / CDN" in rp and "多半是客户端" not in rp


def test_generic_cloud_and_cdn_not_client_retry(tmp_path):
    # Fails when: Azure / Cloudflare (usable by any tenant) count as "known ranges" for client retries
    assert NO.client_service(AZURE[0]) == "" and NO.client_service(CF[0]) == ""
    assert NO.client_service("17.1.2.3") == "Apple" and NO.client_service("52.97.1.1").startswith("微软 Office 365")
    # 13.107.246.x is the shared Azure Front Door; Google front ends also host App Engine / Firebase custom domains
    assert NO.client_service("13.107.246.45") == "" and NO.client_service("150.171.22.1") == ""
    assert NO.client_service("142.250.1.1") == "" and NO.client_service("8.8.8.8") == ""
    assert _run(tmp_path, [_alert(AZURE)], _ct_lines())[0] is None
    assert _run(tmp_path / "b", [_alert(CF)], _ct_lines())[0] is None
    assert _run(tmp_path / "c", [_alert(O365[:20] + ["45.33.1.9"])], _ct_lines())[0] is None   # one unknown IP mixed in


def test_non_443_or_multi_port_not_retry(tmp_path):
    # Fails when: non-443 / multiple ports to one target (scan-like) also counts as a client retry
    assert _run(tmp_path, [_alert(O365, port=993)], _ct_lines())[0] is None
    assert _run(tmp_path / "b", [_alert(O365, ports_one_host=15)], _ct_lines())[0] is None
    assert _run(tmp_path / "c", [_alert(O365)], _ct_lines(syn=("52.97.200.1",), port=8443))[0] is None


def test_unseen_targets_or_other_anomalies_not_retry(tmp_path):
    # Fails when: targets not fully seen (total > recorded) / no current ESTABLISHED / other alerts on the device / unknown
    # current SYN_SENT still get the check mark
    assert _run(tmp_path, [_alert(O365, total=120)], _ct_lines())[0] is None
    assert _run(tmp_path / "b", [_alert(O365)], _ct_lines(est=()))[0] is None
    assert _run(tmp_path / "c", [_alert(O365)], _ct_lines(est=("20.99.1.1",)))[0] is None          # ESTABLISHED only to Azure
    other = {"level": "REVIEW", "kind": "router_client_connection_pattern_to_review",
             "details": {"client_ip": MAC_AIR, "reasons": ["x"]}}
    assert _run(tmp_path / "d", [_alert(O365), other], _ct_lines())[0] is None
    ct = _ct_lines() + "\n" + _ct_lines(est=(), syn=("45.33.1.7",))
    assert _run(tmp_path / "e", [_alert(O365)], ct)[0] is None
    assert _run(tmp_path / "f", [_alert([])], _ct_lines())[0] is None                               # no targets
    # Other alerts on the same device not yet due (not in this batch) must still be seen via the queued round's alerts
    drop = {"level": "WARNING", "kind": "outbound_contact_with_spamhaus_drop_network",
            "details": {"client_ip": MAC_AIR, "port": 8900, "targets": [{"ip": "91.246.0.1"}]}}
    assert _run(tmp_path / "i", [_alert(O365)], _ct_lines(), recent=[drop])[0] is None
    assert _run(tmp_path / "j", [_alert(O365)], _ct_lines(), recent=[_alert(O365, ports_one_host=15)])[0] is None
    assert _run(tmp_path / "k", [_alert(O365)], _ct_lines(), recent=None)[0] is None                 # old batch without round_alerts
    odd = {"kind": "router_client_connection_pattern_to_review", "details": {"client_ip": MAC_AIR, "ports_one_host": 1}}
    assert _run(tmp_path / "m", [_alert(O365)], _ct_lines(), recent=[odd])[0] is None                # another kind with valid fields
    # SYN_SENT alerts of the same device in the latest round are checked target by target too (non-first-party / truncated = no)
    assert _run(tmp_path / "n", [_alert(O365)], _ct_lines(), recent=[_alert(O365[:20] + AZURE[:5])])[0] is None
    assert _run(tmp_path / "o", [_alert(O365)], _ct_lines(), recent=[_alert(O365, total=90)])[0] is None
    other_dev = {**drop, "details": {**drop["details"], "client_ip": "10.0.1.5"}}
    assert _run(tmp_path / "l", [_alert(O365)], _ct_lines(), recent=[other_dev, _alert(O365)])[0] is not None
    assert _run(tmp_path / "g", [_alert(O365, kind="router_client_connection_pattern_to_review")],
                _ct_lines())[0] is None                                                              # another alert kind
    sweep = "\n".join(f"ipv4 2 udp 17 170 src={MAC_AIR} dst=91.246.0.{i + 1} sport=63780 dport=8900 "
                      f"src=91.246.0.{i + 1} dst=1.2.3.4 sport=8900 dport=63780" for i in range(40))
    assert _run(tmp_path / "h", [_alert(O365)], _ct_lines() + "\n" + sweep)[0] is None              # a current single-source-port sweep


def test_real_size_alert_keeps_all_targets_and_qualifies(tmp_path):
    # Fails when: router alerts record only 40 targets (real alerts had 50-150) so "all targets in first-party ranges" can never
    # be verified, or the prompt / evidence carries all 200 targets and crowds out other evidence
    ct = _ct_lines(est=("52.98.1.1",), syn=[f"52.96.{i // 200}.{i % 200 + 1}" for i in range(150)])
    snap = RM.parse_conntrack(ct.replace("dst=1.2.3.4", "dst=24.1.2.3"))
    alert = next(i for i in RM.review({"ok": True, **snap}, {}) if i["kind"] == TR.RETRY_KIND)
    assert len(alert["details"]["syn_sent_targets"]) == 150 and alert["details"]["syn_sent_total"] == 150
    cr, text, _ = _run(tmp_path, [alert], ct)
    assert cr == {"services": ["微软 Office 365 / Outlook 邮件"], "syn_sent": 150, "established": 1}
    item = TR._items({"incidents": [{"key": "k", "alert": alert}]})[0]["details"]
    assert len(item["syn_sent_targets"]) == TR.PROMPT_SYN_TARGETS and "共记下 150 条" in item["syn_sent_targets_note"]
    assert len(alert["details"]["syn_sent_targets"]) == 150                      # original alert unchanged
    home = tmp_path / "h2"
    (home).mkdir()
    import json
    (home / "latest.json").write_text(json.dumps({"router_connections": {"ok": True, "clients": snap["clients"]}}))
    ev = TR.evidence(home)
    assert all("syn_sent_targets" not in c for c in ev["router_connections"]["top_clients"])


def test_drop_hits_and_truncated_conntrack_fail_closed(tmp_path):
    # Fails when: a current connection into a DROP range / unreadable DROP list / truncated or missing connection table in the
    # evidence still gets the check mark
    ct = _ct_lines(est=("52.98.1.1", "91.246.0.9"), port=443)
    assert _run(tmp_path, [_alert(O365)], ct, drop_nets=["91.246.0.0/24"])[0] is None
    assert _run(tmp_path / "b", [_alert(O365)], _ct_lines(), drop_nets=["52.97.0.0/24"])[0] is None   # alert target hits
    assert _run(tmp_path / "c", [_alert(O365)], _ct_lines(), drop_nets=None)[0] is None
    cut = [{"file": "router-conntrack.txt", "status": "ok", "bytes": 100, "truncated": True}]
    assert _run(tmp_path / "d", [_alert(O365)], _ct_lines(), manifest=cut)[0] is None
    assert _run(tmp_path / "e", [_alert(O365)], _ct_lines(), manifest=[])[0] is None
    bad = [{"file": "router-conntrack.txt", "status": "失败(rc=1)", "bytes": 100}]
    assert _run(tmp_path / "f", [_alert(O365)], _ct_lines(), manifest=bad)[0] is None
    assert _run(tmp_path / "g", [_alert(O365)], _ct_lines(), drop_nets=["91.246.0.0/24"])[0] is not None


NOW = 2_000_000_000.0
_FEED = '{"cidr": "91.246.0.0/24"}\n{"type": "metadata", "timestamp": %d}\n'


def _feed(d, published, downloaded=None, error=None):
    (d / "spamhaus-drop-v4.jsonl").write_text(_FEED % published)
    if downloaded is not None:
        (d / "spamhaus-drop-downloaded.json").write_text(json.dumps(
            {"downloaded_epoch": downloaded, "last_attempt_epoch": downloaded, "last_error": error}))


def test_drop_networks_reads_cache_only(tmp_path):
    # Fails when: an unreadable / disabled DROP list counts as "no DROP ranges" (fail open), or triage downloads it itself
    assert TR.drop_networks({}, NOW) is None
    cfg = {"threat_feed": {"enabled": True, "cache_directory": str(tmp_path)}}
    assert TR.drop_networks(cfg, NOW) is None
    (tmp_path / "spamhaus-drop-v4.jsonl").write_text("{bad")
    assert TR.drop_networks(cfg, NOW) is None
    _feed(tmp_path, NOW - 3600, NOW - 600)
    assert TR.drop_networks(cfg, NOW) == [ipaddress.ip_network("91.246.0.0/24")]
    assert TR.drop_networks({"threat_feed": {**cfg["threat_feed"], "enabled": False}}, NOW) is None
    assert sorted(p.name for p in tmp_path.iterdir()) == ["spamhaus-drop-downloaded.json", "spamhaus-drop-v4.jsonl"]


def test_drop_networks_stale_cache_follows_threat_feed_validity(tmp_path):
    # Fails when: drop_networks ignores expiry -- a list expired after failed downloads (sweep stopped matching) is still returned,
    # letting triage claim "no DROP hit" and grant the check mark; or a late upstream (still used by the sweep) is deemed unusable
    import threat_feed
    day = 86400
    cases = {   # name -> (published, downloaded, last_error, expected usable)
        "fresh": (NOW - day, NOW - 600, None, True),
        "fetch_failed": (NOW - 4 * day, NOW - 4 * day, "URLError", False),
        "fetch_failed_recent_ok_then_error": (NOW - 4 * day, NOW - day, "HTTPError", False),
        "never_downloaded_record_missing": (NOW - 4 * day, None, None, False),
        "upstream_late": (NOW - 4 * day, NOW - 3600, None, True),
    }
    for name, (pub, dl, err, usable) in cases.items():
        d = tmp_path / name
        d.mkdir()
        _feed(d, pub, dl, err)
        tf = {"enabled": True, "cache_directory": str(d), "max_age_seconds": 3 * day}
        got = TR.drop_networks({"threat_feed": tf}, NOW)
        assert (got is not None) == usable, name
        nets, status = threat_feed.cached(tf, NOW)
        assert bool(nets) == usable and (status["ok"] or status["stale_reason"] == "upstream_late") == usable, name


def test_stale_drop_cache_blocks_retry_shape_benign(tmp_path):
    # End to end: expired (fetch_failed) cache -> drop_networks None -> no client-retry check (no check mark)
    d = tmp_path / "cache"
    d.mkdir()
    _feed(d, NOW - 4 * 86400, NOW - 4 * 86400, "URLError")
    nets = TR.drop_networks({"threat_feed": {"enabled": True, "cache_directory": str(d)}}, NOW)
    assert nets is None
    assert _run(tmp_path / "r", [_alert(O365)], _ct_lines(), drop_nets=None)[0] is None


def test_evidence_alerts_targets_trimmed(tmp_path):
    # Fails when: the evidence summary carries all 200 SYN targets per alert, so several alerts push later security evidence past the cap
    big = _alert([f"52.96.{i // 200}.{i % 200 + 1}" for i in range(200)])
    (tmp_path / "latest.json").write_text(json.dumps({"alerts": [big, big, {"kind": "x"}]}))
    ev = TR.evidence(tmp_path)
    assert all(len(a["details"]["syn_sent_targets"]) == TR.EVIDENCE_SYN_TARGETS for a in ev["alerts"][:2])
    assert "共记下 200 条" in ev["alerts"][0]["details"]["syn_sent_targets_note"] and ev["alerts"][2] == {"kind": "x"}
