# -*- coding: utf-8 -*-
"""codex account picking / outcome reporting via the pool interface (bl-39215d2d, `agents/poolcodex.py`): reply parsing (real recorded shape), symlinked credentials, child env, pool unreachable.

Reply shapes come from real `pick_family family=codex` replies of the friday pool (0.22) (unrelated long fields removed).
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from gideon.agents import creds as CR
from gideon.agents import poolclient as PC
from gideon.agents import poolcodex as PX

POOL_HOST_ENVELOPE = {
    "rc": 0,
    "result": {"account": "codex:codex", "name": "codex", "tier": "subscription", "home": "/pool/.codex",
               "env": ["CODEX_API_KEY", "CODEX_HOME", "OPENAI_API_KEY"], "key_sha": "", "argv": [], "kind": "choice"},
    "remote": {"pool_host": True, "env": {}, "env_from_files": {}, "usable_remotely": False,
               "env_file": "PLACEHOLDER"},
}
REMOTE_ENVELOPE = {
    "rc": 0,
    "result": {"account": "codex:codex_a", "name": "codex_a", "tier": "subscription", "key_sha": "", "kind": "choice"},
    "remote": {"env": {"CODEX_API_KEY": "", "CODEX_HOME": "~/.codex_a", "OPENAI_API_KEY": ""},
               "env_from_files": {}, "usable_remotely": True, "why": ""},
}
WAIT_ENVELOPE = {"rc": 75, "result": {"kind": "wait", "until": 1797759356.0,
                                      "reasons": {"codex": "rate limited", "codex_a": "caller said skip"}}, "env_file": ""}


def test_parse_pool_host_choice_reads_env_file_and_remote_expands_home(tmp_path, monkeypatch):
    # Red if: the pool host (friday) doesn't read env_file (empty env = no CODEX_HOME); other machines don't expand ~/ to their own home; empty-value keys aren't treated as "strip"
    envfile = tmp_path / "pick.env"
    envfile.write_text("CODEX_API_KEY=\nCODEX_HOME=/pool/.codex\nOPENAI_API_KEY=\n", encoding="utf-8")
    env = json.loads(json.dumps(POOL_HOST_ENVELOPE))
    env["remote"]["env_file"] = str(envfile)
    pk = PX.parse(env)
    assert pk.is_choice and pk.account == "codex:codex" and pk.name == "codex" and not pk.paid and pk.usable
    assert pk.pool_home == "/pool/.codex" and pk.env["CODEX_API_KEY"] == ""
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    pk2 = PX.parse(REMOTE_ENVELOPE)
    assert pk2.pool_home == os.path.expanduser("~/.codex_a") and pk2.usable


def test_parse_wait_unusable_and_unknown_shapes():
    # Red if: rc 75 / wait counts as having an account; an unreadable env file from the pool counts as usable; an unrecognized reply counts as an account
    pk = PX.parse(WAIT_ENVELOPE)
    assert pk.kind == PX.WAIT and pk.until == 1797759356.0 and pk.reasons["codex"] == "rate limited"
    gone = json.loads(json.dumps(POOL_HOST_ENVELOPE))
    gone["remote"]["env_file"] = "/nonexistent/pick.env"
    assert PX.parse(gone).usable is False and PX.parse(gone).why
    assert PX.parse({"rc": 1, "result": {}}).kind == PX.ERROR
    assert PX.parse({"rc": 0, "result": "oops"}).kind == PX.ERROR
    assert "env" not in repr(PX.parse(REMOTE_ENVELOPE))                       # ⛔ env holds credentials, not in repr


def test_pick_args_and_pool_down_is_error_not_a_local_guess():
    # Red if: allow_paid=False lacks no_keys; avoid isn't passed; an unreachable pool raises out / counts as an account
    seen = {}

    def ok(args):
        seen.update(args)
        return WAIT_ENVELOPE
    pk = PX.pick("gideon/x", allow_paid=False, avoid=["codex:codex"], machine="mac", call_fn=ok)
    assert pk.kind == PX.WAIT and seen == {"family": "codex", "caller": "gideon/x", "allow_paid": False, "no_keys": True,
                                           "avoid": ["codex:codex"], "machine": "mac"}

    def down(args):
        raise PC.PoolUnreachable("unreachable")
    err = PX.pick("gideon/x", call_fn=down)
    assert err.kind == PX.ERROR and "PoolUnreachable" in err.why
    for exc in (PC.PoolAuthError("401"), PC.PoolToolError("pick_family", "bad")):
        def boom(args, exc=exc):
            raise exc
        assert PX.pick("gideon/x", call_fn=boom).kind == PX.ERROR


def test_report_sends_limited_with_until_and_spools_when_pool_is_down(tmp_path, monkeypatch):
    # Red if: limited lacks until (pool uses default cooldown) / ok carries until; an unreachable pool raises out (session wrap-up crashes) or drops the outcome
    sent = []
    assert PX.report("codex:codex", "limited", reason="usage limit", until=123.0, call_fn=lambda a: sent.append(a) or {"sent": True})
    assert sent[0]["until"] == 123.0 and sent[0]["outcome"] == "limited" and sent[0]["family"] == "codex"
    PX.report("codex:codex", "ok", until=123.0, call_fn=lambda a: sent.append(a) or {"sent": True})
    assert sent[1]["until"] is None and sent[1]["output_text"] is None
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))

    def down(*a, **k):
        raise PC.PoolUnreachable("unreachable")
    monkeypatch.setattr(PC, "call", down)
    assert PX.report("codex:codex", "auth_failed", reason="401") is False
    spooled = [json.loads(x) for x in PC.spool_path().read_text(encoding="utf-8").splitlines()]
    assert spooled[0]["tool"] == "report_outcome" and spooled[0]["args"]["outcome"] == "auth_failed"


def test_report_scrubs_secrets_out_of_the_reason_before_it_leaves_the_machine():
    # Red if: keys / JWTs in the raw error text are sent to the pool as is (pool log / pending queue on disk)
    sent = []
    key = "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWX1234"
    PX.report("codex-api:codex_a", "auth_failed", reason=f"401 bad key {key}", call_fn=lambda a: sent.append(a) or {"sent": True})
    assert key not in json.dumps(sent[0]) and sent[0]["output_text"]


def test_session_env_blank_values_unset_inherited_keys_and_subscription_gets_dead_refresh(tmp_path):
    # Red if: a subscription session inherits CODEX_API_KEY from the shell (overrides subscription login) / the refresh URL isn't dead-ended
    pick = PX.Pick(PX.CHOICE, account="codex:codex", name="codex", tier="subscription",
                   env={"CODEX_API_KEY": "", "OPENAI_API_KEY": "", "CODEX_HOME": "/pool/.codex"})
    env = PX.session_env(pick, tmp_path / "home")
    assert env["CODEX_HOME"] == str(tmp_path / "home") and env["CODEX_REFRESH_TOKEN_URL_OVERRIDE"] == PX.DEAD_REFRESH_URL
    assert env.get("CODEX_API_KEY") == "" and env.get("OPENAI_API_KEY") == ""


def test_link_auth_symlinks_pool_file_and_never_copies_credentials(tmp_path):
    # Red if: auth.json is copied into Gideon's own file (credentials land in Gideon's dirs); the paid slot links subscription credentials too; the pool's copy is changed / deleted
    pool_home = tmp_path / "pool"
    pool_home.mkdir()
    (pool_home / "auth.json").write_text('{"tokens":{"access_token":"A","refresh_token":""}}', encoding="utf-8")
    home = tmp_path / "run"
    home.mkdir()
    pk = PX.Pick(PX.CHOICE, account="codex:codex", name="codex", tier="subscription", env={"CODEX_HOME": str(pool_home)})
    assert PX.link_auth(pk, home) == ""
    link = home / "auth.json"
    assert link.is_symlink() and os.readlink(link) == str(pool_home / "auth.json")
    assert PX.link_auth(pk, home) == ""                                           # idempotent: relinking is no error
    PX.unlink_auth(home)
    assert not link.exists() and not link.is_symlink() and (pool_home / "auth.json").exists()
    paid = PX.Pick(PX.CHOICE, account="codex-api:x", name="x", tier="paid", key_sha="k", env={"CODEX_API_KEY": "sk-1"})
    assert PX.link_auth(paid, home) == "" and not (home / "auth.json").is_symlink()
    missing = PX.Pick(PX.CHOICE, account="codex:c", name="c", tier="subscription", env={"CODEX_HOME": str(tmp_path / "none")})
    assert "no auth.json" in PX.link_auth(missing, home) and not (home / "auth.json").is_symlink()


def test_link_auth_never_raises_and_parse_survives_odd_reasons(tmp_path):
    # Red if: a symlink OSError (target unwritable / occupied) escapes CodexBackend.run; a non-dict wait reasons makes pick raise AttributeError
    pool_home = tmp_path / "pool"
    pool_home.mkdir()
    (pool_home / "auth.json").write_text("{}", encoding="utf-8")
    home = tmp_path / "run"
    (home / "auth.json").mkdir(parents=True)                              # placeholder: unlink fails
    (home / "auth.json" / "x").write_text("1")
    pk = PX.Pick(PX.CHOICE, account="codex:codex", name="codex", tier="subscription", env={"CODEX_HOME": str(pool_home)})
    assert "symlink" in PX.link_auth(pk, home)
    odd = PX.parse({"rc": 75, "result": {"kind": "wait", "until": "soon", "reasons": ["a", "b"]}})
    assert odd.kind == PX.WAIT and odd.until is None and odd.reasons == {}


def test_ready_and_source_stamp(tmp_path):
    # Red if: an account whose auth.json hasn't reached this machine counts as usable (starting codex gives 401); the paid slot also requires the subscription auth.json; fingerprint unchanged after rewrite
    home = tmp_path / "pool"
    home.mkdir()
    sub = PX.Pick(PX.CHOICE, account="codex:codex", name="codex", tier="subscription", env={"CODEX_HOME": str(home)})
    assert "no auth.json" in PX.ready(sub) and PX.source_stamp(sub) is None
    (home / "auth.json").write_text("{}", encoding="utf-8")
    assert PX.ready(sub) == "" and PX.source_stamp(sub) is not None
    before = PX.source_stamp(sub)
    (home / "auth.json").write_text('{"x":1}', encoding="utf-8")
    assert PX.source_stamp(sub) != before
    paid = PX.Pick(PX.CHOICE, account="codex-api:x", name="x", tier="paid", key_sha="k", env={"CODEX_API_KEY": "sk"})
    assert PX.ready(paid) == "" and PX.ready(PX.Pick(PX.CHOICE, account="a", why="env unreadable", usable=False)) == "env unreadable"


def test_child_env_strips_pool_blanks_and_sets_dead_refresh_only_for_subscription(tmp_path):
    # Red if: keys the pool says to strip (empty CODEX_API_KEY=) stay in the child; the subscription slot lacks the dead refresh URL (codex refreshes / changes the pool's file); the paid slot has it
    base = {"PATH": "/usr/bin", "CODEX_API_KEY": "stale", "OPENAI_API_KEY": "stale"}
    sub = PX.Pick(PX.CHOICE, account="codex:codex", name="codex", tier="subscription",
                  env={"CODEX_API_KEY": "", "OPENAI_API_KEY": "", "CODEX_HOME": "/pool/.codex"})
    env = PX.child_env(sub, tmp_path / "run", base)
    assert "CODEX_API_KEY" not in env and "OPENAI_API_KEY" not in env and env["CODEX_HOME"] == str(tmp_path / "run")
    assert env["CODEX_REFRESH_TOKEN_URL_OVERRIDE"].startswith("http://127.0.0.1:") and env["PATH"] == "/usr/bin"
    paid = PX.Pick(PX.CHOICE, account="codex-api:x", name="x", tier="paid", key_sha="k", env={"CODEX_API_KEY": "sk-1"})
    penv = PX.child_env(paid, tmp_path / "run", base)
    assert penv["CODEX_API_KEY"] == "sk-1" and "CODEX_REFRESH_TOKEN_URL_OVERRIDE" not in penv
    assert base["CODEX_API_KEY"] == "stale"                                       # input not mutated


def test_purge_legacy_credential_copies(tmp_path):
    # Red if: an old cached credentials.json (copy of the NAS token) stays in the state dir
    (tmp_path / "credentials.json").write_text('{"claude": {}}', encoding="utf-8")
    (tmp_path / "keep.json").write_text("{}", encoding="utf-8")
    assert CR.purge_legacy_copies(tmp_path) == ["credentials.json"] and not (tmp_path / "credentials.json").exists()
    assert (tmp_path / "keep.json").exists() and CR.purge_legacy_copies(tmp_path) == []


def test_no_gideon_code_writes_or_fetches_account_credentials():
    # Red if (bl-39215d2d acceptance): Gideon code again fetches account credentials from the DB / generates auth.json / caches credentials.json / wraps the pool in a shell
    root = Path(__file__).resolve().parents[1] / "src" / "gideon"
    banned = ("dev_harness_secret.claude_tokens", "dev_harness_secret.codex_auth", "managed_auth", "chatgptAuthTokens",
              "deploy install", "watch_tags", "reinstall_if_upgraded")
    hits = []
    for f in root.rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        hits += [f"{f.relative_to(root)}:{b}" for b in banned if b in text]
    assert hits == []
    assert not (root / "dev" / "poolsvc.py").exists()
