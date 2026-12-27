# -*- coding: utf-8 -*-
"""Cleanup of old versions / caches of shared software: swclean-friday. Fake home dir + fake ps / lsof, no real machine."""
from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import time
from pathlib import Path

import pytest

from gideon import config as C
from gideon.adapters import flowgraph as FG
from gideon.core.executor import BeforeEffectError
from gideon.hostguard import swclean as S
from gideon.node import swclean as N

ROOT = Path(__file__).resolve().parents[1]
NOW = time.time()
OLD = NOW - 90 * 86400
CONF = {"groups": list(N.GROUPS), "min_age_days": 2, "cache_days": 30, "npm_min_bytes": 10 ** 8}


@pytest.fixture(autouse=True)
def sealed_paths(monkeypatch):
    """Don't look at the real machine's system symlink dirs / unit dirs / node."""
    monkeypatch.setattr(N, "LINK_DIRS", (".local/bin", "bin"))
    monkeypatch.setattr(N, "REF_TREES", (".local/bin", "services", "Library/LaunchAgents"))
    monkeypatch.setattr(N, "SYSTEM_NODES", ())
    monkeypatch.setattr(N, "MOUNTINFO", "/nonexistent/mountinfo")


class Box:
    """Fake machine: dirs built under home; ps / lsof / crontab / --version are all fake."""

    def __init__(self, tmp: Path):
        self.home = Path(os.path.realpath(tmp)) / "home"
        self.home.mkdir()
        self.ps = "/sbin/launchd\n"                # these processes have been running for days
        self.young: list[str] = []             # processes started a minute ago (pids from 100)
        self.kids: list[str] = []
        self.open: list[str] = []
        self.cron = ""
        self.lsof_blind = False
        self.versions: list[str] = []          # what node -v answers in turn; empty = constant
        self.hidden: list[str] = []            # process lines ps shows but lsof can't see
        self.ps_calls, self.on_ps = 0, None    # on_ps: simulate "things changed after listing"

    def dir(self, rel: str, *, files=("f",), size=10, mtime=OLD) -> Path:
        d = self.home / rel
        d.mkdir(parents=True, exist_ok=True)
        for f in files:
            (d / f).parent.mkdir(parents=True, exist_ok=True)
            (d / f).write_bytes(b"x" * size)
            (d / f).chmod(0o755)
        for p in [*d.rglob("*"), d]:
            os.utime(p, (mtime, mtime), follow_symlinks=False)
        return d

    def file(self, rel: str, text="x", mtime=OLD) -> Path:
        p = self.home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        os.utime(p, (mtime, mtime))
        return p

    def link(self, rel: str, target: Path) -> Path:
        p = self.home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.symlink_to(target)
        return p

    def run(self, argv, timeout=60, env=None):
        name = os.path.basename(argv[0])
        if name == "ps":
            self.ps_calls += 1
            if self.on_ps:
                self.on_ps(self.ps_calls)
            rows = ["%d %d 1 00:05 %s" % (os.getpid(), os.getuid(), "python3 -")]
            rows += ["1 0 0 3-00:00:00 %s" % line for line in self.ps.splitlines()]
            rows += ["%d 0 0 01:00 %s" % (100 + i, line) for i, line in enumerate(self.young)]
            rows += self.kids                  # raw "pid uid ppid etime command" rows
            return 0, "\n".join(rows + self.hidden) + "\n", ""
        if name == "lsof":
            me = "p1\n" if self.lsof_blind else "p%d\n" % os.getpid()
            return 0, me + "".join("n%s\n" % p for p in self.open), ""
        if name == "crontab":
            return 0, self.cron, ""
        return 0, (self.versions.pop(0) if self.versions else "1.0.0") + "\n", ""

    def operate(self, op="plan", **conf):
        return N.operate(str(self.home), op, {**CONF, **conf}, run=self.run, now=NOW)


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def names(out, group):
    return sorted(out["groups"][group]["names"])


def why(out, group, name):
    return next(k["why"] for k in out["groups"][group]["kept"] if k["name"] == name)


def claude(box, *vers, current):
    paths = {v: box.file(f".local/share/claude/versions/{v}") for v in vers}
    box.link(".local/bin/claude", paths[current])
    for p in paths.values():
        p.chmod(0o755)
    return paths


# ------------------------------------------------------------ versions: in use / previous / held / symlinks

def test_keeps_current_previous_newer_deletes_older(box):
    # Red if: the keep rule "previous rollback version" or "newer than in use" is removed
    claude(box, "2.1.1", "2.1.2", "2.1.3", "2.1.4", "2.1.5", current="2.1.4")
    out = box.operate()
    assert names(out, "claude-versions") == ["2.1.1", "2.1.2"]
    assert why(out, "claude-versions", "2.1.3") == "previous version kept for rollback"
    assert why(out, "claude-versions", "2.1.4") == "in use now"
    assert "newer than the in-use version" in why(out, "claude-versions", "2.1.5")


def test_version_order_is_numeric_not_lexical(box):
    # Red if: versions are sorted as strings (2.1.9 counted as newer than 2.1.10)
    claude(box, "2.1.8", "2.1.9", "2.1.10", current="2.1.10")
    out = box.operate()
    assert names(out, "claude-versions") == ["2.1.8"]


@pytest.mark.parametrize("how", ["lsof", "ps", "link"])
def test_occupied_or_linked_version_kept(box, how):
    # Red if: only one source of holders is checked / symlink targets aren't looked at
    paths = claude(box, "2.1.1", "2.1.2", "2.1.3", current="2.1.3")
    if how == "lsof":
        box.open = [str(paths["2.1.1"])]
    elif how == "ps":
        box.ps = f"{paths['2.1.1']} --resume x\n"
    else:
        box.link(".local/bin/claude-old", paths["2.1.1"])
    out = box.operate("apply")
    assert paths["2.1.1"].exists()
    assert out["groups"]["claude-versions"]["count"] == 0
    assert why(out, "claude-versions", "2.1.1").startswith("symlink " if how == "link" else "a process is using it")


def test_unknown_current_or_blind_lsof_deletes_nothing(box):
    # Red if: deletes anyway when it can't tell the version in use / the holders
    for v in ("2.1.1", "2.1.2", "2.1.3"):
        box.file(f".local/share/claude/versions/{v}")
    out = box.operate("apply")
    assert out["groups"]["claude-versions"]["count"] == 0
    assert "can't tell" in out["groups"]["claude-versions"]["failed"][0]
    box.link(".local/bin/claude", box.home / ".local/share/claude/versions/2.1.3")
    box.lsof_blind = True
    box.dir(".npm/_npx/abc")
    out = box.operate("apply")
    assert out["blind"] and all(g["count"] == 0 for g in out["groups"].values())
    assert (box.home / ".local/share/claude/versions/2.1.1").exists() and (box.home / ".npm/_npx/abc").exists()


def test_fresh_install_kept(box):
    # Red if: "installed less than N days ago" is removed
    claude(box, "2.1.1", "2.1.2", "2.1.3", current="2.1.3")
    os.utime(box.home / ".local/share/claude/versions/2.1.1", (NOW, NOW))
    assert "less than" in why(box.operate(), "claude-versions", "2.1.1")


def test_mac_bundle_layout_deletes_bundle_and_link(box, tmp_path):
    # Red if: only the version symlink is deleted, not the bundle (frees nothing), or the symlink is followed outside the root
    base = ".local/share/claude/versions"
    for v in ("2.1.1", "2.1.2", "2.1.3"):
        box.dir(f"{base}/bundles/{v}@h/claude.app", files=("claude",))
        box.link(f"{base}/{v}", box.home / base / "bundles" / f"{v}@h" / "claude.app" / "claude")
        os.utime(box.home / base / "bundles" / f"{v}@h", (OLD, OLD))
    box.link(".local/bin/claude", box.home / base / "2.1.3")
    outside = tmp_path / "outside"
    outside.write_text("keep")
    box.link(f"{base}/2.1.0", outside)
    out = box.operate("apply")
    assert names(out, "claude-versions") == ["2.1.1"] and not out["errors"]
    assert not os.path.lexists(box.home / base / "2.1.1") and not (box.home / base / "bundles/2.1.1@h").exists()
    assert (box.home / base / "bundles/2.1.2@h").exists() and outside.read_text() == "keep"
    assert "unrecognized" in why(out, "claude-versions", "2.1.0")


def test_codex_both_release_roots_use_their_own_current(box):
    # Red if: the app-server-daemon set is missed, or judged by standalone's current
    for kind, cur in (("standalone", "0.3.0"), ("app-server-daemon", "0.2.0")):
        for v in ("0.0.1", "0.1.0", "0.2.0", "0.3.0"):
            box.dir(f".codex/packages/{kind}/releases/{v}-arm")
        box.link(f".codex/packages/{kind}/current", box.home / f".codex/packages/{kind}/releases/{cur}-arm")
    out = box.operate()
    assert names(out, "codex-releases") == ["0.0.1-arm", "0.1.0-arm", "daemon:0.0.1-arm"]


def node_box(box, *vers, current):
    for v in vers:
        box.dir(f".nvm/versions/node/{v}", files=("bin/node",))
    box.link(".local/bin/node", box.home / f".nvm/versions/node/{current}/bin/node")


def test_node_refs_pins_globals_keep(box):
    # Red if: any reference source (pm2 dump / crontab / .nvmrc / nvm use / alias / own global packages) is not read
    node_box(box, "v18.0.0", "v19.0.0", "v20.0.0", "v21.0.0", "v22.0.0", "v23.0.0", "v24.0.0", "v25.0.0",
             "v26.0.0", "v27.0.0", current="v27.0.0")
    box.file(".pm2/dump.pm2", '{"PATH":"/x/.nvm/versions/node/v18.0.0/bin"}')
    box.cron = "* * * * * /h/.nvm/versions/node/v19.0.0/bin/node x.js\n"
    box.file("code/pods/p1/app/.nvmrc", "20\n")
    box.file("services/x/run.sh", "nvm use 21.0.0\n")
    box.file(".nvm/alias/work", "22\n")
    box.dir(".nvm/versions/node/v23.0.0/lib/node_modules/@acme/cli")
    os.utime(box.home / ".nvm/versions/node/v23.0.0", (OLD, OLD))
    out = box.operate()
    assert names(out, "node-versions") == ["v24.0.0", "v25.0.0"]
    assert why(out, "node-versions", "v26.0.0") == "previous version kept for rollback"
    assert "global packages" in why(out, "node-versions", "v23.0.0")


def test_team_mirror_pin_under_cache_is_honoured(box):
    # Red if: .cache is skipped entirely and the node version pinned only by the team repo mirror is deleted
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", "v26.0.0", current="v26.0.0")
    box.file(".cache/devharness-team-mirror/repo/.nvmrc", "20\n")
    assert names(box.operate(), "node-versions") == ["v22.0.0"]


