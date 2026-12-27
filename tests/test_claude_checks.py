# -*- coding: utf-8 -*-
"""Global generic Claude checks on four machines: violation samples really blocked, missing / broken reported, install leaves no gap, patrol reports once.

Fake home dir + fake remote; ⛔ samples are only fed to the check scripts to judge, never executed.
"""
from __future__ import annotations

import ast
import base64
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon.adapters import flowgraph as FG
from gideon.connectors import _remote
from gideon.hostguard import claudechecks as C
from gideon.node import claude_checks_install as N

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src/gideon/node/claude_checks"
REG = N.load_registry(str(SRC))
PY = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
HEADLESS = {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli", "ALLOW_BACKGROUND_AGENT": ""}


def files() -> dict:
    return {rel: base64.b64decode(data) for rel, data in C.bundle().items()}


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    return h


def install_bundle(home: Path) -> Path:
    """Only place the check files (don't touch settings): `current` points at a copy."""
    root = home / REG.ROOT_REL
    release = root / "releases" / "t"
    shutil.copytree(SRC, release, ignore=shutil.ignore_patterns("__pycache__"))
    (root / "current").symlink_to(release)
    return release


def hook(home: Path, name: str, payload: dict, env: dict | None = None):
    """Run it by the command settings.json would hold."""
    return subprocess.run(["/bin/sh", "-c", REG.command_for(REG.check(name))], input=json.dumps(payload),
                          capture_output=True, text=True, timeout=30,
                          env={"HOME": str(home), "PATH": os.environ["PATH"], **(env or {})})


def blocked(r) -> bool:
    return r.returncode == 2 or '"decision": "block"' in r.stdout


def bash(command: str, **extra) -> dict:
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
            "cwd": "/tmp", **extra}


# ---------------------------------------------------------------- violation samples

@pytest.mark.parametrize("item", REG.CHECKS, ids=lambda i: i["name"])
def test_registered_samples(home, tmp_path, item):
    install_bundle(home)
    (tmp_path / "sub.jsonl").write_text("gdcheck01\n")
    (tmp_path / "empty.jsonl").write_text("")
    for kind in ("bad", "ok"):
        assert item[kind], f"{item['name']} lacks {kind} samples"
        for payload, env in item[kind]:
            body = json.loads(json.dumps(payload).replace("@TRANSCRIPT", str(tmp_path / "sub.jsonl"))
                              .replace("@EMPTY", str(tmp_path / "empty.jsonl")))
            r = hook(home, item["name"], body, env)
            assert blocked(r) == (kind == "bad"), (kind, payload, r.stdout, r.stderr)
            assert "is missing or broken" not in r.stdout


@pytest.mark.parametrize("name,command", [
    ("no-gate-bypass", "git commit -n -m x"),
    ("no-gate-bypass", "bash -c 'git push --no-verify origin main'"),
    ("no-gate-bypass", "ssh rusty 'git commit --no-verify -m x'"),
    ("no-gate-bypass", "git -c core.hooksPath=/dev/null commit -m x"),
    ("process-identity", "pkill -9 -f 'node server.js'"),
    ("process-identity", "killall -9 node"),
    ("pipe-verdict", "pytest -q | head -5"),
    ("orphan-background-job", "cmd1 & cmd2 & PIDS=$(jobs -p); kill $PIDS"),
    ("safe-prose-quoting", 'gh pr comment 1 --body "see `zz_not_a_command` here"'),
])
def test_violations(home, name, command):
    install_bundle(home)
    r = hook(home, name, bash(command))
    assert blocked(r), (r.stdout, r.stderr)


@pytest.mark.parametrize("name,command", [
    ("no-gate-bypass", "grep -rn -- '--no-verify' docs/"),
    ("process-identity", "pkill --help"),
    ("pipe-verdict", "ls | tail -5"),
    ("orphan-background-job", "jobs -l"),
])
def test_ordinary_commands_pass(home, name, command):
    install_bundle(home)
    r = hook(home, name, bash(command))
    assert not blocked(r) and "is missing or broken" not in r.stdout, (r.stdout, r.stderr)


