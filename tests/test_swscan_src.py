# -*- coding: utf-8 -*-
"""swscan stage 2: OSV severity / KEV / GHSA malware / PyPI yanked / patch releases. get is injected; no network."""
from __future__ import annotations

import urllib.error
from pathlib import Path

from gideon.dev import swscan as S
from gideon.dev import swscan_src as X
from tests.test_swscan import CFG, mkenv, nocmd

KEV_ID = "CVE-2026-1111"


def vulns(qs):  # OSV querybatch: foo has three hits
    return [{"vulns": [{"id": "GHSA-aaa"}, {"id": "GHSA-kev"}, {"id": "GHSA-old"}]} if q["package"]["name"] == "foo" else {} for q in qs]


def mk_get(over=None, ftp='<a href="3.15.0/">'):
    def get(url):
        if over and url in over:
            r = over[url]
            if isinstance(r, Exception):
                raise r
            return r
        if url.startswith(X.OSV_VULN):
            return {"GHSA-aaa": {"id": "GHSA-aaa", "database_specific": {"severity": "MODERATE"}},
                    "GHSA-kev": {"id": "GHSA-kev", "aliases": [KEV_ID], "database_specific": {"severity": "LOW"}},
                    "GHSA-old": {"id": "GHSA-old", "withdrawn": "2026-01-01"}}[url.rsplit("/", 1)[1]]
        if url == X.KEV_URL:
            return {"vulnerabilities": [{"cveID": KEV_ID}]}
        if url.startswith("https://api.github.com/advisories"):
            return []
        if url.startswith("https://pypi.org/"):
            return {"info": {}, "urls": [{"yanked": False}]}
        if url == X.PY_FTP:
            return ftp
        if url == X.GO_DL:
            return [{"version": "go1.27.3", "stable": True}, {"version": "go1.27.2", "stable": True}]
        raise AssertionError(url)
    return get


def run_scan(tmp_path, over=None, **kw):
    return S.scan(tmp_path, CFG, vulns, nocmd, get=mk_get(over, **kw))


def sev(rep):
    return {f["id"]: f for e in rep["envs"] for f in e["findings"]}


def test_osv_severity_refined_kev_and_withdrawn(tmp_path):
    # Fails if: detail lookup removed (all medium, withdrawn kept) / KEV removed (GHSA-kev not raised to critical)
    mkenv(tmp_path, "a", {"foo": "1.0"})
    f = sev(run_scan(tmp_path))
    assert f["GHSA-aaa"]["severity"] == "medium"
    assert f["GHSA-kev"]["severity"] == "critical" and f["GHSA-kev"]["kev"] == [KEV_ID]
    assert "GHSA-old" not in f


