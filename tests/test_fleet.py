# -*- coding: utf-8 -*-
"""Machine capability snapshot: pure-function behavior of build_script/parse_fields/probe_target, per-machine merge in probe_fleet
(unreachable machines kept as is, ⛔ no full overwrite), the problems() drift criterion, and the thin `fleet probe`/`show` CLI wrappers.

Real ssh / local shell are always replaced by an injected fake `run` (the network seal in tests/conftest.py also blocks real ssh, but local `bash -c` isn't on
its list, so injection is required to keep results independent of the machine running the tests).
VENV_MSG values mimic the (Chinese) output of bin/gideon-venv and are kept verbatim as test data.
"""
from __future__ import annotations

import os
import shutil
import subprocess

from gideon import config as C
from gideon.dev import cli as DCLI
from gideon.dev import fleet as FL

FULL_STDOUT = (
    "PY=Python 3.12.3\n"
    "PSQL=/usr/bin/psql\n"
    "ADB=\n"
    "CLAUDE=/home/alex/.local/bin/claude\n"
    "CODEX=/home/alex/.local/bin/codex\n"
    "CODEX_HOOKS=trusted\n"
    "CODEX_SESSION_HOOKS=trusted\n"
    "VENV_RC=0\n"
    "VENV_MSG=venv ready: /home/alex/Personal/Gideon/.venv (Python 3.15.0)\n"
    "INITDB=/home/alex/.local/opt/postgresql@16/bin\n"
)


def _cp(argv, rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=argv, returncode=rc, stdout=stdout, stderr=stderr)


def _m(id_, *, dev_clone=False, ssh=""):
    return C.Machine(id=id_, name=id_, ip="", status="active", ssh=ssh, dev_clone=dev_clone)


def _sealed_env(tmp_path):
    """For tests that really run bash locally (no mock): pin both HOME and PATH into tmp_path (pinning only HOME and
    leaving PATH as on the test machine lets host binaries of the same kind — e.g. python3/psql installed via Homebrew on a Mac — be found by
    `command -v`, so results vary by machine). Returns `(bash_abs, env)`; `bash_abs` is the absolute path of `bash` and
    must be argv[0] (the relative name `"bash"` can't be found once PATH is emptied)."""
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir(exist_ok=True)
    return shutil.which("bash"), {**os.environ, "HOME": str(tmp_path), "PATH": str(empty_bin)}


# ---------------- build_script / parse_fields ----------------

def test_build_script_uses_given_repo_rel():
    s = FL.build_script("Foo/Bar")
    assert "$HOME/Foo/Bar/bin/gideon-venv" in s


def test_parse_fields_normal_output():
    caps = FL.parse_fields(FULL_STDOUT)
    assert caps == {"python": "Python 3.12.3", "psql": True, "adb": False, "claude": True, "codex": True,
                    "venv_ok": True, "venv_detail": "venv ready: /home/alex/Personal/Gideon/.venv (Python 3.15.0)",
                    "initdb": True, "codex_hooks": "trusted", "codex_session_hooks": "trusted"}


def test_parse_fields_codex_hooks_untrusted():
    # Red when: the codex_hooks field isn't wired into parse_fields, or render() doesn't use it to flag drift
    text = FULL_STDOUT.replace("CODEX_HOOKS=trusted", "CODEX_HOOKS=untrusted")
    caps = FL.parse_fields(text)
    assert caps is not None and caps["codex_hooks"] == "untrusted"
    snap = {"schema": FL.SCHEMA_VERSION, "machines": {"server": {
        "last_probe_attempt": "t", "last_probe_ok": True, "last_seen": "t", "probed_from": "server",
        "capabilities": caps, "error": ""}}}
    out = FL.render(snap)
    assert "codex_hooks=untrusted" in out and "does not trust this repo's hooks" in out


