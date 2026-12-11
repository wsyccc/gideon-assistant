# -*- coding: utf-8 -*-
"""Shared fixtures for the full test suite: pinned local identity + outbound seal.

Outbound seal: tests may never really connect outside (ssh to home machines, HTTP to iCloud / Bark / HA). If a test of a
household harness slips through, the cost is a really changed calendar or a real push to the family.
- sockets may only connect to local loopback;
- subprocesses may not run ssh / scp / rsync / curl / claude / codex / agy / psql / pm2; the only exception: psql to a
  unix socket in a temp dir (the throwaway PG started by tests/pgtmp.py).
The backlog is pinned to file mode (GIDEON_BACKLOG_STORE=file): tests never touch the real backlog DB; DB tests use the `pg_cluster` / `pgdb` fixtures.
pm2: PM2_HOME is pinned under tmp_path; the pm2 CLI auto-starts a God Daemon when none is there, and it outlives the
cleaned-up tmp (hundreds once piled up on server and ate all memory); tests needing pm2 use the stand-ins `deploy._pm2_jlist` / `_restart_pm2`.
Verification that needs real connections is "live acceptance", done by hand outside tests and recorded in progress.md.
"""
from __future__ import annotations

import os
import socket
import subprocess
import tempfile

import pytest

BLOCKED_CMDS = {"ssh", "scp", "rsync", "curl", "wget", "claude", "codex", "agy", "psql", "pm2"}   # agy: runner's read-only consult backend
# The list from `git rev-parse --local-env-vars`: variables that select "which repo to operate on"; always cleared in tests.
GIT_LOCAL_ENV = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
    "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE", "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX", "GIT_SHALLOW_FILE",
    "GIT_COMMON_DIR",
)


class OutboundBlocked(RuntimeError):
    pass


def _tmp_socket_psql(argv) -> bool:
    """psql whose -h points to a really existing dir under the system temp dir (= a throwaway PG's unix socket) -> allowed; nothing else."""
    toks = [str(t) for t in argv]
    if "-h" not in toks or toks.index("-h") + 1 >= len(toks):
        return False
    h = os.path.realpath(toks[toks.index("-h") + 1])
    roots = {os.path.realpath(tempfile.gettempdir()), os.path.realpath("/tmp")}
    return os.path.isdir(h) and any(h.startswith(r + os.sep) for r in roots)


@pytest.fixture(scope="session")
def pg_cluster():
    """One throwaway PG per test session (tests/pgtmp.py).

    No PG runtime: if this machine is a dev_clone machine in `machines.toml` (mac/rusty/server, where pre-push really runs
    the full suite) -> fail with install instructions; otherwise (nobody runs pre-push there) -> skip with the reason.

    Root cause of a real incident: an old version failed only on mac and let server skip silently — server really ran
    pre-push, all PG tests skipped, and a bad commit (a migration not synced into test assertions) went green to origin/main.
    dev_clone machines may never "skip and stay green".
    """
    from tests import pgtmp
    try:
        c = pgtmp.Cluster()
    except RuntimeError:
        from gideon import config as _C
        host = pgtmp.real_host()
        dev_clone_ids = {m.id for m in _C.load().machines if m.dev_clone}
        if host in dev_clone_ids:
            hint = pgtmp.INSTALL_HINT.get(host, "install the PG server binaries (initdb/pg_ctl/postgres) or set up docker")
            pytest.fail(f"this machine ({host}) is a dev_clone machine where pre-push runs the full suite — no PG runtime, "
                        f"and backlog DB tests may not skip silently: {hint}")
        pytest.skip(f"this machine ({host or 'unknown'}) isn't a dev_clone machine (machines.toml) and has no PG runtime; backlog DB tests run on "
                    f"{'/'.join(sorted(dev_clone_ids)) or 'dev_clone machines'}")
    c.start()
    yield c
    c.stop()


@pytest.fixture
def pgdb(pg_cluster):
    """A new DB per test (schema gideon owned by gideon_admin); returns (cluster, DB name)."""
    return pg_cluster, pg_cluster.new_db()


