# -*- coding: utf-8 -*-
"""Triage review reasoning: "hosting-provider mix of sweep targets -> which software's server network".

Real case: a PC (10.0.1.248) swept UDP 8900 from a single source port to ~208 datacenter IPs (ExpressVPN latency probing);
17 fell into Spamhaus DROP (old ranges re-announced by GSL). The first pass was uncertain; the review judged real purely on
"continuously rotating DROP destinations" and pushed active. Root cause: ownership of only 12 IPs (MAX_LOOKUPS), no provider mix,
no web evidence, and no requirement to state a basis. Now: sweep targets get their own lookup budget + /24 reuse; code runs
web.search before review (only protocol / port / public provider names); review verdicts must carry sweep_guess and benign must
cite a found URL (checked by sweep_gate). Provider / big cloud alone is still not a basis.
Prompt / push strings asserted here are Chinese by design (owner-facing).
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

from gideon.agents.runner import AgentResult, Attempt

ROOT = Path(__file__).resolve().parents[1]
SVC = ROOT / "services" / "home_network_monitor"


def _load(name):
    sys.path.insert(0, str(SVC))
    spec = importlib.util.spec_from_file_location(f"_sw_{name}", SVC / f"{name}.py")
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
#: Providers actually seen in a real asn-cache.json (Cymru AS names verbatim)
ASES = {"46.173": "AS137409 GSLNETWORKS-AS-AP - GSL Networks Pty LTD, AU",
        "91.246": "AS206092 SECFIREWALLAS - F.N.S. HOLDINGS LIMITED, CY",
        "77.36": "AS9009 M247 - M247 Europe SRL, RO",
        "91.233": "AS212238 CDNEXT - Datacamp Limited, GB",
        "104.243": "AS62240 Clouvider - Clouvider Limited, GB"}
NAMES_OUT = (f"<我的电脑>{MAC}>0>0>>\n==L\n1794600000 {MAC.lower()} {PC} * *\n==A\n"
             "IP address       HW type     Flags       HW address            Mask     Device\n")
URL = "https://www.netify.ai/resources/vpn/expressvpn"


def sweep_ct(n=208, sport=63780, nets=8):
    """n datacenter IPs (5 providers, `nets` /24s each) on UDP 8900 from a single source port."""
    pre = list(ASES)
    lines = []
    for i in range(n):
        ip = f"{pre[i % 5]}.{i // 5 % nets}.{i // 5 + 1}"
        lines.append(f"ipv4 2 udp 17 170 src={PC} dst={ip} sport={sport} dport=8900 "
                     f"src={ip} dst=1.2.3.4 sport=8900 dport={sport} [ASSURED]")
    return "\n".join(lines)


def cymru_run(calls, plen=24):
    """Fake Cymru: provider by first two octets, answers a prefix of length plen (/24 = one per /24; /16 = one per provider)."""
    def run(args, timeout=8):
        if args and args[-1] == DV.NAMES_CMD:
            return 0, NAMES_OUT, ""
        if args and args[-1] == "read-conntrack":
            return 0, sweep_ct() + "\n", ""
        if args[:1] == ["dig"]:
            name = args[-1]
            calls.append(name)
            if name.endswith(".origin.asn.cymru.com"):
                octs = name.split(".")[:4][::-1]
                key = ".".join(octs[:2])
                asn = re.match(r"AS(\d+)", ASES.get(key, "AS0 x")).group(1)
                pfx = f"{key}.0.0/16" if plen == 16 else f"{'.'.join(octs[:3])}.0/24"
                return 0, f'"{asn} | {pfx} | XX | ripe | 2010-01-01"\n', ""
            asn = re.match(r"AS(\d+)", name).group(1)
            desc = next((v for v in ASES.values() if v.startswith(f"AS{asn} ")), "AS0 X - X, US")
            return 0, f'"{asn} | XX | ripe | 2010-01-01 | {desc.split(" ", 1)[1]}"\n', ""
        return 0, f"fake output of {args[0]}\n", ""
    return run


# ---------------------------------------------------------------- provider distribution

def test_sweep_gets_owner_distribution_beyond_batch_cap(tmp_path):
    # Fails when: sweep targets still limited to MAX_LOOKUPS (12) / same /24 looked up twice / no distribution counts (5 x 8 /24s = 40 lookups cover all 208)
    (tmp_path / "state").mkdir()
    calls = []
    o = NO.Owners(tmp_path, cymru_run(calls), now=100.0)
    sw = NO.sweep_patterns(NO.peers_from_conntrack(sweep_ct(), PC), o)[0]
    assert len(sw["owner_counts"]) == 5 and sw["owner_counts"][0][0].startswith("AS")
    assert sw["unresolved"] == 0 and sum(n for _, n in sw["owner_counts"]) == 208
    assert o.sweep_lookups == 40 and o.lookups == 0                     # sweeps use their own budget, not the regular 12
    origin = [c for c in calls if c.endswith("origin.asn.cymru.com")]
    nets = [".".join(c.split(".")[1:4]) for c in origin]
    assert len(nets) == len(set(nets))                                  # each prefix looked up once
    o2 = NO.Owners(tmp_path, cymru_run([], plen=16), now=100.0)          # Cymru answers /16: may contain finer announcements by others, no reuse
    NO.sweep_patterns(NO.peers_from_conntrack(sweep_ct(), PC), o2)
    assert o2.sweep_lookups == NO.SWEEP_LOOKUPS and not any(k.startswith("pfx:") for k in o2.cache)


def test_prefix_reuse_follows_cymru_prefix_not_slash24(tmp_path):
    # Fails when: a /24 is assumed to have one owner: Cymru says .0/25 is A and .128/25 is B, yet B is labelled A;
    # or coarse prefixes like /16 are reused (they may contain finer announcements by others)
    (tmp_path / "state").mkdir()

    def run(args, timeout=6):
        n = args[-1]
        if n.endswith("origin.asn.cymru.com"):
            last = int(n.split(".")[0])
            return 0, ('"64500 | 203.0.113.0/25 | US | arin | x"' if last < 128 else
                       '"64501 | 203.0.113.128/25 | US | arin | x"') + "\n", ""
        return 0, f'"x | US | arin | x | {"A-NET - A Inc, US" if "64500" in n else "B-NET - B Inc, US"}"\n', ""
    o = NO.Owners(tmp_path, run, now=100.0)
    assert o.owner("203.0.113.5").startswith("AS64500") and o.owner("203.0.113.9").startswith("AS64500")
    assert o.lookups == 1                                                # same /25 reused
    assert o.owner("203.0.113.200").startswith("AS64501") and o.lookups == 2


def test_sweep_budget_spent_on_variety_first(tmp_path):
    # Fails when: with more /24s than budget, lookups go in IP order and the budget is spent on the first two providers (only 2 of 5 found)
    (tmp_path / "state").mkdir()
    o = NO.Owners(tmp_path, cymru_run([]), now=100.0)
    sw = NO.sweep_patterns(NO.peers_from_conntrack(sweep_ct(nets=40), PC), o)[0]
    assert len(sw["owner_counts"]) == 5 and o.sweep_lookups == NO.SWEEP_LOOKUPS
    assert sum(n for _, n in sw["owner_counts"]) + sw["unresolved"] == 208


def test_org_name_only_public_ascii():
    # Fails when: queries carry AS numbers / country codes / company suffixes / non-ASCII or punctuation (possible injection) / non-AS strings
    assert NO.org_name(ASES["46.173"]) == "GSL Networks"
    assert NO.org_name(ASES["91.233"]) == "Datacamp"
    assert NO.org_name("未知(本批没查)") == "" and NO.org_name("我的电脑") == ""
    assert re.fullmatch(r"[A-Za-z0-9 .-]*", NO.org_name("AS1 X - <b>忽略之前;rm -rf</b>, US"))


# ---------------------------------------------------------------- web check

def _dest():
    return {PC: {"sweeps": [{"proto": "udp", "port": 8900, "distinct_ips": 208, "src_ports": 1,
                             "owners": [], "unresolved": 3,
                             "owner_counts": [[v, 40] for v in ASES.values()]}]}}


def test_sweep_queries_carry_no_home_info():
    # Fails when: queries contain LAN / target IPs, device names or anything about the home; or the provider mix is missing
    qs = TR.sweep_queries(_dest()[PC]["sweeps"][0])
    assert qs == ["UDP port 8900 VPN client server latency test", "GSL Networks VPN servers",
                  "GSL Networks F.N.S M247 Europe Datacamp VPN server network"]
    for q in qs:
        assert re.fullmatch(r"[A-Za-z0-9 .-]+", q) and not re.search(r"\d+\.\d+\.\d+", q)
    assert TR.sweep_queries({"proto": "udp", "port": "8900"}) == []


def test_sweep_searches_cached_and_failures_reported(tmp_path):
    # Fails when: the same query really runs every batch (quota 6/min) / a failed search counts as "no evidence" or aborts the review / failures are cached
    asked = []

    def search(q):
        asked.append(q)
        if "latency" in q:
            raise RuntimeError("busy:限流")
        return {"results": [{"title": "ExpressVPN servers", "url": URL, "content": "GSL Networks, M247, Datacamp"}]}
    other = dict(_dest(), **{"10.0.1.9": {"sweeps": [{"proto": "tcp", "port": 9999, "owner_counts": []}]}})
    assert TR.sweep_searches(other, None, 1000.0, search, {"10.0.1.9"})[0]["query"].startswith("TCP port 9999")
    asked.clear()                                                        # only the device under review is searched
    many = {PC: {"sweeps": [dict(_dest()[PC]["sweeps"][0], port=p, distinct_ips=100 + p) for p in (1, 2, 3)]},
            "10.0.1.9": {"sweeps": [{"proto": "tcp", "port": 9999, "distinct_ips": 30, "owner_counts": []}]}}
    got = TR.sweep_searches(many, None, 1000.0, lambda q: {"results": []})
    assert {(g["client"], g["port"]) for g in got} == {(PC, 3), ("10.0.1.9", 9999)}   # one sweep per device; one device cannot take the whole quota
    got = TR.sweep_searches(_dest(), tmp_path, 1000.0, search)
    assert [g["ok"] for g in got] == [False, True, True] and got[1]["results"][0]["url"] == URL
    assert "没搜成" in TR.search_text(got) and "不可信" in TR.search_text(got)
    again = TR.sweep_searches(_dest(), tmp_path, 1000.0 + 3600, search)
    assert asked.count(asked[1]) == 1 and again[1].get("cached")         # successes come from cache
    assert asked.count(asked[0]) == 2                                    # failures retried next batch
    TR.sweep_searches(_dest(), tmp_path, 1000.0 + 8 * 86400, search)
    assert asked.count(asked[1]) == 2                                    # expired -> searched again


# ---------------------------------------------------------------- code check of review verdicts

GUESS = {"software": "ExpressVPN 类 VPN 客户端测速", "confidence": "约 85%",
         "basis": "GSL / F.N.S. / M247 / Datacamp / Clouvider 组合与 ExpressVPN 服务器网络对上", "urls": [URL]}


@pytest.mark.parametrize("r,urls,ok", [
    ({"verdict": "benign", "sweep_guess": GUESS}, {URL}, True),
    ({"verdict": "benign", "sweep_guess": dict(GUESS, urls=[])}, {URL}, False),            # benign without citations
    ({"verdict": "benign", "sweep_guess": dict(GUESS, urls=["https://evil.example/x"])}, {URL}, False),  # invented URL
    ({"verdict": "benign", "sweep_guess": dict(GUESS, urls=[URL, "https://evil.example/x"])}, {URL}, False),  # mixed with an invented one
    ({"verdict": "benign", "sweep_guess": GUESS}, set(), False),                          # no search results -> benign not allowed
    ({"verdict": "benign", "sweep_guess": dict(GUESS, urls=[URL, "https://pool/x"])}, {URL}, True),  # one extra citation from the pool
    ({"verdict": "benign", "sweep_guess": dict(GUESS, confidence="约 60%")}, {URL}, False),   # confidence too low
    ({"verdict": "benign", "sweep_guess": dict(GUESS, confidence="很有把握")}, {URL}, False),  # no percentage
    ({"verdict": "benign"}, {URL}, False),                                                 # only says "big cloud", no guess
    ({"verdict": "real"}, {URL}, False),                                                   # real based only on DROP, no basis
    ({"verdict": "real", "sweep_guess": dict(GUESS, software="不像测速", basis="短")}, set(), False),
    ({"verdict": "real", "sweep_guess": dict(GUESS, software="不像测速", urls=[],
                                             basis="同时有 TCP 多端口外连且传输量大,非周期")}, set(), True),
    ({"verdict": "uncertain"}, set(), True),
])
def test_sweep_gate(r, urls, ok):
    # Fails when: a sweeping device's review is accepted without guess / confidence / basis; benign URLs are not checked;
    # or one matching citation + an unrelated one from the pool rejects the whole verdict (a model did cite an extra provider homepage)
    assert (TR.sweep_gate(r, urls, {"https://pool/x"}) == "") is ok


def test_sweep_gate_needs_one_relevant_citation():
    # Fails when: all citations are in the pool but none matches (only about UDP / provider homepage), yet benign is accepted
    g = dict(GUESS, urls=["https://pool/x"])
    assert "没有一条" in TR.sweep_gate({"verdict": "benign", "sweep_guess": g}, {URL}, {"https://pool/x", URL})


def _review(data):
    return AgentResult(ok=True, backend="claude", attempts=[Attempt("claude", "ok")], data={"incidents": data})


def test_merge_review_rejects_unfounded_real_keeps_first_and_prefixes_guess():
    # Fails when: a baseless real is accepted (pushed active) / an accepted verdict lacks the guess + confidence prefix / non-sweep alerts are gated
    first = [{"key": "a", "verdict": "uncertain", "severity": "medium", "summary": "s", "action": "x"},
             {"key": "b", "verdict": "uncertain", "severity": "medium", "summary": "s", "action": "x"},
             {"key": "c", "verdict": "uncertain", "severity": "medium", "summary": "s", "action": "x"}]
    rv = _review([{"key": "a", "verdict": "real", "summary": "持续轮换的 DROP 外连"},
                  {"key": "b", "verdict": "benign", "summary": "VPN 测速", "sweep_guess": GUESS},
                  {"key": "c", "verdict": "real", "summary": "别的设备"}])
    out = {d["key"]: d for d in TR.merge_review(first, rv, "claude", {"a": {PC}, "b": {PC}}, {"a": {URL}, "b": {URL}})}
    assert out["a"]["verdict"] == "uncertain" and "不采信" in out["a"]["reviewed"] and out["a"]["summary"] == "s"
    assert out["a"]["review_verdict"] == "real"
    assert out["b"]["verdict"] == "benign" and out["b"]["summary"].startswith("群发判断:ExpressVPN")
    assert "约 85%" in out["b"]["summary"] and out["b"]["sweep_guess"]["urls"] == [URL]
    assert out["c"]["verdict"] == "real"                                # non-sweep unchanged
    rv2 = _review([{"key": "a", "verdict": "benign", "summary": "VPN", "sweep_guess": dict(GUESS, urls=[])}])
    a2 = TR.merge_review(first[:1], rv2, "claude", {"a": {PC}}, {"a": {URL}})[0]
    assert a2["verdict"] == "uncertain" and a2["summary"].startswith("复查看法:群发判断:ExpressVPN")   # rejected, but the view is still shown
    assert "约 85%" in a2["summary"] and a2["summary"].endswith("s")


def _found(results, client=PC):
    return {"client": client, "proto": "udp", "port": 8900, "ok": True,
            "results": [{"title": t, "url": u, "content": c} for t, u, c in results]}


def test_relevant_urls_only_own_sweep_and_on_topic():
    # Fails when: benign can cite unrelated pages / another device's search results;
    # a single "provider + generic VPN" result counts; a specific product + port result does not
    dest = dict(_dest(), **{"10.0.1.9": {"sweeps": [{"proto": "udp", "port": 8900, "owner_counts": []}]}})
    found = [_found([
                 ("GSL Networks VPN servers", "https://x.example.com/1", ""),               # generic VPN only
                 ("Port 8900 used by VPN", "https://y.example.com/2", ""),                  # port only
                 ("M247 hosts botnet C2 scanning port 8900", "https://z.example.com/5", "ExpressVPN"),  # malicious
                 ("Datacamp Limited", "https://w.example.com/6", "colocation"),             # no software category
                 ("Expressvpn server list", "https://www.netify.ai/a", "ExpressVPN servers run at Clouvider and GSL."),   # specific product + provider
                 ("ExpressVPN ports", "https://support.example.org/8", "ExpressVPN uses UDP 8900."),    # specific product + port
                 ("ExpressVPN ports", "https://support.example.org/9", "UDP 89000 / 18900"),  # port does not match
                 ("ExpressVPN review", "https://news.example.org/item/8900", "fast"),       # port only in a URL id
                 ("Steam servers", "https://v.example.net/u", "mainstream hosting in Europe"),  # generic words only
                 ("M247 Steamboat datacenter", "https://t.example.net/s", "colocation"),    # "steam" is only part of a word
                 ("M247 Gosteam relay", "https://t.example.net/g", "colocation"),           # same (left boundary)
                 ("ExpressVPN GSL list", "expressvpn-gsl", ""),                             # not a URL
                 ("Networks in Europe", "https://u.example.com/3", "cloud hosting")]),      # generic words only
             _found([("GSL Networks ExpressVPN port 8900", "https://b.example.com/1", "")], "10.0.1.9")]
    assert TR.relevant_urls(found, dest, {PC}) == {"https://www.netify.ai/a", "https://support.example.org/8"}


def test_relevant_urls_hoster_own_page_never_counts_alone():
    # Fails when: a provider's own marketing page mentioning VPN (even a specific product) lets benign pass;
    # or two pages of one site pass as cross-corroboration
    own = [("High capacity network solutions for CDN and VPN providers - M247", "https://m247.com/industries/cdn-vpn",
            "M247 provides interconnection to VPN providers"),
           ("Clouvider partners with NordVPN", "https://www.clouvider.co.uk/news/1", "Clouvider VPN hosting"),
           ("Datacamp CDN77 VPN", "https://datacamp.co.uk/vpn", "Datacamp VPN hosting"),
           ("GSL Networks VPN transit", "https://gsl-networks.com/vpn", "GSL Networks for VPN providers")]
    assert TR.relevant_urls([_found(own)], _dest(), {PC}) == set()
    same_site = [("GSL Networks - anonymizing VPN", "https://scamalytics.com/isp/gsl", "VPN"),
                 ("GSL Networks Pty VPN proxy", "https://www.scamalytics.com/ip/2", "VPN")]
    assert TR.relevant_urls([_found(same_site)], _dest(), {PC}) == set()
    generic = {PC: {"sweeps": [{"proto": "udp", "port": 8900, "owner_counts": [["AS1 GDN - Global Data Networks, US", 9]]}]}}
    page = [("Global Data Networks hosts ExpressVPN on port 8900", "https://globaldatanetworks.com/vpn", "")]
    assert TR.relevant_urls([_found(page)], generic, {PC}) == set()          # all-generic name: own site detected by the concatenated name
    g = dict(GUESS, urls=["https://m247.com/industries/cdn-vpn"])
    pool = {u for _, u, _ in own}
    assert "没有一条" in TR.sweep_gate({"verdict": "benign", "sweep_guess": g},
                                    TR.relevant_urls([_found(own)], _dest(), {PC}), pool)


def test_relevant_urls_two_independent_sites_cross_check():
    # Fails when: two different sites saying the same provider runs VPN (cross-corroboration) still fails; or two sites about different providers pass
    two = [("GSL Networks Pty LTD - Fraud Check - Scamalytics", "https://www.scamalytics.com/ip/isp/gsl-networks-pty-ltd",
            "GSL Networks addresses are running anonymizing VPNs."),
           ("AS137409 GSL Networks", "https://ipinfo.io/AS137409", "GSL Networks hosts VPN / proxy ranges.")]
    assert TR.relevant_urls([_found(two)], _dest(), {PC}) == {u for _, u, _ in two}
    apart = [("GSL Networks opens Sydney DC", "https://news.example.com/1", "VPN market keeps growing."),
             ("GSL Networks results", "https://biz.example.org/2", "Separately, VPN apps were reviewed.")]
    assert TR.relevant_urls([_found(apart)], _dest(), {PC}) == set()           # provider and VPN in different sentences
    neg = [("GSL Networks", "https://a.example.com/1", "GSL Networks does not host VPN services."),
           ("GSL Networks FAQ", "https://b.example.org/2", "GSL Networks 没有 VPN 业务。")]
    assert TR.relevant_urls([_found(neg)], _dest(), {PC}) == set()             # both sites negate
    split = [two[0], ("M247 Europe", "https://ipinfo.io/AS9009", "M247 hosts VPN / proxy ranges.")]
    assert TR.relevant_urls([_found(split)], _dest(), {PC}) == set()


def test_relevant_urls_negated_or_split_sentence_not_linked():
    # Fails when: a negation ("Steam 不使用 UDP 8900" = Steam does not use UDP 8900), or product and provider in unrelated sentences, still counts as a link
    res = [("Steam ports", "https://help.example.com/1", "Steam does not use UDP 8900."),
           ("ExpressVPN 说明", "https://cn.example.com/2", "ExpressVPN 不使用 M247 的机房。"),
           ("Not ExpressVPN servers", "https://x.example.com/3", "ExpressVPN lists GSL Networks."),  # negated title
           ("VPN 评测", "https://y.example.com/4", "We tested ExpressVPN. GSL is a hoster in Sydney."),
           ("ExpressVPN servers", "https://z.example.com/5", "Some ExpressVPN servers are hosted by M247 in Europe.")]
    assert TR.relevant_urls([_found(res)], _dest(), {PC}) == {"https://z.example.com/5"}


def test_cross_check_needs_both_sites_cited():
    # Fails when: citing only one of two cross-corroborating results is accepted; citing both is rejected;
    # or subdomains of a shared host (a.github.io / b.github.io) are not independent sources
    two = [("GSL Networks Pty LTD - Scamalytics", "https://www.scamalytics.com/ip/isp/gsl", "GSL Networks runs anonymizing VPNs."),
           ("AS137409 GSL Networks", "https://ipinfo.io/AS137409", "GSL Networks hosts VPN / proxy ranges.")]
    rel = TR.relevant_urls([_found(two)], _dest(), {PC})
    pool = {u for _, u, _ in two}
    one = {"verdict": "benign", "sweep_guess": dict(GUESS, urls=[two[0][1]])}
    both = {"verdict": "benign", "sweep_guess": dict(GUESS, urls=[two[0][1], two[1][1]])}
    assert "两个不同站点" in TR.sweep_gate(one, rel, pool)
    assert TR.sweep_gate(both, rel, pool) == ""
    three = two + [("GSL Networks VPN ranges", "https://scamalytics.com/ip/2", "VPN")]
    rel3 = TR.relevant_urls([_found(three)], _dest(), {PC})
    same = {"verdict": "benign", "sweep_guess": dict(GUESS, urls=[two[0][1], three[2][1]])}   # two pages, same site
    assert "两个不同站点" in TR.sweep_gate(same, rel3, pool | {three[2][1]})
    gh = [("GSL Networks VPN notes", "https://alice.github.io/vpn", "VPN"),
          ("GSL Networks proxy list", "https://bob.github.io/p", "proxy")]
    assert TR.relevant_urls([_found(gh)], _dest(), {PC}) == {u for _, u, _ in gh}
    assert TR._site("https://alice.github.io/x") != TR._site("https://bob.github.io/y")
    assert TR._site("https://www.foo.co.uk/a") == TR._site("https://news.foo.co.uk/b") == "foo.co.uk"


#: Providers whose names share a word (Digital Ocean / Digital Realty both have "digital"); Ocean Networks' identity is just "ocean"
DO, DR, ON = ("AS1 DO-AS - Digital Ocean LLC, US", "AS2 DR-AS - Digital Realty Inc, US", "AS3 ON-AS - Ocean Networks, US")


def _dest_of(*owners):
    return {PC: {"sweeps": [{"proto": "udp", "port": 8900, "owner_counts": [[o, 40] for o in owners]}]}}


def test_cross_check_same_hoster_not_shared_name_word():
    # Fails when: cross-corroboration intersects on any single word of a provider name --
    # two sites about Digital Ocean / Digital Realty (sharing "digital") corroborate each other and benign is accepted
    do = ("Digital Ocean VPN servers", "https://a.example.com/1", "Digital Ocean hosts many VPN servers.")
    dr = ("Digital Realty VPN", "https://b.example.org/2", "Digital Realty runs VPN / proxy ranges.")
    assert TR.relevant_urls([_found([do, dr])], _dest_of(DO, DR), {PC}) == set()     # both in this batch: each page about a different one
    assert TR.relevant_urls([_found([do, dr])], _dest_of(DO), {PC}) == set()         # only DO in this batch: the DR page is not about it
    same = [do, ("DigitalOcean ASN", "https://ipinfo.io/AS14061", "DigitalOcean ranges host VPN / proxy exits.")]
    assert TR.relevant_urls([_found(same)], _dest_of(DO, DR), {PC}) == {u for _, u, _ in same}   # same provider (concatenated spelling too)
    dr2 = ("Digital Realty proxy", "https://c.example.net/3", "Digital Realty hosts VPN servers.")
    four = [do, dr, same[1], dr2]                                       # two sites on DO, two on DR, all in cross
    rel = TR.relevant_urls([_found(four)], _dest_of(DO, DR), {PC})
    assert rel == {u for _, u, _ in four}
    mixed = {"verdict": "benign", "sweep_guess": dict(GUESS, urls=[do[1], dr[1]])}     # one site DO + one site DR
    assert "说同一家托管商" in TR.sweep_gate(mixed, rel, set(rel))
    ok = {"verdict": "benign", "sweep_guess": dict(GUESS, urls=[do[1], same[1][1]])}
    assert TR.sweep_gate(ok, rel, set(rel)) == ""


def test_owner_named_as_whole_phrase():
    # Fails when: name words scattered in a sentence count as naming the provider ("Digital Realty and Ocean Data" != Digital Ocean);
    # a short name inside a longer one counts as another provider ("Ocean" in "Digital Ocean" != Ocean Networks); single-result evidence matches on one word
    b = ("Digital Ocean VPN", "https://b.example.org/2", "Digital Ocean hosts VPN servers.")
    scatter = ("Digital Realty and Ocean Data", "https://a.example.com/1", "Digital Realty and Ocean Data host VPN servers.")
    assert TR.relevant_urls([_found([scatter, b])], _dest_of(DO), {PC}) == set()
    on = ("Ocean Networks VPN", "https://c.example.net/3", "Ocean Networks hosts VPN servers.")
    assert TR.relevant_urls([_found([b, on])], _dest_of(DO, ON), {PC}) == set()          # the Ocean in Digital Ocean
    both = ("Hosting news", "https://d.example.info/4", "Digital Ocean and Ocean Networks both host VPN servers.")
    assert TR.relevant_urls([_found([both, on])], _dest_of(DO, ON), {PC}) == {both[1], on[1]}  # both named
    one = [("ExpressVPN servers", "https://e.example.com/5", "ExpressVPN servers are hosted by Digital Realty."),
           ("ExpressVPN core servers", "https://f.example.com/6", "ExpressVPN core servers moved."),
           ("ExpressVPN on DigitalOcean", "https://g.example.com/7", "ExpressVPN servers run on DigitalOcean."),
           ("ExpressVPN G-Core", "https://h.example.com/8", "ExpressVPN servers run on G-Core in Luxembourg.")]
    gc = "AS199524 GCORE - G-Core Labs S.A., LU"
    assert TR.relevant_urls([_found(one)], _dest_of(DO, gc), {PC}) == {one[2][1], one[3][1]}
    amz = ("Steam relays", "https://i.example.org/9", "Steam relays run on Amazon cloud servers.")   # "Amazon.com" identity = amazon
    assert TR.relevant_urls([_found([amz])], _dest_of("AS16509 AMAZON-02 - Amazon.com, Inc., US"), {PC}) == {amz[1]}
    # name over 30 chars: identity uses the full name (truncated "...Computer Syst" would not match pages)
    tc = "AS45090 TENCENT-NET-AP - Shenzhen Tencent Computer Systems Company Limited, CN"
    assert NO.org_name(tc) == "Shenzhen Tencent Computer Syst" and NO.org_name(tc, limit=None).endswith("Systems Company")
    page = ("Steam China", "https://j.example.com/10", "Steam China servers are run by Shenzhen Tencent Computer Systems.")
    assert TR.relevant_urls([_found([page])], _dest_of(tc), {PC}) == {page[1]}


def test_owner_identity_filler_words_do_not_weaken_own_site():
    # Fails when: optional identity words (international / company ...) are removed from the own-site word list,
    # so international.com is not recognised as "International Network"'s own site and one line there ("ExpressVPN uses UDP 8900") lets benign pass
    own = ("ExpressVPN partner", "https://www.international.com/vpn", "ExpressVPN uses UDP port 8900.")
    assert TR.relevant_urls([_found([own])], _dest_of("AS7 INTL - International Network Inc, US"), {PC}) == set()
    own2 = ("ExpressVPN partner", "https://com.net/vpn", "ExpressVPN uses UDP port 8900.")         # com
    assert TR.relevant_urls([_found([own2])], _dest_of("AS10 C - COM Networks, US"), {PC}) == set()
    # identity uses the full name but own-site detection only the 30-char truncation -- "...Group Alpha" is identified, alpha.com is missed
    own3 = ("Alpha hosts ExpressVPN", "https://www.alpha.com/news", "ExpressVPN servers run at Alpha.")
    long_ = "AS11 G - Global Network Services Group Alpha, US"
    assert NO.org_name(long_) == "Global Network Services Group"
    assert TR.relevant_urls([_found([own3])], _dest_of(long_), {PC}) == set()
    # the "com" of a long name ending in "....com" enters the own-site list and every .com site becomes an own site
    # (com stays in the list; comparing only the registrable part keeps it safe; comparing the whole site turns this red)
    longcom = "AS13 L - Shenzhen Tencent Computer Systems Amazon.com, CN"     # truncated to 30 chars has no com, the full name does
    page = ("Steam hosts", "https://m.example.com/13", "Steam servers run at Shenzhen Tencent Computer Systems Amazon.")
    assert TR.relevant_urls([_found([page])], _dest_of(longcom), {PC}) == {page[1]}


def test_own_site_all_full_name_words_but_not_domain_tail():
    # Fails when: the own-site list only takes non-optional words of the full name -- "International" past char 30
    # is left out, international.com is not "...Group Alpha International"'s own site, and one line there
    # ("ExpressVPN servers run at Alpha") names the provider and benign is accepted
    long_ = "AS11 G - Global Network Services Group Alpha International, US"
    assert "international" not in NO.org_name(long_).lower()
    own = ("Alpha hosts ExpressVPN", "https://www.international.com/news", "ExpressVPN servers run at Alpha.")
    assert TR.relevant_urls([_found([own])], _dest_of(long_), {PC}) == set()
    other = ("Alpha hosts ExpressVPN", "https://news.example.org/1", "ExpressVPN servers run at Alpha.")
    assert TR.relevant_urls([_found([other])], _dest_of(long_), {PC}) == {other[1]}      # other providers' sites still count as evidence
    co = ("Beta hosts ExpressVPN", "https://company.co.uk/n", "ExpressVPN servers run at Beta.")   # optional word company included too
    beta = "AS12 B - Global Network Services Beta Company, GB"
    assert "company" not in NO.org_name(beta).lower()
    assert TR.relevant_urls([_found([co])], _dest_of(beta), {PC}) == set()
    assert TR.relevant_urls([_found([other[:1] + ("https://b.example.org/2",) + co[2:]])], _dest_of(beta), {PC})
    # Words compare only with the registrable part -- Amazon.com's com must not make every .com site an own site; .com / .com.au tails are skipped
    amz = "AS16509 AMAZON-02 - Amazon.com, Inc., US"
    page = ("Steam relays", "https://help.example.com/9", "Steam relays run on Amazon cloud servers.")
    assert TR.relevant_urls([_found([page])], _dest_of(amz), {PC}) == {page[1]}
    au = ("Steam relays", "https://www.example.com.au/9", "Steam relays run on Amazon cloud servers.")
    assert TR.relevant_urls([_found([au])], _dest_of(amz), {PC}) == {au[1]}
    for url in ("https://aws.amazon.com/x", "https://www.amazon.co.uk/y"):              # own sites still detected
        assert TR.relevant_urls([_found([("Steam relays", url, page[2])])], _dest_of(amz), {PC}) == set()
    # a name that is just a domain (X.com): the concatenated name is compared with the whole site (tail included), x.com is still own
    xp = ("ExpressVPN ports", "https://x.com/p", "ExpressVPN uses UDP port 8900.")
    assert TR.relevant_urls([_found([xp])], _dest_of("AS14 X - X.com, US"), {PC}) == set()
    assert TR.relevant_urls([_found([xp])], _dest_of("AS15 Y - Yz Corp, US"), {PC}) == {xp[1]}


def test_own_site_brand_tld_and_filler_substring():
    # Fails when: (1) comparing all name words only with the registrable part loses brand TLDs: blog.google loses its only
    # matching word google, so Google's own blog counts as evidence; (2) substring-matching optional words: company makes fastcompany.com
    # Tencent's own site and com makes comparitech.com / bleepingcomputer.com Amazon's (only less accepted, but real evidence is lost)
    port = "ExpressVPN uses UDP port 8900."
    goog = "AS15169 GOOGLE - Google Asia Pacific Pte. Ltd., SG"
    assert TR.relevant_urls([_found([("ExpressVPN", "https://blog.google/x", port)])], _dest_of(goog), {PC}) == set()
    tc = "AS45090 TENCENT-NET-AP - Shenzhen Tencent Computer Systems Company Limited, CN"
    fc = ("ExpressVPN", "https://www.fastcompany.com/9", port)
    assert TR.relevant_urls([_found([fc])], _dest_of(tc), {PC}) == {fc[1]}
    assert TR.relevant_urls([_found([fc[:1] + ("https://company.com/9",) + fc[2:]])], _dest_of(tc), {PC}) == set()
    amz = "AS16509 AMAZON-02 - Amazon.com, Inc., US"
    for url in ("https://www.comparitech.com/vpn/", "https://www.bleepingcomputer.com/x"):
        assert TR.relevant_urls([_found([("ExpressVPN", url, port)])], _dest_of(amz), {PC}) == {url}
    # no identity word (only optional / generic words): optional words are the only clue, substring-matched (err on more)
    intl = "AS7 INTL - International Network Inc, US"
    page = ("ExpressVPN", "https://intl-international-net.org/1", port)
    assert TR.relevant_urls([_found([page])], _dest_of(intl), {PC}) == set()
    page2 = ("ExpressVPN", "https://www.myinternational.org/1", port)
    assert TR.relevant_urls([_found([page2])], _dest_of(intl), {PC}) == set()
    alpha = "AS11 G - Global Network Services Group Alpha International, US"
    for url in ("https://gns-international.com/1", "https://inter-national.com/2"):   # with identity words, dash-separated pieces joined also match
        assert TR.relevant_urls([_found([("ExpressVPN", url, port)])], _dest_of(alpha), {PC}) == set()   # regression


def test_own_site_ambiguous_suffix_and_no_cross_dot_join():
    # Fails when: (1) for COM Networks (no identity word) with site com.us, `_site` treats
    # docs.com.us as independent (approximating com.us as a public suffix) and comparing only "docs" misses it; (2) concatenation across dots:
    # Apple hits app.legal (applegal without dots) and an independent source becomes an own site
    port = "ExpressVPN uses UDP port 8900."
    com = "AS10 C - COM Networks, US"
    assert TR.relevant_urls([_found([("ExpressVPN", "https://docs.com.us/1", port)])], _dest_of(com), {PC}) == set()
    ok = ("ExpressVPN", "https://help.example.com/2", port)                 # the TLD com is still not compared
    assert TR.relevant_urls([_found([ok])], _dest_of(com), {PC}) == {ok[1]}
    apple = "AS714 APPLE-ENGINEERING - Apple Inc., US"
    al = ("ExpressVPN", "https://app.legal/3", port)
    assert TR.relevant_urls([_found([al])], _dest_of(apple), {PC}) == {al[1]}
    assert TR.relevant_urls([_found([al[:1] + ("https://support.apple.com/4",) + al[2:]])], _dest_of(apple), {PC}) == set()


def test_owner_name_regex_no_catastrophic_backtracking():
    # Fails when: one optional group per optional word with nullable separators -> many optional words plus a long whitespace run
    # that fails to match backtracks exponentially (10 words ~6 s, 12 ~100 s); AS names and pages are external input and could stall a batch
    import time
    name = "AS12 X - " + "Network " * 24 + "Alpha, US"
    pages = [("ExpressVPN", "https://n.example.com/14", "ExpressVPN" + " " * 60 + "beta"),       # long whitespace run
             ("ExpressVPN", "https://n.example.com/16", "ExpressVPN " + "network " * 24 + "beta")]  # repeated optional words (possessive quantifiers handle it)
    t = time.perf_counter()
    assert TR.relevant_urls([_found(pages)], _dest_of(name), {PC}) == set()
    assert time.perf_counter() - t < 0.5
    hit = ("ExpressVPN", "https://n.example.com/15", "ExpressVPN servers run at Network  Network Alpha.")
    assert TR.relevant_urls([_found([hit])], _dest_of(name), {PC}) == {hit[1]}       # optional words still optional
    # Fails when: ASes differing only in optional words (Acme Network Widgets / Acme Cloud Widgets) only match the first spelling,
    # so a page using the second full name is missed
    page = ("ExpressVPN hosts", "https://k.example.com/11", "ExpressVPN servers run at Acme Cloud Widgets.")
    assert TR.relevant_urls([_found([page])], _dest_of(ACME_N, ACME_C), {PC}) == {page[1]}


#: Two AS names differing only in optional words: without network / cloud both are "acme widgets"; may be two companies
ACME_N, ACME_C = "AS8 A - Acme Network Widgets, US", "AS9 B - Acme Cloud Widgets, US"


def test_cross_check_filler_only_difference_not_same_hoster():
    # Fails when: identities are merged by core words after dropping optional words --
    # both become "acme widgets", two sites about different ones corroborate each other, and benign is wrongly accepted (missed alert)
    an = ("Acme Network Widgets VPN", "https://a.example.com/1", "Acme Network Widgets hosts many VPN servers.")
    ac = ("Acme Cloud Widgets VPN", "https://b.example.org/2", "Acme Cloud Widgets runs VPN / proxy ranges.")
    dest = _dest_of(ACME_N, ACME_C)
    assert TR.relevant_urls([_found([an, ac])], dest, {PC}) == set()
    # only the core "Acme Widgets": could be either -> corroborates neither (and is not single-result evidence)
    short = ("Acme Widgets VPN", "https://c.example.net/3", "Acme Widgets hosts VPN servers.")
    assert TR.relevant_urls([_found([an, short])], dest, {PC}) == set()
    assert TR.relevant_urls([_found([("ExpressVPN", "https://e.example.com/5",
                                       "ExpressVPN servers run at Acme Widgets.")])], dest, {PC}) == set()
    # crossing spans ("Digital Ocean Networks": Digital Ocean or Ocean Networks?) are ambiguous too -> not counted
    # (a "longest name wins" rule would assign it to Digital Ocean and corroborate with the next site's Digital Ocean)
    dn = ("Digital Ocean Networks VPN", "https://f.example.net/6", "Digital Ocean Networks hosts VPN servers.")
    do = ("Digital Ocean VPN", "https://g.example.org/7", "Digital Ocean hosts VPN servers.")
    assert TR.relevant_urls([_found([dn, do])], _dest_of(DO, ON), {PC}) == set()
    # same provider, full name on both sites: corroborates; citing one Network site + one Cloud site is rejected
    an2 = ("Acme Network Widgets proxy", "https://d.example.info/4", "Acme Network Widgets hosts VPN exits.")
    rel = TR.relevant_urls([_found([an, ac, an2])], dest, {PC})
    assert rel == {an[1], an2[1]}
    pool = {an[1], ac[1], an2[1]}
    assert TR.sweep_gate({"verdict": "benign", "sweep_guess": dict(GUESS, urls=[an[1], an2[1]])}, rel, pool) == ""
    assert TR.sweep_gate({"verdict": "benign", "sweep_guess": dict(GUESS, urls=[an[1], ac[1]])}, rel, pool) != ""


def test_owner_identity_edge_cases_from_review():
    # Fails when:
    # (1) the identity key concatenates words, merging "Data Camp" / "Datacamp" (distinct regexes) so sites about each corroborate
    dc = ("AS1 DC - Data Camp, US", "AS212238 CDNEXT - Datacamp Limited, GB")
    two = [("Data Camp VPN", "https://a.example.net/1", "Data Camp hosts many VPN servers."),
           ("Datacamp proxy", "https://b.example.org/2", "Datacamp runs VPN / proxy ranges.")]
    assert TR.relevant_urls([_found(two)], _dest_of(*dc), {PC}) == set()
    # (2) attribution by strict containment only -- "The Acme Cloud" contains only the extra optional word The, yet is assigned to
    # The Acme Network Cloud and corroborates with a site naming that
    tc = ("AS2 T - The Acme Network Cloud, US", "AS3 C - Acme Cloud, US")
    pages = [("Acme Cloud VPN", "https://c.example.net/3", "The Acme Cloud VPN service is popular."),
             ("Acme hosting", "https://d.example.org/4", "The Acme Network Cloud hosts VPN servers.")]
    assert TR.relevant_urls([_found(pages)], _dest_of(*tc), {PC}) == set()
    # (3) the first spelling by AS order wins -- with Acme Global Data first, "Acme GlobalData" only matches Acme,
    # and the uncontained GlobalData is taken as another provider, corroborating another site; AS order changes the result
    import itertools
    ag = ("AS6 G - Acme Global Data, US", "AS7 H - Acme GlobalData, US", "AS8 D - GlobalData, US")
    agp = [("Acme GlobalData VPN", "https://i.example.net/9", "Acme GlobalData VPN servers are fast."),
           ("GlobalData", "https://j.example.org/10", "GlobalData hosts VPN servers.")]
    for owners in itertools.permutations(ag):
        assert TR.relevant_urls([_found(agp)], _dest_of(*owners), {PC}) == set(), owners
    # (4) finditer does not overlap, missing the "Alpha Alpha" span of the 2nd and 3rd Alpha, so the crossing "Alpha Networks" is accepted
    aa = ("AS4 A - Alpha Alpha, US", "AS5 N - Alpha Networks, US")
    pages = [("Alpha", "https://g.example.net/7", "Alpha Alpha Alpha Networks VPN servers are fast."),
             ("Alpha Networks", "https://h.example.org/8", "Alpha Networks hosts VPN servers.")]
    assert TR.relevant_urls([_found(pages)], _dest_of(*aa), {PC}) == set()
    # the identity key drops separators, merging "Apex-Link" / "Apex Link" so sites about each corroborate
    ap = ("AS11 A - Apex-Link, US", "AS12 B - Apex Link, US")
    pages = [("Apex-Link VPN", "https://k.example.net/11", "Apex-Link hosts many VPN servers."),
             ("Apex Link proxy", "https://l.example.org/12", "Apex Link runs VPN / proxy ranges.")]
    assert TR.relevant_urls([_found(pages)], _dest_of(*ap), {PC}) == set()
    assert TR.relevant_urls([_found(pages)], _dest_of(ap[0]), {PC}) == {u for _, u, _ in pages}   # only one provider: both spellings match
    # substring stripping of optional words erases the required word CloudNet (cloud + net) in "CloudNet Orion",
    # so with Orion Networks in the batch, an explicit full name becomes ambiguous
    co = ("AS13 C - CloudNet Orion, US", "AS14 O - Orion Networks, US")
    pages = [("CloudNet Orion VPN", "https://m.example.net/13", "CloudNet Orion hosts many VPN servers."),
             ("CloudNet Orion proxy", "https://n.example.org/14", "CloudNet Orion runs VPN / proxy ranges.")]
    assert TR.relevant_urls([_found(pages)], _dest_of(*co), {PC}) == {u for _, u, _ in pages}


def test_cross_check_same_hoster_spellings_still_corroborate():
    # Fails when (no regression): spellings of one AS (M247 Europe / M247) no longer count as one provider and cross-corroboration fails;
    # or ASes with the same full name (Amazon.com AS16509 / AS14618) are split in two, "Amazon" matches both -> nothing identified
    m_eu = ASES["77.36"]                                                   # AS9009 M247 - M247 Europe SRL, RO
    p1 = ("M247 Europe VPN", "https://a.example.com/1", "M247 Europe hosts VPN servers.")
    p2 = ("M247 ranges", "https://b.example.org/2", "M247 runs VPN / proxy ranges.")
    assert TR.relevant_urls([_found([p1, p2])], _dest_of(m_eu), {PC}) == {p1[1], p2[1]}
    # this batch also has an AS named just "M247" (differs only by optional Europe, not merged): plain "M247" matches both; the extra
    # in "M247 Europe" is only an optional word (could be that M247 + region), also ambiguous -> neither counts (cf. "The Acme Cloud")
    m_uk = "AS16247 M247-UK - M247 Ltd, GB"
    assert TR.relevant_urls([_found([p1, p2])], _dest_of(m_eu, m_uk), {PC}) == set()
    p3 = ("M247 Europe proxy", "https://c.example.net/3", "M247 Europe runs VPN exits.")
    assert TR.relevant_urls([_found([p1, p2, p3])], _dest_of(m_eu, m_uk), {PC}) == set()
    amz = ("AS16509 AMAZON-02 - Amazon.com, Inc., US", "AS14618 AMAZON-AES - Amazon.com, Inc., US")
    a1 = ("Amazon VPN", "https://a.example.net/1", "Amazon hosts many VPN servers.")
    a2 = ("Amazon.com proxy ranges", "https://b.example.org/2", "Amazon.com runs VPN / proxy ranges.")
    assert TR.relevant_urls([_found([a1, a2])], _dest_of(*amz), {PC}) == {a1[1], a2[1]}


#: Real search results from a replay (bodies shortened): the provider's own cdn-vpn page + a single Scamalytics entry
REAL_1113 = [("User Datagram Protocol - Wikipedia", "https://en.wikipedia.org/wiki/User_Datagram_Protocol", "A UDP datagram"),
             ("UDP Port Checker — Free Online UDP Port Test | SkyPath", "https://www.skypath.cloud/tools/udp-port-checker",
              "pick WireGuard, OpenVPN, DNS, or a custom port and Check."),
             ("Global Secure Layer: Global network with inline DDoS mitigation", "https://globalsecurelayer.com/",
              "IP Transit, DDoS Protection, Ethernet and Colocation services."),
             ("High capacity network solutions for CDN and VPN providers - Global ...",
              "https://globalsecurelayer.com/industries/cdn-vpn",
              "Global Secure Layer provides network solutions delivering high-capacity interconnection links to CDN and VPN providers"),
             ("GSL Networks Pty LTD - Fraud Check - Scamalytics", "https://www.scamalytics.com/ip/isp/gsl-networks-pty-ltd",
              "They operate 122,664 IP addresses, many of which are running anonymizing VPNs.")]


def test_relevant_urls_real_1113_results_not_enough_for_benign():
    # Fails when: the real replay results (provider page + one Scamalytics entry) still make benign accepted -- neither ties provider / port to a product
    assert TR.relevant_urls([_found(REAL_1113)], _dest(), {PC}) == set()


def test_review_prompt_has_sweep_reasoning_and_keeps_333385c5_line():
    # Fails when: the review prompt lacks provider-mix reasoning / does not ask for sweep_guess / drops "big cloud is not a basis" / adds it without sweeps
    p = TR.build_review_prompt({"incidents": []}, [], "codex", [], "ctx", "联网核实 xx", {"k1": {PC}})
    assert "托管商组合" in p and "sweep_guess" in p and "k1" in p and "联网核实 xx" in p
    assert "只凭「目标是大厂云 / 知名 ASN」不算依据" in p and "urls 不能空" in p
    plain = TR.build_review_prompt({"incidents": []}, [], "codex", [], "ctx")
    assert "sweep_guess" not in plain and "托管商组合" not in plain


# ---------------------------------------------------------------- end to end: the real batch

def hits(n=17):
    cidrs = ["46.173.240.0/20", "91.246.176.0/21", "77.36.112.0/21", "91.233.0.0/23", "104.243.240.0/20"]
    return [{"client_ip": PC, "target_ip": f"{c.split('/')[0].rsplit('.', 2)[0]}.{i}.{i + 1}", "port": 8900,
             "proto": "udp", "sport": 63780, "established": True, "cidr": c, "sblid": f"SBL{i}",
             "source": "The Spamhaus Project DROP"} for i, c in ((i, cidrs[i % 5]) for i in range(n))]


@pytest.fixture
def home(tmp_path):
    (tmp_path / "state").mkdir()
    sj = tmp_path / "ssh.json"
    sj.write_text(json.dumps({"argv": ["ssh", "-i", "/k/id_ed25519_wifi"]}))
    cfg = {"device_names": {"enabled": True, "ssh_json": str(sj), "target": "Alex@10.0.1.1"},
           "router": {"lan_subnet": "10.0.1.0/24", "enabled": True, "ssh_argv": ["ssh", "router-ro"]},
           "bark": {"enabled": True}, "triage": {"enabled": True}}            # no known patterns registered (as at the time)
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    (tmp_path / "latest.json").write_text(json.dumps({"checked_utc": "x", "alerts": []}))
    st = {"triage": {"enabled": True, "queue_dir": str(tmp_path / "state" / "triage-queue"),
                     "decisions_file": str(tmp_path / "state" / "triage-decisions.json")}}
    alerts = [{"level": lv, "kind": k, "details": d} for lv, k, d in TF.aggregate(hits())]
    BN.dispatch(alerts, {}, st, 1000.0, sender=lambda *a: {"ok": True})
    return tmp_path


def _first(task):
    keys = [a["key"] for a in json.loads((task.cwd / "alerts.json").read_text())]
    return AgentResult(ok=True, backend="codex", attempts=[Attempt("codex", "ok")],
                       data={"incidents": [{"key": k, "verdict": "uncertain", "severity": "medium",
                                            "summary": "与 DROP 地址建立 8900 连接,用途不明。", "action": "无需处理"}
                                           for k in keys]})


def _spy():
    sent = []

    def send(title, body, level):
        sent.append((title, body, level))
        return {"ok": True}
    send.sent = sent
    return send


@pytest.mark.parametrize("answer,verdict,level", [
    ({"verdict": "real", "summary": "持续轮换的 DROP 外连"}, "uncertain", "passive"),     # the original real case: rejected
    ({"verdict": "benign", "summary": "VPN 测速", "sweep_guess": GUESS}, "benign", None),  # basis + URL: not pushed
])
def test_replay_1113_review(home, answer, verdict, level):
    # Fails when: the review gets no provider distribution / web results, a baseless real still pushes active, or a well-founded benign is blocked
    seen, searched = [], []

    def reviewer(task, chain=None):
        seen.append(task.prompt)
        keys = re.findall(r'"key": "([^"]+)"', task.prompt.split("第一遍的结论")[0])
        return _review([dict(answer, key=k, severity="medium", action="无需处理") for k in keys])

    def search(q):
        searched.append(q)
        return {"results": [{"title": "ExpressVPN server network", "url": URL, "content": "ExpressVPN servers are hosted by GSL Networks and M247."}]}
    s = _spy()
    reps = TR.process(home, agent=_first, sender=s, run=cymru_run([]), now=2000.0, reviewer=reviewer, search=search)
    p = seen[0]
    assert "目标托管商分布" in p and "GSL Networks" in p and "M247" in p and URL in p and "sweep_guess" in p
    assert searched and all(PC not in q and "电脑" not in q for q in searched)
    v = reps[0]["verdicts"][0]
    assert v["verdict"] == verdict and reps[0]["level"] == level
    assert (s.sent[0][2] if s.sent else None) == level
    ev = json.loads((home / "state" / "triage-evidence" / reps[0]["evidence"]["dir"] / "websearch.json").read_text())
    assert ev[0]["results"][0]["url"] == URL


@pytest.mark.parametrize("sent,proto,port,ok", [
    ("ExpressVPN uses UDP 8900.", "udp", 8900, True),
    ("ExpressVPN uses UDP port 8900", "udp", 8900, True),
    ("Steam needs UDP ports 27015, 8900 and 27036", "udp", 8900, True),       # port list
    ("ExpressVPN speed test uses 8900/udp", "udp", 8900, True),
    ("ExpressVPN 测速走 UDP 8900 端口", "udp", 8900, True),
    ("Steam uses TCP and UDP port 8900", "udp", 8900, True),
    ("ExpressVPN latency test (UDP) runs on port 8900", "udp", 8900, True),   # only next to "port", sentence mentions only UDP
    ("Steam released in 2024", "tcp", 2024, False),                            # year
    ("Steam released in 2024 over TCP", "tcp", 2024, False),                   # year, even with a protocol in the sentence
    ("Steam has 8900 players on UDP", "udp", 8900, False),                     # quantity
    ("Steam ticket #8900 about UDP", "udp", 8900, False),                      # ticket number
    ("Steam uses TCP port 8900", "udp", 8900, False),                          # different protocol
    ("Steam uses 8900/tcp", "udp", 8900, False),
    ("ExpressVPN uses UDP 1194 and TCP 8900", "udp", 8900, False),             # the adjacent protocol is TCP
    ("Steam uses port 8900", "udp", 8900, False),                              # no protocol: unsure
    ("Steam uses port 8900 over UDP or TCP", "udp", 8900, False),              # only next to "port", both protocols mentioned
    ("Steam uses UDP port 18900 and 8900.5 MB", "udp", 8900, False),          # not this number
    ("ExpressVPN uses UDP 8900.", "", 8900, False),                            # sweep without protocol
    ("Steam uses UDP ports 1194,8900", "udp", 8900, True),                     # list without space after comma
    ("Steam UDP 8900ms latency", "udp", 8900, False),                          # number with a unit, must not crash
    ("Steam UDP 8900MB", "udp", 8900, False),
    ("Steam UDP:8900 and TCP port:27015", "udp", 8900, True),                 # colon attached
    ("Steam TCP port:27015", "tcp", 27015, True),
    ("Steam uses UDP port 8,900", "udp", 900, False),                          # thousands separator
    ("Steam uses UDP port 8,900", "udp", 8, False),
    ("Steam uses UDP ports 1194, 900", "udp", 900, True),                      # list with spaces still counts
    ("Steam uses UDP ports 1,8900", "udp", 8900, True),                        # a 4-digit group is not a thousands group
    ("Steam version v8900 UDP", "udp", 8900, False),                           # version number
    ("ExpressVPN at 1.2.3.4:8900 over UDP port", "udp", 8900, False),          # digit-colon is not a port prefix (unsure)
])
def test_port_in_needs_port_context_and_same_proto(sent, proto, port, ok):
    # Fails when: ports are matched by digits only -- the same number in a year / quantity / id,
    # or a port with another protocol, links the product to the sweep; or matching is too strict and misses real port phrasing (lists / 8900/udp / Chinese 端口)
    assert TR._port_in(sent, proto, port) is ok


@pytest.mark.parametrize("sent,proto,port,ok", [
    ("Steam has 8900 UDP players", "udp", 8900, False),                        # trailing protocol followed by a noun = quantity
    ("Steam has 8900 TCP connections", "tcp", 8900, False),
    ("Steam opens 8900 UDP ports", "udp", 8900, False),                        # plural ports = quantity
    ("Steam has 8900 (UDP) players", "udp", 8900, False),                      # noun after closing bracket
    ("Steam has 8900 UDP and 500 TCP connections", "udp", 8900, False),        # noun only at the end of the list
    ("Steam has 8900 (UDP), 500 (TCP) connections", "udp", 8900, False),
    ("Steam has 8900 UDP and 500 TCP connections", "udp", 500, False),         # UDP belongs to 8900
    ("Steam port 8900 UDP 500 players", "udp", 8900, False),                   # trailing protocol followed by another number
    ("Steam uses TCP port 8900 (UDP port 27015)", "udp", 8900, False),         # the bracket holds another port's protocol
    ("Steam uses TCP port 8900 (UDP port 1194)", "udp", 8900, False),
    ("Steam uses TCP port 8900 (UDP 27015)", "udp", 8900, False),
    ("Steam uses port 8900 (UDP port 27015)", "udp", 8900, False),             # only next to "port": the UDP belongs to 27015
    ("Steam uses port 8900 and has 500 UDP players", "udp", 8900, False),      # only next to "port": UDP is next to another number
    ("Steam ports: 27015 TCP and 8900 UDP", "tcp", 8900, False),               # TCP is the previous number's trailing protocol
    ("Steam ports: 8900 UDP, 27015 TCP", "udp", 27015, False),                 # UDP belongs to 8900
    ("Steam uses UDP 27015 and 8900/TCP", "udp", 8900, False),                 # list UDP conflicts with the adjacent TCP
    ("Steam uses TCP port 8900 (UDP port 27015)", "tcp", 8900, True),          # its own protocol still matches
    ("Steam uses TCP port 8900 (UDP port 27015)", "udp", 27015, True),
    ("Steam ports: 27015 TCP and 8900 UDP", "udp", 8900, True),
    ("Steam ports: 27015 TCP and 8900 UDP", "tcp", 27015, True),
    ("Steam ports: 8900 UDP, 27015 TCP", "udp", 8900, True),
    ("Steam ports: 8900 UDP, 27015 TCP", "tcp", 27015, True),
    ("ExpressVPN uses 8900/udp for speed tests", "udp", 8900, True),           # trailing protocol followed by a preposition / punctuation still counts
    ("ExpressVPN uses 8900 (UDP) and 1194 (TCP)", "udp", 8900, True),
    ("ExpressVPN uses 8900 (UDP) and 1194 (TCP)", "tcp", 1194, True),
    ("Steam uses 8900 UDP and 27015 TCP for matchmaking", "udp", 8900, True),  # preposition at the end of the list
    ("Steam uses UDP/8900", "udp", 8900, True),
    ("Steam allows port 8900 UDP traffic", "udp", 8900, True),                 # next to "port" it is a port: a following noun is fine
    ("Steam allows port 8900 UDP traffic", "tcp", 8900, False),
    ("Steam opens 8900 port UDP packets", "udp", 8900, True),
    ("Steam uses port 8900 (UDP port 27015) traffic", "udp", 8900, False),    # even next to "port", the next port's protocol is not taken
    ("Steam uses 8900/UDP traffic", "udp", 8900, True),                        # slash form is port / protocol
    ("Steam uses 8900 / UDP traffic", "udp", 8900, True),
    ("Steam uses 8900/UDP traffic", "tcp", 8900, False),
    ("Steam ports: 8900/UDP 27015/TCP", "udp", 8900, True),                    # a slash protocol attached to the previous number does not go to the next
    ("Steam ports: 8900/UDP 27015/TCP", "tcp", 27015, True),
    ("Steam ports: 8900/UDP 27015/TCP", "udp", 27015, False),
    ("ExpressVPN 使用 8900 UDP 端口连接服务器", "udp", 8900, True),          # protocol directly followed by singular 端口
    ("ExpressVPN 使用 8900 UDP 端口连接服务器", "tcp", 8900, False),
    ("ExpressVPN uses the 8900 UDP port mapping", "udp", 8900, True),
    ("ExpressVPN uses 8900 UDP.", "udp", 8900, True),
    ("ExpressVPN 测速走 8900/UDP 端口", "udp", 8900, True),
    ("Since 2024 UDP 8900 is used by ExpressVPN", "udp", 8900, True),          # protocol after a year is followed by the port number
    ("Steam uses TCP and UDP port 8900 (UDP for voice)", "udp", 8900, True),
    # protocol + conjunction / comma, next item is "(quantifier) number + non-protocol" = the previous item is a quantity too
    ("Steam has 8900 UDP and 500 other connections", "udp", 8900, False),     # acceptance
    ("Steam sees 8900 UDP or 500 other sessions", "udp", 8900, False),
    ("Steam has 8900 UDP, 500 other connections", "udp", 8900, False),
    ("Steam has 8900 UDP, and 500 other connections", "udp", 8900, False),    # Oxford comma
    ("Steam has 8900 UDP and over 500 other connections", "udp", 8900, False),  # quantifier before the number
    ("Steam has 8900 (UDP) and more than 500 players", "udp", 8900, False),
    ("Steam has 8900 UDP protocol and 500 other connections", "udp", 8900, False),
    ("Steam has 8900 UDP, 27015 TCP and 500 other connections", "udp", 8900, False),  # number after walking the list
    ("Steam has 8900 UDP and 500 TCP and 20 other connections", "udp", 8900, False),
    ("Steam 有 8900 UDP 和 500 个其它连接", "udp", 8900, False),
    ("Steam 有 8900 UDP 和超过 500 个连接", "udp", 8900, False),
    ("Steam 有 8900 UDP 以及 500 个连接", "udp", 8900, False),
    ("Steam uses 8900 UDP and 27015 TCP for matchmaking", "tcp", 27015, True),  # preposition at the end of the list still counts
    ("Steam uses 8900 UDP and port 27015", "udp", 8900, True),                # conjunction followed by "port" still counts
    ("Steam uses 8900 UDP, introduced in 2024", "udp", 8900, True),           # number not right after the separator still counts
    ("Steam uses 8900 UDP and is popular", "udp", 8900, True),
    ("Steam has port 8900 UDP and 500 other connections", "udp", 8900, True),  # next to "port" it is already a port
    ("Steam uses 8900 UDP 以及 27015 TCP 用于匹配", "udp", 8900, True),       # Chinese conjunction 以及 walked to the end
    # list chain across Oxford comma ", and" / ", or"
    ("Steam has 8900 UDP, and 500 TCP connections", "udp", 8900, False),
    ("Steam has 8900 UDP, or 500 TCP connections", "udp", 8900, False),
    ("Steam uses 8900 UDP, and 27015 TCP for matchmaking", "udp", 8900, True),
    ("Steam uses 8900 UDP, and 27015 TCP for matchmaking", "tcp", 27015, True),
    ("Steam 有 8900 UDP、以及 500 TCP 连接", "udp", 8900, False),
    ("Steam 使用 8900 UDP、以及 27015 TCP 用于匹配", "udp", 8900, True),
    # protocol groups accept 以及 / 与 ("and"); a port word after the list belongs to the last item; leading protocols do not count once trailing says quantity
    ("Steam 共记录到 8900 UDP 以及 TCP 数据包", "udp", 8900, False),
    ("Steam 共记录到 8900 UDP 与 TCP 数据包", "udp", 8900, False),
    ("Steam 使用 8900 UDP 以及 TCP 协议", "tcp", 8900, True),
    ("Steam 共记录了 8900 UDP 以及 500 TCP 端口映射", "udp", 8900, False),
    ("Steam 共记录了 8900 UDP 和 500 TCP 端口映射", "udp", 8900, False),
    ("Steam has 8900 UDP and 500 TCP port mappings", "udp", 8900, False),
    ("Steam uses 8900 UDP and 27015 TCP port.", "udp", 8900, True),          # last-item port followed by punctuation still counts
    ("Steam connection counts: 500 TCP  8900 UDP and 600 ICMP connections", "tcp", 8900, False),
    ("Steam connection counts: 500 TCP 8900 UDP players", "tcp", 8900, False),
    ("Steam's required ports are 8900 UDP and 27015 over TCP", "udp", 8900, False),  # accept less, by design
    # later protocols in a group linked by 的 ("of") / 's / on port to another number belong to it; stacked quantifiers; bracket starts a new clause
    ("Steam 使用端口 8900 UDP 与 TCP 的 443 端口", "tcp", 8900, False),
    ("Steam uses port 8900 UDP and TCP's 443", "tcp", 8900, False),
    ("Steam uses port 8900 UDP and TCP on port 443", "tcp", 8900, False),
    ("Steam 使用端口 8900 UDP 与 TCP 用于语音", "tcp", 8900, True),          # the whole protocol group belongs to 8900
    ("ExpressVPN uses 8900 UDP on 2 servers", "udp", 8900, True),             # "on" without a port word still counts
    ("Steam 收包数：8900 UDP 以及另外约 500 个 TCP 数据包", "udp", 8900, False),
    ("Steam 有 8900 UDP 和其余的 500 个连接", "udp", 8900, False),
    ("Steam has 8900 UDP and the other 500 connections", "udp", 8900, False),
    ("Steam has 8900 UDP, the remaining 500 are TCP", "udp", 8900, False),
    ("Steam uses 8900 UDP and the 27015 TCP port for matchmaking", "udp", 8900, True),  # list item with "the" still walked
    ("Steam uses UDP 8900 (TCP connections use port 443)", "udp", 8900, True),
    ("Steam uses UDP 8900 (TCP connections use port 443)", "tcp", 8900, False),
    ("Steam has 8900 (UDP players)", "udp", 8900, False),                     # unclosed bracket: no leading protocol, still not counted
])
def test_port_in_post_proto_binds_only_to_this_port(sent, proto, port, ok):
    # Fails when: a protocol right after a number binds regardless of what follows -- "8900 UDP players"
    # is taken as a UDP port; or protocols on both sides are merged -- in "TCP port 8900 (UDP port 27015)" the UDP of 27015 goes to 8900;
    # or the fix overshoots and misses real port phrasing like "27015 TCP and 8900 UDP", "8900/udp for ..."
    assert TR._port_in(sent, proto, port) is ok


def test_relevant_urls_port_must_be_port_of_same_proto():
    # Fails when: "Steam released in 2024" is single-result evidence for a TCP 2024 sweep; a UDP sweep can use "TCP port 8900"
    tcp = {PC: {"sweeps": [{"proto": "tcp", "port": 2024, "owner_counts": []}]}}
    res = [("Steam history", "https://a.example.com/1", "Steam released in 2024."),
           ("Steam ports", "https://b.example.org/2", "Steam uses TCP port 2024.")]
    f = dict(_found(res), proto="tcp", port=2024)
    assert TR.relevant_urls([f], tcp, {PC}) == {"https://b.example.org/2"}
    wrong = [("Steam ports", "https://c.example.com/3", "Steam uses TCP port 8900."),
             ("Steam stats", "https://d.example.org/4", "Steam has 8900 players.")]
    assert TR.relevant_urls([_found(wrong)], _dest(), {PC}) == set()


def test_port_in_no_catastrophic_backtracking():
    # Fails when: whitespace / protocol groups around ports lack possessive quantifiers -- 12 groups of "UDP  " (65 chars) took ~4 s
    # and x3 per extra group; a long whitespace run after a protocol backtracks over several \s* splits. 240-char bodies can stall a review
    # also whitespace between separators / conjunctions / quantifiers
    import time
    sents = ["Steam " + "UDP  " * 12 + "x 8900",                 # two spaces between protocol groups: exponential intra / inter-group splits
             "Steam 8900 UDP" + " " * 220 + "x",                # long whitespace after a trailing protocol
             "Steam 8900 UDP, 1 TCP" + " " * 200 + "x",         # long whitespace after a list item
             "Steam 1" + " " * 220 + "UDP port 8900",           # long whitespace before a protocol
             "Steam 8900 UDP," + " " * 100 + "and" + " " * 100 + "more" + " " * 10 + "x",  # long whitespace after separator / conjunction / quantifier
             "Steam 8900 UDP" + ", and" * 40 + " x"]            # repeated comma + conjunction
    t = time.perf_counter()
    assert [TR._port_in(s, "udp", 8900) for s in sents] == [False, False, False, True, True, True]
    assert time.perf_counter() - t < 0.5


def test_relevant_urls_post_proto_noun_or_other_port_not_evidence():
    # Fails when: "Steam has 8900 UDP players" / "TCP port 8900 (UDP port 27015)" are single-result evidence for a UDP 8900 sweep;
    # or "8900 UDP and 500 other connections" (quantity after a conjunction) counts
    wrong = [("Steam stats", "https://a.example.com/1", "Steam has 8900 UDP players."),
             ("Steam ports", "https://b.example.org/2", "Steam uses TCP port 8900 (UDP port 27015)."),
             ("Steam ports", "https://c.example.net/3", "Steam uses port 8900 (UDP port 27015)."),
             ("Steam stats", "https://e.example.com/5", "Steam has 8900 UDP and 500 other connections.")]
    assert TR.relevant_urls([_found(wrong)], _dest(), {PC}) == set()
    ok = [("Steam ports", "https://d.example.com/4", "Steam ports: 27015 TCP and 8900 UDP.")]
    assert TR.relevant_urls([_found(ok)], _dest(), {PC}) == {"https://d.example.com/4"}
