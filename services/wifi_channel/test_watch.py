# -*- coding: utf-8 -*-
"""wifi-channel: parsing / debounced trigger / channel choice / rate limit / switch readback, never touching a real router.
ssh and push are always injected fakes (network-sealed). Push texts asserted below are Chinese by design."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("wifi_watch", HERE / "watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)
CFG = json.loads((HERE / "config.json").read_text())
NOW = 1_800_000_000.0 + 4 * 3600   # around midday, away from the day boundary

CHANIM = """version: 4
chanspec tx   inbss   obss   nocat   nopkt   doze     txop     goodtx  badtx   glitch   badplcp  knoise  idle  timestamp
0x1006	  4	  2	  51	  1	  3	  0	  60	  20	  5	  310	  2	  -90	  4	  1234
0x1001	  1	  1	  9	  1	  3	  0	  60	  20	  5	  10	  2	  -90	  80	  1000
"""
ASSOC = "assoclist AA:BB:CC:DD:EE:01\nassoclist AA:BB:CC:DD:EE:02\n"
SCAN = '''SSID: "neighbor1"
Mode: Managed	RSSI: -55 dBm	SNR: 0 dB	noise: -90 dBm	Channel: 6
BSSID: 11:22:33:44:55:66	Capability: ESS
SSID: "sam"
Mode: Managed	RSSI: -40 dBm	SNR: 0 dB	noise: -90 dBm	Channel: 11
BSSID: 11:22:33:44:55:77	Capability: ESS
SSID: "far"
Mode: Managed	RSSI: -80 dBm	SNR: 0 dB	noise: -90 dBm	Channel: 1
BSSID: 11:22:33:44:55:88	Capability: ESS
'''
# The scan completeness gate requires neighbor APs >= scan_min_aps (normally 13-14); the fake router adds 3 distant weak APs
# (ch1 -95 dBm, < 1 effect on scoring), so the existing cases keep their verdicts
PAD = "".join(f'SSID: "pad{i}"\nMode: Managed\tRSSI: -95 dBm\tSNR: 0 dB\tnoise: -90 dBm\tChannel: 1\n'
              f"BSSID: 11:22:33:44:56:0{i}\tCapability: ESS\n" for i in range(3))


def host_out(ch_hex="0x1006", obss=51, idle=4, spec="6"):
    chan = CHANIM.replace("0x1006", ch_hex, 1).replace("\t  51\t", f"\t  {obss}\t", 1).replace("-90\t  4\t", f"-90\t  {idle}\t", 1)
    return chan + "==A\n" + ASSOC + "==C\n" + spec + "\n"


def test_parse_chanim_by_header_takes_first_row():
    # parsing by column position or taking the last row (ch1 idle80) -> red
    # every chanim column is stored by header name (tx/inbss/nocat/nopkt/badplcp/knoise); drop any one -> red
    r = W.parse_chanim(CHANIM)
    assert r == {"channel": 6, "tx": 4, "inbss": 2, "obss": 51, "nocat": 1, "nopkt": 3, "glitch": 310, "badplcp": 2,
                 "knoise": -90, "idle": 4}
    # firmware lacks a column -> that column is None, no positional misalignment
    short = "chanspec obss idle\n0x1001 7 80\n"
    assert W.parse_chanim(short) == {"channel": 1, "obss": 7, "idle": 80, **{c: None for c in
                                     ("tx", "inbss", "nocat", "nopkt", "glitch", "badplcp", "knoise")}}


def test_parse_assoc_and_scan_and_chanspec():
    assert W.parse_assoc_count(ASSOC) == 2
    assert W.parse_assoc_count("") == 0
    aps = W.parse_scan(SCAN)
    assert [(a["ssid"], a["channel"], a["rssi"]) for a in aps] == [("neighbor1", 6, -55), ("sam", 11, -40), ("far", 1, -80)]
    assert W.chanspec_channel("11l") == 11 and W.chanspec_channel("0x100b") == 11 and W.chanspec_channel("0") is None


def test_own_ssid_excluded_and_overlap_weighting():
    aps = W.parse_scan(SCAN)
    sc = W.score_channels(aps, [], CFG)
    # own SSID 'sam' on 11 is ignored; neighbour on 6 -> ch6 heaviest; 11 and 6 are 5 apart, no overlap
    assert sc[6] > sc[1] > 0 and sc[11] == 0


def mk(ts, ch=6, idle=4, obss=51, label="router"):
    return {"ts": ts, "hosts": [{"label": label, "ok": True, "channel": ch, "idle": idle, "obss": obss}]}


def test_debounce_needs_min_hits_in_window_on_current_channel_after_last_switch():
    # dropping the window / channel / since filter -> the matching assertion goes red
    recs = [mk(NOW - 60), mk(NOW - 120), mk(NOW - 700), mk(NOW - 90, ch=11), mk(NOW - 30, idle=80, obss=5)]
    assert W.count_hits(recs, CFG, now=NOW, channel=6, since=0) == 2          # 700s is outside the window; ch11 / uncongested not counted
    assert W.count_hits(recs, CFG, now=NOW, channel=6, since=NOW - 100) == 1  # only counted after the switch
    assert W.count_hits([mk(NOW - 10, label="other")], CFG, now=NOW, channel=6, since=0) == 0  # non-trigger host not counted


def test_pick_channel_requires_clear_improvement_and_only_candidates():
    assert W.pick_channel({1: 100, 6: 90, 11: 80}, 6, CFG)[0] is None              # not clearly better
    assert W.pick_channel({1: 10, 6: 100, 11: 80}, 6, CFG)[0] == 1
    assert W.pick_channel({1: 100, 6: 3, 11: 1}, 6, CFG)[0] is None                # absolute gap too small (<5)
    assert W.pick_channel({1: 50, 6: 20, 11: 40}, 10, CFG)[0] == 6                 # current 10 not a candidate -> lowest score


def test_rate_limit_gap_and_daily_cap():
    # dropping the min gap or the daily cap -> the matching assertion goes red
    assert W.rate_limit({}, CFG, NOW) == ""
    assert "6h" in W.rate_limit({"last_switch_ts": NOW - 3600}, CFG, NOW)
    cfg = {**CFG, "min_gap_h": 0}
    assert W.rate_limit({"switches": [NOW - 100]}, cfg, NOW) == ""
    assert "daily cap" in W.rate_limit({"switches": [NOW - 100, NOW - 200]}, cfg, NOW)
    assert W.rate_limit({"switches": [NOW - 100 * 3600, NOW - 90 * 3600]}, cfg, NOW) == ""   # earlier days don't count


def test_raw_sh_rejected():
    # allowing bare sh -> red
    with pytest.raises(ValueError):
        W.check_remote_cmd("sh -s")
    W.check_remote_cmd("/bin/sh -c 'nvram get wl0_chanspec'")


class FakeRouter:
    """Records every remote command; after a switch all three hosts read back per chanspec."""
    def __init__(self, ch=6, obss=51, idle=4, follow=True):
        self.ch, self.obss, self.idle, self.follow = ch, obss, idle, follow
        self.cmds: list[str] = []

    def __call__(self, ip, cmd, timeout=20):
        self.cmds.append(f"{ip} {cmd}")
        assert not W.re.search(r"(?<![/\w])sh\s", cmd)
        if "scanresults" in cmd:
            return 0, SCAN + PAD
        if "chanim_stats" in cmd:
            ch = self.ch if (self.follow or ip == "10.0.1.1") else 6
            return 0, host_out(hex(0x1000 + ch), self.obss, self.idle, str(ch))
        if "nvram set" in cmd:
            self.ch = int(W.re.search(r"wl0_chanspec=(\d+)", cmd).group(1))
            return 0, ""
        return 0, ""

    def writes(self):
        return [c for c in self.cmds if "nvram set" in c]


def seed(d, n=4, ch=6, at=NOW):
    for i in range(n):
        W.append_metrics(d, at - 60 * (n - i), [{"label": "router", "ok": True, "channel": ch, "idle": 4, "obss": 51}])


def go(tmp_path, router, cfg=None, now=NOW, **kw):
    pushes = []
    res = W.run_once(cfg={**CFG, "settle_s": 0, "scan_wait_s": 0, **(cfg or {})}, run=router,
                     push=lambda t, b, r: pushes.append((t, b, r)) or "succeeded", d=tmp_path, now=now,
                     sleep=lambda s: None, out=lambda *a: None, **kw)
    return res, pushes


def test_no_trigger_means_no_scan_no_write(tmp_path):
    r = FakeRouter(obss=5, idle=80)
    res, pushes = go(tmp_path, r)
    assert res["action"] == "none" and not r.writes() and not pushes
    assert not any("scan" in c for c in r.cmds)


def test_congested_switches_and_reads_back_and_notifies(tmp_path):
    seed(tmp_path)
    r = FakeRouter()
    res, pushes = go(tmp_path, r, {"auto_switch": True})
    assert res["action"] == "switched" and res["to"] == 11
    assert len(r.writes()) == 1 and "wl0_chanspec=11" in r.writes()[0] and "10.0.1.1 " in r.writes()[0]
    assert "已换信道" in pushes[0][0] and "ch11" in pushes[0][1]
    st = W.load_state(tmp_path)
    assert "pending" not in st and st["switches"] == [NOW]


def test_second_trigger_within_gap_does_not_switch_again(tmp_path):
    # dropping rate_limit -> red
    seed(tmp_path)
    r = FakeRouter()
    go(tmp_path, r, {"auto_switch": True})
    r.ch, r.obss, r.idle = 6, 51, 4
    seed(tmp_path, ch=6, at=NOW + 3600)
    r2 = FakeRouter()
    res, _ = go(tmp_path, r2, {"auto_switch": True}, now=NOW + 3600)
    assert not r2.writes() and "less than" in res["limited"]


def test_readback_mismatch_alerts_and_never_rewrites(tmp_path):
    # retrying the write on readback mismatch -> red
    seed(tmp_path)
    r = FakeRouter(follow=False)
    res, pushes = go(tmp_path, r, {"auto_switch": True})
    assert res["action"] == "mismatch" and len(r.writes()) == 1
    assert "不符" in pushes[0][0]


def test_suggest_only_when_auto_switch_off(tmp_path):
    seed(tmp_path)
    r = FakeRouter()
    res, pushes = go(tmp_path, r, {"auto_switch": False})
    assert res["action"] == "suggest" and not r.writes() and "建议" in pushes[0][0]
    res2, p2 = go(tmp_path, FakeRouter(), {"auto_switch": False}, now=NOW + 120)
    assert not p2                                         # suggestions are rate-limited too, no spam


def test_pending_from_crash_only_reads_back(tmp_path):
    W.save_state(tmp_path, {"pending": {"ts": NOW - 300, "from": 6, "to": 11}})
    r = FakeRouter(ch=11)
    res, pushes = go(tmp_path, r, {"auto_switch": True})
    assert res["action"] == "pending_readback" and res["ok"] and not r.writes()
    assert "pending" not in W.load_state(tmp_path)


def test_dry_run_prints_scores_writes_nothing(tmp_path):
    lines = []
    r = FakeRouter()
    pushes = []
    res = W.run_once(cfg={**CFG, "auto_switch": True, "settle_s": 0, "scan_wait_s": 0}, run=r, push=lambda *a: pushes.append(a),
                     d=tmp_path, now=NOW, dry_run=True, sleep=lambda s: None, out=lines.append)
    assert not r.writes() and not pushes and not list(tmp_path.rglob("*.jsonl"))
    assert any("scores" in ln for ln in lines) and res["action"] == "skipped"


def test_unreadable_router_is_skipped(tmp_path):
    res, pushes = go(tmp_path, lambda ip, cmd, timeout=20: (255, ""))
    assert res["action"] == "none" and not pushes


# ---- Command literals must exactly match the router's wifi-gate.sh whole-string allowlist ----
def test_command_literals_match_gate():
    seen: list[str] = []

    def run(ip, cmd, timeout=20):
        seen.append(cmd)
        return 0, host_out()
    W.collect_host(run, {"label": "router", "ip": "1.1.1.1", "iface": "eth6"})
    W.do_scan(run, CFG, sleep=lambda s: None)
    W.apply_channel(run, CFG, 6)
    assert seen == [
        "/bin/sh -c 'wl -i eth6 chanim_stats; echo ==A; wl -i eth6 assoclist; echo ==C; nvram get wl0_chanspec'",
        "/bin/sh -c 'wl -i eth6 scan'",
        "/bin/sh -c 'wl -i eth6 scanresults'",
        "/bin/sh -c 'nvram set wl0_chanspec=6; nvram commit; service restart_wireless'",
    ]


# ---- Node fronthaul client count + node health check ----
BRCTL = """bridge name\tbridge id\t\tSTP enabled\tinterfaces
br0\t\t8000.0442\tno\t\teth1
\t\t\t\t\t\teth2
"""
NODE = {"label": "kids", "ip": "10.0.1.136", "iface": "wl0", "front_ifaces": ["wl0.1", "wl1.1"]}


def node_out(x="1", br=BRCTL + "\t\t\t\t\t\twl0.1\n\t\t\t\t\t\twl1.1\n", log="", a0=2, a1=1):
    mac = lambda n: "".join(f"assoclist AA:BB:CC:DD:EE:{i:02X}\n" for i in range(n))
    return mac(a0) + "==F\n" + mac(a1) + "==F\n" + x + "\n==X\n" + br + "==B\n" + log


def time_fmt(t):
    from datetime import datetime
    d = datetime.fromtimestamp(t)
    return f"{d.strftime('%b')} {d.day:2d} {d.strftime('%H:%M:%S')}".replace("  ", " ")


def test_brctl_members_parse():
    assert W.parse_brctl_members(BRCTL) == {"br0": ["eth1", "eth2"]}


def test_node_clients_count_front_ifaces_not_backhaul():
    # reverting to counting wl0 assoclist (legacy) -> clients assertion red
    def run(ip, cmd, timeout=20):
        return (0, node_out()) if "brctl" in cmd else (0, host_out())
    h = W.collect_all(run, {**CFG, "hosts": [NODE]}, now=NOW)[0]
    assert h["clients"] == 3 and h["health"]["front_clients"] == {"wl0.1": 2, "wl1.1": 1} and h["assoc_wl"] == 2


def test_node_health_flags_x_setting_br0_churn_and_channel():
    # dropping any criterion -> the matching substring assertion goes red
    log = "".join(f"{time_fmt(NOW - s)} kids hostapd: wl0.1: STA aa:bb:cc:dd:ee:01 Disassoc\n" for s in (30, 90, 150))
    log += f"{time_fmt(NOW - 20)} kids hostapd: STA aa:bb:cc:dd:ee:09 Disassoc\n"

    def run(ip, cmd, timeout=20):
        return (0, node_out(x="0", br=BRCTL, log=log)) if "brctl" in cmd else (0, host_out("0x1001", spec="1"))
    h = W.collect_all(run, {**CFG, "hosts": [NODE]}, now=NOW)[0]
    assert h["health"]["churn"] == ["aa:bb:cc:dd:ee:01"]
    iss = W.node_issues({**NODE, "ok": True, "channel": h["channel"]}, h["health"], {"ok": True, "channel": 6})
    txt = " | ".join(iss)
    assert "x_Setting=0" in txt and "不在 br0" in txt and "反复断开" in txt and "ch1 ≠ 主路由 ch6" in txt


def test_healthy_node_no_issue_and_denied_gate_is_silent(tmp_path):
    h = {"ok": True, "x_setting": "1", "br0": ["wl0.1", "wl1.1"], "churn": []}
    assert W.node_issues({**NODE, "ok": True, "channel": 6}, h, {"ok": True, "channel": 6}) == []

    def run(ip, cmd, timeout=20):          # gate denies -> health check skipped, no alert
        return (1, "denied-command") if "brctl" in cmd else (0, host_out())
    pushes = []
    hosts = W.collect_all(run, {**CFG, "hosts": [NODE]}, now=NOW)
    assert hosts[0]["health"]["ok"] is False
    assert W.check_nodes({**CFG, "hosts": [NODE]}, hosts, {}, tmp_path, NOW, lambda *a: pushes.append(a)) == [] and not pushes


def test_node_alert_dedup_and_rearm(tmp_path):
    cfg = {**CFG, "hosts": [NODE]}
    bad = [{"label": "kids", "ok": True, "channel": 6, "health": {"ok": True, "x_setting": "0", "br0": ["wl0.1", "wl1.1"], "churn": []}}]
    pushes, st = [], {}
    push = lambda *a: pushes.append(a)
    W.check_nodes(cfg, bad, st, tmp_path, NOW, push)
    W.check_nodes(cfg, bad, st, tmp_path, NOW + 120, push)
    assert len(pushes) == 1                                  # no repeat within 6h
    good = [{**bad[0], "health": {**bad[0]["health"], "x_setting": "1"}}]
    W.check_nodes(cfg, good, st, tmp_path, NOW + 240, push)
    W.check_nodes(cfg, bad, st, tmp_path, NOW + 360, push)
    assert len(pushes) == 2                                  # pushed again on recurrence after recovery


def test_node_cmd_literal_matches_gate():
    assert W.node_health_cmd(NODE) == ("/bin/sh -c 'wl -i wl0.1 assoclist; echo ==F; wl -i wl1.1 assoclist; echo ==F; "
                                        "nvram get x_Setting; echo ==X; brctl show; echo ==B; tail -n 400 /tmp/syslog.log'")
    assert CFG["trigger_hosts"] == ["router", "bedroom", "kids"]   # node congestion counts too


def test_dry_run_says_no_data_when_syslog_empty_and_ignores_noise():
    # dropping fmt_node_health's log_lines check -> the "no disconnect data" assertion goes red
    noise = f"{time_fmt(NOW - 10)} dropbear[123]: Child connection from 10.0.1.6:5555 login aa:bb:cc:dd:ee:01\n"

    def mk(log):
        def run(ip, cmd, timeout=20):
            return (0, node_out(log=log)) if "brctl" in cmd else (0, host_out())
        return W.collect_all(run, {**CFG, "hosts": [NODE]}, now=NOW)
    empty = W.fmt_node_health(mk(""))
    assert "no disconnect data" in empty[0]
    noisy = mk(noise)
    assert noisy[0]["health"]["churn"] == [] and "no disconnect data" not in W.fmt_node_health(noisy)[0]
