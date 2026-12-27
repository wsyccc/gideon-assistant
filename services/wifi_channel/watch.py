# -*- coding: utf-8 -*-
"""wifi-channel: 2.4 GHz congestion monitor + debounced automatic channel switching (only among 1/6/11).

Every 2 minutes `server` reads, over ssh, `wl chanim_stats` (obss/idle/glitch) and the assoclist count from three
devices (main router + two AiMesh nodes) and appends them to
`~/.local/state/gideon/wifi_channel/metrics/YYYY-MM-DD.jsonl` (shipped to the NAS by logship, kept 2 years).
Trigger: within the last window_min minutes, on the current channel, since the last switch, congested samples
(idle<idle_min or obss>obss_max) >= min_hits.
Channel choice: neighbour APs from `wl scan` (own SSIDs excluded) become load by channel overlap weighted by RSSI,
plus the channel's obss history over the last N days. Switch only if new load <= current * min_improve_ratio and
the absolute gap >= min_improve_abs; switches are >= min_gap_h apart and <= daily_max per day.
Switching: main router `nvram set wl0_chanspec`/commit/restart_wireless (nodes follow). Persist `pending` **before**
writing; after the write only read back, never retry (an unknown outcome is never re-run). Read back channel +
client count on all three and notify the owner.
auto_switch=false only pushes a "suggest switching to X" notice; `--dry-run` only prints the scores (no write, no push).
⚠ On the router `sh` is a Broadcom memory read/write tool: remote commands are always `/bin/sh -c '…'` or a direct
command, never `sh -s` / `sh script`.
ssh arguments (key path) live in `~/services/wifi-channel/ssh.json`, outside the repo.
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import re
import statistics
import subprocess
import sys
import time
import zlib
from datetime import datetime, timedelta
from pathlib import Path
from typing import TypedDict

HERE = Path(__file__).parent
SSH_JSON = Path("~/services/wifi-channel/ssh.json").expanduser()


def state_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR")
    root = Path(base) if base else Path.home() / ".local/state/gideon"
    return root / "wifi_channel"


# ---------- Parsing (pure functions) ----------

def chanspec_channel(spec: str) -> int | None:
    """'0x1006' / '6' / '6/20' / '11l' -> primary channel number; None if unparseable."""
    s = spec.strip().lower()
    m = re.match(r"^0x([0-9a-f]+)$", s)
    if m:
        return int(m.group(1), 16) & 0xFF or None
    m = re.match(r"^(\d+)", s)
    return (int(m.group(1)) or None) if m else None


#: chanim_stats columns persisted (storing only obss/idle/glitch could not tell whether the nocat+nopkt half is own traffic or non-802.11 noise);
#: taken by header name; columns the firmware lacks are None
CHANIM_COLS = ("tx", "inbss", "obss", "nocat", "nopkt", "glitch", "badplcp", "knoise", "idle")


def parse_chanim(text: str) -> dict | None:
    """Take the first data row (current channel) by header name; column order varies by firmware, so never by position."""
    lines = [ln.split() for ln in text.splitlines() if ln.strip()]
    for i, cols in enumerate(lines):
        if "chanspec" in cols and "obss" in cols:
            for row in lines[i + 1:]:
                if len(row) >= len(cols) and re.match(r"^(0x[0-9a-fA-F]+|\d+)", row[0]):
                    d = dict(zip(cols, row))
                    try:
                        obss = int(d["obss"])
                    except ValueError:
                        return None
                    return {"channel": chanspec_channel(d["chanspec"]), **{c: _int(d.get(c)) for c in CHANIM_COLS}, "obss": obss}
    return None


def _int(v: str | None) -> int | None:
    """Convert the added columns one by one: a '-' / decimal in some firmware column → that column None, ⛔ without taking obss / idle and the whole host down."""
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


def parse_assoc_count(text: str) -> int:
    return sum(1 for ln in text.splitlines() if re.match(r"^assoclist\s+([0-9A-Fa-f]{2}:){5}", ln.strip()))


def parse_scan(text: str) -> list[dict]:
    """`wl scanresults` -> [{ssid, bssid, channel, rssi}]; blocks start at `SSID:`."""
    out: list[dict] = []
    for blk in re.split(r"(?m)^(?=SSID:)", text):
        if not blk.startswith("SSID:"):
            continue
        ssid = re.match(r'SSID:\s*"(.*)"', blk)
        rssi = re.search(r"RSSI:\s*(-?\d+)", blk)
        ch = re.search(r"Channel:\s*(\d+)", blk)
        bssid = re.search(r"BSSID:\s*([0-9A-Fa-f:]{17})", blk)
        if rssi and ch:
            out.append({"ssid": ssid.group(1) if ssid else "", "bssid": bssid.group(1).lower() if bssid else "",
                        "channel": int(ch.group(1)), "rssi": int(rssi.group(1))})
    return out


# ---------- Trigger / channel choice (pure functions) ----------

def is_congested(sample: dict, cfg: dict) -> bool:
    idle, obss = sample.get("idle"), sample.get("obss")
    return (idle is not None and idle < cfg["idle_min"]) or (obss is not None and obss > cfg["obss_max"])


def count_hits(records: list[dict], cfg: dict, *, now: float, channel: int, since: float) -> int:
    """Congested samples from trigger hosts within the window, on the current channel, since the last switch."""
    lo = max(now - cfg["window_min"] * 60, since)
    n = 0
    for r in records:
        if r["ts"] < lo or r["ts"] > now:
            continue
        for h in r["hosts"]:
            if h["label"] in cfg["trigger_hosts"] and h.get("ok") and h.get("channel") == channel and is_congested(h, cfg):
                n += 1
                break
    return n


def scan_load(aps: list[dict], cand: int, own_ssids: list[str]) -> float:
    """Neighbour-AP load on a candidate channel: 20 MHz channels with spacing d<=4 overlap (1 - d/5), weighted by linear RSSI power."""
    own = {s.lower() for s in own_ssids}
    total = 0.0
    for ap in aps:
        if ap["ssid"].lower() in own:
            continue
        d = abs(ap["channel"] - cand)
        if d <= 4:
            total += (1 - d / 5) * 10 ** ((ap["rssi"] + 90) / 10)
    return total


def history_obss(records: list[dict], cand: int, router_label: str = "router") -> float:
    vals = [h["obss"] for r in records for h in r["hosts"]
            if h["label"] == router_label and h.get("ok") and h.get("channel") == cand and h.get("obss") is not None]
    return sum(vals) / len(vals) if vals else 0.0


def score_channels(aps: list[dict], history: list[dict], cfg: dict) -> dict[int, float]:
    return {c: round(scan_load(aps, c, cfg["own_ssids"]) + cfg["history_weight"] * history_obss(history, c), 2)
            for c in cfg["candidates"]}


def pick_channel(scores: dict[int, float], current: int | None, cfg: dict) -> tuple[int | None, str]:
    """(target channel | None, reason). If the current channel is not a candidate, take the lowest score (no improvement ratio required).
    Reasons are Chinese because they end up in the owner's push notification."""
    best = min(scores, key=lambda c: (scores[c], c))
    if current == best:
        return None, f"现信道 {current} 已是最优"
    if current not in scores:
        return best, f"现信道 {current} 不在 1/6/11,换到分最低的 {best}"
    cur, new = scores[current], scores[best]
    if new <= cur * cfg["min_improve_ratio"] and cur - new >= cfg["min_improve_abs"]:
        return best, f"{current}→{best}:负载 {cur:g}→{new:g}"
    return None, f"{best} 没有明显更好(现 {cur:g} vs {new:g}),不切"


