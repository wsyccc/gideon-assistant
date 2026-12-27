# -*- coding: utf-8 -*-
"""swscan 4-host aggregation: fake ssh / fake push, no network, no subprocesses. Each comment says which change would make it fail.
Push titles/bodies asserted below are owner-facing Chinese by design; finding `action` values are Chinese advisory text."""
from __future__ import annotations

import calendar
import json

from gideon import plainout
from gideon.dev import swscan_fleet as F
from gideon.dev import swscan_sw as W

CFG = {"fleet": [
    {"id": "server", "local": True},
    {"id": "rusty", "ssh": ["ssh", "rusty"], "repo": "~/Personal/Gideon"},
    {"id": "mac", "ssh": ["ssh", "mac"], "optional": True},
]}
FIND = {"id": "PYPI-x", "package": "litellm", "version": "1.107.0", "severity": "critical", "action": "Uninstall immediately (malicious version)"}
REP = {"envs": [{"path": "/h/.venv", "owner": "Gideon", "findings": [FIND]}], "software": [], "bad_sources": []}
CLEAN = {"envs": [], "software": [], "bad_sources": []}


def fake_run(table):
    def run(argv, timeout=None):
        for k, v in table.items():
            if k in argv:
                if isinstance(v, Exception):
                    raise v
                return v
        return 255, "ssh: no route"
    return run


def go(tmp_path, run, pushes, cfg=CFG, local=CLEAN):
    def push(title, body, cat, rid):
        pushes.append((title, body, cat, rid))
        return "succeeded"
    return F.run_fleet(cfg, run=run, local_scan=lambda: local, push=push, path=tmp_path / "f.json", now=1.0)


def test_alert_has_pasteable_command_and_dedup(tmp_path):
    # Fails if: pasteable command dropped / alerted dedupe removed
    pushes = []
    run = fake_run({"rusty": (1, json.dumps(REP, indent=1)), "mac": (255, "Connection timed out")})
    r = go(tmp_path, run, pushes)
    assert len(pushes) == 1 and pushes[0][2] == "swscan.risk"
    body = pushes[0][1]
    assert "rusty:litellm==1.107.0" in body and "在 rusty 上处理 litellm" in body and "ssh rusty" in body and "pip uninstall -y litellm" in body
    assert r["hosts"]["rusty"]["ok"] and not r["hosts"]["mac"]["ok"]
    go(tmp_path, run, pushes)
    assert len(pushes) == 1


def test_fixed_then_reappears_alerts_again(tmp_path):
    # Fails if: alerted entries for fixed findings are not cleared
    pushes = []
    go(tmp_path, fake_run({"rusty": (1, json.dumps(REP, indent=1)), "mac": (0, json.dumps(CLEAN, indent=1))}), pushes)
    go(tmp_path, fake_run({"rusty": (0, json.dumps(CLEAN, indent=1)), "mac": (0, json.dumps(CLEAN, indent=1))}), pushes)
    go(tmp_path, fake_run({"rusty": (1, json.dumps(REP, indent=1)), "mac": (0, json.dumps(CLEAN, indent=1))}), pushes)
    assert len(pushes) == 2


def test_unreachable_is_not_clean_and_mac_optional(tmp_path):
    # Fails if: unreachable treated as ok / mac not optional
    pushes = []
    r = go(tmp_path, fake_run({"mac": (255, "timeout")}), pushes)
    assert not r["hosts"]["rusty"]["ok"] and "no route" in r["hosts"]["rusty"]["error"]
    assert not F.ok_overall(r)
    r2 = go(tmp_path, fake_run({"rusty": (0, json.dumps(CLEAN, indent=1))}), pushes)
    assert F.ok_overall(r2) and r2["hosts"]["mac"].get("optional")
    assert "❌" in F.summarize(r2)


def test_failed_host_keeps_last_good_findings(tmp_path):
    # Fails if: previous findings are wiped on failure
    pushes = []
    go(tmp_path, fake_run({"rusty": (1, json.dumps(REP, indent=1)), "mac": (0, json.dumps(CLEAN, indent=1))}), pushes)
    r = go(tmp_path, fake_run({"mac": (0, json.dumps(CLEAN, indent=1))}), pushes)
    assert r["hosts"]["rusty"]["findings"] and len(pushes) == 1


def test_exception_in_one_host_does_not_stop_round(tmp_path):
    # Fails if: one host's exception sinks the whole round
    r = go(tmp_path, fake_run({"rusty": OSError("boom"), "mac": (0, json.dumps(CLEAN, indent=1))}), [])
    assert not r["hosts"]["rusty"]["ok"] and r["hosts"]["mac"]["ok"] and r["hosts"]["server"]["ok"]


def test_local_severe_alert_has_no_ssh_prefix(tmp_path):
    # Fails if: local findings also get an ssh prefix
    pushes = []
    go(tmp_path, fake_run({"rusty": (0, json.dumps(CLEAN, indent=1)), "mac": (0, json.dumps(CLEAN, indent=1))}), pushes, local=REP)
    assert "细节:server litellm:PYPI-x;/h/.venv/bin/python -m pip uninstall" in pushes[0][1] and "ssh" not in pushes[0][1]


def test_real_config_covers_all_machines():
    # Fails if: a host is missing; inventory hosts must have no autofix and a valid kind (report only)
    from gideon.dev import swscan as SW
    from gideon.dev.swscan_remote import KINDS
    fl = SW.load_config()["fleet"]
    assert [m["id"] for m in fl] == ["server", "rusty", "friday", "ubuntu4", "nas", "ha", "unraid", "router", "router-bedroom", "router-kids", "mac"]
    for m in fl:
        if m.get("inventory"):
            assert m["inventory"] in KINDS and not m.get("autofix")


def test_stale_remote_clone_usage_text_is_failure_not_json(tmp_path):
    # Fails if: `{relay,...}` in the argparse usage line is taken as JSON start (JSONDecodeError or false ok)
    usage = "usage: gideon-dev [-h]\n                  {relay,gen,status} ...\ngideon-dev: error: invalid choice: 'swscan'"
    r = go(tmp_path, fake_run({"rusty": (2, usage), "mac": (0, json.dumps(CLEAN, indent=1))}), [])
    assert not r["hosts"]["rusty"]["ok"] and "too old" in r["hosts"]["rusty"]["error"]
    assert r["hosts"]["mac"]["ok"]


