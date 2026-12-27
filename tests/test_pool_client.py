# -*- coding: utf-8 -*-
"""Pool API client adapter: protocol / error classes / backoff / spool queue / board migration / the "only adapter modules import model_accounts" lock.
All fake transports (+ one loopback http.server through real urllib); never the real pool."""
from __future__ import annotations

import ast
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from gideon.agents import poolclient as PC
from gideon.agents.poolclient import family_usable as REAL_FAMILY_USABLE      # conftest pins usable_names on the module to None; take the real function here
from gideon.agents.poolclient import keep_usable as REAL_KEEP_USABLE
from gideon.agents.poolclient import usable_names as REAL_USABLE_NAMES

ROOT = Path(__file__).resolve().parents[1]
KEY = "k-secret-0123456789"


@pytest.fixture(autouse=True)
def _pool_env(tmp_path, monkeypatch):
    kf = tmp_path / "mcp.key"
    kf.write_text(KEY + "\n", encoding="utf-8")
    monkeypatch.setenv(PC.KEY_FILE_ENV, str(kf))
    monkeypatch.setenv(PC.URL_ENV, "http://pool.test:8766/mcp")
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "state"))


def _ok(payload, *, is_error=False):
    return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": is_error}})


class Fake:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[tuple[str, dict, dict]] = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append((url, dict(headers), json.loads(body)))
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(r, Exception):
            raise r
        return r


# ------------------------------------------------------------ protocol and parsing

def test_call_sends_stateless_mcp_request_and_parses_result():
    # Red if: any of headers / _meta / Bearer / Mcp-Name is missing (the pool rejects), a None argument is sent, or the result is not parsed from content[].text
    t = Fake(_ok({"board": {"accounts": {}}}))
    out = PC.call("pool_status", {"family": "board", "skip": None}, transport=t)
    assert out == {"board": {"accounts": {}}}
    url, h, body = t.calls[0]
    assert url == "http://pool.test:8766/mcp"
    assert h["Authorization"] == "Bearer " + KEY and h["Mcp-Method"] == "tools/call" and h["Mcp-Name"] == "pool_status"
    assert h["MCP-Protocol-Version"] == PC.PROTOCOL
    assert body["params"]["name"] == "pool_status" and body["params"]["arguments"] == {"family": "board"}
    assert body["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] == PC.PROTOCOL


def test_sse_framed_reply_is_accepted():
    # Red if: parsing blows up when the pool answers `data:` lines as text/event-stream
    env = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"a": 1}}})
    assert PC.call("x", transport=Fake((200, f"event: message\ndata: {env}\n\n"))) == {"a": 1}


def test_tool_error_and_rpc_error_raise_tool_error():
    # Red if: isError / JSON-RPC error returned as success
    with pytest.raises(PC.PoolToolError):
        PC.call("x", transport=Fake(_ok({"msg": "no such account"}, is_error=True)))
    with pytest.raises(PC.PoolToolError):
        PC.call("x", transport=Fake((200, json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "bad"}}))))


def test_auth_failure_is_not_retried_and_key_never_leaks():
    # Red if: 401 retried as "unreachable" / the exception text leaks the key
    t = Fake((401, "unauthorized"))
    with pytest.raises(PC.PoolAuthError) as e:
        PC.call("x", wait_s=999, transport=t, sleep=lambda s: pytest.fail("must not retry"))
    assert KEY not in str(e.value) and len(t.calls) == 1


def test_missing_key_file_is_auth_error_without_network(monkeypatch, tmp_path):
    # Red if: connects with no key file / raises unreachable (callers would retry forever)
    monkeypatch.setenv(PC.KEY_FILE_ENV, str(tmp_path / "nope"))
    t = Fake(_ok({}))
    with pytest.raises(PC.PoolAuthError):
        PC.call("x", transport=t)
    assert t.calls == []


# ------------------------------------------------------------ unreachable: backoff and retry, no local fallback

def test_unreachable_raises_without_wait():
    # Red if: silently returns empty / default when unreachable (= "pick from the local snapshot anyway")
    for bad in (PC.PoolUnreachable("down"), (503, "busy")):
        with pytest.raises(PC.PoolUnreachable):
            PC.call("x", transport=Fake(bad))