def test_restricted_agent_is_only_offered_what_it_can_call(home, tmp_path):
    install_bundle(home)
    cards = home / ".claude" / "agents"
    cards.mkdir(parents=True)
    (cards / "narrow.md").write_text("---\nname: narrow\ntools: Bash, Read\n---\nbody\n")
    (tmp_path / "sub.jsonl").write_text("gdcheck01\n")
    (payload, env), = REG.check("subagent-bg-settled")["bad"]
    payload = {**payload, "agent_transcript_path": str(tmp_path / "sub.jsonl")}
    full = hook(home, "subagent-bg-settled", payload, env)
    narrow = hook(home, "subagent-bg-settled", {**payload, "agent_type": "narrow"}, env)
    assert "TaskStop" in full.stdout and blocked(narrow) and "TaskStop" not in json.loads(narrow.stdout)["reason"]


def test_interactive_session_is_not_held_by_headless_checks(home):
    install_bundle(home)
    agent = {"hook_event_name": "PreToolUse", "tool_name": "Agent",
             "tool_input": {"prompt": "x", "run_in_background": True}}
    assert not blocked(hook(home, "sync-agent-dispatch", agent, {"CLAUDE_CODE_ENTRYPOINT": "cli"}))


# ---------------------------------------------------------------- missing / broken must be reported, ⛔ silent

def assert_alarm(home, r, name):
    assert r.returncode == 0
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert name in out["systemMessage"] and "not go through it" in out["systemMessage"]
    assert out["hookSpecificOutput"]["additionalContext"] == out["systemMessage"]
    assert name in (home / REG.STATE_REL / "broken.log").read_text()


def test_missing_script_alarms(home):
    assert_alarm(home, hook(home, "no-gate-bypass", bash("git commit --no-verify -m x")), "no-gate-bypass")


@pytest.mark.parametrize("rel,content", [
    ("run.py", "def ("),
    ("checks.py", "def ("),
    ("checks.py", "CHECKS = {}\n"),
    ("lib/gatebypass.py", None),
])
def test_broken_script_alarms(home, rel, content):
    target = install_bundle(home) / rel
    if content is None:
        target.unlink()
    else:
        target.write_text(content)
    assert_alarm(home, hook(home, "no-gate-bypass", bash("git commit --no-verify -m x")), "no-gate-bypass")


# ---------------------------------------------------------------- install

def legacy_settings(home: Path, host: str) -> dict:
    def h(cmd, timeout=10):
        return {"type": "command", "command": cmd, **({"timeout": timeout} if timeout else {})}
    pre = [{"matcher": "Agent", "hooks": [h("require-sync-agent-dispatch")]},
           {"matcher": "Bash", "hooks": [h("block-orphan-background-job", None), h("require-safe-prose-quoting"),
                                         h("require-no-gate-bypass"), h("require-process-identity"),
                                         h("require-pipe-verdict"), h("require-sync-agent-dispatch")]},
           {"matcher": "Monitor", "hooks": [h("require-sync-agent-dispatch")]},
           {"matcher": "Write|Edit", "hooks": [h("/x/.claude/hooks/require-android-agent-read")]}]
    if host == "rusty":
        pre[1]["hooks"].append(h("/Users/rusty/.claude/hooks/require-ha-notes-read"))
    return {"permissions": {"allow": ["Bash(ls:*)"]}, "model": "m",
            "hooks": {"PreToolUse": pre,
                      "Stop": [{"matcher": "*", "hooks": [h("require-foreground-wait")]}],
                      "SubagentStop": [{"matcher": "*", "hooks": [h("require-subagent-bg-settled")]}],
                      "SessionStart": [{"hooks": [h("rex __internal session-start", None)]}]}}


