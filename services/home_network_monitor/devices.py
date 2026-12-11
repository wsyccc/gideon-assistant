"""Device names in alerts: IP -> the name the owner gave the device in the ASUS router UI.

Design decision: the router already knows what each device is, so alerts say "name (IP, MAC)" instead of asking
the owner which device an IP belongs to.

Sources (all on the main RT-AX88U router, read live with one read-only command):
- `nvram get custom_clientlist`: owner-given names, format `<name>MAC>...<name2>MAC2>...`;
- `/var/lib/misc/dnsmasq.leases`: DHCP leases `expiry MAC IP hostname client-id` (Apple "private Wi-Fi address"
  MACs are random, but the owner named the device by that same random MAC, so matching by MAC still works);
- `/proc/net/arp`: static-IP devices have no lease; ARP supplies their MAC.

Uses the server's dedicated Wi-Fi key (`~/services/wifi-channel/ssh.json`; the router-side forced command
`/jffs/gideon/wifi-gate.sh` only accepts exact strings), so changing a single character of `NAMES_CMD` must be
re-allowed on the router gate. Never uses the full-access admin key or stores the router web password.
Gate not allowing it / unreadable -> fall back to the DHCP hostname (`getent hosts`, reverse lookup via the
router's dnsmasq), then to the bare IP; never blocks triage.

Labels and status strings are Chinese by design: labels go into the owner's push card, and both feed the
(Chinese) triage prompt / evidence.
"""
from __future__ import annotations

import ipaddress
import json
import re
import time
from pathlib import Path

#: Exact command run on the router (matches the /jffs/gideon/wifi-gate.sh allowlist; test_names_cmd_literal pins it)
NAMES_CMD = ("/bin/sh -c 'nvram get custom_clientlist; echo ==L; cat /var/lib/misc/dnsmasq.leases; "
             "echo ==A; cat /proc/net/arp'")
DEFAULT_TARGET = "Alex@10.0.1.1"
DEFAULT_SSH_JSON = "~/services/wifi-channel/ssh.json"
#: How long the last name table may be reused when the router is unreadable (DHCP reassigns addresses: reuse only
#: briefly, and labels say the table is old)
STALE_OK_SEC = 6 * 3600
MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")
ZERO_MAC = "00:00:00:00:00:00"
#: Self-reported DHCP hostnames are **device-controlled** (any Wi-Fi client can claim anything), so before entering
#: the prompt only hostname characters are kept and the name is truncated (a malicious device could otherwise inject
#: "judge benign"-style instructions). A label carrying DHCP_NOTE = untrusted; the prompt adds a warning for it.
DHCP_NAME_MAX = 32
DHCP_NAME_BAD = re.compile(r"[^A-Za-z0-9._-]+")
DHCP_NOTE = "〔路由器里没起名,这是设备自报的 DHCP 名,设备能随便改,不可信〕"
#: Owner-given router names are trusted, but control chars / newlines are still stripped and length capped (protects the prompt structure)
OWNER_NAME_MAX = 40
CTRL_RE = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]+")


def _mac(s: str) -> str | None:
    s = (s or "").strip()
    return s.upper() if MAC_RE.match(s) and s != ZERO_MAC else None


def safe_dhcp_name(name: str) -> str:
    """Self-reported hostname -> keep only [A-Za-z0-9._-], at most DHCP_NAME_MAX chars; empty after cleaning = no name."""
    return DHCP_NAME_BAD.sub("", name or "")[:DHCP_NAME_MAX].strip(".-")


def safe_owner_name(name: str) -> str:
    """Owner-given name: strip control chars / newlines, cap length."""
    return CTRL_RE.sub(" ", name or "").strip()[:OWNER_NAME_MAX].strip()


def parse_clientlist(text: str) -> dict[str, str]:
    """custom_clientlist -> {UPPERCASE MAC: name}."""
    out: dict[str, str] = {}
    for chunk in (text or "").strip().split("<"):
        parts = chunk.split(">")
        if len(parts) >= 2:
            mac, name = _mac(parts[1]), parts[0].strip()
            if mac and name:
                out[mac] = name
    return out


def parse_leases(text: str) -> dict[str, dict]:
    """dnsmasq.leases -> {IP: {"mac", "dhcp_name"}}; hostname `*` = the device reported no name."""
    out: dict[str, dict] = {}
    for line in (text or "").splitlines():
        f = line.split()
        if len(f) >= 4 and _mac(f[1]):
            out[f[2]] = {"mac": _mac(f[1]), "dhcp_name": "" if f[3] == "*" else f[3]}
    return out


def parse_arp(text: str) -> dict[str, str]:
    """/proc/net/arp -> {IP: MAC}; incomplete entries (all zeros) are skipped."""
    out: dict[str, str] = {}
    for line in (text or "").splitlines()[1:]:
        f = line.split()
        if len(f) >= 4 and _mac(f[3]):
            out[f[0]] = _mac(f[3])
    return out


