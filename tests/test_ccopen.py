# -*- coding: utf-8 -*-
"""The three "open a Claude session" entry points. Remote / pool / Rex / tmux are all fake; the sh part really runs with a fake claude."""
from __future__ import annotations

import base64
import contextlib
import importlib.util
import json
import os
import shlex
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon.adapters import flowgraph as FG
from gideon.ccopen import account as A
from gideon.ccopen import cli as C
from gideon.ccopen import flow as F
from gideon.ccopen import rex as R
from gideon.ccopen import target as T

ROOT = Path(__file__).resolve().parents[1]
SECRET = "sk-ant-" + "oat01-test-secret-value"   # assembled: nothing token-shaped may sit in the repo (test_no_secrets)


def _done(rc=0, out="", err=""):
    return SimpleNamespace(returncode=rc, stdout=out, stderr=err)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Fake home dir + fake claude / tmux executables (not named claude: the outbound seal blocks by name)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude_all").mkdir()
    (tmp_path / ".claude_all/.oauth-token").write_text(SECRET + "\n")
    monkeypatch.setattr(T, "_which", lambda name: "/fake/" + name)
    return tmp_path


def _reply(**over):
    """Reply shape of the pool's `pick_owner_session` (recorded for real, values replaced with fakes)."""
    reply = {"rc": 0, "result": {"family": "claude", "name": "claude_all", "ok": True, "email": "me@example.com",
                                 "login": {"ok": True, "kind": "ok", "reason": "setup-token present"},
                                 "pick": {"reason": "most-headroom 78%", "degraded": False}},
             "remote": {"env": {"ANTHROPIC_API_KEY": "", "CLAUDE_CONFIG_DIR": "~/.claude_all"},
                        "env_from_files": {"CLAUDE_CODE_OAUTH_TOKEN": "~/.claude_all/.oauth-token"},
                        "usable_remotely": True, "why": ""}}
    for path, value in over.items():
        node = reply
        *parents, last = path.split("__")
        for key in parents:
            node = node[key]
        node[last] = value
    return reply


def _account(**over):
    return dict(A.parse(_reply()), **over)


def _req(tmp_path, **over):
    req = {"label": "main", "dir": str(tmp_path / "cc"), "default_dir": "~/cc", "sid": "sid-1",
           "resume": False, "account": _account(), "gen": "g1"}
    return dict(req, **over)


# ---------------------------------------------------------------- pool reply

def test_parse_gives_paths_never_secrets():
    got = A.parse(_reply())
    assert got["name"] == "claude_all" and got["config_dir"] == "~/.claude_all"
    assert got["token_files"] == {"CLAUDE_CODE_OAUTH_TOKEN": "~/.claude_all/.oauth-token"}
    assert got["unset"] == ["ANTHROPIC_API_KEY"] and got["env"] == {} and got["warning"] == ""


def test_parse_leaves_default_config_dir_unset(home):
    # Red if: the default dir is set explicitly in CLAUDE_CONFIG_DIR too (claude would use a different .claude.json)
    assert A.parse(_reply(remote__env={"CLAUDE_CONFIG_DIR": "~/.claude"}))["config_dir"] == ""


def test_parse_degraded_pick_warns_but_opens():
    got = A.parse(_reply(result__pick={"reason": "all rate limited", "degraded": True}))
    assert "all rate limited" in got["warning"]


@pytest.mark.parametrize("over,why", [
    ({"result__login": {"ok": False, "reason": "token expired"}}, "token expired"),
    ({"result__login": {}}, "not logged in"),
    ({"result__login": {"ok": None}}, "not logged in"),
    ({"remote__usable_remotely": False, "remote__why": "this machine does not accept claude"}, "not accept claude"),
    ({"remote__env_from_files": {}}, "credential location"),
    ({"rc": 1, "result__error": "all accounts disabled"}, "all accounts disabled"),
    ({"result__name": "../x"}, "no account name"),
    ({"remote": None}, "no remote"),
])
def test_parse_refuses_anything_that_would_open_logged_out(over, why):
    # Red if: any one is let through = may open a logged-out session
    with pytest.raises(T.Refused, match=why):
        A.parse(_reply(**over))


def test_ask_goes_through_broker_without_secrets():
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, script=kw["input"])
        return _done(out=json.dumps({"ok": True, "reply": _reply()}) + "\n")

    assert A.ask("server-remote", "~/Personal/Gideon", "mac", run=run)["name"] == "claude_all"
    req = json.loads(base64.b64decode(seen["argv"][-1].split()[-1]))
    assert req == {"tool": "pick_owner_session", "args": {"machine": "mac"}}
    assert seen["argv"][-2] == "server-remote" and seen["argv"][-1].startswith("cd Personal/Gideon && ")
    A.ask("server-remote", "~/Personal/Gideon", "rusty", "claude", run=run)
    assert json.loads(base64.b64decode(seen["argv"][-1].split()[-1]))["tool"] == "account_env"


@pytest.mark.parametrize("result,why", [
    (_done(out=json.dumps({"ok": False, "error": "pool unreachable: cannot connect"})), "pool unreachable"),
    (_done(rc=255, err="ssh: connect to host x port 22: Operation timed out"), "Operation timed out"),
    (subprocess.TimeoutExpired("ssh", 60), "TimeoutExpired"),
])
def test_ask_says_why_pool_is_unreachable(result, why):
    def run(argv, **kw):
        if isinstance(result, Exception):
            raise result
        return result

    with pytest.raises(T.Refused, match=why):
        A.ask("server-remote", "~/Personal/Gideon", "mac", run=run)


def test_broker_script_compiles_and_rejects_bad_name():
    compile(A.BROKER, "broker", "exec")
    with pytest.raises(T.Refused):
        A.ask("h", "r", "mac", "a b; id", run=lambda *a, **k: pytest.fail("must not be sent"))


# ---------------------------------------------------------------- target machine

def test_login_env_refuses_missing_or_empty_token(home):
    # Red if: opens although the token file is empty / missing
    (home / ".claude_all/.oauth-token").write_text("  \n")
    with pytest.raises(T.Refused, match="not opening a session without a login"):
        T.login_env(_account())
    (home / ".claude_all/.oauth-token").unlink()
    with pytest.raises(T.Refused, match="missing or empty"):
        T.login_env(_account())