def test_cvss_vector_fallback_bands():
    # Fails if: the CVSS formula breaks (9.8 / 7.5 are NVD's published scores for these vectors)
    assert X.cvss3_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H") == 9.8
    assert X.cvss3_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:H") == 7.5
    assert X.cvss3_score("AV:N/AC:L") is None
    assert X.osv_severity({"severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}]}) == "critical"


def test_source_failures_visible(tmp_path):
    # Any failing source must land in bad_sources, never read as "no vulnerabilities"
    mkenv(tmp_path, "a", {"foo": "1.0"})
    boom = OSError("down")
    rep = run_scan(tmp_path, {X.KEV_URL: boom, X.GO_DL: boom, X.PY_FTP: boom,
                              X.GHSA_URL.format(eco="pip"): boom, X.PYPI_URL.format(name="foo", ver="1.0"): boom})
    assert {"CISA KEV", "go.dev(patch releases)", "python.org(patch releases)", "GHSA(malware)", "PyPI(yanked)"} <= set(rep["bad_sources"])


def test_ghsa_malware_range_match(tmp_path):
    mkenv(tmp_path, "a", {"evil-pkg": "1.2.0"})
    mkenv(tmp_path, "b", {"evil-pkg": "2.0.0"})
    adv = [{"ghsa_id": "GHSA-mal", "vulnerabilities": [{"package": {"name": "evil_pkg"}, "vulnerable_version_range": ">= 1.0, < 2.0"}]}]
    rep = run_scan(tmp_path, {X.GHSA_URL.format(eco="pip"): adv})
    by = {Path(e["path"]).name: [f["id"] for f in e["findings"]] for e in rep["envs"]}
    assert by["a"] == ["GHSA-mal"] and by["b"] == []
    assert X.in_range("26.10.0", ">= 26.2") and not X.in_range("26.10.0", "< 26.2")


def test_pypi_yanked_reason_sets_severity_and_404_is_not_failure(tmp_path):
    mkenv(tmp_path, "a", {"bad": "1.0", "meh": "1.0", "private": "0.1"})

    def yk(reason):
        return {"info": {"yanked": True, "yanked_reason": reason}, "urls": [{"yanked": True}]}
    e404 = urllib.error.HTTPError("u", 404, "nf", None, None)
    rep = run_scan(tmp_path, {X.PYPI_URL.format(name="bad", ver="1.0"): yk("contains malware"),
                              X.PYPI_URL.format(name="meh", ver="1.0"): yk("broken wheel"),
                              X.PYPI_URL.format(name="private", ver="0.1"): e404})
    f = sev(rep)
    assert f["PYPI-yanked-bad-1.0"]["severity"] == "high" and f["PYPI-yanked-meh-1.0"]["severity"] == "medium"
    assert "PyPI(yanked)" not in rep["bad_sources"] and not any("private" in k for k in f)


def test_stale_patch_for_interpreter_and_go(tmp_path):
    (tmp_path / ".pyenv/versions/3.15.0").mkdir(parents=True)

    def run(argv):
        return (0, "go version go1.27.2 linux/amd64") if argv[0] == "go" else (127, "")
    cfg = {**CFG, "probe": [{"name": "go", "kind": "go", "cmd": ["go", "version"], "regex": r"go version go(\d[\d.]*)"}]}
    rep = S.scan(tmp_path, cfg, lambda qs: [{} for _ in qs], run,
                 get=mk_get(ftp='<a href="3.15.1/">3.15.1</a><a href="3.15.0rc1/">'))
    ids = {f["id"] for c in rep["software"] for f in c["findings"]}
    assert "GO-patch-1.27.2" in ids and "CPYTHON-patch-3.15.0" in ids


def test_default_scan_does_not_touch_extra_sources(tmp_path):
    # get=None (tests/offline) skips stage-2 sources. Fails if: the switch is removed (older tests hit the network seal)
    mkenv(tmp_path, "a", {"foo": "1.0"})
    rep = S.scan(tmp_path, CFG, vulns, nocmd)
    assert all("pkgs" not in e for e in rep["envs"]) and "CISA KEV" not in [s["name"] for s in rep["sources"]]


def test_osv_fixed_version_carried_on_finding():
    # Fails if: osv_fixed is removed / does not pick the matching fixed version / does not filter by package name
    d = {"id": "GHSA-vvf4", "database_specific": {"severity": "HIGH"}, "affected": [
        {"package": {"ecosystem": "PyPI", "name": "dnspython"}, "ranges": [{"type": "ECOSYSTEM", "events": [
            {"introduced": "0"}, {"fixed": "2.6.1"}, {"introduced": "2.7.0"}, {"fixed": "2.9.2"},
            {"introduced": "2.10.0"}, {"fixed": "2.10.3"}, {"introduced": "2.11.0"}, {"fixed": "2.11.1"}]}]},
        {"package": {"ecosystem": "PyPI", "name": "other"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"fixed": "2.8.5"}]}]}]}
    assert X.osv_fixed(d, "DNSPython", "2.8.0") == "2.9.2"
    # Several maintenance branches: only the range containing the installed version counts
    # (Fails if: "smallest fix newer than installed" mismatches 2.11.0 with 2.10.3)
    assert X.osv_fixed(d, "dnspython", "2.11.0") == "2.11.1" and X.osv_fixed(d, "dnspython", "2.5") == "2.6.1"
    assert X.osv_fixed(d, "dnspython", "2.7") == "2.9.2"   # 2.7 == introduced 2.7.0 (fails without zero-stripping)
    assert X.osv_fixed(d, "dnspython", "2.9.2rc1") == "2.9.2"   # rc sorts before final (fails if rc sorts higher)
    assert X.osv_fixed(d, "dnspython", "2.9.5") == "" and X.osv_fixed({"id": "x"}, "dnspython", "1") == ""
    f = {"id": "GHSA-vvf4", "package": "dnspython", "version": "2.8.0", "severity": "medium", "action": "", "source": "OSV"}
    out, _st = X.refine_osv([f], lambda url: d)
    assert out[0]["fixed"] == "2.9.2" and out[0]["severity"] == "high"
