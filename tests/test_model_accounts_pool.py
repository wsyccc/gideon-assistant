# -*- coding: utf-8 -*-
"""Regression locks for Gideon's use of the model_accounts pool, and for cloud reasoning tiers permanently capped at high."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

#: macOS has no /bin/true, only /usr/bin/true: look it up on PATH, never hard-code it
TRUE = shutil.which("true") or "/usr/bin/true"

from gideon.agents import claude as CL
from gideon.agents import codex as CX
from gideon.agents import modeltiers as MT
from gideon import hostid as PH
from gideon.agents import enginepref as EP
from gideon.agents import poolclient as PC
from gideon.agents import poolpick as PP
from gideon.agents import ticketproc as TP
from gideon.dev import devengine as DE
from gideon.dev import hooks

ROOT = Path(__file__).resolve().parents[1]


# ---------------- 2. order per pool call site, cloud capped at high, astra banned ----------------

def test_generated_sites_are_valid_and_high_capped(fakepool):
    # Red if: the seed yields xhigh/max or astra, or the coding chain is not claude-sonnet-5-6 high -> gemini-helium medium
    tbl = PP.load_table()
    assert tbl["version"] == 1 and set(tbl["sites"]) == set(PP.SITE_TIERS)
    for site_key, row in tbl["sites"].items():
        cands = [PP.parse_entry(t) for t in PC.order_show(tbl, *(site_key.split("#", 1) + [""])[:2])]   # parsing / normalising is the pool's job
        assert PP.ceiling_problem(cands) == "", site_key
        for c in cands:
            assert c.effort not in MT.ABOVE_CLOUD_CEILING, (site_key, c)
            assert "astra" not in c.model.lower(), (site_key, c)
    disp = PP.order_for("gideon/dispatch", "code", now=EP.claude_first_until() + 60)
    assert [c.text() for c in disp] == ["claude-sonnet-5-6 high", "gemini-helium medium"]


def test_order_for_reorders_claude_before_gemini_inside_the_engine_prefs_window(fakepool):
    # Red if: inside the window gemini still comes before claude; after the window the original order does not return by itself (window in config/engine_prefs.toml)
    end = EP.claude_first_until()
    table = {"version": 1, "sites": {"t/w": {"chain": ["gpt-6.2-sol high", "gemini-4-neon high", "claude-opus-5-6 high"]}}}
    before = PP.order_for("t/w", table=table, now=end - 60)
    after = PP.order_for("t/w", table=table, now=end + 60)
    assert [c.text() for c in before] == ["gpt-6.2-sol high", "claude-opus-5-6 high", "gemini-4-neon high"]
    assert [c.text() for c in after] == ["gpt-6.2-sol high", "gemini-4-neon high", "claude-opus-5-6 high"]


def test_order_for_caps_effort_forbids_astra_and_asks_the_pool_to_parse(fakepool):
    # Red if: xhigh/max not lowered to high, astra not blocked, the order not parsed by the pool (guessed locally), or local parsing used when the pool is unreachable
    table = {"version": 1, "sites": {
        "t/a": {"chain": ["claude-opus-5-5 xhigh", "gemini-4-neon max"]},
        "t/b": {"chain": ["gpt-6.2-astra high"]}}}
    after = EP.claude_first_until() + 60
    assert [c.text() for c in PP.order_for("t/a", table=table, now=after)] == ["claude-opus-5-5 high", "gemini-4-neon high"]
    assert any(tool == "order_show" for tool, _ in fakepool.calls)
    with pytest.raises(PP.OrderError, match="astra"):
        PP.order_for("t/b", table=table)
    assert PP.order_for("t/none", table=table) is None                        # undefined = None (the caller asks the owner)
    fakepool.down = True
    PP._ORDER_MEMO.clear()
    with pytest.raises(PC.PoolUnreachable):
        PP.order_for("t/a", table=table)


def test_ceiling_problem_and_capped_enforce_high_and_forbid_astra():
    # Red if: xhigh/max or astra not blocked or not lowered to high
    bad_eff = [PP.parse_entry("claude-opus-5-5 xhigh"), PP.parse_entry("gemini-4-neon max")]
    assert "permanently capped at high" in PP.ceiling_problem(bad_eff)
    assert [c.effort for c in PP.capped(bad_eff)] == ["high", "high"]
    assert "astra" in PP.ceiling_problem([PP.parse_entry("gpt-6.2-astra high")])
    assert PP.ceiling_problem([PP.parse_entry("local:qwen xhigh"), PP.parse_entry("gpt-6-luna high")]) == ""


# ---------------- 3. undefined: ask the owner ----------------

def test_undefined_site_asks_owner_once(tmp_path, fakepool):
    # Red if: an unregistered call site does not ask the owner / asks repeatedly / borrows another order
    asks = tmp_path / "asks.json"
    pushed = []

    def fake_push(title, body, cat, request_id=None, **kw):
        pushed.append((title, body, cat, request_id))
        return "succeeded"

    assert PP.order_for("gideon/new-site", "default") is None
    r1 = PP.ask_owner_for_order("gideon/new-site", "default", task_id="t-1", asks_path=asks, push_fn=fake_push)
    r2 = PP.ask_owner_for_order("gideon/new-site", "default", task_id="t-1", asks_path=asks, push_fn=fake_push)
    assert r1["ok"] and not r1["deduped"] and r2["deduped"] and len(pushed) == 1
    assert "gideon/new-site#default" in pushed[0][1] and "SITE_TIERS" in pushed[0][1]
    later = lambda: time.time() + PP.ASK_AGAIN_S + 1                    # old record expired: missing again after a rollback must be asked again
    r3 = PP.ask_owner_for_order("gideon/new-site", "default", asks_path=asks, push_fn=fake_push, now=later)
    assert not r3["deduped"] and len(pushed) == 2 and pushed[0][3] != pushed[1][3]


# ---------------- 5. devengine reads reserved / null_reason from the pool board ----------------

def test_devengine_reads_board_reserved_and_never_treats_null_as_zero():
    # Red if: devengine compares with 90 itself and ignores the pool's reserved, or treats used_pct=None as 0
    board_reserved = {
        "generated_at": 1_800_000_000.0,
        "accounts": {
            "claude:claude": {"windows": {"7d": {"used_pct": 85.0, "reserved": True, "reserve_note": "at the reserve line"}}},
            "claude:claude_all": {"windows": {"7d": {"used_pct": 100.0, "reserved": False}}},
        },
    }
    st = DE.weekly_status(board_reserved, ["claude", "claude_all"], 1_800_000_000.0)
    assert st["claude"]["reserved"] is True and st["claude_all"]["exhausted"] is True
    ch = DE.choose("auto", ops=False, usage=board_reserved, accounts=["claude", "claude_all"],
                   claude_has_account=True, codex_ready=lambda: (True, ""), now=1_800_000_000.0)
    assert ch.facts["claude_reserved"]["claude"] is True             # only logged as a fact, no longer part of the decision

    board_null = {
        "generated_at": 1_800_000_000.0,
        "accounts": {
            "claude:claude": {"windows": {"7d": {"used_pct": None, "null_reason": "probe failed"}}},
            "claude:claude_all": {"windows": {"7d": {"used_pct": None, "null_reason": "probe failed"}}},
        },
    }
    pcts = DE.weekly_pct(board_null, ["claude", "claude_all"], 1_800_000_000.0)
    assert pcts == {"claude": None, "claude_all": None}
    st2 = DE.weekly_status(board_null, ["claude", "claude_all"], 1_800_000_000.0)
    assert st2["claude"]["null_reason"] == "probe failed" and st2["claude"]["exhausted"] is False


# ---------------- 6. calib-gate read gate (non-zero folds to 2) ----------------

def _est_payload(tmp_path, cmd="bin/gideon-dev pool pick --site gideon/dispatch --size M"):
    return json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, "transcript_path": str(tmp_path / "t.jsonl")})


def _shim(tmp_path):
    d = tmp_path / "shim" / "model_accounts"
    d.mkdir(parents=True)
    (d / "calibgate.py").write_text("", encoding="utf-8")
    return str(tmp_path / "shim")


def test_calib_gate_hands_estimate_to_pool_hook_and_folds_nonzero_to_2(tmp_path, monkeypatch):
    # Red if: an estimate command does not start the pool shim / non-zero not folded to rc=2 / an ordinary command blocked / a timeout or a shim that cannot start lets it through
    import io
    monkeypatch.setenv(PC.URL_ENV, "http://pool.test/mcp")
    monkeypatch.setenv(PC.KEY_FILE_ENV, str(tmp_path / "k"))
    shim = _shim(tmp_path)
    env = {PP.SHIM_SRC_ENV: shim}
    calls = []

    def fake(rc, stderr=""):
        def run(argv, **kw):
            calls.append((argv, kw))
            return subprocess.CompletedProcess(argv, rc, "", stderr)
        return run

    # ordinary Bash command: hot path, allowed without a subprocess
    assert PP.calib_gate_run(json.dumps({"tool_name": "Bash", "tool_input": {"command": "git status"}}), env=env,
                             runner=fake(2)) == 0 and not calls
    # estimate: the shim gets address / key file / machine name / every pattern, the raw hook input on stdin, PYTHONPATH pointing at the shim
    payload = _est_payload(tmp_path)
    assert PP.calib_gate_run(payload, env=env, runner=fake(0)) == 0
    argv, kw = calls[-1]
    assert argv[1] == "-c" and "calibgate" in argv[2] and "sys.exit(G.hook" in argv[2]
    assert argv[argv.index("--mcp-url") + 1] == "http://pool.test/mcp"
    assert argv[argv.index("--key-file") + 1] == str(tmp_path / "k")
    assert argv[argv.index("--machine") + 1] == PH.machine_name()
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--match"] == list(PP.CALIB_MATCH_PATTERNS)
    assert kw["input"] == payload and kw["env"]["PYTHONPATH"] == shim
    # blocked by the pool (rc 2) / shim crashed (other non-zero) -> always 2, reason passed on to stderr
    for rc in (1, 2, 3, 78):
        err = io.StringIO()
        assert PP.calib_gate_run(payload, env=env, err_stream=err, runner=fake(rc, "Read /x.md first")) == 2
        assert "Read /x.md first" in err.getvalue()

    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)
    err = io.StringIO()
    assert PP.calib_gate_run(payload, env=env, err_stream=err, runner=slow) == 2 and "did not finish" in err.getvalue()

    def oserr(argv, **kw):
        raise OSError("exec failed")
    assert PP.calib_gate_run(payload, env=env, err_stream=io.StringIO(), runner=oserr) == 2
    # pool address not found -> block
    monkeypatch.delenv(PC.URL_ENV)
    monkeypatch.setattr(PC, "_registry_mcp_cell", lambda: {})
    err = io.StringIO()
    assert PP.calib_gate_run(payload, env=env, err_stream=err, runner=fake(0)) == 2 and "check raised" in err.getvalue()


def test_calib_gate_blocks_when_shim_missing(tmp_path, monkeypatch):
    # Red if: a missing pool shim lets it through (fail-open), or default candidates are used although the env is set
    import io
    err = io.StringIO()
    called = []
    assert PP.calib_gate_run(_est_payload(tmp_path), env={PP.SHIM_SRC_ENV: str(tmp_path / "nope")}, err_stream=err,
                             runner=lambda *a, **k: called.append(1)) == 2
    assert "pool hook shim not found" in err.getvalue() and not called
    monkeypatch.setattr(PP, "SHIM_SRC_CANDIDATES", (str(tmp_path / "a"), str(tmp_path / "b")))
    assert PP.shim_src({}) == ""
    (tmp_path / "b" / "model_accounts").mkdir(parents=True)
    (tmp_path / "b" / "model_accounts" / "calibgate.py").write_text("", encoding="utf-8")
    assert PP.shim_src({}) == str(tmp_path / "b")
    assert PP.shim_src({PP.SHIM_SRC_ENV: str(tmp_path / "a")}) == ""


def test_calib_gate_bad_json_with_keyword_still_goes_to_pool(tmp_path, monkeypatch):
    # Red if: malformed JSON containing the keyword is allowed or judged locally (only the pool shim judges; it returns non-zero when it cannot read stdin)
    import io
    monkeypatch.setenv(PC.URL_ENV, "http://pool.test/mcp")
    got = []

    def run(argv, **kw):
        got.append(kw["input"])
        return subprocess.CompletedProcess(argv, 2, "", "[calib-gate] hook stdin is not JSON: cannot tell, blocking")
    err = io.StringIO()
    assert PP.calib_gate_run("{not-json pool pick", env={PP.SHIM_SRC_ENV: _shim(tmp_path)}, err_stream=err, runner=run) == 2
    assert got == ["{not-json pool pick"] and "blocking" in err.getvalue()


def test_poolpick_does_not_import_model_accounts():
    # Red if: poolpick.py imports model_accounts again, so a pool upgrade breaks the read gate (LEGACY_IMPORTERS may only shrink)
    import ast
    assert "src/gideon/agents/poolpick.py" not in PC.LEGACY_IMPORTERS
    tree = ast.parse((ROOT / "src" / "gideon" / "agents" / "poolpick.py").read_text(encoding="utf-8"))
    mods = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    mods += [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    assert not [m for m in mods if m.split(".")[0] == "model_accounts"]


def test_hook_calib_gate_passes_the_stdin_payload_to_the_gate(tmp_path, monkeypatch):
    # Red if: hooks._main reads stdin first and the gate reads it again as an empty string -> the gate allows every command (it used to return rc 0 always)
    import io
    seen = []

    def fake(raw, **kw):
        seen.append(raw)
        return 2
    monkeypatch.setattr(PP, "calib_gate_run", fake)
    monkeypatch.setattr(hooks.C, "REPO_ROOT", tmp_path)
    payload = _est_payload(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert hooks.main("calib-gate") == 2
    assert seen == [payload]


def test_calib_gate_wiring_in_settings():
    # check the wiring in settings.json
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    pre = settings["hooks"]["PreToolUse"]
    cmds = [h["command"] for g in pre for h in g["hooks"]]
    assert sum("hook calib-gate" in c for c in cmds) >= 2
    gdev_sh = (ROOT / "bin" / "gideon-dev").read_text(encoding="utf-8")
    assert "calib-gate" in gdev_sh and "exit 2" in gdev_sh
    assert "calib-gate" in hooks.EVENTS


# ---------------- 7. locks on removed code ----------------

def test_deleted_codexauto_relay_and_legacy_defaults_absent():
    # Red if: DEFAULT_ACCOUNTS, cooldown.py (removed entirely) or the removed codexauto interactive relay comes back
    assert not hasattr(CL, "DEFAULT_ACCOUNTS")
    assert not hasattr(CX, "DEFAULT_ACCOUNTS")
    for p in list((ROOT / "src").rglob("*.py")) + list((ROOT / "services").rglob("*.py")):
        txt = p.read_text(encoding="utf-8")
        for dead in ("codexauto_supervisor", "execute_prompt", "python -m model_accounts.codexauto"):
            assert dead not in txt, (p, dead)


# ---------------- 8. is the ticket process alive / the child holds the lock ----------------

def test_process_alive_guards_pid_reuse_reboot_zombie_comm_parens_and_cross_host(monkeypatch):
    # Red if: relying on os.kill(pid, 0) alone misses pid reuse / reboot / zombies, a comm with parentheses is parsed wrongly, or another machine's ticket is killed
    me = PH.machine_name()
    cur_boot = TP.boot_id() or "boot-a"
    cur_ticks = TP._proc_stat_fields(os.getpid())[1] if Path("/proc").is_dir() else 12345

    # the current live process -> True
    alive_rec = {"pid": os.getpid(), "host": me, "boot_id": cur_boot, "start_ticks": cur_ticks, "uid": os.getuid()}
    assert TP.process_alive(alive_rec, local_host=me, local_boot=cur_boot) is True

    # same pid but other start_ticks (pid reused by the OS) -> False (must release)
    if Path("/proc").is_dir():
        reused = {**alive_rec, "start_ticks": cur_ticks + 999}
        assert TP.process_alive(reused, local_host=me, local_boot=cur_boot) is False

    # same pid and start_ticks but other boot_id (machine rebooted) -> False (must release)
    rebooted = {**alive_rec, "boot_id": "other-boot-id"}
    assert TP.process_alive(rebooted, local_host=me, local_boot="current-boot-id") is False

    # other host / no host / invalid pid -> None (cannot tell, never kill)
    assert TP.process_alive({**alive_rec, "host": "other-host"}, local_host=me, local_boot=cur_boot) is None
    assert TP.process_alive({**alive_rec, "host": ""}, local_host=me, local_boot=cur_boot) is None
    assert TP.process_alive({**alive_rec, "pid": True}, local_host=me, local_boot=cur_boot) is None
    assert TP.process_alive({**alive_rec, "pid": 0}, local_host=me, local_boot=cur_boot) is None

    # comm in /proc/<pid>/stat with a space and a closing parenthesis + zombie state Z
    stat_z = "42 (foo ) bar) Z 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 98765 0"
    assert TP._parse_proc_stat(stat_z) == ("Z", 98765)
    monkeypatch.setattr(TP, "_proc_stat_fields", lambda pid: ("Z", 98765))
    assert TP.process_alive({"pid": 42, "host": me, "boot_id": cur_boot, "start_ticks": 98765},
                            local_host=me, local_boot=cur_boot, has_proc=True) is False


def test_run_with_ticket_child_holds_the_worker_lock_until_it_exits(tmp_path):
    # Red if: the ticket process was killed while the child still runs, yet the worker record says it is not running (ticket reclaimed too early), or it says started although it never was
    path = str(tmp_path / "isolated.json")
    worker = TP.worker_path("tk-1", path)
    assert TP.worker_state(worker) == (False, False)                       # never started
    with TP.run_with_ticket("tk-1", subprocess.Popen, ["/bin/cat"], stdin=subprocess.PIPE, path=path) as child:
        assert TP.worker_state(worker) == (True, True)                     # the child inherited the lock and still runs
        assert TP.worker_state(worker, remove=True) == (True, True) and worker.exists()   # lock not available: record kept
        child.stdin.close()
        assert child.wait(timeout=5) == 0
    assert TP.worker_state(worker, remove=True) == (True, False) and not worker.exists()   # can be cleared only after it exits
    assert TP.run_with_ticket("tk-1", subprocess.run, [TRUE], path=path).returncode == 0
