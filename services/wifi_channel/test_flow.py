# -*- coding: utf-8 -*-
"""wifi-channel graph + scan completeness / median / revert after switch.
One routing test per conditional edge + FG.trace of every path, missing_edges == []; flow diagram checked against the design doc. ssh / push are all fake (network sealed)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("wifi_watch_flow", HERE / "watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)
FG = W._fg()
DOC = HERE.parent.parent / "docs/design/wifi-channel-flow.md"
CFG = {**json.loads((HERE / "config.json").read_text()), "settle_s": 0, "scan_wait_s": 0}
NOW = 1_800_000_000.0 + 4 * 3600   # around noon, avoiding the day boundary

CHANIM_HEAD = "chanspec tx inbss obss nocat nopkt doze txop goodtx badtx glitch badplcp knoise idle timestamp\n"


def chanim(ch: int, obss=51, idle=4) -> str:
    return CHANIM_HEAD + f"{hex(0x1000 + ch)} 4 2 {obss} 1 3 0 60 20 5 310 2 -90 {idle} 1234\n"


def scan_text(aps) -> str:
    """aps = [(ssid, channel, rssi)] -> `wl scanresults` text."""
    return "".join(f'SSID: "{s}"\nMode: Managed\tRSSI: {r} dBm\tSNR: 0 dB\tnoise: -90 dBm\tChannel: {c}\n'
                   f"BSSID: 11:22:33:44:{i // 256:02x}:{i % 256:02x}\tCapability: ESS\n" for i, (s, c, r) in enumerate(aps))


def parsed(aps):
    return W.parse_scan(scan_text(aps))


# shape of one real scanresults round: 14 neighbours, 1 / 6 / 11 all present (RSSI simplified)
REAL = [("n1a", 1, -70), ("n1b", 1, -75), ("n1c", 1, -80), ("n2", 2, -85),
        ("n6a", 6, -55), ("n6b", 6, -60), ("n6c", 6, -65), ("n6d", 6, -70), ("n6e", 6, -75),
        ("n11a", 11, -80), ("n11b", 11, -82), ("n11c", 11, -84), ("n11d", 11, -86), ("n11e", 11, -88),
        ("sam", 6, -30)]
HIDDEN = ("", 11, -19)                     # a strong hidden AP on ch11 that comes and goes


class Router:
    """Main router + two nodes; scanresults returns scans in turn (repeats the last one); after nvram set all three follow."""

    def __init__(self, ch=1, scans=(REAL,), obss=51, idle=4, follow=True, readable=True):
        self.ch, self.scans, self.obss, self.idle, self.follow, self.readable = ch, list(scans), obss, idle, follow, readable
        self.node_ch = ch                                  # follow=False: nodes stay on the old channel (read-back mismatch)
        self.cmds: list[str] = []
        self.n_scan = 0

    def __call__(self, ip, cmd, timeout=20):
        self.cmds.append(f"{ip} {cmd}")
        if not self.readable:
            return 255, ""
        if "scanresults" in cmd:
            aps = self.scans[min(self.n_scan, len(self.scans) - 1)]
            self.n_scan += 1
            return 0, scan_text(aps)
        if "chanim_stats" in cmd:
            ch = self.ch if (self.follow or ip == "10.0.1.1") else self.node_ch
            return 0, chanim(ch, self.obss, self.idle) + "==A\nassoclist AA:BB:CC:DD:EE:01\n==C\n" + str(ch) + "\n"
        if "brctl" in cmd:
            return 1, "denied-command"
        if "nvram set" in cmd:
            self.ch = int(W.re.search(r"wl0_chanspec=(\d+)", cmd).group(1))
        return 0, ""

    def writes(self):
        return [c for c in self.cmds if "nvram set" in c]


def seed(d, ch=1, at=NOW, n=4, obss=51, idle=4):
    for i in range(n):
        W.append_metrics(d, at - 60 * (n - i), [{"label": "router", "ok": True, "channel": ch, "idle": idle, "obss": obss}])


def flow(tmp_path, router, cfg=None, now=NOW, dry_run=False, lines=None):
    pushes: list = []
    app = W.build_flow(cfg={**CFG, **(cfg or {})}, run=router, push=lambda t, b, r: pushes.append((t, b, r)) or "succeeded",
                       d=tmp_path, now=now, dry_run=dry_run, sleep=lambda s: None,
                       out=(lines.append if lines is not None else (lambda *a: None)))
    return app, pushes


def go(tmp_path, router, **kw):
    app, pushes = flow(tmp_path, router, **kw)
    final, path = FG.trace(app, {})
    return final["result"], pushes, path


# ---------------- ① scan completeness gate ----------------

def test_replay_1214_empty_scan_does_not_switch(tmp_path):
    # Replay: ch1 congested 5/3, scanresults empty, the old code scored {1:12.24, 6:0, 11:0} -> wrong 1→6 switch.
    # Red if: scan_problem's AP minimum removed (or scan_check doesn't block) -> goes on to score and write wl0_chanspec=6
    seed(tmp_path, ch=1, obss=24)                          # history_weight 0.5 × obss 24 ≈ 12 = that 12.24 on ch1
    r = Router(ch=1, scans=([],))
    res, pushes, path = go(tmp_path, r)
    assert res["action"] == "skipped" and res["why"] == "scan_invalid"
    assert not r.writes() and not pushes and "score" not in path
    assert r.n_scan == CFG["scan_rounds"]                  # still scans 3 times, stops only if all empty


def test_partial_scan_missing_region_seen_recently_is_invalid():
    # Red if: the "a candidate has 0 APs within ±4 but had some recently" rule removed -> an incomplete scan (only around ch6) accepted as valid
    only6 = [a for a in REAL if 3 <= a[1] <= 8]
    seen = [{"ts": NOW - 600, "n": {"1": 4, "6": 6, "11": 5}}]
    why = W.scan_problem(parsed(only6), seen, CFG)
    assert "ch1/11" in why and "incomplete" in why
    assert W.scan_problem(parsed(only6), [], CFG) == ""    # no recent reference -> don't call it incomplete out of nothing
    assert W.scan_problem(parsed(REAL), seen, CFG) == ""
    assert "minimum" in W.scan_problem(parsed(REAL[:4]), seen, CFG)


def test_seen_older_than_window_is_forgotten():
    # Red if: recent_seen doesn't expire by scan_seen_h -> after neighbours really go away it is judged incomplete forever, never switching
    st = {"scan_seen": [{"ts": NOW - CFG["scan_seen_h"] * 3600 - 1, "n": {"1": 3}}, {"ts": NOW - 60, "n": {"6": 2}}]}
    assert W.recent_seen(st, CFG, NOW) == [{"ts": NOW - 60, "n": {"6": 2}}]


def test_scan_seen_only_records_valid_scans_and_persists(tmp_path):
    # Red if: invalid scans enter scan_seen (incomplete ones would wash out "seen recently") or valid ones are not persisted (no reference next round)
    seed(tmp_path, ch=6)
    r = Router(ch=6, scans=(REAL, [], REAL))
    go(tmp_path, r)
    seen = W.load_state(tmp_path)["scan_seen"]
    assert len(seen) == 2 and all(e["n"] == {"1": 4, "6": 6, "11": 5} for e in seen)


def test_partial_round_after_good_round_stops(tmp_path):
    # last round's valid scan is in state.json, this round all three are incomplete (only around ch6) -> stop; red if: scan_seen doesn't span rounds
    seed(tmp_path, ch=6)
    W.save_state(tmp_path, {"scan_seen": [{"ts": NOW - 300, "n": {"1": 4, "6": 5, "11": 5}}]})
    only6 = [a for a in REAL if 3 <= a[1] <= 8] + [("x1", 6, -90), ("x2", 6, -92)]
    r = Router(ch=6, scans=(only6,))
    res, _, _ = go(tmp_path, r)
    assert res["why"] == "scan_invalid" and all("incomplete" in b for b in res["bad"]) and not r.writes()


def test_one_bad_of_three_stops_round(tmp_path):
    # one empty scan out of three also skips scoring: with 2 left the median = mean / min / max, a one-off strong AP inflates it or the most incomplete one decides
    # Red if: scan_min_valid in config changed back to 2
    seed(tmp_path, ch=6)
    r = Router(ch=6, scans=(REAL, [], REAL))
    res, _, path = go(tmp_path, r)
    assert "score" not in path and res["why"] == "scan_invalid" and not r.writes()
    assert CFG["scan_min_valid"] == CFG["scan_rounds"]


# ---------------- ② scan 3 times, take the median ----------------

def test_hidden_strong_ap_in_one_of_three_scans_is_ignored(tmp_path):
    # Red if: median_scores changed to mean / first only / max -> a strong hidden AP pushes ch11's score into the millions
    seed(tmp_path, ch=6)
    base = W.median_scores([parsed(REAL)], [], CFG)
    r = Router(ch=6, scans=(REAL, REAL + [HIDDEN], REAL))
    lines: list = []
    app, _ = flow(tmp_path, r, dry_run=True, lines=lines)
    final, _ = FG.trace(app, {})
    assert final["scores"][11] == base[11] + CFG["history_weight"] * 0    # no ch11 sample in history
    assert r.n_scan == 3
    assert W.median_scores([parsed(REAL), parsed(REAL + [HIDDEN]), parsed(REAL + [HIDDEN])], [], CFG)[11] > 1e6   # present in two of three -> counts as real


# ---------------- ③ revert after switching ----------------

def bad_switch_state(d, *, mins=30, frm=1, to=6, revert=False, switches=None):
    ts = NOW - mins * 60
    W.save_state(d, {"last_switch_ts": ts, "switches": switches if switches is not None else [ts],
                     "last_auto": {"ts": ts, "from": frm, "to": to, "revert": revert}})
    seed(d, ch=to)                                         # still congested after switching (≥ min_hits)


WORSE6 = [a for a in REAL if a[1] != 6] + [("w6a", 6, -40), ("w6b", 6, -45), ("w6c", 6, -50)]   # ch6 worse than ch1


def test_revert_to_original_when_new_channel_not_better(tmp_path):
    # Red if: revert_target removed / revert also subject to min_gap_h -> stuck on the worse 6 (for hours)
    bad_switch_state(tmp_path)
    r = Router(ch=6, scans=(WORSE6,))
    res, pushes, _ = go(tmp_path, r)
    assert res["action"] == "switched" and res["to"] == 1 and "wl0_chanspec=1" in r.writes()[0]
    st = W.load_state(tmp_path)
    assert st["last_auto"]["revert"] is True and len(st["switches"]) == 2      # counts toward the daily cap
    assert "回原信道" in pushes[0][1]


def test_revert_only_once(tmp_path):
    # Red if: a revert can itself be reverted (revert mark ignored) -> bouncing 1↔6
    bad_switch_state(tmp_path, frm=6, to=1, revert=True)
    r = Router(ch=1, scans=([a for a in REAL if a[1] != 1] + [("w1", 1, -40), ("w1b", 1, -45)],))
    res, _, _ = go(tmp_path, r)
    assert not r.writes() and "less than" in res["limited"]


def test_no_revert_after_window_or_when_new_channel_better(tmp_path):
    # Red if: revert_window_min ignored, or reverts even when the new channel is better
    sc = {1: 100.0, 6: 500.0, 11: 900.0}
    st = {"last_auto": {"ts": NOW - 61 * 60, "from": 1, "to": 6, "revert": False}}
    assert W.revert_target(st, sc, 6, NOW, CFG) == (None, "")
    st["last_auto"]["ts"] = NOW - 30 * 60
    assert W.revert_target(st, sc, 6, NOW, CFG)[0] == 1
    assert W.revert_target(st, {**sc, 6: 50.0}, 6, NOW, CFG) == (None, "")
    assert W.revert_target(st, sc, 11, NOW, CFG) == (None, "")             # the current channel is no longer the one switched to
    assert W.revert_target({}, sc, 6, NOW, CFG) == (None, "")
    # a tie / old channel only slightly better (< min_improve_abs) doesn't revert: without evidence don't use up the daily cap
    assert W.revert_target(st, {1: 0.0, 6: 0.0, 11: 0.0}, 6, NOW, CFG) == (None, "")
    assert W.revert_target(st, {1: 100.0, 6: 104.0, 11: 0.0}, 6, NOW, CFG) == (None, "")


def test_revert_still_bound_by_daily_max(tmp_path):
    # revert ignores the minimum gap but obeys the daily cap; red if: revert drops the daily cap too
    ts = NOW - 30 * 60
    assert W.rate_limit({"last_switch_ts": ts, "switches": [ts]}, CFG, NOW, revert=True) == ""
    assert "daily cap" in W.rate_limit({"last_switch_ts": ts, "switches": [ts - 60, ts]}, CFG, NOW, revert=True)
    assert "less than" in W.rate_limit({"last_switch_ts": ts, "switches": [ts]}, CFG, NOW)


# ---------------- ④ persist all chanim columns ----------------

def test_metrics_store_all_chanim_columns(tmp_path):
    # Red if: CHANIM_COLS lacks a column / collect_host drops one -> no nocat / nopkt in metrics, noise can't be told apart
    go(tmp_path, Router(ch=6, obss=5, idle=80))
    rec = W.load_metrics(tmp_path, NOW, 0)[0]["hosts"][0]
    assert {k: rec[k] for k in ("tx", "inbss", "nocat", "nopkt", "badplcp", "knoise")} == \
        {"tx": 4, "inbss": 2, "nocat": 1, "nopkt": 3, "badplcp": 2, "knoise": -90}


# ---------------- graph: each conditional edge + every path + doc check ----------------

def app_for(tmp_path, **kw):
    return flow(tmp_path, Router(), **kw)[0]


def test_route_load(tmp_path):
    # Red if: a pending change skips the catch-up read-back (router would be rewritten), or dry-run does it too
    app = app_for(tmp_path)
    assert FG.route(app, "load", {"st": {"pending": {"to": 6}}}) == "recover"
    assert FG.route(app, "load", {"st": {}}) == "collect"
    assert FG.route(app_for(tmp_path, dry_run=True), "load", {"st": {"pending": {"to": 6}}}) == "collect"


def test_route_nodes(tmp_path):
    app = app_for(tmp_path)
    assert FG.route(app, "nodes", {"router_ok": True}) == "congestion"
    assert FG.route(app, "nodes", {"router_ok": False}) == FG.END


def test_route_congestion(tmp_path):
    # Red if: scans before reaching min_hits (wasted off-channel scan), or dry-run doesn't scan
    # Red if: scans while rate limited (main router leaves the channel 3 times for nothing)
    app = app_for(tmp_path)
    assert FG.route(app, "congestion", {"hits": CFG["min_hits"], "limited": ""}) == "scan"
    assert FG.route(app, "congestion", {"hits": CFG["min_hits"] - 1, "limited": ""}) == FG.END
    assert FG.route(app, "congestion", {"hits": CFG["min_hits"], "limited": "less than 6h since last switch"}) == FG.END
    assert FG.route(app_for(tmp_path, dry_run=True), "congestion", {"hits": 0, "limited": "x"}) == "scan"


def test_route_scan_check(tmp_path):
    app = app_for(tmp_path)
    assert FG.route(app, "scan_check", {"valid": [REAL] * CFG["scan_min_valid"]}) == "score"
    assert FG.route(app, "scan_check", {"valid": [REAL] * (CFG["scan_min_valid"] - 1)}) == FG.END


def test_route_limit(tmp_path):
    # Red if: writes when rate limited / no target / dry-run, or with auto_switch=false
    app = app_for(tmp_path)
    assert FG.route(app, "limit", {"target": 6, "limited": ""}) == "claim"
    assert FG.route(app, "limit", {"target": 6, "limited": "less than 6h since last switch"}) == FG.END
    assert FG.route(app, "limit", {"target": None, "limited": ""}) == FG.END
    assert FG.route(app_for(tmp_path, dry_run=True), "limit", {"target": 6, "limited": ""}) == FG.END
    assert FG.route(app_for(tmp_path, cfg={"auto_switch": False}), "limit", {"target": 6, "limited": ""}) == "suggest"


def test_whole_graph_every_edge_walked(tmp_path):
    # run the whole graph along each path and assert the nodes visited; red if: any conditional edge is not taken (missing_edges non-empty) or a path changed
    walks = []

    def case(sub, router, **kw):
        d = tmp_path / sub
        d.mkdir(exist_ok=True)
        if sub.startswith("seed"):
            seed(d, ch=router.ch)
        if sub == "seed-pending":
            W.save_state(d, {"pending": {"ts": NOW - 300, "from": 1, "to": 6}})
        res, pushes, path = go(d, router, **kw)
        walks.append(path)
        return res, pushes, path

    res, p, path = case("seed-pending", Router(ch=6))
    assert path == ["load", "recover", "notify"] and res == {"action": "pending_readback", "ok": True} and len(p) == 1
    res, _, path = case("unreadable", Router(readable=False))
    assert path == ["load", "collect", "nodes"] and res["reason"] == "router unreadable"
    res, _, path = case("calm", Router(obss=5, idle=80))
    assert path == ["load", "collect", "nodes", "congestion"] and res == {"action": "none", "hits": 0}
    d = tmp_path / "seed-limited"
    d.mkdir()
    W.save_state(d, {"last_switch_ts": NOW - 3600, "switches": [NOW - 3600]})
    r = Router()
    res, _, path = case("seed-limited", r)
    assert path == ["load", "collect", "nodes", "congestion"] and "less than" in res["limited"] and r.n_scan == 0
    res, _, path = case("seed-invalid", Router(scans=([],)))
    assert path[-2:] == ["scan", "scan_check"] and res["why"] == "scan_invalid"
    res, _, path = case("seed-best", Router(ch=11, scans=(REAL,)))       # current channel already best -> hold
    assert path[-3:] == ["scan_check", "score", "limit"] and res["action"] == "skipped"
    res, p, path = case("seed-suggest", Router(ch=1, scans=(WORSE6,)), cfg={"auto_switch": False})
    assert path[-2:] == ["suggest", "notify"] and res["action"] == "suggest" and len(p) == 1
    d = tmp_path / "seed-suggest"
    r2 = Router(ch=1, scans=(WORSE6,))
    res, p2, path = go(d, r2, cfg={"auto_switch": False}, now=NOW + 120)
    walks.append(path)
    assert path[-1] == "congestion" and not p2 and r2.n_scan == 0   # suggestion pushed / scan cooldown: no scan, no push
    res, p, path = case("seed-switch", Router(ch=1, scans=(WORSE6,)))
    assert path[-5:] == ["limit", "claim", "write", "verify", "notify"] and res["action"] == "switched"
    res, p, path = case("seed-mismatch", Router(ch=1, scans=(WORSE6,), follow=False))
    assert res["action"] == "mismatch" and "不符" in p[-1][0]
    assert FG.missing_edges(app_for(tmp_path), walks) == []


def test_crash_between_claim_and_write_never_rewrites(tmp_path):
    # pending persisted before writing; process dies in write -> next round only reads back, never sends nvram set again. Red if: claim not persisted first
    seed(tmp_path, ch=1)
    r = Router(ch=1, scans=(WORSE6,))

    def boom(*a, **k):
        raise RuntimeError("killed")
    orig = W.apply_channel
    W.apply_channel = boom
    try:
        try:
            go(tmp_path, r)
        except RuntimeError:
            pass
    finally:
        W.apply_channel = orig
    assert W.load_state(tmp_path)["pending"]["to"] == 11
    res, _, path = go(tmp_path, r)
    assert path == ["load", "recover", "notify"] and not r.writes() and res["action"] == "pending_readback"


def test_flowchart_in_design_doc(tmp_path):
    # Red if: graph changed without updating the mermaid block in the design doc
    assert FG.doc_problem(app_for(tmp_path), DOC, "wifi-channel") is None


# ---------------- review round 1 ----------------

def test_one_off_sighting_does_not_mark_region_missing():
    # only one recent scan saw an AP near ch11 (a phone hotspot / hidden AP popping up) -> its absence later isn't incomplete; seen in more than half counts
    # Red if: the gone criterion back to any (seen once) -> cannot switch for 48h
    no11 = [a for a in REAL if a[1] < 7]
    seen = [{"ts": NOW, "n": {"1": 4, "6": 6, "11": 0}}] * 3 + [{"ts": NOW, "n": {"1": 4, "6": 6, "11": 1}}]
    assert W.scan_problem(parsed(no11), seen, CFG) == ""
    assert "ch11" in W.scan_problem(parsed(no11), seen[-1:] * 3 + seen[:1], CFG)


def test_recover_backfills_switch_bookkeeping_when_write_landed(tmp_path):
    # died inside write (nvram applied, last_switch_ts / switches / last_auto not yet recorded) -> recorded when read-back confirms;
    # red if: recover only clears pending -> the next round ignores the 6h gap, the daily cap is one short, and no revert possible
    W.save_state(tmp_path, {"pending": {"ts": NOW - 300, "from": 1, "to": 6, "revert": False}})
    go(tmp_path, Router(ch=6))
    st = W.load_state(tmp_path)
    assert st["last_switch_ts"] == NOW - 300 and st["switches"] == [NOW - 300]
    assert st["last_auto"] == {"ts": NOW - 300, "from": 1, "to": 6, "revert": False}
    W.save_state(tmp_path, {"pending": {"ts": NOW - 300, "from": 1, "to": 6}})
    go(tmp_path, Router(ch=1))                             # main router read-back not at target: write didn't apply / unknown, nothing recorded
    assert "last_switch_ts" not in W.load_state(tmp_path)
    # main router got there, nodes didn't follow: still recorded (the switch happened), push still reports the mismatch
    W.save_state(tmp_path, {"pending": {"ts": NOW - 300, "from": 1, "to": 6}})
    r = Router(ch=6, follow=False)
    r.node_ch = 1
    res, pushes, _ = go(tmp_path, r)
    assert W.load_state(tmp_path)["last_switch_ts"] == NOW - 300 and res["ok"] is False and "不符" in pushes[-1][0]


def test_bad_new_chanim_column_does_not_drop_host():
    # Red if: int() applied to all new columns -> one column '-' makes the whole host None (no obss / idle)
    r = W.parse_chanim("chanspec tx obss nocat idle\n0x1006 - 33 1.5 60\n")
    assert r["obss"] == 33 and r["idle"] == 60 and r["tx"] is None and r["nocat"] is None
    assert W.parse_chanim("chanspec obss idle\n0x1006 - 60\n") is None


def test_scan_blocked_allows_scan_only_when_a_switch_is_possible():
    # Red if: scan_blocked ignores a possible revert (no scan inside the revert window because of the 6h gap) or ignores the daily cap on revert
    ts = NOW - 30 * 60
    st = {"last_switch_ts": ts, "switches": [ts], "last_auto": {"ts": ts, "from": 1, "to": 6, "revert": False}}
    assert W.scan_blocked(st, CFG, NOW, 6) == ""                    # may revert -> go scan
    assert "less than" in W.scan_blocked(st, CFG, NOW, 11)                # the current channel is not the one switched to
    assert "less than" in W.scan_blocked({**st, "last_auto": {**st["last_auto"], "revert": True}}, CFG, NOW, 6)
    assert "daily cap" in W.scan_blocked({**st, "switches": [ts - 60, ts]}, CFG, NOW, 6)
    assert W.scan_blocked({}, CFG, NOW, 6) == ""
    # scan cooldown / suggestion already pushed: red if: sustained congestion scans 3 times every 2 minutes
    assert "since last scan" in W.scan_blocked({"last_scan_ts": NOW - 120}, CFG, NOW, 6)
    assert W.scan_blocked({"last_scan_ts": NOW - CFG["scan_cooldown_min"] * 60}, CFG, NOW, 6) == ""
    assert "suggestion" in W.scan_blocked({"suggested_ts": NOW - 3600}, {**CFG, "auto_switch": False}, NOW, 6)
    assert W.scan_blocked({"suggested_ts": NOW - 3600}, CFG, NOW, 6) == ""


def test_scanned_round_starts_cooldown(tmp_path):
    # scanned but did not switch (current already best) -> next round (2 minutes later) still congested doesn't rescan; rescans after the cooldown.
    # Red if: scan_check doesn't record last_scan_ts (sustained congestion makes the main router leave the channel 3 times every 2 minutes)
    seed(tmp_path, ch=11)
    r = Router(ch=11, scans=(REAL,))
    res, _, path = go(tmp_path, r)
    assert path[-1] == "limit" and r.n_scan == 3
    seed(tmp_path, ch=11, at=NOW + 120)
    res, _, path = go(tmp_path, r, now=NOW + 120)
    assert path[-1] == "congestion" and "since last scan" in res["limited"] and r.n_scan == 3
    seed(tmp_path, ch=11, at=NOW + 660)
    go(tmp_path, r, now=NOW + 660)
    assert r.n_scan == 6
