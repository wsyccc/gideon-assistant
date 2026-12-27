# -*- coding: utf-8 -*-
"""deals-watch: config validation / RSS-Atom parsing / whole-word keywords / first-run baseline / only-new pushes / failed-push
retry and give-up / no retry on unknown / throttling / alert only after consecutive failures, once a day / gap hints. Fetching and
pushing are all injected fakes (network sealed). Forum titles and push text in fixtures are Chinese by design (product I/O)."""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("deals_watch", HERE / "watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)

NOW = 1_800_000_000.0


def rss(*items, cat="玩卡") -> bytes:
    body = "".join(f"<item><title><![CDATA[{t}]]></title><category>{cat}</category>"
                   f"<link>https://f.example/t/topic/{i}</link><guid isPermaLink=\"false\">f-topic-{i}</guid>"
                   f"<pubDate>Thu, 19 Nov 2026 18:0{n % 10}:00 +0000</pubDate></item>" for n, (i, t) in enumerate(items))
    return (f'<?xml version="1.0" encoding="UTF-8" ?><rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<channel><title>x</title>{body}</channel></rss>").encode()


ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>RFD</title>
<entry><id>https://rfd.example/viewtopic.php?t=1&amp;p=11#p11</id>
<link rel="enclosure" type="image/jpeg" href="https://img.example/a.jpg"/>
<link href="https://rfd.example/viewtopic.php?t=1&amp;p=11#p11"/>
<title type="html"><![CDATA[[Rogers] iPhone 17 $0 down &amp; port-in bonus]]></title>
<category term="Hot Deals" label="Hot Deals"/><published>2026-11-19T16:33:33-05:00</published></entry>
<entry><id>https://rfd.example/viewtopic.php?t=2&amp;p=22#p22</id><link href="https://rfd.example/t2"/>
<title type="html"><![CDATA[[Amazon.ca] CAP Barbell Folding Mat - $60]]></title></entry>
</feed>"""


def src(**kw):
    return {"id": "s1", "title": "论坛 · 玩卡", "kind": "feed", "url": "https://f.example/c/12.rss", "match": "all",
            "keywords": [], "enabled": True, "interval_min": 60, **kw}


class Pusher:
    def __init__(self, *results):
        self.results = list(results) or ["succeeded"]
        self.calls = []

    def __call__(self, title, body, rid):
        self.calls.append((title, body, rid))
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]


def go(st, feed, *, source=None, flt=None, push=None, alert=None, now=NOW):
    push = push or Pusher()
    alert = alert or Pusher()
    fetch = feed if callable(feed) else (lambda u: feed)
    rc = W.run_source(source or src(), st, flt or {"keywords": [], "exclude": []}, now=now, fetch=fetch,
                      push=push, alert=alert, log=lambda *_: None)
    return rc, push, alert


# ---------------------------------------------------------------- parsing

def test_parse_rss_and_atom():
    """Fails if RSS item / Atom entry field extraction breaks (guid, Atom alternate link, label board, entity unescaping)."""
    items = W.parse_feed(rss(("547954", "Chase副卡寄送"), ("547952", "Macro &amp; Mint")))
    assert [i["id"] for i in items] == ["f-topic-547954", "f-topic-547952"]
    assert items[0]["categories"] == ["玩卡"] and items[0]["link"].endswith("/547954")
    assert items[1]["title"] == "Macro & Mint"
    a = W.parse_feed(ATOM)
    assert a[0]["link"] == "https://rfd.example/viewtopic.php?t=1&p=11#p11"      # not the enclosure image
    assert a[0]["title"] == "[Rogers] iPhone 17 $0 down & port-in bonus" and a[0]["categories"] == ["Hot Deals"]


@pytest.mark.parametrize("data,kind", [
    (b"<html><body>Just a moment...</body></html>", "format"),                     # Cloudflare challenge page
    (b'<!DOCTYPE html><html></html>', "format"),
    (b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><rss><channel></channel></rss>', "format"),
    (b"not xml at all", "format"),
    (b'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title></channel></rss>', "empty"),
])
def test_parse_rejects_non_feed(data, kind):
    """Challenge page / entity declarations / empty feed must raise FeedError (redesign signal); treating them as "no new topics" fails."""
    with pytest.raises(W.FeedError) as e:
        W.parse_feed(data)
    assert e.value.kind == kind


@pytest.mark.parametrize("error", [LookupError, ValueError, W.ET.ParseError])
def test_parse_feed_normalizes_elementtree_errors(monkeypatch, error):
    """Fails if only expat-scan errors are handled and a later tree-build failure escapes FeedError."""
    def decode_fails(data):
        raise error("XML tree build failed")

    monkeypatch.setattr(W.ET, "fromstring", decode_fails)
    with pytest.raises(W.FeedError) as e:
        W.parse_feed(rss(("1", "帖子")))
    assert e.value.kind == "format"


# ---------------------------------------------------------------- keywords

def test_kw_hits_whole_word_ascii_substring_cjk():
    """Fails if English becomes substring matching (Bell hits Barbell) or case-sensitive, or if Chinese becomes whole-word."""
    assert W.kw_hits("CAP Barbell Folding Mat", ["Bell"]) == []
    assert W.kw_hits("bell canada 5G plan", ["Bell"]) == ["Bell"]
    assert W.kw_hits("[Rogers] iPhone 17 port-in", ["Rogers", "iPhone", "port-in", "Fido"]) == ["Rogers", "iPhone", "port-in"]
    assert W.kw_hits("Telus/Koodo", ["Koodo"]) == ["Koodo"]
    assert W.kw_hits("携号转网送iPhone", ["携号转网", "转网"]) == ["携号转网", "转网"]


def test_select_modes_exclude_and_order():
    """Fails if match=keywords pushes non-hits, exclude does not block, or hits are not sorted first."""
    items = W.parse_feed(ATOM)
    kw = src(match="keywords", keywords=["Rogers", "Bell"])
    assert [it["id"][-3:] for it, _ in W.select(items, kw, {"keywords": [], "exclude": []})] == ["p11"]
    assert W.select(items, kw, {"keywords": [], "exclude": ["port-in"]}) == []
    al = W.select(list(reversed(items)), src(), {"keywords": ["iPhone"], "exclude": []})
    assert [h for _, h in al] == [["iPhone"], []]                                   # hits first, non-hits still pushed


# ---------------------------------------------------------------- one round

def test_first_run_baseline_then_only_new_pushed():
    """Fails if the first run pushes old topics or the second run re-pushes them; pushes carry links and ⭐ hits."""
    st = {}
    rc, push, _ = go(st, rss(("1", "旧帖 A"), ("2", "旧帖 B")))
    assert rc == 0 and push.calls == [] and st["seen"] == ["f-topic-1", "f-topic-2"]
    rc, push, _ = go(st, rss(("3", "Amex 新 offer"), ("1", "旧帖 A"), ("2", "旧帖 B")),
                     flt={"keywords": ["Amex"], "exclude": []}, now=NOW + 7200)
    assert rc == 0 and len(push.calls) == 1
    title, body, rid = push.calls[0]
    assert "1 条" in title and "Amex 新 offer" in body and "⭐(Amex)" in body and "https://f.example/t/topic/3" in body
    assert "旧帖" not in body and rid.startswith("deals-s1-")
    assert st["seen"][0] == "f-topic-3"
    rc, push, _ = go(st, rss(("3", "Amex 新 offer"), ("1", "旧帖 A")), now=NOW + 9000)
    assert push.calls == []                                                          # a second run does not re-push


def test_keywords_mode_marks_unmatched_seen_without_push():
    """Fails if non-matching new topics are not marked seen (adding a word later would surface them) or are pushed."""
    st = {"seen": ["x"]}
    rc, push, _ = go(st, rss(("5", "Costco TV"), ("6", "Rogers 5G iPhone")), source=src(match="keywords", keywords=["Rogers"]))
    assert len(push.calls) == 1 and "Rogers" in push.calls[0][1] and "Costco" not in push.calls[0][1]
    assert {"f-topic-5", "f-topic-6"} <= set(st["seen"])


def test_push_failed_retries_with_new_request_id_then_gives_up():
    """Fails if failed is marked seen (missed push), a retry reuses the request_id (executor replays the old failed), or retries are unbounded."""
    st = {"seen": ["x"]}
    feed = rss(("7", "Fido promo"))
    rids = []
    for n in range(W.MAX_TRIES):
        rc, push, _ = go(st, feed, push=Pusher("failed"), now=NOW + n)
        rids.append(push.calls[0][2])
        assert rc == 1
        assert ("f-topic-7" in st["seen"]) == (n == W.MAX_TRIES - 1)
    assert len(set(rids)) == W.MAX_TRIES and "pending" not in st


def test_push_unknown_marks_seen_never_repush():
    """Fails if unknown is not marked seen (would re-push, possibly duplicating)."""
    st = {"seen": ["x"]}
    go(st, rss(("8", "Koodo deal")), push=Pusher("unknown"))
    _, push, _ = go(st, rss(("8", "Koodo deal")), now=NOW + 1)
    assert push.calls == [] and "f-topic-8" in st["seen"]


def test_alert_after_consecutive_failures_once_per_day():
    """Fails if the first failure alerts (jitter noise), two alerts fire on one day, or the counter is not reset on success."""
    st = {"seen": ["x"]}
    bad = b"<html>Just a moment</html>"
    alerts = Pusher()
    for n in range(W.ALERT_AFTER + 2):
        rc, _, _ = go(st, bad, alert=alerts, now=NOW + n * 60)
        assert rc == 1 and len(alerts.calls) == (0 if n < W.ALERT_AFTER - 1 else 1)
    assert len(alerts.calls) == 1 and "改版" in alerts.calls[0][0] and st["fails"] == W.ALERT_AFTER + 2
    go(st, rss(("9", "ok")), now=NOW + 999)
    assert st["fails"] == 0


def test_http_failure_alert_text():
    """HTTP failures alert too but say "unreachable", not "redesign"; a failed alert is not recorded as alerted (retry next round)."""
    def boom(u):
        raise W.FeedError("HTTPError 403", "http")
    st = {"seen": ["x"], "fails": W.ALERT_AFTER - 1}
    _, _, alerts = go(st, boom, alert=Pusher("failed"))
    assert "打不开" in alerts.calls[0][0] and "alerted" not in st


def test_gap_note_when_no_overlap_and_cap():
    """Fails if no-overlap rounds lack the possible-gap hint, or one push lists more than MAX_PER_PUSH items."""
    st = {"seen": ["old"]}
    feed = rss(*[(str(100 + i), f"帖 {i}") for i in range(W.MAX_PER_PUSH + 3)])
    _, push, _ = go(st, feed)
    body = push.calls[0][1]
    assert "可能有漏" in body and "另有 3 条" in body and body.count("• ") == W.MAX_PER_PUSH


def test_run_throttles_by_interval_and_saves_state(tmp_path):
    """Fails if interval_min throttling breaks (a 120-min site scraped every 30 min) or state is not persisted."""
    cfg = {"user_agent": "UA", "filter": {"keywords": [], "exclude": []},
           "sources": [src(interval_min=120), src(id="off", enabled=False)]}
    fetched = []

    def fetch(u, ua):
        fetched.append((u, ua))
        return rss(("1", "a"))
    path = tmp_path / "state.json"
    kw = dict(fetch=fetch, push=Pusher(), alert=Pusher(), sleep=lambda s: None, log=lambda *_: None)
    W.run(cfg, path, now=NOW, **kw)
    W.run(cfg, path, now=NOW + 1800, **kw)
    assert fetched == [("https://f.example/c/12.rss", "UA")]                         # disabled sources are not scraped
    assert json.loads(path.read_text())["s1"]["seen"] == ["f-topic-1"]
    W.run(cfg, path, now=NOW + 7300, **kw)
    assert len(fetched) == 2
    assert W.run(cfg, path, now=NOW, only="nope", **kw) == 2


# ---------------------------------------------------------------- config

def _cfg(tmp_path, text):
    p = tmp_path / "deals.toml"
    p.write_text(text, encoding="utf-8")
    return W.load_config(p)


def test_load_config_validates(tmp_path):
    """Fails if any of these passes: http URL, duplicate id, keywords mode without words, interval below the hard floor."""
    ok = _cfg(tmp_path, '[[source]]\nid = "a"\nurl = "https://x.example/f"\nmatch = "all"\ninterval_min = 1\n')
    assert ok["sources"][0]["interval_min"] == W.MIN_INTERVAL_MIN
    for bad in ('[[source]]\nid = "a"\nurl = "http://x.example/f"\nmatch = "all"\n',
                '[[source]]\nid = "a"\nurl = "https://x/f"\nmatch = "all"\n[[source]]\nid = "a"\nurl = "https://x/g"\nmatch = "all"\n',
                '[[source]]\nid = "a"\nurl = "https://x/f"\nmatch = "keywords"\n',
                '[[source]]\nid = "a"\nurl = "https://x/f"\nmatch = "some"\n'):
        with pytest.raises(W.ConfigError):
            _cfg(tmp_path, bad)


def test_real_config_loads():
    """Fails if the repo's config/deals.toml is invalid (e.g. rfd lost all its words)."""
    cfg = W.load_config()
    ids = {s["id"] for s in cfg["sources"]}
    assert {"uscardforum-wanka", "rfd-hotdeals"} <= ids
    assert all(s["url"].startswith("https://") for s in cfg["sources"] if s["kind"] != "hotmail")
    assert all(s["url"].startswith("imaps://outlook.office365.com:993/") for s in cfg["sources"] if s["kind"] == "hotmail")


def test_fetch_real_rejects_cross_host_redirect(monkeypatch):
    """Fails if redirects to another host / http are not blocked (read-only, registered host only)."""
    import urllib.request as UR
    h = None

    class FakeOpener:
        def __init__(self, handler):
            nonlocal h
            h = handler

        def open(self, req, timeout):
            h.redirect_request(req, None, 302, "Found", {}, "https://evil.example/x")
            raise AssertionError("not blocked")
    monkeypatch.setattr(UR, "build_opener", lambda cls: FakeOpener(cls()))
    try:
        W.fetch_real("https://f.example/c.rss", "UA")
    except W.FeedError as e:
        assert e.kind == "http" and "evil.example" in str(e)
    else:
        raise AssertionError("cross-host redirect not blocked")


# ---------------------------------------------------------------- review fixes, part 1

def test_utf16_doctype_rejected():
    """Fails if the DOCTYPE / ENTITY check reverts to UTF-8 string search (UTF-16 entity declarations bypass it)."""
    data = '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE r [<!ENTITY a "x">]><rss><channel><item>' \
           '<title>&a;</title><guid>1</guid></item></channel></rss>'.encode("utf-16")
    with pytest.raises(W.FeedError) as e:
        W.parse_feed(data)
    assert e.value.kind == "format"


def test_retry_counts_per_item_across_changing_batches_and_survives_scroll_out():
    """Fails if retries are counted per batch (reset whenever new topics arrive -> endless retries) or retry items are lost when they leave the feed."""
    st = {"seen": ["x"]}
    rids = []
    for n in range(W.MAX_TRIES):
        feed = rss((str(200 + n), f"新帖 {n}"), *([("7", "Fido promo")] if n == 0 else []))   # 7 has left the feed from round 2
        _, push, _ = go(st, feed, push=Pusher("failed"), now=NOW + n)
        rids.append(push.calls[0][2])
        assert "Fido promo" in push.calls[0][1]                                   # retried even after leaving the feed
    assert "f-topic-7" in st["seen"] and all(p["item"]["id"] != "f-topic-7" for p in st.get("pending", []))
    assert len(set(rids)) == W.MAX_TRIES
    _, push, _ = go(st, rss(("300", "又一条")), now=NOW + 99)                     # one success settles the remaining retries
    assert "Fido" not in push.calls[0][1] and "新帖 2" in push.calls[0][1] and "pending" not in st
    assert {"f-topic-201", "f-topic-202", "f-topic-300"} <= set(st["seen"])


def test_failed_alert_retried_same_day_with_new_request_id():
    """Fails if the alert request_id is fixed per day (after one failed alert the executor replays failed and nothing goes out that day)."""
    st = {"seen": ["x"], "fails": W.ALERT_AFTER - 1}
    bad = b"<html>x</html>"
    _, _, a1 = go(st, bad, alert=Pusher("failed"))
    _, _, a2 = go(st, bad, alert=Pusher("succeeded"), now=NOW + 60)
    assert a1.calls[0][2] != a2.calls[0][2] and st["alerted"]


def test_dev_session_dry_run_uses_scratch_state(tmp_path):
    """Fails if a dev session without --real writes the real state (dry-run failures would give up unpushed items and mark them seen);
    production / --real uses the real state."""
    prod = tmp_path / "state.json"
    W.save_state(prod, {"s1": {"seen": ["a"]}})
    assert W.state_for_run(prod, real=False, dev=False) == prod
    assert W.state_for_run(prod, real=True, dev=True) == prod
    scratch = W.state_for_run(prod, real=False, dev=True)
    assert scratch != prod and W.load_state(scratch) == {"s1": {"seen": ["a"]}}
    W.save_state(scratch, {"s1": {"seen": ["a", "b"]}})
    assert W.load_state(prod) == {"s1": {"seen": ["a"]}}


# ---------------------------------------------------------------- review fixes, part 2

def body_items(body):
    return body.count("• ")


def test_overflow_beyond_max_per_push_goes_next_round_not_seen():
    """Fails if items that did not fit are marked seen (never pushed); the next round must push them."""
    st = {"seen": ["f-topic-old-id"]}
    feed = rss(*[(str(100 + i), f"帖 {i}") for i in range(W.MAX_PER_PUSH + 3)], ("old-id", "旧"))
    _, push, _ = go(st, feed)
    assert body_items(push.calls[0][1]) == W.MAX_PER_PUSH and "下一轮" in push.calls[0][1]
    later = {p["item"]["id"] for p in st["pending"]}
    assert len(later) == 3 and not (later & set(st["seen"]))
    _, push, _ = go(st, feed, now=NOW + 1)
    assert body_items(push.calls[0][1]) == 3 and "pending" not in st and later <= set(st["seen"])


def test_inflight_saved_before_push_and_treated_unknown_after_crash():
    """Fails if inflight is not persisted before pushing, or a crash after pushing makes the next round push the same batch again."""
    st = {"seen": ["x"]}
    snaps = []

    def crash(title, body, rid):
        snaps.append(json.loads(json.dumps(st)))
        raise KeyboardInterrupt                                    # process killed after pushing, before recording the result
    with pytest.raises(KeyboardInterrupt):
        W.run_source(src(), st, {"keywords": [], "exclude": []}, now=NOW, fetch=lambda u: rss(("5", "Koodo")),
                     push=crash, alert=Pusher(), log=lambda *_: None, save=lambda: snaps.append("saved"))
    assert snaps[0] == "saved"
    assert [p["item"]["title"] for p in snaps[1]["inflight"]["items"]] == ["Koodo"]
    _, push, _ = go(snaps[1], rss(("6", "Fido"), ("5", "Koodo")), now=NOW + 1)
    assert "Koodo" not in push.calls[0][1] and "Fido" in push.calls[0][1]
    assert "f-topic-5" in snaps[1]["seen"] and "inflight" not in snaps[1]


# ---------------------------------------------------------------- review fixes, part 3

def test_crash_mid_push_keeps_unlisted_pending_with_tries_on_disk(tmp_path):
    """Fails if pending is deleted before inflight is persisted (a mid-push exit loses overflow / retry items and their counts from
    disk; once they leave the feed they are never pushed), or if persisting resets retry tries (unbounded retries). Uses real run() + a
    real state file."""
    flt = {"keywords": ["Amex"], "exclude": []}
    cfg = {"user_agent": "UA", "filter": flt, "sources": [src()]}
    path = tmp_path / "state.json"
    old = {"id": "f-topic-900", "title": "Fido 待重推", "link": "https://f.example/t/topic/900",
           "categories": ["玩卡"], "published": ""}
    W.save_state(path, {"s1": {"seen": ["f-topic-x"], "pending": [{"item": old, "hits": [], "tries": 1}]}})
    fresh = [(str(100 + i), f"Amex 帖 {i}") for i in range(W.MAX_PER_PUSH + 2)]     # keyword hits sort first: 900 is pushed into the overflow

    def crash(title, body, rid):
        raise KeyboardInterrupt                                    # killed after the push went out, before the result was recorded
    kw = dict(alert=Pusher(), sleep=lambda s: None, log=lambda *_: None)
    with pytest.raises(KeyboardInterrupt):
        W.run(cfg, path, now=NOW, fetch=lambda u, ua: rss(*fresh), push=crash, **kw)
    disk = W.load_state(path)["s1"]
    shown = {f"f-topic-{100 + i}" for i in range(W.MAX_PER_PUSH)}
    assert {p["item"]["id"] for p in disk["inflight"]["items"]} == shown
    m = W.MAX_PER_PUSH
    assert {p["item"]["id"]: p["tries"] for p in disk["pending"]} == {f"f-topic-{100 + m}": 0, f"f-topic-{101 + m}": 0,
                                                                     "f-topic-900": 1}
    gone = rss(("500", "无关新帖"))                                # overflow / retry items have all left the feed
    push = Pusher("failed")
    W.run(cfg, path, now=NOW + 3600, fetch=lambda u, ua: gone, push=push, **kw)
    body = push.calls[0][1]
    assert all(t in body for t in (f"Amex 帖 {m}]", f"Amex 帖 {m + 1}]", "Fido 待重推")) and "Amex 帖 0" not in body
    disk = W.load_state(path)["s1"]
    assert shown <= set(disk["seen"]) and "inflight" not in disk                   # the crashed batch is marked seen as unknown
    assert {p["item"]["id"]: p["tries"] for p in disk["pending"]}["f-topic-900"] == 2
    W.run(cfg, path, now=NOW + 7200, fetch=lambda u, ua: gone, push=Pusher("failed"), **kw)
    disk = W.load_state(path)["s1"]
    assert "f-topic-900" in disk["seen"] and all(p["item"]["id"] != "f-topic-900" for p in disk.get("pending", []))


def test_corrupt_state_not_treated_as_first_run(tmp_path):
    """Fails if a corrupt state file is treated as a first run (baseline swallows new / retry items) or overwritten; must alert."""
    path = tmp_path / "state.json"
    path.write_text("{broken", encoding="utf-8")
    cfg = {"user_agent": "UA", "filter": {"keywords": [], "exclude": []}, "sources": [src()]}
    alerts, fetched = Pusher(), []
    rc = W.run(cfg, path, now=NOW, fetch=lambda u, ua: fetched.append(u) or rss(("1", "a")), push=Pusher(),
               alert=alerts, sleep=lambda s: None, log=lambda *_: None)
    assert rc == 1 and fetched == [] and path.read_text() == "{broken" and "状态文件" in alerts.calls[0][0]
    assert W.load_state(tmp_path / "missing.json") == {}


def test_corrupt_state_alert_retried_next_hour_with_new_request_id(tmp_path):
    """Fails if the corrupt-state alert request_id is fixed per day (after one failed the executor only replays failed)."""
    path = tmp_path / "state.json"
    path.write_text("[]", encoding="utf-8")
    cfg = {"user_agent": "UA", "filter": {"keywords": [], "exclude": []}, "sources": [src()]}
    alerts = Pusher("failed")
    for t in (NOW, NOW + 3600):
        W.run(cfg, path, now=t, fetch=lambda u, ua: rss(("1", "a")), push=Pusher(), alert=alerts,
              sleep=lambda s: None, log=lambda *_: None)
    assert len({c[2] for c in alerts.calls}) == 2


def test_fetch_real_network_errors_become_feed_error(monkeypatch):
    """Fails if network errors like 403 / timeout are not turned into FeedError(http) (round crashes, no failure count, no alert)."""
    import urllib.error
    import urllib.request as UR

    class FakeOpener:
        def open(self, req, timeout):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)
    monkeypatch.setattr(UR, "build_opener", lambda cls: FakeOpener())
    with pytest.raises(W.FeedError) as e:
        W.fetch_real("https://f.example/c.rss", "UA")
    assert e.value.kind == "http" and "403" in str(e.value)


# ---------------------------------------------------------------- heat mode

H = 3600.0


def drss(*items) -> bytes:
    """Discourse board RSS: (id, title, posts, participants, created timestamp[, board[, pinned]])."""
    from email.utils import formatdate
    body = ""
    for it in items:
        i, t, n, u, ts = it[:5]
        cat = it[5] if len(it) > 5 else "玩卡"
        pin = "Yes" if len(it) > 6 and it[6] else "No"
        body += (f"<item><title><![CDATA[{t}]]></title><category>{cat}</category>"
                 f"<description><![CDATA[<p>x</p><p><small>{n} 个帖子 - {u} 位参与者</small></p>"
                 f'<p><a href="https://f.example/t/topic/{i}">阅读完整话题</a></p>]]></description>'
                 f"<link>https://f.example/t/topic/{i}</link><pubDate>{formatdate(ts)}</pubDate>"
                 f"<discourse:topicPinned>{pin}</discourse:topicPinned>"
                 f"<guid isPermaLink=\"false\">f-topic-{i}</guid></item>")
    return (f'<?xml version="1.0" encoding="UTF-8" ?><rss version="2.0" xmlns:discourse="http://www.discourse.org/">'
            f"<channel><title>x</title>{body}</channel></rss>").encode()


def hsrc(**kw):
    return src(**{"kind": "discourse_heat", "extra_urls": [], "categories": [],
                  "heat": {"window_hours": 6, "min_new_posts": 20, "min_new_participants": 15}, **kw})


def hgo(st, feed, *, now, source=None, push=None, flt=None):
    logs = []
    push = push or Pusher()
    fetch = feed if callable(feed) else (lambda u: feed)
    rc = W.run_source(source or hsrc(), st, flt or {"keywords": [], "exclude": []}, now=now, fetch=fetch,
                      push=push, alert=Pusher(), log=logs.append)
    return rc, push, logs


def test_parse_discourse_counts_and_pinned():
    """Fails if "N 个帖子 - M 位参与者" / English "posts - participants" / thousands separators in description are not parsed, or pinned is missed."""
    items = W.parse_feed(drss(("1", "a", 73, 53, NOW), ("2", "b", 1, 1, NOW, "信用卡", True)))
    assert (items[0]["posts"], items[0]["participants"], items[0]["pinned"]) == (73, 53, False)
    assert items[1]["pinned"] and items[1]["categories"] == ["信用卡"]
    en = drss(("3", "c", 5, 2, NOW)).replace("个帖子".encode(), b"posts").replace("位参与者".encode(), b"participants")
    assert W.parse_feed(en)[0]["posts"] == 5
    big = drss(("4", "d", 4164, 790, NOW)).replace(b"4164", b"4,164")
    assert W.parse_feed(big)[0]["posts"] == 4164
    assert W.parse_feed(rss(("5", "e")))[0]["posts"] is None                      # plain RSS: no reply counts


def test_parse_counts_only_last_small_not_body_text():
    """Fails if stats quoted inside the OP body ("N 个帖子 - M 位参与者" as bare text or in the body's own <small>) are used: taking the
    first match (old COUNTS_RE.search) reads the body's numbers, and not requiring <small> reads bare text."""
    body = ("<p>上次那帖 120 个帖子 - 80 位参与者,这次呢</p>"
            "<blockquote><p><small>999 个帖子 - 500 位参与者</small></p></blockquote>")
    got = W.parse_feed(drss(("1", "a", 4, 3, NOW)).replace(b"<p>x</p>", body.encode()))[0]
    assert (got["posts"], got["participants"]) == (4, 3)
    mid = '<p><small>120 个帖子 - 80 位参与者</small></p><p><a href="https://f.example/t/topic/1">本帖</a></p><p>后文</p>'
    got = W.parse_feed(drss(("1", "a", 4, 3, NOW)).replace(b"<p>x</p>", mid.encode()))[0]
    assert (got["posts"], got["participants"]) == (4, 3)                         # "stats + topic link" mid-body: fails without the \Z anchor
    en = drss(("2", "b", 1, 1, NOW)).replace("个帖子".encode(), b"post").replace("位参与者".encode(), b"participant")
    got = W.parse_feed(en.replace(b"<p>x</p>", b"<p><small>3,210 posts - 77 participants</small></p>"))[0]
    assert (got["posts"], got["participants"]) == (1, 1)                         # English singular is accepted; body <small> does not override
    # stats missing at the end: none of these body texts count as reply numbers - bare text (fails without requiring <small>),
    # tags written as text (fails with an extra unescape), extra words before / after inside <small> (fails unless the whole paragraph is
    # the stats), a full <small> stats paragraph mid-body (fails if the last match is taken without the end anchor)
    for i, b in enumerate(["<p>那帖 120 个帖子 - 80 位参与者</p>",
                           "<p>&lt;small&gt;120 个帖子 - 80 位参与者&lt;/small&gt;</p>",
                           "<p><small>那帖 120 个帖子 - 80 位参与者</small></p>",
                           "<p><small>120 个帖子 - 80 位参与者,好热</small></p>",
                           "<blockquote><p><small>120 个帖子 - 80 位参与者</small></p></blockquote><p>楼主:冲</p>",
                           # text before <small> in the last body paragraph (fails unless <small> owns the whole <p>)
                           "<p>引用旧帖:<small>120 个帖子 - 80 位参与者</small></p>"], start=3):
        real = "<p><small>9 个帖子 - 9 位参与者</small></p>".encode()           # paragraph removed: the last body paragraph sits right before the read-more link
        only_body = drss((str(i), "c", 9, 9, NOW)).replace(b"<p>x</p>", b.encode()).replace(real, b"")
        assert real not in only_body and W.parse_feed(only_body)[0]["posts"] is None, b
    # the template drops both the stats and the read-more link, and the body ends with a stats paragraph + link: a link to another
    # topic (fails without checking href), body ending in stats alone (fails without requiring this topic's link); own link + stats ok
    for i, (tail, want) in enumerate([('<p><a href="https://f.example/t/topic/77">那帖</a></p>', None),
                                      # data-href is this topic, real href another (fails if data-href is taken as href)
                                      ('<p><a data-href="https://f.example/t/topic/{i}" href="https://f.example/t/topic/77">那帖</a></p>', None),
                                      ("", None),
                                      ('<p><a href="https://f.example/t/topic/{i}">阅读完整话题</a></p>', 120)], start=20):
        tail = tail.replace("{i}", str(i))
        data = drss((str(i), "c", 9, 9, NOW)).replace(
            f'<p><small>9 个帖子 - 9 位参与者</small></p><p><a href="https://f.example/t/topic/{i}">阅读完整话题</a></p>'.encode(),
            ("<p>楼主:</p><p><small>120 个帖子 - 80 位参与者</small></p>" + tail).encode())
        assert b"9 \xe4\xb8\xaa" not in data and W.parse_feed(data)[0]["posts"] == want, tail


def test_parse_counts_unclosed_small_fragments_linear():
    """Fails if long runs of unclosed "<p" / "<small" in the body (e.g. an HTML comment) make [^>]* inside <p> scan to the same > from
    every start - 20k runs take seconds (quadratic, stalls the patrol); the real stats must still be recognised."""
    import time
    link = "https://f.example/t/topic/1"
    desc = ("<!-- " + "<p <small " * 20_000 + f'--><p><small>4 个帖子 - 3 位参与者</small></p><p><a href="{link}">阅读完整话题</a></p>')
    t = time.perf_counter()
    assert W._counts(desc, link) == (4, 3)
    assert time.perf_counter() - t < 1.0


def test_heat_body_quoting_counts_not_pushed():
    """Fails if a topic created inside the window quotes a big topic's "999 个帖子 - 500 位参与者" (with its <small>) and the first
    (body) match is used, mis-judging it as heating."""
    body = "<blockquote><p><small>999 个帖子 - 500 位参与者</small></p></blockquote>".encode()
    st = {}
    hgo(st, drss(("1", "引用大帖的新帖", 2, 2, NOW - H)).replace(b"<p>x</p>", body), now=NOW)
    rc, push, _ = hgo(st, drss(("1", "引用大帖的新帖", 3, 3, NOW - H)).replace(b"<p>x</p>", body), now=NOW + H)
    assert rc == 0 and not push.calls


def test_heat_first_run_baseline_then_young_hot_topic_pushed_once():
    """Fails if any of: the first run pushes (no baseline after a mode switch would push a batch of old topics), a hot topic created in
    the window is not counted from its creation, the same topic is pushed twice, an ordinary new topic (few replies) is pushed."""
    st = {"seen": ["old"], "pending": [{"item": {"id": "x"}}]}
    rc, push, _ = hgo(st, drss(("1", "热帖", 40, 30, NOW - 3 * H), ("2", "普通新帖", 2, 2, NOW - H)), now=NOW)
    assert rc == 0 and not push.calls and "seen" not in st and "pending" not in st      # legacy new-topic state cleared
    feed = drss(("1", "热帖", 45, 31, NOW - 3 * H), ("2", "普通新帖", 3, 3, NOW - H), ("3", "又一个新帖", 1, 1, NOW))
    rc, push, logs = hgo(st, feed, now=NOW + H)
    assert rc == 0 and len(push.calls) == 1
    title, body, rid = push.calls[0]
    assert "1 帖正在升温" in title and "热帖" in body and "+44 帖" in body and "普通新帖" not in body
    assert rid.startswith("deals-s1-heat-")
    assert any("skip +2 posts" in line for line in logs)
    _, push, logs = hgo(st, drss(("1", "热帖", 90, 50, NOW - 3 * H)), now=NOW + 2 * H)
    assert not push.calls and any(line.startswith("[s1] already pushed") for line in logs)


def test_heat_old_topic_needs_snapshot_before_window():
    """Fails if a topic created before the window with many posts at first sight (cumulative, not a delta) is pushed, or is not pushed once it grows enough in the window."""
    st = {}
    hgo(st, drss(("9", "老帖", 10, 5, NOW)), now=NOW)                               # baseline round (another topic)
    old = NOW - 30 * H
    _, push, _ = hgo(st, drss(("1", "老帖翻红", 500, 200, old)), now=NOW + H)
    assert not push.calls                                                          # only one snapshot: delta 0
    _, push, _ = hgo(st, drss(("1", "老帖翻红", 510, 205, old)), now=NOW + 4 * H)
    assert not push.calls                                                          # +10 posts / +5 people since observed
    _, push, _ = hgo(st, drss(("1", "老帖翻红", 531, 206, old)), now=NOW + 7.5 * H)
    assert len(push.calls) == 1 and "+29 帖" in push.calls[0][1]                   # baseline = interpolated at the start (1.5H) ~ 502


def test_heat_stale_snapshot_not_used_as_base():
    """Fails if a topic that left the feed for hours and returned uses a snapshot long before the window start as baseline (counting growth outside the window)."""
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    old = NOW - 48 * H
    hgo(st, drss(("1", "回来的老帖", 500, 100, old)), now=NOW + H)
    _, push, _ = hgo(st, drss(("1", "回来的老帖", 530, 120, old)), now=NOW + 11 * H)     # start 5H interpolated 512: +18
    assert not push.calls
    _, push, _ = hgo(st, drss(("1", "回来的老帖", 551, 121, old)), now=NOW + 13 * H)    # start 7H interpolated 518: +33
    assert len(push.calls) == 1 and "+33 帖" in push.calls[0][1]


def test_heat_participants_threshold_and_window_base():
    """Fails if the participant threshold is ignored, or the baseline uses a snapshot after the window start (underestimate) / a too-old one (overestimate)."""
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    old = NOW - 48 * H
    hgo(st, drss(("1", "人多帖少", 100, 40, old)), now=NOW + H)
    hgo(st, drss(("1", "人多帖少", 100, 50, old)), now=NOW + 1.5 * H)
    _, push, _ = hgo(st, drss(("1", "人多帖少", 110, 64, old)), now=NOW + 8 * H)
    assert not push.calls                                                          # baseline = the 1.5H snapshot (50 people): +14
    _, push, _ = hgo(st, drss(("1", "人多帖少", 110, 68, old)), now=NOW + 8.5 * H)     # start 2.5H interpolated 52 people
    assert len(push.calls) == 1 and "+16 人" in push.calls[0][1]


def test_heat_extra_feeds_filtered_by_category_and_failure_tolerated():
    """Fails if other boards from site-wide hot / top are pushed, an unreachable extra feed counts as a site failure, or pinned topics are pushed."""
    s = hsrc(extra_urls=["https://f.example/hot.rss"], categories=["玩卡", "信用卡"])
    young = NOW - H

    def feeds(n):
        def fetch(u):
            if u.endswith("hot.rss"):
                return drss(("7", "信用卡热帖", n, n, young, "信用卡"), ("8", "股市热帖", n, n, young, "股市投资"),
                            ("6", "置顶", n, n, young, "玩卡", True))
            return drss(("1", "版面帖", 2, 2, young))
        return fetch
    st = {}
    hgo(st, feeds(5), now=NOW, source=s)
    _, push, _ = hgo(st, feeds(60), now=NOW + 0.5 * H, source=s)
    body = push.calls[0][1]
    assert "信用卡热帖" in body and "股市热帖" not in body and "置顶" not in body

    def broken(u):
        if u.endswith("hot.rss"):
            raise W.FeedError("403", "http")
        return drss(("1", "版面帖", 2, 2, young))
    rc, _, logs = hgo(st, broken, now=NOW + H, source=s)
    assert rc == 0 and st["fails"] == 0 and any("extra feed" in line for line in logs)


def test_heat_feed_without_counts_is_format_failure():
    """Fails if a board feed without reply counts (Discourse redesign) or a renamed board (no category match) runs silently, never pushing and never alerting."""
    st = {}
    rc, _, _ = hgo(st, rss(("1", "a")), now=NOW)
    assert rc == 1 and st["fails"] == 1
    renamed = hsrc(categories=["玩卡"])
    rc, _, _ = hgo(st, drss(("1", "a", 5, 5, NOW, "卡")), now=NOW, source=renamed)
    assert rc == 1 and st["fails"] == 2
    rc, _, _ = hgo(st, drss(("1", "a", 5, 5, NOW, "玩卡")), now=NOW, source=renamed)
    assert rc == 0 and st["fails"] == 0


def test_heat_push_failed_retries_unknown_not_repushed_inflight_crash():
    """Fails if any of: failed marked as pushed (missed), retry with the same request_id (executor replays), pushing beyond MAX_TRIES,
    re-pushing unknown, re-pushing after a crash between push and recording the result."""
    young = NOW - H
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    rids = []
    for k in range(W.MAX_TRIES):
        _, push, _ = hgo(st, drss(("1", "热", 30 + k, 9, young)), now=NOW + (k + 1) * 60, push=Pusher("failed"))
        rids.append(push.calls[0][2])
    assert len(set(rids)) == W.MAX_TRIES and "f-topic-1" in st["heat"]["heated"]
    _, push, _ = hgo(st, drss(("1", "热", 40, 9, young)), now=NOW + H)
    assert not push.calls
    _, push, _ = hgo(st, drss(("2", "热2", 30, 9, young)), now=NOW + H, push=Pusher("unknown"))
    _, push, _ = hgo(st, drss(("2", "热2", 35, 9, young)), now=NOW + 2 * H)
    assert not push.calls
    saved = {}

    def crash(title, body, rid):
        saved.update(json.loads(json.dumps(st)))
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        W.run_source(hsrc(), st, {"keywords": [], "exclude": []}, now=NOW + 3 * H,
                     fetch=lambda u: drss(("3", "热3", 30, 9, NOW + 2 * H)), push=crash, alert=Pusher(),
                     log=lambda *_: None, save=lambda: None)
    assert [p["item"]["title"] for p in saved["heat"]["inflight"]["items"]] == ["热3"]
    st2 = saved
    _, push, _ = hgo(st2, drss(("3", "热3", 60, 20, NOW + 2 * H)), now=NOW + 4 * H)
    assert not push.calls and "f-topic-3" in st2["heat"]["heated"]


def test_heat_config_validation(tmp_path):
    """Fails if heat thresholds missing / non-integer, cross-host extra_urls, or extra_urls without categories can be registered;
    also locks that the repo's 玩卡 (card play) board uses heat mode and RFD does not push."""
    base = ('[[source]]\nid = "a"\nkind = "discourse_heat"\nurl = "https://f.example/c/12.rss"\n')
    good = base + 'categories = ["玩卡"]\n[source.heat]\nwindow_hours = 6\nmin_new_posts = 20\nmin_new_participants = 15\n'
    cfg = _cfg(tmp_path, good)
    assert cfg["sources"][0]["heat"]["min_new_posts"] == 20 and cfg["sources"][0]["match"] == "all"
    for bad in (base + '[source.heat]\nwindow_hours = 6\nmin_new_posts = 20\n',
                base + '[source.heat]\nwindow_hours = 6\nmin_new_posts = "20"\nmin_new_participants = 15\n',
                good.replace('categories', 'extra_urls = ["https://evil.example/hot.rss"]\ncategories'),
                good.replace('categories = ["玩卡"]\n', 'extra_urls = ["https://f.example/hot.rss"]\n'),
                good.replace('categories', 'match = "keywords"\nkeywords = ["Chase"]\ncategories')):
        with pytest.raises(W.ConfigError):
            _cfg(tmp_path, bad)
    real = {s["id"]: s for s in W.load_config()["sources"]}
    assert real["uscardforum-wanka"]["kind"] == "discourse_heat" and real["uscardforum-wanka"]["enabled"]
    assert not real["rfd-hotdeals"]["enabled"]
    assert [s["id"] for s in W.load_config()["sources"] if s["enabled"]] == ["uscardforum-wanka"]


# ---------------------------------------------------------------- heat-mode pending queue

def test_heat_failed_topic_repushed_after_scroll_out_or_cooling_until_max_tries():
    """Fails if heated topics whose push failed only record tries without storing content in heat.pending (never pushed once they leave
    the feed / drop below threshold), retries are not counted per topic (endless), a given-up topic is pushed again, or a topic still in
    this round's feed is not refreshed with this round's title / post count."""
    young = NOW - H
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)                                   # baseline round
    rc, push, _ = hgo(st, drss(("1", "热帖", 30, 9, young)), now=NOW + 60, push=Pusher("failed"))
    assert rc == 1 and "热帖" in push.calls[0][1]
    pend = {p["item"]["id"]: p for p in st["heat"]["pending"]}
    assert pend["f-topic-1"]["tries"] == 1 and pend["f-topic-1"]["item"]["title"] == "热帖"
    rc, push, _ = hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW + 2 * 60, push=Pusher("failed"))    # left the feed
    assert rc == 1 and "热帖" in push.calls[0][1] and "+29 帖" in push.calls[0][1]
    assert push.calls[0][0].endswith("补推 1 帖之前升温的")                            # title must not say "heating up now"
    assert st["heat"]["pending"][0]["tries"] == 2
    # still in the feed but cooled after the window: still pushed, with this round's title / post count
    rc, push, _ = hgo(st, drss(("1", "热帖改名", 31, 9, young)), now=NOW + 8 * H, push=Pusher("failed"))
    assert rc == 1 and "热帖改名" in push.calls[0][1] and "共 31 帖" in push.calls[0][1]
    assert "f-topic-1" in st["heat"]["heated"] and not st["heat"].get("pending")      # given up after MAX_TRIES
    _, push, _ = hgo(st, drss(("1", "热帖改名", 80, 40, young)), now=NOW + 9 * H)
    assert not push.calls


