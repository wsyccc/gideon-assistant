# -*- coding: utf-8 -*-
"""swscan stage 8, brew auto-upgrade: a fake brew world (version table + dependency table + in-use checks), no subprocesses.
Each comment says which change would make the test fail."""
from __future__ import annotations

import json

from gideon.dev import swscan_brew as B
from gideon.dev import swscan_global as G

BREW = "/opt/homebrew/bin/brew"
CFG = {"global": {"auto_hosts": ["rusty"], "scan_only_hosts": ["friday"], "tool": []},
       "brew": {"bin": [BREW], "never_auto": [],
                "busy": [{"pkgs": ["docker", "colima"], "cmd": ["/opt/homebrew/bin/docker", "ps", "-q"], "why": "containers running"}]}}


def exists(p):
    return p == BREW


class Brew:
    """installed: {pkg: version}; latest: {pkg: new version}; deps: {pkg: [deps]}; upgrade bumps the package and its outdated deps together (real brew behaviour)."""
    def __init__(self, installed, latest, deps=None, containers="", upgrade_rc=0, upgrade_noop=False, pinned=()):
        self.v, self.latest, self.deps = dict(installed), dict(latest), deps or {}
        self.containers, self.upgrade_rc, self.upgrade_noop, self.pinned = containers, upgrade_rc, upgrade_noop, set(pinned)
        self.calls: list[list[str]] = []
        self.formula: dict[str, str] = {}   # current local formula version (for "updated after planning"); default = latest

    def run(self, argv, timeout=60):
        self.calls.append(argv)
        if argv[0] == "/opt/homebrew/bin/docker":
            return 0, self.containers
        a = argv[argv.index(BREW) + 1:]
        assert argv[0] == "env" and "HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK=1" in argv
        if a[0] == "update":
            return 0, ""
        if a[0] == "outdated":
            return 0, json.dumps({"formulae": [{"name": n, "installed_versions": [self.v[n]], "current_version": t,
                                                "pinned": n in self.pinned} for n, t in self.latest.items() if t != self.v[n]],
                                  "casks": []})
        if a[0] == "deps":
            return 0, "\n".join(self.deps.get(a[-1], []))
        if a[0] == "info":
            assert "HOMEBREW_NO_AUTO_UPDATE=1" in argv and a[1] == "--json=v2"
            fs = []
            for n in a[2:]:
                v = self.formula.get(n, self.latest.get(n, self.v.get(n, "")))
                stable, _, rev = v.partition("_")
                fs.append({"name": n, "full_name": n, "versions": {"stable": stable, "head": None}, "revision": int(rev or 0)})
            return 0, json.dumps({"formulae": fs, "casks": []}) + "\nWarning: trailing stderr"
        if a[0] == "list":
            return 0, "\n".join(f"{n} {v}" for n, v in self.v.items())
        if a[0] == "upgrade":
            if self.upgrade_rc:
                return self.upgrade_rc, "Error: boom"
            if not self.upgrade_noop:   # real brew: installs the formula version at run time, not at plan time
                for n in [a[1], *self.deps.get(a[1], [])]:
                    self.v[n] = self.formula.get(n, self.latest.get(n, self.v[n]))
            return 0, ""
        raise AssertionError(argv)

    def upgrades(self):
        return [c[-1] for c in self.calls if "upgrade" in c]


def run(host, w, tmp_path, apply=True):
    """Run one round and dedupe by rid like fleet: only results new this round (7-day replay is covered by test_recent_results_replayed)."""
    seen_f = tmp_path / "seen.json"
    seen = set(json.loads(seen_f.read_text())) if seen_f.exists() else set()
    r = G.run_global(host, CFG, run=w.run, path=tmp_path / "g.json", apply=apply,
                     brew_plan=lambda h, c, r: B.plan_brew(h, c, r, exists),
                     brew_apply=lambda it, c, r: B.apply_brew(it, c, r, exists))
    r["results"] = [x for x in r["results"] if x.get("rid") not in seen]
    seen_f.parent.mkdir(parents=True, exist_ok=True)
    seen_f.write_text(json.dumps(sorted(seen | {x["rid"] for x in r["results"] if x.get("rid")})))
    return r


# Same major (incl. _N revision, date versions) auto-upgrades with readback; cross-major only asks. Fails if bmajor changes or major is treated as auto.
def test_same_major_auto_upgrade_readback_cross_major_only_asks(tmp_path):
    w = Brew({"docker": "29.9.1", "icu4c@78": "78.3", "ffmpeg": "8.1.2", "ca-certificates": "2026-10-20"},
             {"docker": "29.9.3", "icu4c@78": "78.3_1", "ffmpeg": "9.0.2_1", "ca-certificates": "2026-11-05"})
    r = run("rusty", w, tmp_path)
    st = {x["name"]: x["status"] for x in r["results"]}
    assert st == {"docker": "fixed", "icu4c@78": "fixed", "ca-certificates": "fixed"}
    assert w.v["docker"] == "29.9.3" and w.v["ffmpeg"] == "8.1.2" and "ffmpeg" not in w.upgrades()
    assert [(a["name"], a["action"]) for a in r["asked"]] == [("ffmpeg", "ask")]
    assert "read back" in next(x for x in r["results"] if x["name"] == "docker")["detail"]
    sent, st = [], {}
    def push(t, b, c, rid):
        return sent.append(b) or "succeeded"
    G.push_global({"rusty": {"ok": True, "global": r}}, push, st)
    r2 = run("rusty", w, tmp_path)   # second round: no upgrade; the major is still reported remotely, the pusher dedupes by "asked"
    assert r2["results"] == [] and [a["name"] for a in r2["asked"]] == ["ffmpeg"]
    G.push_global({"rusty": {"ok": True, "global": r2}}, push, st)
    assert len(sent) == 1 and "[ask] brew ffmpeg" in sent[0]


# A dependency needing a major bump -> the minor package is not upgraded either (brew upgrade would drag the major along). Fails without the dependency gate (lame goes to 4).
def test_dep_needing_major_blocks_minor_upgrade(tmp_path):
    w = Brew({"x265": "4.2", "lame": "3.100"}, {"x265": "4.3", "lame": "4.0"}, deps={"x265": ["lame"]})
    r = run("rusty", w, tmp_path)
    assert w.upgrades() == [] and w.v["lame"] == "3.100"
    plan = {p["name"]: p for p in r["plan"]}
    assert plan["x265"]["action"] == "report" and "lame" in plan["x265"]["detail"]


