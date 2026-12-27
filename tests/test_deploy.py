# -*- coding: utf-8 -*-
"""Scheduled-job registry and crontab merge: only the marker block and registered legacy lines are touched."""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import deploy as D


@pytest.fixture(autouse=True)
def _iso_stamps(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_RUN_STAMP_DIR", str(tmp_path / "stamps"))   # _restart_pm2 writes version stamps; keep them out of the real home

ROOT = Path(__file__).resolve().parents[1]


def test_services_registry_valid_and_netsec_on_server():
    sv = {s.id: s for s in D.load_services(ROOT)}
    assert sv["netsec-monitor"].host == "server" and sv["netsec-monitor"].kind == "cron"
    assert "android-checkin-legacy" not in sv          # retired → inventory.toml [[retired]]


def test_services_toml_owner_registered_to_a_real_expert():
    # Red when: a service's owner is not registered in experts.toml, or points at a nonexistent expert
    reg = C.load(ROOT / "config")
    for sv in D.load_services(ROOT):
        assert reg.expert(sv.owner) is not None, f"{sv.id}: owner {sv.owner} is not registered"


def test_service_missing_owner_field_is_rejected(tmp_path):
    # Red when: services.toml missing owner raises a bare KeyError (unrecognizable) instead of a clear ConfigError
    root = tmp_path / "root"
    cfg = root / "config"
    cfg.mkdir(parents=True)
    for f in ("experts.toml", "capabilities.toml", "machines.toml", "actors.toml"):
        shutil.copy(ROOT / "config" / f, cfg / f)
    (cfg / "services.toml").write_text(
        '[[service]]\nid = "x"\ntitle = "t"\nhost = "server"\nkind = "manual"\nnote = "test"\n'
        'success = "none"\nsuccess_note = "test"\n')
    with pytest.raises(C.ConfigError, match="missing field owner"):
        D.load_services(root)


def test_merge_replaces_legacy_line_keeps_others():
    # Red when: after apply the sweep runs twice (legacy line not removed), or the owner's other cron lines get deleted
    sv = [s for s in D.load_services(ROOT) if s.host == "server"]
    cur = ("0 3 * * * /usr/bin/backup.sh\n"
           "*/5 * * * * /usr/bin/python3 /home/alex/Personal/Gideon/services/home_network_monitor/monitor.py --home x\n")
    new = D.merge_crontab(cur, sv, Path("/home/alex/Personal/Gideon"))
    assert "/usr/bin/backup.sh" in new
    assert new.count("monitor.py") == 1 and "# gideon:netsec-monitor" in new
    assert D.merge_crontab(new, sv, Path("/home/alex/Personal/Gideon")) == new          # idempotent


def test_merge_without_cron_services_removes_block():
    cur = f"0 1 * * * a\n{D.BEGIN}\nold\n{D.END}\n"
    assert D.merge_crontab(cur, [], ROOT) == "0 1 * * * a\n"


def test_sessions_sync_launchd_plist_on_mac():
    import plistlib
    sv = next(s for s in D.load_services(ROOT) if s.id == "sessions-sync")
    pl = plistlib.loads(D.launchd_plist(sv, Path("/Users/alex/Personal/Gideon")))
    assert pl["Label"] == "com.example.gideon.sessions-sync" and pl["StartInterval"] == 900
    assert "bin/gideon-dev sessions sync" in pl["ProgramArguments"][-1]


def test_android_checkin_runs_on_server_with_local_time_tick():
    # Red when: check-in scheduling falls back to Rusty, or cron fires by UTC weekday / hour (server timezone is UTC)
    sv = {s.id: s for s in D.load_services(ROOT)}
    for sid in ("android-checkin-gate", "android-checkin-usbwatch"):
        assert sv[sid].host == "server" and sv[sid].kind == "cron"
    assert sv["android-checkin-gate"].schedule == "H/10 * * * *"           # minute staggered by deploy
    assert sv["android-checkin-usbwatch"].schedule == "H/5 * * * *"


def test_retire_residue_is_drift_and_apply_retires_it():
    # Red when: this host has leftovers of a retired label but deploy check reports "no drift" / deploy apply doesn't bootout + move it
    from gideon.dev.inventory import Residue
    r = Residue(label="com.rusty.checkin.gate", batch="gideon-migrated-20261017", plist=Path("/x.plist"), loaded=True)
    assert not D.Plan(host="rusty", mine=[], elsewhere=[]).drift
    assert D.Plan(host="rusty", mine=[], elsewhere=[], retire=[r]).drift
    pl = D.plan("rusty", ROOT, residue=[r])                 # rusty has no registered cron; don't read the local crontab
    assert pl.retire == [r]
    calls = []
    out = D.apply(D.Plan(host="rusty", mine=[], elsewhere=[], retire=[r]), retire=lambda x: calls.append(x) or "ok")
    assert calls == [r] and out == ["ok"]


def test_plist_unchanged_but_not_loaded_is_drift(tmp_path, monkeypatch):
    # Red when: the plist content is right but it isn't loaded in launchd (not reinstalled after bootout) and deploy check still reports "no drift"
    monkeypatch.setenv("HOME", str(tmp_path))
    sv = next(s for s in D.load_services(ROOT) if s.id == "sessions-sync")
    dest = tmp_path / "Library/LaunchAgents" / f"{D.LABEL_PREFIX}sessions-sync.plist"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(D.launchd_plist(sv, ROOT))
    ok = D.plan("mac", ROOT, residue=[], loaded=lambda label: True)
    assert sv.id not in [c[0].id for c in ok.launchd_changes]
    bad = D.plan("mac", ROOT, residue=[], loaded=lambda label: label != f"{D.LABEL_PREFIX}sessions-sync")
    assert sv.id in [c[0].id for c in bad.launchd_changes] and bad.drift


def test_apply_never_bootouts_its_own_launchd_job_inline(tmp_path, monkeypatch):
    # Red when: launchd-run autosync synchronously bootouts itself during apply → launchd kills the process, bootstrap never runs,
    # and the job stays unloaded (happened in practice; that host stopped tracking main)
    monkeypatch.setenv("HOME", str(tmp_path))
    sv = next(s for s in D.load_services(ROOT) if s.id == "logship-mac")
    label = f"{D.LABEL_PREFIX}logship-mac"
    runs = []
    monkeypatch.setattr(D.subprocess, "run",
                        lambda argv, **kw: runs.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    dest = tmp_path / "LA" / f"{label}.plist"
    out = D.apply(D.Plan(host="mac", mine=[], elsewhere=[], launchd_changes=[(sv, dest, b"x")]),
                  runs_me_fn=lambda lb: lb == label)
    assert not [a for a in runs if a == ["launchctl", "bootout", f"gui/{os.getuid()}/{label}"]]
    helper = tmp_path / ".local/state/gideon/deploy/reload-logship-mac.plist"
    assert ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(helper)] in runs and "this process is that job" in out[-1]
    hp = plistlib.loads(helper.read_bytes())          # one-shot job: reload it, then unload itself; not resident
    assert hp["Label"].startswith(D.RELOAD_PREFIX) and "KeepAlive" not in hp and "StartInterval" not in hp
    sh = hp["ProgramArguments"][-1]
    assert sh.index(f"bootout gui/{os.getuid()}/{label}") < sh.index(f"bootstrap gui/{os.getuid()} '{dest}'")
    assert sh.rstrip().endswith(f"bootout gui/{os.getuid()}/{hp['Label']}")
    D.apply(D.Plan(host="mac", mine=[], elsewhere=[], launchd_changes=[(sv, dest, b"x")]),
            runs_me_fn=lambda lb: False)                             # other jobs still reload synchronously
    assert [a for a in runs if a[:2] == ["launchctl", "bootout"]]


def test_runs_me_walks_process_ancestry():
    # Red when: "is it us" is decided by XPC_SERVICE_NAME (it is "0" in an ordinary launchd agent) / ancestry is ignored
    # (autosync is launchd job → sh → bin/gideon-dev deploy apply; apply runs in a grandchild)
    tree = {500: 400, 400: 300, 300: 1}                         # 500 = apply, 300 = sh started by launchd
    assert D.runs_me("x", job_pid=lambda lb: 300, ppid=tree.get, me=500)
    assert not D.runs_me("x", job_pid=lambda lb: 999, ppid=tree.get, me=500)
    assert not D.runs_me("x", job_pid=lambda lb: None, ppid=tree.get, me=500)        # job not running


# ---------------- Code swap after pulling new code (long-running component criteria + pm2 restart readback) ----------------

def test_pm2_stale_matches_script_or_sibling_file_not_unrelated_paths():
    # Red when: only the script itself counts (missing sibling dependency files, e.g. bark-server's store.js/apns.js);
    # or too loose, counting changes in unrelated service directories
    sv = next(s for s in D.load_services(ROOT) if s.id == "bark-server")
    assert D.pm2_stale(sv, [sv.script])
    assert D.pm2_stale(sv, ["services/bark_server/src/store.js"])
    assert not D.pm2_stale(sv, ["services/ai_usage_exporter/exporter.py"])
    assert not D.pm2_stale(sv, ["README.md"])
    cron = next(s for s in D.load_services(ROOT) if s.id == "netsec-monitor")
    assert not D.pm2_stale(cron, ["services/home_network_monitor/monitor.py"])   # not pm2; not this rule's concern


def test_dispatch_code_changed_matches_package_and_entrypoints_not_docs():
    # Red when: a change somewhere under src/gideon/ is missed (the queue is coupled to the whole tree), or doc changes trigger a swap
    assert D.dispatch_code_changed(["src/gideon/dev/dispatch.py"])
    assert D.dispatch_code_changed(["src/gideon/dev/backlog.py"])     # dispatch is tightly coupled; the whole package counts
    assert D.dispatch_code_changed(["bin/gideon-dev"])
    assert not D.dispatch_code_changed(["docs/design/dispatch.md", "README.md", "services/bark_server/src/server.js"])


def test_git_changed_since_lists_relative_paths_and_tolerates_bad_sha(tmp_path):
    # Red when: paths are not repo-relative (autosync passes git diff --name-only output, which is relative);
    # or an invalid since commit raises and aborts the whole deploy apply
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    (repo / "a.txt").write_text("1\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "c1"], check=True)
    before = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                            capture_output=True, text=True, check=True).stdout.strip()
    (repo / "b.txt").write_text("2\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "c2"], check=True)
    assert D.git_changed_since(repo, before) == ["b.txt"]
    assert D.git_changed_since(repo, "f" * 40) == []


def test_restart_pm2_reads_back_online_and_new_pid(monkeypatch):
    # Red when: no readback after restart, so pid unchanged / not started still reports "success" (hard gate requires "online with a new pid")
    jlists = iter([[{"name": "bark-server", "pid": 111, "pm2_env": {"status": "online"}}],
                   [{"name": "bark-server", "pid": 222, "pm2_env": {"status": "online"}}]])
    monkeypatch.setattr(D, "_pm2_jlist", lambda **kw: next(jlists))
    monkeypatch.setattr(D.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
    sv = next(s for s in D.load_services(ROOT) if s.id == "bark-server")
    out = D._restart_pm2([(sv, "code changed")])
    assert "read back online with a new pid" in out[0] and sv.id in out[0]


@pytest.mark.parametrize(("name", "selector"), [
    ("all", "/^all$/"),
    ("42", "/^42$/"),
    ("default", "/^default$/"),
    ("a.*.json", r"/^a\x2e\x2a\x2ejson$/"),
])
@pytest.mark.parametrize("exists", [False, True])
def test_restart_pm2_deletes_only_exact_name(monkeypatch, name, selector, exists):
    # Red: passing the registered name straight to delete, or deleting by that name when no same-named process exists.
    sv = D.Service(name, "test", "gideon-ha", "server", "pm2", ecosystem="test.config.js")
    unrelated = {"name": "other", "pm_id": 42, "pid": 111, "pm2_env": {"namespace": name}}
    previous = {"name": name, "pid": 123}
    current = {"name": name, "pid": 222, "pm2_env": {"status": "online"}}
    views = iter([[unrelated, *([previous] if exists else [])], [unrelated, current]])
    monkeypatch.setattr(D, "_pm2_jlist", lambda **kw: next(views))
    monkeypatch.setattr(D, "deps_hash", lambda *args: "")
    monkeypatch.setattr(D, "repo_rev", lambda *args: "")
    calls = []
    monkeypatch.setattr(D.subprocess, "run",
                        lambda argv, **kw: calls.append(argv[1:]) or subprocess.CompletedProcess(argv, 0))
    out = D._restart_pm2([(sv, "test")])
    expected = [["delete", selector]] if exists else []
    assert calls == expected + [["start", sv.ecosystem, "--only", name, "--namespace", "default"], ["save"]]
    assert "read back online with a new pid" in out[0]


def test_restart_pm2_stops_when_delete_fails(monkeypatch):
    # Red: continuing to start after delete failed; PM2 may reinterpret an existing same-named app as a selector.
    sv = D.Service("all", "test", "gideon-ha", "server", "pm2", ecosystem="test.config.js")
    monkeypatch.setattr(D, "_pm2_jlist", lambda **kw: [{"name": sv.id, "pid": 123}])
    monkeypatch.setattr(D, "deps_hash", lambda *args: "")
    monkeypatch.setattr(D, "repo_rev", lambda *args: "")
    calls = []
    monkeypatch.setattr(D.subprocess, "run",
                        lambda argv, **kw: calls.append(argv[1:]) or subprocess.CompletedProcess(argv, 1))
    out = D._restart_pm2([(sv, "test")])
    assert calls == [["delete", "/^all$/"]]
    assert "⚠" in out[0] and "delete" in out[0]


@pytest.mark.parametrize(("namespace", "script", "include_own"), [
    ("other", "app.js", True), ("default", "other.js", True), ("other", "app.js", False),
])
def test_restart_pm2_refuses_ambiguous_exact_name(monkeypatch, namespace, script, include_own):
    # Red: deleting same-named processes that belong to different apps.
    sv = D.Service("app", "test", "gideon-ha", "server", "pm2", ecosystem="test.config.js")
    procs = [{"name": "app", "pm2_env": {"namespace": namespace, "pm_exec_path": script}}]
    if include_own:
        procs.append({"name": "app", "pm2_env": {"namespace": "default", "pm_exec_path": "app.js"}})
    monkeypatch.setattr(D, "_pm2_jlist", lambda **kw: procs)
    monkeypatch.setattr(D, "deps_hash", lambda *args: "")
    monkeypatch.setattr(D, "repo_rev", lambda *args: "")
    monkeypatch.setattr(D.subprocess, "run", lambda argv, **kw: pytest.fail(f"should not run {argv}"))
    out = D._restart_pm2([(sv, "test")])
    assert "⚠" in out[0] and "same-named" in out[0]


def test_restart_pm2_continues_if_failed_delete_actually_removed_target(monkeypatch):
    # Red: delete loses its success receipt while the target was actually deleted, leaving the service offline.
    sv = D.Service("all", "test", "gideon-ha", "server", "pm2", ecosystem="test.config.js")
    views = iter([[{"name": sv.id, "pid": 12}], [], [{"name": sv.id, "pid": 22, "pm2_env": {"status": "online"}}]])
    monkeypatch.setattr(D, "_pm2_jlist", lambda **kw: next(views))
    monkeypatch.setattr(D, "deps_hash", lambda *args: "")
    monkeypatch.setattr(D, "repo_rev", lambda *args: "")
    calls = []
    monkeypatch.setattr(D.subprocess, "run",
                        lambda argv, **kw: calls.append(argv[1]) or subprocess.CompletedProcess(argv, int(argv[1] == "delete")))
    out = D._restart_pm2([(sv, "test")])
    assert calls == ["delete", "start", "save"]
    assert "read back online with a new pid" in out[0]


@pytest.mark.parametrize(("rc", "output"), [(1, "[]"), (0, "invalid"), (0, "{}"), (0, "[{}]")])
def test_restart_pm2_stops_when_process_list_cannot_be_read(monkeypatch, rc, output):
    # Red: treating a failed PM2 query as an empty process table and starting anyway, which may restart an existing app.
    sv = D.Service("all", "test", "gideon-ha", "server", "pm2", ecosystem="test.config.js")
    monkeypatch.setattr(shutil, "which", lambda name: name)
    monkeypatch.setattr(D, "deps_hash", lambda *args: "")
    monkeypatch.setattr(D, "repo_rev", lambda *args: "")

    def run(argv, **kw):
        assert argv == ["pm2", "jlist"]
        return subprocess.CompletedProcess(argv, rc, output, "")

    monkeypatch.setattr(D.subprocess, "run", run)
    out = D._restart_pm2([(sv, "test")])
    assert "⚠" in out[0] and "jlist" in out[0]


@pytest.mark.parametrize("name", ["", "one,two", "one two", "/one/two", "..", 42, "x" * 248, "中" * 83])   # "中" = 3-byte UTF-8 char for the length limit
def test_pm2_service_id_must_be_a_single_name(tmp_path, name):
    # Red: a registered name that makes start --only select several apps, or can't be used as a local state file name.
    import json

    cfg = tmp_path / "config"
    shutil.copytree(ROOT / "config", cfg)
    services = cfg / "services.toml"
    original = services.read_text(encoding="utf-8")
    services.write_text(original.replace('id = "bark-server"', f"id = {json.dumps(name, ensure_ascii=False)}"),
                        encoding="utf-8")
    (tmp_path / "services/bark_server/src").mkdir(parents=True)
    (tmp_path / "services/bark_server/src/server.js").touch()
    with pytest.raises(C.ConfigError, match="PM2 service name"):
        D.load_services(tmp_path)


def test_restart_pm2_starts_service_without_session_identity_env(monkeypatch):
    # Red when: pm2 start inherits the caller's environment → restarting production from a dispatch / Claude session leaves GIDEON_DISPATCH_SESSION /
    #          CLAUDE* in the process (and in dump.pm2); it thinks it's a dev session and dry-runs every alert / push (observed on public-mcp)
    jlists = iter([[{"name": "bark-server", "pid": 111, "pm2_env": {"status": "online"}}],
                   [{"name": "bark-server", "pid": 222, "pm2_env": {"status": "online"}}]])
    monkeypatch.setattr(D, "_pm2_jlist", lambda **kw: next(jlists))
    monkeypatch.setenv("GIDEON_DISPATCH_SESSION", "s1")
    monkeypatch.setenv("GIDEON_DEV_SESSION", "s1")              # dev-session marker; also must not reach production processes
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "x")
    monkeypatch.setenv("KEEP_ME", "y")
    monkeypatch.setenv("CLAUDE_STATE_FILE", "/srv/state.json")   # service config (ai-usage-exporter), not session identity: keep it
    seen = {}

    def fake_run(argv, **kw):
        if "start" in argv:
            seen["env"] = kw.get("env")
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(D.subprocess, "run", fake_run)
    sv = next(s for s in D.load_services(ROOT) if s.id == "bark-server")
    D._restart_pm2([(sv, "code changed")])
    env = seen["env"]
    assert env is not None and env.get("KEEP_ME") == "y" and "PATH" in env
    assert env.get("CLAUDE_STATE_FILE") == "/srv/state.json"
    assert not {"GIDEON_DISPATCH_SESSION", "GIDEON_DEV_SESSION", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID"} & set(env)


@pytest.mark.parametrize("new_pid", [{"pid": 111}, {"pid": 0}, {}, {"pid": True}])
def test_restart_pm2_flags_when_readback_cannot_confirm(monkeypatch, new_pid):
    # Red: reporting success and writing a stamp with an old, invalid or missing PID.
    jlists = iter([[{"name": "bark-server", "pid": 111, "pm2_env": {"status": "online"}}],
                   [{"name": "bark-server", "pm2_env": {"status": "online"}, **new_pid}]])
    monkeypatch.setattr(D, "_pm2_jlist", lambda **kw: next(jlists))
    monkeypatch.setattr(D.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
    sv = next(s for s in D.load_services(ROOT) if s.id == "bark-server")
    out = D._restart_pm2([(sv, "code changed")])
    assert "⚠" in out[0] and not D.read_stamp(sv.id)


def test_pm2_jlist_does_not_hide_os_errors(monkeypatch):
    # Red: failure to launch pm2 is treated by callers (e.g. version recheck) as a valid empty process table.
    def run(argv, **kw):
        raise PermissionError("test")

    monkeypatch.setattr(shutil, "which", lambda name: name)
    monkeypatch.setattr(D.subprocess, "run", run)
    with pytest.raises(PermissionError):
        D._pm2_jlist()


@pytest.mark.parametrize("instances", [1, 2])
def test_restart_pm2_requires_declared_instance_count_on_readback(monkeypatch, instances):
    # Red: a cluster reads back only one worker yet reports success. If the config really shrank to 1, that is fine.
    sv = D.Service("app", "test", "gideon-ha", "server", "pm2", ecosystem="test.config.js")
    before = [{"name": "app", "pid": pid, "pm2_env": {"status": "online", "instances": 2}} for pid in (10, 11)]
    after = [{"name": "app", "pid": 12, "pm2_env": {"status": "online", "instances": instances}}]
    views = iter([before, after])
    monkeypatch.setattr(D, "_pm2_jlist", lambda **kw: next(views))
    monkeypatch.setattr(D, "deps_hash", lambda *args: "")
    monkeypatch.setattr(D, "repo_rev", lambda *args: "")
    monkeypatch.setattr(D.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0))
    out = D._restart_pm2([(sv, "test")])
    assert ("⚠" not in out[0]) == (instances == 1)
    assert bool(D.read_stamp(sv.id)) == (instances == 1)


def test_reload_stale_restarts_only_the_touched_pm2_service(monkeypatch):
    # Red when: a change to one pm2 service restarts an unrelated one (violates "restart only that one")
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])   # without the stub it really runs pm2 jlist and spawns an unkillable God Daemon in the temp PM2_HOME
    seen = []
    monkeypatch.setattr(D, "_restart_pm2",
                        lambda items, root=None, **kw: seen.extend(s.id for s, _ in items) or [f"pm2 {s.id}" for s, _ in items])
    out = D.reload_stale("server", ["services/bark_server/src/server.js"], ROOT)
    assert seen == ["bark-server"] and out == ["pm2 bark-server"]


def test_reload_stale_is_noop_for_unrelated_changes(monkeypatch):
    monkeypatch.setattr(D, "_restart_pm2", lambda items, root=None, **kw: pytest.fail("should not restart any pm2 service"))
    from gideon.dev import dispatch as DP
    monkeypatch.setattr(DP, "request_reload", lambda: pytest.fail("should not request a dispatch drain"))
    assert D.reload_stale("server", ["README.md"], ROOT) == []


def test_reload_stale_requests_dispatch_reload_when_its_deps_changed(monkeypatch):
    # Red when: the dispatch queue's dependencies (all of src/gideon/) changed but autosync doesn't hand off to dispatch.request_reload
    # (otherwise the server queue keeps running old code)
    from gideon.dev import dispatch as DP
    calls = []
    monkeypatch.setattr(DP, "request_reload", lambda: calls.append(1) or "drained; waiting for current item")
    out = D.reload_stale("server", ["src/gideon/dev/dispatch.py"], ROOT)
    assert calls == [1] and out == ["drained; waiting for current item"]


def test_reload_stale_ignores_dispatch_on_hosts_without_the_queue():
    # rusty only has session archiving and autosync, no dispatch-queue — code changes must not involve dispatch
    assert D.reload_stale("rusty", ["src/gideon/dev/dispatch.py"], ROOT) == []


# ---------------- Comes back after reboot (boot autostart reconciliation) ----------------

def _pm2_services():
    return [s for s in D.load_services(ROOT) if s.host == "server" and s.kind == "pm2"]


def test_pm2_dump_status_ok_when_name_and_exec_path_match():
    sv = next(s for s in D.load_services(ROOT) if s.id == "bark-server")
    dump = [{"name": "bark-server", "pm_exec_path": str((ROOT / sv.script).resolve())}]
    assert D.pm2_dump_status(sv, ROOT, dump) == ""


def test_pm2_dump_status_flags_missing_entry_and_wrong_exec_path():
    sv = next(s for s in D.load_services(ROOT) if s.id == "bark-server")
    assert "not in dump.pm2" in D.pm2_dump_status(sv, ROOT, [])
    bad = [{"name": "bark-server", "pm_exec_path": "/somewhere/else.js"}]
    out = D.pm2_dump_status(sv, ROOT, bad)
    assert "bark-server" in out and "/somewhere/else.js" in out and "pm2 save" in out


def test_pm2_boot_problems_flags_systemd_not_enabled_or_active():
    # Red when: pm2 startup installed but not enabled / not running, yet boot_status reports "fine"
    mine = _pm2_services()
    probs, unjudge = D.pm2_boot_problems(mine, ROOT, unit_status=("disabled", "inactive", "no"), dump=[
        {"name": s.id, "pm_exec_path": str((ROOT / s.script).resolve())} for s in mine])
    assert unjudge == [] and len(probs) == 1
    assert "enabled=disabled" in probs[0] and "active=inactive" in probs[0] and "fix" in probs[0]
    assert "sudo" not in probs[0]


def test_pm2_boot_problems_user_unit_without_linger_is_a_problem():
    mine = _pm2_services()
    dump = [{"name": s.id, "pm_exec_path": str((ROOT / s.script).resolve())} for s in mine]
    probs, unjudge = D.pm2_boot_problems(mine, ROOT, unit_status=("enabled", "active", "no"), dump=dump)
    assert unjudge == [] and len(probs) == 1 and "linger=no" in probs[0]


def test_pm2_boot_problems_only_system_unit_asks_migration_no_sudo():
    mine = _pm2_services()
    dump = [{"name": s.id, "pm_exec_path": str((ROOT / s.script).resolve())} for s in mine]
    probs, unjudge = D.pm2_boot_problems(mine, ROOT, unit_status=("not-found", "inactive", "yes"), dump=dump,
                                         system_status=("enabled", "active"))
    assert unjudge == [] and len(probs) == 1
    assert "only system-level" in probs[0] and "pm2-node-migrate" in probs[0] and "sudo" not in probs[0]


def test_user_systemd_status_unjudgeable_when_bus_unreachable(monkeypatch):
    def fake_run(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", "Failed to connect to bus: No medium found")
    monkeypatch.setattr(D.subprocess, "run", fake_run)
    assert D.user_systemd_status("pm2-alex") is None


def test_user_systemd_status_parses_and_sets_xdg_runtime_dir(monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    seen = []

    def fake_run(argv, **kw):
        seen.append((argv, kw["env"].get("XDG_RUNTIME_DIR")))
        out = {"is-enabled": "enabled", "is-active": "active"}.get(argv[2], "yes")
        return subprocess.CompletedProcess(argv, 0, out + "\n", "")
    monkeypatch.setattr(D.subprocess, "run", fake_run)
    assert D.user_systemd_status("pm2-alex") == ("enabled", "active", "yes")
    assert all(x[1].startswith("/run/user/") for x in seen) and seen[0][0][:3] == ["systemctl", "--user", "is-enabled"]


def test_pm2_boot_problems_flags_dump_mismatch_for_each_service():
    mine = _pm2_services()
    dump = [{"name": mine[0].id, "pm_exec_path": str((ROOT / mine[0].script).resolve())}]   # second entry missing
    probs, unjudge = D.pm2_boot_problems(mine, ROOT, unit_status=("enabled", "active", "yes"), dump=dump)
    assert unjudge == []
    assert len(probs) == len(mine) - 1 and all(s.id in " ".join(probs) for s in mine[1:])


def test_pm2_boot_problems_ok_when_everything_matches():
    mine = _pm2_services()
    dump = [{"name": s.id, "pm_exec_path": str((ROOT / s.script).resolve())} for s in mine]
    probs, unjudge = D.pm2_boot_problems(mine, ROOT, unit_status=("enabled", "active", "yes"), dump=dump)
    assert probs == [] and unjudge == []


def test_pm2_boot_problems_unjudgeable_when_systemctl_or_dump_unreadable():
    # Red when: unreadable systemctl / dump.pm2 is treated as "fine" (unjudgeable ≠ fine)
    mine = _pm2_services()
    probs, unjudge = D.pm2_boot_problems(mine, ROOT, unit_status=None, dump=None)
    assert probs == [] and len(unjudge) == 2


def test_launchd_boot_problems_flags_no_console_login_and_no_autologin():
    probs, unjudge = D.launchd_boot_problems(console_user="root", auto_login_user="")
    assert unjudge == [] and len(probs) == 1 and "nobody logged in at the console" in probs[0]


def test_launchd_boot_problems_ok_when_someone_logged_in_or_autologin_set():
    assert D.launchd_boot_problems(console_user="alex", auto_login_user="") == ([], [])
    assert D.launchd_boot_problems(console_user="root", auto_login_user="alex") == ([], [])


def test_launchd_boot_problems_unjudgeable_when_console_user_unreadable():
    # Red when: unreadable /dev/console (e.g. not macOS) is treated as "nobody logged in" and reported as a problem
    probs, unjudge = D.launchd_boot_problems(console_user=None, auto_login_user="")
    assert probs == [] and len(unjudge) == 1


def test_systemd_status_parses_enabled_and_active(monkeypatch):
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        out = "enabled" if argv[1] == "is-enabled" else "active"
        return subprocess.CompletedProcess(argv, 0, out + "\n", "")
    monkeypatch.setattr(D.subprocess, "run", fake_run)
    assert D.systemd_status("pm2-alex") == ("enabled", "active")
    assert calls == [["systemctl", "is-enabled", "pm2-alex"], ["systemctl", "is-active", "pm2-alex"]]


def test_systemd_status_none_when_systemctl_missing(monkeypatch):
    def fake_run(argv, **kw):
        raise FileNotFoundError
    monkeypatch.setattr(D.subprocess, "run", fake_run)
    assert D.systemd_status("pm2-alex") is None


def test_pm2_dump_reads_real_file_and_none_when_missing_or_bad_json(tmp_path):
    missing = tmp_path / "nope" / "dump.pm2"
    assert D._pm2_dump(missing) is None
    bad = tmp_path / "dump.pm2"
    bad.write_text("not json")
    assert D._pm2_dump(bad) is None
    good = tmp_path / "ok.pm2"
    good.write_text('[{"name": "x"}]')
    assert D._pm2_dump(good) == [{"name": "x"}]


def test_boot_status_only_runs_the_checks_that_apply_to_the_host(monkeypatch):
    # Red when: the mac (launchd only) checks systemd/pm2 dump, or server (pm2 only) checks console/autologin
    pm2_called, launchd_called = [], []
    monkeypatch.setattr(D, "user_systemd_status", lambda unit: pm2_called.append(unit) or ("enabled", "active", "yes"))
    monkeypatch.setattr(D, "systemd_status", lambda unit: ("not-found", "inactive"))
    monkeypatch.setattr(D, "_pm2_dump", lambda: pm2_called.append("dump") or [
        {"name": s.id, "pm_exec_path": str((ROOT / s.script).resolve())} for s in _pm2_services()])
    monkeypatch.setattr(D, "_console_user", lambda: launchd_called.append("console") or "alex")
    monkeypatch.setattr(D, "_auto_login_user", lambda: launchd_called.append("autologin") or "")

    probs, unjudge = D.boot_status("mac", root=ROOT)
    assert probs == [] and unjudge == [] and pm2_called == [] and launchd_called == ["console"]

    pm2_called.clear(); launchd_called.clear()
    probs, unjudge = D.boot_status("server", root=ROOT)
    assert probs == [] and unjudge == [] and launchd_called == [] and pm2_called == [f"pm2-{__import__('getpass').getuser()}", "dump"]


def test_boot_problems_alone_count_as_drift():
    # Red when: Plan.drift ignores boot_problems (the property misses this item)
    assert not D.Plan(host="server", mine=[], elsewhere=[]).drift
    assert D.Plan(host="server", mine=[], elsewhere=[], boot_problems=["x broken"]).drift


def test_plan_folds_boot_problems_into_drift(monkeypatch):
    # Red when: deploy check's drift ignores boot autostart reconciliation and reports "no drift" on mismatch
    monkeypatch.setattr(D, "user_systemd_status", lambda unit: ("disabled", "inactive", "no"))
    monkeypatch.setattr(D, "systemd_status", lambda unit: ("not-found", "inactive"))
    monkeypatch.setattr(D, "_pm2_dump", lambda: [])
    monkeypatch.setattr(D, "_pm2_jlist", lambda: [])   # without the stub it really runs pm2 jlist and spawns an unkillable God Daemon in the temp PM2_HOME
    pl = D.plan("server", ROOT, residue=[])
    assert pl.boot_problems and pl.drift


def test_mac_host_service_needs_exempt_reason(tmp_path):
    # Red when: host=mac without mac_exempt_reason in services.toml passes (hard gate)
    import re
    import shutil
    shutil.copytree(ROOT / "config", tmp_path / "config")
    p = tmp_path / "config" / "services.toml"
    p.write_text(re.sub(r'mac_exempt_reason = ".*"\n', "", p.read_text(encoding="utf-8")), encoding="utf-8")
    with pytest.raises(C.ConfigError, match="may not run on the MacBook"):
        D.load_services(tmp_path)
    ok = {s.id: s for s in D.load_services(ROOT)}
    assert ok["sessions-sync"].mac_exempt_reason and "service-health-mac" not in ok


@pytest.mark.rule_fixture("placement.runs-on")
def test_container_service_must_be_on_ubuntu4(tmp_path):
    # Red when: a needs_container=true service on a host other than ubuntu4 passes (docker was removed from server)
    import shutil
    shutil.copytree(ROOT / "config", tmp_path / "config")
    p = tmp_path / "config" / "services.toml"
    txt = p.read_text(encoding="utf-8")
    assert "needs_container = true" in txt
    p.write_text(txt.replace('host = "ubuntu4"\nneeds_container', 'host = "server"\nneeds_container', 1), encoding="utf-8")
    with pytest.raises(C.ConfigError, match="can only run on ubuntu4"):
        D.load_services(tmp_path)
    assert {s.id: s for s in D.load_services(ROOT)}["tesla-fleet-telemetry"].needs_container


def test_mycity_registration_follows_login_cadence_and_round_heartbeat():
    # Red if: the login hour / cadence in watch.py changes and the registered title does not follow (the silent-service alert text quotes it);
    # or max_silence is scaled to the login cadence (it measures the exit0 of each 15-minute round; scaled = cron dead for days before an alert)
    from gideon.dev import svchealth as H
    from services.mycity import watch as W
    sv = {s.id: s for s in D.load_services(ROOT)}["mycity-watch"]
    every = "once a day" if W.LOGIN_DAYS == 1 else f"every {W.LOGIN_DAYS} days"
    assert f"{every} from {W.LOGIN_HOUR}:00 local it logs in" in sv.title
    assert sv.schedule == "H/15 * * * *" and H.parse_duration(sv.max_silence) <= 3 * 3600


def test_session_archive_runs_where_personal_projects_are_developed():
    # Red if: session archiving not registered on friday (three external repos developed there) / rusty (check-in project) → changing only the ownership rule has no effect
    sv = D.load_services(ROOT)
    hosts = sorted(s.host for s in sv if s.command == "bin/gideon-dev sessions sync" and s.kind == "launchd")
    assert hosts == ["friday", "mac", "rusty"]
    assert {"sessions-sync", "sessions-sync-friday", "sessions-sync-rusty"} <= {s.id for s in sv}
