# -*- coding: utf-8 -*-
"""Network-monitor alert flood: DROP hits aggregated per device + remote port, recovery only after a full hour gone,
device-level "known VPN speed test" registrations judged benign in code, and push text that neither reverses the
port direction nor recommends uninstall / antivirus without evidence.

Real case replayed: a PC (10.0.1.248, 04:D4:C4:04:A4:7C, named "我的电脑" = "my computer") runs ExpressVPN, which
every ~10 min speed-tests ~208 data-centre hosts on UDP 8900 from one source port; the 17 IPs that fall in six
Spamhaus DROP ranges change every batch, so each batch used to be a "new alert" and the next run "recovered" -
twenty-plus pushes in one day.
(Chinese strings below are device names, push / prompt text and agent output, Chinese by design.)
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from gideon.agents.runner import AgentResult, Attempt

ROOT = Path(__file__).resolve().parents[1]
SVC = ROOT / "services" / "home_network_monitor"


def _load(name):
    sys.path.insert(0, str(SVC))
    spec = importlib.util.spec_from_file_location(f"_f_{name}", SVC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TF = _load("threat_feed")
BN = _load("bark_notify")
NO = _load("netowner")
TR = _load("triage")
DV = _load("devices")

PC = "10.0.1.248"
MAC = "04:D4:C4:04:A4:7C"
DROP_CIDRS = ["46.173.240.0/20", "91.246.176.0/21", "77.36.112.0/21", "91.233.0.0/23", "104.243.240.0/20",
              "91.200.133.0/24"]
KIND = "outbound_contact_with_spamhaus_drop_network"
#: Runs (UTC) in which the PC had DROP hits, copied verbatim from that day's server report; other runs had none
PRESENT = ["04:15", "04:25", "04:35", "05:10", "05:20", "05:30", "06:05", "06:15", "06:25", "07:00", "07:10",
           "07:20", "07:55", "08:05", "08:15", "17:10", "17:20", "17:30", "18:05", "18:15", "18:25", "19:00"]
NAMES_OUT = (f"<我的电脑>{MAC}>0>0>><Sam iPhone>AA:BB:CC:DD:EE:01>0>0>>\n==L\n"
             f"1794600000 {MAC.lower()} {PC} * *\n"
             "1794600000 aa:bb:cc:dd:ee:01 10.0.1.140 Sam-iPhone *\n==A\n"
             "IP address       HW type     Flags       HW address            Mask     Device\n")


def hits(batch: int, client=PC, port=8900, n=17, state="ESTABLISHED", proto="udp", sport=63780):
    """A fresh set of target IPs in the DROP ranges per batch (as in the real case: UDP, one local source port;
    sport=None -> one source port per target)."""
    out = []
    for i in range(n):
        net = DROP_CIDRS[i % len(DROP_CIDRS)]
        base = net.split("/")[0].rsplit(".", 1)[0]
        out.append({"client_ip": client, "target_ip": f"{base}.{(batch * 17 + i) % 250 + 1}", "port": port,
                    "proto": proto, "sport": sport if sport else 40000 + i,
                    "established": state != "SYN_SENT", "cidr": net, "sblid": f"SBL{i % 6}",
                    "source": "The Spamhaus Project DROP"})
    return out


def alerts_of(hs):
    return [{"level": lv, "kind": k, "details": d} for lv, k, d in TF.aggregate(hs)]


def ts(hhmm: str) -> float:
    h, m = hhmm.split(":")
    return 1794960000.0 + int(h) * 3600 + int(m) * 60


# ---------------------------------------------------------------- aggregation

def test_aggregate_one_alert_per_device_and_port():
    # Fails if: alerts go back to one per target_ip (17) / a single target_ip stays in details (enters the event key) / different ports are not split
    al = alerts_of(hits(0) + hits(1, port=443, n=3))
    assert len(al) == 2
    by_port = {a["details"]["port"]: a for a in al}
    d = by_port[8900]["details"]
    assert by_port[8900]["level"] == "WARNING" and by_port[8900]["kind"] == KIND
    assert d["client_ip"] == PC and d["distinct_targets"] == 17 and d["hit_count"] == 17
    assert "target_ip" not in d and "cidr" not in d and set(d["cidrs"]) == set(DROP_CIDRS)
    assert len(d["targets"]) == 17 and all("ip" in t for t in d["targets"])


def test_aggregate_syn_only_stays_info():
    # Fails if: SYN-only becomes WARNING after aggregation (it is log-only by design) / a group with one established hit still reports INFO
    assert [a["level"] for a in alerts_of(hits(0, state="SYN_SENT"))] == ["INFO"]
    mixed = hits(0, state="SYN_SENT") + hits(1, n=1)
    assert [a["level"] for a in alerts_of(mixed)] == ["WARNING"]


def test_incident_key_ignores_targets_keeps_device_and_port():
    # Fails if: the event key includes target_ip / cidr again (new targets each batch = new event) / loses device or port

    def k(hs):
        return BN.incident_key(alerts_of(hs)[0])
    assert k(hits(0)) == k(hits(5))
    assert k(hits(0)) != k(hits(0, port=443)) and k(hits(0)) != k(hits(0, client="10.0.1.140"))
    old_style = {"level": "WARNING", "kind": KIND, "details": hits(0)[0]}       # legacy single-hit format also keys on device + port
    assert BN.incident_key(old_style) == BN.incident_key({"level": "WARNING", "kind": KIND,
                                                          "details": hits(3)[2]})


# ---------------------------------------------------------------- push cadence / recovery

def _spy():
    sent = []

    def send(title, body, level):
        sent.append((title, body, level))
        return {"ok": True}
    send.sent = sent
    return send


def replay(times, settings, sender, step=300, start="04:00", end="23:59"):
    """Run dispatch every 5 minutes: runs listed in times have DROP hits from .248, others do not."""
    state, t, i = {}, ts(start), 0
    present = {ts(x) for x in times}
    while t <= ts(end):
        al = alerts_of(hits(i)) if t in present else []
        _, state = BN.dispatch(al, state, settings, t, sender)
        t += step
        i += 1
    return state


def test_replay_1113_direct_push_at_most_two():
    # Fails if: events are keyed by target IP / recovery is pushed after one missing run -- the original flood pushed twenty-plus times
    s = _spy()
    replay(PRESENT, {"review_consecutive_checks": 2, "reminder_seconds": 21600}, s, end="20:30")
    titles = [t for t, _, _ in s.sent]
    # 04:15 one alert; gone a full hour after 08:15 -> one recovery at 09:15; reappearing at 17:10 is a new event (9 hours later)
    assert len([t for t in titles if "恢复" not in t]) == 2, titles
    assert len([t for t in titles if "恢复" in t]) == 2, titles   # once after 08:15 and once after 19:00
    assert len(s.sent) <= 4


def test_flapping_within_hour_no_recovery_no_new_alert():
    # Fails if: disappearing and returning within an hour pushes a recovery / a new alert
    s = _spy()
    st = {"review_consecutive_checks": 2, "reminder_seconds": 21600}
    replay(["04:15", "04:25", "04:35", "05:10", "05:30"], st, s, end="06:30")
    assert len(s.sent) == 1 and "恢复" not in s.sent[0][0]
    s2 = _spy()
    replay(["04:15", "04:25", "04:35", "05:10", "05:30"], st, s2, end="06:35")
    assert len(s2.sent) == 2 and "恢复" in s2.sent[1][0]          # gone since 05:35; pushed only after a full hour (06:35)


def test_reminder_after_six_hours_still_once():
    # Fails if: the 6-hour reminder for a persisting event is lost / extra pushes happen in between
    s = _spy()
    every = [f"{h:02d}:{m:02d}" for h in range(4, 11) for m in range(0, 60, 10)]
    replay(every, {"review_consecutive_checks": 2, "reminder_seconds": 21600}, s, start="04:00", end="10:50")
    assert len(s.sent) == 2


def test_triage_mode_queues_once_per_pattern(tmp_path):
    # Fails if: with triage on, every batch with new targets queues another investigation (one batch every 10 min)
    st = {"triage": {"enabled": True, "queue_dir": str(tmp_path / "q"),
                     "decisions_file": str(tmp_path / "d.json")}, "reminder_seconds": 21600}
    replay(PRESENT[:15], st, _spy(), end="09:00")
    assert len(list((tmp_path / "q").glob("*.json"))) == 1


# ---------------------------------------------------------------- known VPN speed-test registration

PATTERN = {"mac": MAC, "label": "ExpressVPN 测速", "kinds": [KIND], "ports": [8900], "cidrs": DROP_CIDRS,
           "proto": "udp", "sweep": {"max_source_ports": 2, "min_targets": 8}}


def fake_run(args, timeout=8):
    if args and args[-1] == DV.NAMES_CMD:
        return 0, NAMES_OUT, ""
    if args[:1] == ["dig"]:
        return 1, "", ""
    return 0, f"fake output of {args[0]}\n", ""


@pytest.fixture
def home(tmp_path):
    (tmp_path / "state").mkdir()
    sj = tmp_path / "ssh.json"
    sj.write_text(json.dumps({"argv": ["ssh", "-i", "/k/id_ed25519_wifi"]}))
    cfg = {"device_names": {"enabled": True, "ssh_json": str(sj), "target": "Alex@10.0.1.1"},
           "router": {"lan_subnet": "10.0.1.0/24", "enabled": True, "ssh_argv": ["ssh", "router-ro"]},
           "bark": {"enabled": True}, "triage": {"enabled": True, "known_device_patterns": [PATTERN]}}
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    (tmp_path / "latest.json").write_text(json.dumps({"checked_utc": "x", "alerts": []}))
    return tmp_path


def enqueue(home, alerts, now=1000.0):
    st = {"triage": {"enabled": True, "queue_dir": str(home / "state" / "triage-queue"),
                     "decisions_file": str(home / "state" / "triage-decisions.json")}}
    return BN.dispatch(alerts, {}, st, now, sender=lambda *a: {"ok": True})[1]


def agent_spy(verdict="real", summary="x", action="无需处理"):
    calls = []

    def agent(task):
        calls.append(task)
        keys = [a["key"] for a in json.loads((task.cwd / "alerts.json").read_text())]
        return AgentResult(ok=True, backend="codex", attempts=[Attempt("codex", "ok")],
                           data={"incidents": [{"key": k, "verdict": verdict, "severity": "high", "summary": summary,
                                                "action": action} for k in keys]})
    agent.calls = calls
    return agent


def test_known_vpn_pattern_benign_by_code_no_agent_no_push(home):
    # Fails if: the registered ExpressVPN speed test still goes to the model / is pushed / is not recorded benign (monitor would send a recovery)
    state = enqueue(home, alerts_of(hits(0)))
    ag, s = agent_spy(), _spy()
    reps = TR.process(home, agent=ag, sender=s, run=fake_run, now=2000.0)
    assert ag.calls == [] and s.sent == []
    assert reps[0]["chain"] == "known-pattern" and reps[0]["verdicts"][0]["known"] == "ExpressVPN 测速"
    assert "我的电脑" in reps[0]["verdicts"][0]["summary"]
    dec = json.loads((home / "state" / "triage-decisions.json").read_text())
    assert all(v == {"verdict": "benign", "pushed": False, "at": 2000.0} for v in dec.values())
    s2 = _spy()                                    # no "recovered" even after an hour gone (it was never pushed)
    st = {"triage": {"enabled": True, "queue_dir": str(home / "state" / "triage-queue"),
                     "decisions_file": str(home / "state" / "triage-decisions.json")}}
    _, state = BN.dispatch([], state, st, 2000.0, s2)
    BN.dispatch([], state, st, 2000.0 + 3600, s2)
    assert s2.sent == []


@pytest.mark.parametrize("hs", [
    hits(0, client="10.0.1.140"),                                           # another device contacting the same ranges
    hits(0, port=443),                                                         # same device, different port
    [dict(h, cidr="1.10.16.0/20", target_ip="1.10.16.5") for h in hits(0, n=1)] + hits(1),   # plus a range outside the registration
])
def test_known_pattern_is_narrow(home, hs):
    # Fails if: the registration becomes a global range exemption / ignores the port / lets the whole alert pass when one target is in a registered range
    enqueue(home, alerts_of(hs))
    ag, s = agent_spy(), _spy()
    TR.process(home, agent=ag, sender=s, run=fake_run, now=2000.0)
    assert len(ag.calls) == 1 and len(s.sent) == 1


def test_known_pattern_needs_mac(home):
    # Fails if: with no MAC from the router table, the IP is guessed to be the PC and passed (the IP may belong to another device now)
    enqueue(home, alerts_of(hits(0)))
    ag = agent_spy()
    TR.process(home, agent=ag, sender=_spy(), run=lambda a, timeout=8: (1, "denied-command\n", ""), now=2000.0)
    assert len(ag.calls) == 1


def test_mixed_batch_known_dropped_rest_investigated(home):
    # Fails if: one known-pattern alert skips triage for the whole batch / the known one is pushed too
    enqueue(home, alerts_of(hits(0)) + alerts_of(hits(0, client="10.0.1.140", port=53)))
    ag, s = agent_spy(), _spy()
    reps = TR.process(home, agent=ag, sender=s, run=fake_run, now=2000.0)
    sent_keys = [a["alert"]["details"]["client_ip"] for a in json.loads((ag.calls[0].cwd / "alerts.json").read_text())]
    assert sent_keys == ["10.0.1.140"] and "(1)" in s.sent[0][0]
    assert sorted(v["verdict"] for v in reps[0]["verdicts"]) == ["benign", "real"]


# ---------------------------------------------------------------- push text

DROP_ALERT = {"level": "WARNING", "kind": KIND, "details": {"client_ip": PC, "port": 8900}}


def test_fix_text_port_direction_and_no_evidence_advice():
    # Fails if: "local port 8900" is pushed as-is (8900 is the remote port) / evidence-free "uninstall + antivirus" advice is pushed
    s = TR.fix_text("我的电脑本地端口 8900 向 DROP 段发包。", DROP_ALERT)
    assert "远端端口 8900" in s and "本地端口" not in s
    assert TR.fix_text("本地端口 51820 在用。", DROP_ALERT) == "本地端口 51820 在用。"     # not the alert port: unchanged
    a = TR.fix_text("请卸载可疑程序并全盘杀毒。", DROP_ALERT, is_action=True)
    assert a == TR.NO_EVIDENCE_FALLBACK
    a = TR.fix_text("断开该设备网络;卸载最近安装的软件并用杀毒软件扫描。", DROP_ALERT, is_action=True)
    assert "卸载" not in a and "杀毒" not in a and "断开该设备网络" in a
    ssh = {"kind": "ssh_success_outside_baseline", "details": {"port": 22}}
    assert TR.fix_text("本地端口 22,建议杀毒", ssh) == "本地端口 22,建议杀毒"           # non-router alerts: unchanged


def test_push_card_uses_fixed_text(home):
    # Fails if: the push card (same body for Lark and Bark) skips fix_text
    enqueue(home, alerts_of(hits(0, client="10.0.1.140")))
    s = _spy()
    TR.process(home, agent=agent_spy(summary="Sam iPhone 本地端口 8900 联系 DROP 段", action="卸载可疑 App 并杀毒"),
               sender=s, run=fake_run, now=2000.0)
    body = s.sent[0][1]
    assert "远端端口 8900" in body and "杀毒" not in body and "卸载" not in body


# ---------------------------------------------------------------- single-source-port sweep -> VPN speed-test hint

def _ct(n, sport=63780, port=8900, proto="udp"):
    return [{"ip": f"46.173.{i // 200}.{i % 200 + 1}", "port": port, "sport": sport if sport else 40000 + i,
             "proto": proto, "state": "UDP"} for i in range(n)]


def test_sweep_pattern_single_source_port():
    # Fails if: a single-source-port sweep to 200 data-centre IPs is not recognised / random source ports (scan-like) or too few targets are marked as a speed test
    sw = NO.sweep_patterns(_ct(208))
    assert sw == [{"proto": "udp", "port": 8900, "distinct_ips": 208, "src_ports": 1, "owners": [],
                   "owner_counts": [], "unresolved": 208}]
    assert NO.sweep_patterns(_ct(208, sport=None)) == []
    assert NO.sweep_patterns(_ct(10)) == []


def test_conntrack_parse_keeps_sport_and_proto():
    # Fails if: conntrack parsing drops source port / protocol, so the single-source-port criterion cannot be computed
    line = ("ipv4 2 udp 17 170 src=10.0.1.248 dst=46.173.253.37 sport=63780 dport=8900 "
            "src=46.173.253.37 dst=1.2.3.4 sport=8900 dport=63780 [ASSURED]")
    assert NO.peers_from_conntrack(line, PC) == [{"ip": "46.173.253.37", "port": 8900, "sport": 63780,
                                                  "proto": "udp", "state": "UDP"}]


def test_destinations_text_flags_sweep(home):
    # Fails if: the prompt lacks the computed "single-source-port sweep = VPN speed-test pattern" hint / the ownership of DROP-hit targets
    ev = home / "ev"
    ev.mkdir()
    ct = "\n".join(f"ipv4 2 udp 17 170 src={PC} dst=91.246.{i // 200}.{i % 200 + 1} sport=63780 dport=8900 "
                   f"src=91.246.{i // 200}.{i % 200 + 1} dst=1.2.3.4 sport=8900 dport=63780" for i in range(40))
    (ev / "router-conntrack.txt").write_text(ct)
    batch = {"incidents": [{"key": "k", "alert": alerts_of(hits(0))[0]}]}
    dest, text = TR.destinations(home, batch, ev, "10.0.1.0/24", lambda a, timeout=6: (1, "", ""), 1000.0,
                                 {PC: "我的电脑"})
    assert "⚑ 模式" in text and "UDP 8900" in text and "VPN" in text
    assert dest[PC]["sweeps"][0]["distinct_ips"] == 40 and "命中 DROP 网段的目标" in text
    assert "有回包(已建连)" in text and "状态 DROP" not in text      # state reflects the real connection status, not "DROP"


def test_models_down_known_entry_not_marked_pushed(home):
    # Fails if: when all models are down and alerts are pushed raw, the known-pattern one is also recorded as pushed -> a "recovered" push follows
    enqueue(home, alerts_of(hits(0)) + alerts_of(hits(0, client="10.0.1.140", port=53)))

    def down(task):
        return AgentResult(ok=False, attempts=[Attempt("codex", "rate_limited")])
    s = _spy()
    TR.process(home, agent=down, sender=s, run=fake_run, now=2000.0)
    dec = json.loads((home / "state" / "triage-decisions.json").read_text())
    assert len(s.sent) == 1 and sorted(v["pushed"] for v in dec.values()) == [False, True]


def test_replay_1113_triage_unregistered_at_most_two(home):
    # Fails if: without the registration, the replay pushes more than twice -- an uncertain (passive) push gets a
    # "recovered" follow-up, or the same event is re-investigated / re-pushed whenever targets change
    cfg = json.loads((home / "config.json").read_text())
    cfg["triage"]["known_device_patterns"] = []
    (home / "config.json").write_text(json.dumps(cfg))
    st = {"triage": {"enabled": True, "queue_dir": str(home / "state" / "triage-queue"),
                     "decisions_file": str(home / "state" / "triage-decisions.json")}, "reminder_seconds": 21600}
    s, ag = _spy(), agent_spy(verdict="uncertain")
    state, t, i = {}, ts("04:00"), 0
    present = {ts(x) for x in PRESENT}
    while t <= ts("20:30"):
        _, state = BN.dispatch(alerts_of(hits(i)) if t in present else [], state, st, t, s)
        TR.process(home, agent=ag, reviewer=lambda task, chain=None: ag(task), sender=s, run=fake_run, now=t)
        t += 300
        i += 1
    assert len(s.sent) == 2 and all("恢复" not in x[0] for x in s.sent), [x[0] for x in s.sent]


def test_known_device_new_drop_range_retriaged_without_waiting(home):
    # Fails if: with ranges out of the event key, an unregistered DROP range on the registered device + port waits for the 6-hour reminder before triage
    st = {"triage": {"enabled": True, "queue_dir": str(home / "state" / "triage-queue"),
                     "decisions_file": str(home / "state" / "triage-decisions.json")}, "reminder_seconds": 21600}
    ag, s = agent_spy(), _spy()
    _, state = BN.dispatch(alerts_of(hits(0)), {}, st, 1000.0, s)
    TR.process(home, agent=ag, sender=s, run=fake_run, now=1000.0)
    _, state = BN.dispatch(alerts_of(hits(1)), state, st, 1600.0, s)            # same six ranges: not re-queued
    assert not list((home / "state" / "triage-queue").glob("*.json"))
    extra = [dict(h, cidr="1.10.16.0/20", target_ip="1.10.16.5") for h in hits(2, n=1)]
    _, state = BN.dispatch(alerts_of(hits(2) + extra), state, st, 2200.0, s)   # extra unregistered range: re-queued immediately
    TR.process(home, agent=ag, sender=s, run=fake_run, now=2200.0)
    assert len(ag.calls) == 1 and len(s.sent) == 1


def test_match_keeps_each_port_for_same_target():
    # Fails if: match dedup ignores the port, merging 443 on the same target into 8900 -> passed by the 8900 registration after aggregation
    import ipaddress
    nets = [(ipaddress.ip_network("46.173.240.0/20"), "SBL1")]
    peers = [{"client_ip": PC, "target_ip": "46.173.253.37", "port": p, "state": "ESTABLISHED"} for p in (8900, 443)]
    got = TF.match(peers, nets)
    assert sorted(h["port"] for h in got) == [443, 8900]
    assert sorted(a["details"]["port"] for a in alerts_of(got)) == [443, 8900]


def test_merged_legacy_decision_keeps_active_level(home):
    # Fails if: merging writes level=null for legacy decisions without level -> the recovery notice for a real-risk push is swallowed
    enqueue(home, alerts_of(hits(0, client="10.0.1.140")))
    TR.process(home, agent=agent_spy(), sender=_spy(), run=fake_run, now=2000.0)
    dfile = home / "state" / "triage-decisions.json"
    dec = json.loads(dfile.read_text())
    dfile.write_text(json.dumps({k: {"verdict": "real", "pushed": True, "at": 2000.0} for k in dec}))   # legacy format
    enqueue(home, alerts_of(hits(1, client="10.0.1.140")), now=3000.0)
    s = _spy()
    TR.process(home, agent=agent_spy(), sender=s, run=fake_run, now=3000.0)
    assert s.sent == []                                                     # same pattern within 6 hours: merged, not pushed
    assert all(v["level"] == "active" for v in json.loads(dfile.read_text()).values())


def test_new_drop_range_not_merged_into_earlier_push(home):
    # Fails if: a new DROP range on the same device + port (pattern changed) is merged away for 6 hours because the triage merge signature ignores ranges
    st = {"triage": {"enabled": True, "queue_dir": str(home / "state" / "triage-queue"),
                     "decisions_file": str(home / "state" / "triage-decisions.json")}, "reminder_seconds": 21600}
    other = "10.0.1.140"
    ag, s = agent_spy(), _spy()
    _, state = BN.dispatch(alerts_of(hits(0, client=other)), {}, st, 1000.0, s)
    TR.process(home, agent=ag, sender=s, run=fake_run, now=1000.0)
    extra = [dict(h, cidr="1.10.16.0/20", target_ip="1.10.16.5") for h in hits(2, client=other, n=1)]
    BN.dispatch(alerts_of(hits(1, client=other) + extra), state, st, 1600.0, s)
    TR.process(home, agent=ag, sender=s, run=fake_run, now=1600.0)
    assert len(s.sent) == 2


def test_direct_push_failure_keeps_new_range_pending():
    # Fails if: in direct-push mode a new DROP range is marked seen before the push succeeds, so a failed push is never retried
    st = {"review_consecutive_checks": 2, "reminder_seconds": 21600}
    s = _spy()
    _, state = BN.dispatch(alerts_of(hits(0)), {}, st, 1000.0, s)
    extra = [dict(h, cidr="1.10.16.0/20", target_ip="1.10.16.5") for h in hits(2, n=1)]
    _, state = BN.dispatch(alerts_of(hits(1) + extra), state, st, 1300.0, lambda *a: {"ok": False})
    BN.dispatch(alerts_of(hits(2) + extra), state, st, 1600.0, s)
    assert len(s.sent) == 2


def test_active_level_sticks_when_later_uncertain(home):
    # Fails if: pushed as real, later re-judged uncertain and pushed passive -> level overwritten to passive and the recovery notice lost
    other = "10.0.1.140"
    st = {"triage": {"enabled": True, "queue_dir": str(home / "state" / "triage-queue"),
                     "decisions_file": str(home / "state" / "triage-decisions.json")}, "reminder_seconds": 21600}
    _, state = BN.dispatch(alerts_of(hits(0, client=other)), {}, st, 1000.0, _spy())
    TR.process(home, agent=agent_spy("real"), sender=_spy(), run=fake_run, now=1000.0)
    _, state = BN.dispatch(alerts_of(hits(1, client=other)), state, st, 1000.0 + 21600, _spy())   # re-checked at the 6h reminder
    TR.process(home, agent=agent_spy("uncertain"), reviewer=lambda t, chain=None: agent_spy("uncertain")(t),
               sender=_spy(), run=fake_run, now=1000.0 + 21600)
    s = _spy()
    _, state = BN.dispatch([], state, st, 1000.0 + 21900, s)
    BN.dispatch([], state, st, 1000.0 + 21900 + 3600, s)
    assert len(s.sent) == 1 and "恢复" in s.sent[0][0]


# ---------------------------------------------------------------- known-pattern narrowing: protocol / sweep / device identity

def test_aggregate_splits_proto_and_counts_source_ports():
    # Fails if: UDP and TCP on the same port merge (a single TCP flow passed by the UDP sweep registration) / proto missing / source-port count wrong
    al = alerts_of(hits(0) + hits(1, n=1, proto="tcp", sport=51000))
    by = {a["details"]["proto"]: a["details"] for a in al}
    assert set(by) == {"udp", "tcp"}
    assert by["udp"]["source_ports"] == 1 and by["udp"]["distinct_targets"] == 17
    assert by["tcp"]["source_ports"] == 1 and by["tcp"]["distinct_targets"] == 1
    assert alerts_of(hits(0, sport=None))[0]["details"]["source_ports"] == 17
    assert BN.incident_key(al[0]) != BN.incident_key(al[1])          # two distinct events; must not overwrite each other in visible


def test_aggregate_partial_missing_sport_counts_as_unknown():
    # Fails if: when some hits in a group lack sport, only the known ones are counted -> 1 source port + 17 targets
    # satisfies the PC's sweep registration and is passed in code; it must be 0 (undecidable) and go to the model.
    # All-known / all-missing cases are unchanged.
    sweep = {"max_source_ports": 2, "min_targets": 8}
    hs = hits(0)
    for h in hs[:15]:
        h["sport"] = None
    hs[16].pop("sport")                                              # key absent entirely (legacy format) also counts as missing
    d = alerts_of(hs)[0]["details"]
    assert d["source_ports"] == 0 and d["distinct_targets"] == 17
    assert TR._is_sweep(d, sweep) is False
    one = hits(0)
    one[3]["sport"] = None                                           # even one missing is enough
    assert alerts_of(one)[0]["details"]["source_ports"] == 0
    nokey = hits(0)
    nokey[5].pop("sport")                                            # only one lacks the key entirely
    assert alerts_of(nokey)[0]["details"]["source_ports"] == 0
    assert alerts_of([dict(h, sport=None) for h in hits(0)])[0]["details"]["source_ports"] == 0
    full = alerts_of(hits(0))[0]["details"]
    assert full["source_ports"] == 1 and TR._is_sweep(full, sweep) is True


def test_old_hits_without_proto_keep_old_key():
    # Fails if: event keys for legacy data (no proto) change -> after deploy all old events "recover" and are re-pushed as new
    old = [{k: v for k, v in h.items() if k not in ("proto", "sport")} for h in hits(0)]
    d = alerts_of(old)[0]["details"]
    assert "proto" not in d
    want = BN.hashlib.sha256(BN.json.dumps([KIND, {"client_ip": PC, "port": 8900}], sort_keys=True)
                             .encode()).hexdigest()[:24]
    assert BN.incident_key(alerts_of(old)[0]) == want


def test_conntrack_peers_carry_proto_and_sport():
    # Fails if: router outbound flows lack protocol / local source port (the registration cannot recognise a UDP single-source sweep)
    RM = _load("router_monitor")
    line = (f"ipv4 2 udp 17 170 src={PC} dst=46.173.253.37 sport=63780 dport=8900 "
            "src=46.173.253.37 dst=1.2.3.4 sport=8900 dport=63780 [ASSURED]")
    peers = RM.parse_conntrack(line)["_outbound_peers"]
    assert peers == [{"client_ip": PC, "target_ip": "46.173.253.37", "port": 8900, "state": "UDP",
                      "proto": "udp", "sport": 63780}]


@pytest.mark.parametrize("hs", [
    hits(0, n=1, proto="tcp", sport=51000),                    # same device, single TCP 8900 flow to a registered range
    hits(0, proto="tcp"),                                      # a TCP sweep is not the registered UDP speed test either
    hits(0, n=3),                                              # UDP but only 3 targets: not a sweep
    hits(0, sport=None),                                       # one source port per target: not a single-source sweep
    [{k: v for k, v in h.items() if k != "sport"} for h in hits(0)],     # source port unreadable: sweep undecidable
    [{k: v for k, v in h.items() if k not in ("proto", "sport")} for h in hits(0)],   # legacy data: protocol undecidable
])
def test_known_pattern_needs_proto_and_sweep(home, hs):
    # Fails if: known patterns ignore protocol / sweep shape, so a single TCP 8900 flow or a few connections are judged benign without triage
    enqueue(home, alerts_of(hs))
    ag, s = agent_spy(), _spy()
    TR.process(home, agent=ag, sender=s, run=fake_run, now=2000.0)
    assert len(ag.calls) == 1 and len(s.sent) == 1


def test_known_pattern_bad_sweep_config_not_benign():
    # Fails if: a mistyped sweep in the registration is treated as "no sweep required" and passed
    al = alerts_of(hits(0))[0]
    table = {PC: {"mac": MAC}}
    assert TR.known_pattern(al, table, [PATTERN]) == PATTERN
    assert TR.known_pattern(al, table, [dict(PATTERN, sweep="yes")]) is None
    assert TR.known_pattern(al, table, [dict(PATTERN, sweep={"min_targets": "x"})]) is None


def test_known_pattern_alert_mac_must_match_table():
    # Fails if: the device at detection time (client_mac in the alert) differs from the live table but is still passed (IP moved to another device)
    al = alerts_of(hits(0))[0]
    table = {PC: {"mac": MAC}}
    other = json.loads(json.dumps(al))
    other["details"]["client_mac"] = "AA:BB:CC:DD:EE:99"
    assert TR.known_pattern(other, table, [PATTERN]) is None
    same = json.loads(json.dumps(al))
    same["details"]["client_mac"] = MAC.lower()
    assert TR.known_pattern(same, table, [PATTERN]) == PATTERN
    unknown = json.loads(json.dumps(al))
    unknown["details"]["client_mac"] = None
    assert TR.known_pattern(unknown, table, [PATTERN]) is None


def test_annotate_macs_from_device_table():
    # Fails if: dispatched alerts with client_ip get no MAC / unknown ones are not recorded as None / INFO also reads the device table
    al = alerts_of(hits(0)) + alerts_of(hits(0, client="10.0.1.77", port=443)) + alerts_of(
        hits(0, client="10.0.1.88", state="SYN_SENT"))
    BN.annotate_macs(al, {PC: {"mac": MAC.lower()}})
    assert al[0]["details"]["client_mac"] == MAC
    assert al[1]["details"]["client_mac"] is None
    assert "client_mac" not in al[2]["details"]                       # INFO is not dispatched, not annotated


def _tq(tmp_path):
    return {"triage": {"enabled": True, "queue_dir": str(tmp_path / "q"),
                       "decisions_file": str(tmp_path / "d.json")}, "reminder_seconds": 21600}


def _with_mac(hs, mac):
    al = alerts_of(hs)
    BN.annotate_macs(al, {PC: {"mac": mac}} if mac else {})
    return al


def test_dhcp_reassigned_ip_is_new_incident(tmp_path):
    # Fails if: after DHCP gives the IP to another device, the new device inherits notified / pattern_seen and is not investigated for 6 hours
    st, send = _tq(tmp_path), _spy()
    _, state = BN.dispatch(_with_mac(hits(0), MAC), {}, st, ts("04:15"), send)
    _, state = BN.dispatch(_with_mac(hits(1), MAC), state, st, ts("04:20"), send)
    assert len(list((tmp_path / "q").glob("*.json"))) == 1           # same device: not re-queued
    _, state = BN.dispatch(_with_mac(hits(2), "AA:BB:CC:DD:EE:99"), state, st, ts("04:25"), send)
    assert len(list((tmp_path / "q").glob("*.json"))) == 2           # different device: investigated again immediately
    (e,) = state["incidents"].values()
    assert e["mac"] == "AA:BB:CC:DD:EE:99" and e["mac_changed_from"] == MAC
    _, state = BN.dispatch(_with_mac(hits(3), None), state, st, ts("04:30"), send)
    assert len(list((tmp_path / "q").glob("*.json"))) == 3           # known -> unknown: also treated as a device change
    _, state = BN.dispatch(_with_mac(hits(4), None), state, st, ts("04:35"), send)
    assert len(list((tmp_path / "q").glob("*.json"))) == 3           # unknown throughout: not re-queued repeatedly
    _, state = BN.dispatch(_with_mac(hits(5), MAC), state, st, ts("04:40"), send)
    _, state = BN.dispatch(alerts_of(hits(6)), state, st, ts("04:45"), send)
    assert len(list((tmp_path / "q").glob("*.json"))) == 5           # MAC recorded before, now missing: also treated as changed


def test_old_state_without_mac_not_reset(tmp_path):
    # Fails if: after deploy, legacy state (no mac) seeing a MAC for the first time re-pushes everything as new
    st, send = _tq(tmp_path), _spy()
    _, state = BN.dispatch(alerts_of(hits(0)), {}, st, ts("04:15"), send)
    assert "mac" not in next(iter(state["incidents"].values()))
    _, state = BN.dispatch(_with_mac(hits(1), MAC), state, st, ts("04:20"), send)
    assert len(list((tmp_path / "q").glob("*.json"))) == 1
    assert next(iter(state["incidents"].values()))["mac"] == MAC


def test_monitor_marks_devices_before_dispatch(home):
    # Fails if: monitor does not read the device table before dispatch / ssh-es the router with nothing to dispatch
    MON = _load("monitor")
    calls = []

    def run(args, timeout=8):
        calls.append(args)
        return fake_run(args, timeout)
    cfg = json.loads((home / "config.json").read_text())
    al = alerts_of(hits(0))
    MON.mark_devices(al, home, cfg, run, 2000.0)
    assert al[0]["details"]["client_mac"] == MAC and len(calls) == 1
    MON.mark_devices(alerts_of(hits(0, state="SYN_SENT")), home, cfg, run, 2000.0)
    assert len(calls) == 1


def test_known_pattern_refuses_stale_device_table():
    # Fails if: with the router unreadable and a stale table in use, the stale MAC still passes (DHCP may have moved the IP; monitor's MAC came from the same stale table)
    al = alerts_of(hits(0))[0]
    al["details"]["client_mac"] = MAC
    assert TR.known_pattern(al, {PC: {"mac": MAC}}, [PATTERN]) == PATTERN
    assert TR.known_pattern(al, {PC: {"mac": MAC, "stale_h": 2}}, [PATTERN]) is None


def test_shape_change_requeues_same_key(tmp_path):
    # Fails if: a registered UDP sweep turning into a few connections / many source ports keeps the same key and ranges and is not re-investigated for 6 hours
    st, send = _tq(tmp_path), _spy()
    def q():
        return len(list((tmp_path / "q").glob("*.json")))
    _, state = BN.dispatch(alerts_of(hits(0)), {}, st, ts("04:15"), send)
    _, state = BN.dispatch(alerts_of(hits(1)), state, st, ts("04:20"), send)
    assert q() == 1                                                    # shape unchanged: not re-queued
    few = [h for h in hits(2) if h["cidr"] == DROP_CIDRS[0]]           # same ranges, only a few targets left
    _, state = BN.dispatch(alerts_of(few), state, st, ts("04:25"), send)
    assert q() == 2
    _, state = BN.dispatch(alerts_of(hits(3, sport=None)), state, st, ts("04:30"), send)
    assert q() == 3                                                    # becomes multi-source-port
    _, state = BN.dispatch(alerts_of(hits(4)), state, st, ts("04:35"), send)
    assert q() == 3                                                    # back to a seen shape: not re-queued


def test_legacy_state_without_shape_not_requeued(tmp_path):
    # Fails if: events pushed before deploy (legacy state without shape_seen) are re-queued the first time they carry a shape
    st, send = _tq(tmp_path), _spy()
    _, state = BN.dispatch(alerts_of(hits(0, n=6)), {}, st, ts("04:15"), send)     # six ranges, few targets
    (e,) = state["incidents"].values()
    e.pop("shape_seen")                                                # simulate state written by the old code
    _, state = BN.dispatch(alerts_of(hits(1)), state, st, ts("04:20"), send)
    assert len(list((tmp_path / "q").glob("*.json"))) == 1
    assert next(iter(state["incidents"].values()))["shape_seen"] == ["udp|sp1|many"]


def test_shape_seen_compares_combinations(tmp_path):
    # Fails if: shapes are unioned per dimension, so after sp1|many and spN|few, sp1|few counts as seen and is not re-investigated
    st, send = _tq(tmp_path), _spy()
    def q():
        return len(list((tmp_path / "q").glob("*.json")))
    def full(b, **kw):
        return hits(b, **kw)

    def few(b, **kw):                                                  # six ranges, few targets
        return hits(b, n=6, **kw)
    _, state = BN.dispatch(alerts_of(full(0)), {}, st, ts("04:15"), send)
    _, state = BN.dispatch(alerts_of(few(1, sport=None)), state, st, ts("04:20"), send)
    assert q() == 2
    _, state = BN.dispatch(alerts_of(few(2)), state, st, ts("04:25"), send)
    assert q() == 3


def test_deploy_migrates_legacy_key_no_requeue_no_recovery(tmp_path):
    # Fails if: events tracked before deploy (legacy key without proto) are re-queued as new under the new key / the old key pushes "recovered" an hour later
    st, send = _tq(tmp_path), _spy()
    old = [{k: v for k, v in h.items() if k not in ("proto", "sport")} for h in hits(0)]
    _, state = BN.dispatch(alerts_of(old), {}, st, ts("04:15"), send)
    (legacy,) = state["incidents"]
    state["incidents"][legacy].pop("shape_seen")                       # state written by the old code has no shape
    for i, t in enumerate(["04:20", "04:25", "05:30", "06:00"]):
        _, state = BN.dispatch(alerts_of(hits(i + 1)), state, st, ts(t), send)
    assert len(list((tmp_path / "q").glob("*.json"))) == 1 and send.sent == []
    (new,) = state["incidents"]
    assert new != legacy and state["incidents"][new]["migrated_from"] == legacy


def test_merge_signature_includes_shape():
    # Fails if: a shape change (sweep -> few) keeps the push merge signature, so a real risk in the new shape is merged away for 6 hours
    a, b = alerts_of(hits(0))[0], alerts_of(hits(1, n=6))[0]
    b["details"]["cidrs"] = a["details"]["cidrs"]
    assert TR.merge_signature(a, "real", "10.0.1.0/24", {}) != TR.merge_signature(b, "real", "10.0.1.0/24", {})
    assert TR.merge_signature(a, "real", "10.0.1.0/24", {}) == TR.merge_signature(
        alerts_of(hits(2))[0], "real", "10.0.1.0/24", {})


@pytest.mark.parametrize("bad", [{"sweep": False}, {"sweep": {}}, {"sweep": []}, {"proto": ""}, {"proto": None}])
def test_known_pattern_falsy_config_fails_closed(bad):
    # Fails if: a registration with empty / false sweep or proto is treated as "not required" and passed
    al = alerts_of(hits(0))[0]
    assert TR.known_pattern(al, {PC: {"mac": MAC}}, [dict(PATTERN, **bad)]) is None
