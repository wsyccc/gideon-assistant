# -*- coding: utf-8 -*-
"""The model panel's HTTP API for HA (bl-7e27f076): auth, read, change / reset / undo with readback, refusal reasons.
Starts a real loopback HTTP server + throwaway PG; pool / catalogs / reminders are all fakes.
Chinese by design: asserted refusal messages and source labels are shown in the HA panel."""
from __future__ import annotations

import http.client
import json
import socket
import threading
import time

import pytest

from gideon import modelapi as API, notifyclient, secretstore as SS
from gideon.agents import agy as AG, claude as CL, codex as CX, modelcatalog as MC, modelprefs as MP
from gideon.agents import modeltiers as MT
from gideon.dev import backlogdb as BD
from tests import test_model_panel as PANEL

ALEX = "ha-user-alex-example"
SAM = "ha-user-sam-example"
TOKEN = "panel-token-for-tests-0123456789"
MODELS = PANEL.MODELS
db = PANEL.db                                   # the same throwaway PG fixture


@pytest.fixture
def pushed(monkeypatch):
    sent: list = []
    monkeypatch.setattr(notifyclient, "push", lambda *a, **k: sent.append(a))
    return sent


@pytest.fixture
def lists(monkeypatch):
    for mod, engine in ((CL, "claude"), (CX, "codex"), (AG, "agy")):
        monkeypatch.setattr(mod, "list_models", lambda engine=engine: MODELS[engine])


@pytest.fixture
def token_file(tmp_path):
    f = tmp_path / "model-panel.token"
    f.write_text(TOKEN + "\n", encoding="utf-8")
    f.chmod(0o600)
    return f


@pytest.fixture
def call(token_file):
    srv = API.Server(("127.0.0.1", 0), API.make_handler(token_file), ["127.0.0.1"])
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    def go(method, path, body=None, *, auth=f"Bearer {TOKEN}", raw=None):
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
        headers = {} if auth is None else {"Authorization": auth}
        data = raw if raw is not None else (None if body is None else json.dumps(body))
        c.request(method, path, body=data, headers=headers)
        r = c.getresponse()
        text = r.read().decode("utf-8")
        c.close()
        return r.status, (json.loads(text) if text else {}), text
    yield go
    srv.shutdown()
    srv.server_close()


def post(call, path, **doc):
    return call("POST", path, {"user_id": ALEX, **doc})[:2]


def level(view, name):
    return next(x for x in view["levels"] if x["id"] == name)


def names(row):
    return [e["engine"] for e in row["engines"]]


def test_every_request_without_the_token_is_401_and_changes_nothing(db, call, pushed):
    # Red if: a method / path bypasses auth; a wrong key can read or change; the 401 leaks panel content or whether a path exists
    body = {"user_id": ALEX, "level": "doctor", "engines": ["claude"]}
    for auth in (None, "Bearer wrong", TOKEN, "Basic " + TOKEN, "Bearer ", "Bearer \xff\xfe"):
        for method, path in (("GET", "/models"), ("POST", "/models/order"), ("GET", "/nope"), ("PUT", "/models"),
                             ("DELETE", "/models/order"), ("OPTIONS", "/models")):
            code, j, _ = call(method, path, body if method == "POST" else None, auth=auth)
            assert (code, j["status"]) == (401, "unauthorized"), (auth, method, path)
            assert set(j) == {"ok", "status", "error"}
    assert MP.ModelPrefs().orders() == {} and pushed == []


@pytest.mark.parametrize("damage", ["gone", "empty", "wide"])
def test_unreadable_token_file_refuses_everyone(db, call, token_file, damage):
    # Red if: still allowed with the key file gone / empty / too permissive (empty key with empty Bearer neither)
    if damage == "gone":
        token_file.unlink()
    elif damage == "empty":
        token_file.write_text("")
    else:
        token_file.chmod(0o644)
    for auth in (f"Bearer {TOKEN}", "Bearer "):
        assert call("GET", "/models", auth=auth)[0] == 401


