# -*- coding: utf-8 -*-
"""Moving the dispatch host to friday (bl-0ba23bee): forwarding, memory guard, move-to, coordinator forwarding. Spec docs/design/dispatch-friday.md."""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace as N

import pytest

from gideon.coord import ops as CO
from gideon.dev import cli as DCLI
from gideon.dev import dispatch as D
from gideon.dev import dispatchhost as DH
from tests import test_dispatch as TD

FakeGit = TD.FakeGit
env = TD.env          # reuse the fixture (temp repo root + fake claude)

# the repo conftest pins these two to "no forwarding / fixed floor"; here we test them, so take the real functions at import time
REAL_FORWARD_ALIAS = DH.forward_alias
REAL_MEM_NEED = DH.host_mem_need


@pytest.fixture
def real_alias(monkeypatch):
    monkeypatch.setattr(DH, "forward_alias", REAL_FORWARD_ALIAS)


# ---------------- forwarding criteria ----------------

def test_forward_alias_only_off_dispatch_host(real_alias, monkeypatch):
    # Red if: the dispatch host itself forwards (ping-pong) / a non-dispatch host reads local stale state / silently falls back to local reads when the dispatch host has no ssh alias
    monkeypatch.setattr(D, "dispatch_host", lambda: "friday")
    assert DH.forward_alias("friday") == ""
    assert DH.forward_alias("server") == "friday" and DH.forward_alias("mac") == "friday"
    monkeypatch.setattr(D, "dispatch_host", lambda: "mac")          # the mac entry has no ssh field
    with pytest.raises(DH.ForwardError, match="no ssh alias"):
        DH.forward_alias("server")
    from gideon import hostid

    def unknown():
        raise hostid.HostUnknown("test")
    monkeypatch.setattr(hostid, "host_id", unknown)
    with pytest.raises(DH.ForwardError, match="cannot identify"):
        DH.forward_alias()


def test_ssh_run_argv_and_transport_failures():
    # Red if: no BatchMode (stuck on interactive auth) / not run inside the clone / rc 255 (unreachable) treated as the command's own result / ssh failing to start raises raw
    seen = []

    def ok(argv, **kw):
        seen.append((argv, kw))
        return N(returncode=0, stdout="x", stderr="")
    DH.ssh_run("friday", ["dispatch", "order", "bl-1"], runner=ok)
    argv, kw = seen[0]
    assert argv[:1] == ["ssh"] and "BatchMode=yes" in argv and argv[-2] == "friday"
    assert argv[-1] == "cd ~/Personal/Gideon && bin/gideon-dev dispatch order bl-1"
    assert kw["stdin"] == subprocess.DEVNULL
    with pytest.raises(DH.ForwardError, match="rc 255"):
        DH.ssh_run("friday", ["dispatch", "status"], runner=lambda a, **k: N(returncode=255, stdout="", stderr="Connection refused"))

    def boom(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)
    with pytest.raises(DH.ForwardError, match="did not run"):
        DH.ssh_run("friday", ["dispatch", "status"], runner=boom)


# ---------------- memory guard ----------------

PS = """COMMAND
/usr/bin/python3 -m autodevdispatch drive 20261215-1014-q-pool093
/usr/bin/caffeinate -i /usr/bin/python3 -m autodevdispatch drive 20261215-1014-q-pool093
/usr/bin/python3 -m autodevdispatch drive 20261215-1014-q-gatesfix
bin/autodev-dispatch wait 20261215-1014-q-gatesfix
"""


def test_autodev_running_counts_distinct_items():
    # Red if: one item wrapped by caffeinate counted twice (slots filled, Gideon waits for nothing) / wait processes counted / ps failing treated as 0 items
    assert DH.autodev_running(lambda *a, **k: N(stdout=PS)) == 2

    def boom(*a, **k):
        raise OSError("no ps")
    assert DH.autodev_running(boom) is None