def test_pane_script_really_runs_with_pool_login(home, monkeypatch):
    """Really run the generated sh: claude sees the pool account's dir and token, the inherited API key is cleared."""
    fake = home / "fakeagent"
    fake.write_text('#!/bin/sh\necho "args=$*"\necho "dir=$CLAUDE_CONFIG_DIR"\n'
                    'echo "tok=$CLAUDE_CODE_OAUTH_TOKEN"\necho "key=${ANTHROPIC_API_KEY-unset}"\n')
    fake.chmod(0o755)
    monkeypatch.setattr(T, "_which", lambda name: str(fake))
    script = T.pane_script(_req(home))
    assert SECRET not in script        # Red if: the token is concatenated into the script (shows up in ps / tmux command lines)
    out = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True,
                         env={"HOME": str(home), "ANTHROPIC_API_KEY": "leftover"}).stdout
    assert "args=--session-id sid-1 --name main" in out
    assert f"dir={home}/.claude_all" in out and f"tok={SECRET}" in out and "key=unset" in out


class Tmux:
    """Fake tmux: records what was called, answers by whether the session exists."""

    def __init__(self, alive=False, clients="", capture_rc=0, new_rc=0, gen="g1", late_client=False):
        self.alive, self.clients, self.capture_rc, self.new_rc, self.calls = alive, clients, capture_rc, new_rc, []
        self.gen, self.late_client = gen, late_client

    def __call__(self, argv, **kw):
        verb = next(a for a in argv[3:] if a in ("has-session", "new-session", "list-clients", "display-message",
                                                  "capture-pane", "if-shell", "kill-session"))
        self.calls.append((verb, argv))
        if verb == "has-session":
            return _done() if self.alive else _done(1, err="can't find session: ws-main")
        if verb == "kill-session":
            self.alive = False
            return _done()
        if verb == "new-session":
            self.alive = self.new_rc == 0
            self.gen = argv[-1]
            return _done(self.new_rc, err="boom" if self.new_rc else "")
        if verb == "list-clients":
            return _done(out=self.clients)
        if verb == "display-message":
            return _done(out=self.gen + "\n")
        if verb == "capture-pane":
            if self.late_client:
                self.clients = "/dev/ttys009: ws-main\n"       # a new tab attached while the screen was being saved
            return _done(self.capture_rc, out="last screen\n")
        condition = argv[argv.index("-t") + 2]
        assert "#{==:#{@cc_gen},%s}" % self.gen in condition and "session_attached" in condition
        self.alive = bool(self.clients)
        return _done()

    def verbs(self):
        return [v for v, _ in self.calls]


def test_start_creates_session_and_remembers_it(home):
    tmux = Tmux()
    assert T.start(_req(home), tmux, sleep=lambda s: None) == {"created": True, "gen": "g1"}
    argv = next(a for v, a in tmux.calls if v == "new-session")
    assert argv[-5:] == ["set-option", "-t", "=ws-main:", "@cc_gen", "g1"] and argv[-6] == ";"
    assert argv[argv.index("-s") + 1] == "ws-main" and not any(SECRET in a for a in argv)
    state = json.loads((home / ".local/state/gideon/cc_open/main.json").read_text())
    assert state == {"sid": "sid-1", "account": "claude_all", "config_dir": "~/.claude_all",
                     "dir": os.path.realpath(home / "cc"), "gen": "g1"}


def test_start_reuses_session_another_tab_made(home):
    tmux = Tmux(alive=True, gen="other")
    assert T.start(_req(home), tmux) == {"created": False, "gen": "other"} and "new-session" not in tmux.verbs()


def test_start_does_not_touch_tmux_without_login(home):
    (home / ".claude_all/.oauth-token").unlink()
    tmux = Tmux()
    with pytest.raises(T.Refused):
        T.start(_req(home), tmux, sleep=lambda s: None)
    assert "new-session" not in tmux.verbs()


def test_start_failure_is_reported(home):
    out = T.handle(dict(_req(home), op="start"), Tmux(new_rc=1), sleep=lambda s: None)
    assert out["ok"] is False and "boom" in out["error"]


def test_session_that_cannot_be_recorded_is_not_left_running(home, monkeypatch):
    # Red if: the record write fails but the session stays alive: the next tab reattaches, and afterwards the tool resumes by the old record and loses this conversation
    def full(req):
        raise OSError("disk full")

    monkeypatch.setattr(T, "save_state", full)
    tmux = Tmux()
    out = T.handle(dict(_req(home), op="start"), tmux, sleep=lambda s: None)
    assert out["ok"] is False and "cannot write" in out["error"] and not tmux.alive and "kill-session" in tmux.verbs()


def test_default_config_dir_is_recognised_on_the_target(home):
    # Red if: the pool gives the target's default dir as an absolute path -> not recognized against the MacBook's home, CLAUDE_CONFIG_DIR set explicitly
    (home / ".claude").mkdir()
    env = T.login_env(_account(config_dir=str(home / ".claude")))[1]
    assert "CLAUDE_CONFIG_DIR" not in env
    assert T.login_env(_account())[1]["CLAUDE_CONFIG_DIR"] == str(home / ".claude_all")


def test_probe_resumes_only_same_dir_with_transcript(home):
    T.save_state(_req(home, dir=str(home / "cc")))
    (home / "cc").mkdir()
    assert T.probe("main", "", "~/cc", True, Tmux())["resume"] is False      # not talked yet: no conversation file
    proj = home / ".claude_all/projects/-x"
    proj.mkdir(parents=True)
    (proj / "sid-1.jsonl").write_text("{}")
    got = T.probe("main", "", "~/cc", True, Tmux())
    assert got["resume"] and got["sid"] == "sid-1" and got["account"] == "claude_all"
    (home / "other").mkdir()
    other = T.probe("main", "~/other", "~/cc", True, Tmux())
    assert other["resume"] is False and other["sid"] != "sid-1" and other["account"] == ""


def _talk(home, sid):
    proj = home / ".claude_all/projects/-x"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / (sid + ".jsonl")).write_text("{}")


def test_start_refuses_a_probe_another_tab_has_outdated(home):
    # Red if: another tab opens and closes while waiting for the pool after probing, and this one overwrites the newer resume record with a stale session id
    seen = T.probe("main", "", "~/cc", True, Tmux())["seen"]
    T.start(_req(home, sid="other-tab", gen="g2", seen=seen), Tmux(), sleep=lambda s: None)
    tmux = Tmux()
    assert T.start(_req(home, seen=seen), tmux, sleep=lambda s: None)["stale"] is True
    assert "new-session" not in tmux.verbs() and T.read_state("main")["sid"] == "other-tab"
    fresh = T.probe("main", "", "~/cc", True, Tmux())["seen"]
    assert T.start(_req(home, seen=fresh), Tmux(), sleep=lambda s: None) == {"created": True, "gen": "g1"}