def test_read_gives_levels_features_dropdowns_and_no_credentials(db, call, lists, pushed):
    # Red if: the read lacks levels / features / choice lists; a disabled or incapable model in a dropdown; key or internal marks in the response
    assert post(call, "/models/catalog")[0] == 200
    code, view, text = call("GET", "/models")
    assert code == 200 and view["ok"] and view["live"] is True and view["source"] == "db" and view["undo"] is None
    assert {x["id"] for x in view["levels"]} == set(MP.LEVELS) and view["features"]
    claude = next(e for e in level(view, "dev")["engines"] if e["engine"] == "claude")
    assert claude["model"] and claude["choices"] == ["claude-sonnet-5-6", "claude-opus-5-6"] and "overridden" not in claude
    agy = next(e for e in level(view, "dev")["engines"] if e["engine"] == "agy")
    assert agy["choices"] == ["gemini-helium-medium"]
    assert "gpt-6.2-astra" not in text and TOKEN not in text and '"w"' not in text
    assert view["catalogs"]["claude"]["fetched_at"] and set(view["catalogs"]["claude"]["models"][0]) == set(API.CATALOG_KEYS)


def test_order_change_reset_and_undo_return_what_was_read_back(db, call, pushed):
    # Red if: no readback after writing; reset / undo ineffective; replaying the same undo goes one step further back
    default = names(level(call("GET", "/models")[1], "doctor"))
    code, j = post(call, "/models/order", level="doctor", engines=["claude", "codex"])
    assert code == 200 and j["changed"] and j["new"] == ["claude", "codex"]
    assert names(j["readback"]) == ["claude", "codex"] and j["readback"]["source"] == "改过"
    code, j = post(call, "/models/reset", level="doctor")
    assert code == 200 and names(j["readback"]) == default and j["readback"]["source"] == "默认"
    undo = call("GET", "/models")[1]["undo"]
    assert undo["key"] == "order:doctor" and undo["by"].startswith("alex-ha@") and "w" not in undo["new"]
    code, j = post(call, "/models/undo", id=undo["id"])
    assert code == 200 and names(j["readback"]) == ["claude", "codex"]
    code, j = post(call, "/models/undo", id=undo["id"])                     # replay
    assert (code, j["status"]) == (409, "rejected") and "撤过" in j["error"]
    assert MP.ModelPrefs().orders()["doctor"] == ("claude", "codex")
    assert len(pushed) == 3                                                 # one reminder each for change / reset / undo


def test_comma_string_order_is_accepted(db, call, pushed):
    # Red if: a comma string from an HA template is rejected
    code, j = post(call, "/models/order", level="review", engines="claude, codex")
    assert code == 200 and names(j["readback"]) == ["claude", "codex"]


def test_model_change_and_undo_and_models_have_no_default_to_reset_to(db, call, lists, pushed):
    # Red if: a model can't be changed / readback wrong / undo fails; a model "reset" overwrites the DB with the repo copy again
    before = MT.seed()["claude.doctor"].model
    code, j = post(call, "/models/set", name="claude.doctor", model="claude-sonnet-5-6", effort="medium")
    assert code == 200, j
    assert j["readback"] == {"name": "claude.doctor", "model": "claude-sonnet-5-6", "effort": "medium"}
    code, j = post(call, "/models/reset", name="claude.doctor")
    assert (code, j["status"]) == (409, "rejected") and "撤回" in j["error"]
    assert MT.resolve("claude", "doctor").model == "claude-sonnet-5-6"
    change = call("GET", "/models")[1]["undo"]["id"]
    code, j = post(call, "/models/undo", id=str(change))
    assert code == 200 and j["readback"]["model"] == before


def test_only_alex_may_write(db, call, pushed):
    # Red if: another HA user / no user / an identity other than the principal can change things
    for uid in (SAM, "", None, "alex", ["x"]):
        code, j, _ = call("POST", "/models/order", {"user_id": uid, "level": "doctor", "engines": ["claude"]})
        assert (code, j["status"]) == (403, "forbidden"), uid
    assert call("POST", "/models/order", {"level": "doctor", "engines": ["claude"]})[0] == 403
    assert MP.ModelPrefs().orders() == {} and pushed == []


