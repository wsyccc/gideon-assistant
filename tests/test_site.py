# -*- coding: utf-8 -*-
"""Own installation (site.toml), the pretend home and the plain model client. Everything talks to 127.0.0.1 only."""
import argparse
import getpass
import io
import json
import os
import urllib.error

import pytest

from gideon import config as C
from gideon import demo as D
from gideon import site as S
from gideon.connectors import _remote as R
from gideon.connectors import ha
from gideon.core.executor import BeforeEffectError, Executor
from gideon.core.store import Store
from gideon.gateway import llm as L
from gideon.gateway.plainclient import PlainClient

ME = getpass.getuser()


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = D.PretendHome()
    monkeypatch.setenv(S.ENV, str(D._install(tmp_path, h)))
    yield h
    h.close()


def call(tmp_path, cap, params, rid=None, who=ME):
    ex = Executor(D.owner(C.load(), S.load()), Store(tmp_path / "r.db"), host="elsewhere")
    return ex.execute(cap, params, principal_kind="cli", principal_id=who, request_id=rid)


def test_demo_runs_and_leaves_nothing(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    assert D.demo() == 0
    assert "Everything behaved as described." in capsys.readouterr().out and not list(tmp_path.glob("gideon-demo-*"))


def test_write_is_read_back_and_not_repeated(home, tmp_path):
    # Red if: the direct path skips the read-back, or a repeated request id touches the house again
    for _ in range(2):
        o = call(tmp_path, "ha.climate_set", {"temp_c": 23}, "r1")
        assert o.status == "succeeded" and home.states["climate.living_room"]["attributes"]["temperature"] == 23
    assert home.calls == ["/api/services/climate/set_temperature"]


def test_only_home_assistant_capabilities_leave_their_machine(home, tmp_path):
    # Red if: a site file lets capabilities of other machines run anywhere
    o = call(tmp_path, "nas.health", {})
    assert o.status == "rejected" and "only runs on" in o.message


def test_without_site_nothing_changes(tmp_path, monkeypatch):
    monkeypatch.setenv(S.ENV, "")
    assert S.load() == S.Site() and not S.runs_here("gideon.connectors.ha:presence")
    assert D.owner(C.load(), S.load()) == C.load()
    assert R._direct_home_assistant(ha.HA_SSH) is None


def test_stranger_and_unknown_entity(home, tmp_path):
    assert call(tmp_path, "ha.climate_set", {"temp_c": 23}, "r1", who="stranger").status == "rejected"
    assert call(tmp_path, "ha.entity_state", {"entity_id": "light.nowhere"}).status == "failed"
    assert home.calls == []


def test_readable_token_is_refused_before_anything_is_sent(home, tmp_path):
    os.chmod(tmp_path / "ha.token", 0o644)
    with pytest.raises(BeforeEffectError, match="must be 0o600"):
        R._direct_home_assistant(ha.HA_SSH)
    assert call(tmp_path, "ha.climate_set", {"temp_c": 23}, "r1").status == "failed" and home.calls == []


@pytest.mark.parametrize("text, why", [
    ('[home_assistant]\nurl = "http://h:8123"\n', "token_file"), ('[home_assistant]\nurl = "ftp://h"\ntoken_file = "t"\n', "must look like"),
    ('[home_assistant]\nurl = "http://u:p@h"\ntoken_file = "t"\n', "must look like"), ('[owner]\nlogn = "x"\n', "logn"),
    ('[home_assistant]\nclimate = "light.x"\n', "climate"), ("not toml", "site.toml")])
def test_broken_site_file_is_an_error(tmp_path, monkeypatch, text, why):
    # Red if: a typo is silently ignored and the author's defaults apply
    (tmp_path / "site.toml").write_text(text)
    monkeypatch.setenv(S.ENV, str(tmp_path / "site.toml"))
    with pytest.raises(S.SiteError, match=why):
        S.load()
    assert call_status(tmp_path) == "rejected"


def call_status(tmp_path):
    return Executor(C.load(), Store(tmp_path / "r.db"), host="server").execute(
        "ha.presence", {}, principal_kind="cli", principal_id="alex").status


def test_localize_needs_every_constant_once():
    site = S.Site(ha_url="http://h:1", ha_token_file="/t", climate="climate.a")
    good = 'TOKEN_FILE = "x"\nBASE = "y"\nCLIMATE = "climate.nest"\n'
    assert S.localize(good, site) == "TOKEN_FILE = '/t'\nBASE = 'http://h:1/api'\nCLIMATE = 'climate.a'\n"
    for bad in ('TOKEN_FILE = "x"\n', good + 'BASE = "z"\n'):
        with pytest.raises(S.SiteError):
            S.localize(bad, site)


def args(**kw):
    base = dict(name="Jo", ha_url="", ha_token_file="", climate="", cover="", model_url="", model="", replace=False)
    return argparse.Namespace(**{**base, **kw})


def test_setup_writes_after_trying(home, tmp_path, monkeypatch, capsys):
    target = tmp_path / "new" / "site.toml"
    monkeypatch.setenv(S.ENV, str(target))
    a = dict(ha_url=home.url, ha_token_file=str(tmp_path / "ha.token"))
    assert D.setup(args(**a, climate="climate.attic")) == 1 and not target.exists()       # not there: says what is
    assert "climate.living_room" in capsys.readouterr().err
    assert D.setup(args(**a, climate="climate.living_room")) == 0
    assert target.stat().st_mode & 0o777 == 0o600 and S.load().climate == "climate.living_room"
    assert home.token not in target.read_text() + capsys.readouterr().out
    assert D.setup(args(**a)) == 2 and D.setup(args(**a, replace=True)) == 0              # never overwrites unasked


def test_setup_wrong_token_writes_nothing(home, tmp_path, monkeypatch):
    monkeypatch.setenv(S.ENV, str(tmp_path / "new.toml"))
    D._private(tmp_path / "bad", "nope")
    assert D.setup(args(ha_url=home.url, ha_token_file=str(tmp_path / "bad"))) == 1 and not (tmp_path / "new.toml").exists()


def reply(msg, finish="stop"):
    return lambda req, timeout: io.BytesIO(json.dumps({"choices": [{"message": msg, "finish_reason": finish}]}).encode())


def model(opener, seen=None):
    cfg = L.LLMConfig("http://127.0.0.1:9/v1", model="m", api="openai")
    c = PlainClient(cfg.base_url, cfg.model, opener=opener, on_record=(seen if seen is not None else []).append)
    return L.LocalLLM(cfg, client=c)


def test_plain_model_server_tool_call_and_record():
    seen = []
    out = model(reply({"content": None, "tool_calls": [{"id": "1", "function": {"name": "f", "arguments": {"a": 1}}}]}), seen).chat(
        [{"role": "user", "content": "secret words"}], [{"type": "function"}], catalog=False)
    assert out["content"] == "" and json.loads(out["tool_calls"][0]["function"]["arguments"]) == {"a": 1}
    assert seen[0]["outcome"] == "ok" and "secret words" not in json.dumps(seen)


def test_plain_model_server_failures():
    def fail(e):
        def f(req, timeout):
            raise e
        return f
    http = lambda code: urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(b"why"))      # noqa: E731
    msgs = [{"role": "user", "content": "x"}]
    for opener, exc in ((fail(http(503)), L.LLMRateLimited), (fail(http(404)), L.LLMUnavailable), (fail(OSError("down")), L.LLMUnavailable),
                        (lambda req, timeout: io.BytesIO(b"<html>"), L.LLMUnavailable), (reply({"content": "cut"}, "length"), L.LLMTruncated)):
        with pytest.raises(exc):
            model(opener).chat(msgs, [], catalog=False)


def test_model_configuration(tmp_path):
    p = tmp_path / "gateway.toml"
    p.write_text('api = "openai"\nbase_url = "http://127.0.0.1:9/v1/"\nmodel = "m"\n')
    c = L.make_client(L.LLMConfig.load(p))
    assert isinstance(c, PlainClient) and c.model == "m"
    for bad in (L.LLMConfig("http://x", api="openai"), L.LLMConfig("http://x", api="other")):
        with pytest.raises(L.LLMUnavailable, match="gateway.toml"):
            L.make_client(bad)