def test_backoff_doubles_from_30s_caps_and_gives_up_at_deadline():
    # Red if: backoff does not double from 30s / cap at 10 minutes / does not raise at the deadline / keeps sleeping after success
    now = [0.0]
    sleeps: list[float] = []

    def sleep(s):
        sleeps.append(s)
        now[0] += s

    t = Fake(PC.PoolUnreachable("down"))
    with pytest.raises(PC.PoolUnreachable):
        PC.call("x", wait_s=2000, transport=t, sleep=sleep, clock=lambda: now[0])
    assert sleeps[:5] == [30, 60, 120, 240, 480] and max(sleeps) <= PC.BACKOFF_CAP_S and sum(sleeps) == pytest.approx(2000)
    now[0] = 0.0
    sleeps.clear()
    t2 = Fake(PC.PoolUnreachable("down"), PC.PoolUnreachable("down"), _ok({"ok": 1}))
    assert PC.call("x", wait_s=2000, transport=t2, sleep=sleep, clock=lambda: now[0]) == {"ok": 1}
    assert sleeps == [30, 60]


def test_real_urllib_path_against_loopback_server_and_dead_port(monkeypatch):
    # Red if: the real urllib transport does not map HTTP status / connection refused to PoolError classes
    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # method name required by BaseHTTPRequestHandler
            seen["auth"] = self.headers.get("Authorization")
            n = int(self.headers.get("Content-Length") or 0)
            seen["body"] = json.loads(self.rfile.read(n))
            code, text = (401, "no") if self.path == "/deny" else _ok({"pong": 1})
            raw = text.encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        port = srv.server_address[1]
        monkeypatch.setenv(PC.URL_ENV, f"http://127.0.0.1:{port}/mcp")
        assert PC.call("ping") == {"pong": 1} and seen["auth"] == "Bearer " + KEY
        monkeypatch.setenv(PC.URL_ENV, f"http://127.0.0.1:{port}/deny")
        with pytest.raises(PC.PoolAuthError):
            PC.call("ping")
    finally:
        srv.shutdown()
        srv.server_close()
    monkeypatch.setenv(PC.URL_ENV, f"http://127.0.0.1:{port}/mcp")
    with pytest.raises(PC.PoolUnreachable):
        PC.call("ping", timeout=2)


# ------------------------------------------------------------ address: read from the account table, not hard-coded

def test_endpoint_comes_from_registry_cell_and_env_overrides(monkeypatch, tmp_path):
    # Red if: address hard-coded / env override ignored / no error when the table lacks the entry
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"fleet": {"machines": {"friday": {"mcp_http": {"bind": "10.1.2.3", "port": 9, "key_file": "~/k"}}}}}))
    monkeypatch.setenv(PC.REGISTRY_ENV, str(reg))
    monkeypatch.delenv(PC.URL_ENV)
    assert PC.endpoint() == "http://10.1.2.3:9/mcp"
    monkeypatch.setenv(PC.URL_ENV, "http://x:1/y")
    assert PC.endpoint() == "http://x:1/y"
    monkeypatch.delenv(PC.URL_ENV)
    reg.write_text("{}")
    with pytest.raises(PC.PoolError):
        PC.endpoint()


# ------------------------------------------------------------ thin wrappers

def test_board_and_account_list_unwrap_pool_shapes():
    # Red if: board / account_list not unpacked by the pool's reply shape (pool_status → {board}, account_list → {result:{accounts}})
    t = Fake(_ok({"board": {"generated_at": 1, "collectors": {}, "accounts": {"claude:a": {}}}}))
    assert PC.board(transport=t)["accounts"] == {"claude:a": {}}
    assert t.calls[0][2]["params"]["arguments"] == {"family": "board"}
    t2 = Fake(_ok({"rc": 0, "result": {"accounts": [{"name": "claude_all", "usable": True}, "junk"]}}))
    assert PC.account_list("claude", transport=t2) == [{"name": "claude_all", "usable": True}]
    with pytest.raises(PC.PoolToolError):
        PC.board(transport=Fake(_ok({"nope": 1})))