def test_host_mem_need_friday_leaves_room_for_devharness():
    # Red if: friday uses only the fixed 800 MB (squeezes out omlx / dev-harness) / running autodev not deducted from slots (waits for nothing) / unknown counted as 0 leaving no margin
    base, cap, per = DH.HOST_MEM["friday"]
    assert REAL_MEM_NEED("friday", running=lambda: 0) == base + cap * per
    assert REAL_MEM_NEED("friday", running=lambda: 1) == base + per
    assert REAL_MEM_NEED("friday", running=lambda: 2) == base == REAL_MEM_NEED("friday", running=lambda: 5)
    assert REAL_MEM_NEED("friday", running=lambda: None) == base + cap * per
    assert REAL_MEM_NEED("server", running=lambda: pytest.fail("server must not count autodev")) == D.MIN_FREE_MB


def test_preflight_defers_on_host_mem_need(env, monkeypatch):
    # Red if: still compares with MIN_FREE_MB before dispatching (starts a session on friday with 5G free, squeezing out the local model)
    it = env.bl.add("one item", auto=True)
    monkeypatch.setattr(DH, "host_mem_need", lambda *a, **k: 12288)
    [out] = env.dispatcher(FakeGit(), mem_probe=lambda: 5000).run(max_items=1)
    assert out.result == D.DEFERRED and "12288" in out.detail and env.calls() == []
    assert it.id not in D.parked_ids()


# ---------------- CLI forwarding ----------------

def test_cli_status_order_pause_forward_off_dispatch_host(monkeypatch, capsys):
    # Red if: status / order / pause read and write local stale state on a non-dispatch host (after the move server sees an empty queue, pause has no effect) /
    # --local also forwards (move-to reading the old host ping-pongs) / drain gets forwarded (it's a local switch) / forwarding failure rc 0
    monkeypatch.setattr(D, "dispatch_host", lambda: "friday")
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    sent = []
    monkeypatch.setattr(DH, "forward", lambda argv, **k: sent.append(argv) or (0, '{"running": true}', ""))
    assert DCLI.main(["dispatch", "status"]) == 0 and '"running": true' in capsys.readouterr().out
    assert DCLI.main(["dispatch", "order", "bl-00000001", "bl-00000002"]) == 0
    assert DCLI.main(["dispatch", "pause"]) == 0 and DCLI.main(["dispatch", "resume"]) == 0
    assert sent == [["dispatch", "status"], ["dispatch", "order", "bl-00000001", "bl-00000002"],
                    ["dispatch", "pause"], ["dispatch", "resume"]]
    capsys.readouterr()
    assert DCLI.main(["dispatch", "status", "--local"]) == 0 and len(sent) == 4
    assert json.loads(capsys.readouterr().out)["running"] is False
    assert DCLI.main(["dispatch", "drain", "--note", "x"]) == 0 and len(sent) == 4 and D.drained()

    def down(argv, **k):
        raise DH.ForwardError("unreachable")
    monkeypatch.setattr(DH, "forward", down)
    capsys.readouterr()
    assert DCLI.main(["dispatch", "pause"]) == 1 and "write result unknown" in capsys.readouterr().out


def test_cli_host_prints_dispatcher_then_me(monkeypatch, capsys):
    # Red if: move-to can't read the dispatch host while checking the old host's config (the first word isn't the dispatch host id)
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    assert DCLI.main(["dispatch", "host"]) == 0
    assert capsys.readouterr().out.split()[0] == D.dispatch_host()


# ---------------- move-to ----------------