# In-use gate: docker has running containers -> not upgraded, pushed once as "in use", not recorded as tried (upgraded once containers stop). Fails without the busy check.
def test_busy_package_not_upgraded_then_upgraded_when_idle(tmp_path):
    w = Brew({"docker": "29.9.1"}, {"docker": "29.9.3"}, containers="abc123\n")
    r = run("rusty", w, tmp_path)
    assert w.upgrades() == [] and [a["action"] for a in r["asked"]] == ["busy"]
    assert "在用没升" in G.global_text("rusty", r)[1]   # push text is Chinese by design (owner-facing)
    w.containers = ""
    r2 = run("rusty", w, tmp_path)
    assert [x["status"] for x in r2["results"]] == ["fixed"] and w.v["docker"] == "29.9.3"


# Readback mismatch: upgrade rc=0 but version unchanged = unknown (never success), not retried next round. Fails without readback.
def test_readback_mismatch_unknown_and_not_retried(tmp_path):
    w = Brew({"tmux": "3.7b"}, {"tmux": "3.8"}, upgrade_noop=True)
    r = run("rusty", w, tmp_path)
    assert [x["status"] for x in r["results"]] == ["unknown"]
    r2 = run("rusty", w, tmp_path)
    assert [x["status"] for x in r2["results"]] == ["skipped"] and len(w.upgrades()) == 1


# upgrade rc!=0 and version unchanged = failed.
def test_upgrade_failure_is_failed(tmp_path):
    w = Brew({"xz": "5.8.3"}, {"xz": "5.8.4"}, upgrade_rc=1)
    r = run("rusty", w, tmp_path)
    assert r["results"][0]["status"] == "failed" and "boom" in r["results"][0]["detail"]


# Deps upgraded along the way go into `also`; when its own turn comes it is already at target -> fixed (not "mismatch"). Fails without the before==to branch.
def test_dep_upgraded_along_is_fixed_and_recorded(tmp_path):
    w = Brew({"ffmpeg": "8.1.2", "x265": "4.2"}, {"ffmpeg": "8.1.3", "x265": "4.3"}, deps={"ffmpeg": ["x265"]})
    r = run("rusty", w, tmp_path)
    res = {x["name"]: x for x in r["results"]}
    assert res["ffmpeg"]["status"] == "fixed" and res["ffmpeg"]["also"] == [{"name": "x265", "from": "4.2", "to": "4.3"}]
    assert res["x265"]["status"] == "fixed" and w.upgrades() == ["ffmpeg"]


# Not in auto_hosts / no apply / friday scan-only / pinned / "new" older than installed -> nothing changes.
def test_no_apply_scan_only_pinned_and_older(tmp_path):
    w = Brew({"gh": "2.102.0", "openssl@3": "3.6.4", "sqlite": "3.53.4"}, {"gh": "2.103.3", "openssl@3": "3.5.9", "sqlite": "3.54.1"},
             pinned={"sqlite"})
    r = run("rusty", w, tmp_path, apply=False)
    assert w.upgrades() == [] and r["results"] == []
    plan = {p["name"]: p["action"] for p in r["plan"]}
    assert plan == {"gh": "auto", "sqlite": "report"}   # openssl@3 "new" is older -> ignored
    w2 = Brew({"gh": "2.102.0"}, {"gh": "2.103.3"})
    r2 = run("friday", w2, tmp_path / "f")
    assert w2.upgrades() == [] and [a["action"] for a in r2["asked"]] == ["scan_only"]
    assert B.plan_brew("server", {"global": {}, "brew": {"bin": ["/nope"]}}, w.run, exists) == []   # brew not installed


# brew update failure = an error item, no action.
def test_brew_update_failure_is_error():
    class W(Brew):
        def run(self, argv, timeout=60):
            return (1, "network down") if "update" in argv else super().run(argv, timeout)
    w = W({"xz": "5.8.3"}, {"xz": "5.8.4"})
    items = B.plan_brew("rusty", CFG, w.run, exists)
    assert [i["action"] for i in items] == ["error"] and "network down" in items[0]["detail"]


# A package whose dependency is busy is not upgraded either (upgrade would bump the in-use dep). Fails if busy is not added to held.
def test_dep_busy_blocks_dependent(tmp_path):
    w = Brew({"docker-compose": "5.2.0", "docker": "29.9.1"}, {"docker-compose": "5.7.0", "docker": "29.9.3"},
             deps={"docker-compose": ["docker"]}, containers="abc\n")
    r = run("rusty", w, tmp_path)
    plan = {p["name"]: p["action"] for p in r["plan"]}
    assert plan == {"docker-compose": "report", "docker": "busy"} and w.upgrades() == []


# Upgrade interrupted by outer timeout / ssh drop -> next round reports unknown once, never re-runs. Fails without persisting `started` first.
def test_interrupted_upgrade_not_retried(tmp_path):
    w = Brew({"xz": "5.8.3"}, {"xz": "5.8.4"})

    def boom(it, c, r):
        raise KeyboardInterrupt   # simulate the process being killed (BaseException, run_global cannot catch it)
    try:
        G.run_global("rusty", CFG, run=w.run, path=tmp_path / "g.json", apply=True,
                     brew_plan=lambda h, c, r: B.plan_brew(h, c, r, exists), brew_apply=boom)
    except KeyboardInterrupt:
        pass
    r = run("rusty", w, tmp_path)   # next round: report unknown once (pushed), no re-run
    assert [x["status"] for x in r["results"]] == ["unknown"] and "interrupted" in r["results"][0]["detail"] and w.upgrades() == []
    r = run("rusty", w, tmp_path)   # round after: already reported, skipped
    assert [x["status"] for x in r["results"]] == ["skipped"] and w.upgrades() == []