def test_usage_read_and_usage_report_unwrap_pool_shapes():
    # Red if: usage_read not unpacked as {result:{accounts}} / empty arguments sent; usage_report without machine + rate_limits,
    # or sending the raw token / None arguments; the pool's "not recognised" (recorded 0) raised as an exception
    t = Fake(_ok({"rc": 0, "result": {"generated_at": 1.0, "accounts": [{"account": "claude:a", "family": "claude", "line": "x"}]}}))
    out = PC.usage_read(family="claude", transport=t)
    assert out["accounts"][0]["account"] == "claude:a"
    assert t.calls[0][2]["params"]["name"] == "usage_read" and t.calls[0][2]["params"]["arguments"] == {"family": "claude"}
    with pytest.raises(PC.PoolToolError):
        PC.usage_read(transport=Fake(_ok({"rc": 0, "result": {"nope": 1}})))
    t2 = Fake(_ok({"recorded": 0, "account": "", "why": "email mismatch"}))
    r = PC.usage_report("mac", {"five_hour": {"used_percentage": 1.0, "resets_at": 2}}, login_email="a@b.c", transport=t2)
    assert r["recorded"] == 0
    p = t2.calls[0][2]["params"]
    assert p["name"] == "usage_report"
    assert p["arguments"] == {"machine": "mac", "rate_limits": {"five_hour": {"used_percentage": 1.0, "resets_at": 2}},
                              "login_email": "a@b.c"}
    # Red if: a success reply wrapped by the pool in {rc, result} is not unwrapped and every push counts as "not recognised" 409
    t3 = Fake(_ok({"rc": 0, "result": {"recorded": 2, "account": "claude:claude"}}))
    assert PC.usage_report("mac", {"seven_day": {}}, login_email="a@b.c", transport=t3)["account"] == "claude:claude"


# ------------------------------------------------------------ spool queue

def test_write_calls_spool_when_unreachable_and_flush_later():
    # Red if: an unsendable release is lost / raises / resent out of order / an entry the pool clearly rejects blocks the head forever
    r = PC.send_or_spool("finish_ticket", {"ticket": "t1", "outcome": "ok"}, transport=Fake(PC.PoolUnreachable("down")))
    assert r == {"sent": False, "spooled": True}
    PC.send_or_spool("finish_ticket", {"ticket": "t2", "outcome": "ok"}, transport=Fake(PC.PoolUnreachable("down")))
    assert oct(PC.spool_path().stat().st_mode & 0o777) == "0o600"
    assert PC.flush_spool(transport=Fake(PC.PoolUnreachable("down"))) == {"sent": 0, "left": 2, "dropped": 0}
    t = Fake(_ok({"x": 1}, is_error=True), _ok({"done": True}))
    assert PC.flush_spool(transport=t) == {"sent": 1, "left": 0, "dropped": 1}
    assert [c[2]["params"]["arguments"]["ticket"] for c in t.calls] == ["t1", "t2"] and not PC.spool_path().exists()
    ok = PC.send_or_spool("finish_ticket", {"ticket": "t3"}, transport=Fake(_ok({"done": True})))
    assert ok == {"sent": True, "result": {"done": True}}


def test_flush_spool_claims_the_queue_so_two_processes_never_replay_the_same_entry():
    # Red if: two processes flush the same queue → the same settlement sent twice; a dead claimer's (expired claim file) entries lost forever
    import os, time
    PC.send_or_spool("finish_ticket", {"ticket": "t1"}, transport=Fake(PC.PoolUnreachable("down")))
    p = PC.spool_path()
    seen = []

    class Reentrant(Fake):
        def __call__(self, *a, **k):                       # another process flushes mid-resend: queue already claimed, gets nothing
            if not seen:
                seen.append(PC.flush_spool(transport=Fake(_ok({"done": True}))))
            return super().__call__(*a, **k)
    t = Reentrant(_ok({"done": True}))
    assert PC.flush_spool(transport=t) == {"sent": 1, "left": 0, "dropped": 0}
    assert seen == [{"sent": 0, "left": 0, "dropped": 0}] and len(t.calls) == 1
    dead = p.with_name(p.name + ".claimed-999999")
    dead.write_text('{"tool": "finish_ticket", "args": {"ticket": "t9"}}\n', encoding="utf-8")
    assert PC.flush_spool(transport=Fake(_ok({"done": True}))) == {"sent": 0, "left": 0, "dropped": 0} and dead.exists()   # fresh claim: still in progress, leave it
    old = time.time() - PC.CLAIM_STALE_S - 5
    os.utime(dead, (old, old))
    t2 = Fake(_ok({"done": True}))
    assert PC.flush_spool(transport=t2) == {"sent": 1, "left": 0, "dropped": 0} and not dead.exists()