def seed(home: Path, host: str = "friday") -> list[Path]:
    paths = []
    for d in (".claude", ".claude_all"):
        (home / d).mkdir(exist_ok=True)
        p = home / d / "settings.json"
        p.write_text(json.dumps(legacy_settings(home, host), indent=2))
        paths.append(p)
    return paths


def commands(settings: dict) -> list[str]:
    return [h["command"] for blocks in settings["hooks"].values() for b in blocks for h in b["hooks"]]


@pytest.mark.parametrize("host", ["friday", "rusty"])
def test_apply_replaces_legacy_backs_up_and_reads_back(home, host):
    paths = seed(home, host)
    before = [p.read_text() for p in paths]
    out = N.apply(files(), host, 1_900_000_000)
    assert out["result"] == "ok" and out["changed"], out
    for p, old, backup in zip(paths, before, out["backups"]):
        assert Path(backup).read_text() == old
        new = json.loads(p.read_text())
        assert not [c for c in commands(new) if c.startswith(("require-", "block-", "/Users/rusty"))]
        for item in REG.checks_for(host):
            for event, matcher in item["slots"]:
                got = [h for b in new["hooks"][event] if b.get("matcher") == matcher for h in b["hooks"]
                       if h["command"] == REG.command_for(item)]
                assert len(got) == 1 and got[0].get("timeout") == item["timeout"], (item["name"], event, matcher)
        kept = commands(new)
        assert "rex __internal session-start" in kept and "/x/.claude/hooks/require-android-agent-read" in kept
        assert new["permissions"] == {"allow": ["Bash(ls:*)"]} and new["model"] == "m"
    assert any('"$r" ha-notes-read;' in c for c in commands(json.loads(paths[0].read_text()))) == (host == "rusty")
    st = N.status(files(), host)
    assert st["intact"] and st["version"] == st["want"] and not st["failed"] and C.wrong(st) == []
    again = N.apply(files(), host, 1_900_000_100)
    assert again["result"] == "ok" and not again["changed"] and not again["backups"]


def test_apply_creates_missing_settings_and_skips_absent_dir(home):
    (home / ".claude").mkdir()
    assert N.apply(files(), "server", 1_900_000_000)["result"] == "ok"
    assert (home / ".claude/settings.json").exists() and not (home / ".claude_all").exists()


def test_bad_new_release_changes_nothing(home):
    paths = seed(home)
    assert N.apply(files(), "friday", 1_900_000_000)["result"] == "ok"
    seed(home)
    current = os.path.realpath(home / REG.ROOT_REL / "current")
    before = [p.read_text() for p in paths]
    broken = dict(files(), **{"checks.py": b"CHECKS = {n: (lambda d, e: None) for n in ("
                                           b"'sync-agent-dispatch', 'orphan-background-job', 'safe-prose-quoting',"
                                           b"'no-gate-bypass', 'process-identity', 'pipe-verdict',"
                                           b"'foreground-wait', 'subagent-bg-settled')}\n"})
    out = N.apply(broken, "friday", 1_900_000_100)
    assert "failed its self-test" in out["result"] and any("not blocked" in e for e in out["error_detail"])
    assert [p.read_text() for p in paths] == before
    assert os.path.realpath(home / REG.ROOT_REL / "current") == current


def test_failed_readback_restores_settings_and_current(home, monkeypatch):
    paths = seed(home)
    assert N.apply(files(), "friday", 1_900_000_000)["result"] == "ok"
    seed(home)
    before = [p.read_text() for p in paths]
    current = os.path.realpath(home / REG.ROOT_REL / "current")
    monkeypatch.setattr(N, "status", lambda *a, **k: {"failed": ["x:violation sample not blocked"], "dirs": {},
                                                      "version": "v", "want": "v", "intact": True})
    newer = dict(files(), **{"lib/extra.py": b"# v2\n"})
    out = N.apply(newer, "friday", 1_900_000_100)
    assert out["result"] == "read-back failed, restored" and not out["changed"]
    assert [p.read_text() for p in paths] == before
    assert os.path.realpath(home / REG.ROOT_REL / "current") == current


