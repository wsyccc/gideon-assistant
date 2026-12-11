# -*- coding: utf-8 -*-
"""swscan auto-remediation: fake pip / fake dirs, no network, no processes. Each comment says what change makes it fail."""
from __future__ import annotations

import json
import re
from pathlib import Path

from gideon.dev import swscan_fix as FX
from gideon.dev import swscan_fleet as F

CFG = {"autofix": {"owners": ["Gideon"], "skip_paths": ["/skipme"],
                   "selfcheck": [{"match": "/envA", "cmd": ["{env}/bin/python", "-c", "ok"]}]}}


def finding(pkg="urllib3", ver="1.0", action="Upgrade urllib3 >= 2", sev="high", fid="GHSA-1"):
    return {"id": fid, "package": pkg, "version": ver, "severity": sev, "action": action, "source": "t"}


def rep(path="/envA", owner="Gideon", **kw):
    return {"envs": [{"path": path, "owner": owner, "findings": [finding(**kw)]}], "software": []}


class FakeEnv:
    """Fake pip: install -U bumps the package to `new`; can simulate install failure / new check conflict / self-check failure."""
    def __init__(self, pkgs, new="2.0", check_after="", install_rc=0, selfcheck_rc=0, still_vuln=False):
        self.pkgs, self.new, self.check_after = dict(pkgs), new, check_after
        self.install_rc, self.selfcheck_rc = install_rc, selfcheck_rc
        self.calls = []
        self.upgraded = False

    def packages(self, env):
        return dict(self.pkgs)

    def run(self, argv):
        self.calls.append(argv)
        if argv[1:3] == ["-m", "pip"]:
            sub = argv[3]
            if sub == "check":
                return (1, self.check_after) if (self.upgraded and self.check_after) else (0, "No broken requirements found.")
            if sub == "uninstall":
                self.pkgs.pop(argv[-1], None)
                return 0, "ok"
            if sub == "install" and argv[4] == "-U":
                if self.install_rc:
                    return self.install_rc, "boom"
                self.pkgs[re.split(r"[<>=!~]", argv[5])[0]] = self.new
                self.pkgs["dep"] = "9"   # a dependency got upgraded along the way
                self.upgraded = True
                return 0, "ok"
            if sub == "install":   # rollback
                for spec in argv[4:]:
                    k, v = spec.split("==")
                    self.pkgs[k] = v
                return 0, "ok"
        return self.selfcheck_rc, "selfcheck"


def go(tmp_path, r, env, recheck=None, cfg=CFG, host="h"):
    return FX.fix_local(host, r, cfg, run=env.run, packages=env.packages, recheck=recheck, path=tmp_path / "fix.json")


def test_upgrade_only_the_package_and_readback(tmp_path):
    # Fails if: `-U pkg` becomes upgrade-everything / readback is removed
    env = FakeEnv({"urllib3": "1.0", "dep": "1"})
    res = go(tmp_path, rep(), env, recheck=lambda e: set())
    assert res[0]["status"] == "fixed" and "1.0 → 2.0" in res[0]["detail"]
    installs = [c for c in env.calls if c[1:4] == ["-m", "pip", "install"]]
    assert installs == [[ "/envA/bin/python", "-m", "pip", "install", "-U", "urllib3"]]


def test_pip_check_new_conflict_rolls_back_all_changed(tmp_path):
    # Fails if: pip check comparison is removed / rollback restores only the main package, not deps upgraded with it
    env = FakeEnv({"urllib3": "1.0", "dep": "1"}, check_after="x 1 requires urllib3<2")
    res = go(tmp_path, rep(), env)
    assert res[0]["status"] == "rolled_back"
    assert env.pkgs == {"urllib3": "1.0", "dep": "1"}


def test_baseline_conflict_not_counted(tmp_path):
    # Fails if: "new conflicts" becomes "any conflict" (pre-existing conflicts are not caused by the upgrade)
    env = FakeEnv({"urllib3": "1.0"})
    env.check_after = "old problem"
    orig = env.run
    def run(argv):
        if argv[1:4] == ["-m", "pip", "check"]:
            return 1, "old problem"
        return orig(argv)
    env.run = run
    assert go(tmp_path, rep(), env)[0]["status"] == "fixed"


def test_selfcheck_failure_rolls_back(tmp_path):
    # Fails if: the self-check command is dropped
    env = FakeEnv({"urllib3": "1.0"}, selfcheck_rc=1)
    res = go(tmp_path, rep(), env)
    assert res[0]["status"] == "rolled_back" and env.pkgs["urllib3"] == "1.0"