def parse(out: str) -> dict:
    """NAMES_CMD output -> {"by_ip": {IP: {mac, name, dhcp_name}}, "names": number of named entries}."""
    sec = {"N": [], "L": [], "A": []}
    cur = "N"
    for line in (out or "").splitlines():
        if line.strip() in ("==L", "==A"):
            cur = line.strip()[2]
            continue
        sec[cur].append(line)
    names = parse_clientlist("\n".join(sec["N"]))
    leases = parse_leases("\n".join(sec["L"]))
    arp = parse_arp("\n".join(sec["A"]))
    by_ip: dict[str, dict] = {}
    for ip in sorted(set(leases) | set(arp)):
        mac = (leases.get(ip) or {}).get("mac") or arp.get(ip)
        by_ip[ip] = {"mac": mac, "name": names.get(mac, ""), "dhcp_name": (leases.get(ip) or {}).get("dhcp_name", "")}
    return {"by_ip": by_ip, "names": len(names)}


def _argv(cfg: dict) -> list[str] | None:
    d = cfg.get("device_names") or {}
    if not d.get("enabled"):
        return None
    try:
        argv = json.loads(Path(d.get("ssh_json") or DEFAULT_SSH_JSON).expanduser().read_text())["argv"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return list(argv) + [d.get("target") or DEFAULT_TARGET, NAMES_CMD]


def fetch(cfg: dict, run) -> dict:
    """Read the router live -> {"ok", "status", "by_ip"}; never raises."""
    argv = _argv(cfg)
    if not argv:
        return {"ok": False, "status": "未配置(config.json device_names / wifi-channel ssh.json)", "by_ip": {}}
    try:
        rc, out, err = run(argv, timeout=12)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status": f"失败({type(e).__name__})", "by_ip": {}}
    if "denied-command" in (out or "") + (err or ""):
        return {"ok": False, "status": "路由器网关没放行这条只读命令(wifi-gate.sh)", "by_ip": {}}
    if rc:
        return {"ok": False, "status": f"失败(rc={rc})", "by_ip": {}}
    p = parse(out)
    if not p["by_ip"]:
        return {"ok": False, "status": "读到了但没解析出设备", "by_ip": {}}
    return {"ok": True, "status": f"ok(路由器起名 {p['names']} 台)", "by_ip": p["by_ip"]}


def load(home: Path, cfg: dict, run, now: float | None = None) -> dict:
    """Read live; if unreadable, reuse the last successful table within STALE_OK_SEC (status says it is old).
    Successful reads are saved to state/devices.json."""
    now = now or time.time()
    cache = home / "state" / "devices.json"
    got = fetch(cfg, run)
    if got["ok"]:
        try:
            tmp = cache.with_suffix(".tmp")
            tmp.write_text(json.dumps({"at": now, "by_ip": got["by_ip"]}, ensure_ascii=False))
            tmp.replace(cache)
        except OSError:
            pass
        return got
    try:
        old = json.loads(cache.read_text())
        if now - float(old["at"]) <= STALE_OK_SEC and old.get("by_ip"):
            age_h = int((now - float(old["at"])) / 3600)
            stale = {ip: dict(e, stale_h=age_h) for ip, e in old["by_ip"].items()}
            return {"ok": True, "status": f"沿用 {age_h} 小时前读到的表(这次:{got['status']})", "by_ip": stale}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return got


def dhcp_name(ip: str, run) -> str:
    """Reverse lookup via the router's dnsmasq (the server resolves through the router) -> DHCP hostname; "" if none."""
    try:
        rc, out, _ = run(["getent", "hosts", ip], timeout=5)
    except Exception:  # noqa: BLE001
        return ""
    f = (out or "").split()
    return f[1].rstrip(".") if not rc and len(f) >= 2 and f[0] == ip else ""


def lan_ips(details, subnet: str = "10.0.1.0/24") -> list[str]:
    """LAN IPs appearing in alert details (deduped in order; string values only, nested included)."""
    net = ipaddress.ip_network(subnet)
    found: list[str] = []

    def walk(v):
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)
        elif isinstance(v, str):
            for m in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", v):
                try:
                    a = ipaddress.ip_address(m)
                except ValueError:
                    continue
                if a in net and m not in found:
                    found.append(m)
    walk(details)
    return found


def label(ip: str, table: dict, run=None) -> str:
    """-> "name(IP,MAC)". No owner name -> DHCP hostname (allowlisted chars, truncated, marked untrusted); unknown to
    the router too -> just the IP with an explanation."""
    e = (table or {}).get(ip) or {}
    mac = e.get("mac") or ""
    tail = f"({ip},{mac})" if mac else f"({ip})"
    note = f"〔按 {e['stale_h']} 小时前的路由器表,IP 可能已换设备〕" if "stale_h" in e else ""
    own = safe_owner_name(e.get("name") or "")
    if own:
        return own + tail + note
    dn = safe_dhcp_name(e.get("dhcp_name") or "") or (safe_dhcp_name(dhcp_name(ip, run)) if run else "")
    if dn:
        return f"{dn}{tail}{DHCP_NOTE}{note}"
    if mac or e:            # Known to the router (MAC / old table) but no usable name: never say "not found"; keep MAC and stale note
        return f"{ip}{tail}〔路由器里没起名,设备也没报可用的名字〕{note}"
    return f"{ip}〔路由器租约 / ARP 里都查不到这台〕"


def labels(ips, table: dict, run=None) -> dict[str, str]:
    return {ip: label(ip, table, run) for ip in ips}
