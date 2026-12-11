# -*- coding: utf-8 -*-
"""System-thread device clues: for questions about a home device / LAN IP, code looks up clues from the router device table + network scan data.
Fake directories; never reads real host data. Chinese strings are user inputs / model-facing data (by design)."""
from __future__ import annotations

import json

from feishu_bot import lanhint as L

Q = "你看看我那个248是我的台式windows电脑 你让codex或者claude看看到底怎么回事 去分析分析是什么软件干的"


def _home(tmp_path, now=1000.0):
    h = tmp_path / "mon"
    (h / "state" / "triage-evidence" / "1794589805-aa").mkdir(parents=True)
    (h / "reports").mkdir()
    (h / "state" / "devices.json").write_text(json.dumps({"at": now - 600, "by_ip": {
        "10.0.1.248": {"mac": "04:D4:C4:04:A4:7C", "name": "我的电脑", "dhcp_name": ""}}}))
    (h / "state" / "asn-cache.json").write_text(json.dumps({"103.1.1.1": {"owner": "AS137409 GSL Networks", "at": now}}))
    rows = []
    for i in range(3):
        targets = [f"103.1.1.{k}" for k in range(1, 70 * (i + 1))]
        rows.append({"checked_utc": f"2026-11-13T04:{i}5:00", "router_connections": {"clients": [
            {"client_ip": "10.0.1.248", "unique_external_ips": 70 * (i + 1), "protocols": {"udp": 200},
             "top_external_ports": [{"port": 8900, "flows": 208}, {"port": 3724, "flows": 4}]}]},
            "threat_hits": [{"client_ip": "10.0.1.248", "target_ip": t, "port": 8900} for t in targets]})
    (h / "reports" / "2026-11-13.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    b = h / "state" / "triage-evidence" / "1794589805-aa"
    (b / "alerts.json").write_text(json.dumps([{"alert": {"details": {"client_ip": "10.0.1.248"}}}]))
    (b / "recent-reports.jsonl").write_text(json.dumps({"checked_utc": "2026-11-13T17:10", "alerts": [
        {"kind": "outbound_contact_with_spamhaus_drop_network", "details": {"client_ip": "10.0.1.248", "target_ip": "91.200.133.190", "port": 8900}},
        {"kind": "router_client_connection_pattern_to_review", "details": {"client_ip": "10.0.1.248",
                                                                        "reasons": ["active connections to at least 200 distinct external IPs"]}}]}))
    return h


def test_real_question_gets_device_name_and_8900_facts(tmp_path):
    # replay: "那个248…电脑" ("that 248… computer") → device table finds "我的电脑" ("My computer") + MAC; daily-report summary gives port 8900, listed-target count, evidence batch dirs;
    # bare 248 not recognized / daily reports not read / batches not listed → red
    h = _home(tmp_path)
    t = L.block(Q, home=h, now=1000.0)
    assert "10.0.1.248 = 「我的电脑」" in t and "04:D4:C4:04:A4:7C" in t and "10 分钟前" in t
    assert "8900×624" in t and "端口 8900 共 209 个不同 IP" in t and "GSL Networks×1" in t
    assert "1794589805-aa" in t and "200 distinct external IPs" in t and "网页搜索" in t


def test_no_device_words_or_numbers_means_no_hint(tmp_path):
    # "1, 2, 3, dispatch them" / "check-in failed 3 times" are not device questions: no clues (misfire = feeding unrelated data to the model)
    h = _home(tmp_path)
    assert L.ips_in("1、2、3 去派吧") == [] and L.ips_in("打卡失败 3 次") == [] and L.block("看看排期", home=h) == ""
    assert L.ips_in("10.0.1.7 怎么回事") == ["10.0.1.7"] and L.ips_in("那台 300 的电脑") == []


def test_unknown_ip_and_missing_data_do_not_raise(tmp_path):
    # not in device table / directories missing: say so honestly, never raise
    h = _home(tmp_path)
    assert "路由器租约 / ARP 里没有这台" in L.block("10.0.1.9 这台设备是啥", home=h, now=1000.0)
    assert "设备表读不到" in L.block("10.0.1.9 这台设备是啥", home=tmp_path / "nope")


def test_lookup_names_and_name_line(tmp_path):
    # reply must name the router name: lookup returns (IP, name), name_line only adds names the reply omitted; missing name → red
    h = _home(tmp_path)
    hint = L.lookup(Q, home=h, now=1000.0)
    assert hint.names == (("10.0.1.248", "我的电脑"),) and "我的电脑" in hint.text
    assert L.name_line("这台台式机在测速", hint.names) == "248 是路由器里叫「我的电脑」的那台"
    assert L.name_line("「我的电脑」在测速", hint.names) == "" and L.lookup("看看排期", home=h) == L.Hint()


def test_batch_match_is_exact_ip(tmp_path):
    # substring matching for 10.0.1.2 would hit batches mentioning only 10.0.1.248; reverting to `ip in text` → red
    h = _home(tmp_path)
    assert L._batches(h / "state" / "triage-evidence", "10.0.1.2") == []
    assert L._batches(h / "state" / "triage-evidence", "10.0.1.248")


def test_malformed_data_gives_empty_hint_not_raise(tmp_path):
    # malformed device table / daily report (hand-edited, partial write) → empty clues, never raise and break the answer; remove lookup's fallback → red
    h = _home(tmp_path)
    (h / "state" / "devices.json").write_text(json.dumps({"at": "x", "by_ip": ["not", "a", "dict"]}))
    assert L.lookup(Q, home=h, now=1000.0) == L.Hint()


def test_bare_number_after_port_or_in_date_is_not_device(tmp_path):
    # "what's up with the computer's port 80" took 80 as a device IP and injected another device's record; numbers in ports / dates / times must never be the last octet.
    # remove any of BARE_RE's port suffix / `-` lookahead / BARE_BEFORE / TIME_BEFORE → red; prefix rules too broad (ignoring value ranges) → the 248 cases go red
    for q in ("电脑的 80 端口怎么回事", "电脑的80端口怎么回事", "电脑端口 80 一直连", "电脑 port 443 告警", "电脑 UDP 53 流量大",
              "11-13 那台电脑告警", "电脑 11/13 告警", "电脑 10:30 告警", "11 月 13 日电脑告警", "晚上 11 电脑告警",
              "第 3 台电脑", "电脑 3 点告警", "电脑下了 200M 流量", "电脑 3时"):
        assert L.ips_in(q) == [], q
    # real device questions still work: when a port / date shares the sentence with the device number, take only the device number
    assert L.ips_in(Q) == ["10.0.1.248"]
    assert L.ips_in("248 电脑的 80 端口怎么回事") == ["10.0.1.248"]
    assert L.ips_in("11-13 那个 248 电脑告警") == ["10.0.1.248"]
    assert L.ips_in("11月13日 248 电脑告警") == ["10.0.1.248"] and L.ips_in("晚上 248 电脑又告警") == ["10.0.1.248"]
    assert L.ips_in("门口那台 23 号机器") == [] and L.ips_in("门口那台 23 机器") == ["10.0.1.23"]
    # a single-char unit followed by CJK / letters is a normal word and must not swallow the device number; drop the 'nothing follows' requirement → red
    assert L.ips_in("248 分析一下网络告警") == ["10.0.1.248"] and L.ips_in("248 Mac 电脑") == ["10.0.1.248"]
    assert L.ips_in("电脑下了 200MB 流量") == [] and L.ips_in("电脑 30 分 告警") == []
    # date / clock prefixes only block numbers within range; port is case-insensitive. Remove ranges / case-insensitivity → red
    assert L.ips_in("上周 248 电脑告警") == ["10.0.1.248"] and L.ips_in("11月 248 电脑告警") == ["10.0.1.248"]
    assert L.ips_in("周 3 电脑告警") == [] and L.ips_in("11月 13 电脑告警") == [] and L.ips_in("电脑的 80 PORT 告警") == []
    assert L.lookup("电脑的 80 端口怎么回事", home=_home(tmp_path), now=1000.0) == L.Hint()


def test_newer_unrelated_batches_do_not_crowd_out_exact_ip(tmp_path):
    # more newer batches than MAX_BATCHES mention only .248; asking about .2 must still find the older batch that really mentions .2; substring match → .248 batches crowd it out → red
    h = _home(tmp_path)
    ev = h / "state" / "triage-evidence"
    for i in range(L.MAX_BATCHES + 1):
        b = ev / f"1794599{i:03d}-zz"
        b.mkdir()
        (b / "alerts.json").write_text(json.dumps([{"details": {"client_ip": "10.0.1.248"}}]))
    old = ev / "1700000000-aa"
    old.mkdir()
    (old / "alerts.json").write_text(json.dumps([{"details": {"client_ip": "10.0.1.2"}}]))
    assert L._batches(ev, "10.0.1.2") == [old]
    assert len(L._batches(ev, "10.0.1.248")) == L.MAX_BATCHES