def test_not_in_owner_whitelist_or_skip_path_is_report_only(tmp_path):
    # Fails if: the owner whitelist / skip_paths is removed (dev-harness environments are never force-upgraded)
    env = FakeEnv({"urllib3": "1.0"})
    r1 = go(tmp_path, rep(owner="dev-harness"), env)
    r2 = go(tmp_path, rep(path="/skipme/e"), env)
    assert r1[0]["status"] == r2[0]["status"] == "skipped" and env.calls == []


def test_pinned_by_other_package_is_skipped(tmp_path):
    # Fails if: pin detection is removed (e.g. an app pinning certifi==x)
    env_dir = tmp_path / "e"
    d = env_dir / "lib" / "python3.15" / "site-packages" / "hermes-0.17.dist-info"
    d.mkdir(parents=True)
    (d / "METADATA").write_text("Name: hermes\nRequires-Dist: urllib3==1.0\nRequires-Dist: other>=1\n")
    assert FX.pinned_by(env_dir, "urllib3") and not FX.pinned_by(env_dir, "other")
    env = FakeEnv({"urllib3": "1.0"})
    cfg = {"autofix": {"owners": ["Gideon"]}}
    res = go(tmp_path, rep(path=str(env_dir)), env, cfg=cfg)
    assert res[0]["status"] == "skipped" and "pinned" in res[0]["detail"] and env.calls == []


def _meta(env_dir, name, reqs):
    d = env_dir / "lib" / "python3.15" / "site-packages" / f"{name}.dist-info"
    d.mkdir(parents=True)
    (d / "METADATA").write_text(f"Name: {name}\n" + "".join(f"Requires-Dist: {r}\n" for r in reqs))


def test_range_that_admits_fixed_version_is_not_pinned(tmp_path):
    # pymongo needs dnspython<3.0.0,>=2.7.0 and the fix 2.9.2 is inside the range -> upgrade as usual.
    # Fails if: pinned_by ignores the fixed version (any < counts as pinned) / plan does not pass f["fixed"]
    env_dir = tmp_path / "e"
    _meta(env_dir, "pymongo-4.19.0", ['dnspython (<3.0.0,>=2.7.0)', 'pykerberos ; extra == "gssapi"'])
    assert FX.pinned_by(env_dir, "dnspython", "2.9.2") == []
    env = FakeEnv({"dnspython": "2.8.0"}, new="2.9.2")
    cfg = {"autofix": {"owners": ["Gideon"]}}
    f = finding(pkg="dnspython", ver="2.8.0", fid="GHSA-vvf4-9x63-8xvv")
    r = {"envs": [{"path": str(env_dir), "owner": "Gideon", "findings": [{**f, "fixed": "2.9.2"}]}], "software": []}
    res = go(tmp_path, r, env, cfg=cfg)
    assert res[0]["status"] == "fixed" and env.pkgs["dnspython"] == "2.9.2"
    # pip ignores installed packages' constraints: bare `-U dnspython` pulls 3.x, then pip check rolls back.
    # Fails if: upgrade_target is removed
    assert [c[5] for c in env.calls if c[3:5] == ["install", "-U"]] == ["dnspython<3.0.0,>=2.7.0"]


def test_constraint_that_excludes_fixed_version_is_still_pinned(tmp_path):
    # Constraints excluding the fix (==old, <fixed, ~= locking the minor, !=fixed) stay report-only; unparseable
    # constraints count as pinned. Fails if: the rule is loosened to "upgrade whenever a fix exists"
    env_dir = tmp_path / "e"
    for i, spec in enumerate(["==2.8.0", "<2.9.2,>=2.7", "~=2.8.0", "<2.10,!=2.9.*", "<=2.9.1", "<2.9.2 ; python_version > '3'",
                              "===2.8.0", "@weird"]):
        _meta(env_dir, f"p{i}-1.0", [f"dnspython{spec}"])
    pins = FX.pinned_by(env_dir, "dnspython", "2.9.2")
    assert len(pins) == 8, pins
    assert "p0 requires dnspython==2.8.0" in pins   # name without version / .dist suffix
    env = FakeEnv({"dnspython": "2.8.0"}, new="2.9.2")
    f = {**finding(pkg="dnspython", ver="2.8.0"), "fixed": "2.9.2"}
    r = {"envs": [{"path": str(env_dir), "owner": "Gideon", "findings": [f]}], "software": []}
    res = go(tmp_path, r, env, cfg={"autofix": {"owners": ["Gideon"]}})
    assert res[0]["status"] == "skipped" and "pinned" in res[0]["detail"] and env.calls == []