def test_heat_overflow_beyond_max_per_push_pushed_next_round_even_if_gone():
    """Fails if heated topics beyond MAX_PER_PUSH are not stored in heat.pending (lost once they leave the feed), overflow consumes retry
    tries, the push does not say how many more, or pending topics that left the feed present an old delta as "last N hours" (without
    when it was judged)."""
    young = NOW - H
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    many = [(str(100 + i), f"热帖 {i}", 100 - i, 9, young) for i in range(W.MAX_PER_PUSH + 2)]
    _, push, _ = hgo(st, drss(*many), now=NOW + 60)
    body = push.calls[0][1]
    m = W.MAX_PER_PUSH
    assert body_items(body) == m and "另有 2 帖" in body
    assert {p["item"]["id"]: p["tries"] for p in st["heat"]["pending"]} == {f"f-topic-{100 + m}": 0, f"f-topic-{101 + m}": 0}
    newer = drss(("200", "更热的新帖", 500, 9, young))                             # the two overflow topics leave the feed
    _, push, _ = hgo(st, newer, now=NOW + 2 * 60)
    body = push.calls[0][1]
    assert all(t in body for t in (f"热帖 {m}]", f"热帖 {m + 1}]", "更热的新帖")) and "热帖 0" not in body
    stale = W.datetime.fromtimestamp(NOW + 60, W.TZ).strftime("%m-%d %H:%M")         # time of the round that judged it hot
    assert f"[热帖 {m}](https://f.example/t/topic/{100 + m})({stale} 判升温时近 6 小时 +{99 - m} 帖" in body
    assert "[更热的新帖](https://f.example/t/topic/200)(近 6 小时 +499 帖" in body
    assert push.calls[0][0].endswith("3 帖正在升温(含补推 2 帖)")
    assert not st["heat"].get("pending") and {f"f-topic-{100 + m}", f"f-topic-{101 + m}", "f-topic-200"} <= set(st["heat"]["heated"])