def test_codex_session_hooks_probed_and_flagged():
    # Red if: fleet doesn't probe hook trust in the dispatch session dir (trust in default ~/.codex doesn't cover the session's own CODEX_HOME) /
    #         render stays silent when the read-back isn't trusted / the probe script skips `codex-hooks oneline --session` / a missing line still counts as fully probed
    assert "codex-hooks oneline --session" in FL.build_script()
    text = FULL_STDOUT.replace("CODEX_SESSION_HOOKS=trusted", "CODEX_SESSION_HOOKS=mixed:untrusted=4")
    caps = FL.parse_fields(text)
    assert caps is not None and caps["codex_session_hooks"] == "mixed:untrusted=4"
    snap = {"schema": FL.SCHEMA_VERSION, "machines": {"friday": {
        "last_probe_attempt": "t", "last_probe_ok": True, "last_seen": "t", "probed_from": "friday",
        "capabilities": caps, "error": ""}}}
    out = FL.render(snap)
    assert "codex_session_hooks=mixed:untrusted=4" in out and "dispatch won't start codex" in out
    assert "dispatch won't start codex" not in FL.render({**snap, "machines": {"friday": {
        **snap["machines"]["friday"], "capabilities": FL.parse_fields(FULL_STDOUT)}}})
    assert FL.parse_fields(FULL_STDOUT.replace("CODEX_SESSION_HOOKS=trusted\n", "")) is None


def test_old_snapshot_entry_upgraded_not_dropped(tmp_path):
    # Red if: after a schema bump, old records of unreachable machines (mac, no ssh) are dropped as bad shape, taking the other capabilities with them
    old = {k: v for k, v in FL.parse_fields(FULL_STDOUT).items() if k != "codex_session_hooks"}
    entry = {"last_probe_attempt": "t", "last_probe_ok": True, "last_seen": "t", "probed_from": "mac",
             "capabilities": old, "error": ""}
    FL.save_snapshot(tmp_path, {"schema": 2, "machines": {"mac": entry}})
    got = FL.load_snapshot(tmp_path)["machines"]["mac"]["capabilities"]
    assert got == {**old, "codex_session_hooks": ""}
    broken = {k: v for k, v in old.items() if k != "psql"}
    FL.save_snapshot(tmp_path, {"schema": 2, "machines": {"mac": {**entry, "capabilities": broken}}})
    assert FL.load_snapshot(tmp_path)["machines"] == {}                  # more than the new keys missing → still treated as bad


def test_parse_fields_codex_not_installed_leaves_hooks_empty():
    # Red when: without codex, the CODEX_HOOKS line is missing, or a non-empty value is treated as "a problem"
    text = FULL_STDOUT.replace("CODEX=/home/alex/.local/bin/codex\n", "CODEX=\n").replace(
        "CODEX_HOOKS=trusted", "CODEX_HOOKS=")
    caps = FL.parse_fields(text)
    assert caps is not None and caps["codex"] is False and caps["codex_hooks"] == ""


def test_parse_fields_no_initdb():
    # Red when (a real incident): without PG server binaries, the fleet snapshot pretends they exist or omits the item
    text = FULL_STDOUT.replace("INITDB=/home/alex/.local/opt/postgresql@16/bin", "INITDB=")
    caps = FL.parse_fields(text)
    assert caps is not None and caps["initdb"] is False


