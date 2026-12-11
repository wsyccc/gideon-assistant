# -*- coding: utf-8 -*-
"""school.exs_search / school.klasso_search. All fetches / pushes are injected fakes; nothing connects to friday.
Kind labels (动态 / 通知 / 会话预览 / 消息) and owner-facing alert text are Chinese data by design."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from gideon.connectors import school_search as SS
from gideon.core.executor import BeforeEffectError

W = SS._exs()
P = W.P
SW = W.SW


def item(i, subject, body, published, atts=()):
    return {"id": str(i), "subject": subject, "body": body, "author": "EXS",
            "published": published, "tags": [], "attachments": [{"name": n, "url": u} for n, u in atts]}


ITEMS = [
    item(1, "EC Newsletter Oct 28", "<p>Upcoming: Christmas Concert on Dec 10</p>", "2026-10-28T09:00:00Z"),
    item(2, "Book Fair", "<p>Book fair next week</p>", "2026-10-20T09:00:00Z"),
    item(3, "Picture Day", "<p>see flyer</p>", "2026-10-10T09:00:00Z", [("flyer.pdf", "https://files.schoolportal.example/a.pdf")]),
]


NOGET = lambda url, limit: b""          # fake download: no network


# Fails if: body hits are no longer returned / "not on the portal" is faked into a hit
def test_exs_hit_and_honest_miss():
    r = SS.exs_search({"query": "concert"}, None, fetch=lambda: (ITEMS, 3), get=NOGET)
    assert r["matched"] == 1 and r["results"][0]["id"] == "1"
    assert "Christmas Concert" in r["results"][0]["snippet"]
    miss = SS.exs_search({"query": "signup registration"}, None, fetch=lambda: ([ITEMS[0], ITEMS[1]], 2))
    assert miss["matched"] == 0 and miss["results"] == [] and miss["ok"]


# Fails if: the date range is ignored
def test_exs_date_range():
    r = SS.exs_search({"query": "book concert", "since": "2026-10-25"}, None, fetch=lambda: (ITEMS, 3), get=NOGET)
    assert [x["id"] for x in r["results"]] == ["1"]


# Fails if: PDF attachment text is not searched / non-allowlisted domains are downloaded
def test_exs_pdf_text_searched_and_whitelist(monkeypatch):
    monkeypatch.setattr(W, "pdf_text", lambda b: "Photo retake Nov 5" if b == b"pdf" else "")
    got = []

    def get(url, limit):
        got.append(url)
        return b"pdf"
    r = SS.search_exs_items(ITEMS, ["retake"], None, None, get=get)
    assert r["results"][0]["id"] == "3" and r["results"][0]["matched_in"].startswith("attachment")
    evil = [item(9, "x", "y", "2026-10-01T00:00:00Z", [("a.pdf", "https://evil.example/a.pdf")])]
    got.clear()
    r2 = SS.search_exs_items(evil, ["retake"], None, None, get=get)
    assert got == [] and r2["attachments_not_read"] == 1


# Fails if: a missing query / bad date format is accepted
def test_params_validated():
    with pytest.raises(BeforeEffectError):
        SS.exs_search({"query": "  "}, None, fetch=lambda: (ITEMS, 3))
    with pytest.raises(BeforeEffectError):
        SS.exs_search({"query": "a", "since": "yesterday"}, None, fetch=lambda: (ITEMS, 3))


# Fails if: login failure does not alert / alerts someone else / is treated as "no results"
def test_exs_login_failure_alerts_alex_only_and_fails():
    calls = []

    def push(title, body, category, rid, **kw):
        calls.append((category, kw.get("to"), rid))
        return "succeeded"

    def boom():
        raise W.FetchError("login failed", "login")
    with pytest.raises(BeforeEffectError):
        SS.exs_search({"query": "concert"}, None, fetch=boom, push=push)
    assert len(calls) == 1 and calls[0][0] == "klasso.ops" and calls[0][1] == "alex"


# Fails if: non-login fetch failures alert the owner / are swallowed as empty results
def test_exs_fetch_failure_no_alert():
    calls = []

    def boom():
        raise W.FetchError("tunnel down", "fetch")
    with pytest.raises(BeforeEffectError):
        SS.exs_search({"query": "x"}, None, fetch=boom, push=lambda *a, **k: calls.append(a))
    assert calls == []


class FakePage:
    def __init__(self):
        self.js = []

    def evaluate(self, js):
        self.js.append(js)
        return json.dumps([200, "[]"])


# Fails if: the allowlist / mutation check is removed and any body reaches the page
@pytest.mark.parametrize("body", [
    json.dumps([{"operationName": "getRecipientAnnouncementsForListView", "query": "mutation { x }"}]),
    json.dumps([{"operationName": "deleteThing", "query": "query { x }"}]),
    json.dumps([{"operationName": "probe", "query": "query probe { a } mutation { b }"}]),
    json.dumps([{"operationName": "probe", "query": "subscription { a }"}]),
    json.dumps([{"operationName": "probe", "query": "{ my { id } }"}]),
    "not json",
    "[]",
])
def test_graphql_read_only_gate(body):
    pg = FakePage()
    with pytest.raises(ValueError):
        P.graphql_raw(pg, body)
    assert pg.js == []


def test_graphql_gate_allows_the_real_queries():
    pg = FakePage()
    P.graphql_raw(pg, W.graphql_body())
    P.graphql_raw(pg, json.dumps([{"operationName": "probe", "variables": P.PROBE_VARS, "query": P.PROBE_QUERY}]))
    assert len(pg.js) == 2


NOW = datetime(2026, 10, 29, 10, 0, tzinfo=timezone.utc)
FEED = [{"kind": "动态", "key": "feed:a#0", "when": "Oct 28, 2026 3:12 PM", "text": "Music assembly rehearsal today"},
        {"kind": "会话预览", "key": "convprev:x", "when": "", "text": "Ms Lee: concert permission slip"}]


# Fails if: refresh results are not cached / hits not returned / refresh=false still fetches
def test_klasso_refresh_caches_and_searches(tmp_path):
    p = tmp_path / "c.json"
    r = SS.klasso_search({"query": "concert"}, None, fetch=lambda: FEED, path=p, now=NOW)
    assert r["refreshed"] and r["matched"] == 1 and r["results"][0]["kind"] == "会话预览"
    r2 = SS.klasso_search({"query": "rehearsal", "refresh": False}, None, fetch=lambda: 1 / 0, path=p, now=NOW)
    assert not r2["refreshed"] and r2["matched"] == 1


# Fails if: a (non-login) refresh failure reports empty / does not say results are from the cache
def test_klasso_refresh_failure_falls_back_to_cache_with_warning(tmp_path):
    p = tmp_path / "c.json"
    SS.klasso_search({"query": "x"}, None, fetch=lambda: FEED, path=p, now=NOW)

    def boom():
        raise SW.FetchError("tunnel down", "fetch")
    r = SS.klasso_search({"query": "rehearsal"}, None, fetch=boom, path=p, now=NOW)
    assert r["matched"] == 1 and "cache" in r["warning"]


# Fails if: expired login does not alert the owner / an empty cache pretends "nothing there"
def test_klasso_login_failure_alerts_and_empty_cache_fails(tmp_path):
    calls = []

    def boom():
        raise SW.FetchError("not logged in", "login")
    with pytest.raises(BeforeEffectError):
        SS.klasso_search({"query": "x"}, None, fetch=boom, path=tmp_path / "c.json", now=NOW,
                         push=lambda t, b, c, rid, **kw: calls.append((c, kw["to"])) or "succeeded")
    assert calls == [("klasso.ops", "alex")]

    def boom2():
        raise SW.FetchError("tunnel down", "fetch")
    with pytest.raises(BeforeEffectError):
        SS.klasso_search({"query": "x"}, None, fetch=boom2, path=tmp_path / "empty.json", now=NOW)


# Fails if: the read-only fetch clicks a conversation (which marks it read)
def test_klasso_fetch_never_clicks_conversations():
    import inspect
    src = inspect.getsource(SS.fetch_klasso_readonly)
    assert "pg.click" not in src


# Fails if: date filtering is ignored / undated items bypass it
def test_klasso_date_filter(tmp_path):
    p = tmp_path / "c.json"
    r = SS.klasso_search({"query": "rehearsal concert", "since": "2026-10-28"}, None, fetch=lambda: FEED, path=p, now=NOW)
    assert [x["kind"] for x in r["results"]] == ["动态"]


# Fails if: notifications without a year ("Friday, Oct 23") are dropped under a date filter
def test_klasso_notification_dates_resolved_for_filter(tmp_path):
    notif = [{"kind": "通知", "key": "notif:a#0", "when": "Thursday, Oct 22", "text": "Ms Lee posted a concert photo"}]
    r = SS.klasso_search({"query": "concert", "since": "2026-10-20", "until": "2026-10-25"}, None,
                         fetch=lambda: notif, path=tmp_path / "c.json", now=NOW)
    assert r["matched"] == 1
    out = SS.klasso_search({"query": "concert", "since": "2026-10-23"}, None, fetch=lambda: notif, path=tmp_path / "c.json", now=NOW)
    assert out["matched"] == 0


# Fails if: concurrent searches overwrite each other's cache (lost updates)
def test_klasso_concurrent_refresh_keeps_all_items(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    p = tmp_path / "c.json"

    def one(i):
        feed = [{"kind": "动态", "key": f"feed:{i}#0", "when": "Oct 28, 2026 3:12 PM", "text": f"concert item {i}"}]
        return SS.klasso_search({"query": "concert"}, None, fetch=lambda: feed, path=p, now=NOW)
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(one, range(8)))
    assert len(SS.load_cache(p)["items"]) == 8


# Fails if: a Feb 29 notification (last leap year a few years back) is missed by the date filter
def test_when_day_leap_day_walks_back():
    from datetime import date
    assert SS.when_day("Thursday, Feb 29", date(2026, 10, 29)) == date(2024, 2, 29)


# Fails if: a cache save failure (disk full / permissions) raises instead of continuing
def test_klasso_save_failure_still_searches(tmp_path, monkeypatch):
    def boom(path, cache):
        raise OSError("disk full")
    monkeypatch.setattr(SS, "save_cache", boom)
    r = SS.klasso_search({"query": "concert"}, None, fetch=lambda: FEED, path=tmp_path / "c.json", now=NOW)
    assert r["matched"] == 1 and "cache not saved" in r["warning"]


# Fails if: pagination stops (with >100 announcements old ones are never searched)
def test_fetch_all_paginates_to_total(monkeypatch):
    pages = {0: [("1", "a"), ("2", "b")], 2: [("3", "c")]}
    seen = []

    def fake_raw(pg, body):
        off = json.loads(body)[0]["variables"]["boundary"]["offset"]
        seen.append(off)
        rows = [{"id": i, "subject": s, "body": "", "attachments": {"results": []}, "authorLabel": None,
                 "publishedDateTime": "2026-10-01T00:00:00Z", "tags": []} for i, s in pages.get(off, [])]
        return 200, json.dumps([{"data": {"my": {"recipientAnnouncements": {"total": 3, "results": rows}}}}])
    monkeypatch.setattr(P, "graphql_raw", fake_raw)
    monkeypatch.setattr(P, "login", lambda pg, creds=None: None)
    items, total = W.fetch_all_with_page(object())
    assert [i["id"] for i in items] == ["1", "2", "3"] and total == 3 and seen == [0, 2]


# Fails if: an incomplete read is not flagged partial (falsely claiming the portal has nothing)
def test_exs_search_marks_partial_when_not_all_read():
    r = SS.exs_search({"query": "zzz"}, None, fetch=lambda: ([ITEMS[0]], 150), get=NOGET)
    assert r["partial"] is True and r["portal_total"] == 150


# Fails if: a PDF with no extractable text counts as checked
def test_empty_pdf_text_counts_as_not_read(monkeypatch):
    monkeypatch.setattr(W, "pdf_text", lambda b: "")
    r = SS.search_exs_items([ITEMS[2]], ["retake"], None, None, get=lambda u, n: b"x")
    assert r["attachments_not_read"] == 1 and r["matched"] == 0


# Fails if: a missing portal total (null / absent) is treated as 0, ending early with partial=false
def test_missing_total_is_partial(monkeypatch):
    def fake_raw(pg, body):
        off = json.loads(body)[0]["variables"]["boundary"]["offset"]
        rows = [] if off else [{"id": "1", "subject": "a", "body": "", "attachments": {"results": []}, "authorLabel": None,
                                "publishedDateTime": "2026-10-01T00:00:00Z", "tags": []}]
        return 200, json.dumps([{"data": {"my": {"recipientAnnouncements": {"total": None, "results": rows}}}}])
    monkeypatch.setattr(P, "graphql_raw", fake_raw)
    monkeypatch.setattr(P, "login", lambda pg, creds=None: None)
    items, total = W.fetch_all_with_page(object())
    assert len(items) == 1 and total is None
    r = SS.exs_search({"query": "zzz"}, None, fetch=lambda: (items, total), get=NOGET)
    assert r["partial"] is True


# Fails if: an older fetch acquiring the lock later overwrites newer content and moves last_seen backwards
def test_klasso_stale_refresh_does_not_overwrite_newer(tmp_path):
    p = tmp_path / "c.json"
    new = [{"kind": "动态", "key": "feed:k#0", "when": "Oct 28, 2026 3:12 PM", "text": "new text concert"}]
    old = [{"kind": "动态", "key": "feed:k#0", "when": "Oct 28, 2026 3:12 PM", "text": "old text concert"}]
    SS.klasso_search({"query": "x"}, None, fetch=lambda: new, path=p, now=datetime(2026, 10, 29, 11, 0, tzinfo=timezone.utc))
    SS.klasso_search({"query": "x"}, None, fetch=lambda: old, path=p, now=datetime(2026, 10, 29, 10, 0, tzinfo=timezone.utc))
    it = SS.load_cache(p)["items"]["feed:k#0"]
    assert it["text"] == "new text concert" and it["last_seen"].startswith("2026-10-29T11")


# Fails if: a failed save leaves a temp file behind
def test_save_cache_failure_cleans_tmp(tmp_path, monkeypatch):
    import os as _os
    monkeypatch.setattr(SS.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("x")))
    with pytest.raises(OSError):
        SS.save_cache(tmp_path / "c.json", {"items": {}})
    assert [f for f in _os.listdir(tmp_path) if f.endswith(".tmp")] == []


# Fails if: overlap from new items during paging still reports a complete read (partial=false)
def test_overlapping_pages_mark_partial(monkeypatch):
    def row(i):
        return {"id": i, "subject": i, "body": "", "attachments": {"results": []}, "authorLabel": None,
                "publishedDateTime": "2026-10-01T00:00:00Z", "tags": []}
    pages = {0: ["1", "2"], 2: ["2", "3"]}          # page two overlaps at id=2

    def fake_raw(pg, body):
        off = json.loads(body)[0]["variables"]["boundary"]["offset"]
        return 200, json.dumps([{"data": {"my": {"recipientAnnouncements": {"total": 4, "results": [row(i) for i in pages.get(off, [])]}}}}])
    monkeypatch.setattr(P, "graphql_raw", fake_raw)
    monkeypatch.setattr(P, "login", lambda pg, creds=None: None)
    items, total = W.fetch_all_with_page(object())
    assert [i["id"] for i in items] == ["1", "2", "3"] and total is None


# Fails if: Klasso results do not declare limited coverage, letting callers claim "the teacher never said it" from matched=0
def test_klasso_result_declares_limited_coverage(tmp_path):
    r = SS.klasso_search({"query": "zzz"}, None, fetch=lambda: FEED, path=tmp_path / "c.json", now=NOW)
    assert r["coverage_limited"] is True and "do not assert" in r["note"]


# ---------------------------------------------------------------- Klasso via the site's own APIs (no innerText, no clicks)
_FEED_JSON = json.dumps({"status": "OK", "response": {"items": {"objects": [{"type": "item", "item": {
    "item_id": "item.1", "create_date": 1792799457.5, "class_name": "K2 (2026-2027)",
    "comments": {"objects": [{"text": "Christmas concert practice", "author": {"display_name": "Teacher T"}}]}}}]}}})
_NOTIF_JSON = json.dumps({"status": "OK", "response": {"sections": [{"name": "Friday, October 23", "objects": [
    {"id": "notification.1", "html": "<b>Teacher T</b> commented on Kid’s post: &quot;Christmas concert practice&quot;.", "timestamp": 1792799460}]}]}})
_CONVS_JSON = json.dumps({"data": {"conversationsSearch": {"conversationsConnection": {"edges": [{"conversation": {
    "id": "conv.1", "author": {"displayName": "Teacher T"}, "messagesConnection": {"edges": [{"message": {
        "id": "msg.1", "contentPreview": "Concert permission slip due Friday", "createDate": "2026-10-28T20:00:00+00:00"}}]}}}]}}}})

_CONV_JSON = json.dumps({"data": {"conversation": {"conversation": {"id": "conv.1", "messagesConnection": {"edges": [{"message": {
    "id": "msg.1", "content": "Concert permission slip due Friday, please sign", "createDate": "2026-10-28T20:00:00+00:00"}}]}}}}})


class _FakeCdpPage:
    """Fake tab: navigating to a page "captures" the API response that page would send; records calls and marks any click /
    page-text read as forbidden."""

    def __init__(self, login_ok=True, bodies=None):
        self.url, self.login_ok, self.calls, self.forbidden = "", login_ok, [], []
        self.bodies = bodies if bodies is not None else {
            SW.FEED_URL: [{"url": "https://app.klasso.example/api/person/parent/feed?limit=8", "body": _FEED_JSON}],
            SW.NOTIF_URL: [{"url": "https://app.klasso.example/api/person/parent/notifications", "body": _NOTIF_JSON}],
            SW.A.MSG_URL: [{"url": "https://reloaded-api.klasso.example/ss2_gql", "body": _CONVS_JSON},
                           {"url": "https://reloaded-api.klasso.example/ss2_gql", "body": _CONV_JSON}]}

    def net_enable(self):
        self.calls.append("net_enable")

    def navigate(self, url, settle=0):
        self.url = url if self.login_ok else "https://app.klasso.example/#/login"

    def net_pump(self, s):
        pass

    def evaluate(self, expr):
        if expr != "location.href":
            self.forbidden.append(expr)
        return self.url

    def click(self, sel):
        self.forbidden.append("click " + sel)

    def net_bodies(self, url_re, limit=40):
        import re
        return [b for b in self.bodies.get(self.url, []) if re.search(url_re, b["url"])]


def _fake_cdp(monkeypatch, page):
    import contextlib
    import sys
    import types
    m = types.ModuleType("cdp")
    m.tunnel = contextlib.contextmanager(lambda host, port: (yield 1))
    m.patrol = lambda port, log: None
    m.owned_tab = contextlib.contextmanager(lambda port, url, task="": (yield page))
    monkeypatch.setitem(sys.modules, "cdp", m)


# Fails if: innerText is read / buttons or conversations clicked; the conversation list page is not visited; one of
# the three APIs is not parsed
def test_klasso_fetch_reads_site_api_without_page_scraping(monkeypatch):
    pg = _FakeCdpPage()
    _fake_cdp(monkeypatch, pg)
    got = SS.fetch_klasso_readonly(log=lambda *a: None, wait=0)
    assert pg.forbidden == [] and pg.calls == ["net_enable"]
    assert got["missing"] == []
    assert {(x["kind"], x["key"]) for x in got["items"]} == {("动态", "item:item.1"), ("通知", "notif:notification.1"),
                                                             ("会话预览", "convprev:msg.1"), ("消息", "msg:msg.1")}


# Fails if: expired login (redirect to the login page) is not a login-kind error -> no owner alert
def test_klasso_fetch_login_redirect_is_login_error(monkeypatch):
    _fake_cdp(monkeypatch, _FakeCdpPage(login_ok=False))
    with pytest.raises(SW.FetchError) as e:
        SS.fetch_klasso_readonly(log=lambda *a: None, wait=0)
    assert e.value.kind == "login"


# Fails if: a missing / reshaped feed API is treated as "nothing there"; no cache fallback; a single miss alerts
# (false alarm on a blip); or two consecutive misses still do not alert the owner
def test_klasso_feed_api_missing_alerts_on_second_miss_and_falls_back_to_cache(monkeypatch, tmp_path):
    p = tmp_path / "c.json"
    SS.klasso_search({"query": "x"}, None, fetch=lambda: FEED, path=p, now=NOW)
    pg = _FakeCdpPage(bodies={SW.FEED_URL: [{"url": "https://app.klasso.example/api/person/parent/feed", "body": "<html/>"}]})
    _fake_cdp(monkeypatch, pg)
    calls = []
    for _ in range(2):
        r = SS.klasso_search({"query": "rehearsal"}, None, fetch=lambda: SS.fetch_klasso_readonly(log=lambda *a: None, wait=0), path=p, now=NOW,
                             push=lambda t, b, c, rid, **kw: calls.append((t, c, kw["to"])) or "succeeded")
        assert r["matched"] == 1 and not r["refreshed"] and "cache" in r["warning"]
        assert len(calls) == (0 if SS.load_cache(p)["api_miss_streak"] == 1 else 1)
    assert calls == [("Klasso 搜索接口读不到", "klasso.ops", "alex")]


# Fails if: unread notifications / conversation list are not flagged incomplete; the feed that was read is dropped;
# a single miss alerts / two consecutive misses do not
def test_klasso_partial_api_warns_and_still_uses_feed(monkeypatch, tmp_path):
    pg = _FakeCdpPage()
    del pg.bodies[SW.A.MSG_URL]
    _fake_cdp(monkeypatch, pg)
    calls = []

    def go():
        return SS.klasso_search({"query": "concert"}, None, fetch=lambda: SS.fetch_klasso_readonly(log=lambda *a: None, wait=0),
                                path=tmp_path / "c.json", now=NOW, push=lambda t, b, c, rid, **kw: calls.append(c) or "succeeded")
    r = go()
    assert r["refreshed"] and r["matched"] == 2 and "会话列表" in r["warning"] and "incomplete" in r["warning"]
    assert calls == []
    go()
    assert calls == ["klasso.ops"]


class _Ctx:
    request_id, actor, principal = "r-49afe50fd265", "alex", "cli:alex"


# Fails if: the alert does not name the triggering call (manual debugging runs were indistinguishable from Elsa)
def test_klasso_api_alert_names_triggering_call(monkeypatch, tmp_path):
    pg = _FakeCdpPage()
    del pg.bodies[SW.A.MSG_URL]
    _fake_cdp(monkeypatch, pg)
    bodies = []
    for _ in range(2):
        SS.klasso_search({"query": "concert"}, _Ctx(), fetch=lambda: SS.fetch_klasso_readonly(log=lambda *a: None, wait=0),
                         path=tmp_path / "c.json", now=NOW, push=lambda t, b, c, rid, **kw: bodies.append(b) or "succeeded")
    assert len(bodies) == 1 and "r-49afe50fd265" in bodies[0] and "cli:alex" in bodies[0] and "school.klasso_search" in bodies[0]
    assert "连续第 2 次" in bodies[0]


# Fails if: a complete read does not reset the streak -> two isolated blips far apart alert as "consecutive"
def test_klasso_clean_refresh_resets_miss_streak(monkeypatch, tmp_path):
    p, calls = tmp_path / "c.json", []
    bad = _FakeCdpPage()
    del bad.bodies[SW.A.MSG_URL]

    def go(page):
        _fake_cdp(monkeypatch, page)
        SS.klasso_search({"query": "concert"}, None, fetch=lambda: SS.fetch_klasso_readonly(log=lambda *a: None, wait=0),
                         path=p, now=NOW, push=lambda t, b, c, rid, **kw: calls.append(c) or "succeeded")
    go(bad)
    go(_FakeCdpPage())
    assert SS.load_cache(p)["api_miss_streak"] == 0
    go(bad)
    assert calls == []


# Fails if: the watcher already pushed the Klasso API alert today and search pushes another (same-day alerts merge)
def test_klasso_api_alert_merged_with_watch_alert_same_day(monkeypatch, tmp_path):
    pg = _FakeCdpPage()
    del pg.bodies[SW.A.MSG_URL]
    _fake_cdp(monkeypatch, pg)
    SW.save_state(tmp_path / SW.OPS_LEDGER, {"klasso-api": NOW.astimezone(SW.TZ).date().isoformat()})
    calls = []
    for _ in range(3):
        SS.klasso_search({"query": "concert"}, None, fetch=lambda: SS.fetch_klasso_readonly(log=lambda *a: None, wait=0),
                         path=tmp_path / "c.json", now=NOW, push=lambda t, b, c, rid, **kw: calls.append(c) or "succeeded")
    assert calls == []


# Fails if: when the list and full text both arrive late (parser reports only the list missing), there is no extra wait
def test_late_list_and_conversation_together_are_waited_for(monkeypatch):
    pg = _FakeCdpPage()
    both = pg.bodies[SW.A.MSG_URL]
    pg.bodies[SW.A.MSG_URL] = []
    pumps = []

    def late_pump(s):
        pumps.append(s)
        if pg.url == SW.A.MSG_URL and len(pumps) == 4:
            pg.bodies[SW.A.MSG_URL] = both
    pg.net_pump = late_pump
    _fake_cdp(monkeypatch, pg)
    assert SS.fetch_klasso_readonly(log=lambda *a: None, wait=6)["missing"] == []


# Fails if: the miss streak is recorded after slow ingestion -> two incomplete refreshes around a complete one count as consecutive
def test_miss_streak_recorded_before_cache_ingest(monkeypatch, tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"items": {}, "api_miss_streak": 1}))
    seen = []
    monkeypatch.setattr(SS, "_cache_ingest", lambda *a, **k: seen.append(SS.load_cache(p).get("api_miss_streak")))
    SS.klasso_search({"query": "x"}, None, fetch=lambda: [{"kind": "会话预览", "key": "convprev:m1", "when": "", "text": "T\nconcert"}],
                     path=p, now=NOW)
    assert seen == [0]


# Fails if: the latest conversation auto-opened on /c is reported missing when slightly late; or waiting continues after it arrives
def test_late_latest_conversation_is_waited_for(monkeypatch):
    pg = _FakeCdpPage()
    convs, conv = pg.bodies[SW.A.MSG_URL]
    pg.bodies[SW.A.MSG_URL] = [convs]
    pumps = []

    def late_pump(s):
        pumps.append(s)
        if pg.url == SW.A.MSG_URL and len(pumps) == 4:           # full text arrives on the first extra wait
            pg.bodies[SW.A.MSG_URL] = [convs, conv]
    pg.net_pump = late_pump
    _fake_cdp(monkeypatch, pg)
    got = SS.fetch_klasso_readonly(log=lambda *a: None, wait=6)
    assert got["missing"] == [] and pumps == [6, 6, 6, 3]


# Fails if: legacy web keys are deleted by guessing from timestamp / index (no site id; could delete a different cached
# post) — legacy entries are all kept
def test_klasso_legacy_page_keys_kept(monkeypatch, tmp_path):
    p = tmp_path / "c.json"
    when = SW.A._epoch_local(1792799457.5)
    legacy = [{"kind": "动态", "key": f"feed:{when}#0", "when": when, "text": "Teacher T Christmas concert practice"},
              {"kind": "动态", "key": "feed:Sep 18, 2026 4:17 PM#0", "when": "Sep 18, 2026 4:17 PM", "text": "older concert photo"}]
    SS.klasso_search({"query": "x"}, None, fetch=lambda: legacy, path=p, now=NOW)
    _fake_cdp(monkeypatch, _FakeCdpPage())
    SS.klasso_search({"query": "concert"}, None, fetch=lambda: SS.fetch_klasso_readonly(log=lambda *a: None, wait=0), path=p, now=NOW)
    assert set(SS.load_cache(p)["items"]) == {"item:item.1", "notif:notification.1", "convprev:msg.1", "msg:msg.1", f"feed:{when}#0",
                                              "feed:Sep 18, 2026 4:17 PM#0"}


# Fails if: feed / notifications / full conversations are also written to the school content cache under API keys
# (duplicating klasso_watch's own keys)
def test_klasso_search_only_ingests_previews_into_school_cache(monkeypatch, tmp_path):
    got = []
    monkeypatch.setattr(SS, "_cache_ingest", lambda src, items, **kw: got.extend(items))
    pg = _FakeCdpPage()
    pg.bodies[SW.A.MSG_URL] = pg.bodies[SW.A.MSG_URL][:1]          # only conversation-list previews (full text not captured)
    _fake_cdp(monkeypatch, pg)
    SS.klasso_search({"query": "concert"}, None, fetch=lambda: SS.fetch_klasso_readonly(log=lambda *a: None, wait=0),
                     path=tmp_path / "c.json", now=NOW)
    assert [x["kind"] for x in got] == ["会话预览"]


# Fails if: snippets keep Klasso's zero-width spaces (garbled characters when quoted)
def test_snippet_strips_zero_width_space():
    assert "\u200b" not in SS.snippet("Dear K2 Families,\n\u200b\nconcert on Friday", ["concert"])


# Fails if: zero-width spaces in the body (common in Klasso) break keyword matching
def test_score_ignores_zero_width_space():
    assert SS.score("Christmas con\u200bcert", ["concert"]) == 1


# Fails if: the list was read but the auto-opened full conversation was not captured and is not reported missing
def test_missing_latest_conversation_reported(monkeypatch):
    pg = _FakeCdpPage()
    pg.bodies[SW.A.MSG_URL] = pg.bodies[SW.A.MSG_URL][:1]
    _fake_cdp(monkeypatch, pg)
    assert SS.fetch_klasso_readonly(log=lambda *a: None, wait=0)["missing"] == ["最新会话全文"]


# Fails if: previews are deleted / skipped because a full text exists (a preview may reflect an edit; better to show
# the same item twice than lose it)
def test_preview_and_full_message_both_kept(tmp_path):
    p = tmp_path / "c.json"
    SS.klasso_search({"query": "x"}, None, fetch=lambda: [{"kind": "消息", "key": "msg:msg.1", "when": "", "text": "concert old body"}], path=p, now=NOW)
    r = SS.klasso_search({"query": "rehearsal"}, None, path=p, now=NOW,
                         fetch=lambda: [{"kind": "会话预览", "key": "convprev:msg.1", "when": "", "text": "T\nrehearsal moved (edited)"}])
    assert set(SS.load_cache(p)["items"]) == {"msg:msg.1", "convprev:msg.1"} and r["matched"] == 1


# Fails if: preview + full text both hitting double-count; an edited preview (not in the full text) is hidden; legacy
# web keys are hidden by guessing from time / text
def test_duplicate_versions_reported_once_but_kept():
    when = SW.A._epoch_local(1792799457.5)
    items = {"msg:msg.1": {"kind": "消息", "when": "", "text": "T | Nov 5\n\nconcert   on Friday, full body"},
             "convprev:msg.1": {"kind": "会话预览", "when": "", "text": "T\nconcert on Friday"},
             "convprev:msg.2": {"kind": "会话预览", "when": "", "text": "T\nconcert edited"}, "msg:msg.2": {"kind": "消息", "when": "", "text": "T\n\nconcert old body"},
             f"feed:{when}#0": {"kind": "动态", "when": when, "text": "Teacher T Christmas concert practice"},
             "item:item.1": {"kind": "动态", "when": when, "text": "K2\nTeacher T: Christmas concert practice"}}
    r = SS.search_cache_items(items, ["concert"], None, None, live_keys=set(items))
    assert r["matched"] == 5 and sorted(x["kind"] for x in r["results"]) == ["会话预览", "动态", "动态", "消息", "消息"]
    assert len(items) == 6
    # not read in the same round (old cache / no refresh): do not hide; duplicates are acceptable
    assert SS.search_cache_items(items, ["concert"], None, None, live_keys={"convprev:msg.1"})["matched"] == 6
    assert SS.search_cache_items(items, ["concert"], None, None)["matched"] == 6


# Fails if: terms matched only in the preview header (sender / label) are absent from the full text, yet the preview is
# hidden and the score drops
def test_preview_not_hidden_when_it_matches_more_terms():
    items = {"msg:msg.1": {"kind": "消息", "when": "", "text": "x | y\n\nconcert on Friday, full body"},
             "convprev:msg.1": {"kind": "会话预览", "when": "", "text": "Ms Hughes · Library\nconcert on Friday"}}
    r = SS.search_cache_items(items, ["concert", "library"], None, None, live_keys=set(items))
    assert r["matched"] == 2 and r["results"][0]["kind"] == "会话预览"
    assert SS.search_cache_items(items, ["concert"], None, None, live_keys=set(items))["matched"] == 1


# Fails if: only hit counts are compared, so a preview-only hit (a name in the header) is hidden on equal counts
def test_preview_kept_when_it_has_unique_term():
    items = {"msg:msg.1": {"kind": "消息", "when": "", "text": "x | y\n\nconcert, ask Bob"},
             "convprev:msg.1": {"kind": "会话预览", "when": "", "text": "Alice\nconcert"}}
    assert SS.search_cache_items(items, ["alice", "bob"], None, None, live_keys=set(items))["matched"] == 2


# Fails if: an older concurrent fetch that was not written still counts its keys as live (results marked live, dedupe
# treats different fetches as one round); or terms spanning a line break (after whitespace collapse) do not match
def test_stale_refresh_keys_not_live_and_whitespace_normalized(tmp_path):
    p = tmp_path / "c.json"
    SS.klasso_search({"query": "x"}, None, fetch=lambda: [{"kind": "消息", "key": "msg:msg.1", "when": "", "text": "\n\nconcert newer"}],
                     path=p, now=datetime(2026, 10, 29, 11, 0, tzinfo=timezone.utc))
    r = SS.klasso_search({"query": "concert"}, None, fetch=lambda: [{"kind": "消息", "key": "msg:msg.1", "when": "", "text": "\n\nconcert older"}],
                         path=p, now=datetime(2026, 10, 29, 10, 0, tzinfo=timezone.utc))
    assert r["results"][0]["live"] is False and "newer" in r["results"][0]["snippet"]
    assert SS.score("school\nbus", ["school", "bus"]) == 2 and SS.score("con\u200bcert", ["concert"]) == 1
