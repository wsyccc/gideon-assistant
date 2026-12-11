# -*- coding: utf-8 -*-
"""cdp.owned_tab / sweep / patrol, against a fake loopback CDP HTTP server."""
from __future__ import annotations

import importlib
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

cdp = importlib.import_module("cdp")


class FakeBrowser:
    def __init__(self):
        self.tabs = {"manual": {"id": "manual", "type": "page", "url": "https://x/"}}
        self.n = 0
        b = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj):
                data = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_PUT(self):
                b.n += 1
                t = {"id": f"t{b.n}", "type": "page", "url": self.path.split("?", 1)[1]}
                b.tabs[t["id"]] = t
                self._send(t)

            def do_GET(self):
                if self.path == "/json":
                    return self._send(list(b.tabs.values()))
                if self.path.startswith("/json/close/"):
                    b.tabs.pop(self.path.rsplit("/", 1)[1], None)
                    return self._send("Target is closing")
                self.send_response(404)
                self.end_headers()

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()


class FakeWS:
    def __init__(self, *a, **k):
        pass

    def close(self):
        pass


@pytest.fixture
def br(monkeypatch, tmp_path):
    b = FakeBrowser()
    monkeypatch.setattr(cdp, "WS", FakeWS)
    # fake browser-level Target.getTargets: a tab's "opener" field = the tab that opened it (real Chrome's openerId)
    monkeypatch.setattr(cdp, "_targets", lambda port, timeout=10.0: [
        {"targetId": t["id"], "type": t["type"], "url": t["url"], "openerId": t.get("opener", "")}
        for t in b.tabs.values()])
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    yield b
    b.stop()


def test_owned_tab_opens_then_closes(br):
    # Red if: tab / ledger not cleaned up afterwards
    with cdp.owned_tab(br.port, "https://x.test/a?b=1", task="t") as pg:
        assert pg.tab_id in br.tabs and len(br.tabs) == 2
    assert list(br.tabs) == ["manual"]
    assert json.load(open(cdp.ledger_path())) == {}


def test_owned_tab_closes_on_exception(br):
    # Red if: tab not closed when an exception is raised
    with pytest.raises(RuntimeError):
        with cdp.owned_tab(br.port, "https://x.test/", task="t"):
            raise RuntimeError("boom")
    assert list(br.tabs) == ["manual"]


def test_sweep_closes_only_ledger_tabs_past_ttl(br):
    # Red if: the non-ledger 'manual' tab is closed, or a tab past TTL is not
    br.tabs["t9"] = {"id": "t9", "type": "page", "url": "https://x"}
    br.tabs["t8"] = {"id": "t8", "type": "page", "url": "https://x"}
    cdp._ledger_update(cdp.ledger_path(), lambda d: d.update(
        {"t9": {"t": 1000, "task": "old"}, "t8": {"t": 9990, "task": "fresh"}, "gone": {"t": 1}}))
    rep = cdp.sweep(br.port, ttl=600, now=lambda: 10000)
    assert [c["id"] for c in rep["closed"]] == ["t9"] and rep["closed"][0]["task"] == "old"
    assert set(br.tabs) == {"manual", "t8"}
    assert set(json.load(open(cdp.ledger_path()))) == {"t8"}


def test_over_limit_alerts_fresh_unknown_not_closed(br):
    # Red if: a freshly seen non-ledger tab is closed immediately (should get 30 min), or > 5 tabs don't alert (limit 5)
    for i in range(5):
        br.tabs[f"u{i}"] = {"id": f"u{i}", "type": "page", "url": "https://x"}
    sent, logs = [], []
    rep = cdp.patrol(br.port, logs.append, alert=lambda t, b: sent.append((t, b)), now=lambda: 1000)
    assert rep["over_limit"] and rep["pages"] == 6 and len(sent) == 1 and len(br.tabs) == 6 and rep["closed"] == []
    assert any(m.startswith("tabs: 6 ") for m in logs)


def test_patrol_logs_count_and_urls_every_round(br):
    # Red if: tab count and URLs are not logged when nothing is over limit / closed
    logs, sent = [], []
    rep = cdp.patrol(br.port, logs.append, alert=lambda t, b: sent.append(t))
    assert rep["pages"] == 1 and not rep["over_limit"] and sent == []
    assert logs == ["tabs: 1 ['https://x/']"]


def test_owned_tab_closes_popped_children(br):
    # Red if: pop-ups from window.open / target=_blank (incl. grandchildren) are not closed with the tab
    with cdp.owned_tab(br.port, "https://app.klasso.example/#/family/feed", task="klasso_watch") as pg:
        br.tabs["kid"] = {"id": "kid", "type": "page", "url": "https://app.klasso.example/c/conv1", "opener": pg.tab_id}
        br.tabs["grand"] = {"id": "grand", "type": "page", "url": "https://att", "opener": "kid"}
        br.tabs["other"] = {"id": "other", "type": "page", "url": "https://o", "opener": "manual"}
    assert set(br.tabs) == {"manual", "other"}