def rate_limit(state: dict, cfg: dict, now: float, *, revert: bool = False) -> str:
    """Empty string = may switch; otherwise the reason. revert (back to the previous channel after a switch) ignores the minimum gap but still counts toward and obeys the daily cap."""
    last = state.get("last_switch_ts")
    if not revert and last and now - last < cfg["min_gap_h"] * 3600:
        return f"less than {cfg['min_gap_h']}h since last switch"
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    if sum(1 for t in state.get("switches", []) if datetime.fromtimestamp(t).strftime("%Y-%m-%d") == day) >= cfg["daily_max"]:
        return f"already switched {cfg['daily_max']} times today (daily cap)"
    return ""


# ---------- scan completeness / median scoring / revert after switching (pure functions) ----------
# A 1→6 switch once happened on empty scanresults: scoring had only the history term ({1:12.24, 6:0, 11:0}) and moved to a worse channel;
# of 752 scorings 8 were all empty and 52 incomplete; ch11 has an intermittent -19 dBm hidden AP, so single-scan scores jumped between 500k and 40M.

def scan_counts(aps: list[dict], cfg: dict) -> dict[int, int]:
    """Neighbour AP count within ±4 of each candidate channel (own SSIDs excluded)."""
    own = {s.lower() for s in cfg["own_ssids"]}
    nb = [a for a in aps if a["ssid"].lower() not in own]
    return {c: sum(1 for a in nb if abs(a["channel"] - c) <= 4) for c in cfg["candidates"]}


def scan_problem(aps: list[dict], seen: list[dict], cfg: dict) -> str:
    """Empty string = this scan is usable; otherwise the reason. seen = {channel: AP count} of recent valid scans (keys may be json strings).
    Unusable when: neighbour AP count < scan_min_aps; or a candidate has no AP at all within ±4 while more than half of recent valid scans did
    (more than half, not "once": an occasional phone hotspot / hidden AP ⛔ must not mark everything incomplete for 48 h and block switching)."""
    own = {s.lower() for s in cfg["own_ssids"]}
    n = sum(1 for a in aps if a["ssid"].lower() not in own)
    if n < cfg["scan_min_aps"]:
        return f"{n} neighbour APs < minimum {cfg['scan_min_aps']}"
    counts = scan_counts(aps, cfg)
    gone = [c for c in cfg["candidates"] if counts[c] == 0 and 2 * sum(1 for e in seen if int(e["n"].get(str(c), 0)) > 0) > len(seen)]
    return f"ch{'/'.join(map(str, gone))}: 0 APs within ±4, present in most recent scans (incomplete)" if gone else ""