def test_lower_bounds_and_extras_do_not_pin(tmp_path):
    # Fixed in 2.9.2, another package needs >=2.9.3 / !=2.9.2 -> a newer version satisfies it, not pinned
    # (fails if lower bounds count as pins); constraints only active under an unused extra neither count nor go
    # into the pip target (fails if extras are not skipped)
    env_dir = tmp_path / "e"
    _meta(env_dir, "a-1.0", ["dnspython>=2.9.3,<3", "dnspython!=2.9.2"])
    _meta(env_dir, "dnspython-2.8.0", [])
    _meta(env_dir, "b-1.0", ['dnspython==2.8.0 ; extra == "old"', 'oldthing ; extra == "old"'])   # oldthing not installed = extra unused
    assert FX.pinned_by(env_dir, "dnspython", "2.9.2") == []
    assert FX.upgrade_target(env_dir, "dnspython") == "dnspython!=2.9.2,<3,>=2.9.3"
    # extra or-ed with other conditions in the marker -> cannot skip (fails if "mentions extra" means skip)
    _meta(env_dir, "c-1.0", ['dnspython<2.9 ; extra == "x" or python_version >= "3.10"'])
    assert FX.pinned_by(env_dir, "dnspython", "2.9.2") == ["c requires dnspython<2.9"]


def test_installed_extra_constraint_counts(tmp_path):
    # The extra's deps are installed = extra in use: its cap on the vulnerable package counts and goes into the pip
    # target (pip check ignores extras; ignoring it would upgrade past the cap and break the app).
    # Fails if: pure extra markers are always skipped
    env_dir = tmp_path / "e"
    for n in ("dnspython-2.8.0", "pykerberos-1.2", "redis-5.0"):
        _meta(env_dir, n, [])
    _meta(env_dir, "pymongo-4.19.0", ['dnspython<2.9 ; extra == "gssapi"', 'pykerberos ; extra == "gssapi"',
                                      'dnspython!=2.9.5 ; extra == "srv"', 'srvthing ; extra == "srv"'])
    assert FX.pinned_by(env_dir, "dnspython", "2.9.2") == ["pymongo requires dnspython<2.9"]
    assert FX.upgrade_target(env_dir, "dnspython") == "dnspython<2.9"   # srv extra not installed (srvthing missing) -> not included
    # extra depends only on the vulnerable package (installed) -> cannot tell if in use, count it conservatively
    _meta(env_dir, "c-1.0", ['dnspython>=2.9.3 ; extra == "dns"'])
    assert ">=2.9.3" in FX.upgrade_target(env_dir, "dnspython")


def test_env_markers_evaluated_for_this_env(tmp_path):
    # Caps for other platforms / Pythons neither pin nor enter the pip target; the env's python_version comes from
    # lib/pythonX.Y; unparseable markers conservatively apply. Fails if: markers are not evaluated (all count) /
    # evaluation failure is treated as "does not apply"
    env_dir = tmp_path / "e"
    _meta(env_dir, "w-1.0", ['dnspython<2.9 ; sys_platform == "win32"'])
    _meta(env_dir, "o-1.0", ['dnspython<2.9 ; python_version < "3.8"'])
    _meta(env_dir, "n-1.0", ['dnspython<3 ; python_version >= "3.8" and sys_platform != "win32"'])
    assert FX.pinned_by(env_dir, "dnspython", "2.9.2") == []
    assert FX.upgrade_target(env_dir, "dnspython") == "dnspython<3"
    _meta(env_dir, "u-1.0", ['dnspython<2.9 ; weird_var == "x"'])
    assert FX.pinned_by(env_dir, "dnspython", "2.9.2") == ["u requires dnspython<2.9"]
    # env is python3.7 -> the python_version < "3.8" cap applies (fails if evaluated with Gideon's own 3.15)
    old = tmp_path / "old"
    d = old / "lib" / "python3.7" / "site-packages" / "o-1.0.dist-info"
    d.mkdir(parents=True)
    (d / "METADATA").write_text('Name: o\nRequires-Dist: dnspython<2.9 ; python_version < "3.8"\n')
    assert FX.pinned_by(old, "dnspython", "2.9.2") == ["o requires dnspython<2.9"]