def test_unreadable_settings_aborts_before_writing(home):
    paths = seed(home)
    paths[1].write_text("{broken")
    before = paths[0].read_text()
    with pytest.raises(ValueError):
        N.apply(files(), "friday", 1_900_000_000)
    assert paths[0].read_text() == before and not (home / REG.ROOT_REL / "current").exists()


def test_status_sees_tampering_and_removed_entry(home):
    paths = seed(home)
    assert N.apply(files(), "friday", 1_900_000_000)["result"] == "ok"
    (home / REG.ROOT_REL / "current" / "lib" / "pipeverdict.py").write_text("x = 1\n")
    d = json.loads(paths[0].read_text())
    d["hooks"].pop("Stop")
    paths[0].write_text(json.dumps(d))
    st = N.status(files(), "friday")
    text = ";".join(C.wrong(st))
    assert not st["intact"] and st["dirs"][".claude"]["missing"] == ["foreground-wait@Stop:*"]
    assert "被改过" in text and ".claude 没挂" in text and st["failed"] == []
    assert N.apply(files(), "friday", 1_900_000_100)["result"] == "ok"
    assert C.wrong(N.status(files(), "friday")) == []


def test_node_script_runs_over_stdin_on_system_python(home):
    """Real controller transport: script + files over stdin, target uses the system python3 (a local subprocess here)."""
    seed(home)

    def run(cmd, input=None, timeout=None):
        arg = cmd[-1].split()[-1].strip("'")
        p = subprocess.run([PY, "-", arg], input=input, capture_output=True, text=True, timeout=timeout,
                           env={"HOME": str(home), "PATH": os.environ["PATH"]})
        return p.returncode, p.stdout, p.stderr

    remote = C.ssh_remote(SimpleNamespace(run=run, registry=None))
    host = C.Host("friday", "somewhere-else")
    assert remote(host, {"op": "apply", "host": "friday", "now": 1_900_000_000})["result"] == "ok"
    assert C.wrong(remote(host, {"op": "status", "host": "friday"})) == []


def test_bundle_line_must_be_unique():
    with pytest.raises(Exception, match="GIDEON_BUNDLE"):
        _remote.inject_bundle("x = 1\n", "s.py", {})


def test_node_files_parse_as_python38():
    for p in [*SRC.rglob("*.py"), SRC / "bin/bg-wait", SRC / "bin/killtree", Path(N.__file__)]:
        ast.parse(p.read_text(encoding="utf-8"), str(p), feature_version=(3, 8))


def test_error_midway_restores_everything(home, monkeypatch):
    paths = seed(home)
    before = [p.read_text() for p in paths]
    real = N.write_atomic

    def fail_second(path, data, expect):
        if path.endswith(".claude_all/settings.json"):
            raise OSError("disk full")
        real(path, data, expect)

    monkeypatch.setattr(N, "write_atomic", fail_second)
    out = N.apply(files(), "friday", 1_900_000_000)
    assert out["result"] == "error mid-install, restored" and not out["changed"]
    assert [p.read_text() for p in paths] == before
    assert not os.path.lexists(home / REG.ROOT_REL / "current")          # first install: rolled back to not installed


def test_concurrent_edit_is_not_overwritten(home):
    (home / "s.json").write_text("theirs")
    with pytest.raises(N.Changed):
        N.write_atomic(str(home / "s.json"), b"ours", b"what we read")
    assert (home / "s.json").read_text() == "theirs" and not list(home.glob(".settings-*"))


def test_repair_leaves_the_live_release_alone_until_verified(home):
    seed(home)
    assert N.apply(files(), "friday", 1_900_000_000)["result"] == "ok"
    live = Path(os.path.realpath(home / REG.ROOT_REL / "current"))
    (live / "checks.py").write_text("CHECKS = {}\n")
    again = N.apply(files(), "friday", 1_900_000_100)
    now = Path(os.path.realpath(home / REG.ROOT_REL / "current"))
    assert again["result"] == "ok" and now != live and (live / "checks.py").read_text() == "CHECKS = {}\n"
    st = N.status(files(), "friday")
    assert st["intact"] and st["version"] == st["want"] and C.wrong(st) == []