# brew gh and global-software gh with the same target are asked separately, not suppressing each other. Fails if asked keys ignore the ecosystem.
def test_brew_and_global_same_name_not_suppressed(tmp_path):
    gh = {"name": "gh", "probe": ["gh", "-v"], "regex": r"gh (\d+\.\d+\.\d+)", "latest": ["latest-gh"]}
    cfg = {**CFG, "global": {**CFG["global"], "tool": [gh]}}
    w = Brew({"gh": "2.1.0"}, {"gh": "3.0.0"})
    base = w.run
    w.run = lambda argv, timeout=60: (0, "gh 2.1.0") if argv == ["gh", "-v"] else (0, "v3.0.0") if argv == ["latest-gh"] else base(argv, timeout)
    r = G.run_global("rusty", cfg, run=w.run, path=tmp_path / "g.json", apply=True,
                     brew_plan=lambda h, c, rr: B.plan_brew(h, c, rr, exists))
    assert sorted((a.get("eco", "global"), a["name"]) for a in r["asked"]) == [("brew", "gh"), ("global", "gh")]


# An in-use check that cannot confirm (127 / timeout / other rc) counts as in use; only rc=1 confirms idle. Fails if any non-zero counts as idle.
def test_busy_check_unconfirmable_counts_as_busy(tmp_path):
    for rc, out, expect in ((127, "", "busy"), (2, "err", "busy"), (1, "", "auto"), (0, "", "auto")):
        w = Brew({"colima": "0.10.3"}, {"colima": "0.10.4"})
        base = w.run
        w.run = lambda argv, timeout=60, base=base, rc=rc, out=out: (rc, out) if argv[0] == "/opt/homebrew/bin/docker" else base(argv, timeout)
        assert [p["action"] for p in B.plan_brew("rusty", CFG, w.run, exists)] == [expect], (rc, out)


# brew update / outdated unreadable must be pushed (once per error), not just sit in the plan. Fails if errors do not go into asked.
def test_brew_error_is_reported_once(tmp_path):
    class W(Brew):
        def run(self, argv, timeout=60):
            return (1, "network down") if "update" in argv else super().run(argv, timeout)
    w = W({"xz": "5.8.3"}, {"xz": "5.8.4"})
    r = run("rusty", w, tmp_path)
    assert [a["action"] for a in r["asked"]] == ["error"] and "[出错] brew brew" in G.global_text("rusty", r)[1]
    sent, st = [], {}
    for _ in range(2):
        G.push_global({"rusty": {"ok": True, "global": run("rusty", w, tmp_path)}}, lambda *a: sent.append(a) or "succeeded", st)
    assert len(sent) == 1


# A dep that ended unknown last round -> its dependents are not upgraded (brew upgrade would retry that dep by proxy). Fails without brew_bad.
def test_dependent_of_unknown_dep_not_upgraded(tmp_path):
    w = Brew({"x265": "4.2"}, {"x265": "4.3"}, upgrade_noop=True)
    assert run("rusty", w, tmp_path)["results"][0]["status"] == "unknown"
    w2 = Brew({"x265": "4.2", "ffmpeg": "8.1.2"}, {"x265": "4.3", "ffmpeg": "8.1.3"}, deps={"ffmpeg": ["x265"]})
    r = run("rusty", w2, tmp_path)
    res = {x["name"]: x for x in r["results"]}
    assert res["ffmpeg"]["status"] == "skipped" and "x265" in res["ffmpeg"]["detail"] and w2.upgrades() == []


# Pre-releases sort before finals: installed 1.2.3-rc1, new 1.2.3 is newer (auto); 1.2.3 -> 1.2.4-rc1 is newer too. Fails if only digits are compared.
def test_prerelease_ordering():
    assert B.bkey("1.2.3-rc1") < B.bkey("1.2.3") < B.bkey("1.2.4-rc1") < B.bkey("1.2.4")
    assert B.bkey("3.7a") < B.bkey("3.7b") or B.bkey("3.7a") == B.bkey("3.7b")   # tmux letter suffixes are not pre-releases
    assert B.bkey("78.3") < B.bkey("78.3_1") and B.bkey("2026-10-20") < B.bkey("2026-11-05")
    w = Brew({"foo": "1.2.3-rc1"}, {"foo": "1.2.3"})
    assert [p["action"] for p in B.plan_brew("rusty", CFG, w.run, exists)] == ["auto"]


# Push failed -> pending notices are not marked notified (pushed next round), action results go to pending for retry; once pushed, not again.
# Fails if the remote records "asked" first, or a failed push still marks notified.
def test_global_push_failure_retried():
    ask = {"name": "ffmpeg", "eco": "brew", "cur": "8.1.2", "to": "9.0.2", "action": "ask", "detail": ""}
    fixed = {"status": "fixed", "name": "xz", "detail": "brew xz 5.8.3 -> 5.8.4 (read back)"}
    st, sent = {}, []
    G.push_global({"rusty": {"ok": True, "global": {"results": [fixed], "asked": [ask]}}}, lambda t, b, c, r: sent.append(b) or "failed", st)
    assert st["asked"] == {} and len(st["pending"]) == 1
    def ok(t, b, c, r):
        return sent.append(b) or "succeeded"
    G.push_global({"rusty": {"ok": True, "global": {"results": [], "asked": [ask]}}}, ok, st)
    assert st["pending"] == {} and any("xz" in b for b in sent[1:]) and any("ffmpeg" in b for b in sent[1:])
    n = len(sent)
    G.push_global({"rusty": {"ok": True, "global": {"results": [], "asked": [ask]}}}, ok, st)
    assert len(sent) == n


# Too many pending notices: list only the first MAX_ASKS and mark only those notified; the rest go next round (never truncate and call it pushed).
def test_many_asks_paged_not_lost():
    asks = [{"name": f"p{i}", "eco": "brew", "cur": "1.0", "to": "2.0", "action": "ask", "detail": ""} for i in range(G.MAX_ASKS + 3)]
    st, sent = {}, []
    def ok(t, b, c, r):
        return sent.append(b) or "succeeded"
    G.push_global({"rusty": {"ok": True, "global": {"results": [], "asked": asks}}}, ok, st)
    G.push_global({"rusty": {"ok": True, "global": {"results": [], "asked": asks}}}, ok, st)
    assert "另 3 条" in sent[0] and all(f"p{i} " in "".join(sent) for i in range(len(asks))) and len(st["asked"]) == len(asks)