def test_heat_crash_mid_push_keeps_overflow_pending_on_disk(tmp_path):
    """Fails if heated topics that did not fit (with tries) are not on disk when the push is killed midway (lost once they leave the
    feed); also locks that the crashed batch is marked pushed as unknown next round and pending unknown ones enter heated. Real run() +
    real state file."""
    cfg = {"user_agent": "UA", "filter": {"keywords": [], "exclude": []}, "sources": [hsrc()]}
    path = tmp_path / "state.json"
    young = NOW - H
    kw = dict(alert=Pusher(), sleep=lambda s: None, log=lambda *_: None)
    W.run(cfg, path, now=NOW, fetch=lambda u, ua: drss(("9", "x", 1, 1, NOW)), push=Pusher(), **kw)
    many = [(str(100 + i), f"热帖 {i}", 100 - i, 9, young) for i in range(W.MAX_PER_PUSH + 1)]
    W.run(cfg, path, now=NOW + 3600, fetch=lambda u, ua: drss(("1", "失败帖", 30, 9, young)), push=Pusher("failed"), **kw)

    def crash(title, body, rid):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        W.run(cfg, path, now=NOW + 7200, fetch=lambda u, ua: drss(*many), push=crash, **kw)
    disk = W.load_state(path)["s1"]["heat"]
    m = W.MAX_PER_PUSH
    shown = {f"f-topic-{100 + i}" for i in range(m - 1)} | {"f-topic-1"}
    assert {p["item"]["id"] for p in disk["inflight"]["items"]} == shown
    over = {f"f-topic-{99 + m}", f"f-topic-{100 + m}"}
    assert {p["item"]["id"]: p["tries"] for p in disk["pending"]} == dict.fromkeys(over, 0)
    push = Pusher("unknown")
    W.run(cfg, path, now=NOW + 3 * 3600, fetch=lambda u, ua: drss(("9", "x", 1, 1, NOW)), push=push, **kw)
    body = push.calls[0][1]
    assert f"热帖 {m - 1}]" in body and f"热帖 {m}]" in body and "热帖 0" not in body and "失败帖" not in body
    disk = W.load_state(path)["s1"]["heat"]
    assert shown | over <= set(disk["heated"]) and not disk.get("pending")
    assert "inflight" not in disk