def test_critical_listed_before_high(tmp_path):
    # Fails if: not sorted by severity -> critical pushed out by the 8-package cap
    hi = {**FIND, "id": "H", "severity": "high", "action": "Upgrade"}
    rep = {"envs": [{"path": f"/e{i}", "owner": "x", "findings": [{**hi, "package": f"p{i}"}]} for i in range(10)]
           + [{"path": "/c", "owner": "x", "findings": [FIND]}], "software": [], "bad_sources": []}
    pushes = []
    go(tmp_path, fake_run({"rusty": (0, json.dumps(rep, indent=1)), "mac": (0, json.dumps(CLEAN, indent=1))}), pushes)
    assert "litellm" in pushes[0][1]


def test_swscan_fleet_service_registered():
    # Fails if: swscan-fleet in services.toml moves off the server / its command changes
    from gideon.dev import deploy as D
    sv = {s.id: s for s in D.load_services()}["swscan-fleet"]
    assert sv.host == "server" and sv.kind == "cron" and "swscan --fleet" in sv.command


def test_many_envs_same_package_merge_into_one_line(tmp_path):
    # Fails if: merging by (host, package, version) is removed -> the same package takes N lines in one message (flooding)
    envs = [{"path": f"/h/e{i}/.venv", "owner": "unknown",
             "findings": [{"id": f"GHSA-{j}", "package": "pillow", "version": "9.0", "severity": "high", "action": "Upgrade"}
                          for j in range(3)]} for i in range(30)]
    pushes = []
    run = fake_run({"rusty": (0, json.dumps({"envs": envs, "software": [], "bad_sources": []}, indent=1))})
    go(tmp_path, run, pushes)
    assert len(pushes) == 1
    title, body = pushes[0][0], pushes[0][1]
    assert "新增 90 条" in title and "1 个包" in title
    assert body.count("pillow==9.0") == 1 and "3 条公告 · 30 个环境" in body


def test_alert_caps_packages_and_states_total(tmp_path):
    # red if: the first-5-packages cap per host is gone / 「等共 N 个」 is gone / more than the 8 lines of the plain-language gate
    envs = [{"path": "/h/.venv", "owner": "x", "findings": [
        {"id": f"G{k}", "package": f"p{k}", "version": "1", "severity": "high", "action": "Upgrade"} for k in range(12)]}]
    pushes = []
    go(tmp_path, fake_run({"rusty": (0, json.dumps({"envs": envs, "software": [], "bad_sources": []}, indent=1))}), pushes)
    assert "12 个包" in pushes[0][0] and "等共 12 个" in pushes[0][1] and len(pushes[0][1].splitlines()) <= 8
    assert "p5==1" not in pushes[0][1].split("细节:")[0]


# ---------- stage 8: a stale remote clone made every scan fail with rc=2, logged but never surfaced ----------
RUSTY = {"fleet": [{"id": "rusty", "ssh": ["ssh", "rusty"], "repo": "~/Personal/Gideon", "autopull": True, "global_apply": True},
                   {"id": "mac", "ssh": ["ssh", "mac"], "optional": True}]}
USAGE = "usage: gideon-dev ...\ngideon-dev: error: unrecognized arguments: --global"
BREWREP = {"envs": [], "bad_sources": [], "software": [
    {"kind": "brew", "name": "docker", "version": "29.9.3", "where": "/opt/homebrew/Cellar", "findings": []},
    {"kind": "brew", "name": "colima", "version": "0.10.3", "where": "/opt/homebrew/Cellar", "findings": []}]}


def rusty_world(sync_line, scan=(0, json.dumps(BREWREP, indent=1))):
    calls = []

    def run(argv, timeout=None):
        calls.append((argv, timeout))
        if argv[0] == "ssh" and argv[1] == "mac":
            return 255, "Connection timed out"
        if "git fetch" in argv[-1]:
            return (0 if sync_line.startswith("SYNC ok") else 5), sync_line + "\n"
        return scan
    return run, calls


def day(n):
    return 1_800_000_000 + n * 86400


def go_day(tmp_path, run, pushes, n):
    def push(title, body, cat, rid):
        pushes.append((title, body, cat, rid))
        return "succeeded"
    return F.run_fleet(RUSTY, run=run, push=push, path=tmp_path / "f.json", now=day(n))


# Remote clone behind (dirty, not pulled) -> pushed to the owner on the first round, not repeated for the same stuck state, reset once fixed. Fails without the clone alert.
def test_remote_clone_behind_pushes_alex_once(tmp_path):
    pushes = []
    run, _ = rusty_world("SYNC dirty main 295", scan=(2, USAGE))
    r = go_day(tmp_path, run, pushes, 0)
    assert r["hosts"]["rusty"]["sync"]["behind"] == 295 and not r["hosts"]["rusty"]["sync"]["ok"]
    assert len(pushes) == 1 and "[rusty] Gideon clone 没跟上 main" in pushes[0][1] and "295" in pushes[0][1]
    assert pushes[0][2] == "swscan.risk"
    go_day(tmp_path, run, pushes, 0)
    assert len(pushes) == 1
    ok, _ = rusty_world("SYNC ok main 0 aaaaaaaa bbbbbbbb")
    r = go_day(tmp_path, ok, pushes, 1)
    assert r["hosts"]["rusty"]["ok"] and "clone_sig" not in r["health"]["rusty"] and len(pushes) == 1


# Scan fails 2 days in a row (clone sync ok but scan rc=2) -> pushed on day 2, not on day 3; counting restarts after a success.
# Fails if: the FAIL_DAYS rule is removed (fleet.log only) / a same-day rerun counts as 2 days.
def test_two_consecutive_failed_days_push_once(tmp_path):
    pushes = []
    run, _ = rusty_world("SYNC ok main 0 aaaaaaaa aaaaaaaa", scan=(2, USAGE))
    go_day(tmp_path, run, pushes, 0)
    go_day(tmp_path, run, pushes, 0)   # a same-day rerun is not day 2
    assert pushes == []
    go_day(tmp_path, run, pushes, 1)
    assert len(pushes) == 1 and "[rusty] 巡检连续 2 天失败" in pushes[0][1] and "unrecognized arguments" in pushes[0][1]
    go_day(tmp_path, run, pushes, 2)
    assert len(pushes) == 1
    good, _ = rusty_world("SYNC ok main 0 aaaaaaaa aaaaaaaa")
    go_day(tmp_path, good, pushes, 3)
    go_day(tmp_path, run, pushes, 4)
    go_day(tmp_path, run, pushes, 5)
    assert len(pushes) == 2