def _spool_tickets(*ids):
    for t in ids:
        PC.send_or_spool("finish_ticket", {"ticket": t}, transport=Fake(PC.PoolUnreachable("down")))


def _queued():
    p = PC.spool_path()
    return [json.loads(ln)["args"]["ticket"] for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()] if p.exists() else []


def _claims():
    p = PC.spool_path()
    return list(p.parent.glob(p.name + ".claimed-*"))


def test_flush_spool_auth_error_midway_requeues_rest_and_never_resends_sent():
    # Red if: PoolAuthError escaping mid-way leaves the claim file, resending t1 600s later; the next flush in this process overwrites it and loses t2 / t3
    _spool_tickets("t1", "t2", "t3")
    t = Fake(_ok({"done": True}), PC.PoolAuthError("key rejected"))
    out = PC.flush_spool(transport=t)
    assert out == {"sent": 1, "left": 2, "dropped": 0, "error": "PoolAuthError"}
    assert _queued() == ["t2", "t3"] and _claims() == []
    # after a new entry arrives the same process flushes again: nothing lost, t2 t3 t4 resent in order, t1 not resent
    _spool_tickets("t4")
    t2 = Fake(_ok({"done": True}), _ok({"done": True}), _ok({"done": True}))
    assert PC.flush_spool(transport=t2) == {"sent": 3, "left": 0, "dropped": 0}
    assert [c[2]["params"]["arguments"]["ticket"] for c in t.calls + t2.calls] == ["t1", "t2", "t2", "t3", "t4"]
    assert _queued() == [] and _claims() == []


def test_flush_spool_plain_pool_error_and_unexpected_exception_requeue():
    # Red if: another PoolError (no address) / unexpected exception leaves the claim file and unsent entries do not return to the queue
    _spool_tickets("t1", "t2")
    assert PC.flush_spool(transport=Fake(PC.PoolError("no addr"))) == {"sent": 0, "left": 2, "dropped": 0, "error": "PoolError"}
    assert _queued() == ["t1", "t2"] and _claims() == []

    class Boom(Fake):
        def __call__(self, *a, **k):
            if self.calls:
                raise MemoryError("boom")
            return super().__call__(*a, **k)
    with pytest.raises(MemoryError):
        PC.flush_spool(transport=Boom(_ok({"done": True})))
    assert _queued() == ["t2"] and _claims() == []


def test_flush_spool_crash_leaves_claim_with_only_unsent_lines_and_heartbeat_gates_reclaim(monkeypatch):
    # Red if: a sent entry is not removed from the claim file → after a kill the merged-back claim contains it, double settlement; expiry uses fixed mtime, not heartbeat
    import os, time
    _spool_tickets("t1", "t2", "t3")

    class Killed(Fake):
        def __call__(self, *a, **k):
            if self.calls:                               # process killed while sending the second one
                raise SystemExit
            return super().__call__(*a, **k)
    with monkeypatch.context() as m:
        m.setattr(PC, "_requeue", lambda claimed: None)  # simulate kill -9: the merge-back in finally never runs
        with pytest.raises(SystemExit):
            PC.flush_spool(transport=Killed(_ok({"done": True})))
    (claim,) = _claims()
    assert [json.loads(ln)["args"]["ticket"] for ln in claim.read_text(encoding="utf-8").splitlines()] == ["t2", "t3"]
    assert PC.flush_spool(transport=Fake(_ok({"done": True}))) == {"sent": 0, "left": 0, "dropped": 0} and claim.exists()    # fresh heartbeat: leave it
    old = time.time() - PC.CLAIM_STALE_S - 5
    os.utime(claim, (old, old))
    t2 = Fake(_ok({"done": True}), _ok({"done": True}))
    assert PC.flush_spool(transport=t2) == {"sent": 2, "left": 0, "dropped": 0}
    assert [c[2]["params"]["arguments"]["ticket"] for c in t2.calls] == ["t2", "t3"] and _claims() == []


