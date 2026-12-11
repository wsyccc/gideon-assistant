# -*- coding: utf-8 -*-
"""Klasso feed via the site API: the `api/person/parent/feed` list + multi-page posts by navigating to `#/item/<id>` and capturing `api/item_v2` (all pages);
never reads innerText or clicks the carousel; switching key scheme (web key <-> API key) records by timestamp without re-pushing; an unreadable API falls back to the web page and alerts once.
Shapes mirror real responses captured read-only via CDP (a 4-page post has num_pages=4 but only 1 entry in pages in the feed; 4 in item_v2); ids / links fake.
Fetch / download / summarize / push are all injected fakes (network-sealed).
Family-facing push texts asserted below are Chinese by design."""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("klasso_watch_feedapi_t", HERE / "watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)
A = W.A

TODAY = date(2026, 11, 6)
NOW = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
T_NEW = NOW.timestamp() - 3600                 # new post, 1 hour ago
T_OLD = NOW.timestamp() - 20 * 86400           # old post, 20 days ago
FEED_URL_ = "https://app.klasso.example/api/person/parent/feed?limit=8&_xsrf=x"
ITEM_URL_ = "https://app.klasso.example/api/item_v2?item_id={}&_xsrf=x"


def img(name: str, sig: str = "s1") -> str:
    return f"https://assets.klasso.example/us-2/a/b/{name}.jpg:::{sig}"


def item(iid, ts, pages, num_pages=None, comments=(("Teacher T", "Math: sorting shapes"),)):
    """An entry in the feed list / item_v2: main_image_url = page 1 (possibly a different signature); num_pages is the real page count, pages may only hold page 1."""
    return {"obj_type": "item", "item_id": iid, "create_date": ts, "class_name": "K2 (2026-2027)", "main_image_url": img(pages[0], "main"),
            "num_pages": num_pages or len(pages), "people_tags": {"objects": [{"display_name": "Kid A"}]},
            "pages": {"objects": [{"composite_image_url": img(p)} for p in pages]},
            **({"comments": {"objects": [{"text": t, "author": {"display_name": w}} for w, t in comments]}} if comments else {})}


def feed_body(items):
    return json.dumps({"status": "OK", "response": {"items": {"objects": [{"type": "item", "item": it} for it in items], "last_key": "k"}}})


def item_body(it):
    return json.dumps({"status": "OK", "response": {"item": it}})


class FakePage:
    """Fake tab: navigating to the feed / item page makes "the page itself" call the matching API, returned by net_bodies per regex; records navigations, clicks and page-text reads."""

    def __init__(self, feed_items, details=None):
        self.feed_items, self.details = feed_items, dict(details or {})
        self.navs, self.clicks, self.evals = [], 0, []
        self.pending = [{"url": FEED_URL_.replace("limit=8", "limit=1"), "body": feed_body(feed_items[:1])},
                        {"url": FEED_URL_, "body": feed_body(feed_items)}]

    def net_pump(self, s):
        pass

    def navigate(self, url, settle=6.0):
        self.navs.append(url)
        iid = url.rsplit("/", 1)[-1]
        if iid in self.details:
            self.pending.append({"url": ITEM_URL_.format(iid), "body": item_body(self.details[iid])})

    def net_bodies(self, url_re, *, limit=40):
        import re
        got = [b for b in self.pending if re.search(url_re, b["url"])]
        self.pending = [b for b in self.pending if b not in got]
        return got

    def evaluate(self, js):
        self.evals.append(js)
        return ""

    def click(self, expr):
        self.clicks += 1


MULTI = item("item.multi", T_NEW, ["p1"], num_pages=3)                       # the list only has page 1
MULTI_FULL = item("item.multi", T_NEW, ["p1", "p2", "p3"])                    # all 3 pages in item_v2
OLD_MULTI = item("item.oldmulti", T_OLD, ["o1"], num_pages=2)
SINGLE = item("item.single", T_NEW - 600, ["s1"])


# ---------------------------------------------------------------- parsing

def test_feed_entry_dedupes_main_image_and_reports_pages_total():
    # Red if: the main image (main_image_url, same asset as page 1 with a different signature) is deduped by URL -> one image counted twice; num_pages not parsed -> missing pages undetectable
    out = A.parse_feed_json(feed_body([MULTI]))
    assert out[0]["images"] == [img("p1", "main")] and out[0]["pages_total"] == 3 and out[0]["created"] == T_NEW
    full = A.parse_item_json(item_body(MULTI_FULL))
    assert full["key"] == "item:item.multi" and [A.asset_id(u) for u in full["images"]] == [
        "assets.klasso.example/us-2/a/b/p1.jpg", "assets.klasso.example/us-2/a/b/p2.jpg", "assets.klasso.example/us-2/a/b/p3.jpg"]
    assert A.parse_item_json("nope") is None and A.parse_item_json(json.dumps({"status": "OK", "response": {"item": {}}})) is None


def test_feed_from_bodies_merges_overlap_and_none_when_unreadable():
    # Red if: overlapping items from the limit=1 / limit=8 responses are duplicated; nothing parsed returns [] ("no feed") instead of None (fall back to web)
    bodies = [{"url": FEED_URL_, "body": feed_body([SINGLE])}, {"url": FEED_URL_, "body": feed_body([SINGLE, MULTI])}]
    assert [x["key"] for x in A.feed_from_bodies(bodies)] == ["item:item.multi", "item:item.single"]      # newest first
    assert A.feed_from_bodies([{"url": FEED_URL_, "body": "<html>login</html>"}]) is None
    assert A.feed_from_bodies([{"url": "https://reloaded-api.klasso.example/ss2_gql", "body": "{}"}]) is None


def test_feed_from_bodies_only_preload_limit1_is_not_whole_list():
    # Red if: capturing only the limit=1 preload (limit=8 missing / failed) counts as API available -> the rest of the feed silently vanishes this round with no web fallback
    one = FEED_URL_.replace("limit=8", "limit=1")
    assert A.feed_from_bodies([{"url": one, "body": feed_body([SINGLE])}]) is None
    assert A.feed_from_bodies([{"url": one, "body": feed_body([SINGLE])}, {"url": FEED_URL_, "body": "<html>x</html>"}]) is None
    assert [x["key"] for x in A.feed_from_bodies([{"url": one, "body": feed_body([SINGLE])},
                                                  {"url": FEED_URL_, "body": feed_body([SINGLE])}])] == ["item:item.single"]
    pg = FakePage([SINGLE, MULTI])
    pg.pending = pg.pending[:1]                                                   # only the limit=1 request remains
    assert W.fetch_feed_api(pg, log=lambda *a: None, now=lambda: NOW.timestamp()) is None


# ---------------------------------------------------------------- fetching (fake tab)

def test_fetch_feed_api_opens_detail_for_recent_multipage_only_no_clicks_no_innertext():
    # Red if: multi-page posts get only page 1 (detail not opened) / the carousel is clicked or innerText read / old multi-page posts are navigated every round (wasted page loads)
    pg = FakePage([MULTI, SINGLE, OLD_MULTI], details={"item.multi": MULTI_FULL, "item.oldmulti": item("item.oldmulti", T_OLD, ["o1", "o2"])})
    items = W.fetch_feed_api(pg, log=lambda *a: None, now=lambda: NOW.timestamp())
    by = {x["key"]: x for x in items}
    assert [A.asset_id(u)[-6:] for u in by["item:item.multi"]["images"]] == ["p1.jpg", "p2.jpg", "p3.jpg"]
    assert by["item:item.multi"]["images_total"] == 3 and by["item:item.multi"]["pages_missing"] == 0
    assert pg.navs == [A.ITEM_URL.format("item.multi")]
    assert pg.clicks == 0 and pg.evals == []
    assert by["item:item.oldmulti"]["pages_missing"] == 1


def test_fetch_feed_api_detail_missing_marks_pages_missing_and_feed_missing_is_none():
    # Red if: a post is dropped when its detail isn't captured / missing pages not flagged (push doesn't say so); an uncaptured feed API returns an empty list ("no feed")
    pg = FakePage([MULTI])
    items = W.fetch_feed_api(pg, log=lambda *a: None, now=lambda: NOW.timestamp())
    assert len(items[0]["images"]) == 1 and items[0]["pages_missing"] == 2
    pg = FakePage([])
    pg.pending = [{"url": FEED_URL_, "body": "<html>login</html>"}]
    assert W.fetch_feed_api(pg, log=lambda *a: None, now=lambda: NOW.timestamp()) is None


# ---------------------------------------------------------------- watcher (run)

class Env:
    def __init__(self, tmp_path):
        self.state = tmp_path / "seen.json"
        self.pushed, self.alerts, self.summ = [], [], []
        self.alias: dict[str, str] = {}                         # asset id -> another asset id of the same image (namespace change / re-upload)
        self.push_status, self.qwen = "succeeded", True

    def download(self, urls, dest):
        out = []
        for i, u in enumerate(urls):
            p = dest / f"{i}.jpg"
            a = A.asset_id(u)
            p.write_bytes(self.alias.get(a, a).encode() * 50)  # different assets = different bytes (no fingerprint collision); alias = same image
            out.append(p)
        return out, []

    def summarize(self, items, today, images=()):
        self.summ.append((items, list(images)))
        if not self.qwen:
            return None
        return {"title": "T", "summary": "S", "images": [{"useful": True, "caption": f"c{i}"} for i in range(len(images))]}

    def push(self, t, b, rid, images=()):
        if self.push_status != "succeeded":
            return self.push_status
        self.pushed.append((t, b, len(images)))
        return "succeeded"

    def alert(self, t, b, rid):
        self.alerts.append(t)
        return "succeeded"

    def run(self, feed_api=None, feed="Post Feed\n", feed_images=(), with_key=True, notifications="Notifications\n", at=NOW):
        d = {"feed": feed, "notifications": notifications, "convs": [], "conv_sigs": [], "feed_images": list(feed_images)}
        if with_key:
            d["feed_api"] = feed_api
        return W.run(fetch=lambda known: d, summarize=self.summarize, push=self.push, state_path=self.state, today=TODAY,
                     sleep=lambda s: None, download=self.download, alert_push=self.alert, now=lambda: at)


def api_items(*its, details=None):
    pg = FakePage(list(its), details=details)
    return W.fetch_feed_api(pg, log=lambda *a: None, now=lambda: NOW.timestamp())


def page_feed(*whens):
    return "Post Feed\n" + "".join(f"{w}\nTeacher T\n某条动态的说明文字\nLike\nComment\n" for w in whens)


def test_switch_page_to_api_does_not_repush_old_posts_and_pushes_all_pages_of_new(tmp_path):
    # Red if: the key-scheme switch (feed:<time>#n -> item:<id>) re-pushes already-pushed posts as new; a new multi-page post pushes only page 1
    e = Env(tmp_path)
    seen_post = item("item.seen", T_NEW - 7200, ["x1"])
    e.run(with_key=False, feed=page_feed(A._epoch_local(T_NEW - 7200)))           # legacy baseline: web key scheme
    assert e.pushed == []
    e.run(feed_api=api_items(seen_post, OLD_MULTI, MULTI, details={"item.multi": MULTI_FULL}))
    assert len(e.pushed) == 1 and e.pushed[0][2] == 3                            # only the new multi-page post is pushed, with all three page images
    assert "Math: sorting shapes" in e.summ[-1][0][0]["text"]
    assert e.alerts == []
    e.run(feed_api=api_items(seen_post, OLD_MULTI, MULTI, details={"item.multi": MULTI_FULL}))
    assert len(e.pushed) == 1                                                     # another round on the same scheme: no re-push


def test_api_unreadable_falls_back_to_page_alerts_once_and_no_repush(tmp_path):
    # Red if: an unreadable API doesn't alert / alerts every round; after falling back to the web, posts pushed under API keys are re-pushed under web keys
    e = Env(tmp_path)
    e.run(feed_api=api_items(SINGLE))                                             # baseline (API scheme)
    e.run(feed_api=api_items(SINGLE, MULTI, details={"item.multi": MULTI_FULL}))
    assert len(e.pushed) == 1
    whens = [A._epoch_local(T_NEW), A._epoch_local(T_NEW - 600)]
    e.run(feed_api=None, feed=page_feed(*whens))
    e.run(feed_api=None, feed=page_feed(*whens))
    assert e.alerts == ["Klasso 动态接口读不到,已退回读网页"]
    assert len(e.pushed) == 1
    e.run(feed_api=api_items(SINGLE, MULTI, details={"item.multi": MULTI_FULL}))   # API recovered: no re-push, alert reset
    assert len(e.pushed) == 1
    assert json.loads(e.state.read_text())["feed_api_alerted"] is False


def test_missing_pages_noted_in_push(tmp_path):
    # Red if: when a multi-page post's detail is unread, the push doesn't mention missing pages (family thinks there is only one)
    e = Env(tmp_path)
    e.run(feed_api=api_items(SINGLE))
    e.run(feed_api=api_items(SINGLE, MULTI))                                      # no detail -> page 1 only
    assert len(e.pushed) == 1 and e.pushed[0][2] == 1 and "另有 2 页没读到" in e.pushed[0][1]


def test_already_pushed_image_under_new_asset_id_is_not_called_undownloaded(tmp_path):
    # Red if: the same image under a new asset id (legacy web imaging/s3 <-> API assets.klasso.example), blocked by the fingerprint ledger, is reported as "not downloaded" in the push
    e = Env(tmp_path)
    e.run(feed_api=api_items(SINGLE))
    e.run(feed_api=api_items(SINGLE, item("item.a", T_NEW - 300, ["a1"])))
    e.alias["assets.klasso.example/us-2/a/b/b1.jpg"] = "assets.klasso.example/us-2/a/b/a1.jpg"
    e.run(feed_api=api_items(SINGLE, item("item.a", T_NEW - 300, ["a1"]), item("item.b", T_NEW - 200, ["b1", "b2"])))
    assert len(e.pushed) == 2 and e.pushed[1][2] == 1 and "没下载到" not in e.pushed[1][1]


def test_detail_opened_for_every_recent_multipage_post():
    # Red if: each round opens details for only the newest few multi-page posts -> with many at once, later new posts stay at page 1 forever
    posts = [item(f"item.m{i}", T_NEW - i * 60, [f"m{i}a"], num_pages=2) for i in range(6)]
    pg = FakePage(posts, details={f"item.m{i}": item(f"item.m{i}", T_NEW - i * 60, [f"m{i}a", f"m{i}b"]) for i in range(6)})
    items = W.fetch_feed_api(pg, log=lambda *a: None, now=lambda: NOW.timestamp())
    assert len(pg.navs) == 6 and all(x["pages_missing"] == 0 for x in items)


def test_switch_back_to_api_does_not_swallow_post_never_pushed(tmp_path):
    # Red if: the switch treats "timestamps the API saw last round" as pushed -> a new post fetched but failed to push last round is treated as pushed and missed forever
    e = Env(tmp_path)
    x = item("item.x", T_NEW - 300, ["x1"])
    e.run(feed_api=api_items(SINGLE))
    e.push_status = "failed"
    e.run(feed_api=api_items(SINGLE, x))                                          # API scheme: push fails
    e.run(feed_api=None, feed=page_feed(A._epoch_local(T_NEW - 600), A._epoch_local(T_NEW - 300)))   # web fallback: push fails too
    e.push_status = "succeeded"
    e.run(feed_api=api_items(SINGLE, x))                                          # API recovered
    assert len(e.pushed) == 1 and "Math: sorting shapes" in e.summ[-1][0][0]["text"]


def test_switch_to_page_treats_old_unmatched_posts_as_old(tmp_path):
    # Red if: the web scheme has no created time and the switch always uses "now" for old posts -> old posts unseen by the API are pushed as new
    e = Env(tmp_path)
    e.run(feed_api=api_items(SINGLE))
    e.run(feed_api=None, feed=page_feed(A._epoch_local(T_NEW - 600), A._epoch_local(T_OLD)))
    assert e.pushed == [] and e.alerts == []                                      # only one unread round: a single jitter doesn't alert


def test_missing_pages_noted_even_when_images_unread(tmp_path):
    # Red if: the missing-pages note is only added to successfully summarized pushes; when the model can't read images the "未能读" (could not read) push omits the unread pages
    e = Env(tmp_path)
    e.run(feed_api=api_items(SINGLE))
    e.qwen = False
    e.run(feed_api=api_items(SINGLE, MULTI))
    assert len(e.pushed) == 1 and "未能读" in e.pushed[0][0] and "另有 2 页没读到" in e.pushed[0][1]


def test_switch_same_minute_new_post_not_swallowed(tmp_path):
    # Red if: the switch matches only on timestamp presence -> 1 post pushed under the web scheme in a minute makes both API posts of that minute count as pushed; the new one is missed forever
    e = Env(tmp_path)
    w = A._epoch_local(T_NEW - 600)
    e.run(with_key=False, feed=page_feed(w))                                      # web scheme pushed 1 post (baseline)
    e.run(feed_api=api_items(item("item.a", T_NEW - 600, ["a1"]), item("item.b", T_NEW - 590, ["b1"])))
    assert len(e.pushed) == 1


def test_switch_window_covers_posts_only_seen_in_later_round(tmp_path):
    # Red if: the switch migrates only posts captured that round -> after a partial list, already-pushed old posts appearing next round are re-pushed as new
    e = Env(tmp_path)
    w_old = A._epoch_local(T_NEW - 7200)
    e.run(with_key=False, feed=page_feed(A._epoch_local(T_NEW - 600), w_old))
    e.run(feed_api=api_items(SINGLE))                                             # the switch round captures only 1 post
    e.run(feed_api=api_items(SINGLE, item("item.seen", T_NEW - 7200, ["x1"])))    # next round brings an old post already pushed under the web scheme
    assert e.pushed == []


def test_more_images_than_cap_are_noted(tmp_path):
    # Red if: a post with more than MAX_IMAGES pages sends only the first 8 without saying so; the rest silently dropped
    e = Env(tmp_path)
    e.run(feed_api=api_items(SINGLE))
    big = [f"g{i}" for i in range(W.MAX_IMAGES + 2)]
    e.run(feed_api=api_items(SINGLE, item("item.big", T_NEW - 100, big[:1], num_pages=len(big)),
                             details={"item.big": item("item.big", T_NEW - 100, big)}))
    assert len(e.pushed) == 1 and e.pushed[0][2] == W.MAX_IMAGES and "另有 2 张图这次没发" in e.pushed[0][1]


def test_switch_new_post_in_switch_minute_after_switch_not_swallowed(tmp_path):
    # Red if: the switch allows a "switch time + 60s" margin -> a post published after the switch in the same minute as a web-pushed post (the other not captured that round) counts as pushed by time and is missed forever
    e = Env(tmp_path)
    e.run(with_key=False, feed=page_feed(A._epoch_local(NOW.timestamp())))         # web scheme pushed 1 post in the NOW minute
    e.run(feed_api=api_items())                                                   # switch (time = NOW); list empty this round (that post not captured)
    later = datetime.fromtimestamp(NOW.timestamp() + 900, timezone.utc)
    e.run(feed_api=api_items(item("item.b", NOW.timestamp() + 30, ["b1"])), at=later)
    assert len(e.pushed) == 1


def _notifs(*lines):
    return "Notifications\nFriday, Nov 6\n" + "".join(f"\t{ln}\na few minutes ago\n" for ln in lines)


def test_switch_round_comment_notification_on_migrated_post_is_pushed(tmp_path):
    # Red if: in the switch round, the post a comment notification refers to was just recorded by timestamp with no API snapshot yet -> "can't tell what's new" silently skips it and the comment is never reported
    e = Env(tmp_path)
    w = A._epoch_local(T_NEW - 7200)
    e.run(with_key=False, feed=page_feed(w))
    post = item("item.seen", T_NEW - 7200, ["x1"], comments=(("Teacher T", "Math: sorting shapes"), ("Teacher U", "Great job today")))
    e.run(feed_api=api_items(post), notifications=_notifs('Teacher U commented on Kid’s post: "Math: sorting shapes".'))
    assert len(e.pushed) == 1 and "Great job today" in e.summ[-1][0][0]["text"]
    e.run(feed_api=api_items(post), notifications=_notifs('Teacher U commented on Kid’s post: "Math: sorting shapes".'))
    assert len(e.pushed) == 1                                                     # next round has a snapshot: no re-push


def test_switch_round_untitled_update_notification_is_not_silent(tmp_path):
    # Red if: in the switch round an "item updated" notification (no title) can't be traced to a snapshotted item -> silently not pushed
    e = Env(tmp_path)
    e.run(with_key=False, feed=page_feed(A._epoch_local(T_NEW - 7200)))
    e.run(feed_api=api_items(item("item.seen", T_NEW - 7200, ["x1"])), notifications=_notifs("Mia’s item was updated."))
    assert len(e.pushed) == 1 and "换了读取方式" in e.summ[-1][0][0]["text"]


def test_untitled_update_notification_outside_switch_still_not_pushed(tmp_path):
    # Red if: outside the switch round an untraceable "item updated" is pushed as an empty card (regression)
    e = Env(tmp_path)
    e.run(feed_api=api_items(SINGLE))
    e.run(feed_api=api_items(SINGLE), notifications=_notifs("Mia’s item was updated."))
    assert e.pushed == []


def test_switch_round_notification_push_failure_is_retried_not_swallowed(tmp_path):
    # Red if: a failed notification push in the switch round still snapshots the just-recorded post on commit -> next round migrated is cleared, the snapshot already includes the comment, and the retry says "nothing new" and swallows it
    e = Env(tmp_path)
    e.run(with_key=False, feed=page_feed(A._epoch_local(T_NEW - 7200)))
    post = item("item.seen", T_NEW - 7200, ["x1"], comments=(("Teacher T", "Math: sorting shapes"), ("Teacher U", "Great job today")))
    n = _notifs('Teacher U commented on Kid’s post: "Math: sorting shapes".')
    e.push_status = "failed"
    e.run(feed_api=api_items(post), notifications=n)
    e.push_status = "succeeded"
    e.run(feed_api=api_items(post), notifications=n)
    assert len(e.pushed) == 1 and "Great job today" in e.summ[-1][0][0]["text"]
    e.run(feed_api=api_items(post), notifications=n)
    assert len(e.pushed) == 1
    assert "item:item.seen" in json.loads(e.state.read_text())["feed_migrated"]


def test_switch_to_page_comment_notification_without_actor_line_pushes_full_text(tmp_path):
    # Red if: after switching back to the web scheme, commenter and comment are on different lines -> filtering by commenter yields nothing and the comment notification is silently dropped
    e = Env(tmp_path)
    e.run(feed_api=api_items(SINGLE))                                             # API scheme baseline
    w = A._epoch_local(T_NEW - 600)
    feed = f"Post Feed\n{w}\nTeacher T\nMath: sorting shapes\nTeacher U\nGreat job today\nLike\nComment\n"
    e.run(feed_api=None, feed=feed, notifications=_notifs('Teacher U commented on Kid’s post: "Math: sorting shapes".'))
    assert len(e.pushed) == 1 and "Great job today" in e.summ[-1][0][0]["text"]


def test_switch_to_page_post_in_switch_minute_not_matched_by_time(tmp_path):
    # Red if: web times have minute precision, so a post published after the switch within that minute (while the other scheme's post of that minute is absent) counts as pushed by time and is missed
    e = Env(tmp_path)
    e.run(feed_api=api_items(item("item.a", NOW.timestamp() + 5, ["a1"])), at=datetime.fromtimestamp(NOW.timestamp() + 10, timezone.utc))
    e.run(feed_api=None, feed=page_feed(A._epoch_local(NOW.timestamp() + 20)), at=datetime.fromtimestamp(NOW.timestamp() + 40, timezone.utc))
    assert len(e.pushed) == 1


def test_switch_round_untitled_notification_not_claimed_by_unrelated_new_post(tmp_path):
    # Red if: in the switch round an "updated" notification (no title) is claimed by this round's new post ("pushed as new feed this round, not separately") while the updated item may be a just-recorded old post -> silent miss
    e = Env(tmp_path)
    e.run(with_key=False, feed=page_feed(A._epoch_local(T_NEW - 7200)))
    e.run(feed_api=api_items(item("item.seen", T_NEW - 7200, ["x1"]), item("item.new", T_NEW, ["n1"])),
          notifications=_notifs("Mia’s item was updated."))
    assert len(e.pushed) == 2 and any("换了读取方式" in it["text"] for s_ in e.summ for it in s_[0])


def test_switch_comment_notification_arriving_one_round_later_is_pushed(tmp_path):
    # Red if: when the feed arrives first in the switch round (no notification), the just-recorded post is snapshotted -> a comment notification arriving next round says "nothing new" and is silently dropped
    e = Env(tmp_path)
    e.run(with_key=False, feed=page_feed(A._epoch_local(T_NEW - 7200)))
    post = item("item.seen", T_NEW - 7200, ["x1"], comments=(("Teacher T", "Math: sorting shapes"), ("Teacher U", "Great job today")))
    e.run(feed_api=api_items(post))
    assert e.pushed == []
    e.run(feed_api=api_items(post), notifications=_notifs('Teacher U commented on Kid’s post: "Math: sorting shapes".'),
          at=datetime.fromtimestamp(NOW.timestamp() + 900, timezone.utc))
    assert len(e.pushed) == 1 and "Great job today" in e.summ[-1][0][0]["text"]
    assert "分不出哪些是新的" in e.summ[-1][0][0]["text"] and "只有这些是新的" not in e.summ[-1][0][0]["text"]


def test_switch_comment_appearing_in_grace_notified_after_grace_is_pushed(tmp_path):
    # Red if: switch-recorded posts are snapshotted only when the grace period ends -> comments appearing during grace get absorbed, and a later notification says "nothing new" and is silently dropped
    e = Env(tmp_path)
    e.run(with_key=False, feed=page_feed(A._epoch_local(T_NEW - 7200)))
    c1 = (("Teacher T", "Math: sorting shapes"),)
    e.run(feed_api=api_items(item("item.seen", T_NEW - 7200, ["x1"], comments=c1)))          # switch (NOW)
    at = lambda sec: datetime.fromtimestamp(NOW.timestamp() + sec, timezone.utc)
    post2 = item("item.seen", T_NEW - 7200, ["x1"], comments=c1 + (("Teacher V", "Nice sorting"),))
    e.run(feed_api=api_items(post2), at=at(900))                                              # within grace: comment appears first, no notification
    e.run(feed_api=api_items(post2), at=at(W.MIGRATE_GRACE + 60))                             # grace over, still no notification
    e.run(feed_api=api_items(post2), notifications=_notifs('Teacher V commented on Kid’s post: "Math: sorting shapes".'),
          at=at(W.MIGRATE_GRACE + 960))
    assert len(e.pushed) == 1 and "Nice sorting" in e.summ[-1][0][0]["text"]


def test_switch_comment_existing_at_switch_notified_much_later_is_pushed(tmp_path):
    # Red if: the switch-recorded mark expires (compared to the switch-time snapshot after grace) -> a comment present at switch time whose notification arrives after grace says "nothing new" and is silently dropped
    e = Env(tmp_path)
    e.run(with_key=False, feed=page_feed(A._epoch_local(T_NEW - 7200)))
    post = item("item.seen", T_NEW - 7200, ["x1"], comments=(("Teacher T", "Math: sorting shapes"), ("Teacher V", "Nice sorting")))
    e.run(feed_api=api_items(post))                                                            # switch: snapshot already includes V's comment
    at = lambda sec: datetime.fromtimestamp(NOW.timestamp() + sec, timezone.utc)
    e.run(feed_api=api_items(post), at=at(W.MIGRATE_GRACE + 60))
    e.run(feed_api=api_items(post), notifications=_notifs('Teacher V commented on Kid’s post: "Math: sorting shapes".'),
          at=at(W.MIGRATE_GRACE * 5))
    assert len(e.pushed) == 1 and "Nice sorting" in e.summ[-1][0][0]["text"] and "分不出哪些是新的" in e.summ[-1][0][0]["text"]


def test_untitled_notification_after_grace_unresolvable_with_migrated_post_is_not_silent(tmp_path):
    # Red if: after grace, with switch-recorded posts in the list and an "updated" that can't be traced to a changed snapshotted post -> silently not pushed (the updated one may be a recorded post)
    e = Env(tmp_path)
    e.run(with_key=False, feed=page_feed(A._epoch_local(T_NEW - 7200)))
    post = item("item.seen", T_NEW - 7200, ["x1"])
    e.run(feed_api=api_items(post))
    e.run(feed_api=api_items(post), notifications=_notifs("Mia’s item was updated."),
          at=datetime.fromtimestamp(NOW.timestamp() + W.MIGRATE_GRACE * 3, timezone.utc))
    assert len(e.pushed) == 1 and "换过读取方式" in e.summ[-1][0][0]["text"]


def test_untitled_notification_after_grace_not_claimed_by_new_post_while_migrated_post_listed(tmp_path):
    # Red if: after grace an "updated" (no title) is claimed by an unrelated new post this round ("pushed as new feed, not separately");
    # if the updated one is a switch-recorded post (snapshot taken at the switch, possibly including this update) it is silently missed
    e = Env(tmp_path)
    e.run(with_key=False, feed=page_feed(A._epoch_local(T_NEW - 7200)))
    old = item("item.seen", T_NEW - 7200, ["x1"])
    e.run(feed_api=api_items(old))
    e.run(feed_api=api_items(old, item("item.new", T_NEW, ["n1"])), notifications=_notifs("Mia’s item was updated."),
          at=datetime.fromtimestamp(NOW.timestamp() + W.MIGRATE_GRACE * 3, timezone.utc))
    texts = [it["text"] for s_ in e.summ for it in s_[0]]
    assert len(e.pushed) == 2 and any("换过读取方式" in t and "item was updated" in t for t in texts)



def test_page_fallback_comment_notification_on_migrated_post_pushes_comment_real_page_shape(tmp_path):
    # Red if: web-scheme text is cut before comments / comment lines aren't included, so after switching back a recorded post's comment notification pushes "full item text" without the comment.
    # Real page (fixtures/feed_1105.json): comments come before Like / Comment, one line "commenter comment"
    e = Env(tmp_path)
    e.run(feed_api=api_items(SINGLE))
    w = A._epoch_local(T_NEW - 600)
    feed = f"Post Feed\nMia Smith\n{w}\n\nTagged Folders\n\nK2 (2026-2027)\n Teacher T Math: sorting shapes\n\n Teacher U Great job today\nLike\nComment\nAva R\n"
    e.run(feed_api=None, feed=feed, notifications=_notifs('Teacher U commented on Kid’s post: "Math: sorting shapes".'))
    assert len(e.pushed) == 1 and "Teacher U Great job today" in e.summ[-1][0][0]["text"]


# ---------------------------------------------------------------- comment notifications (incident replay)
# Scenario: item item.9fde9e46 posted at 09:24 (no comments yet = no caption), pushed as feed at 09:34 (1 image); later the teacher added the first comment
# "Breathing strategy with Ms Young" (Klasso items have no title field; the teacher's caption is her first comment), which is what the notification quotes.
# Old code labelled the quoted text as the item title -> the model wrote that the comment was just the title, and no photo was attached.
BREATH_T = T_NEW - 1800
BREATH_N = 'Claire Morgan commented on Mia’s post: "Breathing strategy with Ms Young".'


def _breath(comments=()):
    return item("item.9fde9e46", BREATH_T, ["pinwheel"], comments=comments)


def _breath_round1(tmp_path):
    e = Env(tmp_path)
    e.run(feed_api=api_items(SINGLE))                                            # baseline
    e.run(feed_api=api_items(SINGLE, _breath()))                                 # 09:34 push the item (no caption)
    assert len(e.pushed) == 1 and e.pushed[0][2] == 1
    return e


def test_replay_1114_comment_notification_has_comment_text_and_work_photo(tmp_path):
    # Red if: the comment notification labels the quote as the "item title", the verbatim-comment line isn't written by code (the model may rewrite / invent it), or the item photo isn't attached (filtered by the ledger because it was pushed before)
    e = _breath_round1(tmp_path)
    e.run(feed_api=api_items(SINGLE, _breath((("Claire Morgan", "Breathing strategy with Ms Young"),))),
          notifications=_notifs(BREATH_N), at=datetime.fromtimestamp(NOW.timestamp() + 900, timezone.utc))
    assert len(e.pushed) == 2
    t, body, n_img = e.pushed[1]
    assert t.startswith("Klasso·通知") and n_img == 1                            # item photo attached again
    assert "评论原文:“Breathing strategy with Ms Young”" in body and body.startswith("结论:Claire Morgan 给 Mia ")
    assert "补了说明" in body.splitlines()[0]
    sent = e.summ[-1][0][0]["text"]
    assert "Claire Morgan 的评论原文:“Breathing strategy with Ms Young”" in sent and "老师给这条作品补写的说明" in sent
    assert "「Breathing strategy" not in sent                                    # no longer labelled as the item title
    assert len(e.summ[-1][1]) == 1                                               # the model can see the item photo
    from gideon import plainout
    assert plainout.problem(body, family=True) is None                          # three sections valid: the output gate passes it unchanged, verbatim comment not rewritten
    e.run(feed_api=api_items(SINGLE, _breath((("Claire Morgan", "Breathing strategy with Ms Young"),))),
          notifications=_notifs(BREATH_N), at=datetime.fromtimestamp(NOW.timestamp() + 1800, timezone.utc))
    assert len(e.pushed) == 2                                                    # no re-push


def test_comment_notification_comment_not_in_feed_waits_then_says_unread_with_photo(tmp_path):
    # Red if: with the comment not yet in the feed (API not serving it / not approved) the notification is silently swallowed ("already pushed, nothing new"), or "not read" is pushed in the first round,
    # or the body doesn't say the comment was unread, or the model input doesn't mark it unread
    e = _breath_round1(tmp_path)
    at = lambda sec: datetime.fromtimestamp(NOW.timestamp() + sec, timezone.utc)
    n = _notifs('Claire Morgan commented on Mia’s post: "Something only on Klasso".')
    e.run(feed_api=api_items(SINGLE, _breath()), notifications=n, at=at(900))
    assert len(e.pushed) == 1
    e.run(feed_api=api_items(SINGLE, _breath()), notifications=n, at=at(900 + W.NOTIF_WAIT))
    assert len(e.pushed) == 2 and "Claire Morgan 的评论内容没读到,去 Klasso 看" in e.pushed[1][1] and "评论原文:“" not in e.pushed[1][1]
    assert "评论原文:没读到" in e.summ[-1][0][0]["text"]
    assert json.loads(e.state.read_text())["notif_wait"] == {}


def test_comment_notification_found_next_round_pushes_real_comment(tmp_path):
    # Red if: the notification arrives a round before the feed and "not read" is pushed immediately (readable next round), or the real comment is never pushed
    e = _breath_round1(tmp_path)
    at = lambda sec: datetime.fromtimestamp(NOW.timestamp() + sec, timezone.utc)
    e.run(feed_api=api_items(SINGLE, _breath()), notifications=_notifs(BREATH_N), at=at(900))
    assert len(e.pushed) == 1
    e.run(feed_api=api_items(SINGLE, _breath((("Claire Morgan", "Breathing strategy with Ms Young"),))),
          notifications=_notifs(BREATH_N), at=at(1800))
    assert len(e.pushed) == 2 and "评论原文:“Breathing strategy with Ms Young”" in e.pushed[1][1]


def test_other_commenter_comment_is_comment_text_not_quote(tmp_path):
    # Red if: when someone else comments, the quoted item caption is taken as this comment (or merged into the verbatim comment)
    e = Env(tmp_path)
    cap = (("Teacher T", "Art: autumn leaves"),)
    e.run(feed_api=api_items(SINGLE))
    post = item("item.p", T_NEW - 100, ["q1"], comments=cap)
    e.run(feed_api=api_items(SINGLE, post))
    e.run(feed_api=api_items(SINGLE, item("item.p", T_NEW - 100, ["q1"], comments=cap + (("Grandma G", "So proud of you!"),))),
          notifications=_notifs('Grandma G commented on Kid’s post: "Art: autumn leaves".'),
          at=datetime.fromtimestamp(NOW.timestamp() + 900, timezone.utc))
    body = e.pushed[-1][1]
    assert "Grandma G 的评论原文:“So proud of you!”" in body and "评论原文:“Art" not in body and "补了说明" not in body
    assert "作品说明(老师的第一条评论):Art: autumn leaves" in e.summ[-1][0][0]["text"]


def test_comment_missing_on_traced_post_waits_then_unread_and_late_own_caption_not_repushed(tmp_path):
    # Red if: the item is traced (quote = teacher's caption) but the commenter's comment isn't in the feed -> silently swallowed as "already pushed";
    # or conversely: the teacher's own caption was pushed with the item and a late notification pushes it again
    e = Env(tmp_path)
    cap = (("Teacher T", "Art: autumn leaves"),)
    at = lambda sec: datetime.fromtimestamp(NOW.timestamp() + sec, timezone.utc)
    e.run(feed_api=api_items(SINGLE))
    post = item("item.p", T_NEW - 100, ["q1"], comments=cap)
    e.run(feed_api=api_items(SINGLE, post))
    assert len(e.pushed) == 1
    own = _notifs('Teacher T commented on Kid’s post: "Art: autumn leaves".')
    e.run(feed_api=api_items(SINGLE, post), notifications=own, at=at(900))
    e.run(feed_api=api_items(SINGLE, post), notifications=own, at=at(900 + W.NOTIF_WAIT))
    assert len(e.pushed) == 1                                                    # the teacher's own caption was pushed with the item: never re-pushed however long we wait
    n = _notifs('Grandma G commented on Kid’s post: "Art: autumn leaves".')
    e.run(feed_api=api_items(SINGLE, post), notifications=n, at=at(1800))
    assert len(e.pushed) == 1
    e.run(feed_api=api_items(SINGLE, post), notifications=n, at=at(1800 + W.NOTIF_WAIT))
    assert len(e.pushed) == 2 and "Grandma G 的评论内容没读到,去 Klasso 看" in e.pushed[1][1] and e.pushed[1][2] == 1


def test_waiting_comment_notification_holds_ok_ts_then_pushes_real_comment(tmp_path):
    # Red if: a notification waiting for its comment doesn't count as unfinished -> ok_ts still advances (the gmail fallback assumes the round was fully pushed)
    e = Env(tmp_path)
    cap = (("Teacher T", "Art: autumn leaves"),)
    at = lambda sec: datetime.fromtimestamp(NOW.timestamp() + sec, timezone.utc)
    e.run(feed_api=api_items(SINGLE))
    e.run(feed_api=api_items(SINGLE, item("item.p", T_NEW - 100, ["q1"], comments=cap)))
    ok0 = json.loads(e.state.read_text())["ok_ts"]
    g = (("Grandma G", "So proud of you!"),)
    u = (("Uncle U", "Beautiful colours"),)
    n = _notifs('Grandma G commented on Kid’s post: "Art: autumn leaves".', 'Uncle U commented on Kid’s post: "Art: autumn leaves".')
    e.run(feed_api=api_items(SINGLE, item("item.p", T_NEW - 100, ["q1"], comments=cap + g)), notifications=n, at=at(900))
    assert len(e.pushed) == 2 and "Grandma G 的评论原文:“So proud of you!”" in e.pushed[1][1]      # Uncle's is pending
    assert json.loads(e.state.read_text())["ok_ts"] == ok0
    e.run(feed_api=api_items(SINGLE, item("item.p", T_NEW - 100, ["q1"], comments=cap + g + u)), notifications=n, at=at(1800))
    assert len(e.pushed) == 3 and "Uncle U 的评论原文:“Beautiful colours”" in e.pushed[2][1]
    assert json.loads(e.state.read_text())["ok_ts"] > ok0


def test_actor_old_comment_containing_quote_does_not_swallow_new_comment(tmp_path):
    # Red if: "this person's old comment contains the quoted text" counts as already pushed -> a new comment (not yet in the feed) is silently dropped
    e = Env(tmp_path)
    cap = (("Teacher T", "Art: autumn leaves"),)
    old = (("Grandma G", "I love Art: autumn leaves so much"),)
    at = lambda sec: datetime.fromtimestamp(NOW.timestamp() + sec, timezone.utc)
    e.run(feed_api=api_items(SINGLE))
    post = item("item.p", T_NEW - 100, ["q1"], comments=cap + old)
    e.run(feed_api=api_items(SINGLE, post))
    n = _notifs('Grandma G commented on Kid’s post: "Art: autumn leaves".')
    e.run(feed_api=api_items(SINGLE, post), notifications=n, at=at(900))
    e.run(feed_api=api_items(SINGLE, post), notifications=n, at=at(900 + W.NOTIF_WAIT))
    assert len(e.pushed) == 2 and "Grandma G 的评论内容没读到" in e.pushed[1][1]


def test_waiting_snapshot_keeps_other_pushed_comments(tmp_path):
    # Red if: waiting for Uncle's comment freezes the whole snapshot -> Grandma's pushed comment still counts as new next round; when Grandma comments again (feed not yet synced)
    # her old comment is pushed as new, the new notification is marked handled, and the real new comment is missed
    e = Env(tmp_path)
    cap = (("Teacher T", "Art: autumn leaves"),)
    at = lambda sec: datetime.fromtimestamp(NOW.timestamp() + sec, timezone.utc)
    e.run(feed_api=api_items(SINGLE))
    e.run(feed_api=api_items(SINGLE, item("item.p", T_NEW - 100, ["q1"], comments=cap)))
    nu = 'Uncle U commented on Kid’s post: "Art: autumn leaves".'
    g = (("Grandma G", "So proud of you!"),)
    e.run(feed_api=api_items(SINGLE, item("item.p", T_NEW - 100, ["q1"], comments=cap + g)),
          notifications=_notifs(nu, 'Grandma G commented on Kid’s post: "Art: autumn leaves".'), at=at(900))
    assert len(e.pushed) == 2                                                    # Grandma's pushed, Uncle's pending
    snap = json.loads(e.state.read_text())["feed_snap"]["item:item.p"]["l"]
    assert W._h(W._norm("Grandma G: So proud of you!")) in snap
    n2 = _notifs(nu, 'Grandma G commented on Kid’s post: "Art: autumn leaves".', 'Grandma G commented on Kid’s post: "Art: autumn leaves". ')
    e.run(feed_api=api_items(SINGLE, item("item.p", T_NEW - 100, ["q1"], comments=cap + g)), notifications=n2, at=at(1000))
    assert all("So proud of you" not in b for _, b, _ in e.pushed[2:])            # old comment not re-pushed as new


def test_comment_push_does_not_absorb_other_persons_unnotified_comment(tmp_path):
    # Red if: pushing Grandma's comment refreshes the whole snapshot, so Uncle's comment (already in the feed, notification arriving next round) is recorded as pushed -> "not read" pushed / dropped
    e = Env(tmp_path)
    cap = (("Teacher T", "Art: autumn leaves"),)
    at = lambda sec: datetime.fromtimestamp(NOW.timestamp() + sec, timezone.utc)
    e.run(feed_api=api_items(SINGLE))
    e.run(feed_api=api_items(SINGLE, item("item.p", T_NEW - 100, ["q1"], comments=cap)))
    both = cap + (("Grandma G", "So proud of you!"), ("Uncle U", "Beautiful colours"))
    e.run(feed_api=api_items(SINGLE, item("item.p", T_NEW - 100, ["q1"], comments=both)),
          notifications=_notifs('Grandma G commented on Kid’s post: "Art: autumn leaves".'), at=at(900))
    e.run(feed_api=api_items(SINGLE, item("item.p", T_NEW - 100, ["q1"], comments=both)),
          notifications=_notifs('Grandma G commented on Kid’s post: "Art: autumn leaves".', 'Uncle U commented on Kid’s post: "Art: autumn leaves".'),
          at=at(1800))
    assert len(e.pushed) == 3 and "Uncle U 的评论原文:“Beautiful colours”" in e.pushed[2][1] and "So proud" not in e.pushed[2][1]


def test_actor_name_prefix_does_not_claim_other_persons_comment(tmp_path):
    # Red if: commenters are matched by prefix -> Ann's notification claims Anna's comment and yields a wrong "a: …" body
    assert W.by_actor("Anna: hi", "Ann") is False and W.by_actor("Ann: hi", "Ann") and W.by_actor("Ann hi", "Ann")
    e = Env(tmp_path)
    cap = (("Teacher T", "Art: autumn leaves"),)
    at = lambda sec: datetime.fromtimestamp(NOW.timestamp() + sec, timezone.utc)
    e.run(feed_api=api_items(SINGLE))
    e.run(feed_api=api_items(SINGLE, item("item.p", T_NEW - 100, ["q1"], comments=cap)))
    post = item("item.p", T_NEW - 100, ["q1"], comments=cap + (("Anna", "Lovely"),))
    n = _notifs('Ann commented on Kid’s post: "Art: autumn leaves".')
    e.run(feed_api=api_items(SINGLE, post), notifications=n, at=at(900))
    assert len(e.pushed) == 1                                                    # Ann's comment unread: wait; never take Anna's


def test_context_photo_fingerprint_not_recorded_in_push_ledger(tmp_path):
    # Red if: the re-attached item photo's fingerprint is written to the img_seen push ledger (it may have been filtered / never pushed), so a later real push of that image counts as pushed
    e = _breath_round1(tmp_path)
    st = json.loads(e.state.read_text())
    st["img_seen"] = []                                                          # simulate the item photo never being in the ledger (filtered / switch-recorded post)
    e.state.write_text(json.dumps(st))
    n0 = 0
    e.run(feed_api=api_items(SINGLE, _breath((("Claire Morgan", "Breathing strategy with Ms Young"),))),
          notifications=_notifs(BREATH_N), at=datetime.fromtimestamp(NOW.timestamp() + 900, timezone.utc))
    assert len(e.pushed) == 2 and e.pushed[1][2] == 1
    assert len(json.loads(e.state.read_text())["img_seen"]) == n0
