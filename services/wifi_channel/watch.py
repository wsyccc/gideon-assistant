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
import subprocess
import sys
import time
import zlib
from datetime import datetime, timedelta
from pathlib import Path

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


def parse_chanim(text: str) -> dict | None:
    """Take the first data row (current channel) by header name; column order varies by firmware, so never by position."""
    lines = [ln.split() for ln in text.splitlines() if ln.strip()]
    for i, cols in enumerate(lines):
        if "chanspec" in cols and "obss" in cols:
            for row in lines[i + 1:]:
                if len(row) >= len(cols) and re.match(r"^(0x[0-9a-fA-F]+|\d+)", row[0]):
                    d = dict(zip(cols, row))
                    try:
                        return {"channel": chanspec_channel(d["chanspec"]), "obss": int(d["obss"]),
                                "glitch": int(d["glitch"]) if "glitch" in d else None,
                                "idle": int(d["idle"]) if "idle" in d else None}
                    except ValueError:
                        return None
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


def rate_limit(state: dict, cfg: dict, now: float) -> str:
    """Empty string = may switch; otherwise the reason."""
    last = state.get("last_switch_ts")
    if last and now - last < cfg["min_gap_h"] * 3600:
        return f"less than {cfg['min_gap_h']}h since last switch"
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    if sum(1 for t in state.get("switches", []) if datetime.fromtimestamp(t).strftime("%Y-%m-%d") == day) >= cfg["daily_max"]:
        return f"already switched {cfg['daily_max']} times today (daily cap)"
    return ""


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


# ---------- Main flow ----------

def run_once(*, cfg: dict, run, push, d: Path, now: float, dry_run: bool = False, sleep=time.sleep, out=print) -> dict:
    """Returns {action: none|suggest|switched|mismatch|skipped|pending_readback, ...}.
    push() titles/bodies are user-facing (Chinese by design); out() lines are operator output (English)."""
    state = load_state(d)
    # Previous run wrote but never read back (process killed / readback timeout): only read back, ⛔ never rewrite
    pend = state.get("pending")
    if pend and not dry_run:
        ok, snap = readback(run, cfg, pend["to"], sleep=sleep, tries=1)
        state.pop("pending")
        save_state(d, state)
        push("Wi-Fi 换信道补读回" + ("成功" if ok else "不符"), f"目标 ch{pend['to']}:{fmt_hosts(snap)}", f"wifi-readback-{int(pend['ts'])}")
        return {"action": "pending_readback", "ok": ok}

    hosts = collect_all(run, cfg, now=now)
    if dry_run:
        for ln in fmt_node_health(hosts):
            out(ln)
    if not dry_run:
        append_metrics(d, now, hosts)
        check_nodes(cfg, hosts, state, d, now, push)
    router = next((h for h in hosts if h["label"] == "router"), None)
    if not router or not router.get("ok"):
        out("router unreadable, skipping evaluation")
        return {"action": "none", "reason": "router unreadable"}
    cur = router["channel"]
    hist = load_metrics(d, now, cfg["history_days"])
    if dry_run:
        hist = [*hist, {"ts": now, "hosts": hosts}]
    hits = count_hits(hist, cfg, now=now, channel=cur, since=state.get("last_switch_ts", 0))
    out(f"channel {cur} congested in window {hits}/{cfg['min_hits']}  {fmt_hosts(hosts)}  router idle={router.get('idle')} obss={router.get('obss')} glitch={router.get('glitch')}")
    if hits < cfg["min_hits"] and not dry_run:
        return {"action": "none", "hits": hits}

    aps = do_scan(run, cfg, sleep=sleep)
    scores = score_channels(aps, hist, cfg)
    target, why = pick_channel(scores, cur, cfg)
    limited = rate_limit(state, cfg, now)
    would = bool(target and not limited and hits >= cfg["min_hits"])
    out(f"scores {scores}; {why}; {'rate-limited: ' + limited if limited else 'not rate-limited'}; "
        f"{'would' if would else 'would not'} switch (auto_switch={cfg['auto_switch']})")
    if dry_run or target is None or limited:
        return {"action": "skipped", "scores": scores, "why": why, "limited": limited}

    if not cfg["auto_switch"]:
        last = state.get("suggested_ts")
        if last and now - last < cfg["min_gap_h"] * 3600:
            return {"action": "skipped", "why": "suggestion already pushed"}
        state["suggested_ts"] = now
        save_state(d, state)
        push("Wi-Fi 2.4G 拥堵:建议换信道", f"{why}。{fmt_hosts(hosts)};auto_switch 未开,没动路由器。", f"wifi-suggest-{int(now // 3600)}")
        return {"action": "suggest", "to": target}

    state["pending"] = {"ts": now, "from": cur, "to": target}
    save_state(d, state)                                  # persist before writing: a crash after the write only triggers a readback
    rc = apply_channel(run, cfg, target)
    state["last_switch_ts"] = now
    state.setdefault("switches", []).append(now)
    save_state(d, state)
    ok, snap = readback(run, cfg, target, sleep=sleep)
    state.pop("pending", None)
    save_state(d, state)
    append_metrics(d, now + 1, snap)
    body = f"{why}。写入 ssh rc={rc};读回:{fmt_hosts(snap)}"
    push("Wi-Fi 2.4G 已换信道" if ok else "⚠ Wi-Fi 换信道读回不符(不重试)", body, f"wifi-switch-{int(now)}")
    return {"action": "switched" if ok else "mismatch", "to": target, "snap": snap}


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
    sys.path.insert(0, str(HERE.parent.parent / "src"))
    from gideon.dev.svchealth import executor_push
    res = run_once(cfg=cfg, run=run, push=functools.partial(executor_push, category="wifi.channel"), d=state_dir(), now=time.time(), dry_run=a.dry_run)
    print(json.dumps(res, ensure_ascii=False, default=str)[:400])
    return 0


if __name__ == "__main__":
    sys.exit(main())