def test_build_script_checks_pg_server_binary_candidate_dirs(tmp_path, monkeypatch):
    # Really run bash locally: fake initdb/pg_ctl/postgres go into one candidate dir and the other candidates don't exist; INITDB should report
    # the dir that matched; an incomplete set (e.g. initdb without postgres) doesn't count.
    # Sealing: the candidate list is pinned to just this sandbox dir — production _PG_SERVER_DIRS includes several absolute host
    # paths (/opt/homebrew/opt/postgresql@16/bin etc.); on a Mac dev machine with Homebrew PG those paths really exist and are
    # complete, so without isolation this test would detect the host's install instead of the one it set up.
    bindir = tmp_path / ".local" / "opt" / "postgresql@16" / "bin"
    bindir.mkdir(parents=True)
    for name in ("initdb", "pg_ctl", "postgres"):
        p = bindir / name
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)
    fake_venv = tmp_path / "fakerepo" / "bin" / "gideon-venv"
    fake_venv.parent.mkdir(parents=True)
    fake_venv.write_text("#!/bin/sh\necho ok\nexit 0\n", encoding="utf-8")
    fake_venv.chmod(0o755)
    monkeypatch.setattr(FL, "_PG_SERVER_DIRS", ("$HOME/.local/opt/postgresql@16/bin",))
    bash_abs, env = _sealed_env(tmp_path)
    cp = subprocess.run([bash_abs, "-c", FL.build_script("fakerepo")], capture_output=True, text=True,
                        env=env, timeout=10)
    caps = FL.parse_fields(cp.stdout)
    assert caps is not None and caps["initdb"] is True


def test_build_script_reports_no_initdb_when_incomplete(tmp_path, monkeypatch):
    # Only initdb in the candidate dir, no pg_ctl/postgres: must not count as "present" (server had psql but no
    # server binaries — exactly what made PG tests skip silently).
    # Sealing (red when: on a Mac with only HOME pinned, the absolute host paths in _PG_SERVER_DIRS
    # (/opt/homebrew/opt/postgresql@16/bin etc.) have a full PG install and are judged "present", while server
    # passes because nothing is installed there; PATH isolation is irrelevant — these lines check absolute paths with `[ -x "$d/initdb" ]`,
    # not PATH lookup). Pinning the candidate list to the sandbox dir keeps results independent of the test machine.
    bindir = tmp_path / ".local" / "opt" / "postgresql@16" / "bin"
    bindir.mkdir(parents=True)
    p = bindir / "initdb"
    p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    p.chmod(0o755)
    fake_venv = tmp_path / "fakerepo" / "bin" / "gideon-venv"
    fake_venv.parent.mkdir(parents=True)
    fake_venv.write_text("#!/bin/sh\necho ok\nexit 0\n", encoding="utf-8")
    fake_venv.chmod(0o755)
    monkeypatch.setattr(FL, "_PG_SERVER_DIRS", ("$HOME/.local/opt/postgresql@16/bin",))
    bash_abs, env = _sealed_env(tmp_path)
    cp = subprocess.run([bash_abs, "-c", FL.build_script("fakerepo")], capture_output=True, text=True,
                        env=env, timeout=10)
    caps = FL.parse_fields(cp.stdout)
    assert caps is not None and caps["initdb"] is False


def test_parse_fields_venv_not_ready():
    text = FULL_STDOUT.replace("VENV_RC=0", "VENV_RC=3").replace(
        "VENV_MSG=venv ready: /home/alex/Personal/Gideon/.venv (Python 3.15.0)", "VENV_MSG=venv: Python none, requires 3.15.0")
    caps = FL.parse_fields(text)
    assert caps["venv_ok"] is False and "requires" in caps["venv_detail"]


def test_parse_fields_missing_required_line_returns_none():
    # Red when: truncated / interrupted ssh output is treated as "probed", writing incomplete data into the repo
    truncated = "\n".join(FULL_STDOUT.splitlines()[:4])      # missing VENV_RC / VENV_MSG
    assert FL.parse_fields(truncated) is None


# ---------------- probe_target ----------------

def test_probe_target_local_ok():
    seen = {}

    def run(argv, **kw):
        seen["argv"] = argv
        return _cp(argv, 0, FULL_STDOUT)

    out = FL.probe_target(run, alias=None)
    assert out.ok and out.capabilities["python"] == "Python 3.12.3"
    assert seen["argv"][:2] == ["bash", "-c"]                # this host: no ssh


def test_probe_target_ssh_ok_passes_alias_and_script():
    seen = {}

    def run(argv, **kw):
        seen["argv"] = argv
        return _cp(argv, 0, FULL_STDOUT)

    out = FL.probe_target(run, alias="rusty")
    assert out.ok
    assert seen["argv"][0] == "ssh" and seen["argv"][-2] == "rusty"