# Parent upgrade failed: its deps may have been touched -> deps are not upgraded on their own this round. Fails if only the parent is tainted (x265 upgraded alone).
def test_parent_failure_taints_its_deps(tmp_path):
    class W(Brew):
        def run(self, argv, timeout=60):
            if "upgrade" in argv and argv[-1] == "ffmpeg":
                self.calls.append(argv)
                return 1, "Error: half way"
            return super().run(argv, timeout)
    w = W({"ffmpeg": "8.1.2", "x265": "4.2"}, {"ffmpeg": "8.1.3", "x265": "4.3"}, deps={"ffmpeg": ["x265"]})
    r = run("rusty", w, tmp_path)
    res = {x["name"]: x["status"] for x in r["results"]}
    assert res == {"ffmpeg": "failed", "x265": "skipped"} and w.upgrades() == ["ffmpeg"]


# A dependency newly added by the new formula (not installed yet) that crosses a major must also block. Fails if only --installed is checked.
def test_new_version_dep_checked(tmp_path):
    class W(Brew):
        def run(self, argv, timeout=60):
            if "deps" in argv and "--installed" not in argv and argv[-1] == "x265":
                self.calls.append(argv)
                return 0, "lame"   # new x265 adds dependency lame (lame needs 3->4)
            return super().run(argv, timeout)
    w = W({"x265": "4.2", "lame": "3.100"}, {"x265": "4.3", "lame": "4.0"})
    plan = {p["name"]: p["action"] for p in B.plan_brew("rusty", CFG, w.run, exists)}
    assert plan == {"x265": "report", "lame": "ask"}