def test_flush_spool_heartbeat_thread_keeps_slow_call_claim_fresh(monkeypatch):
    # Red if: no heartbeat while claimed, so one slow call (wait_s backoff) past CLAIM_STALE_S gets merged back as a dead process → double resend
    import os, time
    monkeypatch.setattr(PC, "CLAIM_STALE_S", 0.4)
    _spool_tickets("t1")
    seen = []

    class Slow(Fake):
        def __call__(self, *a, **k):
            (claim,) = _claims()
            old = time.time() - 5
            os.utime(claim, (old, old))                    # age the heartbeat, wait for the background thread to renew it
            time.sleep(0.5)
            seen.append(time.time() - claim.stat().st_mtime)
            return super().__call__(*a, **k)
    assert PC.flush_spool(transport=Slow(_ok({"done": True}))) == {"sent": 1, "left": 0, "dropped": 0}
    assert seen and seen[0] < 0.4


def test_flush_spool_never_overwrites_a_live_claim_of_same_process():
    # Red if: a second claim in the same process writes the same claim file name → overwrites the unfinished one (settlements lost)
    _spool_tickets("t1")
    inner = []

    class Reentrant(Fake):
        def __call__(self, *a, **k):
            if not inner:
                _spool_tickets("t2")
                inner.append(PC.flush_spool(transport=Fake(_ok({"done": True}))))   # nested in the same process: t2 claims its own, must not touch t1's
            return super().__call__(*a, **k)
    t = Reentrant(_ok({"done": True}))
    assert PC.flush_spool(transport=t) == {"sent": 1, "left": 0, "dropped": 0}
    assert inner == [{"sent": 1, "left": 0, "dropped": 0}] and _queued() == [] and _claims() == []


def test_flush_spool_requeue_is_atomic_so_a_failed_write_never_truncates_the_queue(monkeypatch):
    # Red if: merge-back truncates and rewrites the main queue, so a mid-write failure / exit loses entries others appended meanwhile
    _spool_tickets("t1", "t2")
    q = []

    class AppendThenFail(Fake):
        def __call__(self, *a, **k):
            _spool_tickets("t3")                       # another process appended t3 during the claim
            q.append(PC.spool_path().read_text(encoding="utf-8"))
            raise PC.PoolAuthError("rejected")
    real_replace = PC.os.replace

    def failing_replace(src, dst):
        if str(dst) == str(PC.spool_path()):
            raise OSError("disk full")
        return real_replace(src, dst)
    monkeypatch.setattr(PC.os, "replace", failing_replace)
    with pytest.raises(OSError):
        PC.flush_spool(transport=AppendThenFail())
    assert _queued() == ["t3"]                         # t3 not truncated away
    (claim,) = _claims()                               # unsent t1 t2 stay in the claim file until it expires and merges back
    assert [json.loads(ln)["args"]["ticket"] for ln in claim.read_text(encoding="utf-8").splitlines()] == ["t1", "t2"]


def test_flush_spool_stops_when_its_claim_was_taken_over_by_another_process():
    # Red if: a claimer paused too long, taken over (claim file merged away), resumes, still sends the rest from memory + recreates the claim → same batch twice
    import os
    _spool_tickets("t1", "t2", "t3")

    class TakenOver(Fake):
        def __call__(self, *a, **k):
            if self.calls:
                (claim,) = _claims()
                claim.unlink()                         # another process took over this claim (it sends t2 t3 itself)
            return super().__call__(*a, **k)
    t = TakenOver(_ok({"done": True}), _ok({"done": True}), _ok({"done": True}))
    out = PC.flush_spool(transport=t)
    assert out == {"sent": 2, "left": 1, "dropped": 0, "error": "ClaimLost"}   # t2 already in flight; t3 not sent
    assert _claims() == [] and _queued() == []