def test_probe_target_ssh_unreachable_rc255_does_not_claim_ok():
    def run(argv, **kw):
        return _cp(argv, 255, "", "ssh: Could not resolve hostname mac")

    out = FL.probe_target(run, alias="mac")
    assert not out.ok and "ssh unreachable" in out.error and out.capabilities is None


def test_probe_target_timeout():
    def run(argv, **kw):
        raise subprocess.TimeoutExpired(cmd=argv, timeout=kw.get("timeout", 0))

    out = FL.probe_target(run, alias="rusty")
    assert not out.ok and out.error == "timeout"


def test_probe_target_os_error():
    def run(argv, **kw):
        raise FileNotFoundError("ssh not found")

    out = FL.probe_target(run, alias="rusty")
    assert not out.ok and "FileNotFoundError" in out.error


def test_build_script_reports_real_gideon_venv_exit_code(tmp_path):
    # Red when (found by really running fleet probe against rusty from server): in the pipeline `"$V" check 2>&1 | head -1`
    # `$?` is head's exit code (always 0), so a gideon-venv exit 2 (missing deps) was reported by build_script as VENV_RC=0,
    # and the snapshot would misreport "venv not ready" as "ready". This really runs bash locally (no mock) with a fake gideon-venv to verify
    # VENV_RC is its exit code, not head's.
    fake_venv = tmp_path / "fakerepo" / "bin" / "gideon-venv"
    fake_venv.parent.mkdir(parents=True)
    fake_venv.write_text("#!/bin/sh\necho 'pretend missing deps'\nexit 3\n", encoding="utf-8")
    fake_venv.chmod(0o755)
    bash_abs, env = _sealed_env(tmp_path)
    cp = subprocess.run([bash_abs, "-c", FL.build_script("fakerepo")], capture_output=True, text=True,
                        env=env, timeout=10)
    caps = FL.parse_fields(cp.stdout)
    assert caps is not None and caps["venv_ok"] is False and caps["venv_detail"] == "pretend missing deps"


def test_build_script_reports_null_python_when_missing(tmp_path):
    # Red when (found by adversarial review): when python3 doesn't exist, `python3 --version 2>&1` yields
    # the shell's error text ("…: command not found"), a non-empty string recorded as "python present,
    # version unreadable". Really run bash locally (PATH emptied to a dir without python3) and confirm PY is empty.
    fake_venv = tmp_path / "fakerepo" / "bin" / "gideon-venv"
    fake_venv.parent.mkdir(parents=True)
    fake_venv.write_text("#!/bin/sh\necho ok\nexit 0\n", encoding="utf-8")
    fake_venv.chmod(0o755)
    bash_abs, env = _sealed_env(tmp_path)
    cp = subprocess.run([bash_abs, "-c", FL.build_script("fakerepo")], capture_output=True, text=True,
                        env=env, timeout=10)
    caps = FL.parse_fields(cp.stdout)
    assert caps is not None and caps["python"] is None


def test_probe_target_malformed_output_is_not_ok():
    # Red when: ssh drops mid-way and emits half the fields, silently treated as "probe succeeded"
    def run(argv, **kw):
        return _cp(argv, 0, "PY=Python 3.12\n")

    out = FL.probe_target(run, alias="rusty")
    assert not out.ok and out.capabilities is None and "parse" in out.error


# ---------------- probe_fleet: per-machine merge ----------------

REG3 = C.Registry(experts=(), capabilities=(),
                  machines=(_m("server", dev_clone=True), _m("rusty", dev_clone=True, ssh="rusty"),
                            _m("mac", dev_clone=True), _m("nas", dev_clone=False, ssh="nas")),
                  actors=())