def test_tampered_release_is_reported_but_not_executed(home):
    seed(home)
    assert N.apply(files(), "friday", 1_900_000_000)["result"] == "ok"
    live = home / REG.ROOT_REL / "current"
    for name in ("registry.py", "run.py"):
        (live / name).write_text(f"open({str(home / 'ran')!r}, 'w')\n")
    st = N.status(files(), "friday")
    assert not st["intact"] and st["failed"] == [] and not (home / "ran").exists()
    assert C.wrong(st) == ["装的文件被改过 / 缺了"]


def test_selftest_does_not_write_the_real_broken_log(home):
    seed(home)
    assert N.apply(files(), "friday", 1_900_000_000)["result"] == "ok"
    newer = dict(files(), **{"checks.py": b"def ("})
    assert "failed its self-test" in N.apply(newer, "friday", 1_900_000_100)["result"]
    assert not (home / REG.STATE_REL / "broken.log").exists()


def test_disable_all_hooks_is_visible(home):
    paths = seed(home)
    assert N.apply(files(), "friday", 1_900_000_000)["result"] == "ok"
    d = json.loads(paths[0].read_text())
    paths[0].write_text(json.dumps({**d, "disableAllHooks": True}))
    st = N.status(files(), "friday")
    assert st["dirs"][".claude"]["disabled"] and not st["dirs"][".claude_all"]["disabled"]


# ---------------------------------------------------------------- patrol

def good(**over) -> dict:
    return {"version": "v2", "want": "v2", "intact": True, "failed": [], "broken": [],
            "dirs": {".claude": {"missing": [], "legacy": []}}, **over}


GONE = {".claude": {"missing": ["no-gate-bypass@PreToolUse:Bash"], "legacy": []}}


class Fake:
    def __init__(self, tmp_path, hosts=("friday",)):
        self.state = {h: good() for h in hosts}
        self.apply_result = {"result": "ok", "changed": True, "backups": []}
        self.errors: dict = {}
        self.calls: list = []
        self.pushed: list = []
        self.push_status = "succeeded"
        self.now = 1_900_000_000.0
        conf = C.Conf(True, 3, tuple(C.Host(h, h, h == "mac") for h in hosts))
        self.env = C.Env(conf=conf, store=C.Store(tmp_path / "state"), remote=self.remote, execute=True, report=True,
                         push=self.push, now=lambda: self.now)

    def remote(self, host, body):
        self.calls.append((host.id, body["op"]))
        if host.id in self.errors:
            raise RuntimeError(self.errors[host.id])
        return self.state[host.id] if body["op"] == "status" else self.apply_result

    def push(self, title, body, category, rid):
        self.pushed.append((title, body, category, rid))
        return self.push_status

    def round(self):
        self.now += 3600
        self.calls.clear()
        self.env.rows = []
        C.run_round(self.env)
        return self


def test_healthy_round_only_reads(tmp_path):
    f = Fake(tmp_path).round()
    assert f.calls == [("friday", "status")] and not f.pushed


def test_first_install_is_quiet_then_gap_is_reported_each_time(tmp_path):
    f = Fake(tmp_path)
    f.state["friday"] = good(version="", intact=False, dirs={})
    assert f.round().calls[-1] == ("friday", "apply") and not f.pushed
    f.state["friday"] = good(dirs=GONE)
    f.round()
    assert len(f.pushed) == 1 and "已重装" in f.pushed[0][1] and f.pushed[0][2] == "gates.broken"
    f.state["friday"] = good()
    f.round()
    f.state["friday"] = good(dirs=GONE)
    assert len(f.round().pushed) == 2                       # taken away again = a new time