def test_flush_spool_requeue_unreadable_queue_is_not_treated_as_empty_and_tmp_is_0600(monkeypatch):
    # Red if: an unreadable main queue (permissions) at merge-back is treated as empty → file replaced, entries lost; temp file created per umask, readable by others
    import os
    _spool_tickets("t1")
    seen_modes = []
    real_replace = PC.os.replace
    monkeypatch.setattr(PC.os, "replace", lambda a, b: (seen_modes.append(oct(os.stat(a).st_mode & 0o777)), real_replace(a, b))[1])
    old_umask = os.umask(0o022)
    try:
        assert PC.flush_spool(transport=Fake(PC.PoolUnreachable("down"))) == {"sent": 0, "left": 1, "dropped": 0}
    finally:
        os.umask(old_umask)
    assert seen_modes and set(seen_modes) == {"0o600"} and _queued() == ["t1"]
    _spool_tickets("t2")
    claim = PC.spool_path().with_name(PC.spool_path().name + ".claimed-1-x")
    claim.write_text(json.dumps({"tool": "finish_ticket", "args": {"ticket": "t0"}}) + "\n", encoding="utf-8")
    real_read = PC._read_lines
    monkeypatch.setattr(PC, "_read_lines", lambda path: (_ for _ in ()).throw(PermissionError("denied")) if path == PC.spool_path() else real_read(path))
    with pytest.raises(PermissionError):
        PC._requeue(claim)
    assert claim.exists() and _queued() == ["t1", "t2"]      # main queue unreadable: claim file kept, main queue not replaced


def test_flush_spool_only_bad_lines_are_dropped_not_unexpected_errors_from_call():
    # Red if: except wraps the whole call() → a TypeError from transport drops a valid entry as a bad line; bad lines (non-JSON / no tool) must be dropped, not block the head
    _spool_tickets("t1", "t2")
    p = PC.spool_path()
    bad = ["not json", '{"args": {}}', '{"tool": "x", "args": []}', '{"tool": "x", "args": false}', json.dumps({"tool": "x", "args": {"a": "\ud800"}})]
    p.write_text("\n".join(bad) + "\n" + p.read_text(encoding="utf-8"), encoding="utf-8")
    t = Fake(_ok({"done": True}), TypeError("boom"))
    with pytest.raises(TypeError):
        PC.flush_spool(transport=t)
    assert _queued() == ["t2"] and _claims() == []         # all bad lines dropped (incl. args [] / false / surrogates), t1 sent, t2 merged back on the unexpected error (not lost)
    assert not list(p.parent.glob("*.tmp"))


# ------------------------------------------------------------ migrated board reads

def _rows(*pairs):
    """Fake pool account list: third item False = past its disable time (`enabled` on, `retire.at` passed, `usable` false)."""
    return [{"name": n, "family": f, "enabled": True, "usable": u,
             "retire": None if u else {"at": "2020-01-01T00:00:00-07:00", "reason": "test"}} for n, f, u in pairs]


def _use_real_usable(monkeypatch, rows_or_exc, calls=None):
    """Show the real usable_names an account list (fake `account_list`) and clear the short cache; other functions use the module's real implementation."""
    PC._USABLE_MEMO.clear()
    monkeypatch.setattr(PC, "usable_names", REAL_USABLE_NAMES)
    monkeypatch.setattr(PC, "family_usable", REAL_FAMILY_USABLE)
    monkeypatch.setattr(PC, "keep_usable", REAL_KEEP_USABLE)

    def account_list(family=None, **kw):
        if calls is not None:
            calls.append(family)
        if isinstance(rows_or_exc, Exception):
            raise rows_or_exc
        return rows_or_exc
    monkeypatch.setattr(PC, "account_list", account_list)


