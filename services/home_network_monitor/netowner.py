"""Ownership of outbound target IPs, so the triage and review models can characterise the traffic.

Motivating case: a laptop sent ~30 SYN_SENT every few tens of minutes, nearly all to 52.96.0.0/14 / 52.97.x on 443
(Microsoft Outlook / Office 365 mail), alongside normal ESTABLISHED 443 - benign Outlook client retries. Given only
bare IPs, the model could not tell and answered "uncertain", asking the owner to identify the device.

Two layers (decided in code, not from model memory):
1. KNOWN: public ranges of common big providers / clouds / CDNs (hand-maintained, covers the big ones only);
2. otherwise, Team Cymru's DNS interface for the ASN (`<reversed IP>.origin.asn.cymru.com` TXT -> AS number,
   `AS<n>.asn.cymru.com` TXT -> AS name), cached in `state/asn-cache.json` for 30 days; at most MAX_LOOKUPS per batch,
   unresolved ones are written as "未知" (unknown); never blocks triage.

Owner names / text lines are Chinese by design: they go into the Chinese triage prompt and the owner's push.
"""
from __future__ import annotations

import collections
import ipaddress
import json
import re
import time
from pathlib import Path

KNOWN = [
    ("微软 Office 365 / Outlook 邮件", ["52.96.0.0/14", "40.92.0.0/15", "40.96.0.0/13", "40.104.0.0/15",
                                       "40.107.0.0/16", "52.100.0.0/14", "104.47.0.0/17"]),
    ("微软 Teams / Office 365", ["52.112.0.0/14", "52.122.0.0/15"]),
    # 13.107 / 150.171 mix in shared front ends such as Azure Front Door (e.g. 13.107.246.x) that also serve third-party
    # tenants -> listed separately, not counted as Microsoft's own service
    ("微软 Office 365 / Azure Front Door 共享前端", ["13.107.0.0/16", "150.171.0.0/16"]),
    ("微软 Azure", ["20.0.0.0/8", "40.64.0.0/10", "52.224.0.0/11", "13.64.0.0/11", "104.40.0.0/13"]),
    ("Apple", ["17.0.0.0/8"]),
    ("Google", ["142.250.0.0/15", "172.217.0.0/16", "216.58.192.0/19", "74.125.0.0/16", "173.194.0.0/16",
                "209.85.128.0/17", "64.233.160.0/19", "108.177.0.0/17", "172.253.0.0/16", "8.8.8.0/24",
                "8.8.4.0/24"]),
    ("Google Cloud", ["34.64.0.0/10", "35.184.0.0/13", "35.192.0.0/12", "34.0.0.0/15"]),
    ("Cloudflare", ["104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "162.158.0.0/15", "188.114.96.0/20",
                    "173.245.48.0/20", "141.101.64.0/18", "108.162.192.0/18", "198.41.128.0/17",
                    "1.1.1.0/24", "1.0.0.0/24"]),
    ("Meta(Facebook / Instagram / WhatsApp)", ["157.240.0.0/16", "31.13.64.0/18", "179.60.192.0/22",
                                                "129.134.0.0/16"]),
    ("Akamai CDN", ["23.32.0.0/11", "23.192.0.0/11", "2.16.0.0/13", "184.24.0.0/13", "104.64.0.0/10"]),
    ("Netflix", ["45.57.0.0/17", "198.38.96.0/19", "108.175.32.0/20"]),
]
_KNOWN = [(name, ipaddress.ip_network(c)) for name, cs in KNOWN for c in cs]
#: Big providers' **own service** ranges: only these qualify as "client retry" targets. Generic cloud / CDN / shared
#: front ends (Azure, Azure Front Door, Google Cloud, Cloudflare, Akamai) do not: any tenant (malicious ones included)
#: runs there, so landing in them proves nothing about which client connects. Google front ends are excluded too:
#: App Engine / Firebase Hosting / Cloud Run custom domains share the GFE ranges.
CLIENT_SERVICES = {"微软 Office 365 / Outlook 邮件", "微软 Teams / Office 365", "Apple",
                   "Meta(Facebook / Instagram / WhatsApp)", "Netflix"}