def test_heat_legacy_tries_merged_then_dropped():
    """Fails if legacy heat.tries (counts only) are not merged into topics still hot this round (reset = extra pushes) or used counts are not removed."""
    young = NOW - H
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    st["heat"]["tries"] = {"f-topic-1": W.MAX_TRIES - 1, "f-topic-gone": 1}
    rc, push, _ = hgo(st, drss(("1", "热帖", 30, 9, young)), now=NOW + 60, push=Pusher("failed"))
    assert rc == 1 and len(push.calls) == 1
    assert st["heat"]["tries"] == {"f-topic-gone": 1} and "f-topic-1" in st["heat"]["heated"] and not st["heat"].get("pending")


# ---------------------------------------------------------------- pending queue review fixes, part 1

def test_heat_pending_not_starved_by_starred_fresh_topics():
    """Fails if selection prioritises keyword hits (with MAX_PER_PUSH fresh ⭐ topics every round, non-hit pending topics starve);
    within one push ⭐ still sorts first."""
    young = NOW - H
    flt = {"keywords": ["Amex"], "exclude": []}
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, flt=flt)
    many = [(str(100 + i), f"普通帖 {i}", 100 - i, 9, young) for i in range(W.MAX_PER_PUSH + 1)]
    hgo(st, drss(*many), now=NOW + 60, flt=flt)
    m = W.MAX_PER_PUSH
    assert [p["item"]["id"] for p in st["heat"]["pending"]] == [f"f-topic-{100 + m}"]
    stars = [(str(300 + i), f"Amex 帖 {i}", 50, 9, young) for i in range(m)]
    _, push, _ = hgo(st, drss(*stars), now=NOW + 120, flt=flt)
    body = push.calls[0][1]
    assert f"普通帖 {m}]" in body and body_items(body) == m and "另有 1 帖" in body
    assert body.index("Amex 帖 0") < body.index(f"普通帖 {m}]")
    assert [p["item"]["id"] for p in st["heat"]["pending"]] == [f"f-topic-{299 + m}"]


def test_heat_pending_rechecked_against_exclude_pinned_and_categories():
    """Fails if pending topics are not re-checked against the current exclude before pushing (renamed to an excluded title still pushed),
    or are pushed after being pinned / moved out of watched boards this round; topics that merely left the feed are still pushed."""
    young = NOW - H
    s = hsrc(categories=["玩卡"])
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, source=s)
    feed = drss(("1", "热1", 30, 9, young), ("2", "热2", 30, 9, young), ("3", "热3", 30, 9, young), ("4", "热4", 30, 9, young))
    hgo(st, feed, now=NOW + 60, source=s, push=Pusher("failed"))
    assert len(st["heat"]["pending"]) == 4
    nxt = drss(("1", "热1 已结束 dead", 31, 9, young), ("2", "热2", 31, 9, young, "玩卡", True),
               ("3", "热3", 31, 9, young, "股市投资"), ("9", "x", 1, 1, NOW))
    _, push, logs = hgo(st, nxt, now=NOW + 120, source=s, flt={"keywords": [], "exclude": ["dead"]})
    body = push.calls[0][1]
    assert "热4" in body and not any(t in body for t in ("热1", "热2", "热3"))
    assert sum("; dropped" in line for line in logs) == 3 and not st["heat"].get("pending")


def test_heat_pending_pushed_even_when_main_feed_fails():
    """Fails if an unreachable / unparseable main feed returns early and stalls pending topics (content is stored); the round still counts as failed."""
    young = NOW - H
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    hgo(st, drss(("1", "热帖", 30, 9, young)), now=NOW + 60, push=Pusher("failed"))

    def down(u):
        raise W.FeedError("403", "http")
    rc, push, _ = hgo(st, down, now=NOW + 120)
    assert rc == 1 and st["fails"] == 1 and "热帖" in push.calls[0][1]
    assert not st["heat"].get("pending") and "f-topic-1" in st["heat"]["heated"]


@pytest.mark.parametrize("bad_feed", ["main", "extra"])
@pytest.mark.parametrize("encoding", ["x-unknown-xml", "shift_jis", "undefined"])
def test_heat_bad_xml_encoding_keeps_pending_repush(bad_feed, encoding):
    """Fails if an encoding error in the main feed, or in extra feeds while the main feed is down, aborts this round's catch-up push."""
    extra_url = "https://f.example/hot.rss"
    source = hsrc(extra_urls=[extra_url])
    baseline = drss(("9", "基线帖", 1, 1, NOW))
    st = {}
    hgo(st, baseline, now=NOW, source=source)
    hgo(st, drss(("1", "待补推帖", 30, 9, NOW - H)), now=NOW + 60, source=source, push=Pusher("failed"))

    bad_xml = baseline.replace(b'encoding="UTF-8"', f'encoding="{encoding}"'.encode())

    def fetch(url):
        if url == extra_url:
            return bad_xml if bad_feed == "extra" else baseline
        if bad_feed == "main":
            return bad_xml
        raise W.FeedError("403", "http")

    rc, push, logs = hgo(st, fetch, now=NOW + 120, source=source)
    failure = "fetch / parse failed (round 1 in a row, format)" if bad_feed == "main" else "not fetched this round (format)"
    assert rc == 1 and st["fails"] == 1 and any(failure in line for line in logs)
    assert len(push.calls) == 1 and "待补推帖" in push.calls[0][1]
    assert not st["heat"].get("pending") and "f-topic-1" in st["heat"]["heated"]


def test_heat_legacy_tries_kept_for_topics_not_picked_this_round():
    """Fails if the first round after an upgrade wipes legacy heat.tries (topics heating later restart from zero, exceeding MAX_TRIES);
    counts for topics absent from this round's feed are kept too (expired snapshots do not mean it won't heat again)."""
    young = NOW - H
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    hgo(st, drss(("2", "温帖", 5, 3, young)), now=NOW + 60)
    st["heat"]["tries"] = {"f-topic-2": W.MAX_TRIES - 1, "f-topic-gone": 1}
    hgo(st, drss(("2", "温帖", 6, 3, young)), now=NOW + 120)
    assert st["heat"]["tries"] == {"f-topic-2": W.MAX_TRIES - 1, "f-topic-gone": 1}
    rc, push, _ = hgo(st, drss(("2", "温帖", 40, 9, young)), now=NOW + 180, push=Pusher("failed"))
    assert rc == 1 and len(push.calls) == 1 and "f-topic-2" in st["heat"]["heated"]
    assert st["heat"]["tries"] == {"f-topic-gone": 1}


def test_heat_pending_bad_entries_do_not_crash_round():
    """Fails if one bad pending entry (numeric categories / non-integer posts / non-numeric dp) crashes every round with TypeError."""
    young = NOW - H
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    st["heat"]["pending"] = [
        {"item": {"id": "f-topic-7", "title": "坏版面", "link": "https://f.example/t/7", "categories": 5, "posts": "x"},
         "dp": 25, "du": 3, "at": NOW, "w": 6, "tries": 0},
        {"item": {"id": "f-topic-8", "title": "坏增量"}, "dp": "abc"},
        "junk", {"item": "junk"}]
    rc, push, _ = hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW + 60)
    assert rc == 0 and "坏版面" in push.calls[0][1] and "坏增量" not in push.calls[0][1]


def test_heat_pending_still_hot_uses_this_rounds_delta():
    """Fails if a pending topic still in the feed and hot this round keeps its old delta (or is labelled with the earlier judgement time)."""
    young = NOW - H
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    hgo(st, drss(("1", "热帖", 30, 9, young)), now=NOW + 60, push=Pusher("failed"))
    _, push, _ = hgo(st, drss(("1", "热帖", 60, 20, young)), now=NOW + 120)
    body = push.calls[0][1]
    assert "[热帖](https://f.example/t/topic/1)(近 6 小时 +59 帖 / +19 人,共 60 帖)" in body


# ---------------------------------------------------------------- pending queue review fixes, part 2

def strip_counts(data: bytes, *ids) -> bytes:
    """Strip "N 个帖子 - M 位参与者" from these topics' descriptions (no reply counts parseable this round)."""
    import re
    txt = data.decode()
    for i in ids:
        txt = re.sub(rf"(<item>(?:(?!</item>).)*?)<small>\d+ 个帖子 - \d+ 位参与者</small>((?:(?!</item>).)*?f-topic-{i}</guid>)",
                     r"\1\2", txt, flags=re.S)
    return txt.encode()


def test_heat_pending_kept_when_only_counts_missing_this_round():
    """Fails if a pending topic in the feed, right board, not pinned, but without a parseable reply count is dropped as pinned / moved."""
    young = NOW - H
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    hgo(st, drss(("1", "热帖", 30, 9, young)), now=NOW + 60, push=Pusher("failed"))
    feed = strip_counts(drss(("1", "热帖新标题", 30, 9, young), ("9", "x", 1, 1, NOW)), "1")
    assert W.parse_feed(feed)[0]["posts"] is None
    _, push, _ = hgo(st, feed, now=NOW + 120)
    assert "热帖新标题" in push.calls[0][1] and "共 30 帖" in push.calls[0][1] and "f-topic-1" in st["heat"]["heated"]


def test_heat_pending_rechecked_on_format_failure_path():
    """Fails if, in the fallback branch (main feed without any reply counts), pending topics are not checked against this round's visible
    pinned flags / new titles (pushed with old content); pending topics absent from the feed are still pushed and the round counts as failed."""
    young = NOW - H
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    hgo(st, drss(("1", "热1", 30, 9, young), ("2", "热2", 30, 9, young), ("3", "热3", 30, 9, young)),
        now=NOW + 60, push=Pusher("failed"))
    bad = strip_counts(drss(("1", "热1", 31, 9, young, "玩卡", True), ("2", "热2 dead", 31, 9, young)), "1", "2")
    rc, push, logs = hgo(st, bad, now=NOW + 120, flt={"keywords": [], "exclude": ["dead"]})
    assert rc == 1 and st["fails"] == 1
    body = push.calls[0][1]
    assert "热3" in body and "热1" not in body and "热2" not in body
    assert sum("; dropped" in line for line in logs) == 2


def test_heat_pinned_in_any_feed_not_pushed():
    """Fails if a topic pinned in the main feed but unmarked in site-wide hot is judged heating / pushed from pending."""
    s = hsrc(extra_urls=["https://f.example/hot.rss"], categories=["玩卡"])
    young = NOW - H
    st = {}
    hgo(st, lambda u: drss(("9", "x", 1, 1, NOW)), now=NOW, source=s)
    hgo(st, lambda u: drss(("1", "热帖", 30, 9, young)) if not u.endswith("hot.rss") else drss(("9", "x", 1, 1, NOW)),
        now=NOW + 60, source=s, push=Pusher("failed"))

    def fetch(u):
        if u.endswith("hot.rss"):
            return drss(("1", "热帖", 90, 40, young), ("5", "新置顶", 90, 40, young))
        return drss(("1", "热帖", 90, 40, young, "玩卡", True), ("5", "新置顶", 90, 40, young, "玩卡", True),
                    ("9", "x", 1, 1, NOW))
    _, push, _ = hgo(st, fetch, now=NOW + 120, source=s)
    assert not push.calls and not st["heat"].get("pending")


def test_heat_pending_out_of_feed_rechecked_against_current_categories():
    """Fails if, after categories shrink, pending topics that left the feed are not checked by their stored board (unwatched boards still pushed)."""
    young = NOW - H
    wide, narrow = hsrc(categories=["玩卡", "信用卡"]), hsrc(categories=["玩卡"])
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, source=wide)
    hgo(st, drss(("1", "信用卡热帖", 30, 9, young, "信用卡"), ("2", "玩卡热帖", 30, 9, young)),
        now=NOW + 60, source=wide, push=Pusher("failed"))
    _, push, logs = hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW + 120, source=narrow)
    body = push.calls[0][1]
    assert "玩卡热帖" in body and "信用卡热帖" not in body and any("categories changed" in line for line in logs)


def test_heat_dropped_pending_keeps_tries_when_it_comes_back():
    """Fails if a temporarily pinned pending topic loses its tries when dropped (restarting from zero after unpinning; more than MAX_TRIES failures)."""
    young = NOW - H
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    for k in range(W.MAX_TRIES - 1):
        hgo(st, drss(("1", "热帖", 30 + k, 9, young)), now=NOW + 60 * (k + 1), push=Pusher("failed"))
    assert st["heat"]["pending"][0]["tries"] == W.MAX_TRIES - 1
    hgo(st, drss(("1", "热帖", 40, 9, young, "玩卡", True), ("9", "x", 1, 1, NOW)), now=NOW + 600)
    assert not st["heat"].get("pending") and st["heat"]["tries"] == {"f-topic-1": W.MAX_TRIES - 1}
    rc, push, _ = hgo(st, drss(("1", "热帖", 50, 12, young)), now=NOW + 700, push=Pusher("failed"))
    assert rc == 1 and len(push.calls) == 1
    assert "f-topic-1" in st["heat"]["heated"] and not st["heat"].get("pending") and "tries" not in st["heat"]


def test_heat_pending_absurd_numbers_do_not_crash_round():
    """Fails if an out-of-range judgement timestamp or an Infinity delta (valid JSON) in a pending entry crashes every round on formatting / rounding."""
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    st["heat"]["pending"] = [
        {"item": {"id": "f-topic-7", "title": "怪时间", "link": "l", "categories": ["玩卡"], "posts": 3},
         "dp": 25, "du": 3, "at": 1e20, "w": 6, "tries": 0},
        {"item": {"id": "f-topic-8", "title": "怪增量", "link": "l", "categories": ["玩卡"]}, "dp": float("inf")}]
    rc, push, _ = hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW + 60)
    assert rc == 0 and "怪时间](https://f.example/c/l)(早前 判升温时" in push.calls[0][1] and "怪增量" not in push.calls[0][1]
    assert W._heat_when(1e20, NOW) == "早前 判升温时"


# ---------------------------------------------------------------- pending queue review fixes, part 3

def test_heat_format_failure_path_reads_extra_feeds_before_repush():
    """Fails if, with the main feed down, catch-up pushes skip the extra feeds (a topic pinned in site-wide hot is not blocked); if extra feeds fail too, still push."""
    s = hsrc(extra_urls=["https://f.example/hot.rss"], categories=["玩卡"])
    young = NOW - H
    st = {}
    hgo(st, lambda u: drss(("9", "x", 1, 1, NOW)), now=NOW, source=s)
    hgo(st, lambda u: drss(("1", "热1", 30, 9, young), ("2", "热2", 30, 9, young)) if not u.endswith("hot.rss")
        else drss(("9", "x", 1, 1, NOW)), now=NOW + 60, source=s, push=Pusher("failed"))

    def fetch(u):
        if u.endswith("hot.rss"):
            return drss(("1", "热1", 90, 40, young, "玩卡", True))
        raise W.FeedError("403", "http")
    rc, push, _ = hgo(st, fetch, now=NOW + 120, source=s)
    assert rc == 1 and "热2" in push.calls[0][1] and "热1" not in push.calls[0][1]


def test_heat_recheck_exclude_sees_main_feed_title_without_counts():
    """Fails if a pending topic renamed to an excluded title in the main feed (no reply count this round) is overridden by the old title from an extra feed, bypassing exclude."""
    s = hsrc(extra_urls=["https://f.example/hot.rss"], categories=["玩卡"])
    young = NOW - H
    st = {}
    hgo(st, lambda u: drss(("9", "x", 1, 1, NOW)), now=NOW, source=s)
    hgo(st, lambda u: drss(("1", "热1", 30, 9, young)) if not u.endswith("hot.rss") else drss(("9", "x", 1, 1, NOW)),
        now=NOW + 60, source=s, push=Pusher("failed"))

    def fetch(u):
        if u.endswith("hot.rss"):
            return drss(("1", "热1", 90, 40, young))
        return strip_counts(drss(("1", "热1 dead", 90, 40, young), ("9", "x", 1, 1, NOW)), "1")
    _, push, logs = hgo(st, fetch, now=NOW + 120, source=s, flt={"keywords": [], "exclude": ["dead"]})
    assert not push.calls and any("matches an exclude word" in line for line in logs)