# Push not delivered (rejected / failed) is not recorded as pushed; pushed again next round.
def test_health_push_failure_retried_next_round(tmp_path):
    run, _ = rusty_world("SYNC branch feature/x 3", scan=(2, USAGE))
    seen = []
    F.run_fleet(RUSTY, run=run, push=lambda *a: seen.append(a) or "failed", path=tmp_path / "f.json", now=day(0))
    F.run_fleet(RUSTY, run=run, push=lambda *a: seen.append(a) or "succeeded", path=tmp_path / "f.json", now=day(0))
    F.run_fleet(RUSTY, run=run, push=lambda *a: seen.append(a) or "succeeded", path=tmp_path / "f.json", now=day(0))
    assert len(seen) == 2 and "not on main" in seen[0][1]


# Sync first, then scan with --global-apply and a long timeout; the fleet.log summary lists rusty's brew packages. Fails without autopull / the brew list.
def test_sync_before_scan_and_brew_list_in_summary(tmp_path):
    run, calls = rusty_world("SYNC ok main 0 0bdf5610 deadbeef")
    r = go_day(tmp_path, run, [], 0)
    rusty = [(a, t) for a, t in calls if a[1] == "rusty"]
    assert "git fetch" in rusty[0][0][-1] and rusty[0][1] >= 1800
    assert rusty[1][0][-1].endswith("swscan --json --global --global-apply") and rusty[1][1] >= 3600
    s = F.summarize(r)
    assert "rusty: ok" in s and "clone sync: ok up to date with main (0bdf5610->deadbeef)" in s
    assert "brew (2): colima 0.10.3, docker 29.9.3" in s


# Unrecognized sync output (unreachable) = error, never "synced".
def test_sync_unreachable_is_error():
    s = F.sync_clone(["ssh", "rusty"], "~/Personal/Gideon", lambda argv, timeout=None: (255, "ssh: connect timed out"))
    assert not s["ok"] and s["status"] == "error" and "timed out" in s["detail"]


# Real config: every ssh clone host (not optional, not inventory) must autopull so no clone sits on stale code. Fails if rusty loses autopull.
def test_real_config_clone_hosts_autopull():
    from gideon.dev import swscan as SW
    for m in SW.load_config()["fleet"]:
        if m.get("ssh") and not m.get("inventory") and not m.get("optional"):
            assert m.get("autopull"), m["id"]


# Same keys with a changed body (total changed) pushed again with the same rid -> notify rejects "request_id already used for another request" every day. Fails if rid ignores the body.
def test_alert_rid_changes_with_body(tmp_path):
    pushes = []
    go(tmp_path, fake_run({"rusty": (1, json.dumps(REP, indent=1))}), pushes)   # push A: "1 new"
    a_key = json.loads((tmp_path / "f.json").read_text())["alerted"][0]
    rep2 = {**REP, "envs": REP["envs"] + [{"path": "/h2/.venv", "owner": "Gideon", "findings": [{**FIND, "package": "x"}]}]}
    run2 = fake_run({"rusty": (1, json.dumps(rep2, indent=1))})
    F.run_fleet(CFG, run=run2, local_scan=lambda: CLEAN, push=lambda *a: "succeeded", path=tmp_path / "f.json", now=1.0)
    st = json.loads((tmp_path / "f.json").read_text())
    st["alerted"] = [k for k in st["alerted"] if k != a_key]   # only B remains pushed; A is new again, but the total changed
    (tmp_path / "f.json").write_text(json.dumps(st))
    go(tmp_path, run2, pushes)
    assert "共 2 条" in pushes[1][0] and pushes[0][3] != pushes[1][3]


# Sync failed (dirty / behind) = code unverified: scan only, no --global-apply. Fails without the trusted check.
def test_sync_failed_scans_without_apply(tmp_path):
    run, calls = rusty_world("SYNC dirty main 3")
    go_day(tmp_path, run, [], 0)
    scan = [a for a, _ in calls if a[1] == "rusty" and "swscan" in a[-1]][0]
    assert scan[-1].endswith("swscan --json --global")


# Failure days with a gap (day 0 and day 3) are not consecutive, not pushed. Fails without gap reset.
def test_non_consecutive_failures_not_alerted(tmp_path):
    pushes = []
    run, _ = rusty_world("SYNC ok main 0 a a", scan=(2, USAGE))
    go_day(tmp_path, run, pushes, 0)
    go_day(tmp_path, run, pushes, 3)
    assert pushes == []
    go_day(tmp_path, run, pushes, 4)
    assert len(pushes) == 1 and "连续 2 天" in pushes[0][1]


# fleet keeps notified state in fleet.json global_state (recorded only after a successful push). Fails if fleet does not pass / save state.
def test_fleet_global_pending_persisted(tmp_path):
    cfg = {"fleet": [{"id": "server", "local": True}]}
    gl = {"plan": [], "results": [], "asked": [{"name": "ffmpeg", "eco": "brew", "cur": "8", "to": "9", "action": "ask", "detail": ""}]}
    kw = dict(local_scan=lambda: CLEAN, path=tmp_path / "f.json", now=1.0)
    r1 = F.run_fleet(cfg, global_runner=lambda h, a: gl, push=lambda *a: "failed", **kw)
    assert r1["global_state"]["asked"] == {}
    sent = []
    r2 = F.run_fleet(cfg, global_runner=lambda h, a: {"plan": [], "results": [], "asked": []},
                     push=lambda *a: sent.append(a[1]) or "succeeded", **kw)
    assert sent == []   # the remote no longer reports ffmpeg (nothing pending) -> no push; its asked key is cleared
    r3 = F.run_fleet(cfg, global_runner=lambda h, a: gl, push=lambda *a: sent.append(a[1]) or "succeeded", **kw)
    assert "ffmpeg" in sent[0] and list(r3["global_state"]["asked"]) == ["server|brew:ffmpeg|9|ask"]