@pytest.mark.parametrize("path,doc,code,word", [
    ("/models/order", {"level": "doctor", "engines": []}, 409, "至少要留一个"),
    ("/models/order", {"level": "nope", "engines": ["claude"]}, 409, "没有这一档"),
    ("/models/order", {"level": "cloud", "engines": ["claude"]}, 409, "不单独设"),
    ("/models/order", {"level": "doctor"}, 400, "engines"),
    ("/models/order", {"engines": ["claude"]}, 400, "缺 level"),
    ("/models/reset", {}, 400, "给且只给一个"),
    ("/models/reset", {"level": "doctor", "name": "claude.doctor"}, 400, "给且只给一个"),
    ("/models/set", {"name": "qwen.default", "model": "x"}, 409, "本地模型"),
    ("/models/set", {"name": "codex.brandnew", "model": "gpt-6.2-sol"}, 409, "没有这一项"),
    ("/models/set", {"name": "codex.default", "model": "gpt-6.2-astra"}, 409, "astra"),
    ("/models/set", {"name": "codex.default", "effort": "max"}, 409, "high"),
    ("/models/set", {"name": "claude.dev", "model": "claude-blind-1"}, 409, "不能看图"),
    ("/models/set", {"name": "claude.dev", "model": 5}, 400, "文字"),
    ("/models/undo", {}, 400, "缺 id"),
    ("/models/undo", {"id": True}, 400, "缺 id"),
    ("/models/undo", {"id": 999}, 409, "没有可撤回"),
])
def test_refusals_say_why_and_write_nothing(db, call, lists, pushed, path, doc, code, word):
    # Red if: an invalid change is written / a refusal has no reason
    got, j = post(call, path, **doc)
    assert got == code and word in j["error"], j
    assert pushed == [] and MP.ModelPrefs().history() == []


def test_bad_bodies(db, call):
    # Red if: a malformed request crashes the handler thread / passes as an empty change
    assert call("POST", "/models/order", raw="{")[0] == 400
    assert call("POST", "/models/order", raw="[1]")[0] == 400
    assert call("POST", "/models/order", raw="")[0] == 400
    assert call("POST", "/models/order", raw="x" * (API.BODY_MAX + 1))[0] == 413
    assert call("GET", "/models/order")[0] == 404 and call("POST", "/models", raw="{}")[0] == 404


def test_database_down_read_is_marked_stale_and_write_is_refused(db, call, pushed, monkeypatch):
    # Red if: with the DB unreadable the panel gets cache / defaults as current; or blind edits happen
    assert call("GET", "/models")[1]["live"] is True

    class Down:
        timeout = 1

        def run(self, sql):
            raise BD.DbError("unreachable")
    monkeypatch.setattr(MT, "_db", lambda root=None: (Down(), "gideon", "server"))
    code, view, _ = call("GET", "/models")
    assert code == 200 and view["live"] is False and view["catalogs"] == {} and view["undo"] is None
    code, j = post(call, "/models/order", level="doctor", engines=["claude"])
    assert (code, j["status"]) == (409, "rejected") and "不盲改" in j["error"]


def test_unexpected_write_error_is_unknown_and_hides_the_text(db, call, monkeypatch):
    # Red if: an error mid-write is reported as "failed, retry"; the raw exception (maybe with credentials) reaches the response
    def boom(*a, **k):
        raise RuntimeError("token=SECRET-VALUE")
    monkeypatch.setattr(MP.ModelPrefs, "set_order", boom)
    code, j = post(call, "/models/order", level="doctor", engines=["claude"])
    assert (code, j["status"]) == (502, "unknown") and "SECRET" not in json.dumps(j)


def test_readback_failure_after_a_write_is_unknown(db, call, pushed, monkeypatch):
    # Red if: success reported although the current value can't be read back
    def gone(level_id):
        raise API.Unread
    monkeypatch.setattr(API, "_read_level", gone)
    code, j = post(call, "/models/order", level="doctor", engines=["claude"])
    assert (code, j["status"]) == (502, "unknown") and "读不回来" in j["error"]


def test_failed_reminder_does_not_turn_a_committed_write_into_unknown(db, call, monkeypatch):
    # Red if: the reminder push raises and the API reports a committed change as unknown
    def boom(*a, **k):
        raise RuntimeError("push failed")
    monkeypatch.setattr(notifyclient, "push", boom)
    code, j = post(call, "/models/order", level="doctor", engines=["claude"])
    assert code == 200 and names(j["readback"]) == ["claude"]


def test_dropdown_choices_match_what_the_write_path_accepts():
    # Red if: the dropdown offers models the write path rejects (no vision / too little context / disabled)
    ids = MC.choices(MODELS["claude"], "claude", "dev")
    assert ids == ["claude-sonnet-5-6", "claude-opus-5-6"]
    assert "claude-tiny-1" in MC.choices(MODELS["claude"], "claude", "doctor")


def test_other_source_addresses_are_cut_off_even_with_the_token(token_file):
    # Red if: another machine with a copied key can call
    srv = API.Server(("127.0.0.1", 0), API.make_handler(token_file), ["10.0.1.252"])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        with pytest.raises((http.client.HTTPException, OSError)):
            c.request("GET", "/models", headers={"Authorization": f"Bearer {TOKEN}"})
            c.getresponse()
    finally:
        srv.shutdown()
        srv.server_close()


