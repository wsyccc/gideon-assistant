# -*- coding: utf-8 -*-
"""API response / right pane arriving late after opening a conversation: fetch_real waits in stages and stops as soon as it
arrives; if it never arrives the API read counts as failed, with the reason logged.
cdp is fully faked (no remote browser): the fake tab uses a virtual clock to decide which API responses have arrived and
what the right-pane text shows."""
from __future__ import annotations

import contextlib
import importlib
import importlib.util
import json
import sys
import types
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("klasso_watch_fetchwait_t", HERE / "watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)
cdp = importlib.import_module("cdp")

CID = "conv.01EXAMPLECONVERSATION00006"
GQL = "https://reloaded-api.klasso.example/ss2_gql?_release=prod"
CONV_BODY = json.dumps({"data": {"conversation": {"conversation": {"id": CID, "messagesConnection": {"edges": [{"message": {
    "id": "msg.01M7KQP9D9", "content": "Hello K2 Parents, Home Reading starts Monday.", "createDate": "2026-11-17T03:09:29.897000+00:00",
    "authorId": "person.t", "isRemoved": False, "item": None}}]}}}}})
ODD_BODY = json.dumps({"data": {"conversation": {"conversation": {"id": CID, "messagesConnection": {"nodes": []}}}}})   # schema changed
PANE = "Messages\n\nMs. Morgan |11/16/2026 at 7:09 PM\n\nHello K2 Parents, Home Reading starts Monday."


def conv_body(*msgs):
    return json.dumps({"data": {"conversation": {"conversation": {"id": CID, "messagesConnection": {"edges": [{"message": {
        "id": mid, "content": text, "createDate": created, "authorId": "person.t", "isRemoved": False, "item": None}} for mid, text, created in msgs]}}}}})


OLD_M = ("msg.01M7KQP9D9", "Hello K2 Parents, Home Reading starts Monday.", "2026-11-17T03:09:29.897000+00:00")
NEW_M = ("msg.01M7Z9NEW", "Reminder: Family Morning is this Thursday.", "2026-11-22T18:40:00.000000+00:00")


def sig_of(i):
    """Signature of list item i: item 0 is the CID conversation (last-line preview = its newest message), others are other conversations."""
    return "Ms. Morgan\nMs. Morgan: Hello K2 Parents, Home Reading starts…" if i == 0 else f"Teacher {i}\nTeacher {i}: note number {i}…"


class FakePage:
    """resp_at = seconds after opening the conversation when the API response arrives (None = never);
    pane_at = second at which the right pane shows messages (before that only "Messages");
    auto = the earlier (stale) response captured when the page auto-opens this conversation on opening the messages panel."""

    def __init__(self, resp_at, pane_at=0.0, body=CONV_BODY, auto=None, auto_cid=None, items=1, stuck=False, blocked=(), stuck_from=None,
                 late_old=None, no_sent=False):
        self.resp_at, self.pane_at, self.body, self.auto = resp_at, pane_at, body, auto
        self.stuck_from = stuck_from if stuck_from is not None else (2 if stuck else None)   # from which click on it did not navigate
        self.late_old = late_old                                 # (body, sent time): old request sent before the click, body fetched after it
        self.no_sent = no_sent                                   # requestWillBeSent not captured (responses carry no sent time)
        self.blocked, self.wait_hits, self.sels = set(blocked), [], []
        self.auto_cid = CID if auto_cid is None and auto else auto_cid      # conversation the URL rests on after the panel opens (default: the auto-opened one is this conversation)
        self.items, self.stuck, self.clicks = items, stuck, 0
        self.href, self.clock, self.clicked_at, self.given = "https://app.klasso.example/#/family/feed", 0.0, None, False
        self.pumped: list[float] = []

    def net_enable(self):
        pass

    def navigate(self, url, settle=0):
        self.href = url

    def net_pump(self, s):
        self.pumped.append(s)
        self.clock += s

    def click(self, sel, wait_hit=0.0):
        self.clicks += 1
        self.wait_hits.append(wait_hit)
        self.sels.append(sel)
        if self.clicks in self.blocked:                        # Nth click: list item stays covered (still scrolling), cdp reports it cannot click
            raise cdp.CDPError("target element stayed covered by another element for 3s")
        if self.stuck_from and self.clicks >= self.stuck_from:   # clicked but did not navigate: URL still on the previous conversation
            return
        self.href, self.clicked_at = f"https://app.klasso.example/c/{CID}", self.clock

    def net_bodies(self, url_re, *, limit=40):
        if self.clicked_at is None and self.auto:              # The panel's auto-open copy: requested before any click
            auto, self.auto = self.auto, None
            return [{"url": GQL, "body": auto, "sent": -1.0}]
        out = []
        if self.clicked_at is not None and self.late_old:      # old request sent before the click, body fetched after it
            (old, at), self.late_old = self.late_old, None
            out.append({"url": GQL, "body": old, "sent": at})
        due = self.clicked_at is not None and self.resp_at is not None and self.clock - self.clicked_at >= self.resp_at
        if due and not self.given:
            self.given = True
            out.append({"url": GQL, "body": self.body, "sent": self.clicked_at})   # request caused by opening: sent at the click
        return [{k: v for k, v in x.items() if k != "sent"} for x in out] if self.no_sent else out

    def evaluate(self, js):
        if js == "location.href":
            return self.href
        if js == "Date.now()":
            return self.clock * 1000
        if js == W.CONV_TEXT_JS:
            return PANE if self.clicked_at is not None and self.clock - self.clicked_at >= self.pane_at else "Messages"
        if js == W.CONV_IMG_JS:
            return "[]"
        if js == W.EXPAND_JS:
            return 0
        if js == "document.body.innerText":
            return "Notifications"
        if "reloaded-messaging-button" in js:
            if self.auto_cid:
                self.href = f"https://app.klasso.example/c/{self.auto_cid}"
            return 1
        if js == W.LIST_SIGS_JS:
            return json.dumps([sig_of(i) for i in range(self.items)])
        return 1


def _fetch_all(monkeypatch, page):
    m = types.ModuleType("cdp")
    m.tunnel = contextlib.contextmanager(lambda host, port: (yield 1))
    m.patrol = lambda port, log: None
    m.owned_tab = contextlib.contextmanager(lambda port, url, task="": (yield page))
    monkeypatch.setitem(sys.modules, "cdp", m)
    monkeypatch.setattr(W, "fetch_feed_api", lambda pg, log=None: [])
    logs: list[str] = []
    return W.fetch_real(set(), log=logs.append), logs


def _fetch(monkeypatch, page):
    got, logs = _fetch_all(monkeypatch, page)
    return got["convs"][0], logs


def test_late_conversation_response_is_waited_for_and_used(monkeypatch):
    # Guards: waiting only 2.5s after opening (an API response arriving 4s late is treated as missing -> falls back to
    # page scraping); or continuing to wait after it has arrived.
    pg = FakePage(resp_at=4.0)
    c, logs = _fetch(monkeypatch, pg)
    assert c["api"] and c["api"][0]["id"] == "msg.01M7KQP9D9" and "api_note" not in c
    assert pg.pumped[-2:] == [2.5, 2.0] and any("arrived late" in x for x in logs)               # arrives within 2.5 + 2s: stop, skip stages 2 and 3


def test_response_never_arrives_records_why_and_falls_back(monkeypatch):
    # Guards: waiting forever / not falling back when the API response never comes; or watch.log not telling "not captured"
    # apart from "schema changed".
    pg = FakePage(resp_at=None, pane_at=0.0)
    c, _ = _fetch(monkeypatch, pg)
    assert c["api"] is None and c["full"] == PANE
    assert "9.5 s after opening" in c["api_note"] and "unparseable: 0" in c["api_note"]
    assert pg.pumped[-3:] == list(W.CONV_API_WAITS)


def test_shape_changed_response_counted_in_note(monkeypatch):
    # Guards: a captured conversation-like response that fails to parse (schema changed) being indistinguishable in logs
    # from "not captured".
    pg = FakePage(resp_at=1.0, body=ODD_BODY)
    c, _ = _fetch(monkeypatch, pg)
    assert c["api"] is None and "unparseable: 1" in c["api_note"]


def test_auto_opened_old_response_does_not_end_wait_for_clicked_one(monkeypatch):
    # Guards: treating the stale response captured on panel auto-open as "API returned this conversation" -> not waiting for
    # the fresh one after clicking; the list signature changed (new message) but only old messages are seen, and once the
    # signature is recorded the new message is never pushed.
    pg = FakePage(resp_at=4.0, body=conv_body(OLD_M, NEW_M), auto=conv_body(OLD_M))
    c, _ = _fetch(monkeypatch, pg)
    assert [m["id"] for m in c["api"]] == ["msg.01M7KQP9D9", "msg.01M7Z9NEW"] and pg.pumped[-2:] == [2.5, 2.0]


def test_no_fresh_response_falls_back_to_auto_opened_one_and_says_so(monkeypatch):
    # Guards: when the page serves from cache and sends no new request after clicking, treating the panel-open response as
    # "API not read" and falling back to scraping (false alarm every round); or not logging it.
    pg = FakePage(resp_at=None, auto=conv_body(OLD_M))
    c, logs = _fetch(monkeypatch, pg)
    assert [m["id"] for m in c["api"]] == ["msg.01M7KQP9D9"] and "api_note" not in c
    assert any("captured when the panel opened" in x for x in logs)


def test_stale_response_of_non_auto_conversation_is_a_miss(monkeypatch):
    # Guards: after the full wait with no fresh response, accepting a stale pre-click response as API success. For a
    # conversation that was not auto-opened, clicking must issue a new request; if none arrives the read failed (the stale
    # response may lack the new message from the list, which would be lost once the signature is recorded).
    pg = FakePage(resp_at=None, auto=conv_body(OLD_M), auto_cid="conv.01EXAMPLECONVERSATION00001")
    c, _ = _fetch(monkeypatch, pg)
    assert c["api"] is None and "no API response for this conversation" in c["api_note"]


def test_click_that_did_not_navigate_is_not_recorded(monkeypatch):
    # Guards: after clicking the second conversation the URL still shows the first, and the first one's content / late
    # response gets recorded under the second's list signature -> the second's new messages are lost; or the round still
    # counts as complete (gmail trusts ok_ts).
    pg = FakePage(resp_at=1.0, items=2, stuck=True)
    got, logs = _fetch_all(monkeypatch, pg)
    assert [c["sig"] for c in got["convs"]] == [sig_of(0)]
    assert got["conv_sigs"] == [sig_of(0)] and got["conv_unopened"] == 1
    assert any("treated as not opened" in x for x in logs)


def test_list_clicks_wait_for_hit_and_blocked_click_counts_unopened(monkeypatch):
    # Guards: clicking a list item without waiting until the element at the click point is that item (a virtual-scroll list
    # clicked right after scrolling hits the container, so items 5+ never open); or, when it cannot be clicked, failing the
    # whole round / recording the item's signature (never clicked again, new messages lost) / not counting conv_unopened
    # (gmail trusts the round).
    pg = FakePage(resp_at=1.0, items=2, blocked={2})
    got, logs = _fetch_all(monkeypatch, pg)
    assert pg.wait_hits == [W.CLICK_HIT_WAIT] * 2 and W.CLICK_HIT_WAIT > 0
    assert pg.sels == [W.item_selector([sig_of(0), sig_of(1)], k) for k in (0, 1)]
    assert got["conv_sigs"] == [sig_of(0)] and got["conv_unopened"] == 1 and len(got["convs"]) == 1
    assert any("conversation #2 in the list not clickable" in x and "treated as not opened" in x for x in logs)


def test_list_preview_is_last_line_stable_under_hover():
    # Guards: verifying with the full signature (observed: on hover the time disappears, "..." appears, and member names
    # reorder -> every item is judged "content changed" and never opened).
    before = "Anna White\n(Teacher\n\nand 2 more\n\nAnnouncement from Claire Morgan\n\n11/24/2026\n\nClaire Morgan: Hello K2 Families, Tomorrow is ..."
    hover = "Claire Morgan\n(Teac\n\nand 2 more\n\n...\n\nAnnouncement from Claire Morgan\n\nClaire Morgan: Hello K2 Families, Tomorrow is ..."
    assert W.list_preview(before) == "Claire Morgan: Hello K2 Families, Tomorrow is ..." and W.list_preview(before) in hover
    assert W.list_preview("") == "" and W.list_preview("a\n\n  \n") == "a"


class ShiftingList:
    """Observed behaviour: after opening a conversation, the items after it in the list shift up by one (item 7 becomes
    item 6), so indexes no longer match. Fake Page: finds the current list item by the preview / index in the selector
    expression; opening it = URL jumps to its conversation."""

    def __init__(self, n=6):
        self.rows = [(f"conv.01SHIFT{i:04d}AAAA", f"Teacher {i}\n\nAnnouncement\n\n11/{i + 1}/2026\n\nTeacher {i}: note number {i} …")
                     for i in range(n)]
        self.href, self.opened_log = "https://app.klasso.example/#/family/feed", []

    def find(self, sel):
        import re
        m = re.search(r'===(".*")\)\[(\d+)\]$', sel)
        if m:
            hit = [r for r in self.rows if W.list_preview(r[1]) == json.loads(m.group(1))]
            return hit[int(m.group(2))] if int(m.group(2)) < len(hit) else None
        k = int(re.search(r"\[(\d+)\]$", sel).group(1))
        return self.rows[k] if k < len(self.rows) else None

    def click(self, sel, wait_hit=0.0):
        r = self.find(sel)
        if r is None:
            raise cdp.CDPError("target element not found")
        self.href = f"https://app.klasso.example/c/{r[0]}"
        self.opened_log.append(r[0])
        i = self.rows.index(r)
        if i + 1 < len(self.rows):                                     # after opening: the next item moves to the top (list reorders)
            self.rows.insert(0, self.rows.pop(i + 1))


def test_item_selector_follows_preview_when_list_reorders():
    # Guards (root cause): clicking list items by index -- after one opens the list shifts, item i is now a different
    # (usually already-visited) conversation, and items 5-8 are never actually opened.
    pg = ShiftingList()
    snap = [r[1] for r in pg.rows]
    for i in range(len(snap)):
        pg.click(W.item_selector(snap, i))
    assert pg.opened_log == [f"conv.01SHIFT{i:04d}AAAA" for i in range(6)]
    dup = ["A\n\nsame preview", "B\n\nother", "C\n\nsame preview"]       # duplicate previews: pick the k-th by the count of identical previews before it
    assert W.item_selector(dup, 2).endswith('==="same preview")[1]') and W.item_selector(dup, 0).endswith(")[0]")
    assert W.item_selector(["", "x"], 0).endswith("[0]") and "filter" not in W.item_selector(["", "x"], 0)


def _click_page(hits):
    """Fake Page: the first evaluate (scroll into view) returns the centre point; each later HIT_JS returns the next value
    from hits; records the mouse events actually sent."""
    pg = object.__new__(cdp.Page)
    seq, sent, js = list(hits), [], []

    def evaluate(expr):
        js.append(expr)
        if "scrollIntoView" in expr:
            return [10, 500]
        return seq.pop(0) if len(seq) > 1 else seq[0]             # stays on the last value once exhausted
    pg.evaluate = evaluate
    pg.call = lambda m, **kw: sent.append((m, kw["type"], kw["x"], kw["y"]))
    return pg, sent, js


def test_cdp_click_wait_hit_clicks_only_when_target_under_point():
    # Guards: clicking right after scrolling (hits the list container); waiting but then using pre-scroll coordinates;
    # clicking anyway / waiting forever when covered; not reporting a vanished element.
    t = [0.0]

    def clock():
        return t[0]

    def sleep(s):
        t[0] += s
    pg, sent, js = _click_page([False, False, [12, 494.5]])
    pg.click("E", wait_hit=3.0, sleep=sleep, clock=clock)
    assert [x[1:] for x in sent] == [("mousePressed", 12, 494.5), ("mouseReleased", 12, 494.5)]
    assert t[0] >= 2 * cdp.HIT_POLL_S + cdp.HIT_STABLE_S                      # a fresh hit is not enough: must hold for HIT_STABLE_S (the list re-renders once after scrolling)
    t[0] = 0.0                                                                # coordinates still moving (scrolling) / covered again midway: stability timer restarts
    pg, sent, _ = _click_page([[12, 600], [12, 560], [12, 520], False, [12, 494.5]])
    pg.click("E", wait_hit=3.0, sleep=sleep, clock=clock)
    assert sent[0][2:] == (12, 494.5) and t[0] >= 4 * cdp.HIT_POLL_S + cdp.HIT_STABLE_S
    pg, sent, _ = _click_page([False] * 100)
    t[0] = 0.0
    try:
        pg.click("E", wait_hit=1.0, sleep=sleep, clock=clock)
        raise AssertionError("persistently covered element should raise CDPError")
    except cdp.CDPError as e:
        assert "never stably on top" in str(e) and sent == [] and t[0] <= 1.0 + cdp.HIT_POLL_S
    pg, sent, _ = _click_page([None])
    try:
        pg.click("E", wait_hit=1.0, sleep=sleep, clock=clock)
        raise AssertionError("vanished element should raise CDPError")
    except cdp.CDPError:
        assert sent == []
    pg, sent, js = _click_page([])                                 # no wait required (Klasso reply box / send button as before): click without hit check
    pg.click("E")
    assert len(sent) == 2 and not any("elementFromPoint" in x for x in js)


def test_duplicate_preview_items_opened_but_signature_not_recorded(monkeypatch):
    # Guards: two list items share a preview and the list shift makes us click the other one -> the unopened one's signature
    # is recorded as read and its later new messages are always skipped; or neither is clicked (never looked at).
    pg = FakePage(resp_at=1.0, items=1)
    same = "Teacher A\n\nSame announcement… 5:00 PM"
    pg.evaluate = (lambda orig: (lambda js: json.dumps([same]) if js == W.LIST_SIGS_JS else orig(js)))(pg.evaluate)
    got, _ = _fetch_all(monkeypatch, pg)
    assert pg.clicks == 1 and len(got["convs"]) == 1 and got["conv_unopened"] == 0
    pg = FakePage(resp_at=1.0, items=1)
    pg.evaluate = (lambda orig: (lambda js: json.dumps([same, same.replace("Teacher A", "Teacher B")]) if js == W.LIST_SIGS_JS else orig(js)))(pg.evaluate)
    got, _ = _fetch_all(monkeypatch, pg)
    assert got["convs"] and got["convs"][0]["sig"] == same and same not in got["conv_sigs"]


def test_duplicate_preview_known_item_still_clicked(monkeypatch):
    # Guards: of two same-preview items one has a known signature and is skipped -> after the list shifts, "first item with
    # this preview" may be the known one, so the target is believed opened when it was not; same-preview items must all be opened.
    same = "Teacher A\n\nSame announcement… 5:00 PM"
    other = same.replace("Teacher A", "Teacher B")
    pg = FakePage(resp_at=1.0, items=1)
    pg.evaluate = (lambda orig: (lambda js: json.dumps([same, other]) if js == W.LIST_SIGS_JS else orig(js)))(pg.evaluate)
    m = types.ModuleType("cdp")
    m.tunnel = contextlib.contextmanager(lambda host, port: (yield 1))
    m.patrol = lambda port, log: None
    m.owned_tab = contextlib.contextmanager(lambda port, url, task="": (yield pg))
    monkeypatch.setitem(sys.modules, "cdp", m)
    monkeypatch.setattr(W, "fetch_feed_api", lambda pg, log=None: [])
    W.fetch_real({same}, log=lambda x: None)
    assert pg.clicks == 2
    you = "Teacher A\n\nYou: thanks!"                                  # known "You:" same-preview item: still not clicked, and not counted as a blind round every time
    pg = FakePage(resp_at=1.0, items=1)
    pg.evaluate = (lambda orig: (lambda js: json.dumps([you, you.replace("Teacher A", "Teacher B")]) if js == W.LIST_SIGS_JS else orig(js)))(pg.evaluate)
    m.owned_tab = contextlib.contextmanager(lambda port, url, task="": (yield pg))
    got = W.fetch_real({you, you.replace("Teacher A", "Teacher B")}, log=lambda x: None)
    assert pg.clicks == 0 and got["you_skipped"] == 0


def test_image_container_js_header_matches_new_date_formats():
    # Guards: Python recognises the "Nov 7, 2026 1:30 PM" message header but the in-page JS that finds message containers
    # only knows the old format -> the scraping fallback pushes the text but drops the images.
    import re
    src = W.CONV_IMG_JS.split("const H=/", 1)[1].split("/g;", 1)[0]
    h = re.compile(src)
    assert all(h.search(s) for s in ("Ms. Morgan | Nov 7, 2026 1:30 PM", "Ms. Morgan |Nov 7 at 1:30 PM", "Ms. Morgan |Yesterday at 5:00 PM"))


def _bodies_page(events, answers):
    pg = object.__new__(cdp.Page)
    pg.events = events
    calls = []

    def call(m, **kw):
        calls.append(m)
        a = answers.pop(0) if answers else cdp.CDPError("No resource with given identifier found")
        if isinstance(a, Exception):
            raise a
        return a
    pg.call = call
    return pg, calls


def _resp(rid):
    return {"method": "Network.responseReceived", "params": {"requestId": rid, "response": {"url": GQL}}}


def test_net_bodies_retries_body_not_ready_then_gives_up():
    # Guards: marking the body as fetched after the first getResponseBody failure (body not finished) -> this conversation
    # can never be read this round; counting failures before loadingFinished (a 7s slow response would be declared dead
    # after failing at 2.5 / 4.5 / 6.5s); retrying forever after it finished; still fetching after loadingFailed.
    pg, _ = _bodies_page([_resp("7")], [cdp.CDPError("No data found for resource with given identifier"), {"body": "{}", "base64Encoded": False}])
    assert pg.net_bodies(W.API_URL_RE) == []
    assert pg.net_bodies(W.API_URL_RE) == [{"url": GQL, "body": "{}"}]
    pg, calls = _bodies_page([_resp("8")], [])
    for _ in range(cdp.BODY_TRIES + 2):                       # before loadingFinished: failures are not counted, keep it
        assert pg.net_bodies(W.API_URL_RE) == []
    pg.events.append({"method": "Network.loadingFinished", "params": {"requestId": "8"}})
    pg.call = lambda m, **kw: {"body": "{}", "base64Encoded": False}
    assert pg.net_bodies(W.API_URL_RE) == [{"url": GQL, "body": "{}"}]      # slow response still fetched once finished
    pg, calls = _bodies_page([_resp("9"), {"method": "Network.loadingFinished", "params": {"requestId": "9"}}], [])
    for _ in range(cdp.BODY_TRIES + 2):
        assert pg.net_bodies(W.API_URL_RE) == []
    assert len(calls) == cdp.BODY_TRIES                       # finished but still unreadable: at most BODY_TRIES attempts
    pg, calls = _bodies_page([_resp("10"), {"method": "Network.loadingFailed", "params": {"requestId": "10"}}], [])
    pg.net_bodies(W.API_URL_RE)
    pg.net_bodies(W.API_URL_RE)
    assert len(calls) == 1                                    # transfer failed: one attempt, then stop


def test_looks_like_conversation_only_single_conversation_query():
    # Guards: the conversation-list response (which also contains "conversation" / "messagesConnection") being counted by
    # diagnostics as an "unparseable conversation response".
    lst = json.dumps({"data": {"conversationsSearch": {"conversationsConnection": {"edges": [{"conversation": {"id": CID, "messagesConnection": {"edges": []}}}]}}}})
    assert not W.A.looks_like_conversation(lst) and W.A.looks_like_conversation(ODD_BODY) and not W.A.looks_like_conversation("<html>")


def test_click_not_navigating_from_skipped_auto_conversation_is_unopened(monkeypatch):
    # Red if: the panel's auto-opened conversation is skipped this round for a known signature (not in opened), the first real click does not navigate (URL stays on it),
    # and its content is recorded under the target's new signature (target's new messages skipped from then on); must count as not opened (signature not recorded, conv_unopened +1)
    pg = FakePage(resp_at=1.0, auto=conv_body(OLD_M), items=2, stuck_from=1)
    m = types.ModuleType("cdp")
    m.tunnel = contextlib.contextmanager(lambda host, port: (yield 1))
    m.patrol = lambda port, log: None
    m.owned_tab = contextlib.contextmanager(lambda port, url, task="": (yield pg))
    monkeypatch.setitem(sys.modules, "cdp", m)
    monkeypatch.setattr(W, "fetch_feed_api", lambda pg, log=None: [])
    logs: list[str] = []
    got = W.fetch_real({sig_of(0)}, log=logs.append)
    assert pg.clicks == 1 and got["convs"] == [] and got["conv_unopened"] == 1
    assert got["conv_sigs"] == [sig_of(0)] and any("URL unchanged" in x and "treating as not opened" in x for x in logs)


def test_click_on_auto_opened_conversation_itself_still_counts(monkeypatch):
    # Red if (the converse): the target is the auto-opened conversation (URL already on it, unchanged by the click) and is also treated as not opened →
    # it fails every round and ok_ts sticks; a list preview matching its newest message counts as opened
    pg = FakePage(resp_at=None, auto=conv_body(OLD_M))
    c, _ = _fetch(monkeypatch, pg)
    assert [x["id"] for x in c["api"]] == ["msg.01M7KQP9D9"]
    assert W.same_conv("Ms. Morgan: Hello K2 Parents, Home Reading starts…", [{"text": "Hello K2 Parents, Home Reading starts Monday."}], "")
    assert not W.same_conv("Teacher 1: note number 1…", [{"text": "Hello K2 Parents, Home Reading starts Monday."}], "Messages")
    assert not W.same_conv("", None, "anything") and not W.same_conv("ok", None, "ok")      # no preview / too short: cannot tell


def test_auto_conversation_not_identified_in_list_still_counts(monkeypatch):
    # Red if: the auto-opened conversation's newest message is an attachment / image (list preview matches no text), clicking it leaves the URL unchanged
    # and it counts as not opened → fails every round, signature never recorded, ok_ts stuck; when it cannot be matched to a list item, pass as before (use the panel's copy)
    pg = FakePage(resp_at=None, auto=conv_body(OLD_M))
    att = "Ms. Morgan\nMs. Morgan sent an attachment"
    pg.evaluate = (lambda orig: (lambda js: json.dumps([att]) if js == W.LIST_SIGS_JS else orig(js)))(pg.evaluate)
    got, logs = _fetch_all(monkeypatch, pg)
    assert got["conv_unopened"] == 0 and got["conv_sigs"] == [att] and [x["id"] for x in got["convs"][0]["api"]] == ["msg.01M7KQP9D9"]


def test_short_preview_found_in_auto_conversation_history_does_not_claim_it(monkeypatch):
    # Red if: same_conv substring-matches the whole right pane — another conversation's preview "Thank you" also appears in the auto-opened one's history
    # and is taken for it; its own newest is an attachment (unrecognised) → URL unchanged on click, not in auto_items → unopened every round, ok_ts stuck
    pg = FakePage(resp_at=None, auto=conv_body(OLD_M), items=2)
    att, ty = "Ms. Morgan\nMs. Morgan sent an attachment", "Teacher 1\nTeacher 1: Thank you"
    lists = {W.LIST_SIGS_JS: json.dumps([att, ty]), W.CONV_TEXT_JS: "Ms. Morgan: Thank you for the photos!\nHello K2 Parents"}
    pg.evaluate = (lambda orig: (lambda js: lists[js] if js in lists else orig(js)))(pg.evaluate)
    m = types.ModuleType("cdp")
    m.tunnel = contextlib.contextmanager(lambda host, port: (yield 1))
    m.patrol = lambda port, log: None
    m.owned_tab = contextlib.contextmanager(lambda port, url, task="": (yield pg))
    monkeypatch.setitem(sys.modules, "cdp", m)
    monkeypatch.setattr(W, "fetch_feed_api", lambda pg, log=None: [])
    got = W.fetch_real({ty}, log=lambda x: None)                                             # only att is clicked (ty's signature is known)
    assert pg.clicks == 1 and got["conv_unopened"] == 0 and att in got["conv_sigs"]
    msgs = [{"text": "Thank you for the photos!"}, {"text": "Hello K2 Parents, Home Reading starts Monday."}]
    assert not W.same_conv("Teacher 1: Thank you", msgs, "")                                 # only the start of the last message is compared
    assert not W.same_conv("Teacher 1: Thank you", None, "... thank you for the photos ...")   # right-pane fallback: short lines do not count
    assert W.same_conv("Ms. Morgan: Hello K2 Parents, Home Reading…", None, "x Hello K2 Parents, Home Reading starts Monday")


def test_broadcast_matching_several_items_is_not_identified(monkeypatch):
    # Red if: with one broadcast line, several list items match the auto-opened conversation → a click elsewhere that does not navigate passes for being "in auto_items"
    # and records its content under the target's new signature; more than one match = cannot tell, used neither to pass nor to block
    pg = FakePage(resp_at=None, auto=conv_body(OLD_M), items=2, stuck_from=1)
    a, b = "Ms. Morgan\nMs. Morgan: Hello K2 Parents, Home Reading starts…", "Teacher 1\nTeacher 1: Hello K2 Parents, Home Reading starts…"
    pg.evaluate = (lambda orig: (lambda js: json.dumps([a, b]) if js == W.LIST_SIGS_JS else orig(js)))(pg.evaluate)
    m = types.ModuleType("cdp")
    m.tunnel = contextlib.contextmanager(lambda host, port: (yield 1))
    m.patrol = lambda port, log: None
    m.owned_tab = contextlib.contextmanager(lambda port, url, task="": (yield pg))
    monkeypatch.setitem(sys.modules, "cdp", m)
    monkeypatch.setattr(W, "fetch_feed_api", lambda pg, log=None: [])
    logs: list[str] = []
    W.fetch_real({a}, log=logs.append)
    assert not any("URL unchanged" in x for x in logs) and any("cannot tell" in x and "matches 2 items" in x for x in logs)


def test_responses_without_sent_time_fall_back_to_count(monkeypatch):
    # Red if: requestWillBeSent not captured (no sent time) leaves fresh always False → every conversation waits out and falls back to the web page
    pg = FakePage(resp_at=1.0, no_sent=True)
    c, _ = _fetch(monkeypatch, pg)
    assert c["api"] and "api_note" not in c and pg.pumped[-1] == 2.5


def test_old_request_arriving_after_click_does_not_end_wait(monkeypatch):
    # Red if: copies are counted at body-fetch time — an old request sent before the click and fetched after it passes as new,
    # ending the wait at 2.5 s and confirming the new list signature from a stale snapshot → new messages missed; go by request send time (after the click) and wait for the real response
    pg = FakePage(resp_at=4.0, body=conv_body(OLD_M, NEW_M), late_old=(conv_body(OLD_M), 1.0))
    c, _ = _fetch(monkeypatch, pg)
    assert [x["id"] for x in c["api"]] == ["msg.01M7KQP9D9", "msg.01M7Z9NEW"] and pg.pumped[-2:] == [2.5, 2.0]


def test_cdp_records_request_sent_time_for_bodies():
    # Red if: net_bodies carries no request send time (fetch_real cannot tell what was sent after the click); or the send time is dropped when events is full
    pg = object.__new__(cdp.Page)
    pg.events, pg.req_at = [], {}
    pg._keep({"method": "Network.requestWillBeSent", "params": {"requestId": "1", "wallTime": 1700000000.5}})
    pg.events = [None] * 5000                                   # full: events no longer stored, send times still recorded
    pg._keep({"method": "Network.requestWillBeSent", "params": {"requestId": "2", "wallTime": 1700000001.0}})
    pg._keep({"method": "Network.requestWillBeSent", "params": {"requestId": "1", "wallTime": 1700000009.0}})   # redirect: same id sent again
    assert pg.req_at == {"1": 1700000000.5, "2": 1700000001.0} and len(pg.events) == 5000
    pg.events = [_resp("1"), {"method": "Network.loadingFinished", "params": {"requestId": "1"}}, _resp("3")]
    pg.call = lambda m, **kw: {"body": "{}", "base64Encoded": False}
    assert pg.net_bodies(W.API_URL_RE) == [{"url": GQL, "body": "{}", "sent": 1700000000.5}, {"url": GQL, "body": "{}"}]