def test_owned_tab_still_closes_own_tab_when_targets_unreadable(br, monkeypatch):
    # Red if: failing to read openerId breaks cleanup and our own tab stays open
    def boom(port, timeout=10.0):
        raise OSError("ws down")
    monkeypatch.setattr(cdp, "_targets", boom)
    with cdp.owned_tab(br.port, "https://x.test/", task="t"):
        pass
    assert list(br.tabs) == ["manual"]


def test_sweep_closes_old_orphans_keeps_resident(br):
    # Red if: non-ledger tabs older than 30 min stay open; or the resident (earliest-seen) tab is closed; or a fresh one is closed
    br.tabs["old"] = {"id": "old", "type": "page", "url": "https://app.klasso.example/c/conv9"}
    cdp.sweep(br.port, now=lambda: 0)                       # first sight of manual, old
    br.tabs["fresh"] = {"id": "fresh", "type": "page", "url": "https://n"}
    rep = cdp.sweep(br.port, now=lambda: 31 * 60)
    assert [(c["id"], c["why"], c["url"]) for c in rep["closed"]] == [("old", "orphan", "https://app.klasso.example/c/conv9")]
    assert set(br.tabs) == {"manual", "fresh"}
    rep = cdp.sweep(br.port, now=lambda: 62 * 60)
    assert [c["id"] for c in rep["closed"]] == ["fresh"] and set(br.tabs) == {"manual"}


def test_single_old_unknown_page_is_kept(br):
    # Red if: the single remaining old non-ledger tab is closed (window gone, login keep-alive lost)
    cdp.sweep(br.port, now=lambda: 0)
    rep = cdp.sweep(br.port, now=lambda: 10 * 3600)
    assert rep["closed"] == [] and list(br.tabs) == ["manual"]


def test_children_of_live_ledger_tab_not_orphans(br):
    # Red if: a pop-up of a tab another process is using is closed as an orphan
    br.tabs["busy"] = {"id": "busy", "type": "page", "url": "https://b"}
    br.tabs["bkid"] = {"id": "bkid", "type": "page", "url": "https://bk", "opener": "busy"}
    cdp._ledger_update(cdp.ledger_path(), lambda d: d.update({"busy": {"t": 0, "task": "exs"}}))
    cdp.sweep(br.port, now=lambda: 0)
    rep = cdp.sweep(br.port, ttl=10 ** 9, now=lambda: 40 * 60)
    assert rep["closed"] == [] and set(br.tabs) == {"manual", "busy", "bkid"}


def test_ledger_tab_past_ttl_closes_with_children(br):
    # Red if: an expired ledger tab left by a killed process is closed but its pop-ups stay
    br.tabs["dead"] = {"id": "dead", "type": "page", "url": "https://d"}
    br.tabs["dkid"] = {"id": "dkid", "type": "page", "url": "https://dk", "opener": "dead"}
    cdp._ledger_update(cdp.ledger_path(), lambda d: d.update({"dead": {"t": 0, "task": "klasso_watch"}}))
    rep = cdp.sweep(br.port, ttl=600, now=lambda: 601)
    assert sorted((c["id"], c["why"]) for c in rep["closed"]) == [("dead", "ttl"), ("dkid", "child")]
    assert list(br.tabs) == ["manual"]


def test_replay_four_rounds_stays_at_most_two(br):
    # Replay of a tab pile-up: each round (15 min) the Klasso page pops a child tab, and every other round a killed
    # process leaves a non-ledger tab; after 4 rounds page tabs <= 2 (resident + at most one younger than 30 min).
    # Red if: pop-ups not closed / orphans not collected
    t = [0.0]
    for r in range(4):
        t[0] = r * 15 * 60
        cdp.patrol(br.port, lambda m: None, alert=lambda a, b: None, now=lambda: t[0])
        with cdp.owned_tab(br.port, "https://app.klasso.example/#/family/feed", task="klasso_watch") as pg:
            br.tabs[f"pop{r}"] = {"id": f"pop{r}", "type": "page", "url": "https://app.klasso.example/c/x", "opener": pg.tab_id}
        if r % 2 == 0:
            br.tabs[f"killed{r}"] = {"id": f"killed{r}", "type": "page", "url": "https://app.klasso.example/#/family/feed"}
    t[0] = 4 * 15 * 60
    rep = cdp.patrol(br.port, lambda m: None, alert=lambda a, b: None, now=lambda: t[0])
    assert rep["pages"] <= 2 and "manual" in br.tabs and len(br.tabs) <= 2