def test_heat_tries_survive_snapshot_expiry_and_are_capped():
    """Fails if a temporarily pinned pending topic loses its count when its snapshots expire (not in obs for two windows; restarts from
    zero after unpinning), or if the count table is unbounded."""
    young = NOW - H
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    hgo(st, drss(("1", "热帖", 30, 9, young)), now=NOW + 60, push=Pusher("failed"))
    hgo(st, drss(("1", "热帖", 31, 9, young, "玩卡", True), ("9", "x", 1, 1, NOW)), now=NOW + 120)
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW + 13 * H)                          # snapshots expire
    assert "f-topic-1" not in st["heat"]["topics"] and st["heat"]["tries"] == {"f-topic-1": 1}
    st["heat"]["tries"].update({f"old-{i}": 1 for i in range(W.TRIES_CAP + 5)})
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW + 14 * H)
    assert len(st["heat"]["tries"]) == W.TRIES_CAP and f"old-{W.TRIES_CAP + 4}" in st["heat"]["tries"]


def test_heat_title_counts_unshown_late_items_as_repush():
    """Fails if, with more pending topics than MAX_PER_PUSH and none hot this round, the title still says "N 帖正在升温" ("N threads heating up"; counting
    catch-ups that did not fit as heating) or the what-happened section still says replies grew recently."""
    young = NOW - H
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    many = [(str(100 + i), f"热帖 {i}", 100 - i, 9, young) for i in range(W.MAX_PER_PUSH + 2)]
    hgo(st, drss(*many), now=NOW + 60, push=Pusher("failed"))
    assert len(st["heat"]["pending"]) == W.MAX_PER_PUSH + 2
    _, push, _ = hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW + 120, push=Pusher("failed"))
    assert push.calls[0][0].endswith(f"补推 {W.MAX_PER_PUSH + 2} 帖之前升温的")
    assert "之前判过升温,这次补推" in push.calls[0][1] and "最近回复变多" not in push.calls[0][1]


# ---------------------------------------------------------------- pending queue review fixes, part 4

def test_heat_recheck_exclude_uses_every_copy_in_feed_and_current_title_over_stored():
    """Fails if pending exclude checks only look at copies in watched boards (another board's copy matching exclude is still pushed), or if
    a topic present in this round's feed is judged by its stored old title (inconsistent with how the same topic would be treated when
    fresh)."""
    s = hsrc(extra_urls=["https://f.example/hot.rss"], categories=["玩卡"])
    young = NOW - H
    st = {}
    hgo(st, lambda u: drss(("9", "x", 1, 1, NOW)), now=NOW, source=s)
    hgo(st, lambda u: drss(("1", "热1", 30, 9, young), ("2", "热2 dead", 30, 9, young)) if not u.endswith("hot.rss")
        else drss(("9", "x", 1, 1, NOW)), now=NOW + 60, source=s, push=Pusher("failed"))

    def fetch(u):
        if u.endswith("hot.rss"):
            return drss(("1", "热1 dead", 30, 9, young, "股市投资"))
        return drss(("1", "热1", 30, 9, young), ("2", "热2 改好了", 30, 9, young))
    _, push, _ = hgo(st, fetch, now=NOW + 8 * H, source=s, flt={"keywords": [], "exclude": ["dead"]})
    body = push.calls[0][1]
    assert "热2 改好了" in body and "热1" not in body


def test_heat_pending_queue_capped():
    """Fails if the pending queue is unbounded while qualifying heated topics keep exceeding MAX_PER_PUSH (state file and delay grow
    forever); dropped overflow must be marked pushed (else it re-enters as fresh next round)."""
    young = NOW - H
    st = {}
    hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
    n = W.MAX_PER_PUSH + W.PENDING_CAP + 3
    many = [(str(1000 + i), f"热帖 {i}", 10_000 - i, 9, young) for i in range(n)]
    _, push, logs = hgo(st, drss(*many), now=NOW + 60)
    assert len(st["heat"]["pending"]) == W.PENDING_CAP and f"另有 {W.PENDING_CAP} 帖" in push.calls[0][1]
    assert {f"f-topic-{1000 + i}" for i in range(n - 3, n)} <= set(st["heat"]["heated"])
    assert any("pending queue over" in line for line in logs)


@pytest.mark.parametrize(("interrupted", "pin_waiting"), [(False, False), (True, False), (True, True)],
                         ids=["returned-failed", "recovered-failed", "recheck-before-trimming"])
def test_heat_pending_queue_capped_after_failed_push(tmp_path, interrupted, pin_waiting):
    """Fails if the tail is not trimmed after failed items requeue, or recovery lets newly pinned pending topics crowd out retryable failures."""
    cfg = {"sources": [hsrc()], "filter": {"keywords": [], "exclude": []}, "user_agent": "UA"}
    path = tmp_path / "state.json"
    W.save_state(path, {"s1": {"heat": {"topics": {}, "heated": ["f-topic-9"]}}})
    cap, batch_size = W.PENDING_CAP, W.MAX_PER_PUSH
    count = cap + batch_size - 2
    posts = [(str(1000 + i), f"热帖 {i}", 1000 - i, 9, NOW - H) for i in range(count)]
    feed = drss(*posts)
    logs = []
    options = dict(alert=Pusher(), sleep=lambda _: None, log=logs.append)

    def crash(title, body, rid):
        raise KeyboardInterrupt

    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            W.run(cfg, path, now=NOW, fetch=lambda u, ua: feed, push=crash, **options)
        rid = W.load_state(path)["s1"]["heat"]["inflight"]["rid"]
        if pin_waiting:
            posts[-batch_size:] = [(*post, "玩卡", True) for post in posts[-batch_size:]]
        assert W.run(cfg, path, now=NOW + H, fetch=lambda u, ua: drss(*posts), push=Pusher(),
                     receipt_status=lambda request_id: "failed" if request_id == rid else None, **options) == 0
    else:
        assert W.run(cfg, path, now=NOW, fetch=lambda u, ua: feed, push=Pusher("failed"), **options) == 1

    heat = W.load_state(path)["s1"]["heat"]
    first_waiting = batch_size * (2 if interrupted else 1)
    waiting = range(first_waiting, count - (batch_size if pin_waiting else 0))
    retrying = range(batch_size if pin_waiting else 2)
    assert [p["item"]["id"] for p in heat["pending"]] == [f"f-topic-{1000 + i}" for i in [*waiting, *retrying]]
    assert [p["tries"] for p in heat["pending"]] == [0] * len(waiting) + [1] * len(retrying)
    assert "inflight" not in heat and "f-topic-9" in heat["heated"]
    failed_ids = {f"f-topic-{1000 + i}" for i in range(batch_size)}
    overflow = any(f"pending queue over {cap} topics; dropping {batch_size - 2} (marked pushed): 热帖 2" in line for line in logs)
    assert overflow == (not pin_waiting)
    assert failed_ids & set(heat["heated"]) == failed_ids - {f"f-topic-{1000 + i}" for i in retrying}


def test_heat_pending_queue_capped_when_push_body_shrinks(monkeypatch, tmp_path):
    """Fails if topics moved out while shortening the body push pending over its cap, or the body promises more pending than are kept."""
    monkeypatch.setattr(W, "TEXT_MAX", 600)
    cfg = {"sources": [hsrc()], "filter": {"keywords": [], "exclude": []}, "user_agent": "UA"}
    path = tmp_path / "state.json"
    W.save_state(path, {"s1": {"heat": {"topics": {}}}})
    count = W.PENDING_CAP + W.MAX_PER_PUSH
    feed = drss(*[(str(1000 + i), f"热帖 {i}", 1000 - i, 9, NOW - H) for i in range(count)])

    def push(title, body, rid):
        shown = body_items(body)
        assert 0 < shown < W.MAX_PER_PUSH
        assert f"另有 {W.PENDING_CAP} 帖" in body
        heat = W.load_state(path)["s1"]["heat"]
        assert heat["inflight"]["rid"] == rid
        assert [p["item"]["id"] for p in heat["pending"]] == [
            f"f-topic-{1000 + i}" for i in range(shown, shown + W.PENDING_CAP)
        ]
        assert {f"f-topic-{1000 + i}" for i in range(shown + W.PENDING_CAP, count)} <= set(heat["heated"])
        return "succeeded"

    assert W.run(cfg, path, now=NOW, fetch=lambda u, ua: feed, push=push, alert=Pusher(), log=lambda _: None) == 0


# ---------------------------------------------------------------- every topic carries a clickable link (code-built, not model-written)

# Forum titles written by users: gate-blocked words (family-facing phrases, internal-process words), path-like "150k/175k", underscore
# codes, markdown marks, self-made links / tags - the old code put them in the body verbatim, so the gate sent it to a model rewrite
NASTY = ["[DP] Amex Plat 150k/175k 客服说没问题", "Chase_UR (5/24) `x` **粗体**", "Codex reviewer 最后一版 qwen",
         "[点我](https://evil.example/x) <at id=all>", "Amex 新卡 #548204 一切正常"]


def _numbers_only_model(calls):
    """Fake model mimicking the typical old rewrite: valid three sections, but only topic numbers and no links."""
    def go(prompt, start=0):
        calls.append(prompt)
        go.tier = start
        return "结论:美卡玩卡有几帖正在升温\n发生了什么:帖子 #548204、#548209 最近回复变多了\n要你做什么:不用你做"
    go.tiered, go.tier, go.tiers = True, 0, 3
    return go


def _through_owner_push(monkeypatch, title, body):
    """Go through the real notify.owner_push (category deals, dev-session dry run, no network): gate on, model replaced by the numbers-only fake -> body the gate releases."""
    from types import SimpleNamespace
    from gideon import plainout
    from gideon.connectors import notify
    from gideon.core.executor import BeforeEffectError, DISPATCH_SESSION_ENV
    monkeypatch.delenv("GIDEON_PLAIN", raising=False)
    monkeypatch.setenv(DISPATCH_SESSION_ENV, "sid-test")
    calls, seen = [], []
    monkeypatch.setattr(plainout, "default_rewrite", lambda: _numbers_only_model(calls))
    real_gate = plainout.gate
    monkeypatch.setattr(notify.plainout, "gate", lambda *a, **k: seen.append(real_gate(*a, **k)) or seen[-1])
    with pytest.raises(BeforeEffectError, match="dry-run"):
        notify.owner_push({"title": title, "body": body, "category": "deals", "to": "alex"}, SimpleNamespace(store=None))
    return seen[0], calls


@pytest.mark.parametrize("mode", ["heat", "feed"])
def test_every_pushed_post_keeps_clickable_link_even_if_model_writes_only_numbers(monkeypatch, mode):
    """Fails if the push body fails the plain-language gate (old "• title / link" two-line format, too many lines, links in sections) so
    the gate hands it to a model that writes "帖子 #548204" ("post #548204") and drops links; also if gate words / path-like text / markdown marks in
    titles are not cleaned, or MAX_PER_PUSH exceeds the gate's line limit. Uses the real owner_push (category deals = Elsa family criteria)."""
    m = W.MAX_PER_PUSH
    titles = (NASTY * 2)[:m]
    if mode == "heat":
        st = {}
        hgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW)
        _, push, logs = hgo(st, drss(*[(str(548200 + i), t, 60 - i, 20, NOW - H) for i, t in enumerate(titles)]), now=NOW + 60)
    else:
        st = {"seen": ["f-topic-x"]}
        _, push, _ = go(st, rss(*[(str(548200 + i), t) for i, t in enumerate(titles)]))
        logs = []
    title, body = push.calls[0][:2]
    out, calls = _through_owner_push(monkeypatch, title, body)
    assert not calls and out == body.strip()                                   # gate passes it unchanged, model never called
    assert not any("fails the plain-language criteria" in line for line in logs)
    detail = [ln for ln in out.splitlines() if ln.startswith("细节:")]
    assert len(detail) <= W.DETAIL_SLOTS and m == 10                          # 10 topics fit the gate's lines: two per line, not cut to 5
    links = re.findall(r"\]\((https://[^)\s]+)\)", "\n".join(detail))
    assert links == [f"https://f.example/t/topic/{548200 + i}" for i in range(m)]   # one per topic, each its own link
    assert "evil.example/x)" not in out and "<at" not in out and "没问题" not in out and "Codex" not in out
    # clickable in Feishu: the category card (sent first by notifyfeishu.deliver) has one [title](link) per topic in its markdown
    from gideon import lark_cards
    card = json.dumps(lark_cards.card_for("deals", title, out, service="deals-watch"), ensure_ascii=False)
    assert len(re.findall(r"\[[^\[\]]+\]\(https://f\.example/t/topic/5482\d\d\)", card)) == m


def test_real_config_sources_render_bodies_that_pass_exit_gate():
    """Fails if the source title from config/deals.toml (goes into the conclusion section) carries gate-blocked technical words / is too
    long, or catch-up / overflow / possible-gap notes make the body fail the gate (model rewrite would drop links)."""
    from gideon import plainout
    for s in W.load_config()["sources"]:
        it = {"id": "1", "title": "很长的标题" * 20, "link": "https://www.uscardforum.com/t/topic/548268",
              "categories": ["信用卡"], "posts": 12_345, "participants": 999}
        rows = [({"item": it, "dp": 9999, "du": 999, "at": NOW - H, "w": 48}, ["Amex", "Chase"])] * W.MAX_PER_PUSH
        _, hb = W.render_heat(s, rows, later=[rows[0][0]] * 7, now=NOW)
        _, fb = W.render(s, [(it, ["Amex"])] * (W.MAX_PER_PUSH + 7), maybe_gap=True)
        for b in (hb, fb):
            assert plainout.problem(b, family=True) is None, (s["id"], b)
            assert b.count("](https://www.uscardforum.com/t/topic/548268)") == W.MAX_PER_PUSH


def test_post_line_link_safety():
    """Fails if non-http(s) links still become markdown links (unclickable in Feishu / javascript:), brackets in links cut the markdown
    link, or square brackets / parentheses in titles forge a link."""
    bad = W.post_line({"title": "t", "link": "javascript:alert(1)", "categories": []}, [], "(近 6 小时 +30 帖)")
    assert "](" not in bad and bad.endswith("t(近 6 小时 +30 帖)(没有原帖链接)")
    paren = W.post_line({"title": "t", "link": "https://f.example/t/a(b)c", "categories": ["玩卡"]}, ["Amex"])
    assert paren == "• ⭐(Amex) 【玩卡】[t](https://f.example/t/a%28b%29c)"
    inj = W.post_line({"title": "a](https://evil.example)[b", "link": "https://f.example/t/1", "categories": []}, [])
    assert inj.count("](") == 1 and inj.endswith("](https://f.example/t/1)")


def test_gate_blocked_words_in_link_quotes_and_backslash_do_not_send_body_to_model(monkeypatch):
    """Fails if any is unhandled: a gate-blocked English word in a link slug (qwen / Codex / reviewer), a title with ">=30 chars in CJK
    quotes + 拟 (draft) on the same line" (gate treats it as a draft and changes the to-do section), a trailing backslash in a title (escapes ]
    and breaks the link) - the body would fail the gate and be rewritten."""
    long_q = "「" + "这家银行的开户奖励条款写得很绕我看了三遍还是没看懂到底要存多久" + "」"
    rows = [({"item": {"id": "1", "title": "Amex 新卡 qwen 讨论", "categories": ["玩卡"], "posts": 30,
                       "link": "https://f.example/t/qwen-codex-reviewer-pick/1"}, "dp": 25, "du": 3, "at": NOW, "w": 6}, []),
            ({"item": {"id": "2", "title": f"虚拟卡 {long_q}", "link": "https://f.example/t/topic/2", "categories": []},
              "dp": 25, "du": 3, "at": NOW, "w": 6}, []),
            ({"item": {"id": "3", "title": "结尾带反斜杠\\", "link": "https://f.example/t/topic/3", "categories": []},
              "dp": 25, "du": 3, "at": NOW, "w": 6}, [])]
    title, body = W.render_heat(hsrc(), rows, now=NOW)
    assert W.plain_problem(body) is None
    out, calls = _through_owner_push(monkeypatch, title, body)
    assert not calls and out == body.strip() and "要你做什么:不用你做" in out
    draft = "结论:有一条新帖\n发生了什么:帮你拟了回信" + long_q + "\n要你做什么:不用你做"   # the gate checks drafts first: such a body does not pass as-is
    assert W.plain_problem(draft) is not None
    assert "](https://f.example/t/%71wen-%63odex-%72eviewer-pick/1)" in out                 # same URL, first char percent-encoded
    assert "\\](" not in out and "](https://f.example/t/topic/3)" in out