# Two processes run --global-apply at once: the later one only scans. Fails without the lock (upgraded twice).
def test_concurrent_run_does_not_apply(tmp_path):
    import fcntl
    w = Brew({"xz": "5.8.3"}, {"xz": "5.8.4"})
    with open(tmp_path / "g.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = run("rusty", w, tmp_path)
    assert r["results"] == [] and w.upgrades() == []
    assert [x["status"] for x in run("rusty", w, tmp_path)["results"]] == ["fixed"]


# Long pending notices are not truncated (truncating yet marking notified = lost forever); only action results are cut.
def test_long_asks_not_truncated():
    asks = [{"name": f"p{i}", "eco": "brew", "cur": "1", "to": "2", "action": "busy", "detail": "x" * 300} for i in range(G.MAX_ASKS)]
    res = [{"status": "fixed", "name": "y", "detail": "z" * 200}] * 30
    _, b = G.global_text("rusty", {"results": res, "asked": asks})
    assert all(f"p{i} " in b for i in range(G.MAX_ASKS))


# A process without the lock does not even write the state file (would overwrite the holder's `started`). Fails without the owner check.
def test_non_owner_does_not_write_state(tmp_path):
    import fcntl
    raw = json.dumps({"tried": {"rusty|brew|xz|5.8.3->5.8.4": "started"}, "holder": "written by the lock holder"})
    (tmp_path / "g.json").write_text(raw)
    w = Brew({"xz": "5.8.3"}, {"xz": "5.8.4"})
    with open(tmp_path / "g.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run("rusty", w, tmp_path)
    assert (tmp_path / "g.json").read_text() == raw   # not a single byte changed


# Leftover `started` whose package left the plan (upgraded, cut off before recording) -> report unknown once, with from/to for the handoff. Fails if orphans are ignored.
def test_orphan_started_reported_once(tmp_path):
    (tmp_path / "g.json").write_text(json.dumps({"tried": {"rusty|brew|xz|5.8.3->5.8.4": "started"}}))
    w = Brew({"xz": "5.8.4"}, {"xz": "5.8.4"})
    r = run("rusty", w, tmp_path)
    assert [(x["name"], x["status"], x["to"]) for x in r["results"]] == [("xz", "unknown", "5.8.4")]
    assert run("rusty", w, tmp_path)["results"] == []


# Body <= 1500 (where Bark truncates); overflowing results say "N more in fleet.log" instead of being cut silently.
def test_many_results_fit_body_and_say_how_many_more():
    res = [{"status": "fixed", "name": f"r{i}", "detail": "z" * 150} for i in range(30)]
    _, b = G.global_text("rusty", {"results": res, "asked": []})
    shown = sum(1 for i in range(30) if f"r{i} " in b)
    assert len(b) <= G.BODY_MAX and f"另 {30 - shown} 条结果见 server 的 swscan/fleet.log" in b and shown > 0


# Pending notices are paged by length (fit_asks), one push <= 1500; the rest go next round.
def test_asks_paged_by_length():
    asks = [{"name": f"p{i}", "eco": "brew", "cur": "1", "to": "2", "action": "busy", "detail": "x" * 300} for i in range(G.MAX_ASKS)]
    st, sent = {}, []
    def ok(t, b, c, r):
        return sent.append(b) or "succeeded"
    for _ in range(3):
        G.push_global({"rusty": {"ok": True, "global": {"results": [], "asked": asks}}}, ok, st)
    assert all(len(b) <= G.BODY_MAX for b in sent) and len(st["asked"]) == G.MAX_ASKS and len(sent) >= 2


# Letter suffixes are finals: 3.5a -> 3.5b is newer (upgrade). Fails if only digits are compared.
def test_letter_suffix_versions():
    assert B.bkey("3.5") < B.bkey("3.5a") < B.bkey("3.5b") < B.bkey("3.6")
    w = Brew({"tmux": "3.7a"}, {"tmux": "3.7b"})
    assert [p["action"] for p in B.plan_brew("rusty", CFG, w.run, exists)] == ["auto"]


# Each retry push uses a new rid (reusing it would replay the first failed receipt forever).
def test_pending_retry_uses_fresh_rid():
    st = {"asked": {}, "pending": {"rusty#x": ["t", "b", "swscanglobal-x"]}}
    rids = []
    G.push_global({}, lambda t, b, c, r: rids.append(r) or "failed", st, now=1.0)
    G.push_global({}, lambda t, b, c, r: rids.append(r) or "succeeded", st, now=2.0)
    assert rids[0] != rids[1] and st["pending"] == {}


# Parent failed this round (deps may have been touched); next round the parent left the plan (a human fixed it) -> the dep is still
# not auto-upgraded until its installed version changes. Fails if taint is not persisted.
def test_taint_survives_parent_leaving_plan(tmp_path):
    class W(Brew):
        def run(self, argv, timeout=60):
            if "upgrade" in argv and argv[-1] == "ffmpeg":
                self.calls.append(argv)
                return 1, "Error: half way"
            return super().run(argv, timeout)
    w = W({"ffmpeg": "8.1.2", "x265": "4.2"}, {"ffmpeg": "8.1.3", "x265": "4.3"}, deps={"ffmpeg": ["x265"]})
    run("rusty", w, tmp_path)
    w2 = Brew({"ffmpeg": "8.1.3", "x265": "4.2"}, {"ffmpeg": "8.1.3", "x265": "4.3"})   # a human upgraded ffmpeg
    r = run("rusty", w2, tmp_path)
    assert [(x["name"], x["status"]) for x in r["results"]] == [("x265", "skipped")] and w2.upgrades() == []
    w3 = Brew({"x265": "4.2_1"}, {"x265": "4.3"})   # installed version changed = handled by a human, released
    assert [x["status"] for x in run("rusty", w3, tmp_path)["results"]] == ["fixed"]


# brew writes Warnings to stderr, appended after the JSON; still parsed. Fails with json.loads on the whole output.
def test_outdated_json_with_trailing_stderr():
    class W(Brew):
        def run(self, argv, timeout=60):
            rc, out = super().run(argv, timeout)
            return (rc, out + "\nWarning: some formulae are deprecated\n") if "outdated" in argv else (rc, out)
    w = W({"xz": "5.8.3"}, {"xz": "5.8.4"})
    assert [p["action"] for p in B.plan_brew("rusty", CFG, w.run, exists)] == ["auto"]


# Process killed mid ffmpeg upgrade (dep x265 may have been touched); next round ffmpeg left the plan -> x265 still not auto-upgraded;
# brew temporarily missing (empty plan) does not release it either. Fails if deps are not persisted before upgrading / cleared when brew is unreadable.
def test_interrupted_parent_taints_dep_and_survives_missing_brew(tmp_path):
    w = Brew({"ffmpeg": "8.1.2", "x265": "4.2"}, {"ffmpeg": "8.1.3", "x265": "4.3"}, deps={"ffmpeg": ["x265"]})

    def killed(it, c, r):
        raise KeyboardInterrupt
    try:
        G.run_global("rusty", CFG, run=w.run, path=tmp_path / "g.json", apply=True,
                     brew_plan=lambda h, c, r: B.plan_brew(h, c, r, exists), brew_apply=killed)
    except KeyboardInterrupt:
        pass
    G.run_global("rusty", CFG, run=w.run, path=tmp_path / "g.json", apply=True, brew_plan=lambda h, c, r: [])   # brew disappeared
    w2 = Brew({"ffmpeg": "8.1.3", "x265": "4.2"}, {"ffmpeg": "8.1.3", "x265": "4.3"})
    r = run("rusty", w2, tmp_path)
    assert ("x265", "skipped") in [(x["name"], x["status"]) for x in r["results"]] and w2.upgrades() == []


# ssh dropped after the upgrade (fleet never got this round's JSON) -> next round the remote returns the same result (same rid),
# fleet handles it once by rid. Fails if results only ride this round's stdout.
def test_recent_results_replayed_and_fleet_dedupes(tmp_path):
    from gideon.dev import swscan_fleet as F
    w = Brew({"xz": "5.8.3"}, {"xz": "5.8.4"})
    gp = tmp_path / "g.json"
    def rr():
        return G.run_global("rusty", CFG, run=w.run, path=gp, apply=True,
                            brew_plan=lambda h, c, r: B.plan_brew(h, c, r, exists), brew_apply=lambda it, c, r: B.apply_brew(it, c, r, exists))
    rr()   # this round's JSON is lost (ssh drop)
    cfg = {"fleet": [{"id": "rusty", "local": True}]}
    sent = []
    kw = dict(local_scan=lambda: {"envs": [], "software": [], "bad_sources": []}, path=tmp_path / "f.json",
              push=lambda t, b, c, r: sent.append(b) or "succeeded")
    F.run_fleet(cfg, global_runner=lambda h, a: rr(), now=1.0, **kw)
    F.run_fleet(cfg, global_runner=lambda h, a: rr(), now=2.0, **kw)
    assert len(sent) == 1 and "xz" in sent[0] and w.upgrades() == ["xz"]


# Unreadable deps = error (pushed), never a silent report.
def test_deps_unreadable_is_error():
    class W(Brew):
        def run(self, argv, timeout=60):
            return (1, "boom") if "deps" in argv else super().run(argv, timeout)
    w = W({"xz": "5.8.3"}, {"xz": "5.8.4"})
    assert [p["action"] for p in B.plan_brew("rusty", CFG, w.run, exists)] == ["error"]


# Same installed version tried and failed: a new upstream target is not auto-tried either (a different `to` must not bypass). Fails with exact from->to dedupe.
def test_failed_not_retried_for_newer_target(tmp_path):
    w = Brew({"xz": "5.8.3"}, {"xz": "5.8.4"}, upgrade_rc=1)
    run("rusty", w, tmp_path)
    w.latest["xz"] = "5.8.5"
    r = run("rusty", w, tmp_path)
    assert [x["status"] for x in r["results"]] == ["skipped"] and len(w.upgrades()) == 1


def test_prerelease_stage_order():
    assert B.bkey("1.2-alpha2") < B.bkey("1.2-beta1") < B.bkey("1.2-rc1") < B.bkey("1.2")


# The failed ffmpeg upgrade moved dep x265 to 4.3 -> next round must not treat that as "handled by a human" (x265 stays held even if outdated).
def test_failed_upgrade_changing_dep_keeps_taint(tmp_path):
    class W(Brew):
        def run(self, argv, timeout=60):
            if "upgrade" in argv and argv[-1] == "ffmpeg":
                self.calls.append(argv)
                self.v["x265"] = "4.3"   # dependency was touched
                return 1, "Error: link failed"
            return super().run(argv, timeout)
    w = W({"ffmpeg": "8.1.2", "x265": "4.2"}, {"ffmpeg": "8.1.3", "x265": "4.4"}, deps={"ffmpeg": ["x265"]})
    run("rusty", w, tmp_path)
    w2 = Brew({"ffmpeg": "8.1.3", "x265": "4.3"}, {"ffmpeg": "8.1.3", "x265": "4.4"})
    r = run("rusty", w2, tmp_path)
    assert [(x["name"], x["status"]) for x in r["results"]] == [("x265", "skipped")] and w2.upgrades() == []


def test_prerelease_revision():
    assert B.bkey("1.2-rc1_1") < B.bkey("1.2-rc1_2") < B.bkey("1.2")


# A brew package registered as global software (gh) must not be auto-upgraded via brew. Fails if it bypasses the global rules. node / pm2 go to handoff (test_swscan_global).
def test_global_tool_names_not_auto_via_brew():
    cfg = {**CFG, "global": {**CFG["global"], "tool": [{"name": "gh"}]}}
    w = Brew({"gh": "2.1.0"}, {"gh": "2.2.0"})
    assert [p["action"] for p in B.plan_brew("rusty", cfg, w.run, exists)] == ["report"]


# ffmpeg killed mid-upgrade after moving x265 to 4.3; next round x265's change != human action, still not auto-upgraded. Fails without re-baselining after the interruption.
def test_interrupted_upgrade_moving_dep_keeps_taint(tmp_path):
    w = Brew({"ffmpeg": "8.1.2", "x265": "4.2"}, {"ffmpeg": "8.1.3", "x265": "4.4"}, deps={"ffmpeg": ["x265"]})

    def killed(it, c, r):
        w.v["x265"] = "4.3"
        raise KeyboardInterrupt
    try:
        G.run_global("rusty", CFG, run=w.run, path=tmp_path / "g.json", apply=True,
                     brew_plan=lambda h, c, r: B.plan_brew(h, c, r, exists), brew_apply=killed)
    except KeyboardInterrupt:
        pass
    r = run("rusty", w, tmp_path)
    st = {x["name"]: x["status"] for x in r["results"]}
    assert st == {"ffmpeg": "unknown", "x265": "skipped"} and w.upgrades() == []
    assert {x["name"]: x["status"] for x in run("rusty", w, tmp_path)["results"]} == {"ffmpeg": "skipped", "x265": "skipped"}


# colima was down at plan time but started before the upgrade -> fresh check right before acting, no upgrade. Fails if only the plan-time cache is used.
def test_busy_rechecked_right_before_upgrade(tmp_path):
    w = Brew({"colima": "0.10.3"}, {"colima": "0.10.4"})
    base, n = w.run, {"docker": 0}

    def r(argv, timeout=60):
        if argv[0] == "/opt/homebrew/bin/docker":
            n["docker"] += 1
            return (1, "") if n["docker"] == 1 else (0, "limactl vm\n")
        return base(argv, timeout)
    w.run = r
    res = run("rusty", w, tmp_path)
    assert [x["status"] for x in res["results"]] == ["skipped"] and w.upgrades() == []


# The failed run could not even read back (empty also) and a dep changed -> next round baselines at the changed version, not released. Fails if the baseline relies on also.
def test_failed_upgrade_with_unreadable_listing_keeps_taint(tmp_path):
    class W(Brew):
        broken = False

        def run(self, argv, timeout=60):
            if "upgrade" in argv and argv[-1] == "ffmpeg":
                self.calls.append(argv)
                self.v["x265"] = "4.3"
                self.broken = True
                return 1, "Error: boom"
            if "list" in argv and self.broken:
                return 1, ""
            return super().run(argv, timeout)
    w = W({"ffmpeg": "8.1.2", "x265": "4.2"}, {"ffmpeg": "8.1.3", "x265": "4.4"}, deps={"ffmpeg": ["x265"]})
    assert {x["name"]: x["status"] for x in run("rusty", w, tmp_path)["results"]}["ffmpeg"] == "unknown"
    w2 = Brew({"ffmpeg": "8.1.2", "x265": "4.3"}, {"ffmpeg": "8.1.3", "x265": "4.4"}, deps={"ffmpeg": ["x265"]})
    r = run("rusty", w2, tmp_path)
    assert {x["name"]: x["status"] for x in r["results"]} == {"ffmpeg": "skipped", "x265": "skipped"} and w2.upgrades() == []


# Observed in practice: with several versions installed, brew list is unsorted; taking the last one misjudged ca-certificates as "mismatch"
# and blocked 6 dependents. Fails if the last one is taken / a failed pre-check is recorded as tried (never upgraded again).
def test_multi_version_listing_takes_max_and_precheck_failure_not_recorded(tmp_path):
    class W(Brew):
        def run(self, argv, timeout=60):
            if "list" in argv:
                return 0, "ca-certificates 2026-09-25 2026-08-13 2026-10-20 2026-05-14\ntmux 3.7b"
            return super().run(argv, timeout)
    assert B.listing(BREW, W({}, {}).run)["ca-certificates"] == "2026-10-20"
    w = Brew({"ca-certificates": "2026-10-20", "krb5": "1.22.2"}, {"ca-certificates": "2026-11-05", "krb5": "1.22.2_2"},
             deps={"krb5": ["ca-certificates"]})
    base = w.run
    n = {"k": 0}

    def r(argv, timeout=60):
        if "list" in argv and n["k"] == 0:   # ca-certificates pre-upgrade readback: installed version mismatch (no action)
            n["k"] += 1
            return 0, "ca-certificates 2026-05-14\nkrb5 1.22.2"
        return base(argv, timeout)
    w.run = r
    res = {x["name"]: x["status"] for x in run("rusty", w, tmp_path)["results"]}
    assert res == {"ca-certificates": "failed", "krb5": "skipped"}   # its dependent krb5 is not upgraded this round (would touch it)
    assert {x["name"]: x["status"] for x in run("rusty", w, tmp_path)["results"]} == {"ca-certificates": "fixed", "krb5": "fixed"}   # normal next round
    st = json.loads((tmp_path / "g.json").read_text())
    assert not any("ca-certificates" in k for k in st["tried"])


def test_plan_cur_is_max_installed():
    class W(Brew):
        def run(self, argv, timeout=60):
            if "outdated" in argv:
                return 0, json.dumps({"formulae": [{"name": "c", "installed_versions": ["2026-10-20", "2026-05-14"],
                                                    "current_version": "2026-11-05", "pinned": False}]})
            return super().run(argv, timeout)
    assert [p["cur"] for p in B.plan_brew("rusty", CFG, W({}, {}).run, exists)] == ["2026-10-20"]


# Revision sorts after the letter suffix: 3.5a_1 < 3.5b < 3.5c; 78.3 < 78.3_1 < 78.4. Fails if _N is treated as a main numeric field.
def test_revision_after_letter():
    assert B.bkey("3.5a_1") < B.bkey("3.5b") < B.bkey("3.5c")
    assert B.bkey("78.3") < B.bkey("78.3_1") < B.bkey("78.4") and B.bkey("10.47_1") < B.bkey("10.49")
    assert B.bkey("3.11.15_3") < B.bkey("3.11.18")


class ThirdVersion(Brew):
    """upgrade rc=0 but installs a third version `third` (neither original nor target); behaves normally when third is empty."""
    def __init__(self, *a, third="", **k):
        super().__init__(*a, **k)
        self.third = third

    def run(self, argv, timeout=60):
        if "upgrade" in argv and self.third:
            self.calls.append(argv)
            self.v[argv[-1]] = self.third
            return 0, ""
        return super().run(argv, timeout)


# upgrade rc=0 reads back a third version -> unknown; next round upstream ships a newer target (still auto-level from the third version),
# no further auto-upgrade until a human acts (installed version changes). Fails if tried is looked up by installed version only (no held): round 2 re-upgrades.
def test_unknown_to_third_version_held_by_name_until_human_changes_it(tmp_path):
    w = ThirdVersion({"xz": "5.8.3"}, {"xz": "5.8.4"}, third="5.8.5")
    r = run("rusty", w, tmp_path)
    assert [(x["name"], x["status"]) for x in r["results"]] == [("xz", "unknown")] and "5.8.5" in r["results"][0]["detail"]
    w.third, w.latest["xz"] = "", "5.8.6"   # upstream ships 5.8.6: 5.8.5 -> 5.8.6 same major, auto-level
    for _ in range(2):   # no upgrade for several rounds
        r = run("rusty", w, tmp_path)
        assert [(x["name"], x["status"]) for x in r["results"]] == [("xz", "skipped")] and w.upgrades() == ["xz"]
        assert "result unclear" in r["results"][0]["detail"]
    w.v["xz"] = "5.8.4"   # handled by a human (version changed) -> released (cleared even on a scan-only round, no stale baseline), auto-upgrades as usual
    run("rusty", w, tmp_path, apply=False)
    assert json.loads((tmp_path / "g.json").read_text())["held"] == {} and w.upgrades() == ["xz"]
    r = run("rusty", w, tmp_path)
    assert [(x["name"], x["status"]) for x in r["results"]] == [("xz", "fixed")] and w.upgrades() == ["xz", "xz"]


# Interrupted (no readback) and the package became a third version -> next round baselines at the then-installed version, never treating it as human action.
# Fails if held is not recorded with `started` / baseline is the original version (round 2 re-upgrades). Dependent ffx is not upgraded either (brew_bad).
def test_interrupted_upgrade_to_third_version_rebases_and_holds(tmp_path):
    w = Brew({"xz": "5.8.3", "ffx": "1.0"}, {"xz": "5.8.4", "ffx": "1.0"}, deps={"ffx": ["xz"]})

    def killed(it, c, r):
        w.v["xz"] = "5.8.5"   # process killed after the package became a third version mid-upgrade
        raise KeyboardInterrupt
    try:
        G.run_global("rusty", CFG, run=w.run, path=tmp_path / "g.json", apply=True,
                     brew_plan=lambda h, c, r: B.plan_brew(h, c, r, exists), brew_apply=killed)
    except KeyboardInterrupt:
        pass
    w.latest.update(xz="5.8.6", ffx="1.1")
    r = run("rusty", w, tmp_path)   # leftover `started` no longer planned (key 5.8.3->5.8.4): report unknown once; xz 5.8.5->5.8.6 not upgraded
    got = {(x["name"], x["status"]) for x in r["results"]}
    assert ("xz", "unknown") in got and ("xz", "skipped") in got and ("ffx", "skipped") in got and w.upgrades() == []
    r = run("rusty", w, tmp_path)
    assert {("xz", "skipped"), ("ffx", "skipped")} <= {(x["name"], x["status"]) for x in r["results"]} and w.upgrades() == []


# Target (docker-buildx) is not on the busy list and dep docker was idle at plan time -> both auto; containers start before the upgrade ->
# the target is not upgraded either (upgrade would bump outdated docker). Fails if the fresh check covers only the target.
def test_dep_busy_rechecked_right_before_upgrade(tmp_path):
    w = Brew({"docker-buildx": "0.30.0", "docker": "29.9.1"}, {"docker-buildx": "0.30.1", "docker": "29.9.3"},
             deps={"docker-buildx": ["docker"]})
    base, n = w.run, {"docker": 0}

    def r(argv, timeout=60):
        if argv[0] == "/opt/homebrew/bin/docker":
            n["docker"] += 1
            return (1, "") if n["docker"] == 1 else (0, "abc\n")
        return base(argv, timeout)
    w.run = r
    res = run("rusty", w, tmp_path)
    assert {p["name"]: p["action"] for p in res["plan"]} == {"docker-buildx": "auto", "docker": "auto"}
    st = {x["name"]: (x["status"], x["detail"]) for x in res["results"]}
    assert st["docker-buildx"][0] == "skipped" and "dependency docker" in st["docker-buildx"][1] and w.upgrades() == []


# A dep already at latest (not outdated) is not touched by upgrade, so in-use does not block. Fails if all deps are fresh-checked.
def test_up_to_date_busy_dep_does_not_block(tmp_path):
    w = Brew({"docker-buildx": "0.30.0", "docker": "29.9.3"}, {"docker-buildx": "0.30.1", "docker": "29.9.3"},
             deps={"docker-buildx": ["docker"]}, containers="abc\n")
    res = run("rusty", w, tmp_path)
    assert {x["name"]: x["status"] for x in res["results"]} == {"docker-buildx": "fixed"} and w.upgrades() == ["docker-buildx"]


# Planned auto xz 5.8.3 -> 5.8.4, formula updated to 6.0 before acting -> no upgrade, no push, not tried; next round classifies it as major, ask only.
# Fails without apply_brew's fresh formula check (upgrade would install 6.0).
def test_formula_updated_after_plan_to_major_not_upgraded(tmp_path):
    w = Brew({"xz": "5.8.3"}, {"xz": "5.8.4"})
    base = w.run

    def r(argv, timeout=60):
        if "list" in argv:   # after planning, before acting: a brew update elsewhere updated the formula
            w.formula["xz"] = "6.0"
        return base(argv, timeout)
    w.run = r
    res = run("rusty", w, tmp_path)
    assert w.upgrades() == [] and w.v["xz"] == "5.8.3"
    (x,) = res["results"]
    assert x["status"] == "skipped" and "6.0" in x["detail"]
    assert G.global_text("rusty", res) is None or "xz" not in G.global_text("rusty", res)[1]   # skipped is not pushed
    st = json.loads((tmp_path / "g.json").read_text())
    assert not st["tried"] and not st.get("held")
    w.latest["xz"] = "6.0"   # next round outdated also sees 6.0
    r2 = run("rusty", w, tmp_path)
    assert [(a["name"], a["action"]) for a in r2["asked"]] == [("xz", "ask")] and w.upgrades() == []


# An outdated dep upgrade would drag along crossed a major after planning -> the target is not upgraded (would install the dep's new formula). Fails if only the target is checked.
def test_stale_dep_formula_moved_blocks_dependent(tmp_path):
    w = Brew({"x265": "4.2", "lame": "3.100"}, {"x265": "4.3", "lame": "3.101"}, deps={"x265": ["lame"]})
    w.formula["lame"] = "4.0"   # outdated already read (planned 3.101); fresh read before acting is 4.0
    base = w.run

    def r(argv, timeout=60):
        if "outdated" in argv:
            saved, w.formula = w.formula, {}
            try:
                return base(argv, timeout)
            finally:
                w.formula = saved
        return base(argv, timeout)
    w.run = r
    res = run("rusty", w, tmp_path)
    assert w.upgrades() == [] and w.v["lame"] == "3.100"
    st = {x["name"]: (x["status"], x["detail"]) for x in res["results"]}
    assert st["lame"][0] == "skipped" and st["x265"][0] == "skipped"


# Revision form: outdated says 78.3_1, info says stable 78.3 + revision 1 -> consistent, upgrade; unreadable info = failed, no action (pushed).
# Fails without revision concatenation (icu4c not upgraded) or if unreadable counts as consistent.
def test_formula_revision_matches_and_unreadable_info_not_upgraded(tmp_path):
    w = Brew({"icu4c@78": "78.3"}, {"icu4c@78": "78.3_1"})
    assert {x["name"]: x["status"] for x in run("rusty", w, tmp_path)["results"]} == {"icu4c@78": "fixed"}
    w2 = Brew({"xz": "5.8.3"}, {"xz": "5.8.4"})
    base = w2.run
    w2.run = lambda argv, timeout=60: (1, "Error: no") if "info" in argv else base(argv, timeout)
    res = run("rusty", w2, tmp_path / "b")
    assert w2.upgrades() == [] and [x["status"] for x in res["results"]] == ["failed"]
    assert "brew info" in res["results"][0]["detail"]


# A dep that was latest at plan time (not outdated) gets a major formula before acting -> the target is not upgraded (upgrade would install it).
# Fails if only outdated deps are checked / without keep_at.
def test_up_to_date_dep_formula_bumped_after_plan_blocks_dependent(tmp_path):
    w = Brew({"x265": "4.2", "lame": "3.100"}, {"x265": "4.3", "lame": "3.100"}, deps={"x265": ["lame"]})
    base = w.run

    def r(argv, timeout=60):
        if "list" in argv:
            w.formula["lame"] = "4.0"
        return base(argv, timeout)
    w.run = r
    res = run("rusty", w, tmp_path)
    assert w.upgrades() == [] and w.v["lame"] == "3.100"
    (x,) = res["results"]
    assert x["status"] == "skipped" and "lame" in x["detail"]


# Formula updated again between the check and upgrade (brew cannot lock versions) -> readback finds a dep at an unplanned version = unknown, never fixed.
# Fails without the dependency readback check (reports fixed).
def test_dep_moved_between_check_and_upgrade_is_unknown(tmp_path):
    w = Brew({"x265": "4.2", "lame": "3.100"}, {"x265": "4.3", "lame": "3.100"}, deps={"x265": ["lame"]})
    base = w.run

    def r(argv, timeout=60):
        if "upgrade" in argv:
            w.formula["lame"] = "4.0"
        return base(argv, timeout)
    w.run = r
    (x,) = run("rusty", w, tmp_path)["results"]
    assert x["status"] == "unknown" and "lame 3.100->4.0" in x["detail"] and w.v["x265"] == "4.3"


# Formula version unchanged but it added an installed, outdated dep -> no upgrade (upgrade would bump it). Fails without the fresh brew deps read.
def test_formula_gained_dep_after_plan_not_upgraded(tmp_path):
    w = Brew({"x265": "4.2", "lame": "3.100"}, {"x265": "4.3", "lame": "4.0"})
    base = w.run

    def r(argv, timeout=60):
        if "list" in argv:
            w.deps["x265"] = ["lame"]
        return base(argv, timeout)
    w.run = r
    res = run("rusty", w, tmp_path)
    assert w.upgrades() == [] and w.v["lame"] == "3.100"
    assert {x["name"]: x["status"] for x in res["results"]} == {"x265": "skipped"} and "lame" in res["results"][0]["detail"]


# upgrade failed (target unchanged) but a dep moved to an unplanned version -> unknown, never failed. Fails if deps are only checked when the target succeeded.
def test_failed_upgrade_that_moved_dep_is_unknown(tmp_path):
    w = Brew({"x265": "4.2", "lame": "3.100"}, {"x265": "4.3", "lame": "3.100"}, deps={"x265": ["lame"]})
    base = w.run

    def r(argv, timeout=60):
        if "upgrade" in argv:
            w.v["lame"] = "4.0"
            return 1, "Error: boom"
        return base(argv, timeout)
    w.run = r
    (x,) = run("rusty", w, tmp_path)["results"]
    assert x["status"] == "unknown" and "lame 3.100->4.0" in x["detail"]


# After the pre-check a formula concurrently added a dep and bumped an installed, unplanned package -> unknown, never fixed. Fails if only planned deps are checked.
def test_unplanned_installed_pkg_changed_by_upgrade_is_unknown(tmp_path):
    w = Brew({"x265": "4.2", "lame": "3.100"}, {"x265": "4.3", "lame": "3.100"})
    base = w.run

    def r(argv, timeout=60):
        if "upgrade" in argv:
            w.deps["x265"], w.formula["lame"] = ["lame"], "4.0"
        return base(argv, timeout)
    w.run = r
    (x,) = run("rusty", w, tmp_path)["results"]
    assert x["status"] == "unknown" and "lame 3.100->4.0" in x["detail"]