#: Fake CalDAV password: calendar write tests get it from the "secret table" via `fake_caldav_pw` and assert it never enters argv.
FAKE_CALDAV_PW = "app-pw-for-tests-xyz"


@pytest.fixture
def fake_caldav_pw(monkeypatch):
    """Replace `icloud-caldav.pw` in the secret table with a fake (other names still use the real get, which the outbound seal blocks in tests)."""
    from gideon import secretstore
    real_get = secretstore.get
    monkeypatch.setattr(secretstore, "get", lambda name: FAKE_CALDAV_PW if name == "icloud-caldav.pw" else real_get(name))
    return FAKE_CALDAV_PW


@pytest.fixture(autouse=True)
def _gideon_test_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GIDEON_HOST_ID", "mac")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-cli")   # default to a headless sub-session; main-session privilege tests switch to cli themselves
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    # the plain-language output gate is off by default (old tests' bodies aren't in the three-part form); tests of it monkeypatch.delenv("GIDEON_PLAIN") themselves
    monkeypatch.setenv("GIDEON_PLAIN", "off")
    monkeypatch.setenv("GIDEON_BACKLOG_STORE", "file")      # tests never touch the real backlog DB
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "gideon-state"))
    monkeypatch.setenv("PM2_HOME", str(tmp_path / "pm2-home"))   # pm2lock's lock file must not be created in the real ~/.pm2
    # model-account pool seal (model_accounts docs/integration/gideon.md): remove calibration / ledger dir env vars, pin the
    # host root and state files into tmp_path (set locally, they'd apply real correction factors and make tests vary by machine)
    for k in ("MODEL_ACCOUNTS_CALIBRATION_DIR", "MODEL_ACCOUNTS_LEDGER_DIR", "MODEL_ACCOUNTS_CLAUDE_STATE",
              "MODEL_ACCOUNTS_TASKCOST_STATE", "MODEL_ACCOUNTS_KEY_STATE", "MODEL_ACCOUNTS_AGY_STATE",
              "MODEL_ACCOUNTS_CREDS_CACHE", "MODEL_ACCOUNTS_CODEX_API_HOME", "GIDEON_MODEL_ORDERS_FILE",
              "GIDEON_CLAUDE_ACCOUNTS", "GIDEON_CODEX_ACCOUNTS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GIDEON_MODEL_ACCOUNTS_ENV", str(tmp_path / "no-model-accounts.env"))
    monkeypatch.setenv("AGENTKIT_HOST_ROOT", str(tmp_path / "model-accounts-host"))
    monkeypatch.setenv("CODEX_AUTO_STATE_DIR", str(tmp_path / "codex-auto-state"))
    monkeypatch.setenv("ACCOUNT_ORDER", "claude_all claude")
    monkeypatch.setenv("MODEL_ACCOUNTS_AGY_BIN", str(tmp_path / "no-agy"))
    monkeypatch.setenv("GIDEON_MISTAKEBOOK_PATH", str(tmp_path / "mistakebook" / "samples.jsonl"))
    monkeypatch.setenv("GIDEON_MISTAKEBOOK_OFF", "1")
    # the pool's subscription probe returns fake readings by default (the full suite is sealed; tests of reserve lines / rate limits / D1 live probes inject probe_fn)
    from model_accounts import claudepool as _CP
    monkeypatch.setattr(
        _CP, "_probe",
        lambda name, token, *, model="", cache=None, now=0.0: {
            "usable": True, "reply_probe": True, "session_pct": 10.0, "week_pct": 20.0,
            "week_models": {}, "resets": {}, "reason": "test-ok",
        },
    )
    # When git runs hooks it injects repo-scoped variables (pushing from a worktree -> pre-push carries GIT_DIR pointing at the
    # real repo); leaking into tests, every `git -C <tmp>` would operate on the real repo instead (seen for real: a real-git
    # test inside pre-push pushed 7 junk commits to origin main and changed the repo config — origin was a sandbox bare repo then; with the real repo it'd be an incident).
    for k in GIT_LOCAL_ENV:
        monkeypatch.delenv(k, raising=False)

    real_connect = socket.socket.connect

    def guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if isinstance(host, str) and host not in ("127.0.0.1", "::1", "localhost") and self.family != socket.AF_UNIX:
            raise OutboundBlocked(f"outbound connections are forbidden in tests: {address}")
        return real_connect(self, address)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)

    real_popen_init = subprocess.Popen.__init__

    def guarded_popen(self, args, *a, **kw):
        argv0 = args if isinstance(args, str) else (args[0] if args else "")
        name = os.path.basename(str(argv0).split()[0]) if argv0 else ""
        if name in BLOCKED_CMDS and not (name == "psql" and not isinstance(args, str) and _tmp_socket_psql(args)):
            why = "would start an unreapable God Daemon in the temp PM2_HOME; use the stand-in deploy._pm2_jlist" if name == "pm2" else "would connect to a real machine"
            raise OutboundBlocked(f"running {name} is forbidden in tests ({why})")
        return real_popen_init(self, args, *a, **kw)
    monkeypatch.setattr(subprocess.Popen, "__init__", guarded_popen)

    # The commit-hygiene claims ledger: tests must never write to the real repo's ledger — fake sessions' claims would block
    # the owner / other sessions on their next commit. Session env vars are cleared too, so results don't depend on where tests run.
    from pathlib import Path

    from gideon import config as _C
    from gideon.dev import claims as _CL
    monkeypatch.delenv("GIDEON_SESSION", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    # Codex / agy session shells also export session ids (agyproc.session_from_env recognizes them); running pre-push inside a
    # Codex dev session, an inherited CODEX_THREAD_ID made "nearest session id" tests pick up the outer Codex id (red for real)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    # `notify.owner_push` decides "dev session, dry-run by default" by this env var — the tests themselves run inside a
    # dispatch session (the variable is set in the real process env); not clearing it would change tests that don't
    # explicitly test that path (same reasoning as above: results must not depend on where they run).
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    # Production config/notify.toml [channel].mode is feishu; tests pin bark (independent of the production switch, and
    # never accidentally going out via Feishu). Tests of feishu pass a temp table d= or monkeypatch.
    import dataclasses

    from gideon import notifycat as _NC
    real_nc_load = _NC.load
    monkeypatch.setattr(_NC, "load", lambda d=None: dataclasses.replace(real_nc_load(d), mode="bark") if d is None else real_nc_load(d))
    # Dispatcher's default mem_probe reads real local memory; on a 3.8G server running the full suite it often drops below
    # MIN_FREE_MB, so dispatch / selfheal tests without an injected mem_probe all become deferred (results depending on free memory).
    # Pinned to None (= undecidable, no guard); low-memory tests inject mem_probe; tests of available_mb itself use the real function captured at import.
    from gideon.dev import dispatch as _DSP
    monkeypatch.setattr(_DSP, "available_mb", lambda: None)
    # Subscription account retirement takes effect by date (agents/retire.py); tests' fake clocks (NOW mostly after 2027-01) are decoupled from real retirement dates -> empty table by default;
    # retirement tests monkeypatch.setattr(retire, "RETIRED", retire.SCHEDULE) themselves
    from gideon.agents import retire as _RT
    monkeypatch.setattr(_RT, "RETIRED", {})
    real_claim = _CL.claim
    real_root = _C.REPO_ROOT.resolve()

    def guarded_claim(root, session, paths, now=None):
        if Path(root).resolve() == real_root:
            raise AssertionError("a test wrote claims into the real repo's .rules-gate/claims: point REPO_ROOT / root at a temp dir")
        return real_claim(root, session, paths, now)
    monkeypatch.setattr(_CL, "claim", guarded_claim)

    # The gate deny ledger likewise: fake sessions' blocks recorded in the real repo would skew the ledger. pytest.fail
    # (BaseException) can't be swallowed by the hooks' fail-open (except Exception).
    from gideon.dev import denyledger as _DL
    real_append = _DL._append

    def guarded_append(root, session, rec):
        if Path(root).resolve() == real_root:
            pytest.fail("a test recorded a block in the real repo's .rules-gate/deny-ledger: point REPO_ROOT at a temp dir")
        return real_append(root, session, rec)
    monkeypatch.setattr(_DL, "_append", guarded_append)
    yield