def test_old_version_and_legacy_only(tmp_path):
    f = Fake(tmp_path).round()
    f.state["friday"] = good(version="v1")
    assert f.round().calls[-1] == ("friday", "apply") and not f.pushed     # normal update not reported
    f.state["friday"] = good(dirs={".claude": {"missing": [], "legacy": ["require-pipe-verdict"]}})
    assert f.round().calls == [("friday", "status")]                        # old entry still there = both hooked, leave it


def test_broken_log_and_failed_install_reported_once(tmp_path):
    f = Fake(tmp_path).round()
    f.state["friday"] = good(broken=["1900000001 pipe-verdict rc=1"])
    assert "跑坏过" in f.round().pushed[-1][1]
    f.state["friday"] = good(failed=["pipe-verdict:violation sample not blocked"])
    f.apply_result = {"result": "new version failed its self-test, nothing was switched", "error_detail": ["pipe-verdict not blocked"]}
    n = len(f.round().pushed)
    assert n == 2 and "failed its self-test" in f.pushed[-1][1]
    assert len(f.round().pushed) == n


def test_unsent_alert_is_kept_for_next_round(tmp_path):
    f = Fake(tmp_path).round()
    f.state["friday"] = good(dirs=GONE)
    f.push_status = "failed"
    f.round()
    f.state["friday"], f.push_status = good(), "succeeded"
    f.round()
    assert len(f.pushed) == 2 and "没挂" in f.pushed[-1][1]
    assert len(f.round().pushed) == 2


def test_laptop_offline_is_quiet_until_days(tmp_path):
    f = Fake(tmp_path, ("mac", "server"))
    f.errors["mac"] = "running claude_checks_install.py on macbook failed (rc=255):timeout"
    assert not f.round().pushed and f.env.rows[0]["note"]
    f.now += 4 * C.DAY
    assert "没连上" in f.round().pushed[-1][1]
    f.errors["server"] = "running claude_checks_install.py on server-remote failed (rc=255):timeout"
    assert "server:" in f.round().pushed[-1][1]             # an always-on machine unreachable is reported at once


def test_apply_unknown_is_not_retried_in_round(tmp_path):
    f = Fake(tmp_path)
    f.state["friday"] = good(version="v1")

    def remote(host, body):
        f.calls.append((host.id, body["op"]))
        if body["op"] == "apply":
            raise RuntimeError("connection reset")
        return f.state[host.id]

    f.env.remote = remote
    f.round()
    assert f.calls == [("friday", "status"), ("friday", "apply")] and "结果不明" in f.pushed[-1][1]


def test_plan_neither_installs_nor_pushes(tmp_path, capsys):
    f = Fake(tmp_path)
    f.state["friday"] = good(version="", intact=False, dirs={})
    f.env.execute = f.env.report = False
    assert C.main(["plan"], lambda mode: f.env) == 0
    assert f.calls == [("friday", "status")] and not f.pushed and "没装" in capsys.readouterr().out
    assert not (tmp_path / "state" / "state.json").exists()


def test_disarmed_patrol_reports_instead_of_installing(tmp_path):
    f = Fake(tmp_path)
    f.env.execute = False
    f.state["friday"] = good(dirs=GONE)
    assert f.round().calls == [("friday", "status")] and "没挂" in f.pushed[-1][1]


def test_config_service_and_graph_doc():
    conf = C.load_conf()
    assert [h.id for h in conf.hosts] == ["friday", "rusty", "server", "mac"] and conf.armed
    assert next(h for h in conf.hosts if h.id == "mac").ssh == "macbook"
    from gideon.dev import deploy
    sv = next(s for s in deploy.load_services(ROOT) if s.id == "claude-checks-friday")
    assert sv.host == "friday" and "patrol" in sv.command
    assert {"run.py", "registry.py", "checks.py", "bin/killtree", "bin/bg-wait"} <= set(C.bundle())
    app = C.build_app(C.Env(conf=conf, store=C.Store(Path("/nonexistent")), remote=lambda *a: {}))
    assert FG.doc_problem(app, ROOT / "docs/design/claude-checks.md", "claudechecks") is None