class FakeSrc:
    """Old dispatch host: answers status / drain / export-state / host by argv; records calls."""

    def __init__(self, tmp_path, *, running=0, drain="", host="friday", down=False, start_after_drain=0, tar=None):
        self.sd = tmp_path / "old-dispatch"
        (self.sd / "blocked").mkdir(parents=True, exist_ok=True)
        (self.sd / "order.txt").write_text("bl-00000001\nbl-00000002\n")
        (self.sd / "history.jsonl").write_text('{"item": "bl-00000009", "result": "verified"}\n')
        (self.sd / "blocked" / "bl-00000003.json").write_text("{}")
        (self.sd / "codex-home").mkdir(exist_ok=True)
        self.running, self.drain, self.host, self.down, self.calls = running, drain, host, down, []
        self.start_after_drain, self.tar = start_after_drain, tar

    def __call__(self, alias, argv, **kw):
        self.calls.append((alias, argv))
        if self.down:
            raise DH.ForwardError("ssh unreachable")
        if argv[:2] == ["dispatch", "status"]:
            st = {"running": self.running > 0, "current": {"item": "bl-00000007"}}
            self.running = max(0, self.running - 1)
            return N(returncode=0, stdout=json.dumps({**st, **({"drain": self.drain} if self.drain else {})}), stderr="")
        if argv[:2] == ["dispatch", "drain"]:
            self.drain = argv[-1]
            self.running += self.start_after_drain       # tick started a queue between reading status and draining
            return N(returncode=0, stdout="drained", stderr="")
        if argv == ["dispatch", "export-state"]:
            self.exported_while_running = self.running > 0
            return N(returncode=0, stdout=self.tar if self.tar is not None else DH.export_state(self.sd), stderr=b"")
        if argv == ["dispatch", "host"]:
            return N(returncode=0, stdout=f"{self.host}  (this host server)\n", stderr="")
        raise AssertionError(argv)


def _move(src, **kw):
    return DH.move_to("friday", "server", ssh=src, sleep=lambda s: None, me="friday", **kw)


@pytest.fixture
def on_friday(monkeypatch):
    monkeypatch.setattr(D, "dispatch_host", lambda: "friday")
    monkeypatch.setenv("GIDEON_HOST_ID", "friday")


def test_move_to_copies_state_and_releases_drain(tmp_path, on_friday):
    # Red if: old host not drained first / order or history missed / account home dirs copied / local still drained after the move (no dispatch) / released without read-back
    src = FakeSrc(tmp_path, running=2)
    rep = _move(src)
    assert rep.ok, rep.text()
    assert [a for _, a in src.calls][:2] == [["dispatch", "host"], ["dispatch", "status", "--local"]]   # read-only config check first
    assert any(a[:2] == ["dispatch", "drain"] for _, a in src.calls)
    assert D.order_ids() == ["bl-00000001", "bl-00000002"]
    assert (D.state_dir() / "history.jsonl").read_text().startswith('{"item": "bl-00000009"')
    assert (D.state_dir() / "blocked" / "bl-00000003.json").exists()
    assert not (D.state_dir() / "codex-home").exists()
    assert not D.drained() and "local drain lifted" in rep.text()
    assert {alias for alias, _ in src.calls} == {"server-remote"}


def test_move_to_backs_up_existing_local_state(tmp_path, on_friday):
    # Red if: switching back overwrites existing local order / history directly (no backup)
    D.state_dir().mkdir(parents=True, exist_ok=True)
    (D.state_dir() / "order.txt").write_text("bl-0000000a\n")
    assert _move(FakeSrc(tmp_path)).ok
    [bk] = D.state_dir().glob("premove-*")
    assert (bk / "order.txt").read_text() == "bl-0000000a\n"


def test_move_to_stops_safely_when_old_host_still_busy(tmp_path, on_friday):
    # Red if: copies state / lifts local drain while the old host is still dispatching (both dispatch)
    clock = iter(range(0, 100_000, 600)).__next__
    rep = DH.move_to("friday", "server", ssh=FakeSrc(tmp_path, running=999), sleep=lambda s: None,
                     clock=clock, me="friday", wait_min=30)
    assert not rep.ok and "still dispatching bl-00000007" in rep.problem
    assert D.drained() and DH.MIGRATE_NOTE in (D.state_dir() / D.DRAIN).read_text()
    assert not (D.state_dir() / "order.txt").exists()


def test_move_to_refuses_when_old_host_config_disagrees(tmp_path, on_friday):
    # Red if: releases locally before the old host pulled the new config (it still thinks it's the dispatch host) → both tick the queue
    rep = _move(FakeSrc(tmp_path, host="server"))
    assert not rep.ok and "git pull" in rep.problem and D.drained()


