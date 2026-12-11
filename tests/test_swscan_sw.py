# -*- coding: utf-8 -*-
"""swscan stage 1: pyenv / npm / apt / docker / probes / cert bundles. Commands and OSV injected; no network, no processes."""
from __future__ import annotations

import json
from pathlib import Path

from gideon.dev import swscan as S
from gideon.dev import swscan_sw as W

CFG = {**S.load_config(), "software": {}}


def fake_run(table):
    def run(argv):
        return table.get(argv[0], (127, ""))
    return run


def no_vulns(qs):
    return [{} for _ in qs]


def mk_npm(home: Path, node: str, pk: dict):
    for n, v in pk.items():
        d = home / ".nvm" / "versions" / "node" / node / "lib" / "node_modules" / n
        d.mkdir(parents=True)
        (d / "package.json").write_text(json.dumps({"name": n, "version": v}))


def test_pyenv_old_interpreter_flagged_new_clean(tmp_path):
    # 3.15.0 < 3.15.1 matches; 3.15.1 clean; 3.13.9 < 3.13.17 matches (threshold per minor, not one global threshold)
    for v in ("3.15.0", "3.15.1", "3.13.9", "amex_offer"):
        (tmp_path / ".pyenv" / "versions" / v).mkdir(parents=True)
    rep = S.scan(tmp_path, CFG, no_vulns, fake_run({}))
    by = {c["version"]: c["findings"] for c in rep["software"] if c["kind"] == "cpython"}
    assert set(by) == {"3.15.0", "3.15.1", "3.13.9"}
    assert by["3.15.0"] and by["3.13.9"] and by["3.15.1"] == []
    assert S.severe(rep)


def test_npm_globals_from_nvm_and_osv_hit(tmp_path):
    mk_npm(tmp_path, "v23.9.0", {"npm": "11.0.0", "brace-expansion": "2.0.1"})
    seen = []

    def fetch(qs):
        seen.extend(q["package"]["ecosystem"] for q in qs)
        return [{"vulns": [{"id": "GHSA-x"}]} if q["package"]["name"] == "brace-expansion" else {} for q in qs]

    rep = S.scan(tmp_path, CFG, fetch, fake_run({}))
    npm = {c["name"]: c for c in rep["software"] if c["kind"] == "npm"}
    assert set(npm) == {"npm", "brace-expansion"} and set(seen) == {"npm"}
    assert npm["brace-expansion"]["findings"][0]["id"] == "GHSA-x" and npm["npm"]["findings"] == []


def test_npm_osv_failure_visible(tmp_path):
    mk_npm(tmp_path, "v1", {"npm": "11.0.0"})

    def boom(qs):
        raise OSError("down")

    rep = S.scan(tmp_path, CFG, boom, fake_run({}))
    assert "OSV(npm)" in rep["bad_sources"]


def test_apt_security_updates_and_ca_certificates(tmp_path):
    apt = ("Listing...\nopenssl/jammy-security 3.0.2-0ubuntu1.20 amd64 [upgradable from: 3.0.2-0ubuntu1.18]\n"
           "vim/jammy-updates 2:9.0 amd64 [upgradable from: 2:8.9]\n")
    run = fake_run({"dpkg-query": (0, "ca-certificates 20240203\nvim 2:8.9\n"), "apt": (0, apt)})
    rep = S.scan(tmp_path, CFG, no_vulns, run)
    sec = [f for c in rep["software"] for f in c["findings"]]
    assert [f["package"] for f in sec] == ["openssl"] and sec[0]["severity"] == "high"
    assert rep["ca_certificates"] == ["20240203"]


def test_docker_parse_and_probe_failure_visible(tmp_path):
    run = fake_run({"docker": (0, "web\tnginx:1.25\ndb\tghcr.io/x/y\n"), "go": (0, "garbled")})
    rep = S.scan(tmp_path, {**CFG, "probe": [{"name": "go", "kind": "go", "cmd": ["go", "version"],
                                             "regex": r"go version go(\d[\d.]*)"}]}, no_vulns, run)
    dk = {(c["name"], c["version"]) for c in rep["software"] if c["kind"] == "docker"}
    assert dk == {("nginx", "1.25"), ("ghcr.io/x/y", "latest")}
    assert "probe(go)" in rep["bad_sources"]  # installed but version unreadable: never "not there"


def test_probe_reads_version_and_missing_tool_is_not_failure(tmp_path):
    cfg = {**CFG, "probe": [{"name": "go", "kind": "go", "cmd": ["go", "version"], "regex": r"go version go(\d[\d.]*)"},
                            {"name": "ollama", "cmd": ["ollama", "--version"], "regex": r"(\d+\.\d+\.\d+)"}]}
    rep = S.scan(tmp_path, cfg, no_vulns, fake_run({"go": (0, "go version go1.25.1 linux/amd64")}))
    assert [(c["name"], c["version"]) for c in rep["software"]] == [("go", "1.25.1")]
    assert rep["bad_sources"] == []


def test_run_cmd_missing_binary_is_127():
    assert W.run_cmd(["definitely-not-a-binary-xyz"])[0] == 127