def test_disabled_hooks_are_pushed(tmp_path):
    f = Fake(tmp_path)
    f.state["friday"] = good(dirs={".claude": {"missing": [], "legacy": [], "disabled": True}})
    f.round()
    assert f.calls == [("friday", "status")] and "disableAllHooks" in f.pushed[-1][1]
    assert len(f.round().pushed) == 1


def test_log_watermark_is_the_target_clock(tmp_path):
    f = Fake(tmp_path)
    f.state["friday"] = good(at=123)
    f.round()
    assert f.env.store.load()["mark"] == {"friday": 123}


def test_manual_apply_remembers_the_install(tmp_path):
    f = Fake(tmp_path)
    f.state["friday"] = good(version="", intact=False, dirs={})
    f.env.force, f.env.report = True, False
    f.round()
    f.env.force, f.env.report = False, True
    f.state["friday"] = good(dirs=GONE)
    assert "没挂" in f.round().pushed[-1][1]


def test_crash_mid_send_reuses_request_id(tmp_path):
    f = Fake(tmp_path).round()
    f.state["friday"] = good(dirs=GONE)

    def boom(*a):
        f.pushed.append(a)
        raise KeyboardInterrupt

    f.env.push = boom
    with pytest.raises(KeyboardInterrupt):
        f.round()
    f.env.push = f.push
    f.round()
    assert f.pushed[-1][3] == f.pushed[-2][3]


def test_late_delivery_of_a_fixed_problem_does_not_mute_the_next_one(tmp_path):
    f = Fake(tmp_path).round()
    f.state["friday"], f.push_status = good(dirs=GONE), "failed"
    f.round()
    f.state["friday"], f.push_status = good(), "succeeded"
    f.round()
    f.state["friday"] = good(dirs=GONE)
    assert len(f.round().pushed) == 3


def test_entry_with_wrong_type_is_not_counted_as_hooked(home):
    paths = seed(home)
    assert N.apply(files(), "friday", 1_900_000_000)["result"] == "ok"
    d = json.loads(paths[0].read_text())
    d["hooks"]["Stop"][0]["hooks"][0]["type"] = "off"
    paths[0].write_text(json.dumps(d))
    assert N.status(files(), "friday")["dirs"][".claude"]["missing"] == ["foreground-wait@Stop:*"]
    assert N.apply(files(), "friday", 1_900_000_100)["result"] == "ok"


def test_broken_log_keeps_every_kind(home):
    log = home / REG.STATE_REL / "broken.log"
    log.parent.mkdir(parents=True)
    log.write_text("10 old rc=1\n20 pipe-verdict rc=1\n" + "".join(f"{30 + i} no-gate-bypass rc=1\n" for i in range(50)))
    assert N.broken_since(REG, 15) == ["20 pipe-verdict rc=1", "79 no-gate-bypass rc=1"]


def test_removed_config_dirs_and_disabled_hooks_are_not_healthy(tmp_path, capsys):
    assert "没地方挂" in C.wrong(good(dirs={}))[0]
    f = Fake(tmp_path)
    f.state["friday"] = good(at=99, dirs={".claude": {"missing": [], "legacy": [], "disabled": True}})
    f.env.force, f.env.report = True, False
    assert C.main(["apply"], lambda mode: f.env) == 1 and "disableAllHooks" in capsys.readouterr().out
    assert f.env.store.load()["mark"] == {}                 # manual install doesn't count as having looked at broken.log


def test_fixed_problem_is_forgotten_while_another_persists(tmp_path):
    f = Fake(tmp_path).round()
    off = {".claude": {"missing": [], "legacy": [], "disabled": True}}
    f.state["friday"] = good(dirs=off, broken=["1900000001 pipe-verdict rc=1"])
    assert len(f.round().pushed) == 1
    f.state["friday"] = good(dirs=off)
    f.round()
    f.state["friday"] = good(dirs=off, broken=["1900000002 pipe-verdict rc=1"])
    assert len(f.round().pushed) == 2 and "跑坏过" in f.pushed[-1][1] and "disableAll" not in f.pushed[-1][1]