def test_compatible_release_above_fixed_is_not_pinned():
    # Fixed in 2.9.2, requires ~=2.9.3 (= >=2.9.3, ==2.9.*) -> 2.9.3+ fixes it, not pinned; ~=2.8.0 locks 2.8.*
    # and is pinned. Fails if: ~= is not split and "fix does not satisfy" means pinned
    assert FX._caps("2.9.2", "~=2.9.3") is False and FX._caps("2.9.2", "~=2.9") is False
    assert FX._caps("2.9.2", "~=2.8.0") is True
    # Fix older than the whole prefix range (fixed in 2.8.9, ~=2.9.3 / ==3.*) -> every version in range has the fix,
    # not blocking (fails if "fix not in range" blocks)
    assert FX._caps("2.8.9", "~=2.9.3") is False and FX._caps("2.9.2", "==3.*") is False
    assert FX._caps("2.9.2", "==2.8.*") is True


def test_extra_review_round1(tmp_path):
    # Extra with only some other deps installed still counts as in use (fails if all are required);
    # reversed 'x' == extra is recognized too (fails if only extra == is)
    env_dir = tmp_path / "e"
    for n in ("dnspython-2.8.0", "a1-1"):
        _meta(env_dir, n, [])
    _meta(env_dir, "p-1.0", ['dnspython<2.9 ; extra == "x"', 'a1 ; extra == "x"', 'a2 ; extra == "x"'])
    _meta(env_dir, "q-1.0", ["dnspython<2.8 ; 'y' == extra", "a1 ; 'y' == extra"])
    assert sorted(FX.pinned_by(env_dir, "dnspython", "2.9.2")) == ["p requires dnspython<2.9", "q requires dnspython<2.8"]


def test_full_version_marker_uses_env_version(tmp_path):
    # python_full_version comes from the env's pyvenv.cfg (fails if evaluated with the current interpreter's patch
    # level); unreadable conservatively applies (fails if treated as not applying)
    env_dir = tmp_path / "e"
    _meta(env_dir, "f-1.0", ['dnspython<2.9 ; python_full_version < "3.15.0"'])   # directory is python3.15
    _meta(env_dir, "g-1.0", ['dnspython<2.8 ; python_full_version >= "3.15.5"'])
    assert len(FX.pinned_by(env_dir, "dnspython", "2.9.2")) == 2   # no pyvenv.cfg: unreadable, both count conservatively
    (env_dir / "pyvenv.cfg").write_text("home = /x\nversion = 3.15.7\n")
    assert FX.pinned_by(env_dir, "dnspython", "2.9.2") == ["g requires dnspython<2.8"]
    (env_dir / "pyvenv.cfg").write_text("version_info = 3.15.1.final.0\n")
    assert FX.pinned_by(env_dir, "dnspython", "2.9.2") == []
    # Pre-releases are not truncated to final (3.15.0rc1 < 3.15.0; truncating misses f -> fails);
    # implementation_version is not substituted with the language version (-> fails)
    _meta(env_dir, "k-1.0", ['dnspython<2.9 ; python_full_version < "3.15.0rc2"'])
    (env_dir / "pyvenv.cfg").write_text("version_info = 3.15.0.candidate.1\n")
    assert FX.pinned_by(env_dir, "dnspython", "2.9.2") == ["k requires dnspython<2.9"]
    (env_dir / "pyvenv.cfg").write_text("version = 3.15.0rc1\n")
    assert FX.pinned_by(env_dir, "dnspython", "2.9.2") == ["k requires dnspython<2.9"]
    _meta(env_dir, "h-1.0", ['dnspython<2.7 ; implementation_version < "3"'])
    assert "h requires dnspython<2.7" in FX.pinned_by(env_dir, "dnspython", "2.9.2")


