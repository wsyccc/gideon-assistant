# -*- coding: utf-8 -*-
"""Codex hook trust detection: query()'s JSON-RPC round trip (fake Popen, network sealed) and the pure behavior of
problems()/remedy_toml()/status_line(). Real codex app-server runs are recorded in
docs/design/agent-gate-parity.md and not rerun here (network/subprocess sealed; tests/conftest.py also blocks real codex calls).
"""
from __future__ import annotations

import io

from gideon.dev import codexhooks as CH

CWD = "/home/alex/Personal/Gideon"

HOOK_LIST_OK = (
    '{"id":1,"result":{"userAgent":"codex/1"}}\n'
    '{"method":"remoteControl/status/changed","params":{}}\n'
    '{"id":2,"result":{"data":[{"cwd":"' + CWD + '","hooks":['
    '{"key":"' + CWD + '/.codex/hooks.json:pre_tool_use:0:0","eventName":"preToolUse",'
    '"handlerType":"command","command":"bin/gideon-dev hook codex-pre","matcher":"apply_patch",'
    '"timeoutSec":15,"currentHash":"sha256:aaa","trustStatus":"untrusted",'
    '"sourcePath":"' + CWD + '/.codex/hooks.json"},'
    '{"key":"' + CWD + '/.codex/hooks.json:session_start:0:0","eventName":"sessionStart",'
    '"handlerType":"command","command":"bin/gideon-dev hook session-context","matcher":"*",'
    '"timeoutSec":15,"currentHash":"sha256:bbb","trustStatus":"trusted",'
    '"sourcePath":"' + CWD + '/.codex/hooks.json"}'
    '],"warnings":[],"errors":[]}]}}\n'
)


class FakeProc:
    def __init__(self, stdout_lines, *, raise_on_init: Exception | None = None):
        self.stdin = io.StringIO()
        self.stdout = iter(stdout_lines)
        self.stderr = io.StringIO("")
        self.terminated = False
        self.waited = False
        if raise_on_init:
            raise raise_on_init

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        self.waited = True

    def kill(self):
        pass


def _popen_factory(stdout_lines):
    def popen(argv, **kw):
        return FakeProc(stdout_lines)
    return popen


def test_query_parses_entries_for_matching_cwd():
    # Red if: currentHash / trustStatus not parsed, or hooks from another cwd attributed to this one
    result = CH.query(CWD, popen=_popen_factory(HOOK_LIST_OK.splitlines(keepends=True)))
    assert result.ok and len(result.entries) == 2
    by_event = {e.event_name: e for e in result.entries}
    assert by_event["preToolUse"].trust_status == "untrusted"
    assert by_event["preToolUse"].current_hash == "sha256:aaa"
    assert by_event["sessionStart"].trust_status == "trusted"


def test_query_falls_back_to_first_entry_when_cwd_not_matched():
    # Red if: cwd not matched exactly (symlink / case) is judged "no hooks" instead of falling back to the first entry
    result = CH.query("/some/other/path", popen=_popen_factory(HOOK_LIST_OK.splitlines(keepends=True)))
    assert result.ok and len(result.entries) == 2


def test_query_reports_rpc_error():
    # Red if: a JSON-RPC error from hooks/list is treated as "ok, no hooks"
    lines = ['{"id":2,"error":{"code":-1,"message":"boom"}}\n']
    result = CH.query(CWD, popen=_popen_factory(lines))
    assert not result.ok and "boom" in result.error


def test_query_times_out_when_no_matching_response():
    # Red if: stream closed (no id=2 response) but we still wait for the default timeout, or treat it as ok
    lines = ['{"id":1,"result":{}}\n']       # only the initialize response, no id=2 for hooks/list
    result = CH.query(CWD, popen=_popen_factory(lines), timeout=5)
    assert not result.ok and "timeout" in result.error


def test_query_handles_codex_binary_missing():
    # Red if: codex missing / failing to start raises instead of ok=False, leaving callers unable to judge
    def popen(argv, **kw):
        raise FileNotFoundError("codex not found")
    result = CH.query(CWD, popen=popen)
    assert not result.ok and "codex failed to start" in result.error


def test_problems_lists_untrusted_and_modified_with_remedy():
    # Red if: managed/trusted reported as problems, or the fix TOML snippet lacks the real currentHash
    result = CH.QueryResult(ok=True, entries=(
        CH.HookEntry(key="k1", event_name="preToolUse", command="cmd1", matcher="*",
                     current_hash="sha256:aaa", trust_status="untrusted", source_path="p"),
        CH.HookEntry(key="k2", event_name="sessionStart", command="cmd2", matcher="*",
                     current_hash="sha256:bbb", trust_status="trusted", source_path="p"),
        CH.HookEntry(key="k3", event_name="postToolUse", command="cmd3", matcher="*",
                     current_hash="sha256:ccc", trust_status="modified", source_path="p"),
        CH.HookEntry(key="k4", event_name="stop", command="cmd4", matcher="*",
                     current_hash="sha256:ddd", trust_status="managed", source_path="p"),
    ))
    probs = CH.problems(result)
    assert len(probs) == 2
    assert any("untrusted" in p and "k1" in p and "sha256:aaa" in p for p in probs)
    assert any("modified" in p and "k3" in p and "sha256:ccc" in p for p in probs)
    toml = CH.remedy_toml(result)
    assert '[hooks.state."k1"]' in toml and 'trusted_hash = "sha256:aaa"' in toml
    assert '[hooks.state."k3"]' in toml and "k2" not in toml and "k4" not in toml