def test_usable_names_follows_the_pools_retire_state_and_memoizes(monkeypatch):
    # Red if: "which account is disabled / due" is judged locally again (ignoring pool enabled / retire) / the pool asked on every model call / a family with no listed accounts treated as all disabled
    calls = []
    _use_real_usable(monkeypatch, _rows(("claude_all", "claude", True), ("claude", "claude", False), ("codex", "codex", True)), calls)
    assert PC.usable_names("claude") == frozenset({"claude_all"})
    assert PC.family_usable("claude") is True
    assert PC.usable_names("claude") == frozenset({"claude_all"}) and calls == ["claude"]      # ask once per family within 60 s
    assert PC.keep_usable("claude", {"claude_all": 1, "claude": 2, "x": 3}) == {"claude_all": 1}


def test_family_with_every_account_retired_is_false_but_unknown_family_is_none(monkeypatch):
    # Red if: the pool saying all disabled (False) and "cannot tell" (None) become one value (the former skips the family, the latter ⛔ counts as disabled)
    _use_real_usable(monkeypatch, _rows(("claude_all", "claude", False), ("claude", "claude", False)))
    assert PC.family_usable("claude") is False
    PC._USABLE_MEMO.clear()
    assert PC.usable_names("agy") is None and PC.family_usable("agy") is None          # no account of this family in the table


def test_credential_trouble_or_future_retire_is_not_retired_but_disabled_and_past_retire_are(monkeypatch):
    # Red if: an account with temporarily unavailable credentials (usable false, no retire) / not yet due counts as disabled → whole family offline, items BLOCKED
    soon = {"at": "2999-01-01T00:00:00-07:00", "reason": "retires at month end"}
    rows = [
        {"name": "cred_bad", "family": "claude", "enabled": True, "usable": False, "retire": None},        # needs re-login, not offline
        {"name": "future", "family": "claude", "enabled": True, "usable": True, "retire": soon},           # not due yet
        {"name": "off", "family": "claude", "enabled": False, "usable": False, "retire": None},           # switched off in the pool
        {"name": "past", "family": "claude", "enabled": True, "usable": False, "retire": {"at": "2020-01-01T00:00:00-07:00"}},
        {"name": "odd", "family": "claude", "enabled": True, "usable": False, "retire": {"reason": "no at"}},   # retire scheduled but time unreadable → go by usable
    ]
    _use_real_usable(monkeypatch, rows)
    assert PC.usable_names("claude") == frozenset({"cred_bad", "future"}) and PC.family_usable("claude") is True


def test_pool_down_means_unknown_not_retired_and_rows_are_kept(monkeypatch):
    # Red if: unreachable pool counts as whole family disabled (stops all cloud) / falls back to a local disable list; credential rows all filtered out
    _use_real_usable(monkeypatch, PC.PoolUnreachable("test: unreachable"))
    assert PC.usable_names("claude") is None and PC.family_usable("claude") is None
    assert PC.keep_usable("codex", {"codex": 1}) == {"codex": 1}
    PC._USABLE_MEMO.clear()


def test_order_show_returns_the_pools_normalized_chain_and_none_when_undefined(monkeypatch):
    # Red if: order not resolved by the pool (local guess) / rc 78 (undefined) treated as error / wrong reply shape not reported
    seen = []

    def call(tool, args=None, **kw):
        seen.append((tool, args))
        if args["site"] == "t/undef":
            return {"rc": 78, "result": {"chain": None}}
        if args["site"] == "t/bad":
            return {"rc": 0, "result": {"chain": "not-a-list"}}
        return {"rc": 0, "result": {"chain": ["claude-opus-5-5 high", "gemini-4-neon high"]}}
    monkeypatch.setattr(PC, "call", call)
    table = {"version": 1, "sites": {"t/x": {"chain": "opus 5.5 high -> gemini-4-neon high"}}}
    assert PC.order_show(table, "t/x", "doctor") == ["claude-opus-5-5 high", "gemini-4-neon high"]
    assert seen[0] == ("order_show", {"orders": table, "site": "t/x", "category": "doctor"})
    assert PC.order_show(table, "t/undef") is None
    with pytest.raises(PC.PoolToolError):
        PC.order_show(table, "t/bad")
    monkeypatch.setattr(PC, "call", lambda tool, args=None, **kw: {"rc": 1, "result": ""})        # non-zero, non-78 failure is not "undefined"
    with pytest.raises(PC.PoolToolError):
        PC.order_show(table, "t/x")
    monkeypatch.setattr(PC, "call", lambda tool, args=None, **kw: "not an object")
    with pytest.raises(PC.PoolToolError):
        PC.order_show(table, "t/x")