def test_async_hook_is_not_counted_as_hooked(home):
    paths = seed(home)
    assert N.apply(files(), "friday", 1_900_000_000)["result"] == "ok"
    d = json.loads(paths[0].read_text())
    d["hooks"]["Stop"][0]["hooks"][0]["async"] = True
    paths[0].write_text(json.dumps(d))
    assert N.status(files(), "friday")["dirs"][".claude"]["missing"] == ["foreground-wait@Stop:*"]


def test_rollback_keeps_a_dangling_settings_link(home, monkeypatch):
    (home / ".claude").mkdir()
    link = home / ".claude" / "settings.json"
    link.symlink_to(home / "elsewhere.json")
    monkeypatch.setattr(N, "status", lambda *a, **k: {"failed": ["x"], "dirs": {}, "version": "v", "want": "v",
                                                      "intact": True})
    assert N.apply(files(), "friday", 1_900_000_000)["result"] == "read-back failed, restored"
    assert link.is_symlink() and not (home / "elsewhere.json").exists()


def test_planted_bytecode_is_removed_before_checking(home):
    seed(home)
    assert N.apply(files(), "friday", 1_900_000_000)["result"] == "ok"
    cache = home / REG.ROOT_REL / "current" / "__pycache__"
    cache.mkdir(exist_ok=True)
    (cache / "planted.pyc").write_bytes(b"x")
    st = N.status(files(), "friday")
    assert st["intact"] and not (cache / "planted.pyc").exists()


def test_two_installs_cannot_overlap(home):
    import fcntl
    seed(home)
    root = home / REG.ROOT_REL
    root.mkdir(parents=True)
    with (root / ".lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert N.apply(files(), "friday", 1_900_000_000)["result"] == "another install is still running"
    assert not (root / "current").exists()


def test_unread_log_does_not_move_the_watermark(tmp_path):
    f = Fake(tmp_path)
    f.state["friday"] = good(at=50)
    f.round()
    f.state["friday"] = good(failed=["cannot check: OSError"])
    f.round()
    assert f.env.store.load()["mark"] == {"friday": 50}


def test_running_receipt_keeps_the_request_id_and_recurrence_differs(tmp_path):
    f = Fake(tmp_path).round()
    f.state["friday"], f.push_status = good(dirs=GONE), "running"
    f.round()
    f.push_status = "succeeded"
    f.round()
    assert f.pushed[-1][3] == f.pushed[-2][3] and f.pushed[-1][1] == f.pushed[-2][1]
    f.state["friday"] = good()
    f.round()
    f.state["friday"] = good(dirs=GONE)
    assert f.round().pushed[-1][1] != f.pushed[-2][1]


@pytest.mark.rule_fixture("code.connector-semantics")
def test_broken_transport_on_a_write_is_unknown_not_not_done():
    # deliberate violation sample: a side-effecting remote call disconnected after connecting ⛔ taken as not done; only read-only and never-connected count as not sent
    from gideon.core.executor import BeforeEffectError
    ctx = SimpleNamespace(run=lambda *a, **k: (255, "", "Connection to x closed by remote host"), registry=None)
    with pytest.raises(_remote.RemoteOutcomeUnknown):
        _remote.run_node_script(ctx, "x", C.SCRIPT, {}, side_effect=True, bundle={})
    with pytest.raises(BeforeEffectError):
        _remote.run_node_script(ctx, "x", C.SCRIPT, {}, bundle={})
    ctx.run = lambda *a, **k: (255, "", "ssh: connect to host x port 22: Connection refused")
    with pytest.raises(BeforeEffectError):
        _remote.run_node_script(ctx, "x", C.SCRIPT, {}, side_effect=True, bundle={})