def test_connections_beyond_the_cap_are_dropped(token_file, monkeypatch):
    # Red if: no connection cap, idle connections pile up threads; the slot isn't returned after disconnect
    monkeypatch.setattr(API, "MAX_CONNECTIONS", 1)
    srv = API.Server(("127.0.0.1", 0), API.make_handler(token_file), ["127.0.0.1"])
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def answer():
        s = socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=10)
        try:
            s.sendall(b"GET /x HTTP/1.0\r\n\r\n")
            return s.recv(4096)
        except OSError:
            return b""
        finally:
            s.close()
    try:
        idle = socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=10)
        assert answer() == b""
        idle.close()
        for _ in range(100):
            if (got := answer()):
                break
            time.sleep(0.05)
        assert b" 401 " in got
    finally:
        srv.shutdown()
        srv.server_close()


def test_change_by_someone_else_before_readback_is_flagged(db, call, pushed, monkeypatch):
    # Red if: someone changes it again before the readback and the API doesn't say, so the current value looks like your own
    assert post(call, "/models/order", level="doctor", engines=["claude"])[1]["superseded"] is False
    real = API._read_level

    def raced(level_id):
        MP.ModelPrefs().set_order(level_id, ["agy"], notify=lambda *a: None)
        return real(level_id)
    monkeypatch.setattr(API, "_read_level", raced)
    code, j = post(call, "/models/order", level="doctor", engines=["codex"])
    assert code == 200 and j["superseded"] is True and j["readback"]["stored"] == ["agy"]


def test_catalog_write_with_unknown_outcome_is_not_reported_as_refused(db, call, lists, monkeypatch):
    # Red if: a catalog write timeout (maybe committed) reported as "not written"
    rw = MT._db()[0]
    real = rw.run

    def lost(sql):
        if sql.startswith("INSERT INTO gideon.model_catalog"):
            raise BD.UnknownOutcome("timeout")
        return real(sql)
    monkeypatch.setattr(rw, "run", lost)
    code, j = post(call, "/models/catalog")
    assert (code, j["status"]) == (502, "unknown"), j


def test_truncated_body_is_not_executed(db, token_file, pushed):
    # Red if: the client disconnects early and a truncated body that happens to be valid JSON is executed
    srv = API.Server(("127.0.0.1", 0), API.make_handler(token_file), ["127.0.0.1"])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        body = json.dumps({"user_id": ALEX, "level": "doctor", "engines": ["claude"]}).encode()
        s = socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=10)
        s.sendall(f"POST /models/order HTTP/1.0\r\nAuthorization: Bearer {TOKEN}\r\n"
                  f"Content-Length: {len(body) + 50}\r\n\r\n".encode() + body)
        s.shutdown(socket.SHUT_WR)
        got = b"".join(iter(lambda: s.recv(4096), b""))
        s.close()
    finally:
        srv.shutdown()
        srv.server_close()
    assert b" 400 " in got.split(b"\r\n")[0] and MP.ModelPrefs().orders() == {}


def test_lone_surrogate_in_a_name_still_gets_a_json_answer(db, call):
    # Red if: a lone surrogate in the error text makes encoding the response raise, the client gets nothing
    code, j, _ = call("POST", "/models/order", raw='{"user_id": "%s", "level": "\\ud800", "engines": ["x"]}' % ALEX)
    assert code == 409 and j["status"] == "rejected"


@pytest.mark.parametrize("path,doc", [
    ("/models/order", {"level": "doctor", "engines": ["claude"]}),
    ("/models/set", {"name": "claude.doctor", "model": "claude-sonnet-5-6"}),
])
def test_commit_with_unknown_outcome_is_not_reported_as_refused(db, call, lists, pushed, monkeypatch, path, doc):
    # Red if: commit times out, readback sees no record yet, and the API says "not allowed, not written"
    rw = MT._db()[0]
    real = rw.run

    def lost(sql):
        if sql.startswith("BEGIN;"):
            raise BD.UnknownOutcome("timeout")
        return real(sql)
    monkeypatch.setattr(rw, "run", lost)
    code, j = post(call, path, **doc)
    assert (code, j["status"]) == (502, "unknown"), j


