# -*- coding: utf-8 -*-
"""Fixtures specific to tests/. The outbound seal and the shared temporary environment are installed by the repo-root conftest.py."""
from __future__ import annotations

import pytest

from tests.agyfake import agy_io  # re-export: agy pool write-channel fixture
from tests.poolflowfake import fakepool, fp  # re-export: pool flow stand-in fixtures, discovered by pytest via conftest

__all__ = ["agy_io", "fakepool", "fp"]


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
    """A new DB per test (schema gideon owned by gideon_admin); returns (cluster, DB name); the DB is dropped after the test
    (otherwise every PG test leaves a ~9MB / ~300 file DB, one run writes several GB and a flood of file events)."""
    name = pg_cluster.new_db()
    yield pg_cluster, name
    pg_cluster.drop_db(name)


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
def _pool_classify_replay(monkeypatch):
    """Failure / rate-limit judging is done by the pool's `classify_text` / `classify_output`; tests replay real replies (tests/poolreplay.py), no pool connection.
    Tests of "pool unreachable" monkeypatch `poolclient.call` to raise PoolUnreachable themselves."""
    from gideon.agents import poolclient as _PC
    from tests import poolreplay as _PR
    monkeypatch.setattr(_PC, "call", _PR.make_fake(_PC.call))
    _PC._MEMO.clear()
    _PC._SETTLED.clear()
    _PC._USABLE_MEMO.clear()
    from gideon.agents import poolpick as _PPK
    _PPK._ORDER_MEMO.clear()
    monkeypatch.setattr(_PC, "_down_until", 0.0)
    monkeypatch.setattr(_PC, "_down_n", 0)


@pytest.fixture(autouse=True)
def _gideon_test_env(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-cli")   # default to a headless sub-session; main-session privilege tests switch to cli themselves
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
    # Subscription account retirement is decided by the pool (`poolclient.usable_names`, pinned to "undecidable" by the root conftest); retirement tests monkeypatch it themselves
    # A dispatched Codex session asks codex `hooks/list` (starts an app-server child) to trust hooks and read back before starting; tests use a simulator
    # that judges trust from CODEX_HOME's config.toml (tests/codexhooksim.py). Failure-path tests set CodexSession.hook_query themselves.
    from gideon.dev import codexdev as _CXD
    from tests import codexhooksim as _CHS
    monkeypatch.setattr(_CXD, "default_hook_query", _CHS.query)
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