def recent_seen(state: dict, cfg: dict, now: float) -> list[dict]:
    """Valid scan counts of the last scan_seen_h hours (expired ones drop: if neighbours really switched off, accept the new reality after at most that long)."""
    lo = now - cfg["scan_seen_h"] * 3600
    return [e for e in state.get("scan_seen", []) if e.get("ts", 0) >= lo]


def median_scores(scans: list[list[dict]], history: list[dict], cfg: dict) -> dict[int, float]:
    """Median load of each candidate over the valid scans (damps a strong AP seen only once), plus the history obss term.
    scan_min_valid = scan_rounds = 3: with only 2 the median is either the mean (a one-off strong AP raises half) or min / max
    (the most incomplete scan decides → underestimate, wrong switch), so one invalid scan means no scoring this round."""
    return {c: round(statistics.median(scan_load(a, c, cfg["own_ssids"]) for a in scans)
                     + cfg["history_weight"] * history_obss(history, c), 2) for c in cfg["candidates"]}


def scan_blocked(state: dict, cfg: dict, now: float, cur: int | None) -> str:
    """Rate limit before scanning: cannot switch this round whatever the score (gap / daily cap; the revert limit when a revert is possible) → reason, ⛔ no 3 wasted scans
    (each wl scan takes the main router off channel while already congested). Empty string = may switch, go scan.
    Also: less than scan_cooldown_min since the last scan (scanned without switching / invalid scan; ⛔ no 3 scans every 2 minutes under sustained congestion);
    auto_switch=false and a suggestion already pushed within min_gap_h (scanning would not push again)."""
    last_scan = state.get("last_scan_ts")
    if last_scan and now - last_scan < cfg["scan_cooldown_min"] * 60:
        return f"less than {cfg['scan_cooldown_min']} minutes since last scan"
    sug = state.get("suggested_ts")
    if not cfg["auto_switch"] and sug and now - sug < cfg["min_gap_h"] * 3600:
        return "suggestion already pushed"
    limited = rate_limit(state, cfg, now)
    last = state.get("last_auto") or {}
    maybe_revert = (not last.get("revert") and last.get("to") == cur and last.get("from") in cfg["candidates"]
                    and now - last.get("ts", 0) <= cfg["revert_window_min"] * 60)
    return rate_limit(state, cfg, now, revert=True) if limited and maybe_revert else limited