@pytest.mark.parametrize("answer", [_done(out="\n"), _done(1, err="can't find session: ws-main")])
def test_probe_survives_a_session_exiting_while_asked(home, answer):
    # Red if: the session is found, then exits while the mark is asked -> the flow stops with an error, or connects with an empty mark
    tmux, asked = Tmux(alive=True), []

    def run(argv, **kw):
        if "display-message" in argv:
            tmux.alive = False
            asked.append(1)
            return answer
        return tmux(argv, **kw)

    got = T.probe("main", "", "~/cc", True, run)
    assert asked and got["live"] is False and got["gen"] == ""


def test_probe_reports_the_mark_of_the_last_session_it_built(home):
    T.save_state(_req(home, gen="g7"))
    assert T.probe("main", "", "~/cc", True, Tmux())["started"] == "g7"


def test_close_holds_the_start_lock_until_the_screen_is_saved(home, monkeypatch):
    # Red if: a new session can start between checking the mark and capturing the screen -> the old watcher saves the new screen over the old snapshot
    held, depth = [], []
    real = T._starting

    @contextlib.contextmanager
    def spy(label):
        with real(label):
            depth.append(1)
            yield
            depth.pop()

    monkeypatch.setattr(T, "_starting", spy)
    tmux = Tmux(alive=True)

    def run(argv, **kw):
        if "capture-pane" in argv:
            held.append(bool(depth))
        return tmux(argv, **kw)

    assert _close(run) == "closed" and held == [True]


def test_close_waits_for_a_start_in_flight(home):
    # Red if: returns gone while the session is half started -> the one created afterwards is never reaped
    got, holding, release = [], threading.Event(), threading.Event()

    def start_in_flight():
        with T._starting("main"):
            holding.set()
            release.wait(10)

    first = threading.Thread(target=start_in_flight)
    first.start()
    assert holding.wait(10)
    closer = threading.Thread(target=lambda: got.append(_close(Tmux())))
    closer.start()
    closer.join(0.5)
    waiting = closer.is_alive()
    release.set()
    first.join(10)
    closer.join(10)
    assert waiting and got == ["gone"]


def test_labels_differing_only_in_case_never_share_files(home):
    # Red if: macOS file names are case-insensitive, Foo / foo read each other's session id and account
    names = [T.file_name(x) for x in ("foo", "Foo", "fOo", "FOO")]
    assert len({n.lower() for n in names}) == 4 and names[0] == "foo"
    T.save_state(_req(home, label="Foo", sid="upper"))
    T.save_state(_req(home, label="foo", sid="lower"))
    assert T.read_state("Foo")["sid"] == "upper" and T.read_state("foo")["sid"] == "lower"
    with F.one_tab("Foo"), F.one_tab("foo"):
        pass


@pytest.mark.parametrize("remote", [True, False])
def test_a_start_that_never_talked_keeps_the_previous_conversation(home, remote):
    # Red if: starting in another dir fails (claude did not stay up / closed without talking) and the original conversation entry is pushed out
    for name in ("a", "b", "c"):
        (home / name).mkdir()

    def launch(sid, folder):
        req = _req(home, sid=sid, dir=str(home / folder), seen=T._load("main")[1])
        if remote:
            T.start(req, Tmux(), sleep=lambda s: None)
        else:
            F.run_local_claude(req, lambda *a, **k: _done(1), check=lambda *a, **k: _done(out="{}"))

    def probe(folder=""):
        return T.probe("main", folder, "~/cc", remote, Tmux())

    launch("sid-a", "a")
    _talk(home, "sid-a")
    launch("sid-b", "b")
    launch("sid-c", "c")
    back = probe()
    assert back["resume"] and back["sid"] == "sid-a" and back["dir"] == os.path.realpath(home / "a")
    assert probe("~/a")["sid"] == "sid-a"
    other = probe("~/c")                                    # asked for another directory explicitly: do so
    assert other["dir"] == os.path.realpath(home / "c") and not other["resume"]
    _talk(home, "sid-c")                                    # talked: now it is this label's current conversation
    assert probe()["sid"] == "sid-c"


def test_probe_remembers_custom_dir_and_refuses_missing_one(home):
    (home / "work").mkdir()
    T.save_state(_req(home, dir=str(home / "work")))
    assert T.probe("main", "", "~/cc", True, Tmux())["dir"] == os.path.realpath(home / "work")
    assert T.handle({"op": "probe", "label": "x", "dir": "nope", "default_dir": "~/cc"}, Tmux())["ok"] is False


@pytest.mark.parametrize("label", ["a b", "../x", "x;id", "", "ok\n"])
def test_label_is_the_boundary_for_kill(label):
    tmux = Tmux(alive=True)
    assert T.handle({"op": "close", "label": label, "gen": "g1"}, tmux)["ok"] is False and tmux.calls == []


def _close(tmux, gen="g1"):
    return T.close("main", gen, tmux, sleep=lambda s: None)


def test_close_kills_only_when_nobody_attached_and_keeps_a_snapshot(home):
    assert _close(Tmux(alive=True)) == "closed"
    assert (home / ".claude/cc-pane-snapshots/ws-main.last.txt").read_text() == "last screen\n"
    attached = Tmux(alive=True, clients="/dev/ttys001: ws-main\n")
    assert _close(attached) == "kept-clients" and "if-shell" not in attached.verbs()
    broken = Tmux(alive=True, capture_rc=1)
    assert _close(broken) == "kept-snapshot-failed" and "if-shell" not in broken.verbs()
    assert _close(Tmux()) == "gone"


def test_close_never_takes_a_newer_or_just_joined_session(home):
    # Red if: kill by label name: an old watcher retrying closes a later same-named session / a tab that attached while saving the screen gets cut
    newer = Tmux(alive=True, gen="g2")
    assert _close(newer) == "kept-other-session" and "if-shell" not in newer.verbs()
    late = Tmux(alive=True, late_client=True)
    assert _close(late) == "kept-clients" and late.alive
    assert T.handle({"op": "close", "label": "main", "gen": "x},#{"}, Tmux(alive=True))["ok"] is False
    manual = Tmux(alive=True, gen="")          # a same-named session built by hand has no mark
    assert T.handle({"op": "close", "label": "main", "gen": ""}, manual)["ok"] is False and manual.calls == []


def test_pane_script_stops_if_token_vanishes(home, monkeypatch):
    fake = home / "fakeagent"
    fake.write_text("#!/bin/sh\necho STARTED\n")
    fake.chmod(0o755)
    monkeypatch.setattr(T, "_which", lambda name: str(fake))
    script = T.pane_script(_req(home))
    (home / ".claude_all/.oauth-token").unlink()          # gone only after the pre-check
    r = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, input="\n",
                       env={"HOME": str(home)})
    assert r.returncode == 1 and "STARTED" not in r.stdout and "not opening a session without a login" in r.stdout