def test_quoted_nvm_use_and_exact_lts_alias_pin(box):
    # Red if: a quoted nvm use is not recognized; the exact version of an lts alias is shrunk to the major
    node_box(box, "v18.20.0", "v18.20.8", "v20.0.0", "v21.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    box.file(".nvm/alias/lts/hydrogen", "v18.20.0\n")
    box.file("code/a/.nvmrc", "lts/hydrogen\n")
    box.file("services/x/run.sh", 'nvm use "20.0.0"\n')
    assert names(box.operate(), "node-versions") == ["v21.0.0"]


def test_non_executable_version_does_not_take_rollback_slot(box):
    # Red if: only size is checked, so a half-installed version (not executable) takes the rollback slot and the working one is deleted
    paths = claude(box, "2.1.1", "2.1.2", "2.1.3", current="2.1.3")
    paths["2.1.2"].chmod(0o644)
    assert names(box.operate(), "claude-versions") == ["2.1.2"]


def test_unreadable_link_dir_deletes_nothing(box):
    # Red if: a symlink dir that can't be listed counts as having no symlinks
    claude(box, "2.1.1", "2.1.2", "2.1.3", current="2.1.3")
    bin_dir = box.home / ".local/bin"
    bin_dir.chmod(0o111)
    try:
        out = box.operate("apply")
    finally:
        bin_dir.chmod(0o755)
    assert "symlink directory" in out["blind"] and (box.home / ".local/share/claude/versions/2.1.1").exists()


def test_mount_inside_candidate_is_not_removed(box, monkeypatch):
    # Red if: rmtree deletes on into a mounted volume
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    inner = box.dir(".nvm/versions/node/v20.0.0/mnt")
    os.utime(box.home / ".nvm/versions/node/v20.0.0", (OLD, OLD))
    monkeypatch.setattr(N.os.path, "ismount", lambda p: os.path.realpath(p) == os.path.realpath(inner))
    out = box.operate("apply")
    assert inner.exists() and "mount point" in out["errors"][0]


def test_gyp_headers_of_pinned_but_not_installed_version_stay(box):
    # Red if: pins resolve only against installed versions, so headers pinned for an uninstalled one are deleted
    node_box(box, "v22.0.0", "v24.0.0", current="v24.0.0")
    for v in ("18.1.0", "20.1.0"):
        box.dir(f".cache/node-gyp/{v}")
    box.file("code/a/.nvmrc", "20\n")
    assert names(box.operate(), "node-gyp") == ["18.1.0"]


def test_node_current_link_broken_keeps_all(box):
    # Red if: with a broken symlink it falls back to the nvm default and deletes
    box.dir(".nvm/versions/node/v20.0.0")
    box.dir(".nvm/versions/node/v22.0.0")
    box.dir(".nvm/versions/node/v24.0.0")
    box.file(".nvm/alias/default", "24\n")
    box.link(".local/bin/node", box.home / "nowhere/node")
    assert box.operate()["groups"]["node-versions"]["count"] == 0


def test_gyp_headers_follow_remaining_node(box):
    # Red if: headers are judged by what was installed before cleaning (those of versions deleted now stay) or still-installed ones are deleted
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    for v in ("18.0.0", "20.0.0", "24.0.0"):
        box.dir(f".cache/node-gyp/{v}")
    out = box.operate("apply")
    assert names(out, "node-versions") == ["v20.0.0"]
    assert names(out, "node-gyp") == ["18.0.0", "20.0.0"]
    assert (box.home / ".cache/node-gyp/24.0.0").exists()


# ------------------------------------------------------------ caches

def test_npx_age_and_occupancy(box):
    # Red if: a running npx dir / a freshly installed one is deleted
    box.dir(".npm/_npx/old")
    box.dir(".npm/_npx/running", files=("node_modules/.bin/mcp",))
    box.dir(".npm/_npx/fresh", mtime=NOW)
    box.ps = f"node {box.home}/.npm/_npx/running/node_modules/.bin/mcp --headless\n"
    out = box.operate("apply")
    assert names(out, "npx-cache") == ["old"]
    assert (box.home / ".npm/_npx/running").exists() and (box.home / ".npm/_npx/fresh").exists()


def test_yarn_keeps_lockfile_needed_and_busy(box):
    # Red if: entries the project's yarn.lock still needs are deleted / deletes while yarn install runs
    sha = "a" * 40
    box.dir(f".cache/yarn/v6/npm-need-1.0.0-{sha}-integrity")
    box.dir(f".cache/yarn/v6/npm-old-1.0.0-{'b' * 40}-integrity")
    box.file("code/app/yarn.lock", f'  resolved "https://r/need/-/need-1.0.0.tgz#{sha}"\n')
    box.ps = "node /x/bin/yarn.js install\n"
    out = box.operate("apply")
    assert out["groups"]["yarn-cache"]["count"] == 0 and "installing packages" in out["groups"]["yarn-cache"]["skipped"][0]
    box.ps = "node /x/bin/yarn.js start\n"
    out = box.operate("apply")
    assert names(out, "yarn-cache") == [f"npm-old-1.0.0-{'b' * 40}-integrity"]
    assert (box.home / f".cache/yarn/v6/npm-need-1.0.0-{sha}-integrity").exists()


def test_npm_cache_threshold_busy_and_leftover(box):
    # Red if: cleared under the threshold / during npm install / a half-deleted leftover stays forever
    box.dir(".npm/_cacache", size=1000)
    box.dir(".npm/_cacache.swclean-99")
    out = box.operate()
    assert names(out, "npm-cache") == ["_cacache.swclean-99"] and "under" in why(out, "npm-cache", "_cacache")
    box.ps = "npm install --no-audit\n"
    assert box.operate(npm_min_bytes=1)["groups"]["npm-cache"]["count"] == 0
    box.ps = "npm exec @playwright/mcp\n"          # a long-running npm exec doesn't count as installing
    out = box.operate("apply", npm_min_bytes=1)
    assert not (box.home / ".npm/_cacache").exists() and not out["errors"]
    assert sorted(os.listdir(box.home / ".npm")) == []


def test_pkg_files_by_age(box):
    # Red if: pip / brew downloads are deleted per directory, taking new ones along
    box.file(".cache/pip/http-v2/a/old")
    box.file(".cache/pip/http-v2/a/new", mtime=NOW)
    box.file("Library/Caches/Homebrew/downloads/old.tar.gz")
    out = box.operate("apply")
    assert out["groups"]["pkg-caches"]["deleted"] == 2
    assert (box.home / ".cache/pip/http-v2/a/new").exists()


# ------------------------------------------------------------ path escapes

def test_symlinked_root_is_left_alone(box, tmp_path):
    # Red if: a cache root symlinked elsewhere is still scanned and deleted
    outside = tmp_path / "elsewhere" / "npx-real"
    (outside / "victim").mkdir(parents=True)
    os.utime(outside / "victim", (OLD, OLD))
    box.link(".npm/_npx", outside)
    out = box.operate("apply")
    assert out["groups"]["npx-cache"]["count"] == 0 and "symlink" in out["groups"]["npx-cache"]["failed"][0]
    assert (outside / "victim").exists()


def test_symlink_entry_inside_cache_not_followed(box, tmp_path):
    # Red if: symlinks in the cache are followed for sizing / things outside the root are deleted
    outside = tmp_path / "victim"
    outside.mkdir()
    (outside / "keep").write_text("x")
    box.dir(".npm/_npx/old")
    (box.home / ".npm/_npx/old/out").symlink_to(outside)
    box.link(".npm/_npx/direct", outside)
    for p in (box.home / ".npm/_npx/old/out", box.home / ".npm/_npx/old"):
        os.utime(p, (OLD, OLD), follow_symlinks=False)
    out = box.operate("apply")
    assert names(out, "npx-cache") == ["old"] and (outside / "keep").exists()


def test_remove_refuses_out_of_bounds(box):
    # Red if: the path isn't rechecked to be in the root before delete
    root = box.dir("cache/root")
    victim = box.dir("cache/victim")
    for path in (str(victim), str(root), str(root / ".." / "victim")):
        assert "outside the root" in N.remove({"name": "v", "path": path, "link": None, "root": str(root), "bytes": 0})
    inner = box.dir("cache/root/a")
    bad = N.remove({"name": "a", "path": str(inner), "link": str(victim), "root": str(root), "bytes": 0,
                    "ident": N.identity(inner)})
    assert "version symlink" in bad and inner.exists() and victim.exists()


# ------------------------------------------------------------ apply readback, input

def test_apply_reports_freed_and_readback_mismatch(box):
    # Red if: node -v isn't read back after cleaning / a changed readback isn't reported
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    out = box.operate("apply")
    assert out["freed"] > 0 and out["readback"]["node"] == "1.0.0" and not out["errors"]
    box.dir(".nvm/versions/node/v18.0.0")
    box.versions = ["v24.0.0", "v0.0.0"]
    out = box.operate("apply")
    assert any("readback: node" in e for e in out["errors"])


def test_payload_is_whitelisted(capsys):
    # Red if: an unknown group / too low retention is accepted; no JSON line on failure
    good = {"op": "plan", "groups": ["node-gyp"], "min_age_days": 2, "cache_days": 30, "npm_min_bytes": 10 ** 9}
    assert N.check_payload(good)[0] == "plan"
    for bad in ({"op": "rm"}, {"groups": ["/etc"]}, {"groups": []}, {"cache_days": 0}, {"npm_min_bytes": True}):
        with pytest.raises(ValueError):
            N.check_payload({**good, **bad})
    N.main(["x", base64.b64encode(b"{}").decode()])
    assert "error" in json.loads(capsys.readouterr().out)


# ------------------------------------------------------------ controller (graph)

def conf(*hosts, armed=True):
    hosts = hosts or (S.Host("friday", "friday", ("npx-cache",)),)
    return S.Conf(armed, 2, 30, 2.0, 14, 500, tuple(hosts))


def reply(count=1, **extra):
    return {"groups": {"npx-cache": {"count": count, "bytes": 5, "names": ["a"], "kept": [], "skipped": []}},
            "blind": "", **extra}


class Fake:
    def __init__(self, tmp, conf_, clock=None):
        self.calls, self.pushed, self.status = [], [], "succeeded"
        self.plan_error, self.apply_error, self.apply_reply = {}, None, None
        self.clock = clock or [NOW]
        self.tmp, self.conf = tmp, conf_

    def remote(self, host, body, op):
        self.calls.append((host.id, op))
        if op == "plan":
            if host.id in self.plan_error:
                raise BeforeEffectError(self.plan_error[host.id])
            return reply()
        if self.apply_error:
            raise RuntimeError(self.apply_error)
        return self.apply_reply or reply(freed=10, errors=[])

    def push(self, title, body, category, rid):
        self.pushed.append((title, body, category, rid))
        return self.status

    def go(self, execute=True, report=True):
        env = S.Env(self.conf, S.Store(self.tmp / "st"), self.remote, execute=execute, report=report,
                    push=self.push, now=lambda: self.clock[0])
        out = S.run_round(env)
        return env, out


def test_list_only_never_applies(tmp_path):
    # Red if: the plan subcommand / armed=false really deletes, pushes or writes state
    f = Fake(tmp_path, conf())
    f.go(execute=False, report=False)
    assert f.calls == [("friday", "plan")] and not f.pushed and not (tmp_path / "st/state.json").exists()


def test_failure_reported_once_until_fixed(tmp_path):
    # Red if: the same problem is pushed every round; broken again after a fix is not pushed
    f = Fake(tmp_path, conf(S.Host("rusty", "rusty", ("npx-cache",))))
    f.plan_error = {"rusty": "ssh timeout 1"}
    f.go()
    f.clock[0] += 86400
    f.plan_error = {"rusty": "ssh timeout 2"}
    f.go()
    assert len(f.pushed) == 1 and "rusty" in f.pushed[0][1] and f.pushed[0][2] == "cleanup"
    f.plan_error = {}
    f.go()
    f.plan_error = {"rusty": "dropped again"}
    f.go()
    assert len(f.pushed) == 2


def test_unsent_report_retried(tmp_path):
    # Red if: a failed push is still recorded as reported
    f = Fake(tmp_path, conf(S.Host("rusty", "rusty", ("npx-cache",))))
    f.plan_error, f.status = {"rusty": "down"}, "failed"
    f.go()
    f.status = "succeeded"
    f.go()
    f.go()
    assert len(f.pushed) == 2


def test_optional_host_offline_is_quiet_then_reported(tmp_path):
    # Red if: a closed laptop alerts; or never connecting stays silent
    f = Fake(tmp_path, conf(S.Host("mac", "macbook", ("npx-cache",), optional=True)))
    f.plan_error = {"mac": "running swclean.py on mac failed (rc=255): offline"}
    env, _ = f.go()
    assert not f.pushed and "没连上" in env.rows[0]["note"]
    f.clock[0] += 15 * 86400
    f.go()
    f.go()
    assert len(f.pushed) == 1 and "14 天没连上" in f.pushed[0][1]


def test_apply_unknown_not_retried_and_next_host_continues(tmp_path):
    # Red if: an unknown delete result is rerun this round, or one failure stops the later machines
    f = Fake(tmp_path, conf(S.Host("rusty", "rusty", ("npx-cache",)), S.Host("server", "server-remote", ("npx-cache",))))
    f.apply_error = "connection dropped midway"
    env, _ = f.go()
    assert f.calls == [("rusty", "plan"), ("rusty", "apply"), ("server", "plan"), ("server", "apply")]
    assert [r["problem"]["kind"] for r in env.rows] == ["unknown", "unknown"] and len(f.pushed) == 1


def test_delete_errors_reported_and_freed_summary(tmp_path):
    # Red if: delete errors are swallowed; a large amount freed is not noted
    f = Fake(tmp_path, conf())
    f.apply_reply = reply(freed=int(2e9), errors=["npx-cache:error deleting /x"])
    env, out = f.go()
    assert "error deleting /x" in f.pushed[0][1] and "2.00GB" in f.pushed[0][1]
    assert "freed 2.00GB" in S.summarize(env.rows)
    assert json.loads((tmp_path / "st/history.jsonl").read_text().splitlines()[0])["hosts"][0]["host"] == "friday"


def test_main_cli_plan_prints_and_exit_codes(tmp_path, capsys):
    # Red if: the plan subcommand really deletes / exit 0 although the push failed
    f = Fake(tmp_path, conf(S.Host("rusty", "rusty", ("npx-cache",))))
    f.plan_error, f.status = {"rusty": "down"}, "failed"

    def make(*, execute, report):
        return S.Env(f.conf, S.Store(tmp_path / "st"), f.remote, execute=execute, report=report, push=f.push)
    assert S.main(["plan"], make) == 0 and not f.pushed
    assert S.main(["run"], make) == 1 and "problem" in capsys.readouterr().out
    assert S.main(["plan", "--host", "nope"], make) == 1


def test_graph_matches_doc():
    # Red if: the graph changed but the doc didn't
    app = S.build_app(S.Env(conf(), S.Store(Path("/nonexistent")), lambda *a: {}))
    assert FG.doc_problem(app, ROOT / "docs/design/swclean.md", "swclean") is None


def test_real_config_and_service():
    # Red if: config machine / group names are wrong; MacBook gets node version cleanup; the timer is not on friday
    from gideon.dev import deploy
    c = S.load_conf(ROOT, C.load(ROOT / "config", check_handlers=False))
    by = {h.id: h for h in c.hosts}
    assert sorted(by) == ["friday", "mac", "rusty", "server"]
    assert by["mac"].optional and not {"node-versions", "yarn-cache", "npx-cache"} & set(by["mac"].groups)
    sv = next(s for s in deploy.load_services(ROOT) if s.id == "swclean-friday")
    assert sv.host == "friday" and "services/sw_clean/run.py run" in sv.command
    assert S.ssh_remote.__name__ and "swclean.py" == S.SCRIPT


def test_ssh_remote_marks_apply_as_side_effect(monkeypatch):
    # Red if: apply is sent as read-only (a disconnect would count as safe to retry)
    seen = []
    monkeypatch.setattr(S, "run_node_script", lambda ctx, t, s, b, **kw: seen.append((t, s, kw)) or {})
    run = S.ssh_remote(None)
    host = S.Host("rusty", "rusty", ("node-gyp",))
    run(host, {}, "plan")
    run(host, {}, "apply")
    assert [k["side_effect"] for _, _, k in seen] == [False, True]
    assert seen[0][:2] == ("rusty", "swclean.py")


# ------------------------------------------------------------ recheck before delete / unreadable / edge cases

@pytest.mark.parametrize("change", ["occupied", "linked", "touched"])
def test_rechecks_right_before_delete(box, change):
    # Red if: holders / symlinks / mtime are only checked once, at listing
    paths = claude(box, "2.1.1", "2.1.2", "2.1.3", current="2.1.3")

    def on_ps(n):
        if n != 2:                             # 1st = listing; 2nd = recheck before delete
            return
        if change == "occupied":
            box.ps = f"{paths['2.1.1']} --resume\n"
        elif change == "linked":
            box.link(".local/bin/claude-pin", paths["2.1.1"])
        else:
            os.utime(paths["2.1.1"], (NOW, NOW))
    box.on_ps = on_ps
    out = box.operate("apply")
    assert paths["2.1.1"].exists() and out["groups"]["claude-versions"]["deleted"] == 0 and not out["errors"]
    assert why(out, "claude-versions", "2.1.1").startswith("recheck before delete")


def test_parent_swapped_for_symlink_not_followed(box, tmp_path, monkeypatch):
    # Red if: after the path check the parent is swapped for a symlink and the delete lands outside the root
    root = box.dir("cache/root")
    victim = box.dir("cache/root/sub/a")
    outside = tmp_path / "outside"
    (outside / "a").mkdir(parents=True)
    real_chdir = os.chdir

    def swap(path):
        victim.parent.rename(root / "moved")
        (root / "sub").symlink_to(outside)
        real_chdir(path)
    monkeypatch.setattr(os, "chdir", swap)
    item = {"name": "a", "path": str(victim), "link": None, "root": str(root), "bytes": 0, "ident": N.identity(victim)}
    assert "outside the root" in N.remove(item) and (outside / "a").exists()


def test_lsof_missing_own_process_is_blind(box):
    # Red if: the whole list is trusted as soon as lsof lists ourselves
    claude(box, "2.1.1", "2.1.2", "2.1.3", current="2.1.3")
    box.hidden = ["%d %d 1 01:00 node server.js" % (os.getppid(), os.getuid())]
    out = box.operate("apply")
    assert "invisible" in out["blind"] and (box.home / ".local/share/claude/versions/2.1.1").exists()
    box.hidden = ["%d %d 1 01:00 sshd: alex@notty" % (os.getppid(), os.getuid()),
                  "%d %d 1 01:00 /usr/bin/gpg-agent --supervised" % (os.getppid(), os.getuid())]
    assert box.operate()["blind"] == ""


def test_lts_codename_pin(box):
    # Red if: lts/<codename> is always taken as the latest even major
    node_box(box, "v18.20.0", "v20.1.0", "v21.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    box.file(".nvm/alias/lts/hydrogen", "v18.20.8\n")
    box.file("code/a/.nvmrc", "lts/hydrogen\n")
    out = box.operate()
    assert names(out, "node-versions") == ["v20.1.0", "v21.0.0"]
    box.file("code/b/.nvmrc", "lts/unknown-name\n")
    assert names(box.operate(), "node-versions") == []


def test_unreadable_reference_blocks_node_and_is_failed(box):
    # Red if: a referencing file is unreadable and a node it may depend on is deleted anyway
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    box.file("services/x/run.sh", "x").chmod(0)
    out = box.operate("apply")
    assert out["groups"]["node-versions"]["count"] == 0 and "cannot read" in out["groups"]["node-versions"]["failed"][0]
    assert (box.home / ".nvm/versions/node/v20.0.0").exists()


def test_gyp_kept_when_node_delete_fails(box, monkeypatch):
    # Red if: the node version wasn't deleted but its headers are
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    box.dir(".cache/node-gyp/20.0.0")
    real = N.remove
    monkeypatch.setattr(N, "remove", lambda item: "cannot delete" if item["name"] == "v20.0.0" else real(item))
    out = box.operate("apply")
    assert out["errors"] and (box.home / ".cache/node-gyp/20.0.0").exists()


def test_npm_recreated_during_delete_is_not_an_error(box, monkeypatch):
    # Red if: the original path is checked after delete and a cache npm recreated meanwhile is misreported as failure
    box.dir(".npm/_cacache", size=1000)
    real = N._empty

    def empty(fd, back):
        (box.home / ".npm/_cacache").mkdir()
        real(fd, back)
    monkeypatch.setattr(N, "_empty", empty)
    out = box.operate("apply", npm_min_bytes=1)
    assert not out["errors"] and out["groups"]["npm-cache"]["deleted"] == 1


def test_group_scan_error_is_failed_not_skipped(box, monkeypatch):
    # Red if: a scan error is recorded as "skipped" and the controller takes the machine as fine
    monkeypatch.setitem(N.PLANNERS, "npx-cache", lambda *a: (_ for _ in ()).throw(OSError("boom")))
    assert "boom" in box.operate()["groups"]["npx-cache"]["failed"][0]


def test_payload_rejects_nan():
    # Red if: NaN passes the lower-bound check and every retention comparison breaks
    good = {"op": "plan", "groups": ["node-gyp"], "min_age_days": 2, "cache_days": 30, "npm_min_bytes": 10 ** 9}
    with pytest.raises(ValueError):
        N.check_payload({**good, "cache_days": float("nan")})


def test_script_error_on_optional_host_reported_now(tmp_path):
    # Red if: a broken script on the laptop is taken as "not connected" and silent for 14 days
    f = Fake(tmp_path, conf(S.Host("mac", "macbook", ("npx-cache",), optional=True)))
    f.plan_error = {"mac": "swclean.py:KeyError: 'x'"}
    env, _ = f.go()
    assert env.rows[0]["problem"]["kind"] == "script" and len(f.pushed) == 1


def test_alternating_problems_not_repeated(tmp_path):
    # Red if: only the last problem per machine is remembered, so two alternating ones push forever
    f = Fake(tmp_path, conf(S.Host("rusty", "rusty", ("npx-cache",))))
    for _ in range(2):
        f.plan_error, f.apply_error = {"rusty": "failed (rc=255)"}, None
        f.go()
        f.plan_error, f.apply_error = {}, "dropped"
        f.go()
    assert len(f.pushed) == 2


def test_failed_group_reported_but_others_cleaned(tmp_path):
    # Red if: one unjudgeable group stops the whole machine; or it's silent
    f = Fake(tmp_path, conf())
    bad = {"count": 0, "bytes": 0, "names": [], "kept": [], "skipped": [], "failed": ["cannot read x"]}
    f.apply_reply = reply(freed=1, errors=[])
    f.apply_reply["groups"]["node-versions"] = bad
    env, _ = f.go()
    assert ("friday", "apply") in f.calls and env.rows[0]["problem"]["kind"] == "groups"
    assert len(f.pushed) == 1 and "cannot read x" in f.pushed[0][1]


def test_incomplete_release_does_not_take_rollback_slot(box):
    # Red if: a half-installed empty dir takes the rollback slot and the real rollback version is deleted
    for v in ("0.1.0", "0.2.0", "0.4.0"):
        box.dir(f".codex/packages/standalone/releases/{v}", files=("bin/codex",))
    box.dir(".codex/packages/standalone/releases/0.3.0", files=("junk",))
    box.link(".codex/packages/standalone/current", box.home / ".codex/packages/standalone/releases/0.4.0")
    out = box.operate()
    assert why(out, "codex-releases", "0.2.0") == "previous version kept for rollback"
    assert names(out, "codex-releases") == ["0.1.0", "0.3.0"]


@pytest.mark.parametrize("line", ["nvm use --lts=hydrogen", "nvm exec --silent --lts=hydrogen node x.js"])
def test_nvm_use_lts_flag_pins(box, line):
    # Red if: the --lts=codename form is not recognized and that version is deleted
    node_box(box, "v18.20.0", "v20.0.0", "v21.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    box.file(".nvm/alias/lts/hydrogen", "v18.20.8\n")
    box.file("services/x/run.sh", line + "\n")
    assert names(box.operate(), "node-versions") == ["v20.0.0", "v21.0.0"]


def test_pin_added_after_listing_is_honoured(box):
    # Red if: before deleting node only processes / symlinks are rechecked, not a newly written .nvmrc
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")

    def on_ps(n):
        if n == 2:                             # 2nd read of the live state = whole-group re-judging before delete
            box.file("code/a/.nvmrc", "20\n")
    box.on_ps = on_ps
    out = box.operate("apply")
    assert (box.home / ".nvm/versions/node/v20.0.0").exists()
    assert why(out, "node-versions", "v20.0.0").startswith("recheck before delete")


def test_gyp_dir_with_v_prefix_rechecked(box, monkeypatch):
    # Red if: a header dir named with v is compared as vv20 in the recheck and never matches
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    box.dir(".cache/node-gyp/v20.0.0")
    real = N.remove
    monkeypatch.setattr(N, "remove", lambda item: "cannot delete" if "versions/node/v20" in item["path"] else real(item))
    box.operate("apply")
    assert (box.home / ".cache/node-gyp/v20.0.0").exists()


def test_unreadable_project_dir_blocks_yarn(box):
    # Red if: a project dir can't be entered and the cache is deleted as "no yarn.lock needs it"
    box.dir(f".cache/yarn/v6/npm-old-1.0.0-{'b' * 40}-integrity")
    locked = box.dir("code/secret", files=("yarn.lock",))
    locked.chmod(0)
    try:
        out = box.operate("apply")
    finally:
        locked.chmod(0o755)
    assert out["groups"]["yarn-cache"]["count"] == 0 and "cannot enter" in out["groups"]["yarn-cache"]["failed"][0]


def test_blind_during_delete_is_an_error(box):
    # Red if: the live state is lost mid-delete and recorded as "kept", counting the round as success
    box.dir(".npm/_npx/old")

    def on_ps(n):
        if n == 2:
            box.lsof_blind = True
    box.on_ps = on_ps
    out = box.operate("apply")
    assert out["errors"] and (box.home / ".npm/_npx/old").exists()


def test_bundle_link_removed_relative_to_pinned_dir(box, tmp_path, monkeypatch):
    # Red if: after the version root is swapped for a symlink, unlinking by absolute path deletes a same-named file outside
    base = box.home / "v"
    body = box.dir("v/bundles/b")
    link = box.link("v/1.0.0", body)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "1.0.0").symlink_to(tmp_path)
    real = N._empty

    def swap(fd, back):
        real(fd, back)
        base.rename(box.home / "moved")
        base.symlink_to(outside)
    monkeypatch.setattr(N, "_empty", swap)
    assert N.remove({"name": "1.0.0", "path": str(body), "link": str(link), "root": str(base), "bytes": 0,
                     "ident": N.identity(body), "changed": N.measure(str(body))[2]}) == ""
    assert os.path.islink(outside / "1.0.0") and not os.path.lexists(box.home / "moved/1.0.0")


def test_report_survives_crash_between_push_and_save(tmp_path):
    # Red if: pushed before recorded, so dying in between pushes again under a new request_id
    f = Fake(tmp_path, conf(S.Host("rusty", "rusty", ("npx-cache",))))
    f.plan_error = {"rusty": "failed (rc=255)"}

    def crash(title, body, category, rid):
        f.pushed.append((title, body, category, rid))
        raise KeyboardInterrupt
    env = S.Env(f.conf, S.Store(tmp_path / "st"), f.remote, execute=True, report=True, push=crash,
                now=lambda: f.clock[0])
    with pytest.raises(BaseException):
        S.run_round(env)
    f.clock[0] += 3600
    f.go()
    assert len(f.pushed) == 2 and f.pushed[0] == f.pushed[1]


# ------------------------------------------------------------ deletion criteria follow-ups

def test_same_disk_bind_mount_is_not_removed(box, tmp_path, monkeypatch):
    # Red if: only ismount is used (misses a same-disk bind mount on Linux) and rmtree deletes into the mount source
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    inner = box.dir(".nvm/versions/node/v20.0.0/lib/bound dir")
    os.utime(box.home / ".nvm/versions/node/v20.0.0", (OLD, OLD))
    info = tmp_path / "mountinfo"
    info.write_text("22 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
                    "99 22 8:1 /srv/data %s rw - ext4 /dev/sda1 rw\n" % str(inner).replace(" ", "\\040"))
    monkeypatch.setattr(N, "MOUNTINFO", str(info))
    out = box.operate("apply")
    assert (inner / "f").exists() and (box.home / ".nvm/versions/node/v20.0.0/bin/node").exists()
    assert "mount point" in out["errors"][0]


def test_unreadable_mount_table_deletes_no_directory(box, tmp_path, monkeypatch):
    # Red if: an unreadable mount table counts as no mount points
    box.dir(".npm/_npx/old")
    monkeypatch.setattr(N, "MOUNTINFO", str(tmp_path))          # a dir: reading it raises IsADirectoryError
    out = box.operate("apply")
    assert (box.home / ".npm/_npx/old/f").exists() and out["errors"]


@pytest.mark.parametrize("shape", ["filelink", "dirlink", "dotdot"])
def test_link_chain_through_old_version_keeps_it(box, shape):
    # Red if: only the final realpath is recorded, so a middle link in an old version is deleted and the entry point breaks
    node_box(box, "v18.0.0", "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    old = box.home / ".nvm/versions/node/v18.0.0"
    tool = box.file("opt/tool/run")
    if shape == "filelink":
        (old / "hop").symlink_to(tool)
        entry = old / "hop"
    elif shape == "dirlink":
        (old / "hopdir").symlink_to(tool.parent)
        entry = old / "hopdir" / "run"
    else:
        entry = old / "bin" / ".." / ".." / ".." / ".." / ".." / "opt/tool/run"
    for p in (old / "bin", old):
        os.utime(p, (OLD, OLD))
    box.link("bin/tool", entry)
    assert (box.home / "bin/tool").exists()
    out = box.operate("apply")
    assert (box.home / "bin/tool").exists() and old.exists() and not out["errors"]
    assert why(out, "node-versions", "v18.0.0").startswith("symlink ")


def test_same_name_replaced_with_old_mtime_is_not_deleted(box):
    # Red if: only path and mtime are compared before delete, so a same-named dir the installer swapped in (old archive timestamps) is deleted
    old = box.dir(".npm/_npx/old")

    def on_ps(n):
        if n == 2:
            old.rename(box.home / "moved-away")
            box.dir(".npm/_npx/old", files=("new",))
    box.on_ps = on_ps
    out = box.operate("apply")
    assert (old / "new").exists() and out["groups"]["npx-cache"]["deleted"] == 0 and not out["errors"]
    assert why(out, "npx-cache", "old").startswith("recheck before delete")


def test_rewritten_inside_with_old_mtime_is_not_deleted(box):
    # Red if: only mtime is compared and an in-place unpack (old timestamps) deep inside a candidate goes unseen
    old = box.dir(".npm/_npx/old", files=("a/b",))

    def on_ps(n):
        if n == 2:
            (old / "a/b").write_text("new")
            os.utime(old / "a/b", (OLD, OLD))
    box.on_ps = on_ps
    box.operate("apply")
    assert (old / "a/b").read_text() == "new"


@pytest.mark.parametrize("kind", ["dir", "file"])
def test_remove_checks_identity_at_the_last_moment(box, kind):
    # Red if: remove doesn't check the inode and deletes a same-named entry swapped in after listing
    root = box.dir("cache/root", files=())
    make = box.dir if kind == "dir" else box.file
    path = make("cache/root/a")
    item = {"name": "a", "path": str(path), "link": None, "root": str(root), "bytes": 0, "ident": N.identity(path), "changed": N.measure(str(path))[2]}
    path.rename(root / "gone")
    make("cache/root/a")
    assert "replaced since listing" in N.remove(item) and path.exists()


def test_swap_while_emptying_leaves_newcomer(box, monkeypatch):
    # Red if: rmtree by path name also deletes a same-named new dir swapped in during deletion
    root = box.dir("cache/root", files=())
    path = box.dir("cache/root/a", files=("sub/f",))
    item = {"name": "a", "path": str(path), "link": None, "root": str(root), "bytes": 0, "ident": N.identity(path), "changed": N.measure(str(path))[2]}
    real = N.shutil.rmtree

    def swap(name, *a, **kw):
        path.rename(root / "moved")
        box.dir("cache/root/a", files=("sub/new",))
        real(name, *a, **kw)
    monkeypatch.setattr(N.shutil, "rmtree", swap)
    assert "was swapped during deletion" in N.remove(item)
    assert (path / "sub/new").exists() and not (root / "moved/sub").exists()


@pytest.mark.parametrize("line", ["npm exec @playwright/mcp", "npx cowsay", "/x/bin/node /x/bin/npm-cli.js x foo",
                                  "npm --yes exec foo"])
def test_young_npm_exec_blocks_npm_and_npx(box, line):
    # Red if: a just-started npm exec / npx (still installing) doesn't count and the cache is deleted from under it
    box.dir(".npm/_npx/old")
    box.dir(".npm/_cacache", size=1000)
    box.young = [line]
    out = box.operate("apply", npm_min_bytes=1)
    for group in ("npm-cache", "npx-cache"):
        assert out["groups"][group]["count"] == 0 and "installing packages" in out["groups"][group]["skipped"][0]
    assert (box.home / ".npm/_npx/old").exists() and (box.home / ".npm/_cacache").exists()


def test_long_running_exec_and_prompt_text_do_not_block(box):
    # Red if: a long-running MCP (started by npm exec) or a process whose prompt mentions npx blocks cache cleanup forever
    box.dir(".npm/_npx/old")
    box.ps = "npm exec @playwright/mcp --headless\n"
    box.young = ["claude -p fix the npx and npm exec check"]
    assert names(box.operate("apply"), "npx-cache") == ["old"]


@pytest.mark.parametrize("shell", [False, True])
def test_young_exec_that_already_launched_does_not_block(box, shell):
    # Red if: MCPs an agent session just launched (program already running) block npm / npx cache cleanup every day
    box.dir(".npm/_npx/old")
    box.young = ["npm exec @playwright/mcp@latest"]
    run = "node /h/.npm/_npx/abc/node_modules/.bin/playwright-mcp"
    box.kids = ["200 0 100 00:50 sh -c playwright-mcp", "201 0 200 00:50 " + run] if shell else ["200 0 100 00:50 " + run]
    assert names(box.operate("apply"), "npx-cache") == ["old"]


def test_young_exec_running_install_scripts_still_blocks(box):
    # Red if: any child process means install done (install scripts are children too)
    box.dir(".npm/_npx/old")
    box.young = ["npm exec something"]
    box.kids = ["200 0 100 00:50 sh -c node install.js", "201 0 200 00:50 node install.js"]
    assert box.operate("apply")["groups"]["npx-cache"]["count"] == 0
    assert (box.home / ".npm/_npx/old").exists()


@pytest.mark.parametrize("rows", [
    ["300 0 0 00:05 npm exec x", "301 0 300 00:03 node /h/_npx/a/node_modules/.bin/node-gyp-build"],
    ["300 0 0 20:00 npm exec x"]], ids=["script-just-started", "slow-install"])
def test_exec_still_installing_blocks(box, rows):
    # Red if: a just-started .bin child of an install script counts as done; 20 minutes with no program counts as a long-running service
    box.dir(".npm/_npx/old")
    box.kids = rows
    assert box.operate("apply")["groups"]["npx-cache"]["count"] == 0
    assert (box.home / ".npm/_npx/old").exists()


@pytest.mark.parametrize("name", ["a", "_cacache"])
def test_swap_right_before_claim_keeps_newcomer(box, monkeypatch, name):
    # Red if: delete / rename by name after the identity check removes a swapped-in file / moves a swapped-in cache dir
    root = box.dir("cache/root", files=())
    make = box.dir if name == "_cacache" else box.file
    path = make(f"cache/root/{name}")
    item = {"name": name, "path": str(path), "link": None, "root": str(root), "bytes": 0, "ident": N.identity(path), "changed": N.measure(str(path))[2]}
    real = os.rename

    def swap(src, dst):
        monkeypatch.setattr(os, "rename", real)
        real(src, "elsewhere")
        make(f"cache/root/{name}")
        real(src, dst)
    monkeypatch.setattr(os, "rename", swap)
    assert "replaced since listing" in N.remove(item)
    assert sorted(os.listdir(root)) == sorted([name, "elsewhere"])


def test_file_replaced_by_the_time_of_type_check_is_kept(box, monkeypatch):
    # Red if: identity and type are read separately and a dir turned into a file in between is deleted as a file
    root = box.dir("cache/root", files=())
    path = box.dir("cache/root/a")
    item = {"name": "a", "path": str(path), "link": None, "root": str(root), "bytes": 0, "ident": N.identity(path), "changed": N.measure(str(path))[2]}
    real = os.lstat
    seen = []

    def swap(p, *a, **kw):
        st = real(p, *a, **kw)
        if p == "a":
            seen.append(p)
            if len(seen) == 2:                 # 1st is islink, 2nd reads identity; swap right after
                path.rename(root / "moved")
                box.file("cache/root/a", "new")
        return st
    monkeypatch.setattr(os, "lstat", swap)
    assert N.remove(item)
    monkeypatch.setattr(os, "lstat", real)
    assert path.read_text() == "new"


def cache_item(box, name, make):
    root = box.dir("cache/root", files=())
    path = make(f"cache/root/{name}")
    return root, path, {"name": name, "path": str(path), "link": None, "root": str(root), "bytes": 0,
                        "ident": N.identity(path), "changed": N.measure(str(path))[2]}


def test_putting_back_never_overwrites(box, monkeypatch):
    # Red if: what was moved isn't the original, the name has a new file, and moving back overwrites it
    root, path, item = cache_item(box, "a", box.file)
    real_rename, real_lstat = os.rename, os.lstat

    def swap(src, dst):
        monkeypatch.setattr(os, "rename", real_rename)
        real_rename(src, "elsewhere")
        box.file("cache/root/a", "second")
        real_rename(src, dst)
        box.file("cache/root/a", "third")
        exists = os.path.lexists             # simulate "name free when checked, created afterwards": the check gets a stale answer
        monkeypatch.setattr(os.path, "lexists", lambda p: p != "a" and exists(p))
    monkeypatch.setattr(os, "rename", swap)
    assert "replaced since listing" in N.remove(item)
    assert path.read_text() == "third"
    assert "second" in [real_lstat(p) and p.read_text() for p in root.iterdir()]


def test_unrestorable_newcomer_is_not_next_rounds_leftover(box, monkeypatch):
    # Red if: someone else's cache that can't be put back keeps a _cacache.swclean- name and is deleted next round past the threshold
    box.dir(".npm/_cacache", size=1000)
    root = box.home / ".npm"
    path = root / "_cacache"
    item = {"name": "_cacache", "path": str(path), "link": None, "root": str(root), "bytes": 0,
            "ident": N.identity(path), "changed": N.measure(str(path))[2]}
    real = os.rename

    def swap(src, dst):
        monkeypatch.setattr(os, "rename", real)
        real(src, root / "elsewhere")
        box.dir(".npm/_cacache", files=("newcomer",))
        real(src, dst)
        box.dir(".npm/_cacache", files=("third",))
    monkeypatch.setattr(os, "rename", swap)
    assert "kept as" in N.remove(item)
    assert not [n for n in box.operate()["groups"]["npm-cache"]["names"] if n != "elsewhere"]
    assert any((p / "newcomer").exists() for p in root.iterdir())


def test_written_deeper_during_the_mount_scan_is_kept(box, monkeypatch):
    # Red if: only the candidate dir's own ctime is compared, so writes into subdirs during the mount scan are wiped
    _, path, item = cache_item(box, "a", lambda rel: box.dir(rel, files=("sub/f",)))

    def busy(top):
        (path / "sub/new").write_text("x")
        return ""
    monkeypatch.setattr(N, "mounted", busy)
    assert "changed inside" in N.remove(item) and (path / "sub/new").exists()


def test_process_path_through_a_moved_dir_still_protects(box):
    # Red if: symlinks aren't resolved when the raw path doesn't resolve (middle dir moved), missing a version a process holds
    node_box(box, "v18.0.0", "v20.0.0", "v22.0.0", current="v22.0.0")
    box.file("alias/bin", "x").unlink()
    box.link("alias/bin", box.home / ".nvm/versions/node/v18.0.0/bin")
    box.ps = f"{box.home}/alias/gone/../bin/node x\n"
    assert why(box.operate(), "node-versions", "v18.0.0") == "a process is using it"


def test_long_file_name_still_removed(box):
    # Red if: the temp name carries the original, so a cache near the name length limit is never cleared
    root, path, item = cache_item(box, "n" * 250, box.file)
    assert N.remove(item) == "" and not path.exists() and os.listdir(root) == []


def test_written_into_after_the_first_check_is_kept(box, monkeypatch):
    # Red if: the installer writes into the candidate during the mount check and only the inode is compared after open
    _, path, item = cache_item(box, "a", box.dir)

    def busy(top):
        (path / "new").write_text("x")
        return ""
    monkeypatch.setattr(N, "mounted", busy)
    assert "replaced since listing" in N.remove(item) and (path / "new").exists() and (path / "f").exists()


def test_moved_away_before_emptying_is_not_emptied(box, monkeypatch):
    # Red if: the dir is moved out of the cache root after open and the moved one is still emptied by fd
    _, path, item = cache_item(box, "a", box.dir)
    real = os.fstat

    def move(fd):
        st = real(fd)
        monkeypatch.setattr(os, "fstat", real)
        path.rename(box.home / "kept-elsewhere")
        return st
    monkeypatch.setattr(os, "fstat", move)
    assert N.remove(item) and (box.home / "kept-elsewhere/f").exists()


def test_process_path_with_dotdot_keeps_what_it_passes_through(box):
    # Red if: normpath before resolving misses a process path that passes through an old version
    node_box(box, "v18.0.0", "v20.0.0", "v22.0.0", current="v22.0.0")
    box.file("opt/tool/run")
    box.ps = f"{box.home}/.nvm/versions/node/v18.0.0/bin/../../../../../opt/tool/run x\n"
    assert why(box.operate(), "node-versions", "v18.0.0") == "a process is using it"


def test_link_vanishing_mid_resolve_does_not_abort(box, monkeypatch):
    # Red if: a symlink vanishing between islink and readlink raises and kills the whole inventory
    link = box.link("bin/x", box.home / "y")

    def gone(p):
        raise FileNotFoundError(p)
    monkeypatch.setattr(os, "readlink", gone)
    assert N.walk_links(str(link))[-1] == str(link)


def test_child_vanishing_while_emptying_finishes_the_rest(box, monkeypatch):
    # Red if: someone deleting one file mid-empty aborts, leaving a half-deleted cache
    root = box.dir("cache/root", files=())
    path = box.dir("cache/root/a", files=("sub/f", "sub/g", "h"))
    item = {"name": "a", "path": str(path), "link": None, "root": str(root), "bytes": 0, "ident": N.identity(path), "changed": N.measure(str(path))[2]}
    real = N.shutil.rmtree

    def vanish(n, *a, **kw):
        monkeypatch.setattr(N.shutil, "rmtree", real)
        os.unlink(os.path.join(n, "f"))
        raise FileNotFoundError(n)
    monkeypatch.setattr(N.shutil, "rmtree", vanish)
    assert N.remove(item) == "" and not path.exists()


def test_exec_started_after_listing_stops_deletion(box):
    # Red if: installing processes are only checked at listing
    box.dir(".npm/_npx/old")

    def on_ps(n):
        if n == 2:
            box.young = ["npm exec cowsay"]
    box.on_ps = on_ps
    box.operate("apply")
    assert (box.home / ".npm/_npx/old").exists()


@pytest.mark.parametrize("text,want", [("02:34", 154), ("01:02:03", 3723), ("3-00:00:01", 259201), ("?", 0)])
def test_etime(text, want):
    # Red if: ps elapsed time is parsed wrong, swapping long and short processes (unrecognized = just started)
    assert N.etime_s(text) == want


@pytest.mark.parametrize("change", ["rewritten", "added", "unreadable"])
def test_yarn_lock_reread_before_delete(box, change):
    # Red if: yarn.lock is read only at inventory, so cache needed after a branch switch / new lock file is deleted
    sha = "b" * 40
    entry = box.dir(f".cache/yarn/v6/npm-old-1.0.0-{sha}-integrity")
    lock = box.file("code/app/yarn.lock", "")
    line = f'  resolved "https://r/old/-/old-1.0.0.tgz#{sha}"\n'

    def on_ps(n):
        if n != 2:
            return
        if change == "rewritten":
            lock.write_text(line)
        elif change == "added":
            box.file("code/other/yarn.lock", line)
        else:
            lock.chmod(0)
    box.on_ps = on_ps
    out = box.operate("apply")
    assert entry.exists()
    assert out["errors"] if change == "unreadable" else why(out, "yarn-cache", entry.name).startswith("recheck before delete")


def test_yarn_known_lock_rechecked_between_items(box, monkeypatch):
    # Red if: the group is re-read only once at the start and a lock file changed mid-delete isn't seen
    a, b = "a" * 40, "b" * 40
    for name, sha in (("a", a), ("b", b)):
        box.dir(f".cache/yarn/v6/npm-{name}-1.0.0-{sha}-integrity")
    lock = box.file("code/app/yarn.lock", "")
    real = N.remove

    def remove(item):
        lock.write_text(f'  resolved "https://r/b/-/b-1.0.0.tgz#{b}"\n')
        return real(item)
    monkeypatch.setattr(N, "remove", remove)
    out = box.operate("apply")
    assert out["groups"]["yarn-cache"]["deleted"] == 1
    assert (box.home / f".cache/yarn/v6/npm-b-1.0.0-{b}-integrity").exists()


@pytest.mark.parametrize("alias", [{"default": "lts/hydrogen"}, {"default": "mine", "mine": "lts/hydrogen"},
                                   {"default": "18.20.0"}])
def test_default_alias_without_link_is_exact(box, alias):
    # Red if: without ~/.local/bin/node an lts alias is taken as the highest major in use, deleting the previous of the real default
    for v in ("v18.18.0", "v18.19.0", "v18.20.0", "v18.20.8"):
        box.dir(f".nvm/versions/node/{v}", files=("bin/node",))
    for name, text in alias.items():
        box.file(f".nvm/alias/{name}", text + "\n")
    box.file(".nvm/alias/lts/hydrogen", "v18.20.0\n")
    out = box.operate()
    assert why(out, "node-versions", "v18.20.0") == "in use now"
    assert why(out, "node-versions", "v18.19.0") == "previous version kept for rollback"
    # an alias of an alias whose pin can't be resolved -> keep all (rather not delete)
    assert names(out, "node-versions") == ([] if "mine" in alias else ["v18.18.0"])


@pytest.mark.parametrize("default",["lts/hydrogen", "system", ""])
def test_default_alias_unresolvable_keeps_all(box, default):
    # Red if: the alias version isn't installed / recognized and the highest version is used as in use
    for v in ("v18.18.0", "v18.19.0", "v18.20.8"):
        box.dir(f".nvm/versions/node/{v}", files=("bin/node",))
    box.file(".nvm/alias/default", default + "\n")
    box.file(".nvm/alias/lts/hydrogen", "v18.20.0\n")
    assert box.operate()["groups"]["node-versions"]["count"] == 0


@pytest.mark.parametrize("group,rel", [("npx-cache", ".npm/_npx/old"), ("npm-cache", ".npm/_cacache"),
                                       ("node-gyp", ".cache/node-gyp/18.0.0")])
def test_unmeasurable_entry_is_failed_and_kept(box, group, rel):
    # Red if: read errors during sizing are swallowed, so a tree with incomplete mtimes is judged stale and fails halfway
    node_box(box, "v22.0.0", current="v22.0.0")
    locked = box.dir(rel, files=("sub/f",)) / "sub"
    box.dir(".npm/_npx/other")
    locked.chmod(0)
    try:
        out = box.operate("apply", npm_min_bytes=1)
    finally:
        locked.chmod(0o755)
    assert (box.home / rel / "sub/f").exists() and "unreadable" in out["groups"][group]["failed"][0]
    assert not out["errors"]
    assert not (box.home / ".npm/_npx/other").exists()          # other entries of the group and other groups are still cleaned


@pytest.mark.parametrize("name", [".nvmrc", ".node-version", "yarn.lock"])
@pytest.mark.parametrize("via", ["fifo", "link"])
def test_fifo_pin_files_do_not_hang(box, name, via):
    # Red if: a pipe is opened directly, hanging until the remote timeout and taking every group on the machine with it
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    (box.home / "code").mkdir()
    pipe = box.home / "code" / (name if via == "fifo" else "pipe")
    os.mkfifo(pipe)
    if via == "link":
        (box.home / "code" / name).symlink_to(pipe)

    def hung(*_):
        raise AssertionError("stuck opening a pipe")
    before = signal.signal(signal.SIGALRM, hung)
    signal.alarm(5)
    try:
        out = box.operate()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)
    assert names(out, "node-versions") == ["v20.0.0"] and not out["groups"]["yarn-cache"]["failed"]


# ------------------------------------------------------------ old Playwright browsers

G = "playwright-browsers"
CACHE = "Library/Caches/ms-playwright"


def browser(box, rev, name="chromium", *, root=CACHE, complete=True, mtime=OLD):
    d = box.dir(f"{root}/{name}-{rev}", files=("chrome",), mtime=mtime)
    if complete:
        (d / "INSTALLATION_COMPLETE").write_bytes(b"")
        os.utime(d, (mtime, mtime))
    return d


def package(box, rel, browsers, *, version="1.60.0", link=True, root=CACHE):
    """A playwright package dir (rel is relative to home); browsers = {name: revision or (revision, {platform: number})}."""
    rows = []
    for name, rev in browsers.items():
        rev, over = rev if isinstance(rev, tuple) else (rev, {})
        rows.append({"name": name, "revision": str(rev), "revisionOverrides": over})
    pkg = box.home / rel
    box.file(f"{rel}/browsers.json", json.dumps({"browsers": rows}))
    box.file(f"{rel}/package.json", json.dumps({"version": version}))
    if link:
        box.file(f"{root}/.links/{abs(hash(rel)):x}", str(pkg))
    return pkg


def test_wanted_previous_newer_kept_older_deleted(box):
    # Red if: any of "a live package needs it" / "previous" / "newer than in use" is removed
    for rev in (1100, 1150, 1200, 1208, 1248, 1255, 1300):
        browser(box, rev)
    package(box, "a/node_modules/playwright-core", {"chromium": 1208})
    package(box, "b/node_modules/playwright-core", {"chromium": 1255})
    out = box.operate()
    assert names(out, G) == ["chromium-1100", "chromium-1150", "chromium-1200"]
    assert "needs it" in why(out, G, "chromium-1208")
    assert why(out, G, "chromium-1248") == "previous version kept for rollback"
    assert why(out, G, "chromium-1255") == "in use now"
    assert "newer" in why(out, G, "chromium-1300")


def test_names_are_judged_apart_and_special_platform_dirs_match(box):
    # Red if: browser names are not judged separately / headless and `_<platform>_special` dirs or revisionOverrides not recognized
    for rev in (10, 11, 12):
        browser(box, rev, "chromium_headless_shell")
    for rev in (2000, 2100, 2251):
        browser(box, rev, "webkit_mac14_arm64_special")
    browser(box, 1011, "ffmpeg")
    package(box, "a/node_modules/playwright-core",
            {"chromium-headless-shell": 12, "webkit": (2388, {"mac14-arm64": "2251"}), "ffmpeg": 1011})
    out = box.operate()
    assert names(out, G) == ["chromium_headless_shell-10", "webkit_mac14_arm64_special-2000"]
    assert why(out, G, "webkit_mac14_arm64_special-2100") == "previous version kept for rollback"      # generic 2388 isn't installed, not used as the base
    assert why(out, G, "webkit_mac14_arm64_special-2251") == "in use now"


def test_half_installed_does_not_take_rollback_slot(box):
    # Red if: previous is picked by number only and a half-installed one displaces the real rollback
    browser(box, 1)
    browser(box, 2)
    browser(box, 3, complete=False)
    browser(box, 4)
    package(box, "a/node_modules/playwright-core", {"chromium": 4})
    out = box.operate()
    assert names(out, G) == ["chromium-1", "chromium-3"]
    assert why(out, G, "chromium-2") == "previous version kept for rollback"


@pytest.mark.parametrize("how", ["lsof", "ps", "fresh"])
def test_occupied_or_fresh_kept(box, how):
    # Red if: only one kind of holder is checked / freshly installed ones are deleted
    old = browser(box, 1, mtime=NOW if how == "fresh" else OLD)
    browser(box, 2)
    browser(box, 3)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    if how == "lsof":
        box.open = [str(old / "chrome")]
    elif how == "ps":
        box.ps += f"{old}/chrome --headless\n"
    assert names(box.operate(), G) == []


@pytest.mark.parametrize("case", ["no-links", "dead-only", "no-declaring-package"])
def test_nobody_declares_it_keeps_all(box, case):
    # Red if: with no live package declaring, old versions are deleted as unwanted
    browser(box, 1)
    browser(box, 2)
    browser(box, 3, "firefox")
    if case == "dead-only":
        box.file(f"{CACHE}/.links/dead", str(box.home / "gone/node_modules/playwright-core"))
    if case == "no-declaring-package":
        package(box, "a/node_modules/playwright-core", {"firefox": 3})
    out = box.operate()
    assert names(out, G) == []
    assert "can't tell" in why(out, G, "chromium-1") and out["groups"][G]["failed"] == []


@pytest.mark.parametrize("broken", ["no-browsers-json", "bad-json", "bad-shape", "relative-link", "links-not-dir"])
def test_unreadable_live_package_keeps_all_and_reports(box, broken):
    # Red if: an unreadable package counts as a dead link / as needing nothing
    browser(box, 1)
    browser(box, 2)
    browser(box, 3)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    if broken == "links-not-dir":
        shutil.rmtree(box.home / CACHE / ".links")
        box.file(f"{CACHE}/.links", "x")
    else:
        pkg = package(box, "b/node_modules/playwright-core", {"chromium": 1})
        if broken == "no-browsers-json":
            (pkg / "browsers.json").unlink()
        elif broken == "bad-json":
            (pkg / "browsers.json").write_text("{")
        elif broken == "bad-shape":
            (pkg / "browsers.json").write_text('{"browsers":[{"name":"chromium"}]}')
        else:
            box.file(f"{CACHE}/.links/rel", "a/node_modules/playwright-core")
    out = box.operate()
    assert names(out, G) == [] and out["groups"][G]["failed"]


def test_package_on_unmounted_disk_is_not_dead(box, monkeypatch):
    # Red if: packages on an unmounted external disk count as deleted
    browser(box, 1)
    browser(box, 2)
    browser(box, 3)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    box.file(f"{CACHE}/.links/ext", "/Volumes/nope-disk/proj/node_modules/playwright-core")
    out = box.operate()
    assert names(out, G) == [] and "not mounted" in out["groups"][G]["skipped"][0]
    monkeypatch.setattr(N.os.path, "ismount", lambda p: p == "/Volumes/nope-disk")   # disk present, package deleted = dead link
    assert names(box.operate(), G) == ["chromium-1"]


@pytest.mark.parametrize("lock, text", [
    ("package-lock.json", '{"packages":{"node_modules/playwright-core":{"version":"1.40.0"}}}'),
    ("package-lock.json", '{"dependencies":{"playwright":{"version":"1.40.0"}}}'),
    ("yarn.lock", '"@playwright/test@^1.4":\n  version "1.40.0"\n  resolved "x"\n'),
    ("yarn.lock", '"playwright-core@npm:1.40.0":\n  version: 1.40.0\n'),
    ("pnpm-lock.yaml", "packages:\n\n  playwright-core@1.40.0:\n    resolution: {}\n"),
    ("pnpm-lock.yaml", "packages:\n\n  /playwright@1.40.0:\n    resolution: {}\n"),
    ("requirements.txt", "playwright==1.40.0  # e2e\n"),
    ("uv.lock", '[[package]]\nname = "playwright"\nversion = "1.40.0"\n'),
])
def test_pinned_version_nobody_has_installed_keeps_all(box, lock, text):
    # Red if: some lock file kind is not read / an unreadable pin is deleted anyway
    browser(box, 1)
    browser(box, 2)
    browser(box, 3)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    box.file(f"proj/{lock}", text)
    out = box.operate()
    assert names(out, G) == [] and "1.40.0" in out["groups"][G]["skipped"][0]
    assert out["groups"][G]["failed"] == []                       # normal state, no push


def test_peer_range_is_not_a_pin(box):
    # Red if: a peerDependencies range is taken as a pin and cleanup stops forever
    browser(box, 1)
    browser(box, 2)
    browser(box, 3)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    box.file("proj/pnpm-lock.yaml", "      '@playwright/test': ^1.51.1\n")
    box.file("proj/requirements.txt", "playwright>=1.40\n")
    assert names(box.operate(), G) == ["chromium-1"]


def test_pin_resolved_by_project_node_modules_keeps_its_builds(box):
    # Red if: pins rely only on .links (a project that installed deps but never ran playwright install loses its browser)
    for rev in (1, 2, 3, 4):
        browser(box, rev)
    package(box, "a/node_modules/playwright-core", {"chromium": 4}, version="1.60.0")
    package(box, "proj/node_modules/playwright-core", {"chromium": 1}, version="1.40.0", link=False)
    box.file("proj/package-lock.json", '{"packages":{"node_modules/playwright-core":{"version":"1.40.0"}}}')
    out = box.operate()
    assert names(out, G) == ["chromium-2"] and "needs it" in why(out, G, "chromium-1")


def test_python_pin_matches_dist_info_of_linked_package(box):
    # Red if: the pip version is compared with the driver's package.json version (the two numberings may differ)
    for rev in (1, 2, 3):
        browser(box, rev)
    site = "v/lib/python3.13/site-packages"
    package(box, f"{site}/playwright/driver/package", {"chromium": 3}, version="1.60.0-beta-1")
    box.dir(f"{site}/playwright-1.60.0.dist-info")
    box.file("proj/requirements.txt", "playwright==1.60.0\n")
    assert names(box.operate(), G) == ["chromium-1"]


def test_unreadable_lockfile_keeps_all(box):
    # Red if: a broken lock file counts as no pin
    browser(box, 1)
    browser(box, 2)
    browser(box, 3)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    box.file("proj/package-lock.json", "{ playwright")
    out = box.operate()
    assert names(out, G) == [] and out["groups"][G]["failed"]


@pytest.mark.parametrize("busy", ["node /x/playwright/driver/package/cli.js install chromium",
                                  "npx playwright@1.50 install", "pip install -U playwright", "dirlock"])
def test_install_in_progress_skips_group(box, busy):
    # Red if: deletes while a browser install / package swap is halfway
    browser(box, 1)
    browser(box, 2)
    browser(box, 3)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    if busy == "dirlock":
        box.dir(f"{CACHE}/__dirlock", files=(), mtime=time.time())
    else:
        box.ps += busy + "\n"
    out = box.operate()
    assert names(out, G) == [] and out["groups"][G]["skipped"]


def test_apply_deletes_and_reads_back_both_roots(box):
    # Red if: apply doesn't delete / deletes too much / doesn't read back; the linux root (.cache) isn't cleaned
    for root in (CACHE, ".cache/ms-playwright"):
        for rev in (1, 2, 3):
            browser(box, rev, root=root)
        package(box, f"{root[0]}p/node_modules/playwright-core", {"chromium": 3}, root=root)
    box.dir(f"{CACHE}/b")
    out = box.operate("apply")
    assert out["errors"] == [] and out["groups"][G]["deleted"] == 2 and out["freed"] > 0
    assert out["browsers"] == ["chromium-2", "chromium-2", "chromium-3", "chromium-3"]
    assert sorted(os.listdir(box.home / CACHE)) == [".links", "b", "chromium-2", "chromium-3"]
    assert "browser readback: chromium-2" in S.summarize([{"host": "h", "mode": "apply", "result": out}])


def test_readback_reports_kept_browser_gone(box, monkeypatch):
    # Red if: another browser vanishing during deletion isn't reported
    for rev in (1, 2, 3):
        browser(box, rev)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    real = N.remove
    monkeypatch.setattr(N, "remove", lambda item: (shutil.rmtree(box.home / CACHE / "chromium-2"), real(item))[1])
    out = box.operate("apply")
    assert any("chromium-2 is gone" in e for e in out["errors"])


def test_link_added_after_listing_is_honoured(box):
    # Red if: .links isn't re-read before delete
    for rev in (1, 2, 3):
        browser(box, rev)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    box.on_ps = lambda n: n == 2 and package(box, "new/node_modules/playwright-core", {"chromium": 1})
    out = box.operate("apply")
    assert out["groups"][G]["deleted"] == 0 and (box.home / CACHE / "chromium-1").is_dir()


def test_every_host_has_the_group():
    # Red if: a machine in config is missing this group
    conf = S.load_conf(ROOT)
    assert {h.id for h in conf.hosts if G in h.groups} == {"friday", "rusty", "server", "mac"}


@pytest.mark.parametrize("err, rel, fault", [(1, "Desktop", False), (13, "Desktop", True), (1, "proj", True)])
def test_unreadable_project_dir_keeps_all_browsers(box, monkeypatch, err, rel, fault):
    # Red if: a dir that can't be entered counts as unpinned and is deleted / mac privacy dirs over ssh push a fault every round
    browser(box, 1)
    browser(box, 2)
    browser(box, 3)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    blocked = box.dir(f"{rel}/x").parent
    real = os.scandir

    def scandir(path="."):
        if str(path) == str(blocked):
            raise OSError(err, "blocked", str(path))
        return real(path)
    monkeypatch.setattr(N.os, "scandir", scandir)
    group = box.operate()["groups"][G]
    assert group["names"] == [] and bool(group["failed"]) is fault
    assert str(blocked) in (group["failed"] + group["skipped"])[0]


def test_stale_installer_lock_is_reported_not_stolen(box):
    # Red if: someone's old lock is stolen (the installer may be taking it over) / a dead lock stops cleanup silently forever
    for rev in (1, 2, 3):
        browser(box, rev)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    lock = box.dir(f"{CACHE}/__dirlock", files=())
    out = box.operate("apply")
    assert out["groups"][G]["deleted"] == 0 and "dead lock" in out["groups"][G]["failed"][0] and lock.is_dir()


def test_lock_keeps_beating_and_leaves_a_successors_lock(box, monkeypatch):
    # Red if: the lock expires on a long delete / the new lock someone took over is removed
    root = box.dir(f"{CACHE}/chromium-1").parent
    monkeypatch.setattr(N, "LOCK_HOLD_S", 100)
    monkeypatch.setattr(N, "LOCK_BEAT_S", 0.01)
    with N.installer_lock(str(root)) as held:
        lock = root / "__dirlock"
        os.utime(lock, (0, 0))
        deadline = time.time() + 2
        while lock.stat().st_mtime < time.time() and time.time() < deadline:
            time.sleep(0.01)
        assert held and lock.stat().st_mtime > time.time()
        with N.installer_lock(str(root)) as second:
            assert not second
        assert lock.is_dir()                              # the one that didn't get it doesn't remove someone else's
        lock.rename(root / "old")
        lock.mkdir()
    assert lock.is_dir()                                  # now someone else's lock, not removed


def test_lock_refuses_a_symlinked_root(box, tmp_path):
    # Red if: a lock is created outside a root swapped for a symlink
    out = tmp_path / "elsewhere"
    out.mkdir()
    link = box.link("c", out)
    with N.installer_lock(str(link)) as held:
        assert not held and list(out.iterdir()) == []


def test_project_switching_pin_before_delete_is_honoured(box):
    # Red if: recheck outside the lock, only .links inside it: a branch switch pinning an installed old version is deleted anyway
    for rev in (1, 2, 3):
        browser(box, rev)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    package(box, "proj/node_modules/playwright-core", {"chromium": 1}, version="1.40.0", link=False)
    lock = box.home / CACHE / "__dirlock"

    def switch(n):
        if lock.is_dir():                                 # switch branches only after we hold the lock
            box.file("proj/package-lock.json", '{"packages":{"node_modules/playwright-core":{"version":"1.40.0"}}}')
    box.on_ps = switch
    out = box.operate("apply")
    assert out["groups"][G]["deleted"] == 0 and (box.home / CACHE / "chromium-1").is_dir()


@pytest.mark.parametrize("lock, text", [
    ("package-lock.json", '{"packages":{"node_modules/pw":{"name":"playwright-core","version":"1.40.0"}}}'),
    ("package-lock.json", '{"dependencies":{"pw":{"version":"npm:playwright-core@1.40.0"}}}'),
    ("yarn.lock", '"pw@npm:playwright-core@1.40.0":\n  version "1.40.0"\n'),
])
def test_aliased_install_is_a_pin(box, lock, text):
    # Red if: packages are matched by install dir name and an aliased playwright-core is missed
    for rev in (1, 2, 3):
        browser(box, rev)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    box.file(f"proj/{lock}", text)
    out = box.operate()
    assert names(out, G) == [] and "1.40.0" in out["groups"][G]["skipped"][0]


def test_delete_holds_the_installer_lock(box, monkeypatch):
    # Red if: deletes without the installer's lock (install and delete collide)
    for rev in (1, 2, 3):
        browser(box, rev)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    lock, real, held = box.home / CACHE / "__dirlock", N.remove, []

    def remove(item):
        held.append(lock.is_dir() and lock.stat().st_mtime > time.time())
        return real(item)
    monkeypatch.setattr(N, "remove", remove)
    box.operate("apply")
    assert held == [True] and not lock.exists()                  # the recheck recognizes this lock as ours


@pytest.mark.parametrize("when", ["installer-has-lock", "installed-meanwhile"])
def test_installer_racing_the_delete_wins(box, monkeypatch, when):
    # Red if: deletes without the lock / doesn't re-judge after taking it
    for rev in (1, 2, 3):
        browser(box, rev)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    real = N.installer_lock

    def lock(root):                                      # the installer steps in between inventory and locking
        if when == "installer-has-lock":
            box.dir(f"{CACHE}/__dirlock", files=(), mtime=time.time())
        else:
            package(box, "new/node_modules/playwright-core", {"chromium": 1})
        return real(root)
    monkeypatch.setattr(N, "installer_lock", lock)
    out = box.operate("apply")
    assert out["groups"][G]["deleted"] == 0 and (box.home / CACHE / "chromium-1").is_dir()


def test_kept_after_recheck_but_vanished_is_reported(box, monkeypatch):
    # Red if: readback excludes the initial candidates, so one kept at recheck that vanishes is not reported
    for rev in (1, 2, 3):
        browser(box, rev)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    real = N.still_wanted

    def still(*a):
        real(*a)
        shutil.rmtree(box.home / CACHE / "chromium-1")
        return []
    monkeypatch.setattr(N, "still_wanted", still)
    assert any("chromium-1 is gone" in e for e in box.operate("apply")["errors"])


def test_unlistable_before_delete_skips_browsers(box, monkeypatch):
    # Red if: deletes although dirs can't be listed beforehand (no readback possible)
    for rev in (1, 2, 3):
        browser(box, rev)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    monkeypatch.setattr(N, "_browser_paths", lambda home: None)
    out = box.operate("apply")
    assert out["groups"][G]["deleted"] == 0 and any("not deleted" in e for e in out["errors"])


def test_nested_v1_lock_dependency_is_a_pin(box):
    # Red if: only top-level dependencies of a v1 lock are read
    for rev in (1, 2, 3):
        browser(box, rev)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    box.file("proj/package-lock.json",
             '{"dependencies":{"e2e":{"version":"1.0.0","dependencies":{"playwright-core":{"version":"1.40.0"}}}}}')
    out = box.operate()
    assert names(out, G) == [] and "1.40.0" in out["groups"][G]["skipped"][0]


# ------------------------------------------------------------ privacy dirs whose listing hangs

def hang_listing(monkeypatch, box, *stuck):
    """Listing a stuck dir (in a child) never returns; this process listing / opening it is the path that hangs -> fail right away."""
    tops = [str(box.home / s) for s in stuck]
    monkeypatch.setattr(N, "PROBE_S", 1)
    monkeypatch.setattr(N, "PROBE_CODE", "import sys, time\nif sys.argv[1] in %r: time.sleep(60)" % tops)

    def guard(name):
        real = getattr(os, name)

        def call(path=".", *a, **kw):
            assert not any(isinstance(path, str) and N.inside(os.path.realpath(path), t) for t in tops), \
                "%s entered hanging %s" % (name, path)
            return real(path, *a, **kw)
        monkeypatch.setattr(N.os, name, call)
    guard("scandir")
    guard("listdir")
    guard("open")


def test_hung_privacy_dir_is_judged_unreadable_and_other_groups_still_clean(box, monkeypatch):
    # Red if: walks into the hanging dir (machine times out) / deletes as unpinned / drags down unrelated groups
    claude(box, "2.1.1", "2.1.2", "2.1.3", current="2.1.3")
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    box.dir(".cache/yarn/v6/npm-a-1.0.0", files=("index.js",))
    for rev in (1, 2, 3):
        browser(box, rev)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    box.file("Desktop/p/.nvmrc", "20\n")
    header = box.dir("Library/Caches/node-gyp/18.0.0")       # maybe only the project we can't see pins it
    hang_listing(monkeypatch, box, "Desktop")
    out = box.operate("apply")
    groups = out["groups"]
    assert header.is_dir() and "Desktop" in groups["node-gyp"]["skipped"][0]
    assert groups["claude-versions"]["deleted"] == 1 and out["errors"] == []
    assert "permission dialog" in groups["node-versions"]["failed"][0] and groups["node-versions"]["count"] == 0
    assert "Desktop" in groups["yarn-cache"]["failed"][0] and groups["yarn-cache"]["count"] == 0
    assert "Desktop" in groups[G]["skipped"][0] and groups[G]["count"] == 0 and groups[G]["failed"] == []


def test_readable_privacy_dir_is_still_scanned(box):
    # Red if: privacy dirs are always skipped, ignoring pins inside even when permitted
    node_box(box, "v18.0.0", "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    box.file("Desktop/p/.nvmrc", "18\n")
    out = box.operate()
    assert names(out, "node-versions") == ["v20.0.0"] and out["groups"]["node-versions"]["failed"] == []


@pytest.mark.parametrize("rel, target", [(".zshrc", "Documents/dot/zshrc"), ("services", "Documents/svc"),
                                         ("services/x/run.sh", "Documents/run.sh")])
def test_link_into_hung_dir_is_not_followed(box, monkeypatch, rel, target):
    # Red if: shell rc / scan root / a scanned script is a symlink into a privacy dir, opening it hangs, or counts as referencing nothing
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    if rel == "services":
        box.dir(target)
    else:
        box.file(target)
    box.link(rel, box.home / target)
    hang_listing(monkeypatch, box, "Documents")
    node = box.operate()["groups"]["node-versions"]
    assert node["count"] == 0 and "can't tell" in node["failed"][0]


def test_probe_that_dies_counts_as_hung(box, monkeypatch):
    # Red if: a probe child killed before listing counts as passed and this process walks into an unprobed dir
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    box.dir("Desktop")
    monkeypatch.setattr(N, "PROBE_CODE", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)")
    node = box.operate()["groups"]["node-versions"]
    assert node["count"] == 0 and "hangs" in node["failed"][0]


def test_quickly_refused_dir_is_not_called_hung(box):
    # Red if: an immediate permission error is reported as hanging (normal for MacBook over SSH)
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    desktop = box.dir("Desktop")
    desktop.chmod(0)
    try:
        node = box.operate()["groups"]["node-versions"]
    finally:
        desktop.chmod(0o755)
    assert "PermissionError" in node["failed"][0] and "hangs" not in node["failed"][0]


def test_privacy_dir_that_is_itself_a_link_is_probed(box, monkeypatch, tmp_path):
    # Red if: the resolved target is compared with the unresolved privacy dir path, missing a shell rc that points in
    node_box(box, "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    outside = Path(os.path.realpath(tmp_path)) / "cloud"
    outside.mkdir()
    (outside / "zshrc").write_text("x")
    box.link("Documents", outside)
    box.link(".zshrc", outside / "zshrc")
    monkeypatch.setattr(N, "PROBE_S", 1)
    monkeypatch.setattr(N, "PROBE_CODE", "import time; time.sleep(60)")
    node = box.operate()["groups"]["node-versions"]
    assert node["count"] == 0 and "hangs" in node["failed"][0]


def test_link_dir_inside_hung_dir_deletes_nothing(box, monkeypatch):
    # Red if: ~/bin pointing wholly into a privacy dir is listed directly (times out), or counts as having no symlinks and deletes
    claude(box, "2.1.1", "2.1.2", "2.1.3", current="2.1.3")
    box.link("bin", box.dir("Documents/bin"))
    hang_listing(monkeypatch, box, "Documents")
    out = box.operate("apply")
    assert "symlink directory" in out["blind"] and out["groups"]["claude-versions"]["deleted"] == 0


def test_project_root_linked_into_hung_dir_is_skipped_not_a_fault(box, monkeypatch):
    # Red if: recorded under the link's own path, so the browser group reports a fault elsewhere every day
    for rev in (1, 2, 3):
        browser(box, rev)
    package(box, "a/node_modules/playwright-core", {"chromium": 3})
    box.link(".cache/devharness-team-mirror", box.dir("Documents/mirror"))
    hang_listing(monkeypatch, box, "Documents")
    group = box.operate()["groups"][G]
    assert group["failed"] == [] and "Documents" in group["skipped"][0]


def test_hung_probe_runs_once_per_dir_and_is_forgotten_next_run(box, monkeypatch):
    # Red if: every item deleted probes again (timeout times items) / after permission is granted the old result still says unreadable
    claude(box, "2.1.1", "2.1.2", "2.1.3", "2.1.4", current="2.1.4")
    node_box(box, "v18.0.0", "v20.0.0", "v22.0.0", "v24.0.0", current="v24.0.0")
    box.file("Downloads/p/.nvmrc", "18\n")
    monkeypatch.setattr(N, "PROBE_S", 1)
    monkeypatch.setattr(N, "PROBE_CODE", "import time; time.sleep(60)")
    real, probes = N.subprocess.Popen, []
    monkeypatch.setattr(N.subprocess, "Popen", lambda argv, **kw: (probes.append(argv[-1]), real(argv, **kw))[1])
    assert box.operate("apply")["groups"]["claude-versions"]["deleted"] == 2
    assert probes == [str(box.home / "Downloads")]                     # probed once however often the group is re-judged
    monkeypatch.setattr(N, "PROBE_CODE", "pass")                       # permission granted
    node = box.operate()["groups"]["node-versions"]
    assert node["names"] == ["v20.0.0"] and node["failed"] == []