def revert_target(state: dict, scores: dict[int, float], cur: int, now: float, cfg: dict) -> tuple[int | None, str]:
    """Within revert_window_min after the last automatic switch (congested ≥ min_hits again), if the old channel scores better than the new one by min_improve_abs
    → go back once (a revert is not reverted, avoiding flapping; ties stay: no evidence the old one is better, don't spend the daily cap).
    Only back to the old channel, no third one: the old one was proven usable; a third is picked by pick_channel as usual after the 6 h gap."""
    last = state.get("last_auto") or {}
    orig = last.get("from")
    if last.get("revert") or last.get("to") != cur or orig not in scores or cur not in scores:
        return None, ""
    if now - last.get("ts", 0) > cfg["revert_window_min"] * 60 or scores[cur] - scores[orig] < cfg["min_improve_abs"]:
        return None, ""
    mins = int((now - last["ts"]) // 60)
    return orig, f"{cur}→{orig}:切换 {mins} 分钟后仍拥堵且原信道打分 {scores[orig]:g} 好于 {cur} 的 {scores[cur]:g},回原信道(一次)"


# ---------- Remote (injectable ssh) ----------

def load_ssh() -> list[str]:
    return list(json.loads(SSH_JSON.read_text())["argv"])


def make_runner(base_argv: list[str]):
    """runner(ip, remote_cmd, timeout)->(rc, out). remote_cmd must be /bin/sh -c '…' or a direct command."""
    def run(ip: str, cmd: str, timeout: int = 20) -> tuple[int, str]:
        try:
            p = subprocess.run(base_argv + [f"Alex@{ip}", cmd], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except (subprocess.TimeoutExpired, OSError) as e:
            return 255, str(e)
        return p.returncode, p.stdout
    return run


def check_remote_cmd(cmd: str) -> None:
    """Bare `sh …` on the router is a Broadcom memory tool; only `/bin/sh` is allowed."""
    if re.search(r"(?<![/\w])sh\s", cmd):
        raise ValueError("bare sh on the router is a memory read/write tool; use /bin/sh -c")


def collect_host(run, host: dict) -> dict:
    iface = host["iface"]
    cmd = f"/bin/sh -c 'wl -i {iface} chanim_stats; echo ==A; wl -i {iface} assoclist; echo ==C; nvram get wl0_chanspec'"
    check_remote_cmd(cmd)
    rc, out = run(host["ip"], cmd)
    base = {"label": host["label"], "ip": host["ip"], "ok": False}
    if rc != 0 or "==A" not in out or "==C" not in out:
        return {**base, "error": f"ssh rc={rc}"}
    chan, rest = out.split("==A", 1)
    assoc, spec = rest.split("==C", 1)
    cs = parse_chanim(chan)
    if not cs:
        return {**base, "error": "chanim parse failed"}
    return {**base, "ok": True, **cs, "clients": parse_assoc_count(assoc), "nvram_chanspec": spec.strip()}


# ---------- Node fronthaul / health check ----------
# AiMesh node clients sit on the fronthaul interfaces wlX.1 (wl0.1 / wl1.1); wl0 / wl1 are backhaul and always count 0.
# Command literals must match the router's wifi-gate.sh whole-string allowlist (locked by test_command_literals_match_gate);
# if the gate does not allow it -> denied-command -> health check skipped (no alert, congestion logic unaffected).

def node_health_cmd(host: dict) -> str:
    parts = [f"wl -i {i} assoclist; echo ==F" for i in host["front_ifaces"]]
    return "/bin/sh -c '" + "; ".join(parts) + "; nvram get x_Setting; echo ==X; brctl show; echo ==B; tail -n 400 /tmp/syslog.log'"


def parse_brctl_members(text: str) -> dict[str, list[str]]:
    """`brctl show` -> {bridge: [ifaces]} (continuation lines hold only the interface name)."""
    out: dict[str, list[str]] = {}
    cur = None
    for ln in text.splitlines():
        if not ln.strip() or ln.startswith("bridge name"):
            continue
        cols = ln.split()
        if not ln[0].isspace() and len(cols) >= 2:
            cur = cols[0]
            out[cur] = [cols[-1]] if len(cols) >= 4 else []
        elif cur:
            out[cur].append(cols[0])
    return out


_LOG_RE = re.compile(r"^(?P<mon>[A-Z][a-z]{2})\s+(?P<day>\d+)\s+(?P<hms>\d\d:\d\d:\d\d)\s(?P<rest>.*)$")
_EV_RE = re.compile(r"\b(Disassoc|Assoc|Deauth)\w*", re.I)
_MAC_RE = re.compile(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}")


def parse_assoc_events(text: str, year: int) -> list[tuple[float, str, str]]:
    """Assoc / Disassoc / Deauth syslog lines -> [(ts, 'assoc'|'disassoc', mac)]; unparseable lines are skipped."""
    out = []
    for ln in text.splitlines():
        m = _LOG_RE.match(ln.strip())
        ev, mac = (_EV_RE.search(m["rest"]), _MAC_RE.search(m["rest"])) if m else (None, None)
        if not (ev and mac):
            continue
        try:
            ts = datetime.strptime(f"{year} {m['mon']} {m['day']} {m['hms']}", "%Y %b %d %H:%M:%S").timestamp()
        except ValueError:
            continue
        out.append((ts, "assoc" if ev.group(1).lower() == "assoc" else "disassoc", mac.group(0).lower()))
    return out


def churn_macs(events: list[tuple[float, str, str]], *, now: float, window_s: int, min_cycles: int) -> list[str]:
    """Same MAC disassociated >= min_cycles times within window_s -> flapping."""
    n: dict[str, int] = {}
    for ts, ev, mac in events:
        if ev == "disassoc" and now - window_s <= ts <= now + 60:
            n[mac] = n.get(mac, 0) + 1
    return sorted(m for m, c in n.items() if c >= min_cycles)


def collect_node_health(run, host: dict, cfg: dict, *, now: float) -> dict:
    """Raw node health readings; gate denied / unreadable -> {'ok': False}."""
    cmd = node_health_cmd(host)
    check_remote_cmd(cmd)
    rc, out = run(host["ip"], cmd)
    if rc != 0 or "==X" not in out or "==B" not in out:
        return {"ok": False, "why": f"ssh rc={rc}"}
    fr_part, rest = out.split("==X", 1)
    br_part, log = rest.split("==B", 1)
    fronts = host["front_ifaces"]
    chunks = fr_part.split("==F")
    per = {i: parse_assoc_count(chunks[k]) for k, i in enumerate(fronts) if k < len(chunks)}
    xs = chunks[len(fronts)].strip() if len(chunks) > len(fronts) else ""
    members = parse_brctl_members(br_part)
    ev = parse_assoc_events(log, datetime.fromtimestamp(now).year)
    return {"ok": True, "front_clients": per, "clients": sum(per.values()),
            "x_setting": xs.splitlines()[-1].strip() if xs else "", "br0": members.get("br0", []),
            "log_lines": sum(1 for ln in log.splitlines() if ln.strip()), "log_events": len(ev),
            "churn": churn_macs(ev, now=now, window_s=cfg["churn_window_s"], min_cycles=cfg["churn_min_cycles"])}


def node_issues(host: dict, health: dict, router: dict | None) -> list[str]:
    """Pure: node health -> list of issues (empty = healthy). Criteria: x_Setting != 1 (node LED blue / awaiting pairing),
    fronthaul interface missing from br0, clients flapping, 2.4 GHz channel != main router.
    Issue texts are Chinese because they are pushed to the owner's phone."""
    out: list[str] = []
    label = host["label"]
    if health.get("ok"):
        if health["x_setting"] != "1":
            out.append(f"{label} x_Setting={health['x_setting'] or '空'}(≠1:节点半重置 / 待配对,LED 蓝)")
        missing = [i for i in host["front_ifaces"] if i not in health["br0"]]
        if missing:
            out.append(f"{label} 前传接口 {','.join(missing)} 不在 br0")
        if health["churn"]:
            out.append(f"{label} 客户端短时反复断开:{','.join(health['churn'])}(Apple Watch 省电断连也会命中,先看是否同一台)")
    if router and router.get("ok") and host.get("ok") and host.get("channel") != router.get("channel"):
        out.append(f"{label} 2.4G 信道 ch{host.get('channel')} ≠ 主路由 ch{router.get('channel')}(掉出 AiMesh 信号)")
    return out


def collect_all(run, cfg: dict, *, now: float | None = None) -> list[dict]:
    hosts = [collect_host(run, h) for h in cfg["hosts"]]
    if now is not None:
        for h, raw in zip(cfg["hosts"], hosts):
            if h.get("front_ifaces") and raw.get("ok"):
                hl = collect_node_health(run, h, cfg, now=now)
                raw["health"] = hl
                if hl.get("ok"):
                    raw["assoc_wl"] = raw["clients"]   # legacy count (wl0 backhaul) kept for reference
                    raw["clients"] = hl["clients"]
    return hosts


def do_scan(run, cfg: dict, sleep=time.sleep) -> list[dict]:
    r = next(h for h in cfg["hosts"] if h["label"] == "router")
    i = r["iface"]
    run(r["ip"], f"/bin/sh -c 'wl -i {i} scan'", 20)
    sleep(cfg["scan_wait_s"])
    rc, out = run(r["ip"], f"/bin/sh -c 'wl -i {i} scanresults'", 30)
    return parse_scan(out) if rc == 0 else []


def apply_channel(run, cfg: dict, target: int) -> int:
    """Write nvram and restart wireless. Returns the ssh rc; ⛔ never retried (restarting wireless may drop ssh, so rc != 0 does not mean it failed)."""
    r = next(h for h in cfg["hosts"] if h["label"] == "router")
    if target not in cfg["candidates"]:
        raise ValueError(f"channel {target} not in candidates {cfg['candidates']}")
    cmd = f"/bin/sh -c 'nvram set wl0_chanspec={int(target)}; nvram commit; service restart_wireless'"
    check_remote_cmd(cmd)
    return run(r["ip"], cmd, 60)[0]


def readback(run, cfg: dict, target: int, *, sleep=time.sleep, tries: int = 3) -> tuple[bool, list[dict]]:
    snap: list[dict] = []
    for _ in range(tries):
        sleep(cfg["settle_s"])
        snap = collect_all(run, cfg)
        if all(h.get("ok") and h.get("channel") == target for h in snap):
            return True, snap
    return False, snap


# ---------- Persistence ----------

def append_metrics(d: Path, now: float, hosts: list[dict]) -> None:
    p = d / "metrics" / (datetime.fromtimestamp(now).strftime("%Y-%m-%d") + ".jsonl")
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as f:
        f.write(json.dumps({"ts": now, "hosts": hosts}, ensure_ascii=False) + "\n")


def load_metrics(d: Path, now: float, days: int) -> list[dict]:
    out: list[dict] = []
    for i in range(days, -1, -1):
        p = d / "metrics" / ((datetime.fromtimestamp(now) - timedelta(days=i)).strftime("%Y-%m-%d") + ".jsonl")
        if p.exists():
            for ln in p.read_text().splitlines():
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    pass
    return out


def load_state(d: Path) -> dict:
    try:
        return json.loads((d / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def save_state(d: Path, st: dict) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text(json.dumps(st, ensure_ascii=False))


def fmt_hosts(hosts: list[dict]) -> str:
    # Part of the owner's push body (Chinese by design).
    return " / ".join(f"{h['label']} ch{h.get('channel')} {h.get('clients')}台" if h.get("ok") else f"{h['label']} 读不到" for h in hosts)


def fmt_node_health(hosts: list[dict]) -> list[str]:
    """Dry-run readout: per node fronthaul client count / x_Setting / br0 / log segment; empty log -> say "no disconnect data"."""
    lines = []
    for h in hosts:
        hl = h.get("health")
        if hl is None:
            continue
        if not hl.get("ok"):
            lines.append(f"node {h['label']} health unreadable ({hl.get('why')}): gate denied or ssh failed, check skipped")
            continue
        fr = " ".join(f"{i}={n}" for i, n in hl["front_clients"].items())
        note = "" if hl["log_lines"] else "; no disconnect data (syslog segment empty / unreadable)"
        lines.append(f"node {h['label']} fronthaul {fr} x_Setting={hl['x_setting'] or 'empty'} br0={','.join(hl['br0'])} "
                     f"syslog {hl['log_lines']} lines / assoc events {hl['log_events']} / flapping {hl['churn'] or 'none'}{note}")
    return lines


def _ik(issue: str) -> str:
    """Stable issue key (first 24 chars with digits / MACs stripped, so similar issues merge)."""
    return re.sub(r"[:\d]+", "", issue)[:24]


def check_nodes(cfg: dict, hosts: list[dict], state: dict, d: Path, now: float, push) -> list[str]:
    """Node health alerts: one push per issue per renotify_h; cleared when the issue disappears, pushed again on recurrence.
    Push titles/bodies are Chinese by design (read by the owner)."""
    router = next((h for h in hosts if h["label"] == "router"), None)
    cfg_by = {h["label"]: h for h in cfg["hosts"]}
    allp: list[str] = []
    sent = state.setdefault("node_alerts", {})
    for h in hosts:
        c = cfg_by.get(h["label"], {})
        if not c.get("front_ifaces"):
            continue
        iss = node_issues(c | {"ok": h.get("ok"), "channel": h.get("channel")}, h.get("health") or {}, router)
        live = {f"{h['label']}|{_ik(i)}" for i in iss}
        for k in [k for k in sent if k.startswith(h["label"] + "|") and k not in live]:
            sent.pop(k)
        for i in iss:
            allp.append(i)
            k = f"{h['label']}|{_ik(i)}"
            if now - sent.get(k, 0) >= cfg["renotify_h"] * 3600:
                sent[k] = now
                push("Wi-Fi 节点异常", i, f"wifi-node-{zlib.crc32(k.encode())}-{int(now // 3600)}")
    save_state(d, state)
    return allp


# ---------- Main flow: a LangGraph graph (manual: the flowgraph:wifi-channel block of docs/design/wifi-channel.md) ----------
# One cron run is one graph run, ⛔ no checkpoints: the only cross-round state is pending in state.json (persisted before writing = claim; next round's recover only reads back, ⛔ never rewrites);
# readback mismatch / unknown outcome only alerts. At most one external write side effect per node: write only writes the router, notify only pushes.

FLOW = "wifi-channel"


class WifiState(TypedDict, total=False):
    st: dict                 # state.json (pending / last_switch_ts / switches / last_auto / scan_seen / suggested_ts / node_alerts)
    hosts: list              # this round's samples of the three hosts
    router_ok: bool          # main router was read
    cur: int                 # main router's current channel
    hist: list               # metrics of the last history_days days (+ this round on dry-run)
    hits: int                # congestion count in the window
    scans: list              # this round's scan_rounds scanresults (one AP list each)
    valid: list              # scans passing the completeness check
    bad: list                # reasons for failures
    scores: dict             # median score per candidate channel
    target: int | None       # channel to switch to
    why: str
    revert: bool             # this time it is a revert after a switch
    limited: str             # rate-limit reason (empty = may switch)
    rc: int                  # write ssh rc
    ok: bool                 # readback shows all three on the target channel
    snap: list               # readback snapshot
    note: list               # [title, body, request_id] to push
    result: dict             # return value of run_once


class WifiFlow:
    """Catch-up readback → collect → node health → congestion → scan → scan check → score → rate limit → suggest / switch (claim → write → readback) → push.
    Push titles/bodies are user-facing (Chinese by design); out() lines are operator output (English)."""

    def __init__(self, *, cfg: dict, run, push, d: Path, now: float, dry_run: bool, sleep, out):
        self.cfg, self.run, self.push, self.d, self.now = cfg, run, push, d, now
        self.dry_run, self.sleep, self.out = dry_run, sleep, out

    # ---- nodes ----
    def load(self, s: WifiState) -> WifiState:
        return {"st": load_state(self.d)}

    def recover(self, s: WifiState) -> WifiState:
        """Last round wrote but never read back (process killed / readback timeout): only read back, ⛔ never rewrite."""
        st, pend = dict(s["st"]), s["st"]["pending"]
        ok, snap = readback(self.run, self.cfg, pend["to"], sleep=self.sleep, tries=1)
        st.pop("pending")
        router = next((h for h in snap if h["label"] == "router"), {})
        if router.get("ok") and router.get("channel") == pend["to"] and st.get("last_switch_ts") != pend["ts"]:
            # Died inside write (write took effect, not yet recorded): if the main router reads back as the target, record it (nodes lagging still counts as switched; the alert still looks at all three),
            # else the next round is not bound by gap / daily cap and cannot revert either
            st["last_switch_ts"] = pend["ts"]
            st["switches"] = [*st.get("switches", []), pend["ts"]]
            st["last_auto"] = {"ts": pend["ts"], "from": pend["from"], "to": pend["to"], "revert": bool(pend.get("revert"))}
        save_state(self.d, st)
        note = ["Wi-Fi 换信道补读回" + ("成功" if ok else "不符"), f"目标 ch{pend['to']}:{fmt_hosts(snap)}", f"wifi-readback-{int(pend['ts'])}"]
        return {"st": st, "note": note, "result": {"action": "pending_readback", "ok": ok}}

    def collect(self, s: WifiState) -> WifiState:
        hosts = collect_all(self.run, self.cfg, now=self.now)
        if self.dry_run:
            for ln in fmt_node_health(hosts):
                self.out(ln)
        else:
            append_metrics(self.d, self.now, hosts)
        return {"hosts": hosts}

    def nodes(self, s: WifiState) -> WifiState:
        st = dict(s["st"])
        if not self.dry_run:
            check_nodes(self.cfg, s["hosts"], st, self.d, self.now, self.push)
        router = _router(s)
        if not router or not router.get("ok"):
            self.out("router unreadable, skipping evaluation")
            return {"st": st, "router_ok": False, "result": {"action": "none", "reason": "router unreadable"}}
        return {"st": st, "router_ok": True, "cur": router["channel"]}

    def congestion(self, s: WifiState) -> WifiState:
        cfg, hosts, router = self.cfg, s["hosts"], _router(s)
        hist = load_metrics(self.d, self.now, cfg["history_days"])
        if self.dry_run:
            hist = [*hist, {"ts": self.now, "hosts": hosts}]
        hits = count_hits(hist, cfg, now=self.now, channel=s["cur"], since=s["st"].get("last_switch_ts", 0))
        self.out(f"channel {s['cur']} congested in window {hits}/{cfg['min_hits']}  {fmt_hosts(hosts)}  router idle={router.get('idle')} "
                 f"obss={router.get('obss')} glitch={router.get('glitch')}")
        blocked = "" if self.dry_run or hits < cfg["min_hits"] else scan_blocked(s["st"], cfg, self.now, s["cur"])
        if blocked:
            self.out(f"rate-limited: {blocked}; not scanning this round")
            return {"hist": hist, "hits": hits, "limited": blocked,
                    "result": {"action": "skipped", "hits": hits, "limited": blocked}}
        return {"hist": hist, "hits": hits, "limited": "", "result": {"action": "none", "hits": hits}}

    def scan(self, s: WifiState) -> WifiState:
        return {"scans": [do_scan(self.run, self.cfg, sleep=self.sleep) for _ in range(self.cfg["scan_rounds"])]}

    def scan_check(self, s: WifiState) -> WifiState:
        """Check each scan (earlier valid scans of this round also count as recent); valid ones go into scan_seen. Fewer than scan_min_valid → no scoring this round."""
        cfg, st = self.cfg, dict(s["st"])
        seen = recent_seen(st, cfg, self.now)
        valid, bad = [], []
        for aps in s["scans"]:
            why = scan_problem(aps, seen, cfg)
            if why:
                bad.append(why)
                continue
            valid.append(aps)
            seen = [*seen, {"ts": self.now, "n": {str(c): k for c, k in scan_counts(aps, cfg).items()}}]
        st["scan_seen"] = seen[-cfg["scan_seen_keep"]:]
        st["last_scan_ts"] = self.now                        # scan cooldown (scan_blocked)
        if not self.dry_run:
            save_state(self.d, st)
        if len(valid) < cfg["scan_min_valid"]:
            self.out(f"invalid scans {len(bad)}/{len(s['scans'])}: {'; '.join(bad)}; no scoring, no switch this round")
            return {"valid": valid, "bad": bad, "result": {"action": "skipped", "why": "scan_invalid", "bad": bad}}
        return {"st": st, "valid": valid, "bad": bad}

    def score(self, s: WifiState) -> WifiState:
        scores = median_scores(s["valid"], s["hist"], self.cfg)
        target, why = revert_target(s["st"], scores, s["cur"], self.now, self.cfg)
        revert = target is not None
        if not revert:
            target, why = pick_channel(scores, s["cur"], self.cfg)
        return {"scores": scores, "target": target, "why": why, "revert": revert}

    def limit(self, s: WifiState) -> WifiState:
        cfg = self.cfg
        limited = rate_limit(s["st"], cfg, self.now, revert=bool(s.get("revert")))
        would = bool(s["target"] and not limited and s["hits"] >= cfg["min_hits"])
        extra = f" (valid scans {len(s['valid'])}/{len(s['scans'])})" if s.get("bad") else ""
        self.out(f"scores {s['scores']}{extra}; {s['why']}; {'rate-limited: ' + limited if limited else 'not rate-limited'}; "
                 f"{'would' if would else 'would not'} switch (auto_switch={cfg['auto_switch']})")
        return {"limited": limited,
                "result": {"action": "skipped", "scores": s["scores"], "why": s["why"], "limited": limited}}

    def suggest(self, s: WifiState) -> WifiState:
        """auto_switch=false: only push "suggest switching to X"; one already pushed within min_gap_h stops before the scan (scan_blocked), no spam."""
        st = dict(s["st"])
        st["suggested_ts"] = self.now
        save_state(self.d, st)
        note = ["Wi-Fi 2.4G 拥堵:建议换信道", f"{s['why']}。{fmt_hosts(s['hosts'])};auto_switch 未开,没动路由器。",
                f"wifi-suggest-{int(self.now // 3600)}"]
        return {"st": st, "note": note, "result": {"action": "suggest", "to": s["target"]}}

    def claim(self, s: WifiState) -> WifiState:
        """Persist pending before writing: after a crash post-write the next round only reads back."""
        st = {**s["st"], "pending": {"ts": self.now, "from": s["cur"], "to": s["target"], "revert": bool(s.get("revert"))}}
        save_state(self.d, st)
        return {"st": st}

    def write(self, s: WifiState) -> WifiState:
        """The only node that writes the router; rc≠0 is not retried either (restart_wireless drops ssh; rc does not mean it did not take effect)."""
        rc = apply_channel(self.run, self.cfg, s["target"])
        st = dict(s["st"])
        st["last_switch_ts"] = self.now
        st["switches"] = [*st.get("switches", []), self.now]
        st["last_auto"] = {"ts": self.now, "from": s["cur"], "to": s["target"], "revert": bool(s.get("revert"))}
        save_state(self.d, st)
        return {"st": st, "rc": rc}

    def verify(self, s: WifiState) -> WifiState:
        ok, snap = readback(self.run, self.cfg, s["target"], sleep=self.sleep)
        st = dict(s["st"])
        st.pop("pending", None)
        save_state(self.d, st)
        append_metrics(self.d, self.now + 1, snap)
        note = ["Wi-Fi 2.4G 已换信道" if ok else "⚠ Wi-Fi 换信道读回不符(不重试)",
                f"{s['why']}。写入 ssh rc={s['rc']};读回:{fmt_hosts(snap)}", f"wifi-switch-{int(self.now)}"]
        return {"st": st, "ok": ok, "snap": snap, "note": note,
                "result": {"action": "switched" if ok else "mismatch", "to": s["target"], "snap": snap}}

    def notify(self, s: WifiState) -> WifiState:
        self.push(*s["note"])
        return {}

    # ---- routing (named conditional edges, pure functions) ----
    def after_load(self, s: WifiState) -> str:
        return "pending" if s["st"].get("pending") and not self.dry_run else "fresh"

    @staticmethod
    def after_nodes(s: WifiState) -> str:
        return "router_ok" if s["router_ok"] else "unreadable"

    def after_congestion(self, s: WifiState) -> str:
        if self.dry_run:
            return "congested"
        if s["hits"] < self.cfg["min_hits"]:
            return "calm"
        return "limited" if s["limited"] else "congested"

    def after_check(self, s: WifiState) -> str:
        return "valid" if len(s["valid"]) >= self.cfg["scan_min_valid"] else "invalid"

    def after_limit(self, s: WifiState) -> str:
        if self.dry_run or s["target"] is None or s["limited"]:
            return "hold"
        return "switch" if self.cfg["auto_switch"] else "suggest"

    def build(self):
        FG = _fg()
        nodes = {"load": self.load, "recover": self.recover, "collect": self.collect, "nodes": self.nodes,
                 "congestion": self.congestion, "scan": self.scan, "scan_check": self.scan_check, "score": self.score,
                 "limit": self.limit, "suggest": self.suggest, "claim": self.claim, "write": self.write,
                 "verify": self.verify, "notify": self.notify}
        return FG.build(WifiState, nodes, entry="load", name=FLOW,
                        edges=[("recover", "notify"), ("collect", "nodes"), ("scan", "scan_check"), ("score", "limit"),
                               ("suggest", "notify"), ("claim", "write"), ("write", "verify"), ("verify", "notify"),
                               ("notify", FG.END)],
                        branches={
                            "load": (self.after_load, {"pending": "recover", "fresh": "collect"}),
                            "nodes": (self.after_nodes, {"router_ok": "congestion", "unreadable": FG.END}),
                            "congestion": (self.after_congestion, {"congested": "scan", "calm": FG.END, "limited": FG.END}),
                            "scan_check": (self.after_check, {"valid": "score", "invalid": FG.END}),
                            "limit": (self.after_limit, {"hold": FG.END, "suggest": "suggest", "switch": "claim"}),
                        })


def _router(s: WifiState) -> dict | None:
    return next((h for h in s.get("hosts") or [] if h["label"] == "router"), None)


def _fg():
    """Import the adapter layer on demand (hosts.py loads this module by path for pure functions only; ⛔ don't make it pay the langgraph import)."""
    src = str(HERE.parent.parent / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from gideon.adapters import flowgraph
    return flowgraph


def build_flow(**kw):
    return WifiFlow(**kw).build()


def run_once(*, cfg: dict, run, push, d: Path, now: float, dry_run: bool = False, sleep=time.sleep, out=print) -> dict:
    """Returns {action: none|suggest|switched|mismatch|skipped|pending_readback, ...} (skipped includes why=scan_invalid)."""
    app = build_flow(cfg=cfg, run=run, push=push, d=d, now=now, dry_run=dry_run, sleep=sleep, out=out)
    return app.invoke({})["result"]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="sample once and print scores and whether it would switch; no persistence, no write, no push")
    a = ap.parse_args(argv)
    cfg = json.loads((HERE / "config.json").read_text())
    try:
        run = make_runner(load_ssh())
    except (OSError, ValueError, KeyError) as e:
        print(f"cannot read ssh config ({SSH_JSON}): {e}", file=sys.stderr)
        return 2
    _fg()                                                   # puts the repo's src on sys.path
    from gideon.dev.svchealth import executor_push
    res = run_once(cfg=cfg, run=run, push=functools.partial(executor_push, category="wifi.channel"), d=state_dir(), now=time.time(), dry_run=a.dry_run)
    print(json.dumps(res, ensure_ascii=False, default=str)[:400])
    return 0


if __name__ == "__main__":
    sys.exit(main())