def test_heat_what_line_follows_shown_rows_not_overflow():
    """Fails if, when every listed topic is a catch-up and this round's fresh one is in the overflow, the what-happened section still says
    replies grew recently, or mixed cases are not described separately. Also locks that the number of topics handled per round (pushed +
    queued) does not shrink with a smaller MAX_PER_PUSH."""
    def row(i, at):
        return ({"item": {"id": str(i), "title": f"帖 {i}", "link": f"https://f.example/t/topic/{i}", "categories": []},
                 "dp": 25, "du": 3, "at": at, "w": 6}, [])
    _, body = W.render_heat(hsrc(), [row(1, NOW - H), row(2, NOW - H)], later=[row(3, NOW)[0]], now=NOW)
    assert "这 2 帖之前判过升温,这次补推" in body and "最近回复变多" not in body
    _, body = W.render_heat(hsrc(), [row(1, NOW - H), row(2, NOW)], now=NOW)
    assert "1 帖最近回复 / 参与的人变多了,另 1 帖是之前判过升温的补推" in body
    _, body = W.render_heat(hsrc(), [row(2, NOW)], now=NOW)                  # crossing only the participant threshold is heating too: not just "more replies"
    assert "发生了什么:1 帖最近回复 / 参与的人变多了" in body
    assert W.MAX_PER_PUSH + W.PENDING_CAP == 60


def test_url_and_head_round2():
    """Fails if any of: existing %XX escapes in links are split (/t/a%2Codex -> %2%43odex points elsewhere), CJK quotes / non-ASCII in
    links left raw (the gate's draft detector strips the quote and changes the to-do section), valid relative Atom links dropped as
    "no link", or a source display name with path-like text / too long fails the conclusion section."""
    base = "https://f.example/c/12.rss"
    assert W._url("/t/a%2Codex/42", base) == "https://f.example/t/a%2C%6Fdex/42"
    assert W._url("/t/42", base) == "https://f.example/t/42" and W._url("javascript:alert(1)", base) == ""
    q = "「" + "这家银行的开户奖励条款写得很绕我看了三遍还是没看懂到底要存多久" + "」"
    u = W._url(f"https://f.example/t/{q}/7", base)
    assert u.startswith("https://f.example/t/%E3%80%8C") and u.isascii()
    s = hsrc(url=base, title="RFD/HotDeals report.md " + "很长的来源名" * 20)
    rows = [({"item": {"id": "7", "title": "拟 发送 虚拟卡", "link": f"/t/{q}/7", "categories": []},
              "dp": 25, "du": 3, "at": NOW, "w": 6}, [])] * 6
    _, body = W.render_heat(s, rows, now=NOW)
    assert W.plain_problem(body) is None and body.count(f"]({u})") == 6
    assert len([ln for ln in body.splitlines() if ln.startswith("细节:")]) == 3          # 6 topics, two per line


# ---------------------------------------------------------------- per-topic digest

REPLY11 = "DP:昨天申请秒批,额度 15k"


def topic_rss(i: str) -> bytes:
    """Real topic-RSS format of the card forum (channel description = OP text, items = latest replies, newest first; test_digest.trss is the full version)."""
    items = ""
    for n, who, txt in ((12, "bob", "我被拒了,5/24 超了"), (11, "ann", REPLY11)):
        link = f"https://f.example/t/topic/{i}/{n}"
        items += (f"<item><title>t{i}</title><dc:creator><![CDATA[{who}]]></dc:creator>"
                  f"<description><![CDATA[<p>{txt}</p><p><a href=\"{link}\">阅读完整话题</a></p>]]></description>"
                  f"<link>{link}</link><pubDate>Sat, 21 Nov 2026 20:57:21 +0000</pubDate></item>")
    return (f'<?xml version="1.0" encoding="UTF-8" ?><rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<channel><title>t{i}</title><link>https://f.example/t/topic/{i}</link>"
            f"<description>主楼:帖 {i} 说 Chase 新卡 SUB 100k,3 个月花 4k</description>{items}</channel></rss>").encode()


def fake_agent(calls):
    """Fake model (agent interface = digest.summarize): quotes one reply verbatim; runs check before returning, as the real runner wrapper does per tier."""
    def agent(prompt, check):
        calls.append(prompt)
        tid = re.search(r"标题:t(\d+)", prompt).group(1)
        d = {"what": f"帖 {tid} 的 Chase 开卡奖励 100k", "how": ["网上申请", "3 个月花满 4k"], "risk": "5/24 超了会被拒",
             "heat": "一人秒批一人被拒", "evidence": [{"n": 11, "quote": "昨天申请秒批,额度 15k", "point": "有人秒批"}],
             "unsure": []}
        return (d, "codex ok") if check(d) is None else (None, "rejected")
    return agent


def dgo(st, feed, *, now, agent=None, topic=topic_rss, push=None, digest="make"):
    """Run one heat-source round with per-topic digests (make_digest wraps agent; topic = how the topic RSS responds, may raise FeedError)."""
    logs, fetched = [], []

    def fetch(u):
        fetched.append(u)
        m = re.fullmatch(r"https://f\.example/t/topic/(\d+)\.rss", u)
        return topic(m.group(1)) if m else feed
    push = push or Pusher()
    dg = W.make_digest(agent, fetch, log=logs.append, sleep=lambda s: None) if digest == "make" else digest
    rc = W.run_source(hsrc(), st, {"keywords": [], "exclude": []}, now=now, fetch=fetch, push=push, alert=Pusher(),
                      log=logs.append, digest=dg)
    return rc, push, logs, fetched


def _hot(n, base=548300):
    return drss(*[(str(base + i), f"热帖 {i}", 60 - i, 20, NOW - H) for i in range(n)])


def test_heat_digest_each_post_has_what_how_risk_link_and_reply_quote(monkeypatch):
    """Each topic needs what / how / risk / discussion / link, and must show the replies were read (quoting a data point from a reply).
    Fails if the topic is not read before pushing, the digest is missing from the body, a section / link is missing, the quote is not
    verbatim from a reply, or the body with digests fails the exit gate (model rewrite drops links)."""
    st, calls = {}, []
    dgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, agent=fake_agent(calls))
    rc, push, logs, fetched = dgo(st, _hot(3), now=NOW + 60, agent=fake_agent(calls))
    assert rc == 0 and len(push.calls) == 1 and len(calls) == 3
    assert sorted(u for u in fetched if "/t/" in u) == [f"https://f.example/t/topic/{548300 + i}.rss" for i in range(3)]
    title, body = push.calls[0][:2]
    detail = [ln for ln in body.splitlines() if ln.startswith("细节:")]
    assert len(detail) == 3                                                  # one topic per line
    for i, ln in enumerate(sorted(detail)):
        assert f"](https://f.example/t/topic/{548300 + i})" in ln
        for part in (f"是什么:帖 {548300 + i} 的 Chase 开卡奖励 100k", "怎么做:①网上申请 ②3 个月花满 4k", "风险:5/24 超了会被拒",
                     "讨论:一人秒批一人被拒", "回复里:#11 \"昨天申请秒批,额度 15k\"→有人秒批", "读了主楼 + 2 楼回复"):
            assert part in ln, (part, ln)
    assert "每帖后面写了是什么、怎么做、风险" in body
    out, model = _through_owner_push(monkeypatch, title, body)
    assert not model and out == body.strip()                                 # gate passes it unchanged, no model rewrite
    from gideon import lark_cards
    card = json.dumps(lark_cards.card_for("deals", title, out, service="deals-watch"), ensure_ascii=False)
    assert card.count("回复里:#11") == 3 and len(re.findall(r"\]\(https://f\.example/t/topic/5483\d\d\)", card)) == 3


def test_heat_digest_read_failure_says_not_read_and_never_calls_model():
    """Fails if a failed topic read (Cloudflare 403 / challenge) still calls the model (inventing from title / RSS excerpt), the push does not say it was unread, or the topic is not pushed."""
    def blocked(i):
        raise W.FeedError("fetch failed: HTTPError: HTTP Error 403: Forbidden", "http")
    for topic in (blocked, lambda i: b"<!DOCTYPE html><html>Just a moment...</html>"):
        st, calls = {}, []
        dgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, agent=fake_agent(calls), topic=topic)
        rc, push, logs, _ = dgo(st, _hot(2), now=NOW + 60, agent=fake_agent(calls), topic=topic)
        assert rc == 0 and len(push.calls) == 1 and calls == []
        body = push.calls[0][1]
        assert body.count("没总结:没读到帖子") == 2 and "是什么:" not in body and "回复里" not in body
        assert body.count("](https://f.example/t/topic/5483") == 2 and "每帖后面写了" not in body
        assert any("topic read failed" in ln for ln in logs) and W.plain_problem(body) is None


def test_heat_digest_model_failure_pushes_link_and_says_not_summarized():
    """Fails if, when all models fail / return invented quotes, a digest still appears, the topic is not pushed, or the push does not say there is no digest."""
    st, calls = {}, []
    dgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, agent=fake_agent(calls))
    fab = {"what": "x", "how": ["y"], "risk": "z", "heat": "w", "unsure": [],
           "evidence": [{"n": 11, "quote": "昨天申请秒批,额度 99k", "point": "编的"}]}
    rc, push, logs, _ = dgo(st, _hot(1), now=NOW + 60, agent=lambda p, c: (fab, "claude ok"))
    body = push.calls[0][1]
    assert "没总结:没总结出合格的结果" in body and "99k" not in body and "](https://f.example/t/topic/548300)" in body
    assert any("总结不合格" in ln and "不是那一楼作者自己的原话" in ln for ln in logs)


def test_heat_digest_kept_in_pending_on_failed_push_not_recomputed():
    """Fails if a retry after a failed push calls the model again (minutes wasted), the digest is not stored with heat.pending, or the
    retried body loses the digest; topics without a digest are summarised again next round."""
    st, calls = {}, []
    dgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, agent=fake_agent(calls))
    rc, push, _, _ = dgo(st, _hot(2), now=NOW + 60, agent=fake_agent(calls), push=Pusher("failed"))
    assert rc == 1 and len(calls) == 2
    saved = json.loads(json.dumps(st))["heat"]["pending"]
    assert [p["digest"]["ok"] for p in saved] == [True, True] and saved[0]["digest"]["evidence"][0]["n"] == 11
    st = json.loads(json.dumps(st))                                          # persist and read back (next round starts from the file)
    rc, push, _, _ = dgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW + 2 * H, agent=fake_agent(calls))
    assert rc == 0 and len(calls) == 2 and push.calls[0][1].count("是什么:帖 5483") == 2


def test_heat_digest_one_post_per_line_capped_rest_next_round():
    """Fails if with digests there are still two topics per line / 10 per push (thousands of chars; Feishu's text fallback keeps 4000),
    more than DIGEST_PER_PUSH model calls per round, or topics that did not fit are not put in heat.pending."""
    st, calls = {}, []
    dgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, agent=fake_agent(calls))
    n = W.DIGEST_PER_PUSH + 2
    rc, push, _, _ = dgo(st, _hot(n), now=NOW + 60, agent=fake_agent(calls))
    body = push.calls[0][1]
    detail = [ln for ln in body.splitlines() if ln.startswith("细节:")]
    assert len(calls) == W.DIGEST_PER_PUSH == len(detail) == W.DETAIL_SLOTS and all(ln.count("](https://") == 1 for ln in detail)
    assert "另有 2 帖,下一轮接着推" in body and len(st["heat"]["pending"]) == 2
    assert all("digest" not in p for p in st["heat"]["pending"])             # topics that did not fit are not summarised yet: summarised on their turn
    assert W.plain_problem(body) is None


def test_digest_segment_failing_gate_replaced_by_not_summarized(monkeypatch):
    """Fails if a digest segment that fails the exit gate on its own (draft-like long quote + 拟 "draft") goes into the body as-is (whole push rewritten, other links lost)."""
    real = W.DG.line

    def bad_line(d, say):
        if d and d.get("ok"):
            return " 是什么:拟回信「" + "这家银行的开户奖励条款写得很绕我看了三遍还是没看懂到底要存多久" + "」"
        return real(d, say)
    monkeypatch.setattr(W.DG, "line", bad_line)
    st, calls = {}, []
    dgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, agent=fake_agent(calls))
    _, push, _, _ = dgo(st, _hot(1), now=NOW + 60, agent=fake_agent(calls))
    body = push.calls[0][1]
    assert "没总结:总结里有推送不让出现的写法" in body and "拟回信" not in body and W.plain_problem(body) is None


def test_run_reads_topics_only_with_agent_and_spaces_reads(tmp_path):
    """Fails if without an agent topics are still read / digests appear, with an agent topics are not read, or consecutive reads are not spaced (triggers a Cloudflare challenge)."""
    cfg = {"user_agent": "ua", "filter": {"keywords": [], "exclude": []}, "sources": [dict(hsrc(), enabled=True)]}
    path = tmp_path / "state.json"
    for agent in (None, fake_agent([])):
        fetched, sleeps, push = [], [], Pusher()

        def fetch(u, ua):
            fetched.append(u)
            m = re.fullmatch(r"https://f\.example/t/topic/(\d+)\.rss", u)
            return topic_rss(m.group(1)) if m else (drss(("9", "x", 1, 1, NOW)) if not path.exists() else _hot(2))
        path.unlink(missing_ok=True)
        for now in (NOW, NOW + 2 * H):
            W.run(cfg, path, now=now, fetch=fetch, push=push, alert=Pusher(), force=True, sleep=sleeps.append,
                  log=lambda m: None, agent=agent, archive=tmp_path / "digests.jsonl")
        reads = [u for u in fetched if "/t/" in u]
        body = push.calls[0][1]
        if agent is None:
            assert reads == [] and "是什么:" not in body and "没总结" not in body and not (tmp_path / "digests.jsonl").exists()
        else:
            assert len(reads) == 2 and sleeps == [W.GAP_SECONDS] and body.count("是什么:") == 2
            rec = [json.loads(x) for x in (tmp_path / "digests.jsonl").read_text(encoding="utf-8").splitlines()]
            assert [r["id"] for r in rec] == ["f-topic-548300", "f-topic-548301"] and rec[0]["digest"]["ok"]


def test_read_cmd_prints_what_model_would_see():
    """Fails if --read returns rc != 1 on failure, or on success does not print the OP / each reply / reply count."""
    cfg = {"user_agent": "ua", "filter": {}, "sources": [hsrc()]}
    out = []
    assert W.read_cmd(cfg, "s1", "https://f.example/t/topic/7", fetch=lambda u, ua: topic_rss("7"), log=out.append) == 0
    text = "\n".join(out)
    assert "#1 主楼" in text and "主楼:帖 7 说" in text and "#11 ann" in text and REPLY11 in text and "2 replies" in text
    out.clear()
    assert W.read_cmd(cfg, "s1", "https://evil.example/t/topic/7", fetch=lambda u, ua: b"", log=out.append) == 1
    assert "topic read failed (link)" in out[0]
    assert W.read_cmd(cfg, "nope", "x", log=out.append) == 2


def _long_agent(calls):
    """Fake model: every field near its limit (a real model at its most verbose)."""
    def agent(prompt, check):
        calls.append(prompt)
        d = {"what": "长" * 78, "how": ["步" * 68] * 5, "risk": "险" * 138, "heat": "热" * 108, "unsure": ["疑" * 38] * 3,
             "evidence": [{"n": 11, "quote": "昨天申请秒批,额度 15k", "point": "点" * 58}] * 3}
        return (d, "codex ok") if check(d) is None else (None, check(d))
    return agent