def test_board_consumers_go_through_the_client_not_the_datastore(monkeypatch):
    # Red if: exporter / devengine connect to the NAS PG (PgCli) for the board again, or do not degrade to their own fallback when the pool is unreachable
    from gideon.dev import devengine
    monkeypatch.setattr(PC, "board", lambda **kw: {"accounts": {"claude:a": {}}, "collectors": {}})
    assert devengine.read_board()["accounts"] == {"claude:a": {}}
    monkeypatch.setattr(PC, "board", lambda **kw: (_ for _ in ()).throw(PC.PoolUnreachable("down")))
    assert devengine.read_board() == {}
    import importlib.util
    spec = importlib.util.spec_from_file_location("ex_under_test", ROOT / "services/ai_usage_exporter/exporter.py")
    ex = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ex)
    with pytest.raises(PC.PoolUnreachable):
        ex.fetch_model_accounts_board()
    board = ex.load_model_accounts_board(force=True)
    assert "PoolUnreachable" in board["error"] and board["accounts"] == {}


# ------------------------------------------------------------ lock: only adapter modules import model_accounts

def _importers() -> set[str]:
    found: set[str] = set()
    for base in ("src", "services", "bin", "node", "scripts", "tests"):   # incl. test fixtures
        for p in [*((ROOT / base).rglob("*.py") if (ROOT / base).exists() else []), *ROOT.glob("conftest.py")]:
            rel = p.relative_to(ROOT).as_posix()
            if rel.startswith(".venv") or "/.venv/" in rel or "__pycache__" in rel:
                continue
            try:
                tree = ast.parse(p.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            for n in ast.walk(tree):
                mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""] if isinstance(n, ast.ImportFrom) else []
                if any(m == "model_accounts" or m.startswith("model_accounts.") for m in mods):
                    found.add(rel)
    return found


def test_only_the_adapter_and_listed_legacy_files_import_model_accounts():
    # Red if: any new file (not in LEGACY_IMPORTERS) imports model_accounts — Gideon would break with pool upgrades again
    extra = _importers() - PC.LEGACY_IMPORTERS - {"src/gideon/agents/poolclient.py"}
    assert not extra, f"these files import model_accounts directly, use gideon.agents.poolclient: {sorted(extra)}"


def test_legacy_list_only_shrinks():
    # Red if: a migrated file is still listed (the list only shrinks; once empty drop the venv dependency)
    stale = PC.LEGACY_IMPORTERS - _importers()
    assert not stale, f"these files no longer import model_accounts, remove from poolclient.LEGACY_IMPORTERS: {sorted(stale)}"


def test_legacy_importers_cleared_and_poolhost_retired():
    # Red if: files are added back to the list, `agents/poolhost.py` (pool host slot injection) reappears, or code imports it again — only then can the venv drop model_accounts
    import re
    assert PC.LEGACY_IMPORTERS == frozenset()
    assert not (ROOT / "src/gideon/agents/poolhost.py").exists()
    pat = re.compile(r"^\s*(?:from\s+\S*poolhost\s+import|from\s+\S+\s+import\s+[^#\n]*\bpoolhost\b|import\s+\S*poolhost)", re.M)
    hits = [p.relative_to(ROOT).as_posix() for base in ("src", "services", "bin", "scripts", "tests") if (ROOT / base).exists()
            for p in (ROOT / base).rglob("*.py") if "__pycache__" not in p.parts and p.name != "test_pool_client.py"
            and pat.search(p.read_text(encoding="utf-8", errors="ignore"))]
    assert not hits, hits