CACHE_SEC = 30 * 86400
MAX_LOOKUPS = 12
#: Separate lookup budget for sweep targets (sweep_patterns): a ~208-IP data-centre sweep cannot reveal the hosting mix
#: from 12 lookups. Combined with reuse of Cymru's /24 prefixes (IPs in an already-resolved /24 are not re-queried),
#: 48 lookups roughly map the hosting providers of such a sweep.
SWEEP_LOOKUPS = 48
#: Coarsest prefix length reused for ownership (/24: the most specific globally routed size, so no other AS announces inside it)
PREFIX_REUSE_MIN = 24


def known(ip: str) -> str:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ""
    return next((name for name, net in _KNOWN if a.version == net.version and a in net), "")


def client_service(ip: str) -> str:
    """IP in a big provider's own service range -> owner name; generic cloud / CDN / unknown -> ""."""
    name = known(ip)
    return name if name in CLIENT_SERVICES else ""


def _txt(run, name: str) -> str:
    try:
        rc, out, _ = run(["dig", "+short", "+time=2", "+tries=1", "TXT", name], timeout=6)
    except Exception:  # noqa: BLE001
        return ""
    return "" if rc else (out or "").strip().splitlines()[0].strip('"') if (out or "").strip() else ""


def cymru_prefix(ip: str, run) -> tuple[str, str]:
    """-> (owner like "AS15169 GOOGLE", BGP prefix returned by Cymru like "8.8.8.0/24"); ("", "") if not found."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return "", ""
    if a.version != 4:
        return "", ""
    origin = _txt(run, ".".join(reversed(ip.split("."))) + ".origin.asn.cymru.com")
    m = re.match(r"\s*(\d+)", origin)
    if not m:
        return "", ""
    asn = m.group(1)
    parts = [x.strip() for x in origin.split("|")]
    prefix = ""
    if len(parts) > 1:
        try:
            net = ipaddress.ip_network(parts[1], strict=False)
            prefix = str(net) if net.version == 4 and a in net and net.prefixlen >= 8 else ""
        except ValueError:
            prefix = ""
    desc = _txt(run, f"AS{asn}.asn.cymru.com")
    name = desc.split("|")[-1].strip() if "|" in desc else ""
    return f"AS{asn} {name}".strip(), prefix


def cymru(ip: str, run) -> str:
    """-> e.g. "AS15169 GOOGLE"; "" if not found."""
    return cymru_prefix(ip, run)[0]


class Owners:
    """Cached ownership lookup; one instance = one triage batch (MAX_LOOKUPS is the per-batch cap)."""

    def __init__(self, home: Path | None, run, now: float | None = None):
        self.run, self.now = run, now or time.time()
        self.path = home / "state" / "asn-cache.json" if home else None
        self.lookups = 0
        self.sweep_lookups = 0
        try:
            self.cache = json.loads(self.path.read_text()) if self.path else {}
        except (OSError, ValueError):
            self.cache = {}

    def _fresh(self, key: str) -> dict | None:
        hit = self.cache.get(key)
        return hit if isinstance(hit, dict) and self.now - hit.get("at", 0) <= CACHE_SEC else None

    def _by_prefix(self, ip: str) -> str:
        """IP inside a cached Cymru BGP prefix (key pfx:<prefix>) -> that owner; the most specific wins. Never assumes a /24 shares an owner."""
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return ""
        best, plen = "", -1
        for key, v in self.cache.items():
            if not key.startswith("pfx:") or not isinstance(v, dict) or not v.get("owner"):
                continue
            if self.now - v.get("at", 0) > CACHE_SEC:
                continue
            try:
                net = ipaddress.ip_network(key[4:])
            except ValueError:
                continue
            if a.version == net.version and a in net and net.prefixlen > plen:
                best, plen = v["owner"], net.prefixlen
        return best

    def owner(self, ip: str, *, sweep: bool = False) -> str:
        """sweep=True: sweep target, uses the SWEEP_LOOKUPS budget. IPs inside an already-resolved BGP prefix reuse it."""
        k = known(ip)
        if k:
            return k
        hit = self._fresh(ip)
        if hit:
            return hit.get("owner") or "未知"
        got = self._by_prefix(ip)
        if got:
            return got
        used, cap = (self.sweep_lookups, SWEEP_LOOKUPS) if sweep else (self.lookups, MAX_LOOKUPS)
        if self.run is None or used >= cap:
            return "未知(本批没查)"
        if sweep:
            self.sweep_lookups += 1
        else:
            self.lookups += 1
        got, prefix = cymru_prefix(ip, self.run)
        self.cache[ip] = {"owner": got, "at": self.now}
        # Reuse only /24 (or more specific): the global table carries nothing finer than /24, so no other AS sits
        # inside it; a coarser prefix may contain more specific announcements by other ASNs, so never reuse those
        if got and prefix and ipaddress.ip_network(prefix).prefixlen >= PREFIX_REUSE_MIN:
            self.cache["pfx:" + prefix] = {"owner": got, "at": self.now}
        return got or "未知"

    def save(self) -> None:
        if not self.path:
            return
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cache, ensure_ascii=False))
            tmp.replace(self.path)
        except OSError:
            pass


CT_RE = re.compile(r"\b(tcp|udp)\b")
STATE_RE = re.compile(r"\b(ESTABLISHED|SYN_SENT|SYN_RECV|TIME_WAIT|CLOSE_WAIT|FIN_WAIT|LAST_ACK|CLOSE)\b")


def peers_from_conntrack(text: str, client: str) -> list[dict]:
    """Outbound flows initiated by client in the raw router conntrack text -> [{ip, port, state}] (public destinations only)."""
    out = []
    for line in (text or "").splitlines():
        src = re.findall(r"\bsrc=(\S+)", line)
        dst = re.findall(r"\bdst=(\S+)", line)
        if len(src) < 1 or len(dst) < 1 or src[0] != client:
            continue
        try:
            d = ipaddress.ip_address(dst[0])
        except ValueError:
            continue
        if not d.is_global or d.is_multicast:
            continue
        port = re.search(r"\bdport=(\d+)", line)
        sport = re.search(r"\bsport=(\d+)", line)
        proto = CT_RE.search(line)
        st = STATE_RE.search(line)
        out.append({"ip": dst[0], "port": int(port.group(1)) if port else None,
                    "sport": int(sport.group(1)) if sport else None,
                    "proto": proto.group(1) if proto else None,
                    "state": st.group(1) if st else (proto.group(1).upper() if proto else "?")})
    return out


def summarize(peers: list[dict], owners: Owners) -> list[dict]:
    """-> aggregated by owner: [{owner, flows, ips, ports{port: count}, states{state: count}}], largest first."""
    agg: dict[str, dict] = {}
    for p in peers:
        o = owners.owner(p["ip"])
        g = agg.setdefault(o, {"owner": o, "flows": 0, "ips": set(), "ports": collections.Counter(),
                               "states": collections.Counter()})
        g["flows"] += 1
        g["ips"].add(p["ip"])
        g["ports"][str(p.get("port"))] += 1
        g["states"][p.get("state") or "?"] += 1
    rows = sorted(agg.values(), key=lambda g: -g["flows"])
    return [{"owner": g["owner"], "flows": g["flows"], "distinct_ips": len(g["ips"]),
             "sample_ips": sorted(g["ips"])[:5], "ports": dict(g["ports"].most_common(5)),
             "states": dict(g["states"])} for g in rows]


def text_lines(by_client: dict[str, list[dict]], names: dict[str, str]) -> str:
    """A few Chinese lines for the prompt / push (Chinese by design)."""
    lines = []
    for ip, rows in by_client.items():
        if not rows:
            continue
        lines.append(f"{names.get(ip, ip)} 此刻的外连目标归属:")
        for r in rows[:6]:
            st = ",".join(f"{k} {v}" for k, v in r["states"].items())
            ports = ",".join(f"{k}×{v}" for k, v in r["ports"].items())
            lines.append(f"  - {r['owner']}:{r['flows']} 条 / {r['distinct_ips']} 个 IP,端口 {ports},状态 {st}")
    return "\n".join(lines)


#: "Single-source-port sweep" criterion: same protocol + remote port to at least this many distinct public IPs, from
#: at most SWEEP_MAX_SPORTS local source ports
SWEEP_MIN_IPS = 30
SWEEP_MAX_SPORTS = 2


_SUFFIX_RE = re.compile(r"\b(Pty|Ltd|Limited|Inc|LLC|SRL|S\.?A|GmbH|OU|SIA|B\.?V|AB|Corp|Corporation|Holdings?|Co)\b\.?",
                        re.I)


def org_name(owner: str, limit: int | None = 30) -> str:
    """"AS137409 GSLNETWORKS-AS-AP - GSL Networks Pty LTD, AU" -> "GSL Networks" (for web search: keeps only ASCII
    letters, digits, spaces, . and -, drops country code / company suffix, <= limit chars). Not "AS<n> ..." -> ""
    (never search arbitrary strings). limit=None does not truncate (provider identity needs the full name; cutting
    mid-word, e.g. "...Computer Syst", never matches web pages)."""
    m = re.match(r"\s*AS\d+\s+(.+)$", owner or "")
    if not m:
        return ""
    body = m.group(1)
    name = body.split(" - ", 1)[1] if " - " in body else body
    name = re.sub(r",\s*[A-Z]{2}\s*$", "", name)
    name = re.sub(r"[^A-Za-z0-9 .-]", " ", name)
    name = _SUFFIX_RE.sub(" ", name)
    return re.sub(r"\s+", " ", name).strip(" .-")[:limit].strip(" .-")


def _spread(ips) -> list[str]:
    """One representative per /24, round-robin across /16s (with a limited budget, first find which providers exist,
    then how many IPs each has)."""
    by16: dict[str, dict[str, str]] = {}
    for ip in sorted(ips):
        parts = ip.split(".")
        k16, k24 = (".".join(parts[:2]), ".".join(parts[:3])) if len(parts) == 4 else (ip, ip)
        by16.setdefault(k16, {}).setdefault(k24, ip)
    queues = [list(v.values()) for v in by16.values()]
    out = []
    while any(queues):
        for q in queues:
            if q:
                out.append(q.pop(0))
    return out


def sweep_patterns(peers: list[dict], owners: "Owners | None" = None) -> list[dict]:
    """-> [{proto, port, distinct_ips, src_ports, owners, owner_counts, unresolved}]: one (or two) local source ports
    fanning out to many distinct IPs on the same remote port. This is what VPN / game-booster clients look like when
    measuring node latency (e.g. ExpressVPN: one UDP source port -> ~208 data-centre hosts on 8900); compromised-host
    scans mostly use many ports / random source ports. owners = resolvable owners (unknown ones excluded);
    owner_counts = [[owner, IP count]] (largest first; the provider *mix* is what matches a VPN / game network);
    unresolved = number of IPs without a resolved owner."""
    groups: dict = {}
    for p in peers:
        if p.get("port") is None:
            continue
        g = groups.setdefault((p.get("proto") or "?", p["port"]), {"ips": set(), "sports": set()})
        g["ips"].add(p["ip"])
        if p.get("sport") is not None:
            g["sports"].add(p["sport"])
    out = []
    for (proto, port), g in sorted(groups.items(), key=lambda kv: -len(kv[1]["ips"])):
        if len(g["ips"]) < SWEEP_MIN_IPS or not g["sports"] or len(g["sports"]) > SWEEP_MAX_SPORTS:
            continue
        counts: collections.Counter = collections.Counter()
        if owners is not None:
            for ip in _spread(g["ips"]):                # one per /24 first, round-robin across /16s: spend budget on breadth
                owners.owner(ip, sweep=True)
            for ip in sorted(g["ips"]):
                o = owners.owner(ip, sweep=True)
                if o and not o.startswith("未知"):
                    counts[o] += 1
        out.append({"proto": proto, "port": port, "distinct_ips": len(g["ips"]), "src_ports": len(g["sports"]),
                    "owners": sorted(counts),
                    "owner_counts": [[o, n] for o, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))],
                    "unresolved": len(g["ips"]) - sum(counts.values())})
    return out