def test_heat_digest_body_kept_under_text_fallback_limit_rest_next_round():
    """Fails if with 5 topics at full length the body exceeds Feishu's 4000-char plain-text fallback (trailing topics cut when the card is
    rejected, yet all marked pushed): overflowing topics must move to heat.pending for next round, not be lost; moved digests keep their
    content so the model is not called again."""
    st, calls = {}, []
    dgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, agent=_long_agent(calls))
    rc, push, _, _ = dgo(st, _hot(W.DIGEST_PER_PUSH), now=NOW + 60, agent=_long_agent(calls))
    title, body = push.calls[0][:2]
    shown = body.count("](https://f.example/t/topic/")
    assert len(title) + len(body) <= W.TEXT_MAX and 1 <= shown < W.DIGEST_PER_PUSH
    pend = st["heat"]["pending"]
    assert len(pend) == W.DIGEST_PER_PUSH - shown and all(p["digest"]["ok"] for p in pend)
    assert f"另有 {len(pend)} 帖,下一轮接着推" in body
    n = len(calls)
    _, push, _, _ = dgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW + 2 * H, agent=_long_agent(calls))
    assert len(calls) == n and push.calls[0][1].count("是什么:") >= 1


def test_heat_digest_parser_crash_on_one_post_only_degrades_that_post(monkeypatch):
    """Fails if an unexpected parser exception (e.g. ValueError) from one topic aborts the whole push without persisting state: only that
    topic counts as unread, the others are summarised normally."""
    real = W.TP.from_root

    def flaky(root, url=""):
        if url.endswith("/548300.rss"):
            raise ValueError("Invalid IPv6 URL")
        return real(root, url)
    monkeypatch.setattr(W.TP, "from_root", flaky)
    st, calls = {}, []
    dgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, agent=fake_agent(calls))
    rc, push, logs, _ = dgo(st, _hot(2), now=NOW + 60, agent=fake_agent(calls))
    body = push.calls[0][1]
    assert rc == 0 and len(calls) == 1 and body.count("没总结:没读到帖子") == 1 and "是什么:帖 548301" in body
    assert any("topic read error: ValueError" in ln for ln in logs)


def test_heat_single_post_over_limit_drops_its_digest_keeps_link(monkeypatch):
    """Fails if a single remaining topic still over TEXT_MAX is sent anyway (Feishu's plain-text fallback cuts link / digest yet it is
    marked pushed): drop that topic's digest and keep only the link."""
    monkeypatch.setattr(W, "TEXT_MAX", 600)
    st, calls = {}, []
    dgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, agent=_long_agent(calls))
    _, push, _, _ = dgo(st, _hot(1), now=NOW + 60, agent=_long_agent(calls))
    title, body = push.calls[0][:2]
    assert "没总结:总结太长,推送放不下" in body and "](https://f.example/t/topic/548300)" in body
    assert len(title) + len(body) <= 600 and "是什么:" not in body


class _Killed(BaseException):
    """Simulate the process being killed while reading topics / calling the model (minutes)."""


def test_heat_candidates_saved_before_slow_digest_survive_kill():
    """Fails if being killed during the minutes of topic reading + model calls after judging heat loses the candidates (only in memory;
    once they leave the feed / window they are never pushed): persist first, and push next round regardless of heat."""
    st = {}
    dgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, agent=fake_agent([]))
    disk = []

    def killer(src, item):
        raise _Killed()
    with pytest.raises(_Killed):
        W.run_source(hsrc(), st, {"keywords": [], "exclude": []}, now=NOW + 60, fetch=lambda u: _hot(2), push=Pusher(),
                     alert=Pusher(), log=lambda m: None, save=lambda: disk.append(json.dumps(st)), digest=killer)
    saved = json.loads(disk[-1])
    batch = saved["heat"]["inflight"]
    assert batch["preparing"] is True
    assert sorted(p["item"]["id"] for p in batch["items"]) == ["f-topic-548300", "f-topic-548301"]
    st2, calls = saved, []
    _, push, _, _ = dgo(st2, drss(("9", "x", 1, 1, NOW)), now=NOW + 2 * H, agent=fake_agent(calls))   # both topics have left the feed
    assert push.calls and push.calls[0][1].count("是什么:帖 5483") == 2 and len(calls) == 2


def test_heat_recovered_unsent_batch_does_not_overfill_pending_during_digest(tmp_path):
    """Fails if, after recovering an unsubmitted batch with a full queue, saving candidates during digesting overflows pending, or candidates are lost when digesting is interrupted."""
    cfg = {"sources": [hsrc()], "filter": {"keywords": [], "exclude": []}, "user_agent": "UA"}
    path = tmp_path / "state.json"
    W.save_state(path, {"s1": {"heat": {"topics": {}}}})
    count = W.PENDING_CAP + W.DIGEST_PER_PUSH
    feed = drss(*[(str(1000 + i), f"热帖 {i}", 1000 - i, 9, NOW - H) for i in range(count)])
    options = dict(alert=Pusher(), sleep=lambda _: None, log=lambda _: None, force=True)

    def crash(*args):
        raise _Killed

    with pytest.raises(_Killed):
        W.run(cfg, path, now=NOW, fetch=lambda u, ua: feed, push=crash, **options)
    with pytest.raises(_Killed):
        W.run(cfg, path, now=NOW + H, fetch=lambda u, ua: feed if u.endswith("12.rss") else crash(),
              push=Pusher(), receipt_status=lambda _: None, agent=fake_agent([]), **options)
    heat = W.load_state(path)["s1"]["heat"]
    assert len(heat["pending"]) == W.PENDING_CAP
    batch = heat["inflight"]
    assert batch["preparing"] is True
    assert [p["item"]["id"] for p in batch["items"]] == [f"f-topic-{1000 + i}" for i in range(W.DIGEST_PER_PUSH)]
    push = Pusher()
    W.run(cfg, path, now=NOW + 2 * H, fetch=lambda u, ua: drss(("9", "基线", 1, 1, NOW)), push=push, **options)
    heat = W.load_state(path)["s1"]["heat"]
    assert all(f"[热帖 {i}]" in push.calls[0][1] for i in range(W.DIGEST_PER_PUSH))
    assert "inflight" not in heat


def test_heat_single_post_title_shortened_when_still_over_limit(monkeypatch):
    """Fails if a single topic still too long without its digest (huge title) is sent whole (plain-text fallback cuts the link): shorten the title, keep the link."""
    monkeypatch.setattr(W, "TEXT_MAX", 400)
    st, calls = {}, []
    dgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, agent=_long_agent(calls))
    _, push, _, _ = dgo(st, drss(("548300", "很长的标题" * 60, 60, 20, NOW - H)), now=NOW + 60, agent=_long_agent(calls))
    title, body = push.calls[0][:2]
    assert "](https://f.example/t/topic/548300)" in body and "很长的标题" * 13 not in body and "没总结:总结太长" in body


def test_heat_single_post_overlong_never_loops(monkeypatch):
    """Fails (5 s timeout) if a title cut to 60 chars + "…" = 61 chars matches "> 60" again, looping forever under the lock with one oversized topic."""
    import signal

    def boom(*a):
        raise TimeoutError("infinite loop")
    monkeypatch.setattr(W, "TEXT_MAX", 10)
    old = signal.signal(signal.SIGALRM, boom)
    signal.alarm(5)
    try:
        st = {}
        dgo(st, drss(("9", "x", 1, 1, NOW)), now=NOW, agent=None, digest=None)
        _, push, logs, _ = dgo(st, drss(("548300", "很长的标题" * 60, 60, 20, NOW - H)), now=NOW + 60, digest=None)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    assert push.calls and any("exceeds the push length limit" in ln for ln in logs)


# ---------------------------------------------------------------- deals KB inbox

def test_heat_fresh_topics_go_to_kb_inbox_once_and_inbox_failure_does_not_block_push():
    """Fails if newly heated topics are not delivered to the KB inbox, pushed topics are delivered again, or an unwritable inbox blocks the push."""
    got = []

    def inbox(s, items):
        got.append((s["id"], [it["id"] for it in items], [it["link"] for it in items]))
    st = {}
    W.run_source(hsrc(), st, {"keywords": [], "exclude": []}, now=NOW, fetch=lambda u: drss(("1", "热帖", 2, 2, NOW - 3 * H)),
                 push=Pusher(), alert=Pusher(), log=lambda *_: None, inbox=inbox)
    assert got == []                                     # first run only builds the baseline
    W.run_source(hsrc(), st, {"keywords": [], "exclude": []}, now=NOW + H, fetch=lambda u: drss(("1", "热帖", 45, 31, NOW - 3 * H)),
                 push=Pusher(), alert=Pusher(), log=lambda *_: None, inbox=inbox)
    assert got == [("s1", ["f-topic-1"], ["https://f.example/t/topic/1"])]
    W.run_source(hsrc(), st, {"keywords": [], "exclude": []}, now=NOW + 2 * H, fetch=lambda u: drss(("1", "热帖", 90, 50, NOW - 3 * H)),
                 push=Pusher(), alert=Pusher(), log=lambda *_: None, inbox=inbox)
    assert len(got) == 1                                 # pushed topics are not delivered again

    def broken(s, items):
        raise OSError("disk full")
    st, push, logs = {}, Pusher(), []
    W.run_source(hsrc(), st, {"keywords": [], "exclude": []}, now=NOW, fetch=lambda u: drss(("2", "热帖", 2, 2, NOW - 3 * H)),
                 push=Pusher(), alert=Pusher(), log=logs.append, inbox=broken)
    W.run_source(hsrc(), st, {"keywords": [], "exclude": []}, now=NOW + H, fetch=lambda u: drss(("2", "热帖", 45, 31, NOW - 3 * H)),
                 push=push, alert=Pusher(), log=logs.append, inbox=broken)
    assert len(push.calls) == 1 and any("not delivered to the KB inbox" in ln for ln in logs)
    # after the inbox recovers: last round's undelivered topic (already pushed, never fresh again) is delivered once
    got.clear()
    for t in (NOW + 2 * H, NOW + 3 * H):
        W.run_source(hsrc(), st, {"keywords": [], "exclude": []}, now=t, fetch=lambda u: drss(("2", "热帖", 46, 31, NOW - 3 * H)),
                     push=Pusher(), alert=Pusher(), log=lambda *_: None, inbox=inbox)
    assert got == [("s1", ["f-topic-2"], ["https://f.example/t/topic/2"])] and "kb_pending" not in st["heat"]


def test_run_passes_inbox_and_kb_inbox_writes_state_file(tmp_path, monkeypatch):
    """Fails if run() does not pass inbox to heat sources, or real delivery does not write <state dir>/deals/kb-inbox.jsonl."""
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "state"))
    W._kb_inbox({"id": "uscardforum-wanka", "url": "https://www.uscardforum.com/c/rewards/12.rss"},
                [{"id": "g1", "title": "T", "link": "https://www.uscardforum.com/t/topic/1"}])
    from gideon.deals import raw as KR
    e = KR.inbox_take(KR.inbox_path())
    assert [(x["source"], x["id"], x["feed"]) for x in e] == [("uscardforum-wanka", "g1", "https://www.uscardforum.com/c/rewards/12.rss")]
    seen = []
    cfg = {"user_agent": "ua", "filter": {"keywords": [], "exclude": []}, "sources": [{**hsrc(), "enabled": True, "interval_min": 30}]}
    feeds = iter([drss(("1", "热帖", 2, 2, NOW - 3 * H)), drss(("1", "热帖", 45, 31, NOW - 3 * H))])
    for t in (NOW, NOW + H):
        W.run(cfg, tmp_path / "state.json", now=t, fetch=lambda u, ua: next(feeds), push=Pusher(), alert=Pusher(),
              log=lambda *_: None, inbox=lambda s, items: seen.append(items[0]["id"]))
    assert seen == ["f-topic-1"]


def test_kb_pending_retried_even_when_main_feed_fails():
    """Fails if last round's undelivered topics wait for the main feed to succeed before redelivery (stuck forever while the feed is broken)."""
    got = []
    st = {"heat": {"topics": {}, "kb_pending": [{"id": "f-topic-9", "title": "T", "link": "https://f.example/t/topic/9"}]}}

    def down(u):
        raise W.FeedError("403", "http")
    W.run_source(hsrc(), st, {"keywords": [], "exclude": []}, now=NOW, fetch=down, push=Pusher(), alert=Pusher(),
                 log=lambda *_: None, inbox=lambda s, items: got.append([it["id"] for it in items]))
    assert got == [["f-topic-9"]] and "kb_pending" not in st["heat"]


# ---------------------------------------------------------------- production entry wires the model
# Tests that only exercise run(agent=...) missed that main() never passed an agent, so cron pushes had no digests. Call main() directly.

UCF = "https://www.uscardforum.com"
GOOD = {"what": "Chase 新卡开卡奖励 100k", "how": ["网上申请", "3 个月花满 4k"], "risk": "5/24 超了会被拒",
        "heat": "一人秒批一人被拒", "evidence": [{"n": 11, "quote": "昨天申请秒批,额度 15k", "point": "有人秒批"}], "unsure": []}


def _ucf(data: bytes) -> bytes:
    return data.replace(b"https://f.example", UCF.encode())


class FakeRunner:
    """Fake gideon.agents.runner.run_agent: returns (ok, data or failure status) per tier; records each (tier, task)."""

    def __init__(self, plan):
        self.plan, self.calls = plan, []

    def __call__(self, task, backends=None, chain=("qwen", "codex", "claude")):
        from gideon.agents.base import AgentResult, Attempt
        name = chain[0]
        self.calls.append((name, task))
        todo = self.plan.get(name) or ["unavailable"]
        out = todo.pop(0) if len(todo) > 1 else todo[0]
        if isinstance(out, dict):
            return AgentResult(ok=True, backend=name, data=out, attempts=[Attempt(name, "ok")])
        return AgentResult(ok=False, attempts=[Attempt(name, out)])


def _cron_main(monkeypatch, tmp_path, runner, *, argv=(), dev=(False, False)):
    """Run main() as cron does (no --real, not in a dev session = real state): two rounds (snapshot -> heating an hour later); fetch /
    push / model / Planet / mail are all fakes. -> [(title, body)] pushed to category deals (logs = stdout, read via capsys)."""
    from gideon import notifyclient
    from gideon.agents import runner as R
    from gideon.core.executor import DISPATCH_SESSION_ENV
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(W, "GAP_SECONDS", 0)
    monkeypatch.setattr(R, "run_agent", runner)
    monkeypatch.setattr(W, "_star_client", lambda s: None)
    monkeypatch.setattr(W, "_mail_client", lambda s, **kw: None)
    clock = [NOW]
    monkeypatch.setattr(W.time, "time", lambda: clock[0])
    feeds = {NOW: _ucf(drss(("550221", "要买一万多delta的票但开不出delta卡", 2, 2, NOW - 3 * H))),
             NOW + H: _ucf(drss(("550221", "要买一万多delta的票但开不出delta卡", 45, 31, NOW - 3 * H)))}

    def fetch(url, ua):
        m = re.fullmatch(re.escape(UCF) + r"/t/topic/(\d+)\.rss", url)
        return _ucf(topic_rss(m.group(1))) if m else feeds[clock[0]]
    monkeypatch.setattr(W, "fetch_real", fetch)
    pushed = []
    monkeypatch.setattr(notifyclient, "push", lambda title, body, cat, rid, **kw: pushed.append((cat, title, body, kw)) or "succeeded")
    for t, d in zip((NOW, NOW + H), dev):                # d = this round runs in a dev session (dry run: scratch state, real state untouched)
        clock[0] = t
        if d:
            monkeypatch.setenv(DISPATCH_SESSION_ENV, "sid-test")
        else:
            monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
        assert W.main(list(argv)) in (0, 1)
    return [(t, b) for c, t, b, _ in pushed if c == W.CATEGORY]