# Local main ahead of origin/main -> untrusted: scan only, push the owner. Fails if ahead is treated as ok.
def test_sync_ahead_not_trusted():
    s = F.sync_clone(["ssh", "rusty"], "~/Personal/Gideon", lambda argv, timeout=None: (6, "SYNC ahead main 0 aaaa bbbb\n"))
    assert not s["ok"] and "commits origin/main lacks" in s["detail"]
    assert "rev-list --count origin/main..HEAD" in F.SYNC_SH


# Sync succeeded but the scan raised -> the sync result is still returned and the clone alert is not swallowed. Fails if except drops sync.
def test_sync_kept_when_scan_raises(tmp_path):
    def run(argv, timeout=None):
        if argv[1] == "mac":
            return 255, "x"
        if "git fetch" in argv[-1]:
            return 5, "SYNC dirty main 7\n"
        raise TimeoutError("scan hung")
    pushes = []
    r = go_day(tmp_path, run, pushes, 0)
    assert r["hosts"]["rusty"]["sync"]["status"] == "dirty" and "没跟上 main" in pushes[0][1]


# Two fleet rounds collide: the later one errors out (no fleet.json overwrite, no double action). Fails without fleet.lock.
def test_concurrent_fleet_refused(tmp_path):
    import fcntl
    import pytest
    with open(tmp_path / "f.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="is running"):
            go(tmp_path, fake_run({}), [])
    assert not (tmp_path / "f.json").exists()


# A pending notice that disappears and reappears gets a different rid (not deduped as a replay). Fails if rid ignores the time.
def test_reappearing_ask_gets_new_rid():
    from gideon.dev import swscan_global as G
    ask = {"name": "ffmpeg", "eco": "brew", "cur": "8", "to": "9", "action": "ask", "detail": ""}
    st, rids = {}, []
    def push(t, b, c, r):
        return rids.append(r) or "succeeded"
    G.push_global({"rusty": {"ok": True, "global": {"results": [], "asked": [ask]}}}, push, st, now=1.0)
    G.push_global({"rusty": {"ok": True, "global": {"results": [], "asked": []}}}, push, st, now=2.0)
    G.push_global({"rusty": {"ok": True, "global": {"results": [], "asked": [ask]}}}, push, st, now=3.0)
    assert len(rids) == 2 and rids[0] != rids[1]


# Health alert push fails the first time: a same-day retry needs a new rid (otherwise the failed receipt is replayed forever).
def test_health_retry_same_day_new_rid(tmp_path):
    run, _ = rusty_world("SYNC dirty main 3", scan=(2, USAGE))
    rids = []
    F.run_fleet(RUSTY, run=run, push=lambda t, b, c, r: rids.append(r) or "failed", path=tmp_path / "f.json", now=day(0))
    F.run_fleet(RUSTY, run=run, push=lambda t, b, c, r: rids.append(r) or "succeeded", path=tmp_path / "f.json", now=day(0) + 60)
    assert len(rids) == 2 and rids[0] != rids[1]


# Handoff raises -> this batch is not marked handoff-seen; next round re-sends only to the handoff (dev-harness misses nothing), no duplicate push. Fails with a shared seen set.
def test_handoff_crash_keeps_results_for_next_round(tmp_path):
    cfg = {"fleet": [{"id": "rusty", "local": True}]}
    res = [{"key": "k", "rid": "k@1", "name": "xz", "eco": "brew", "from": "5.8.3", "to": "5.8.4", "status": "fixed", "detail": "d"}]
    got = []

    def boom(hosts, c, now):
        raise RuntimeError("handoff down")

    def ok(hosts, c, now):
        got.append([r["rid"] for h in hosts.values() for r in (h.get("global") or {}).get("results", [])])
        return {"sent": 0, "done": [], "retry": [], "invalid": [], "broken": [], "heartbeat": ""}
    pushes = []
    kw = dict(local_scan=lambda: CLEAN, global_runner=lambda h, a: {"plan": [], "results": [dict(x) for x in res], "asked": []},
              push=lambda *a: pushes.append(a) or "succeeded", path=tmp_path / "f.json")
    F.run_fleet(cfg, handoff=boom, now=1.0, **kw)
    F.run_fleet(cfg, handoff=ok, now=2.0, **kw)
    F.run_fleet(cfg, handoff=ok, now=3.0, **kw)
    assert got == [["k@1"], []] and len(pushes) == 1   # handoff caught up, no repeated push


# ---------- apt security packages unattended will install wait one round first; alerts are written per machine ----------
# Replay round: 10 apt security packages on server + 13 on ubuntu4, unattended on for both,
# due to install a couple of hours later — it pushed "⚠️ 23 new high-severity" and the plain-language gate turned the body into "on the server" / "nothing for you to do".


def utc(s):
    return float(calendar.timegm(__import__("time").strptime(s, "%Y-%m-%d %H:%M:%S")))


SERVER_PKGS = [("dpkg-dev", "1.22.6ubuntu6.6", "1.22.6ubuntu6.7"), ("dpkg", "1.22.6ubuntu6.6", "1.22.6ubuntu6.7"),
               ("libbpf1", "1:1.3.0-2build2", "1:1.3.0-2ubuntu0.1"), ("libdpkg-perl", "1.22.6ubuntu6.6", "1.22.6ubuntu6.7"),
               ("libperl5.38t64", "5.38.2-3.2ubuntu0.7", "5.38.2-3.2ubuntu0.8"), ("patch", "2.7.6-7ubuntu0.24.04.1", "2.7.6-7ubuntu0.24.04.2"),
               ("perl-base", "5.38.2-3.2ubuntu0.7", "5.38.2-3.2ubuntu0.8"), ("perl-modules-5.38", "5.38.2-3.2ubuntu0.7", "5.38.2-3.2ubuntu0.8"),
               ("perl", "5.38.2-3.2ubuntu0.7", "5.38.2-3.2ubuntu0.8"), ("wget", "1.21.4-1ubuntu4.5", "1.21.4-1ubuntu4.6")]
U4_PKGS = [("dpkg-dev", "1.21.1ubuntu2.6", "1.21.1ubuntu2.7"), ("dpkg", "1.21.1ubuntu2.6", "1.21.1ubuntu2.7"),
           ("libbpf0", "1:0.5.0-1ubuntu22.04.1", "1:0.5.0-1ubuntu22.04.2"), ("libdpkg-perl", "1.21.1ubuntu2.6", "1.21.1ubuntu2.7"),
           ("libgd3", "2.3.0-2ubuntu2.3", "2.3.0-2ubuntu2.4"), ("libperl5.34", "5.34.0-3ubuntu1.11", "5.34.0-3ubuntu1.12"),
           ("patch", "2.7.6-7ubuntu0.22.04.1", "2.7.6-7ubuntu0.22.04.2"), ("perl-base", "5.34.0-3ubuntu1.11", "5.34.0-3ubuntu1.12"),
           ("perl-modules-5.34", "5.34.0-3ubuntu1.11", "5.34.0-3ubuntu1.12"), ("perl", "5.34.0-3ubuntu1.11", "5.34.0-3ubuntu1.12"),
           ("python3-pkg-resources", "59.6.0-1.2ubuntu0.22.04.3", "59.6.0-1.2ubuntu0.22.04.4"),
           ("python3-setuptools", "59.6.0-1.2ubuntu0.22.04.3", "59.6.0-1.2ubuntu0.22.04.4"), ("wget", "1.21.2-2ubuntu1.5", "1.21.2-2ubuntu1.6")]


def apt_list(pkgs, code):
    return "Listing...\n" + "".join(f"{p}/{code}-security {new} amd64 [upgradable from: {old}]\n" for p, old, new in pkgs)


def uu_text(code, last_run, result, nxt, last_trig, *, allowed=None, periodic="1", extra_log=""):
    """Output of R.UU_CMD (real read-back format); allowed = Allowed-Origins in config (None = the 4 Ubuntu defaults)."""
    allowed = allowed if allowed is not None else ["${distro_id}:${distro_codename}", "${distro_id}:${distro_codename}-security",
                                                   "${distro_id}ESMApps:${distro_codename}-apps-security",
                                                   "${distro_id}ESM:${distro_codename}-infra-security"]
    origins = f"o=Ubuntu,a={code}, o=Ubuntu,a={code}-security, o=UbuntuESMApps,a={code}-apps-security, o=UbuntuESM,a={code}-infra-security"
    log = (f"{last_run},100 INFO Starting unattended upgrades script\n{last_run},101 INFO Allowed origins are: {origins}\n"
           f"{last_run},102 INFO Initial blacklist: \n{extra_log}{last_run[:-2]}54,018 INFO {result}\n")
    return ("==UU\nAPT::Periodic \"\";\nAPT::Periodic::Update-Package-Lists \"1\";\n"
            f"APT::Periodic::Unattended-Upgrade \"{periodic}\";\nUnattended-Upgrade \"\";\nUnattended-Upgrade::Allowed-Origins \"\";\n"
            + "".join(f'Unattended-Upgrade::Allowed-Origins:: "{a}";\n' for a in allowed)
            + "Unattended-Upgrade::DevRelease \"auto\";\ntimer=enabled/active\nhold=\n"
            + f"{last_run},101 INFO Allowed origins are: {origins}\n{last_run[:-2]}54,018 INFO {result}\nreboot-required\n"
            + f"codename={code}\nNextElapseUSecRealtime={int(nxt) if nxt else ''}\nLastTriggerUSec={int(last_trig) if last_trig else ''}\n"
            + "".join(f"uulog: {ln}\n" for ln in log.splitlines()))


NOPKG = "No packages found that can be upgraded unattended and no pending auto-removals"
T0 = utc("2026-12-17 04:05:35")
SRV0 = uu_text("noble", "2026-12-16 06:33:47", NOPKG, utc("2026-12-17 06:11:31"), utc("2026-12-16 06:33:47"))
U40 = uu_text("jammy", "2026-12-16 06:16:20", NOPKG, utc("2026-12-17 06:16:00"), utc("2026-12-16 06:16:20"))
# next day: the 04:05:12-17 run has happened (last trigger 06:11), log says "nothing can be upgraded unattended", packages still there
SRV1 = uu_text("noble", "2026-12-17 06:11:31", NOPKG, utc("2026-12-18 06:09:32"), utc("2026-12-17 06:11:31"))
U41 = uu_text("jammy", "2026-12-17 06:16:00", NOPKG, utc("2026-12-18 06:20:00"), utc("2026-12-17 06:16:00"))
AFLEET = {"fleet": [{"id": "server", "local": True},
                    {"id": "ubuntu4", "inventory": "linux", "ssh": ["ssh", "-i", "k", "alex@10.0.1.4"]}], "advisory": []}


def server_scan(tmp_path, uu, pkgs=SERVER_PKGS):
    """Runs the real swscan_sw.scan_software (server local path): dpkg / apt list / sh -c UU_CMD all injected."""
    seen = []

    def run(argv):
        seen.append(argv)
        if argv[0] == "dpkg-query":
            return 0, "".join(f"{p} {old}\n" for p, old, _ in pkgs) or "bash 5.2\n"
        if argv[0] == "apt":
            return 0, apt_list(pkgs, "noble")
        if argv[:2] == ["sh", "-c"]:
            return 0, uu
        return 127, ""
    sw = W.scan_software(tmp_path, {"software": {}}, fetch=lambda q: [{} for _ in q], run=run)
    return {"envs": [], "software": sw["components"], "bad_sources": []}, seen


def u4_out(uu, pkgs=U4_PKGS):
    return ("bash 5.1-6\n" + "".join(f"{p} {old}\n" for p, old, _ in pkgs) + "==DOCKER\n==UPG\n" + apt_list(pkgs, "jammy") + "upg_rc=0\n" + uu)


def round_(tmp_path, now, srv_uu, u4_uu, pushes, srv_pkgs=SERVER_PKGS, u4_pkgs=U4_PKGS, cfg=AFLEET):
    def push(title, body, cat, rid):
        pushes.append((title, body))
        return "succeeded"
    local, _ = server_scan(tmp_path, srv_uu, srv_pkgs)
    return F.run_fleet(cfg, local_scan=lambda: local, remote_run=lambda argv, stdin=None: (0, u4_out(u4_uu, u4_pkgs)),
                       push=push, path=tmp_path / "f.json", now=now, fetch=lambda q: [{} for _ in q])


def test_replay_1217_all_23_wait_for_unattended_no_push(tmp_path):
    # server's local apt does not read unattended (only ubuntu4 does) / auto-upgrade ones still pushed as high / next time not recorded / not split by machine → red
    pushes = []
    rep = round_(tmp_path, T0, SRV0, U40, pushes)
    assert pushes == [] and rep["new"] == 0 and rep["waiting"] == 23
    for hid, n, nxt in (("server", 10, utc("2026-12-17 06:11:31")), ("ubuntu4", 13, utc("2026-12-17 06:16:00"))):
        fs = rep["hosts"][hid]["findings"]
        assert len(fs) == n and {f["state"] for f in fs} == {"等系统自动更新"} and {f["wait_until"] for f in fs} == {nxt}
    s = F.summarize(rep)
    assert "10 packages waiting for the system auto update (next about 12-17 06:11 UTC)" in s and "13 packages waiting for the system auto update (next about 12-17 06:16 UTC)" in s


def test_still_there_after_one_unattended_run_pushes_per_machine_with_reason(tmp_path):
    # not pushed after a round / push omits machine, package, full command line / no log reason / rewritten by the plain-language gate (unqualified) / says "nothing for you to do" → red
    pushes = []
    round_(tmp_path, T0, SRV0, U40, pushes)
    rep = round_(tmp_path, T0 + 86400, SRV1, U41, pushes)
    assert len(pushes) == 1 and rep["new"] == 23 and rep["waiting"] == 0
    title, body = pushes[0]
    assert "server 10 个" in title and "ubuntu4 13 个" in title
    assert plainout.problem(body) is None, plainout.problem(body)   # passes = sent as is, not rewritten to 「服务器上」
    assert "服务器上" not in body and "不用你做" not in body
    assert "在 server 上跑:sudo apt-get install --only-upgrade dpkg dpkg-dev libbpf1 libdpkg-perl libperl5.38t64 patch perl perl-base perl-modules-5.38 wget" in body
    assert "在 ubuntu4 上跑:sudo apt-get install --only-upgrade dpkg dpkg-dev libbpf0" in body and "python3-setuptools wget" in body
    assert "server:dpkg-dev 1.22.6ubuntu6.6→1.22.6ubuntu6.7" in body and "等共 10 个" in body and "等共 13 个" in body
    assert "系统自动更新 12-17 06:11 UTC 跑过了还没装上" in body and "系统自动更新 12-17 06:16 UTC 跑过了还没装上" in body
    assert "server 自动更新日志:自动更新 2026-12-17 06:11 No packages found" in body and "没把它算作可自动装的包" in body
    round_(tmp_path, T0 + 2 * 86400, SRV1, U41, pushes)
    assert len(pushes) == 1                                       # already pushed: not pushed again


def test_installed_by_unattended_clears_wait_and_never_pushes(tmp_path):
    # still pushes after auto install (package gone from pending) / wait state not cleared → red
    pushes = []
    round_(tmp_path, T0, SRV0, U40, pushes)
    rep = round_(tmp_path, T0 + 86400, SRV1, U41, pushes, srv_pkgs=[], u4_pkgs=[])
    assert pushes == [] and rep["apt_wait"] == {}


def test_unattended_off_pushes_at_once_with_machine_and_command(tmp_path):
    # still waits a round with unattended off / does not say why it won't auto-install → red
    pushes = []
    off = U40.replace('APT::Periodic::Unattended-Upgrade "1"', 'APT::Periodic::Unattended-Upgrade "0"')
    rep = round_(tmp_path, T0, SRV0, off, pushes)
    assert len(pushes) == 1 and rep["waiting"] == 10                  # the 10 on server keep waiting, the 13 on ubuntu4 are pushed at once
    title, body = pushes[0]
    assert "ubuntu4 13 个" in title and "server" not in title
    assert "系统自动更新不会装它们" in body and "ubuntu4 不会自动装:APT::Periodic::Unattended-Upgrade 没开" in body
    assert "在 ubuntu4 上跑:sudo apt-get install --only-upgrade" in body
    assert "另有 server 10 个包等系统自动更新(下次约 12-17 06:11 UTC)" in body and plainout.problem(body) is None


def test_source_not_in_allowed_origins_config_pushes_at_once(tmp_path):
    # judging allowed sources by the log (last run) instead of current config → red: -security removed from config, still in the log
    pushes = []
    cfg_no_sec = uu_text("jammy", "2026-12-16 06:16:20", NOPKG, utc("2026-12-17 06:16:00"), utc("2026-12-16 06:16:20"),
                         allowed=["${distro_id}:${distro_codename}"])
    rep = round_(tmp_path, T0, SRV0, cfg_no_sec, pushes)
    assert len(pushes) == 1 and rep["waiting"] == 10
    assert "不在放行的源里" in pushes[0][1] and "在 ubuntu4 上跑" in pushes[0][1]


def test_origins_pattern_archive_counts_as_allowed():
    # honoring only Allowed-Origins, not the archive= of Origins-Pattern → red
    from gideon.dev import swscan_remote as R
    txt = 'Unattended-Upgrade::Origins-Pattern:: "origin=Ubuntu,archive=${distro_codename}-security,label=Ubuntu";\n'
    assert R.config_allowed(txt, "noble") == ["noble-security"]
    assert R.config_allowed('Unattended-Upgrade::Allowed-Origins:: "${distro_id}:${distro_codename}-security";\n', "") is None


def test_no_last_trigger_escalates_after_next_plus_grace(tmp_path):
    # waiting forever when "last trigger" is unreadable / pushing before the time → red
    pushes = []
    srv = SRV0.replace(f"LastTriggerUSec={int(utc('2026-12-16 06:33:47'))}", "LastTriggerUSec=")
    u4 = U40.replace(f"LastTriggerUSec={int(utc('2026-12-16 06:16:20'))}", "LastTriggerUSec=")
    round_(tmp_path, T0, srv, u4, pushes)
    round_(tmp_path, utc("2026-12-17 08:00:00"), srv, u4, pushes)     # next time just passed, still inside grace
    assert pushes == []
    rep = round_(tmp_path, utc("2026-12-17 09:30:00"), srv, u4, pushes)
    assert len(pushes) == 1 and rep["new"] == 23 and "到了该自动更新的时间(12-17 06:11 UTC)还没装上" in pushes[0][1]


def test_reason_says_planned_but_not_installed_and_warnings():
    # log says planned but not installed / WARNING lines not extracted → red
    from gideon.dev import swscan_remote as R
    log = ("2026-12-17 06:11:31,1 INFO Starting unattended upgrades script\n"
           "2026-12-17 06:11:33,1 INFO Packages that will be upgraded: dpkg wget\n"
           "2026-12-17 06:11:40,1 WARNING Package wget has conffile prompt and needs to be upgraded manually\n"
           "2026-12-17 06:11:41,1 ERROR Installing the upgrades failed!\n")
    r = R.uu_reason("wget", {"log": log.splitlines()})
    assert "安装计划里,但没装上" in r and "conffile prompt" in r and "2026-12-17 06:11" in r
    assert "读不到" in R.uu_reason("wget", {"log": []})


def test_local_scan_reads_unattended_only_when_apt_security_pending(tmp_path):
    # runs the unattended command with no pending security update locally / does not run it when there is one → red
    _, seen = server_scan(tmp_path, SRV0, pkgs=[])
    assert ["sh", "-c"] not in [a[:2] for a in seen]
    _, seen = server_scan(tmp_path, SRV0)
    assert ["sh", "-c"] in [a[:2] for a in seen]


def test_failed_host_keeps_waiting_not_escalated_from_stale_data(tmp_path):
    # a failed scan reuses the last result, and old data escalates "waiting for auto update" to needs-a-human and pushes it / reading the reused result back crashes → red
    pushes = []
    round_(tmp_path, T0, SRV0, U40, pushes)

    def push(title, body, cat, rid):
        pushes.append((title, body))
        return "succeeded"
    local, _ = server_scan(tmp_path, SRV1)
    rep = F.run_fleet(AFLEET, local_scan=lambda: local, remote_run=lambda argv, stdin=None: (255, "ssh: connect refused"),
                      push=push, path=tmp_path / "f.json", now=T0 + 86400, fetch=lambda q: [{} for _ in q])
    assert not rep["hosts"]["ubuntu4"]["ok"] and rep["waiting"] == 13 and len(pushes) == 1
    assert "server 10 个" in pushes[0][0] and "ubuntu4" not in pushes[0][0]


def test_many_machines_fold_into_eight_lines_and_stay_plain():
    # one line per machine for 4 machines exceeds the gate's 8 lines → rewritten by the model (machine names lost) and red; underscore package names read as jargon → red
    items = []
    for hid in ("server", "ubuntu4", "rusty", "mac"):
        rep = {"envs": [{"path": "/h/.venv", "owner": "x", "findings": [
            {"id": "G1", "package": "typing_extensions", "version": "1.0", "severity": "high", "action": "升"}]}], "software": []}
        items += F.severe_findings(hid, rep)
    machines = {"server": {"local": True}, "ubuntu4": {"ssh": ["ssh", "u4"]}, "rusty": {"ssh": ["ssh", "rusty"]}, "mac": {"ssh": ["ssh", "mac"]}}
    title, body = F.alert_text(items, machines)
    assert len(body.splitlines()) <= 8 and plainout.problem(body) is None, (body, plainout.problem(body))
    assert all(h in body.split("细节:")[0] for h in ("server", "ubuntu4", "rusty", "mac")) and "typing-extensions==1.0" in body


# ---- dev-review round 1 ----
def test_escalated_survives_host_failure_and_never_goes_back_to_waiting(tmp_path):
    # after escalating to needs-a-human the machine fails one scan and the wait record is lost → on recovery back to "waiting for auto update / nothing for you" → red
    pushes = []
    round_(tmp_path, T0, SRV0, U40, pushes)
    round_(tmp_path, T0 + 86400, SRV1, U41, pushes)
    assert len(pushes) == 1

    def push(title, body, cat, rid):
        pushes.append((title, body))
        return "succeeded"
    local, _ = server_scan(tmp_path, SRV1)
    rep = F.run_fleet(AFLEET, local_scan=lambda: local, remote_run=lambda argv, stdin=None: (255, "refused"),
                      push=push, path=tmp_path / "f.json", now=T0 + 2 * 86400, fetch=lambda q: [{} for _ in q])
    assert rep["waiting"] == 0 and all(rep["apt_wait"][k].get("escalated") for k in rep["apt_wait"]) and len(rep["apt_wait"]) == 23
    rep = round_(tmp_path, T0 + 3 * 86400, SRV1, U41, pushes)
    assert rep["waiting"] == 0 and len(pushes) == 1
    f = rep["hosts"]["ubuntu4"]["findings"][0]
    assert f["who"] == "要 Alex" and "跑过了还没装上" in f["steps"] and "等系统自动更新" not in f["steps"]   # steps change too


def test_interval_two_days_waits_two_runs(tmp_path):
    # interval "2": the 12-17 timer fired as usual but unattended did not run (no new result line in the log), yet next day says "ran and still not installed" → red
    pushes = []

    def two(code, last_run, nxt, lt):
        return uu_text(code, last_run, NOPKG, nxt, lt).replace('Unattended-Upgrade "1"', 'Unattended-Upgrade "2"')
    round_(tmp_path, T0, two("noble", "2026-12-16 06:33:47", utc("2026-12-17 06:11:31"), utc("2026-12-16 06:33:47")),
           two("jammy", "2026-12-16 06:16:20", utc("2026-12-17 06:16:00"), utc("2026-12-16 06:16:20")), pushes)
    rep = round_(tmp_path, T0 + 86400, two("noble", "2026-12-16 06:33:47", utc("2026-12-18 06:09:32"), utc("2026-12-17 06:11:31")),
                 two("jammy", "2026-12-16 06:16:20", utc("2026-12-18 06:20:00"), utc("2026-12-17 06:16:00")), pushes)
    assert pushes == [] and rep["waiting"] == 23
    rep = round_(tmp_path, T0 + 2 * 86400, two("noble", "2026-12-18 06:09:32", utc("2026-12-19 06:10:00"), utc("2026-12-18 06:09:32")),
                 two("jammy", "2026-12-18 06:20:00", utc("2026-12-19 06:20:00"), utc("2026-12-18 06:20:00")), pushes)
    assert len(pushes) == 1 and rep["new"] == 23


def test_timer_fired_but_run_not_finished_keeps_waiting(tmp_path):
    # timer just fired, unattended still running (no new result line yet) when the patrol hits it, pushed as "ran and still not installed" → red
    pushes = []
    round_(tmp_path, T0, SRV0, U40, pushes)
    srv = uu_text("noble", "2026-12-16 06:33:47", NOPKG, utc("2026-12-18 06:09:32"), utc("2026-12-17 06:11:31"))
    u4 = uu_text("jammy", "2026-12-16 06:16:20", NOPKG, utc("2026-12-18 06:20:00"), utc("2026-12-17 06:16:00"))
    rep = round_(tmp_path, utc("2026-12-17 06:12:00"), srv, u4, pushes)
    assert pushes == [] and rep["waiting"] == 23


def test_log_time_uses_machine_timezone():
    # local log time read as UTC (8 hours early on a -0800 machine) → red
    from gideon.dev import swscan_remote as R
    u = R.parse_unattended("2026-12-17 06:11:38,093 INFO All upgrades installed\ntz=-0800\n")
    assert u["last_at"] == utc("2026-12-17 14:11:38")


def test_old_format_findings_from_fleet_json_do_not_crash(tmp_path):
    # a finding written to fleet.json by the old version has no pkg / kind; reusing it for a failed machine KeyErrors in alert_text and crashes the round → red
    old = {"key": "rusty|/h/.venv|G1|pillow|9.0", "host": "rusty", "where": "/h/.venv", "owner": "x", "severity": "high",
           "pkg_key": ["rusty", "pillow", "9.0"], "pkg_label": "pillow==9.0", "text": "G1 pillow==9.0(x) → 升", "cmd": "pip install -U pillow"}
    (tmp_path / "f.json").write_text(json.dumps({"hosts": {"rusty": {"ok": True, "ts": 1, "findings": [old]}}, "alerted": []}))
    pushes = []
    go(tmp_path, fake_run({"mac": (0, json.dumps(CLEAN, indent=1))}), pushes)
    assert len(pushes) == 1 and "rusty:pillow==9.0" in pushes[0][1]


def test_non_security_apt_hit_keeps_its_own_action():
    # a static advisory on a dpkg component (not APT-SECURITY) also written as apt-get --only-upgrade, losing its action → red
    rep = {"envs": [], "software": [{"kind": "apt", "name": "xz-utils", "version": "5.6.0", "where": "dpkg", "findings": [
        {"id": "ADV-XZ", "package": "xz-utils", "version": "5.6.0", "severity": "critical", "action": "降级到 5.4", "steps": "降级 xz-utils 到 5.4"}]}]}
    title, body = F.alert_text(F.severe_findings("ubuntu4", rep), {"ubuntu4": {"ssh": ["ssh", "u4"]}})
    assert "降级 xz-utils 到 5.4" in body and "apt-get install --only-upgrade" not in body


def test_local_scan_keeps_reasons_not_raw_log(tmp_path):
    # local scan leaves hundreds of raw log lines in the report (swscan --json output) → red
    rep, _ = server_scan(tmp_path, SRV1)
    uu = next(c for c in rep["software"] if c["name"] == "(pending security updates)")["_uu"]
    assert "log" not in uu and "No packages found" in uu["reasons"]["wget"]


def test_apt_list_failure_round_keeps_wait_clock(tmp_path):
    # local apt list fails for one round (packages vanish) and they count as installed, wait record cleared → next round waits a day again (repeated failure = never reminded) → red
    pushes = []
    round_(tmp_path, T0, SRV0, U40, pushes)

    def run(argv):
        return (0, "bash 5.2\n") if argv[0] == "dpkg-query" else (100, "") if argv[0] == "apt" else (127, "")
    sw = W.scan_software(tmp_path, {"software": {}}, fetch=lambda q: [{} for _ in q], run=run)
    local = {"envs": [], "software": sw["components"], "bad_sources": [s["name"] for s in sw["sources"] if not s["ok"]]}
    rep = F.run_fleet(AFLEET, local_scan=lambda: local, remote_run=lambda argv, stdin=None: (0, u4_out(U40)),
                      push=lambda *a: "succeeded", path=tmp_path / "f.json", now=T0 + 3600, fetch=lambda q: [{} for _ in q])
    assert sum(1 for w in rep["apt_wait"].values() if w["host"] == "server") == 10
    rep = round_(tmp_path, T0 + 86400, SRV1, U41, pushes)
    assert len(pushes) == 1 and "server 10 个" in pushes[0][0]


def test_already_alerted_stays_needs_alex_with_true_reason(tmp_path):
    # unattended unreadable last round so pushed at once; readable this round and it falls back to "waiting" / says "due time (in the future)" → red
    pushes = []
    round_(tmp_path, T0, SRV0, U40.replace("timer=enabled/active", "timer=disabled/inactive"), pushes)
    assert len(pushes) == 1
    rep = round_(tmp_path, T0 + 3600, SRV0, U40, pushes)
    f = rep["hosts"]["ubuntu4"]["findings"][0]
    assert rep["waiting"] == 10 and f["who"] == "要 Alex" and f["why"] == "上次已提醒你手动装,还没装上" and len(pushes) == 1


def test_annotate_local_apt_strips_internal_state(tmp_path):
    # swscan CLI (single host) output keeps the internal `_uu` → red; findings carry who after annotation
    rep, _ = server_scan(tmp_path, SRV0)
    F.annotate_local_apt("server", rep)
    c = next(c for c in rep["software"] if c["name"] == "(pending security updates)")
    assert "_uu" not in c and c["findings"][0]["who"] == "自动升"