def test_urls_logged_without_query_or_userinfo(br):
    # Red if: code / token from a login callback URL leaks into seen.json / close records / logs
    br.tabs["manual"]["url"] = "https://u:pw@app.klasso.example/#/family/feed?token=SECRET1"
    br.tabs["o"] = {"id": "o", "type": "page", "url": "https://auth.x/cb?code=SECRET2#access_token=SECRET3"}
    cdp.sweep(br.port, now=lambda: 0)
    raw = open(cdp._seen_path(cdp.ledger_path())).read()
    logs = []
    rep = cdp.patrol(br.port, logs.append, alert=lambda a, b: logs.append(b), now=lambda: 3600)
    blob = raw + json.dumps(rep) + "".join(logs)
    assert "SECRET" not in blob and "pw@" not in blob
    assert rep["closed"][0]["url"] == "https://auth.x/cb" and rep["urls"] == ["https://app.klasso.example/#/family/feed"]


def test_no_orphan_closing_when_openers_unreadable(br, monkeypatch):
    # Red if: with openerId unreadable, a pop-up of an in-use ledger tab is closed as an orphan
    br.tabs["busy"] = {"id": "busy", "type": "page", "url": "https://b"}
    br.tabs["bkid"] = {"id": "bkid", "type": "page", "url": "https://bk", "opener": "busy"}
    cdp._ledger_update(cdp.ledger_path(), lambda d: d.update({"busy": {"t": 0, "task": "exs"}}))

    def boom(port, timeout=10.0):
        raise OSError("ws down")
    monkeypatch.setattr(cdp, "_targets", boom)
    cdp.sweep(br.port, ttl=10 ** 9, now=lambda: 0)          # opener unreadable: bkid looks like a non-ledger tab; first-seen recorded
    rep = cdp.sweep(br.port, ttl=10 ** 9, now=lambda: 3600)
    assert rep["closed"] == [] and set(br.tabs) == {"manual", "busy", "bkid"}


def test_never_closes_last_tab_when_all_are_expired_ledger_tabs(br):
    # Red if: when all tabs are expired ledger tabs (no resident), all get closed and the window is gone; or an expired ledger tab is kept (its process's finally would still close it)
    br.tabs.pop("manual")
    br.tabs["d1"] = {"id": "d1", "type": "page", "url": "https://d1"}
    br.tabs["d1kid"] = {"id": "d1kid", "type": "page", "url": "https://k", "opener": "d1"}
    cdp._ledger_update(cdp.ledger_path(), lambda d: d.update({"d1": {"t": 0, "task": "klasso_watch"}}))
    rep = cdp.sweep(br.port, ttl=600, now=lambda: 601)
    assert list(br.tabs) == ["t1"] and br.tabs["t1"]["url"] == "about:blank"     # newly opened blank resident tab
    assert sorted(c["id"] for c in rep["closed"]) == ["d1", "d1kid"]
    assert json.load(open(cdp.ledger_path())) == {}
    rep = cdp.sweep(br.port, ttl=600, now=lambda: 99999)
    assert rep["closed"] == [] and list(br.tabs) == ["t1"]


def test_keeps_one_expired_tab_when_blank_cannot_open(br, monkeypatch):
    # Red if: everything is closed even though a blank tab could not be opened
    br.tabs.pop("manual")
    br.tabs["d1"] = {"id": "d1", "type": "page", "url": "https://d1"}
    cdp._ledger_update(cdp.ledger_path(), lambda d: d.update({"d1": {"t": 0, "task": "klasso_watch"}}))
    monkeypatch.setattr(cdp, "_open_blank", lambda port: None)
    rep = cdp.sweep(br.port, ttl=600, now=lambda: 601)
    assert rep["closed"] == [] and list(br.tabs) == ["d1"] and json.load(open(cdp.ledger_path())) == {}


def test_concurrent_sweep_keeps_earlier_first_seen(br):
    # Red if: a concurrent patrol overwrites seen.json with a stale snapshot, resetting earlier first-seen times so orphans never reach 30 min
    br.tabs["o"] = {"id": "o", "type": "page", "url": "https://o"}
    path = cdp._seen_path(cdp.ledger_path())
    cdp._ledger_update(path, lambda d: d.update({"manual": {"t": 0, "url": "x"}, "o": {"t": 0, "url": "o"}}))
    real_load = cdp._ledger_load
    calls = []

    def stale_load(p):        # this round reads a stale seen.json snapshot that lacks "o"
        d = real_load(p)
        if p == path and not calls:
            calls.append(1)
            return {"manual": d["manual"]}
        return d
    cdp._ledger_load = stale_load
    try:
        cdp.sweep(br.port, now=lambda: 1000)
    finally:
        cdp._ledger_load = real_load
    assert json.load(open(path))["o"]["t"] == 0
    rep = cdp.sweep(br.port, now=lambda: 1900)
    assert [c["id"] for c in rep["closed"]] == ["o"]


def test_safe_url_keeps_scheme_only_urls_readable():
    # Red if: about:blank becomes about://blank, the hash route is dropped, or a non-route fragment (maybe a token) is kept
    assert cdp.safe_url("about:blank#killed0") == "about:blank"
    assert cdp.safe_url("https://a.x/cb#/ok/p?t=1&access_token=z") == "https://a.x/cb#/ok/p"
    assert cdp.safe_url("https://app.klasso.example/#/family/feed") == "https://app.klasso.example/#/family/feed"