def test_leftover_endpoint_overrides_are_cleared(home):
    unset = T.login_env(_account())[0]
    assert {"ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS", "CLAUDE_CODE_USE_BEDROCK"} <= set(unset)


def test_second_local_tab_with_same_label_is_refused_before_probing(home):
    # Red if: the lock is taken after the probe -> the second tab overwrites the first's resume record with an old session id
    w = World(machine="mac")
    with F.one_tab("main"):
        assert F.run_flow(w.deps, "main", "", "") == 1
        assert w.ops == [] and any("open in another tab" in s for s in w.said)
        assert F.run_flow(w.deps, "other", "", "") == 0


def test_call_target_ships_the_script_and_marks_network_failures():
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, script=kw["input"])
        return _done(out='{"ok": true, "live": false}\n')

    assert F.call_target("rusty", {"op": "probe"}, run)["ok"]
    assert seen["argv"][-2] == "rusty" and seen["argv"][-1].startswith("python3 - ")
    assert "def handle(" in seen["script"]
    down = F.call_target("rusty", {"op": "probe"}, lambda *a, **k: _done(255, err="timed out"))
    assert down["down"] is True and "timed out" in down["error"]


@pytest.mark.skipif(not os.path.exists("/bin/zsh"), reason="no zsh here")
@pytest.mark.parametrize("attach_rc,session_left,rc", [(0, False, 0), (75, True, 75), (1, False, 75), (1, True, 1)])
def test_attach_checks_the_mark_and_joins_in_one_tmux_command(tmp_path, attach_rc, session_left, rc):
    # Red if: checking @cc_gen and attach are two tmux calls (a same-name rebuild in between connects the wrong generation); the last session exiting before connect counts as a connect failure
    fake = tmp_path / "tmux"
    fake.write_text('#!/bin/sh\nfor a in "$@"; do echo "$a" >> "%s/argv"; done\n'
                    'case "$*" in *has-session*) exit %d;; esac\nexit %d\n'
                    % (tmp_path, 0 if session_left else 1, attach_rc))
    fake.chmod(0o755)
    remote = F.attach_argv("server-remote", "main", "g1")[-1].replace(
        'export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"; ', "")
    r = subprocess.run(["/bin/zsh", "-f", "-c", remote], capture_output=True, text=True,
                       env={"HOME": str(tmp_path), "PATH": f"{tmp_path}:/usr/bin:/bin"})
    assert r.returncode == rc, r.stderr
    argv = (tmp_path / "argv").read_text().splitlines()
    assert argv[:10] == ["-u", "-L", "agent", "if-shell", "-F", "-t", "=ws-main:", "#{==:#{@cc_gen},g1}",
                         "attach-session -t '=ws-main'", "run-shell 'exit 75'"]
    assert "display-message" not in argv
    with pytest.raises(T.Refused):
        F.attach_argv("h", "main", "x},#{")