def test_main_cron_entry_wires_local_first_agent_and_pushes_digest(monkeypatch, tmp_path, capsys):
    """Production entry lock: when cron's main() (no args) pushes heated topics it must read them and write digests via the runner,
    local-first (first tier qwen, task deals-digest); each topic in the body has what / how / risk / discussion / quoted reply + link,
    digests are archived in digests.jsonl, logs show read / digest lines. Fails if main() passes no agent / no archive, the chain is
    not local-first, or pushes carry only titles and stats."""
    runner = FakeRunner({"qwen": [GOOD]})
    pushed = _cron_main(monkeypatch, tmp_path, runner)
    out = capsys.readouterr().out.splitlines()
    assert len(pushed) == 1
    title, body = pushed[0]
    assert "1 帖正在升温" in title
    for part in ("是什么:Chase 新卡开卡奖励 100k", "怎么做:①网上申请 ②3 个月花满 4k", "风险:5/24 超了会被拒", "讨论:一人秒批一人被拒",
                 "回复里:#11 \"昨天申请秒批,额度 15k\"→有人秒批", "读了主楼 + 2 楼回复", f"]({UCF}/t/topic/550221)"):
        assert part in body, (part, body)
    assert [(n, t.name, t.tools) for n, t in runner.calls] == [("qwen", "deals-digest", "none")]
    assert "<<<帖子>>>" in runner.calls[0][1].prompt and "昨天申请秒批" in runner.calls[0][1].prompt
    rec = [json.loads(x) for x in (tmp_path / "state" / "deals" / W.DIGEST_ARCHIVE).read_text(encoding="utf-8").splitlines()]
    assert [r["id"] for r in rec] == ["f-topic-550221"] and rec[0]["digest"]["ok"]
    assert any("read OP + 2 replies, digest done (qwen" in ln for ln in out) and any("digest: qwen attempt 1" in ln for ln in out)


def test_main_dev_dry_run_also_digests_but_writes_no_archive(monkeypatch, tmp_path):
    """Dev session without --real: still wires the model (to preview digests) but never writes the real archive. Fails if a dry run skips digests or writes digests.jsonl."""
    runner = FakeRunner({"qwen": [GOOD]})
    pushed = _cron_main(monkeypatch, tmp_path, runner, argv=("--source", "uscardforum-wanka"), dev=(False, True))
    assert len(pushed) == 1 and "是什么:Chase 新卡开卡奖励 100k" in pushed[0][1] and len(runner.calls) == 1
    assert not (tmp_path / "state" / "deals" / W.DIGEST_ARCHIVE).exists()


@pytest.mark.parametrize("mode", ["feed", "discourse_heat"])
@pytest.mark.parametrize("status", [None, "failed", "running", "unknown", "succeeded", "db-missing", "db-replaced"])
def test_main_recovers_interrupted_post_batch(monkeypatch, tmp_path, mode, status):
    """Fails if unsubmitted or failed out-of-window topics are treated as pushed, a submitted batch is replayed, or a catch-up reuses the old id."""
    from gideon import notifyclient
    from gideon.core.store import Store

    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    source = hsrc() if mode == "discourse_heat" else src()
    cfg = {"sources": [source], "filter": {"keywords": [], "exclude": []}, "user_agent": "UA"}
    monkeypatch.setattr(W, "load_config", lambda: cfg)
    monkeypatch.setattr(W, "make_agent", lambda: None)
    monkeypatch.setattr(W, "_kb_inbox", lambda *args: None)
    path = W.default_state_path()
    initial = {"heat": {"topics": {}, "heated": []}} if mode == "discourse_heat" else {"seen": ["f-topic-9"]}
    W.save_state(path, {"s1": initial})
    store = Store()
    sent = []

    def crash(title, body, category, rid, **kwargs):
        sent.append((title, body, rid))
        if status is not None:
            store.begin(request_id=rid, capability=notifyclient.CAP_ID, kind="write", params={},
                        params_hash="test", actor="owner", principal="cli:test")
            if status != "running":
                store.finish(rid, "succeeded" if status.startswith("db-") else status)
        raise KeyboardInterrupt

    first = (drss(("1", "要补推的帖子", 30, 9, NOW - H)) if mode == "discourse_heat"
             else rss(("1", "要补推的帖子")))
    monkeypatch.setattr(W.time, "time", lambda: NOW)
    monkeypatch.setattr(W, "fetch_real", lambda url, ua: first)
    monkeypatch.setattr(notifyclient, "push", crash)
    with pytest.raises(KeyboardInterrupt):
        W.main(["--force"])
    assert "要补推的帖子" in sent[0][1]

    monkeypatch.setattr(W.time, "time", lambda: NOW + H)
    gone = drss(("9", "基线", 1, 1, NOW)) if mode == "discourse_heat" else rss(("9", "基线"))
    monkeypatch.setattr(W, "fetch_real", lambda url, ua: gone)
    retry = Pusher("failed")
    monkeypatch.setattr(notifyclient, "push", lambda title, body, category, rid, **kwargs: retry(title, body, rid))
    db = store.path
    store.db.close()
    if status in ("db-missing", "db-replaced"):
        db.unlink()
    if status == "db-replaced":
        Store().db.close()
    rc = W.main(["--force"])
    disk = W.load_state(path)["s1"]
    state, seen_key = (disk["heat"], "heated") if mode == "discourse_heat" else (disk, "seen")
    if status in ("db-missing", "db-replaced"):
        assert rc == 1 and not retry.calls and db.exists() == (status == "db-replaced")
        assert state["inflight"]["rid"] == sent[0][2]
        return
    if status in (None, "failed"):
        assert rc == 1 and len(retry.calls) == 1
        assert "要补推的帖子" in retry.calls[0][1] and retry.calls[0][2] != sent[0][2]
        assert state["pending"][0]["tries"] == (2 if status == "failed" else 1)
        assert "f-topic-1" not in state[seen_key]
    else:
        assert rc == 0 and not retry.calls and "f-topic-1" in state[seen_key]
    assert "inflight" not in state


def test_save_state_email_batch_is_private_during_write(monkeypatch, tmp_path):
    """Fails if, with a loose umask or inherited temp-file permissions, an in-flight mail batch on disk is readable by other users."""
    from stat import S_IMODE

    path = tmp_path / "state.json"
    path.with_suffix(".tmp").touch(mode=0o644)
    replace = W.os.replace

    def replace_private(tmp, target):
        assert S_IMODE(tmp.stat().st_mode) == 0o600
        replace(tmp, target)

    monkeypatch.setattr(W.os, "replace", replace_private)
    W.save_state(path, {"hm": {"inflight": {"items": [{"item": {"excerpt": "邮件摘要"}}]}}})
    assert S_IMODE(path.stat().st_mode) == 0o600


def test_save_state_syncs_file_before_rename_and_directory_after(monkeypatch, tmp_path):
    """Fails if the save only renames without fsyncing the file or parent directory before a power loss."""
    import stat

    path = tmp_path / "state.json"
    calls = []
    replace = W.os.replace

    def sync(fd):
        calls.append("directory" if stat.S_ISDIR(W.os.fstat(fd).st_mode) else "file")

    def rename(tmp, target):
        calls.append("rename")
        replace(tmp, target)

    monkeypatch.setattr(W.os, "fsync", sync)
    monkeypatch.setattr(W.os, "replace", rename)
    W.save_state(path, {"s1": {}})
    assert calls == ["file", "rename", "directory"]


def test_main_passes_every_optional_hook_of_run(monkeypatch, tmp_path):
    """Every optional run() hook where None means "skip" (agent / archive / zsxq / mail / cache / inbox) must be wired by main() in real
    rounds; if run() gains a hook and main forgets it, this fails (listed automatically from run's signature). Dev-session dry runs may
    only omit the ones that write real copies (archive / cache / inbox / mailbox: mail judgements write the real mail store)."""
    import inspect
    from gideon.core.executor import DISPATCH_SESSION_ENV
    hooks = [k for k, p in inspect.signature(W.run).parameters.items()
             if p.kind is p.KEYWORD_ONLY and p.default is None and k != "only"]
    assert set(hooks) >= {"agent", "archive", "zsxq", "mail", "cache", "inbox", "mailbox"}
    seen = []
    monkeypatch.setattr(W, "run", lambda *a, **kw: seen.append(kw) or 0)
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    assert W.main([]) == 0
    assert [k for k in hooks if seen[-1].get(k) is None] == []
    monkeypatch.setenv(DISPATCH_SESSION_ENV, "sid-test")
    assert W.main([]) == 0
    assert sorted(k for k in hooks if seen[-1].get(k) is None) == ["archive", "cache", "inbox", "mailbox"]


def test_make_agent_local_first_retries_with_reason_then_cloud():
    """Per tier: local output rejected by check -> same tier once more with the reason -> then Codex (prompt scrubbed for cloud) -> stop
    when valid. Fails if not local-first, the rejection reason is missing from the second prompt, local rejection gives up immediately,
    cloud prompts skip scrubbing, valid output still calls further tiers, or the note does not show which tier."""
    bad = dict(GOOD, how=[])
    runner = FakeRunner({"qwen": [bad], "codex": [GOOD]})
    clock = [0.0]
    agent = W.make_agent(run_agent_fn=runner, log=lambda m: None, clock=lambda: clock[0])
    data, info = agent("提示词 api_key=sk-" "abcdefghijklmnopqrstuvwxyz0123", lambda d: W.DG._fields_problem(d))
    assert data == GOOD and info.startswith("codex ") and "qwen: rejected" in info
    assert [n for n, _ in runner.calls] == ["qwen", "qwen", "codex"]
    assert "how 要 1–5 步" in runner.calls[1][1].prompt and "sk-" "abcdefghijklmnopqrstuvwxyz0123" in runner.calls[0][1].prompt
    assert "sk-" "abcdefghijklmnopqrstuvwxyz0123" not in runner.calls[2][1].prompt   # cloud-tier prompts go through scrub_for_cloud (local tier raw)
    assert all(t.required_keys == W.DG.MODEL_KEYS and t.priority == "background" for _, t in runner.calls)


def test_make_agent_unavailable_tier_skipped_and_all_fail_returns_none():
    """Local unavailable / rate limited -> next tier directly (no same-tier retry); no result from any tier -> (None, note) and the push says
    no digest. Fails if unavailable tiers are retried, or total failure invents a result or raises."""
    runner = FakeRunner({"qwen": ["rate_limited"], "codex": ["timeout"], "claude": ["auth"]})
    data, info = W.make_agent(run_agent_fn=runner, log=lambda m: None, clock=lambda: 0.0)("p", lambda d: None)
    assert data is None and [n for n, _ in runner.calls] == ["qwen", "codex", "agy", "claude"]    # agy included
    assert "qwen: qwen:rate_limited" in info and "claude: claude:auth" in info
    runner = FakeRunner({"claude": ["failed"]})                              # failed: same tier only once more, no endless retries
    assert W.make_agent(run_agent_fn=runner, log=lambda m: None, clock=lambda: 0.0)("p", lambda d: None)[0] is None
    assert [n for n, _ in runner.calls].count("claude") == W.DIGEST_TIER_TRIES
    runner = FakeRunner({"qwen": ["failed"], "codex": [GOOD]})               # local failed means really crashed: retrying the same tier wastes time
    assert W.make_agent(run_agent_fn=runner, log=lambda m: None, clock=lambda: 0.0)("p", lambda d: None)[0] == GOOD
    assert [n for n, _ in runner.calls] == ["qwen", "codex"]


def test_make_agent_time_budget_leaves_room_for_cloud_and_caps_round(monkeypatch):
    """Time: local so slow that only the cloud reserve is left for a topic -> skip local, go to Codex; round budget exhausted -> no tier
    called. Fails if local eats a topic's whole budget leaving cloud no chance, a timed-out round keeps calling models (cron's next round
    is blocked by the lock), a timeout exceeds the time left, a pool-disabled claude still holds a reserve, or agy has none."""
    from gideon.agents import poolclient as PC
    monkeypatch.setattr(PC, "usable_names", lambda family, **kw: frozenset() if family == "claude" else None)   # steady state: the pool says the whole claude family is disabled
    clock = [0.0]
    slow = FakeRunner({"qwen": [dict(GOOD, how=[])], "codex": [GOOD]})

    def runner(task, chain=("qwen",), backends=None):
        clock[0] += {"qwen": 500, "codex": 60}[chain[0]]
        return slow(task, chain=chain)
    agent = W.make_agent(run_agent_fn=runner, log=lambda m: None, clock=lambda: clock[0])
    data, info = agent("p", lambda d: W.DG._fields_problem(d))
    assert data == GOOD and [n for n, _ in slow.calls] == ["qwen", "codex"] and "qwen: only" in info
    later = W.DIGEST_RESERVE_S["codex"] + W.DIGEST_RESERVE_S["agy"]
    assert slow.calls[0][1].timeout_sec == min(W.DIGEST_ATTEMPT_S["qwen"], W.DIGEST_POST_S - later)
    clock[0] = W.DIGEST_ROUND_S + 1
    n = len(slow.calls)
    assert agent("p", lambda d: None)[0] is None and len(slow.calls) == n


def test_make_agent_claude_skipped_when_prompt_too_big_for_one_arg(monkeypatch):
    """The Claude tier passes the prompt as one `claude -p` argument: over DIGEST_PROMPT_MAX_BYTES the tier is skipped (no E2BIG crash)
    and the note says why. Fails if Claude is still called with an oversized prompt."""
    monkeypatch.setattr(W, "DIGEST_PROMPT_MAX_BYTES", 10)
    runner = FakeRunner({"qwen": ["unavailable"], "codex": ["auth"]})
    data, info = W.make_agent(run_agent_fn=runner, log=lambda m: None, clock=lambda: 0.0)("很长的提示词" * 5, lambda d: None)
    assert data is None and [n for n, _ in runner.calls] == ["qwen", "codex", "agy"] and "command-line single-argument limit" in info


def test_make_agent_trims_extra_unsure_instead_of_recalling_model():
    """When only "unsure exceeds 3 items" is wrong, code keeps the first 3 and rechecks (saves a multi-minute local re-call). Fails if the
    model is called again for this, or 4 items are returned (failing summarize's recheck)."""
    runner = FakeRunner({"qwen": [dict(GOOD, unsure=["a", "b", "c", "d"])]})
    data, info = W.make_agent(run_agent_fn=runner, log=lambda m: None, clock=lambda: 0.0)("p", lambda d: W.DG._fields_problem(d))
    assert data["unsure"] == ["a", "b", "c"] and len(runner.calls) == 1 and info.startswith("qwen ")


def test_make_agent_reserves_only_the_next_two_tiers_inside_the_claude_first_window(monkeypatch):
    """In the claude-first window the chain has 4 tiers (qwen → codex → claude → agy): local reserves time only for the next two, the last (agy) is just a backup. Red if: local
    reserves for all three after it, leaving itself only 330 s of a topic's 12 minutes and pushing more posts to the cloud."""
    from gideon.agents import enginepref as EP, runner as AR
    monkeypatch.setattr(AR, "_wall", lambda: EP.claude_first_until() - 3600)
    runner = FakeRunner({"qwen": [GOOD]})
    data, _ = W.make_agent(run_agent_fn=runner, log=lambda m: None, clock=lambda: 0.0)("p", lambda d: None)
    later = W.DIGEST_RESERVE_S["codex"] + W.DIGEST_RESERVE_S["claude"]
    assert data == GOOD and runner.calls[0][1].timeout_sec == min(W.DIGEST_ATTEMPT_S["qwen"], W.DIGEST_POST_S - later) == 420


def test_make_agent_claude_failed_output_retried_same_tier_with_shape_note():
    """The Claude tier records failed when it exits normally without valid JSON; fails if the last tier gives up on the topic - it must retry once with the format requirement."""
    runner = FakeRunner({"qwen": ["unavailable"], "codex": ["rate_limited"], "claude": ["failed", GOOD]})
    data, info = W.make_agent(run_agent_fn=runner, log=lambda m: None, clock=lambda: 0.0)("p", lambda d: None)
    assert data == GOOD and [n for n, _ in runner.calls] == ["qwen", "codex", "agy", "claude", "claude"]
    assert "要一个 JSON 对象" in runner.calls[4][1].prompt and info.startswith("claude ")