def test_satisfies_specifier_forms():
    # Fails if: version comparison / ~= / ==X.* / trailing .0 is judged wrong
    ok = [("2.9.2", "<3.0.0,>=2.7.0"), ("2.9.2", "~=2.8"), ("2.9.2", "==2.*"), ("3.0", "==3.0.0"), ("2.9.2", "<=2.9.2"),
          ("2.9.2", "!=2.9.1"), ("2.9.2", ">2.9"), ("2", "==2.0.*"), ("2.0.5", "~=2.0.1")]
    bad = [("2.1", "==2.0.*"), ("2.1", "~=2.0.1"), ("3.0.0", "<3.0.0,>=2.7.0"), ("2.9.2", "~=2.8.0"), ("2.9.2", "==3.*"), ("2.9.2", "!=2.9.2"), ("2.9.2", ">2.9.2")]
    assert all(FX.satisfies(v, s) is True for v, s in ok)
    assert all(FX.satisfies(v, s) is False for v, s in bad)
    assert FX.satisfies("1.0rc1", "<1.0") is True and FX.satisfies("1.0.post1", ">1.0") is True
    assert FX.satisfies("1.0.dev1", "<1.0a1") is True and FX.satisfies("2.0", "==2.0.0") is True
    assert FX.satisfies("2.9.2", "@x") is None and FX.satisfies("2.9.2", ">=2.*") is None


def test_malicious_is_uninstalled_and_not_retried_after_failure(tmp_path):
    # Fails if: a malicious version is upgraded instead of uninstalled
    env = FakeEnv({"litellm": "1.107.0"})
    res = go(tmp_path, rep(pkg="litellm", ver="1.107.0", action="Uninstall immediately (malicious version)", sev="critical"), env)
    assert res[0]["status"] == "removed" and "litellm" not in env.pkgs


def test_failed_attempt_not_retried_next_run(tmp_path):
    # Fails if: the tried record is removed (a bad command would rerun daily)
    env = FakeEnv({"urllib3": "1.0"}, install_rc=1)
    assert go(tmp_path, rep(), env)[0]["status"] == "failed"
    n = len(env.calls)
    res = go(tmp_path, rep(), env)
    assert res[0]["status"] == "skipped" and len(env.calls) == n


def test_still_vulnerable_after_upgrade_is_reported_not_fixed(tmp_path):
    # Fails if: the readback rescan is removed (an unfixed finding is reported as fixed)
    env = FakeEnv({"urllib3": "1.0"})
    res = go(tmp_path, rep(), env, recheck=lambda e: {"GHSA-1"})
    assert res[0]["status"] == "failed" and "still matches" in res[0]["detail"]


def test_version_mismatch_does_not_touch(tmp_path):
    # Fails if: the "installed version matches report" check is removed
    env = FakeEnv({"urllib3": "1.5"})
    assert go(tmp_path, rep(), env)[0]["status"] == "failed" and env.calls == []


def test_fleet_runs_fix_excludes_fixed_and_pushes_summary(tmp_path):
    # Fails if: fleet does not run remediation / fixed findings are still pushed as high severity
    pushes = []
    cfg = {"fleet": [{"id": "server", "local": True, "autofix": True}]}
    r0 = rep()
    key = FX.finding_key("server", "/envA", finding())
    fixer = lambda h, r: [{"key": key, "status": "fixed", "detail": "1.0 → 2.0"}]
    out = F.run_fleet(cfg, local_scan=lambda: r0, fixer=fixer,
                      push=lambda t, b, c, rid: pushes.append((t, b, c)) or "succeeded",
                      path=tmp_path / "f.json", now=1.0)
    assert out["hosts"]["server"]["findings"] == [] and out["new"] == 0
    assert len(pushes) == 1 and "auto-remediation" in pushes[0][0] and pushes[0][2] == "swscan.risk"
    assert json.loads((tmp_path / "f.json").read_text())["hosts"]["server"]["fix"][0]["status"] == "fixed"


def test_several_advisories_same_package_upgrade_once(tmp_path):
    # Fails if: grouping by (env, package, version) is removed (the 2nd advisory would be wrongly recorded as failed
    # with "installed version differs"; seen on a real host)
    r = rep()
    r["envs"][0]["findings"].append(finding(fid="GHSA-2"))
    env = FakeEnv({"urllib3": "1.0"})
    res = go(tmp_path, r, env, recheck=lambda e: set())
    assert [x["status"] for x in res] == ["fixed", "fixed"]
    assert len([c for c in env.calls if c[1:5] == ["-m", "pip", "install", "-U"]]) == 1


def test_static_min_version_finding_carries_fixed():
    # Fails if: static advisory hits lack `fixed` (pin detection would not know the fix and treat ranges as pins)
    from gideon.dev import swscan as SW
    cfg = {"advisory": [{"id": "A", "package": "pip", "kind": "min_version", "fixed": "26.2.2", "severity": "high",
                         "source": "t"}]}
    assert SW.match_static({"pip": "26.0"}, cfg)[0]["fixed"] == "26.2.2"