def _run_for(outputs: dict):
    """outputs: alias (None = this host) → (rc, stdout, stderr) or an Exception instance."""
    def run(argv, **kw):
        alias = argv[-2] if argv[0] == "ssh" else None
        spec = outputs[alias]
        if isinstance(spec, Exception):
            raise spec
        rc, out, err = spec
        return _cp(argv, rc, out, err)
    return run


def test_probe_fleet_skips_non_dev_clone_machines(tmp_path):
    run = _run_for({None: (0, FULL_STDOUT, ""), "rusty": (0, FULL_STDOUT, "")})
    snap = FL.probe_fleet(tmp_path, run=run, self_id="server", now=0, registry=REG3)
    assert "nas" not in snap["machines"]


def test_probe_fleet_unreachable_machine_without_ssh_keeps_prior_entry(tmp_path):
    # mac was probed on the mac itself earlier and left real data; this run from server can't reach the mac (no ssh alias)
    prior = {"schema": 1, "machines": {"mac": {"last_probe_attempt": "2026-01-01T00:00:00Z",
                                               "last_probe_ok": True, "last_seen": "2026-01-01T00:00:00Z",
                                               "probed_from": "mac", "capabilities": FL.parse_fields(FULL_STDOUT),
                                               "error": ""}}}
    FL.save_snapshot(tmp_path, prior)
    run = _run_for({None: (0, FULL_STDOUT, ""), "rusty": (0, FULL_STDOUT, "")})
    snap = FL.probe_fleet(tmp_path, run=run, self_id="server", now=0, registry=REG3)
    assert snap["machines"]["mac"] == prior["machines"]["mac"]     # kept as is; nothing invented or cleared


def test_probe_fleet_ssh_failure_keeps_old_capabilities_but_flags_not_ok(tmp_path):
    old_caps = FL.parse_fields(FULL_STDOUT)
    prior = {"schema": 1, "machines": {"rusty": {"last_probe_attempt": "2026-01-01T00:00:00Z",
                                                 "last_probe_ok": True, "last_seen": "2026-01-01T00:00:00Z",
                                                 "probed_from": "server", "capabilities": old_caps, "error": ""}}}
    FL.save_snapshot(tmp_path, prior)
    run = _run_for({None: (0, FULL_STDOUT, ""), "rusty": (255, "", "ssh timeout")})
    snap = FL.probe_fleet(tmp_path, run=run, self_id="server", now=1_800_000_100, registry=REG3)
    rusty = snap["machines"]["rusty"]
    # Red when: a failed connection this time erases the previously probed real capabilities, so agents think the machine was never probed
    assert rusty["capabilities"] == old_caps
    assert rusty["last_probe_ok"] is False and rusty["error"]
    assert rusty["last_seen"] == "2026-01-01T00:00:00Z"            # not refreshed to "now"
    assert rusty["last_probe_attempt"] == FL._iso(1_800_000_100)   # but the "attempted" timestamp is refreshed


def test_probe_fleet_self_and_reachable_peer_get_fresh_data(tmp_path):
    run = _run_for({None: (0, FULL_STDOUT, ""), "rusty": (0, FULL_STDOUT, "")})
    snap = FL.probe_fleet(tmp_path, run=run, self_id="server", now=1_800_000_000, registry=REG3)
    for mid in ("server", "rusty"):
        e = snap["machines"][mid]
        assert e["last_probe_ok"] is True and e["probed_from"] == "server"
        assert e["capabilities"]["python"] == "Python 3.12.3"


# ---------------- snapshot read / write ----------------

def test_save_then_load_round_trips(tmp_path):
    data = {"schema": 1, "machines": {"server": FL._empty_entry()}}
    FL.save_snapshot(tmp_path, data)
    assert FL.load_snapshot(tmp_path) == data


def test_load_missing_snapshot_returns_empty_schema(tmp_path):
    assert FL.load_snapshot(tmp_path) == {"schema": FL.SCHEMA_VERSION, "machines": {}}