def test_problems_reports_unreadable_as_problem_not_silence():
    # Red if: unreadable (ok=False) treated as "no problems" instead of honestly reporting "undecidable"
    probs = CH.problems(CH.QueryResult(ok=False, error="timeout"))
    assert probs and "undecidable" in probs[0]


def test_status_line_summarizes_for_fleet_probe():
    trusted = CH.QueryResult(ok=True, entries=(
        CH.HookEntry(key="k", event_name="e", command="c", matcher=None,
                     current_hash="h", trust_status="trusted", source_path="p"),))
    assert CH.status_line(trusted) == "trusted"
    mixed = CH.QueryResult(ok=True, entries=(
        CH.HookEntry(key="k1", event_name="e", command="c", matcher=None,
                     current_hash="h", trust_status="untrusted", source_path="p"),
        CH.HookEntry(key="k2", event_name="e", command="c", matcher=None,
                     current_hash="h", trust_status="modified", source_path="p"),))
    assert CH.status_line(mixed) == "mixed:modified=1,untrusted=1"
    empty = CH.QueryResult(ok=True, entries=())
    assert CH.status_line(empty) == "none"
    failed = CH.QueryResult(ok=False, error="timeout (app-server did not answer hooks/list as expected)")
    assert CH.status_line(failed).startswith("error:")


def test_query_passes_env_to_app_server_only_when_given():
    # Red if (bl-c7b01a02): the dispatch trust query doesn't hand this session's CODEX_HOME to app-server (it asks about the
    #           default ~/.codex, so "default trusted, session dir untrusted" goes unnoticed) / no env overrides the inherited one
    seen = []

    def popen(argv, **kw):
        seen.append(kw)
        return FakeProc(HOOK_LIST_OK.splitlines(keepends=True))
    assert CH.query(CWD, popen=popen, env={"CODEX_HOME": "/s/home"}).ok
    assert CH.query(CWD, popen=popen).ok
    assert seen[0]["env"] == {"CODEX_HOME": "/s/home"} and "env" not in seen[1]


def test_session_status_refuses_untrusted_missing_or_unreadable():
    # Red if: the pre-start check lets untrusted / unreadable / no hooks / missing PreToolUse start (silently degrading to no gate)
    mixed = CH.query(CWD, popen=_popen_factory(HOOK_LIST_OK.splitlines(keepends=True)))
    line, bad = CH.session_status(mixed)
    assert line == "mixed:untrusted=1" and "preToolUse=untrusted" in bad
    ok = CH.QueryResult(ok=True, entries=tuple(e.__class__(**{**e.__dict__, "trust_status": "trusted"})
                                               for e in mixed.entries))
    assert CH.session_status(ok) == ("trusted", "")
    only_start = CH.QueryResult(ok=True, entries=tuple(e for e in ok.entries if e.event_name == "sessionStart"))
    assert CH.session_status(only_start) == ("missing:PreToolUse", "Codex did not load these hooks: PreToolUse")
    assert "cannot read" in CH.session_status(CH.QueryResult(ok=False, error="timeout"))[1]
    assert "loaded no hooks" in CH.session_status(CH.QueryResult(ok=True))[1]


def test_cli_session_probe_prints_status_and_rc(monkeypatch, capsys):
    # Red if: `codex-hooks status|oneline --session` isn't wired to probe_trust / status with a problem still rc 0 / oneline
    #           prints an extra problem line (fleet only reads line 1) / the probe dir is not under the state dir
    from gideon.dev import cli as DCLI
    from gideon.dev import codexdev as CXD
    from gideon.dev import dispatch as DSP
    seen = []

    def fake(wt, exe, base, query=None, timeout=None):
        seen.append(base)
        return result
    monkeypatch.setattr(CXD, "probe_trust", fake)
    result = ("mixed:untrusted=4", "Codex hooks not trusted (codex exec skips them silently): stop=untrusted")
    assert DCLI.main(["codex-hooks", "oneline", "--session"]) == 0
    assert capsys.readouterr().out == "mixed:untrusted=4\n"
    assert DCLI.main(["codex-hooks", "status", "--session"]) == 1
    assert "stop=untrusted" in capsys.readouterr().out
    result = ("trusted", "")
    assert DCLI.main(["codex-hooks", "status", "--session"]) == 0
    assert seen and all(b == DSP.state_dir() / "codex-hook-probe" for b in seen)