def test_move_to_keeps_manual_pause(tmp_path, on_friday):
    # Red if: the old host was manually paused by Alex, yet dispatch resumes after the move
    rep = _move(FakeSrc(tmp_path, drain="2026-12-15T00:00:00+00:00 paused manually"))
    assert rep.ok and D.drained() and "paused manually" in (D.state_dir() / D.DRAIN).read_text()


def test_move_to_preconditions_and_transport_failure(tmp_path, on_friday, monkeypatch):
    # Red if: migrates when not run on the new dispatch host / before config switched / broken ssh raises raw or lifts drain
    assert "must run on the new dispatch host friday" in DH.move_to("friday", "server", ssh=FakeSrc(tmp_path), me="server").problem
    assert "same machine" in DH.move_to("friday", "friday", ssh=FakeSrc(tmp_path), me="friday").problem
    monkeypatch.setattr(D, "dispatch_host", lambda: "server")
    assert "dispatcher" in _move(FakeSrc(tmp_path)).problem
    monkeypatch.setattr(D, "dispatch_host", lambda: "friday")
    rep = _move(FakeSrc(tmp_path, down=True))
    assert not rep.ok and "connecting to old host server failed" in rep.problem and D.drained()


def test_import_state_rejects_unexpected_members(tmp_path):
    # Red if: other things (account home dirs) smuggled in the old host's tar are unpacked anyway
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        data = b"x"
        ti = tarfile.TarInfo("codex-home/auth.json")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
    with pytest.raises(DH.StateImportError, match="must not migrate"):
        DH.import_state(tmp_path / "sd", buf.getvalue(), "t")
    with pytest.raises(DH.StateImportError, match="unpacking the old host's state failed"):
        DH.import_state(tmp_path / "sd", b"not a tar", "t")


# ---------------- coordinator forwarding ----------------

def test_coord_ops_forward_reads_and_writes(monkeypatch):
    # Red if: queue.* / dispatch.status on the gateway (server) read and write server's stale order.txt / drain (queues diverge after the move)
    monkeypatch.setattr(DH, "forward_alias", lambda host=None: "friday")
    sent = []

    def fwd(argv, **k):
        sent.append(argv)
        res = {"queue_status": {"order": [], "paused": True, "running": False},
               "queue_add": {"queued": ["bl-00000001"], "skipped": {"bl-00000002": "已经是 done"}},
               "queue_pause": {"paused": True}, "dispatch_status": {"running": True},
               "order_ids": ["bl-00000001"], "paused": True}[argv[2]]
        return 0, json.dumps({"ok": True, "result": res}), "UserWarning: one remote stderr line"
    monkeypatch.setattr(DH, "forward", fwd)
    assert CO.queue_status(None)["paused"] is True
    r = CO.queue_add(None, ["bl-00000001", "bl-00000002"], after=CO.FRONT)
    assert r.queued == ["bl-00000001"] and r.skipped == {"bl-00000002": "已经是 done"}
    assert json.loads(sent[-1][-1]) == {"ids": ["bl-00000001", "bl-00000002"], "after": CO.FRONT}
    assert CO.queue_pause(True) == {"paused": True}
    assert CO.dispatch_status(None) == {"running": True}
    assert CO.order_ids() == ["bl-00000001"] and CO.paused() is True
    assert all(a[:2] == ["dispatch", "coord"] for a in sent)