def test_load_corrupted_json_falls_back_to_empty_instead_of_crashing(tmp_path):
    # Red when (found by adversarial review): with a truncated / hand-broken snapshot, `fleet probe` crashes already at "read the existing snapshot to merge"
    # and can't self-heal — it should be treated as empty so the machines probed this round refresh normally.
    FL.snapshot_path(tmp_path).parent.mkdir(parents=True)
    FL.snapshot_path(tmp_path).write_text('{"schema": 1, "machines": {"server":', encoding="utf-8")
    assert FL.load_snapshot(tmp_path) == {"schema": FL.SCHEMA_VERSION, "machines": {}}


def test_load_non_object_json_falls_back_to_empty(tmp_path):
    # Valid JSON but the top level is an array (e.g. replaced wholesale): the machine set can't be read, but it must not crash
    FL.snapshot_path(tmp_path).parent.mkdir(parents=True)
    FL.snapshot_path(tmp_path).write_text("[1, 2, 3]", encoding="utf-8")
    assert FL.load_snapshot(tmp_path) == {"schema": FL.SCHEMA_VERSION, "machines": {}}


def test_load_snapshot_drops_malformed_single_entry_instead_of_crashing_callers(tmp_path):
    # Red when (found by adversarial review): the snapshot is valid JSON and machines is an object, but one machine record
    # is malformed (e.g. hand-edited into a string) — `probe_fleet`'s `dict(prev)` and `render()`'s field access assume
    # well-formed entries and would crash. load_snapshot should treat that entry as never probed instead of passing it along.
    FL.save_snapshot(tmp_path, {"schema": 1, "machines": {"server": "not a dict", "rusty": FL._empty_entry()}})
    loaded = FL.load_snapshot(tmp_path)
    assert loaded["machines"] == {"rusty": FL._empty_entry()}            # the broken server record is dropped, rusty kept


def test_probe_fleet_recovers_from_malformed_single_entry(tmp_path):
    FL.save_snapshot(tmp_path, {"schema": 1, "machines": {"server": "not a dict"}})
    run = _run_for({None: (0, FULL_STDOUT, ""), "rusty": (0, FULL_STDOUT, "")})
    snap = FL.probe_fleet(tmp_path, run=run, self_id="server", now=0, registry=REG3)     # must not crash here
    assert snap["machines"]["server"]["last_probe_ok"] is True


def test_problems_reports_non_iterable_capabilities_without_crashing(tmp_path):
    # capabilities is neither None nor a dict but a non-iterable like a number — set(caps) itself would raise TypeError
    bad = {**FL._empty_entry(), "capabilities": 123}
    FL.save_snapshot(tmp_path, {"schema": 1, "machines": {"server": bad, "rusty": FL._empty_entry(),
                                                          "mac": FL._empty_entry()}})
    errs = FL.problems(tmp_path, REG3)
    assert any("server.capabilities" in e for e in errs)


def test_probe_fleet_recovers_after_corrupted_snapshot(tmp_path):
    FL.snapshot_path(tmp_path).parent.mkdir(parents=True)
    FL.snapshot_path(tmp_path).write_text("not json at all", encoding="utf-8")
    run = _run_for({None: (0, FULL_STDOUT, ""), "rusty": (0, FULL_STDOUT, "")})
    snap = FL.probe_fleet(tmp_path, run=run, self_id="server", now=0, registry=REG3)
    assert snap["machines"]["server"]["last_probe_ok"] is True


# ---------------- problems(): drift-test criterion ----------------

def test_problems_missing_file(tmp_path):
    errs = FL.problems(tmp_path, REG3)
    assert errs and "no snapshot file" in errs[0]


def test_problems_bad_json(tmp_path):
    FL.snapshot_path(tmp_path).parent.mkdir(parents=True)
    FL.snapshot_path(tmp_path).write_text("{not json", encoding="utf-8")
    assert any("not valid JSON" in e for e in FL.problems(tmp_path, REG3))


