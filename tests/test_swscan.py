# -*- coding: utf-8 -*-
"""swscan: venv discovery / ownership / static advisories / visible OSV failure. OSV is faked; no network."""
from __future__ import annotations

from pathlib import Path

from gideon.dev import swscan as S

CFG = {**S.load_config(), "software": {}}  # do not read the real machine's npm/brew prefixes


def nocmd(argv):
    return 127, ""  # every command "not installed"; tests spawn no processes


def mkenv(root: Path, rel: str, pk: dict) -> Path:
    env = root / rel
    sp = env / "lib" / "python3.15" / "site-packages"
    sp.mkdir(parents=True)
    (env / "pyvenv.cfg").write_text("home = /x\n")
    for n, v in pk.items():
        (sp / f"{n.replace('-', '_')}-{v}.dist-info").mkdir()
    return env


def no_vulns(qs):
    return [{} for _ in qs]


def test_discover_and_owner_no_hardcoded_paths(tmp_path):
    # Fails if: discovery breaks (hard-coded paths / node_modules not skipped)
    mkenv(tmp_path, "Personal/Gideon/.venv", {"pip": "26.2.2"})
    mkenv(tmp_path, "Work/scripts/photo-backup/.venv", {"pip": "26.2.2"})
    mkenv(tmp_path, "weird/place/venv", {"pip": "26.2.2"})
    mkenv(tmp_path, "proj/node_modules/x/venv", {"pip": "1.0"})
    rep = S.scan(tmp_path, CFG, no_vulns, nocmd)
    owners = {Path(e["path"]).relative_to(tmp_path).as_posix(): e["owner"] for e in rep["envs"]}
    assert owners == {"Personal/Gideon/.venv": "Gideon", "Work/scripts/photo-backup/.venv": "owner scripts",
                      "weird/place/venv": "personal"}


def test_old_pip_flagged_high_and_new_pip_clean(tmp_path):
    # pip 26.2.1 < 26.2.2 must match. Fails if: versions compare as strings (26.10.0 false positive)
    mkenv(tmp_path, "a", {"pip": "26.2.1"})
    mkenv(tmp_path, "b", {"pip": "26.2.2"})
    mkenv(tmp_path, "c", {"pip": "26.10.0"})
    rep = S.scan(tmp_path, CFG, no_vulns, nocmd)
    by = {Path(e["path"]).name: e["findings"] for e in rep["envs"]}
    assert by["a"] and by["a"][0]["severity"] == "high"
    assert by["b"] == [] and by["c"] == []
    assert S.severe(rep)


def test_malicious_litellm_critical(tmp_path):
    mkenv(tmp_path, "a", {"litellm": "1.107.0"})
    mkenv(tmp_path, "b", {"litellm": "1.106.2"})
    rep = S.scan(tmp_path, CFG, no_vulns, nocmd)
    by = {Path(e["path"]).name: e["findings"] for e in rep["envs"]}
    assert by["a"][0]["severity"] == "critical" and S.MAL_MARK in by["a"][0]["action"]
    assert by["b"] == []


def test_osv_mal_entry_critical(tmp_path):
    mkenv(tmp_path, "a", {"evilpkg": "1.0"})
    rep = S.scan(tmp_path, CFG, lambda qs: [{"vulns": [{"id": "MAL-2026-1"}]} for _ in qs], nocmd)
    assert rep["envs"][0]["findings"][0]["severity"] == "critical"


def test_osv_failure_visible_not_silent(tmp_path):
    # A down OSV must appear in bad_sources and in the summary. Fails if: the exception is swallowed
    mkenv(tmp_path, "a", {"requests": "2.0"})

    def boom(qs):
        raise OSError("no route")

    rep = S.scan(tmp_path, CFG, boom, nocmd)
    assert rep["bad_sources"] == ["OSV"]
    assert "Source failed" in S.summarize(rep)


def test_venv_backups_not_scanned(tmp_path):
    # Fails if: venv-backups leaves SKIP (dead copies get scanned and inflate the high-severity count)
    mkenv(tmp_path, ".local/state/x/venv-backups/py313-1", {"pip": "1.0"})
    mkenv(tmp_path, "proj/.venv", {"pip": "26.2.2"})
    rep = S.scan(tmp_path, CFG, no_vulns, nocmd)
    assert [Path(e["path"]).relative_to(tmp_path).as_posix() for e in rep["envs"]] == ["proj/.venv"]


def test_owner_rules_by_path_and_kind():
    # Ownership is decided by code. Fails if: rules are dropped / the default reverts to unknown
    cfg = S.load_config()
    f = lambda p, k="": S.owner_of(p, cfg, k)
    assert f("/home/alex/acme_auto/.venv") == "dev-harness"
    assert f("/home/alex/Work/acme/x/.venv") == "team repo" and f("/home/alex/code/pods/p1/.venv") == "team repo"
    assert f("/home/alex/Personal/Gideon/.venv") == "Gideon"
    assert f("dpkg", "apt") == "system" and f("/home/alex/.pyenv/versions/3.15.0", "cpython") == "system"
    assert f("/home/alex/random/venv") == "personal"


def test_summary_has_owner_grouping_and_findings_carry_owner(tmp_path):
    mkenv(tmp_path, "acme_auto/.venv", {"pip": "26.2.1"})
    rep = S.scan(tmp_path, S.load_config(), no_vulns, nocmd)
    assert "dev-harness 1" in S.summarize(rep)
    from gideon.dev import swscan_fleet as F
    assert F.severe_findings("server", rep)[0]["owner"] == "dev-harness"