def test_coord_forward_failures_split_failed_and_unknown(monkeypatch):
    # Red if: a write with broken ssh counts as "not done" (the executor makes people retry → enqueued twice); a broken read recorded as outcome unknown;
    # a read-back failure on the dispatch host loses readback semantics when forwarded back
    monkeypatch.setattr(DH, "forward_alias", lambda host=None: "friday")

    def down(argv, **k):
        raise DH.ForwardError("unreachable")
    monkeypatch.setattr(DH, "forward", down)
    with pytest.raises(CO.ReadbackError):
        CO.queue_add(None, ["bl-00000001"])
    with pytest.raises(CO.CoordError) as e:
        CO.queue_status(None)
    assert not isinstance(e.value, CO.ReadbackError)
    monkeypatch.setattr(DH, "forward", lambda argv, **k: (0, json.dumps({"ok": False, "kind": "readback", "error": "读回没看到"}), ""))
    with pytest.raises(CO.ReadbackError, match="读回没看到"):
        CO.queue_pause(True)
    monkeypatch.setattr(DH, "forward", lambda argv, **k: (0, json.dumps({"ok": False, "kind": "coord", "error": "不在队列里"}), ""))
    with pytest.raises(CO.CoordError, match="不在队列里") as e2:
        CO.queue_add(None, ["bl-00000001"], after="bl-00000009")
    assert not isinstance(e2.value, CO.ReadbackError)
    monkeypatch.setattr(DH, "forward", lambda argv, **k: (1, "", "Traceback ..."))
    with pytest.raises(CO.ReadbackError):
        CO.queue_pause(False)