def test_catalog_refresh_reports_what_actually_got_stored(db, call, lists, monkeypatch):
    # Red if: success reported with no catalog fetched; partial failure not marked
    code, j = post(call, "/models/catalog")
    codex = j["readback"]["codex"]
    assert code == 200 and (codex["refreshed"], codex["count"], codex["note"]) == (True, 2, "")

    def broken(*a, **k):
        raise ValueError("Codex 模型清单取不到")
    monkeypatch.setattr(CX, "list_models", broken)
    code, j = post(call, "/models/catalog")
    assert code == 200 and j["readback"]["codex"]["refreshed"] is False and j["readback"]["claude"]["refreshed"] is True
    monkeypatch.setattr(CL, "list_models", broken)
    monkeypatch.setattr(AG, "list_models", broken)
    code, j = post(call, "/models/catalog")
    assert (code, j["status"]) == (409, "rejected") and "一家都没刷新成" in j["error"]


def test_undo_does_not_reach_settings_outside_the_panel(db, call, pushed):
    # Red if: the API undoes CLI changes to local models / tiers outside the panel
    MP.ModelPrefs().tiers.set_tier("qwen.default", model="local-x", notify=lambda *a: None)
    last = MP.ModelPrefs().last_change()["id"]
    assert call("GET", "/models")[1]["undo"] is None
    code, j = post(call, "/models/undo", id=last)
    assert code == 409 and "面板以外" in j["error"]
    assert MP.ModelPrefs().tiers.table()["qwen.default"].model == "local-x"


class FakeStore:
    def __init__(self, value=""):
        self.value, self.puts = value, 0

    def digest(self, name):
        return SS.sha(self.value) if self.value else ""

    def put(self, name, value):
        self.value, self.puts = value, self.puts + 1
        return SS.sha(value)

    def create(self, name, value):
        if self.value:
            return False
        self.put(name, value)
        return True

    def get_to_file(self, name, dest):
        SS.write_private(dest, self.value + "\n")
        return SS.sha(self.value)


def test_token_is_created_once_and_only_replaced_on_rotate(tmp_path, monkeypatch, capsys):
    # Red if: the key is rotated every run (HA breaks at once); the key is printed
    store, dest = FakeStore(), tmp_path / "t"
    monkeypatch.setattr(API, "_store", lambda: store)
    monkeypatch.setattr(API, "token_path", lambda: dest)
    assert API.main(["token"]) == 0 and len(store.value) >= 32 and dest.stat().st_mode & 0o777 == 0o600
    first = store.value
    assert API.main(["token"]) == 0 and (store.value, store.puts) == (first, 1)
    assert API.main(["token", "--rotate"]) == 0 and store.value != first
    out = capsys.readouterr()
    assert first not in out.out + out.err and store.value not in out.out + out.err


def test_concurrent_first_time_setup_does_not_replace_the_delivered_token(db):
    # Red if: two concurrent initializations, the later replaces the key already handed out
    store = API._store()
    assert store.create(API.SECRET_NAME, "a" * 40) is True
    assert store.create(API.SECRET_NAME, "b" * 40) is False
    assert store.digest(API.SECRET_NAME) == SS.sha("a" * 40)


@pytest.mark.parametrize("bind", ["0.0.0.0", "::", "0", "server"])
def test_serve_refuses_to_listen_on_everything(bind, token_file, capsys):
    # Red if: the API can bind to all interfaces
    assert API.main(["serve", "--bind", bind, "--port", "0", "--allow", "127.0.0.1", "--token-file", str(token_file)]) == 2


def test_serve_refuses_to_start_without_a_token(tmp_path):
    # Red if: starts without a key
    assert API.main(["serve", "--bind", "127.0.0.1", "--port", "0", "--allow", "127.0.0.1",
                     "--token-file", str(tmp_path / "none")]) == 2


def test_service_is_registered_lan_only():
    # Red if: ecosystem rebinds to all interfaces / changes port without updating registration and the security check; service not registered on server
    from gideon.config import REPO_ROOT
    from gideon.dev import deploy
    sv = next(s for s in deploy.load_services(REPO_ROOT) if s.id == "model-panel-api")
    assert (sv.host, sv.kind, sv.script) == ("server", "pm2", "bin/gideon-model-api")
    eco = (REPO_ROOT / "services/model_panel_api/ecosystem.config.cjs").read_text()
    assert 'serve --bind 10.0.1.6 --port 18766 --allow 10.0.1.252 --allow 10.0.1.6"' in eco
    listeners = json.loads((REPO_ROOT / "services/home_network_monitor/config.json").read_text())["expected_listeners"]
    assert any((x["address"], x["port"]) == ("10.0.1.6", 18766) for x in listeners)
