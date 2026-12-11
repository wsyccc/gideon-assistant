# -*- coding: utf-8 -*-
"""swscan 4-host aggregation: fake ssh / fake push, no network, no subprocesses. Each comment says which change would make it fail.
Push titles/bodies asserted below are owner-facing Chinese by design; finding `action` values are Chinese advisory text."""
from __future__ import annotations

import json

from gideon.dev import swscan_fleet as F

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
    assert "[rusty]" in body and "ssh rusty" in body and "pip uninstall -y litellm" in body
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
    assert "  /h/.venv/bin/python -m pip uninstall" in pushes[0][1]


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
    # Fails if: the 8-package cap / "N more packages" line is removed
    envs = [{"path": "/h/.venv", "owner": "x", "findings": [
        {"id": f"G{k}", "package": f"p{k}", "version": "1", "severity": "high", "action": "Upgrade"} for k in range(12)]}]
    pushes = []
    go(tmp_path, fake_run({"rusty": (0, json.dumps({"envs": envs, "software": [], "bad_sources": []}, indent=1))}), pushes)
    assert "12 个包" in pushes[0][0] and "另 4 个包" in pushes[0][1] and len(pushes[0][1].splitlines()) <= 17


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
    assert got == [["k@1"], []] and len(pushes) == 1   # handoff caught up, no duplicate push