def test_attach_command_survives_a_zsh_login_shell(tmp_path):
    """Real bug (rusty's login shell is zsh): a bare `=ws-x` is expanded as a command path -> `ws-x not found`."""
    remote = F.attach_argv("rusty", "gbtest")[-1]
    assert "exec tmux " in remote
    r = subprocess.run(["/bin/zsh", "-f", "-c", remote.replace("exec tmux ", "printf '%s\\n' ")],
                       capture_output=True, text=True, env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    assert r.returncode == 0 and r.stdout.split()[-1] == "=ws-gbtest", r.stderr


def test_target_script_stays_runnable_on_the_oldest_python_there():
    # rusty's python3 over non-interactive ssh is 3.9: red = uses 3.10+ syntax
    import ast
    ast.parse(F.TARGET_SOURCE.read_text(encoding="utf-8"), feature_version=(3, 9))


def test_local_claude_gets_pool_login(home, monkeypatch):
    seen = {}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "leftover")

    def run(argv, cwd, env):
        seen.update(argv=argv, cwd=cwd, env=env)
        return _done()

    assert F.run_local_claude(_req(home, resume=True), run, check=lambda *a, **k: _done(out="{}")) == 0
    assert seen["argv"][1:] == ["--resume", "sid-1", "--name", "main"]
    assert seen["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == SECRET and "ANTHROPIC_API_KEY" not in seen["env"]
    assert seen["env"]["CLAUDE_CONFIG_DIR"] == str(home / ".claude_all")
    assert seen["cwd"] == os.path.realpath(home / "cc")


def _status(**over):
    return json.dumps(dict({"loggedIn": True, "authMethod": "claude.ai", "email": "me@example.com",
                            "loginExpiresAt": "2999-01-01T00:00:00.000Z"}, **over))


def test_local_claude_prefers_the_dirs_own_valid_login(home):
    # Red if: a valid full local login still gets the setup-token injected (Remote Control is lost; measured)
    seen = {}

    def run(argv, cwd, env):
        seen.update(env)
        return _done()

    F.run_local_claude(_req(home), run, check=lambda argv, **k: _done(out=_status()))
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen and seen["CLAUDE_CONFIG_DIR"] == str(home / ".claude_all")


@pytest.mark.parametrize("out", [
    _status(loginExpiresAt="2000-01-01T00:00:00Z"), _status(email="other@example.com"),
    _status(loggedIn=False), _status(authMethod="oauth_token"), _status(loginExpiresAt=None), "not json",
])
def test_unusable_own_login_falls_back_to_pool_token(out):
    # Red if: any one is taken as usable = opens a logged-out session, or the wrong account
    assert F.native_login("x", {}, "me@example.com", run=lambda *a, **k: _done(out=out)) is False
    assert F.native_login("x", {}, "me@example.com", run=lambda *a, **k: _done(out=_status())) is True
    assert F.native_login("x", {}, "", run=lambda *a, **k: _done(out=_status(email=""))) is False


# ---------------------------------------------------------------- graph

CONFIG = {"default_dir": "~/cc", "broker_ssh": "b", "broker_repo": "r", "rex_session": "cc",
          "machine": {"mac": {"ssh": "", "pool": "mac", "short": "mac"},
                      "server": {"ssh": "server-remote", "pool": "server", "short": "srv"}}}


class World:
    def __init__(self, machine="server", probes=(), start=None, pool=None, attach=(0,), local=0, lasts=60):
        self.probes = list(probes) or [self.probe()]
        self.start_out = start or {"ok": True}
        self.pool_out, self.attach_exs, self.local_rc = pool, list(attach), local
        self.said, self.ops, self.pooled, self.watched, self.slept = [], [], [], [], []
        self.now, self.lasts, self.starts = 0.0, lasts, []
        self.deps = F.Deps(config=CONFIG, machine=machine, say=self.said.append, target=self.target, pool=self.pool,
                           connect=self.connect, local=self.local, watch=lambda label, gen: self.watched.append(gen),
                           sleep=self.slept.append, clock=lambda: self.now)

    @staticmethod
    def probe(**over):
        return dict({"ok": True, "live": False, "dir": "/h/cc", "resume": False, "sid": "s", "account": "",
                     "home_dir": ""}, **over)

    def target(self, host, req):
        self.ops.append(req["op"])
        if req["op"] == "probe":
            return self.probes.pop(0) if len(self.probes) > 1 else self.probes[0]
        self.starts.append((req["gen"], list(self.watched)))
        if isinstance(self.start_out, list):
            return self.start_out.pop(0) if len(self.start_out) > 1 else self.start_out[0]
        return self.start_out

    def pool(self, ssh, repo, machine, name):
        self.pooled.append((machine, name))
        if isinstance(self.pool_out, Exception):
            raise self.pool_out
        return _account()

    def connect(self, argv):
        self.now += self.lasts
        return _done(self.attach_exs.pop(0) if len(self.attach_exs) > 1 else self.attach_exs[0])

    def local(self, req):
        self.ops.append("local")
        return self.local_rc

    def trace(self, label="main", directory="", want=""):
        return FG.trace(F.build(F.Flow(self.deps)), {"label": label, "dir": directory, "want_account": want},
                        config={"recursion_limit": 100})


def test_live_session_attaches_without_asking_the_pool():
    w = World(probes=[World.probe(live=True)])
    final, path = w.trace()
    assert path == ["probe", "attach"] and w.pooled == [] and w.watched == []


def test_pool_unreachable_opens_nothing():
    # Red if: goes on to start a session with the pool unreachable
    w = World(pool=T.Refused("pool unreachable: cannot connect"))
    final, path = w.trace()
    assert path == ["probe", "account", "fail"] and w.ops == ["probe"] and final["rc"] == 1
    assert any("pool unreachable" in s for s in w.said)


def test_new_session_then_drop_and_reconnect():
    w = World(probes=[World.probe(), World.probe(ok=False, down=True, error="cannot connect"), World.probe(live=True)],
              attach=(255, 0))
    final, path = w.trace()
    assert path == ["probe", "account", "start", "attach", "wait", "probe", "wait", "probe", "attach"]
    assert w.ops.count("start") == 1 and w.slept == [2, 2] and final["rc"] == 0
    gen, watched_before = w.starts[0]
    assert watched_before == [gen]          # Red if: the watcher starts only after start: a tab closed halfway has nobody to reap


def test_session_swapped_before_attach_is_probed_again():
    w = World(probes=[World.probe(live=True, gen="a"), World.probe(live=True, gen="b")], attach=(75, 0))
    final, path = w.trace()
    assert path == ["probe", "attach", "probe", "attach"] and w.watched == ["a", "b"] and final["rc"] == 0
    stuck = World(probes=[World.probe(live=True, gen="a")], attach=(75,))
    assert stuck.trace()[1][-1] == "fail"


def test_start_lost_to_network_goes_back_to_probe():
    # Red if: a disconnect while starting is treated as failure at once: the remote may already have started it
    w = World(probes=[World.probe(), World.probe(live=True, gen="z")], start={"ok": False, "down": True, "error": "x"})
    final, path = w.trace()
    assert path == ["probe", "account", "start", "wait", "probe", "attach"] and final["rc"] == 0


@pytest.mark.parametrize("lasts", [25, 35, 44])
def test_never_connected_gives_up_instead_of_looping(lasts):
    # Red if: the first ssh 255 counts as "was connected", or a drop after 30~45 s resets the count -> retries forever without ever connecting
    w = World(probes=[World.probe(), World.probe(live=True)], attach=(255,), lasts=lasts)
    final, path = w.trace()
    assert path[-1] == "fail" and path.count("attach") == 3 and final["rc"] != 0
    down = World(probes=[World.probe(), World.probe(ok=False, down=True, error="x")], attach=(255,), lasts=1)
    assert down.trace()[1][-1] == "fail"


def test_repeated_start_timeouts_keep_one_watcher():
    # Red if: a new mark per retry -> one more watcher process each time, piling up until the tab exits
    lost = {"ok": False, "down": True, "error": "timeout"}
    w = World(probes=[World.probe(live=True, gen="a"), World.probe()], attach=(255, 0),
              start=[lost] * 5 + [{"ok": True}])
    final, path = w.trace()
    assert path.count("start") == 6 and final["rc"] == 0
    assert len(w.watched) == 2 and w.watched[0] == "a" and {gen for gen, _ in w.starts} == {w.watched[1]}


def test_a_rebuilt_session_gets_a_new_mark():
    # Red if: a mark confirmed created is used again -> another tab's watcher of the old session closes the rebuilt one as old
    w = World(attach=(75, 0))
    w.trace()
    assert len(w.starts) == 2 and w.starts[0][0] != w.starts[1][0]
    lost = {"ok": False, "down": True, "error": "timeout"}       # start timed out but it was created: seen by the probe, so it counts as used
    w = World(start=[lost, {"ok": True}], attach=(75, 0))
    real = w.target

    def target(host, req):
        if req["op"] == "probe" and len(w.starts) == 1 and not w.seen_live:
            w.seen_live = True
            w.ops.append("probe")
            return World.probe(live=True, gen=w.starts[0][0])
        return real(host, req)

    w.seen_live, w.deps.target = False, target
    w.trace()
    assert len(w.starts) == 2 and w.starts[0][0] != w.starts[1][0]


@pytest.mark.parametrize("resolved,warned", [("/remote/home/p", False), ("/remote/home/q", True)])
def test_live_session_compares_dirs_as_the_target_resolved_them(resolved, warned):
    # Red if: `~/p` resolved with the MacBook home is compared with the remote path -> "use another label" shown although it is the current directory
    w = World(probes=[World.probe(live=True, dir=resolved, home_dir="/remote/home/p")])
    w.trace(directory="~/p")
    assert any("directory argument has no effect" in line for line in w.said) is warned


def test_a_lost_start_reply_still_retires_the_mark():
    # Red if: session created, reply lost, exits before the next probe -> the retry keeps the old mark and another tab's old watcher closes the new session
    lost = {"ok": False, "down": True, "error": "timeout"}
    w = World(start=[lost, {"ok": True}])
    real = w.target
    w.deps.target = lambda host, req: dict(
        real(host, req), **({"started": w.starts[0][0]} if req["op"] == "probe" and w.starts else {}))
    w.trace()
    assert len(w.starts) == 2 and w.starts[0][0] != w.starts[1][0]


@pytest.mark.parametrize("ssh_up,end", [(True, "attach"), (False, "fail")])
def test_a_drop_right_after_connecting_keeps_retrying(ssh_up, end):
    # Red if: a disconnect within 45 s after the first connect counts as "never connected" and gives up after two retries
    down = World.probe(ok=False, down=True, error="x")
    w = World(probes=[World.probe(live=True), down, down, down, down, World.probe(live=True)], attach=(255, 0), lasts=30)
    plain, marks = w.connect, []

    def connect(argv):
        mark = shlex.split(next(a for a in argv if a.startswith("LocalCommand="))[len("LocalCommand="):])[-1]
        marks.append(mark)
        if ssh_up:
            Path(mark).write_text("")
        return plain(argv)

    w.deps.connect = connect
    assert w.trace()[1][-1] == end and not os.path.exists(marks[0])


def test_stale_probe_is_probed_again_then_gives_up():
    stale = {"ok": True, "stale": True, "gen": ""}
    w = World(start=[stale, {"ok": True}])
    final, path = w.trace()
    assert path == ["probe", "account", "start", "probe", "account", "start", "attach"] and final["rc"] == 0
    stuck = World(start=stale).trace()[1]
    assert stuck[-1] == "fail" and stuck.count("start") == 3 and "attach" not in stuck


def test_resume_keeps_the_pinned_account():
    w = World(probes=[World.probe(resume=True, account="claude")])
    w.trace(want="claude_all")
    assert w.pooled == [("server", "claude")] and any("pinned to account claude" in s for s in w.said)


@pytest.mark.parametrize("kw", [
    {"start": {"ok": False, "error": "tmux failed to start the session"}},
    {"attach": (1,)},
    {"probes": [{"ok": False, "down": True, "error": "cannot connect"}]},        # never connected: no endless retry
])
def test_failures_stop_at_fail(kw):
    final, path = World(**kw).trace()
    assert path[-1] == "fail" and final["rc"] != 0


def test_mac_runs_claude_locally_and_reports_bad_exit():
    w = World(machine="mac")
    final, path = w.trace()
    assert path == ["probe", "account", "start", "launch"] and w.ops == ["probe", "local"] and w.watched == []
    assert World(machine="mac", local=1).trace()[1][-1] == "fail"


def test_routes_cover_every_edge_and_doc_matches():
    paths = [World(probes=[World.probe(live=True, gen="a"), World.probe(live=True, gen="b")], attach=(75, 0)).trace()[1],
             World(probes=[World.probe(), World.probe(live=True)], start={"ok": False, "down": True}).trace()[1]]
    for w in (World(probes=[World.probe(live=True)]), World(pool=T.Refused("x")),
              World(probes=[World.probe(), World.probe(ok=False, down=True), World.probe(live=True)],
                    attach=(255, 0)),
              World(start={"ok": False}), World(attach=(1,)), World(machine="mac"), World(machine="mac", local=1),
              World(probes=[{"ok": False, "error": "x"}]),
              World(start=[{"ok": True, "stale": True}, {"ok": True}])):
        paths.append(w.trace()[1])
    app = F.build(F.Flow(World().deps))
    assert FG.missing_edges(app, paths) == []
    assert FG.doc_problem(app, ROOT / "docs/design/cc-open.md", "cc-open") is None


def test_run_flow_returns_exit_code():
    assert F.run_flow(World(probes=[World.probe(live=True)]).deps, "main", "", "") == 0


# ---------------------------------------------------------------- Rex and the command line

def _rex(sessions, clients=True):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        args = argv[1:]
        if args[:1] == ["ls"]:
            return _done(out=json.dumps({"sessions": sessions}))
        if args[:1] == ["run"]:
            return _done(out=json.dumps({"window_id": "window:2"}))
        if args[:1] == ["new"]:
            return _done(out=json.dumps({"session_id": "session:9", "initial_windows": [{"window_id": "window:9"}]}))
        if args[:2] == ["client", "list"]:
            apps = [{"client_id": "client:app", "info": {"kind": "app"}}] if clients else []
            return _done(out=json.dumps({"clients": apps}))
        return _done()

    return run, calls


def test_open_tab_reuses_rex_session_and_switches_to_it():
    run, calls = _rex([{"label": "cc", "session_id": "session:1"}])
    got = R.open_tab(["py", "x"], "main · srv", "cc", run=run, exe="rex", sleep=lambda s: None)
    assert got == {"session_id": "session:1", "window_id": "window:2", "shown": True}
    assert calls[1] == ["rex", "run", "-s", "session:1", "--interactive", "--json", "--", "py", "x"]
    assert ["rex", "do", "-C", "client:app", "session.select", "session_id=session:1", "window_id=window:2"] in calls


def test_open_tab_creates_session_first_time_and_can_stay_in_background():
    run, calls = _rex([])
    got = R.open_tab(["py"], "t", "cc", run=run, exe="rex", focus=False)
    assert got["window_id"] == "window:9" and calls[1][:3] == ["rex", "new", "cc"]
    assert not any("do" in c or "/usr/bin/open" in c for c in calls)


def test_open_tab_failure_and_missing_rex():
    with pytest.raises(T.Refused, match="Rex is not installed"):
        R.binary(exists=lambda p: False)
    with pytest.raises(T.Refused, match="server not running"):
        R.open_tab(["x"], "t", "cc", run=lambda *a, **k: _done(1, err="server not running"), exe="rex")

    def slow(argv, **kw):                      # tab opened, rename timed out -> still counts as opened (else a retry opens another)
        if argv[1] == "window":
            raise subprocess.TimeoutExpired("rex", 30)
        return _rex([])[0](argv, **kw)

    assert R.open_tab(["x"], "t", "cc", run=slow, exe="rex")["window_id"] == "window:9"


def test_open_builds_the_tab_command():
    seen = {}
    C.cmd_open(CONFIG, "server", "fix bug!", "claude", "~/w",
               open_tab=lambda command, title, session, focus: seen.update(c=command, t=title, s=session))
    assert seen["c"][2:] == ["tab", "--machine", "server", "--label", "fix-bug", "--account", "claude", "--dir", "~/w"]
    assert seen["t"] == "fix-bug · srv" and seen["s"] == "cc"
    assert C.clean_label("") == "main"


def test_watch_detaches_and_reap_waits_for_the_tab(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = {}
    C.watch("server", "main", "g1", popen=lambda argv, **kw: seen.update(argv=argv, kw=kw))
    assert seen["kw"]["start_new_session"] is True       # Red if: same session group as the tab, gets killed with it
    assert seen["argv"][-8:] == ["--machine", "server", "--label", "main", "--gen", "g1", "--pid", str(os.getpid())]
    parents, calls = [7, 7, 1], []
    line = C.cmd_reap(CONFIG, "server", "main", "g1", 7, getppid=lambda: parents.pop(0), sleep=lambda s: None,
                      target=lambda host, req: calls.append((host, req)) or {"ok": True, "result": "closed"})
    assert calls == [("server-remote", {"op": "close", "label": "main", "gen": "g1"})] and line.endswith(":closed")
    later = [{"ok": True, "result": "gone"}, {"ok": True, "result": "closed"}]     # the session is still starting when the tab closes
    assert C.cmd_reap(CONFIG, "server", "main", "g1", 7, getppid=lambda: 1, sleep=lambda s: None,
                      target=lambda h, r: later.pop(0)).endswith(":closed")
    tries = []
    line = C.cmd_reap(CONFIG, "server", "main", "g1", 7, getppid=lambda: 1, sleep=lambda s: None,
                      target=lambda h, r: tries.append(1) or {"ok": False, "down": True, "error": "offline"})
    assert len(tries) == 4 and "kept(offline)" in line       # can't reap, so keep the session, no forcing
    joined = [{"ok": True, "result": "kept-clients"}, {"ok": True, "result": "closed"}]
    # Red if: keeps watching while another tab is still connected -> that tab drops briefly and its working session is closed
    assert C.cmd_reap(CONFIG, "server", "main", "g1", 7, getppid=lambda: 1, sleep=lambda s: None,
                      target=lambda h, r: joined.pop(0)).endswith(":kept-clients") and len(joined) == 1
    waits = []                                             # Red if: not watched long enough, a session created after the tab closed is never reaped
    C.cmd_reap(CONFIG, "server", "main", "g1", 7, getppid=lambda: 1, sleep=waits.append,
               target=lambda h, r: {"ok": True, "result": "gone"})
    assert sum(waits) > 60


def test_hold_waits_only_on_failure():
    asked = []
    C._hold(0, ask=asked.append)
    C._hold(1, ask=asked.append)
    assert len(asked) == 1


def test_main_open_reports_reason(monkeypatch, capsys):
    monkeypatch.setattr(C, "cmd_open", lambda *a, **k: (_ for _ in ()).throw(T.Refused("Rex is not installed on this machine")))
    assert C.main(["open", "mac"]) == 1 and "Rex is not installed" in capsys.readouterr().err


# ---------------------------------------------------------------- entry scripts, config, install

def test_shipped_config_and_raycast_entries():
    config = C.load_config()
    assert set(config["machine"]) == set(C.MACHINES) and "acme" not in json.dumps(config, ensure_ascii=False)
    assert "set -g mouse off" in config["tmux_conf"]
    for name in C.MACHINES:
        script = ROOT / f"services/cc_open/raycast/cc-{name}.sh"
        text = script.read_text(encoding="utf-8")
        assert os.access(script, os.X_OK) and f"# @raycast.title cc:{name}" in text
        assert f'open {name} "${{1:-}}" "${{2:-}}" "${{3:-}}"' in text and "acme" not in text


def test_nothing_depends_on_devharness():
    files = [*(ROOT / "src/gideon/ccopen").glob("*.py"), *(ROOT / "services/cc_open").rglob("*.sh"),
             *(ROOT / "services/cc_open").glob("*.py")]
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert not any(word in text for word in ("acme", "larkx", "poolpick", "cclaunch")), path


def _installer():
    spec = importlib.util.spec_from_file_location("cc_open_install", ROOT / "services/cc_open/install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_install_backs_up_then_restores(tmp_path):
    I = _installer()
    old = tmp_path / "old-repo"
    old.mkdir()
    (old / "cc-mac.sh").write_text("old mac")
    dest = tmp_path / "raycast"
    dest.mkdir()
    (dest / "cc-mac.sh").symlink_to(old / "cc-mac.sh")
    (dest / "cc-server.sh").write_text("hand-placed file")
    (dest / "pod-rusty.sh").write_text("someone else's entry")
    keep = I.install(dest, tmp_path / "bak", stamp="s1")
    assert os.readlink(dest / "cc-mac.sh") == str(I.SOURCE / "cc-mac.sh")
    assert (keep / "cc-mac.sh").read_text() == "old mac" and (dest / "pod-rusty.sh").read_text() == "someone else's entry"
    assert I.install(dest, tmp_path / "bak") is None          # a rerun doesn't back itself up as the original
    (dest / "cc-server.sh.gideon-new").symlink_to(I.SOURCE / "cc-server.sh")     # someone else's file with the same name
    shipped = (I.SOURCE / "cc-server.sh").read_text()
    I.restore(keep, dest)
    assert (I.SOURCE / "cc-server.sh").read_text() == shipped                     # Red if: writes through a leftover symlink into the repo script
    assert os.readlink(dest / "cc-mac.sh") == str(old / "cc-mac.sh")
    assert (dest / "cc-server.sh").read_text() == "hand-placed file" and not (dest / "cc-rusty.sh").exists()


def test_install_and_restore_leave_other_files_alone(tmp_path):
    # Red if: a fixed temp name <entry>.gideon-new (delete then create) -> the user's same-named file is gone, not even in the backup list
    I = _installer()
    dest = tmp_path / "raycast"
    dest.mkdir()
    for name in I.NAMES:
        (dest / name).write_text("orig " + name)
        (dest / (name + ".gideon-new")).write_text("user's " + name)
    keep = I.install(dest, tmp_path / "bak", stamp="s1")
    I.restore(keep, dest)
    assert [(dest / (n + ".gideon-new")).read_text() for n in I.NAMES] == ["user's " + n for n in I.NAMES]
    assert sorted(p.name for p in dest.iterdir()) == sorted([*I.NAMES, *(n + ".gideon-new" for n in I.NAMES)])


def test_concurrent_installs_back_up_only_the_originals(tmp_path, monkeypatch):
    # Red if: no lock -> the second process computes todo from the old dir state and backs up the first's fresh symlink as the original
    I = _installer()
    dest = tmp_path / "raycast"
    dest.mkdir()
    for name in I.NAMES:
        (dest / name).write_text("orig " + name)
    half, go, real, got = threading.Event(), threading.Event(), I._link, {}

    def slow(target, path):
        real(target, path)
        if not half.is_set():                  # the first process installs one and stops
            half.set()
            assert go.wait(10)

    monkeypatch.setattr(I, "_link", slow)
    threads = [threading.Thread(target=lambda s=s: got.__setitem__(s, I.install(dest, tmp_path / "bak", stamp=s)))
               for s in ("s1", "s2")]
    threads[0].start()
    assert half.wait(10)
    threads[1].start()
    threads[1].join(0.5)
    waiting = threads[1].is_alive()
    go.set()
    for thread in threads:
        thread.join(10)
    assert waiting and got["s2"] is None
    I.restore(got["s1"], dest)
    assert [(dest / n).read_text() for n in I.NAMES] == ["orig " + n for n in I.NAMES]


def test_restore_never_lands_on_another_dir(tmp_path, monkeypatch, capsys):
    # Red if: a backup from a custom dir install, only --restore given -> overwrites / deletes same-named entries in the default Raycast dir
    I = _installer()
    monkeypatch.setenv("HOME", str(tmp_path))
    default, custom = tmp_path / ".raycast-scripts", tmp_path / "custom"
    for folder in (default, custom):
        folder.mkdir()
    (default / "cc-mac.sh").write_text("in use in default dir")
    (custom / "cc-mac.sh").write_text("original")
    keep = I.install(custom, tmp_path / "bak", stamp="s1")
    with pytest.raises(ValueError, match="not restoring it onto"):
        I.restore(keep, default)
    assert I.main(["--restore", str(keep)]) == 0                  # no dir given = the one recorded in the backup
    assert (custom / "cc-mac.sh").read_text() == "original" and (default / "cc-mac.sh").read_text() == "in use in default dir"


def test_two_installs_in_the_same_second_get_separate_backups(tmp_path, monkeypatch):
    I = _installer()
    monkeypatch.setattr(I.time, "strftime", lambda fmt: "20260101-000000")
    keeps = []
    for folder in (tmp_path / "a", tmp_path / "b"):
        folder.mkdir()
        keeps.append(I.install(folder, tmp_path / "bak"))
    assert [k.name for k in keeps] == ["20260101-000000", "20260101-000000-02"]


def test_backup_names_of_one_second_sort_in_creation_order(tmp_path, monkeypatch):
    # Red if: -9 sorts after -10 -> a completing install finds the old original first and restores the wrong version
    I = _installer()
    monkeypatch.setattr(I.time, "strftime", lambda fmt: "20260101-000000")
    made = [I._new_backup(tmp_path / "bak", "").name for _ in range(12)]
    assert sorted(made) == made


def test_partial_install_never_borrows_another_dirs_originals(tmp_path):
    # Red if: history backups are searched by file name and another script dir's original goes into this backup -> restores the wrong entry
    I = _installer()
    dest, other = tmp_path / "raycast", tmp_path / "other"
    for folder, mark, stamp in ((dest, "orig ", "s1"), (other, "elsewhere ", "s2")):
        folder.mkdir()
        for name in I.NAMES:
            (folder / name).write_text(mark + name)
        I.install(folder, tmp_path / "bak", stamp=stamp)
    (dest / "cc-rusty.sh").unlink()                              # half installed
    (dest / "cc-rusty.sh").write_text("orig cc-rusty.sh")
    I.restore(I.install(dest, tmp_path / "bak", stamp="s3"), dest)
    assert [(dest / n).read_text() for n in I.NAMES] == ["orig " + n for n in I.NAMES]


def test_half_written_manifest_does_not_block_a_rerun(tmp_path):
    # Red if: stopped while writing the manifest last time -> a rerun parsing the partial manifest just exits
    I = _installer()
    dest = tmp_path / "raycast"
    dest.mkdir()
    for name in I.NAMES:
        (dest / name).write_text("orig " + name)
    I.install(dest, tmp_path / "bak", stamp="s1")
    broken = tmp_path / "bak/s2"
    broken.mkdir()
    (broken / "manifest.json").write_text('{"cc-mac')
    (broken / "dest.txt").write_text(os.path.realpath(dest))
    (dest / "cc-rusty.sh").unlink()
    (dest / "cc-rusty.sh").write_text("orig cc-rusty.sh")
    I.restore(I.install(dest, tmp_path / "bak", stamp="s3"), dest)
    assert [(dest / n).read_text() for n in I.NAMES] == ["orig " + n for n in I.NAMES]


def test_link_to_a_directory_or_unreadable_file_does_not_block_install(tmp_path):
    # Red if: backing up a symlink follows it and copies content -> pointing at a dir / unreadable file, nothing installs at all
    I = _installer()
    dest = tmp_path / "raycast"
    dest.mkdir()
    (tmp_path / "folder").mkdir()
    secret = tmp_path / "unreadable"
    secret.write_text("x")
    secret.chmod(0)
    (dest / "cc-mac.sh").symlink_to(tmp_path / "folder")
    (dest / "cc-server.sh").symlink_to(secret)
    keep = I.install(dest, tmp_path / "bak", stamp="s1")
    I.restore(keep, dest)
    assert os.readlink(dest / "cc-mac.sh") == str(tmp_path / "folder")
    assert os.readlink(dest / "cc-server.sh") == str(secret)


def test_rerun_after_partial_install_keeps_one_complete_backup(tmp_path):
    # Red if: a rerun's backup lacks the original already replaced last time -> restoring from the printed dir is incomplete
    I = _installer()
    dest = tmp_path / "raycast"
    dest.mkdir()
    for name in I.NAMES:
        (dest / name).write_text("orig " + name)
    I.install(dest, tmp_path / "bak", stamp="s1")
    for name in ("cc-server.sh", "cc-rusty.sh"):         # half installed: the last two are still originals
        (dest / name).unlink()
        (dest / name).write_text("orig " + name)
    keep = I.install(dest, tmp_path / "bak", stamp="s2")
    I.restore(keep, dest)
    assert [(dest / n).read_text() for n in I.NAMES] == ["orig " + n for n in I.NAMES]


def test_restore_refuses_foreign_names_and_incomplete_backups(tmp_path):
    # Red if: paths in the manifest are followed (can delete files outside the dir) / delete before copy (the entry is gone when the backup lacks it)
    I = _installer()
    dest, keep = tmp_path / "raycast", tmp_path / "bak"
    dest.mkdir()
    keep.mkdir()
    (tmp_path / "outside").write_text("leave it")
    (dest / "cc-mac.sh").write_text("in use")
    (keep / "dest.txt").write_text(os.path.realpath(dest))
    (keep / "manifest.json").write_text(json.dumps({"../outside": {"file": False}}))
    with pytest.raises(ValueError):
        I.restore(keep, dest)
    (keep / "manifest.json").write_text(json.dumps({"cc-mac.sh": {"file": True}}))
    with pytest.raises(FileNotFoundError):
        I.restore(keep, dest)
    assert (tmp_path / "outside").read_text() == "leave it" and (dest / "cc-mac.sh").read_text() == "in use"