def test_coord_run_local_never_forwards(monkeypatch, capsys):
    # Red if: `dispatch coord` on the dispatch host forwards again by local config (ping-pong on mismatched configs) / unknown op raises raw
    monkeypatch.setenv("GIDEON_HOST_ID", D.dispatch_host())
    monkeypatch.setattr(DH, "forward_alias", lambda host=None: pytest.fail("run_local must not consult forwarding"))
    D.set_drain(True, "x")
    assert CO.run_local("paused", {}) == {"ok": True, "result": True}
    assert CO.run_local("queue_pause", {"on": False}) == {"ok": True, "result": {"paused": False}}
    assert CO.run_local("nope", {})["ok"] is False
    assert DCLI.main(["dispatch", "coord", "order_ids"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "result": []}


def test_connector_verify_reads_back_on_dispatch_host(monkeypatch):
    # Red if: queue.* read-back still reads the gateway's (server) order.txt / drain → a successful forwarded write judged as read-back mismatch
    from gideon.connectors import coord as K
    monkeypatch.setattr(CO, "order_ids", lambda: ["bl-00000001"])
    monkeypatch.setattr(CO, "paused", lambda: True)
    assert K.verify_queue({}, {"queued": ["bl-00000001"]}, None)[0] is True
    assert K.verify_pause({}, {"paused": True}, None)[0] is True


def test_services_registered_for_friday():
    # Red if: friday is the dispatch host but lacks tick / autosync / logship (no dispatch, code not updated, logs not on the NAS)
    from gideon.dev import deploy as DP
    from gideon import config as C
    sv = {s.id: s for s in DP.load_services(C.REPO_ROOT)}
    for sid in ("dispatch-queue-friday", "repo-autosync-friday", "logship-friday"):
        assert sv[sid].host == "friday" and sv[sid].kind == "launchd"
    assert sv["dispatch-queue-friday"].command == sv["dispatch-queue"].command


def test_forward_appends_marker_and_keeps_stderr_apart(monkeypatch):
    # Red if: forwarded commands lack --forwarded (bounced back on mismatched config) / stdout and stderr mixed (warning lines break the JSON)
    monkeypatch.setattr(DH, "forward_alias", lambda host=None: "friday")
    seen = []
    rc, out, err = DH.forward(["dispatch", "status"], runner=lambda a, **k: seen.append(a) or N(returncode=0, stdout="{}\n", stderr="warn\n"))
    assert seen[0][-1].endswith("bin/gideon-dev dispatch status --forwarded")
    assert (rc, out, err) == (0, "{}", "warn")


def test_forwarded_call_refused_on_non_dispatch_host(monkeypatch, capsys):
    # Red if: with mismatched configs, a non-dispatch host receiving a forward still writes local order / drain and reports success (or forwards back)
    monkeypatch.setattr(D, "dispatch_host", lambda: "friday")
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    monkeypatch.setattr(DH, "forward", lambda *a, **k: pytest.fail("a received forward must not be forwarded again"))
    for argv in (["dispatch", "pause", "--forwarded"], ["dispatch", "order", "bl-00000001", "--forwarded"],
                 ["dispatch", "status", "--forwarded"]):
        assert DCLI.main(argv) == 2, argv
    assert "differs" in capsys.readouterr().out and not D.drained() and D.order_ids() == []
    # coord goes through run_local's JSON refusal (caller reports "not done" + the real reason, not unreadable output recorded as unknown)
    assert DCLI.main(["dispatch", "coord", "queue_pause", "--args", '{"on": true}', "--forwarded"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is False and doc["kind"] == "coord" and "不一致" in doc["error"] and not D.drained()
    assert CO.run_local("queue_pause", {"on": True})["ok"] is False and not D.drained()


def test_drain_on_non_dispatch_host_says_it_is_local_only(monkeypatch, capsys):
    # Red if: drain on a non-dispatch host only writes locally yet says drained, people think dispatch stopped
    monkeypatch.setattr(D, "dispatch_host", lambda: "friday")
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    assert DCLI.main(["dispatch", "drain"]) == 0
    assert "only this machine is affected" in capsys.readouterr().out and D.drained()


def test_move_to_rerun_keeps_manual_pause(tmp_path, on_friday):
    # Red if: the first move-to stops halfway (old host still dispatching); on rerun both drains are migration marks → manual pause lost, new host dispatches
    clock = iter(range(0, 100_000, 600)).__next__
    src = FakeSrc(tmp_path, running=999, drain="2026-12-15T00:00:00+00:00 paused manually")
    assert not DH.move_to("friday", "server", ssh=src, sleep=lambda s: None, clock=clock, me="friday").ok
    drains = [a[-1] for _, a in src.calls if a[:2] == ["dispatch", "drain"]]
    assert drains and "prior pause: paused manually" in drains[-1]
    src.drain, src.running = drains[-1], 0               # old host's drain now = the migration mark written last round
    rep = _move(src)
    assert rep.ok and D.drained() and "paused manually" in (D.state_dir() / D.DRAIN).read_text()
    assert DH.MIGRATE_NOTE not in (D.state_dir() / D.DRAIN).read_text()


def test_original_pause_parsing():
    # Red if: a code-reload drain (autosync) is kept as a manual pause / the original note wrapped in the migration mark can't be extracted
    assert DH.original_pause("") == ""
    assert DH.original_pause("2026-12-15T01:02:03+00:00 " + D.RELOAD_NOTE) == ""
    assert DH.original_pause("2026-12-15T01:02:03+00:00 paused manually") == "paused manually"
    assert DH.original_pause("2026-12-15T01:02:03+00:00 " + DH.migrate_note()) == ""
    assert DH.original_pause(DH.migrate_note("coord:Alex asked to pause auto dispatch")) == "coord:Alex asked to pause auto dispatch"


def test_import_state_backs_up_stale_dirs_missing_on_old_host(tmp_path):
    # Red if: old host has no blocked/, the local stale blocked/ stays and mixes into the migrated state (new host thinks those items are parked)
    old = tmp_path / "old"
    old.mkdir()
    (old / "order.txt").write_text("bl-00000001\n")
    sd = tmp_path / "sd"
    (sd / "blocked").mkdir(parents=True)
    (sd / "blocked" / "bl-0000000f.json").write_text("{}")
    assert DH.import_state(sd, DH.export_state(old), "t") == ["order.txt"]
    assert not (sd / "blocked").exists() and (sd / "premove-t" / "blocked" / "bl-0000000f.json").exists()


def test_move_to_rereads_status_after_draining_old_host(tmp_path, on_friday):
    # Red if: only the status read before draining is trusted -- tick on the old host starts a queue between read and drain, exporting before it finishes loses that item's history / park
    src = FakeSrc(tmp_path, start_after_drain=2)
    assert _move(src).ok and src.exported_while_running is False
    assert [a for _, a in src.calls].count(["dispatch", "status", "--local"]) >= 3


def test_move_to_ignores_stale_local_pause_marker(tmp_path, on_friday):
    # Red if: a leftover local migration mark [prior pause: X] is taken as the current pause -- old host long resumed, new host stays stopped after the move
    D.set_drain(True, DH.migrate_note("a pause from long ago"))
    rep = _move(FakeSrc(tmp_path))
    assert rep.ok and not D.drained() and "old host was paused" not in rep.text()


def test_move_to_refuses_rerun_after_completed_migration(tmp_path, on_friday):
    # Red if: rerunning after completion overwrites new local order / history with the old host's stale state; this mistaken run lifts the local manual pause
    src = FakeSrc(tmp_path)
    assert _move(src).ok
    D.set_order(["bl-0000000a"])
    D.set_drain(True, "paused manually")
    rep = _move(src)
    assert not rep.ok and "already migrated" in rep.problem
    assert D.order_ids() == ["bl-0000000a"] and "paused manually" in (D.state_dir() / D.DRAIN).read_text()


def test_move_to_rerun_after_pause_mid_migration_still_copies(tmp_path, on_friday):
    # Red if (dev-review round 3 high): a local pause mid-migration rewrites the drain to "paused manually", rerunning per the stop hint is misjudged "already migrated", state never copied
    clock = iter(range(0, 100_000, 600)).__next__
    src = FakeSrc(tmp_path, running=999)
    assert not DH.move_to("friday", "server", ssh=src, sleep=lambda s: None, clock=clock, me="friday").ok
    D.set_drain(True, "paused manually")
    src.running = 0
    rep = _move(src)
    assert rep.ok and D.order_ids() == ["bl-00000001", "bl-00000002"]


def test_move_to_checks_old_host_config_before_touching_state(tmp_path, on_friday):
    # Red if: drains the old host and overwrites local state before noticing the old host didn't pull (one more backup per rerun)
    src = FakeSrc(tmp_path, host="server")
    assert not _move(src).ok
    assert not any(a[:2] == ["dispatch", "drain"] or a == ["dispatch", "export-state"] for _, a in src.calls)
    assert not list(D.state_dir().glob("premove-*"))


def test_coord_run_local_reports_backlog_errors_as_not_written(monkeypatch):
    # Red if: backlog DB errors / unexpected exceptions on the dispatch host print a traceback without JSON, and the caller upgrades a definite non-write to outcome unknown
    monkeypatch.setenv("GIDEON_HOST_ID", D.dispatch_host())
    from gideon.dev import backlog as B

    def boom():
        raise B.BacklogError("DB unreachable")
    monkeypatch.setattr(CO.B, "Backlog", boom)
    assert CO.run_local("queue_add", {"ids": ["bl-00000001"]}) == {"ok": False, "kind": "coord", "error": "DB unreachable"}
    monkeypatch.setattr(CO, "_queue_pause_local", lambda on: 1 / 0)
    assert CO.run_local("queue_pause", {"on": True})["kind"] == "readback"


def test_move_to_stops_if_local_drain_released_mid_migration(tmp_path, on_friday, monkeypatch):
    # Red if: the local drain is lifted mid-migration (forwarded resume) yet order / history are still swapped under the queue
    src = FakeSrc(tmp_path)
    real = src.__call__

    def ssh(alias, argv, **kw):
        if argv == ["dispatch", "export-state"]:
            D.set_drain(False)
        return real(alias, argv, **kw)
    rep = DH.move_to("friday", "server", ssh=ssh, sleep=lambda s: None, me="friday")
    assert not rep.ok and "drain was lifted" in rep.problem and not (D.state_dir() / "order.txt").exists()


def test_move_to_reports_bad_tar_as_import_failure(tmp_path, on_friday):
    # Red if: a corrupt tar from the old host → CLI prints a traceback / misleadingly reports "connecting to old host failed"
    rep = _move(FakeSrc(tmp_path, tar=b"garbage"))
    assert not rep.ok and "importing the old host's state failed" in rep.problem and D.drained()