def test_problems_handles_non_object_top_level_without_crashing(tmp_path):
    # Red when (found by adversarial review): valid JSON whose top level is an array/string/null makes `data.get("schema")`
    # raise AttributeError — the drift-test criterion should report "how it drifted", not crash itself.
    FL.snapshot_path(tmp_path).parent.mkdir(parents=True)
    FL.snapshot_path(tmp_path).write_text("[1, 2, 3]", encoding="utf-8")
    errs = FL.problems(tmp_path, REG3)
    assert errs and "top level is not an object" in errs[0]


def test_problems_detects_machine_set_mismatch(tmp_path):
    run = _run_for({None: (0, FULL_STDOUT, ""), "rusty": (0, FULL_STDOUT, "")})
    snap = FL.probe_fleet(tmp_path, run=run, self_id="server", now=0, registry=REG3)
    del snap["machines"]["mac"]                                   # no longer matches REG3's dev_clone set
    FL.save_snapshot(tmp_path, snap)
    errs = FL.problems(tmp_path, REG3)
    assert any("don't match" in e for e in errs)


def test_problems_detects_bad_schema_version(tmp_path):
    run = _run_for({None: (0, FULL_STDOUT, ""), "rusty": (0, FULL_STDOUT, "")})
    snap = FL.probe_fleet(tmp_path, run=run, self_id="server", now=0, registry=REG3)
    snap["schema"] = 99
    FL.save_snapshot(tmp_path, snap)
    assert any("schema" in e for e in FL.problems(tmp_path, REG3))


def test_problems_detects_bad_entry_fields(tmp_path):
    run = _run_for({None: (0, FULL_STDOUT, ""), "rusty": (0, FULL_STDOUT, "")})
    snap = FL.probe_fleet(tmp_path, run=run, self_id="server", now=0, registry=REG3)
    del snap["machines"]["server"]["error"]                        # quietly drop one field
    FL.save_snapshot(tmp_path, snap)
    assert any("fields are not" in e for e in FL.problems(tmp_path, REG3))


def test_problems_clean_on_well_formed_snapshot(tmp_path):
    run = _run_for({None: (0, FULL_STDOUT, ""), "rusty": (0, FULL_STDOUT, "")})
    snap = FL.probe_fleet(tmp_path, run=run, self_id="server", now=0, registry=REG3)
    FL.save_snapshot(tmp_path, snap)
    assert FL.problems(tmp_path, REG3) == []


def test_committed_snapshot_has_no_drift():
    # The "generated artifact + drift test" lock: the real docs/generated/fleet-capabilities.json in the repo must match
    # machines.toml's dev_clone set and the code's field schema; changing one side without rerunning fleet probe turns this red.
    assert FL.problems(C.REPO_ROOT, C.load()) == []


# ---------------- CLI thin wrapper ----------------

def test_cli_fleet_probe_writes_and_prints(tmp_path, monkeypatch, capsys):
    # cli.py only dispatches: probe_fleet's merge logic has its own tests; this only checks "the probed result is really persisted + printed".
    monkeypatch.setattr(C, "REPO_ROOT", tmp_path)
    canned = {"schema": 1, "machines": {"server": {**FL._empty_entry(), "last_probe_ok": True,
                                                   "capabilities": FL.parse_fields(FULL_STDOUT)}}}
    monkeypatch.setattr(FL, "probe_fleet", lambda root: canned)
    rc = DCLI.main(["fleet", "probe"])
    assert rc == 0
    assert FL.load_snapshot(tmp_path) == canned
    assert "server" in capsys.readouterr().out


def test_cli_fleet_show_does_not_probe(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(C, "REPO_ROOT", tmp_path)
    FL.save_snapshot(tmp_path, {"schema": 1, "machines": {"server": FL._empty_entry()}})

    def boom(*a, **k):
        raise AssertionError("fleet show should not really probe")
    monkeypatch.setattr(FL, "probe_fleet", boom)
    rc = DCLI.main(["fleet", "show"])
    assert rc == 0
    assert "server" in capsys.readouterr().out
