# -*- coding: utf-8 -*-
"""klasso-watch: parsing / dedupe / first-run baseline / model chain / retry and alerts / CDP frames.
Fetch, summarize and push are all injected fakes (network sealed); CDP WebSocket frames are tested against a
loopback fake server.
Chinese strings in fixtures and assertions are family-facing push text or class-feed content (Chinese by design)."""
from __future__ import annotations

import importlib.util
import json
import socket
import struct
import sys
import threading
from datetime import date
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("klasso_watch", HERE / "watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)
cdp = importlib.import_module("cdp")

TODAY = date(2026, 10, 25)

FEED = """Skip to main content
Post Feed
Owen R
Mia Smith
Oct 23, 2026 4:50 PM

Tagged Folders

K2 (2026-2027)
 Claire Morgan Pumpkin Investigation: Inside of a Pumpkin

Translate with Google
Comment
Mia Smith
1 / 4
Oct 19, 2026 11:23 AM

Tagged Folders

K2 (2026-2027)
Comment
Show More"""

NOTIF = """Notifications
Friday, Oct 23
\tClaire Morgan commented on Mia’s post: "Pumpkin Investigation: Inside of a Pumpkin".
a day ago
"""


def data(feed=FEED, notif=NOTIF, convs=(), sigs=()):
    return {"feed": feed, "notifications": notif, "convs": list(convs), "conv_sigs": list(sigs)}


class Env:
    def __init__(self, tmp_path, d, qwen=True, push_status="succeeded"):
        self.d, self.qwen, self.push_status = d, qwen, push_status
        self.pushed, self.summarized, self.state = [], [], tmp_path / "seen.json"
        self.bad_urls, self.images_seen, self.pushed_images = set(), [], []
        self.api_alerts = []

    def fetch(self, known):
        if isinstance(self.d, Exception):
            raise self.d
        return self.d

    def summarize(self, items, today, images=()):
        self.summarized.append(items)
        self.images_seen = list(images)
        return {"title": "T", "summary": "S", "todo": ["带毯子"], "deadline": "2026-10-29", "calendar": "10/29 家长会"} if self.qwen else None

    def push(self, t, b, rid, images=()):
        self.pushed.append((t, b, rid))
        self.pushed_images = list(images)
        return self.push_status

    def alert(self, t, b, rid):
        if "接口读取失败" not in t:
            return self.push(t, b, rid)
        self.api_alerts.append(t)             # "API read failed" alerts recorded separately (old fixtures have no api field = scraping fallback)
        return "succeeded"

    def run(self, **kw):
        kw.setdefault("alert_push", self.alert)
        return W.run(fetch=self.fetch, summarize=self.summarize, push=self.push, state_path=self.state,
                     today=TODAY, sleep=lambda s: None, download=self.download, **kw)

    def download(self, urls, dest):
        out = []
        for i, u in enumerate(urls):
            if u in self.bad_urls:
                continue
            p = dest / f"{i}.jpg"
            p.write_bytes(b"\xff\xd8" + u.encode())
            out.append(p)
        return out


def test_parse_feed_key_ignores_comments_and_likes():
    # Guards: key includes comments / likes -> one like makes the same post look new and get re-pushed.
    a = W.parse_feed(FEED)
    b = W.parse_feed(FEED.replace("Comment\nMia Smith\n1 / 4", "Sam Lee 👍👍\nComment\nMia Smith\n1 / 4"))
    assert [i["key"] for i in a] == [i["key"] for i in b] == ["feed:Oct 23, 2026 4:50 PM#0", "feed:Oct 19, 2026 11:23 AM#0"]
    assert "Pumpkin Investigation" in a[0]["text"] and "Tagged Folders" not in a[0]["text"] and a[1]["text"] == ""


def test_parse_notifications_drops_relative_time():
    # Guards: "a day ago" in the key -> the same notification counts as new every day.
    n1 = W.parse_notifications(NOTIF)
    n2 = W.parse_notifications(NOTIF.replace("a day ago", "2 days ago"))
    assert len(n1) == 1 and n1[0]["key"] == n2[0]["key"] and "commented" in n1[0]["text"]


def test_skip_own_message():
    # Guards: our own outgoing "You: ..." pushed back to us as a new teacher message.
    assert W.skip_conv("Claire\n\n09/30/2026\n\nYou: Mia means star")
    assert not W.skip_conv("Book Fair\n\nMs. Hughes: next week")


def test_first_run_baseline_no_push(tmp_path):
    # Guards: first deployment treating all history as new, flooding the owner with pushes and feeding it to the model.
    e = Env(tmp_path, data())
    assert e.run() == 0 and e.pushed == [] and e.summarized == []
    assert len(json.loads(e.state.read_text())["seen"]) == 3


def test_new_item_summarized_once_and_not_repeated(tmp_path):
    # Guards: new post not pushed / same post pushed again next round.
    e = Env(tmp_path, data())
    e.run()
    e.d = data(feed=FEED.replace("Post Feed", "Post Feed\nOct 25, 2026 9:00 AM\nPlease bring warm clothes Wednesday.\nComment"))
    assert e.run() == 0
    assert len(e.pushed) == 1 and "T" in e.pushed[0][0]
    body = e.pushed[0][1]
    assert "带毯子" in body and "截止:2026-10-29" in body and "可加日历" in body and "未自动写入" in body
    assert "Please bring warm clothes" in e.summarized[0][0]["text"]
    assert e.run() == 0 and len(e.pushed) == 1       # nothing new


def test_qwen_down_does_not_push_or_mark_seen(tmp_path):
    # Guards: pushing raw text when the model is unavailable, or swallowing unsummarized items as read.
    e = Env(tmp_path, data())
    e.run()
    e.d = data(feed=FEED.replace("Post Feed", "Post Feed\nOct 25, 2026 9:00 AM\nSecret teacher text\nComment"))
    e.qwen = False
    assert e.run() == 1 and e.pushed == []
    e.qwen = True
    assert e.run() == 0 and len(e.pushed) == 1       # caught up next round


def test_push_failure_retries_next_round(tmp_path):
    # Guards: marking read before the push succeeded, losing the notification forever.
    e = Env(tmp_path, data())
    e.run()
    e.d = data(feed=FEED.replace("Post Feed", "Post Feed\nOct 25, 2026 9:00 AM\nNew text\nComment"))
    e.push_status = "failed"
    assert e.run() == 1
    e.push_status = "succeeded"
    assert e.run() == 0 and len(e.pushed) == 2


def test_textless_feed_item_pushed_without_asking_model(tmp_path):
    # Guards: image-only posts fed to the model (nothing to summarize), or silently swallowed.
    e = Env(tmp_path, data())
    e.run()
    e.d = data(feed=FEED.replace("Post Feed", "Post Feed\nOct 25, 2026 9:00 AM\nComment"))
    assert e.run() == 0 and e.summarized == [] and "图片" in e.pushed[0][1]


def test_conversation_changed_pushes_full_text(tmp_path):
    # Guards: new conversation message (signature changed) not detected.
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    conv = {"sig": "B", "id": "conv.1", "full": "Ms. Morgan |10/24/2026 at 3:00 PM\n\n老师:周三带毯子"}
    e.d = data(convs=[conv], sigs=["B"])
    assert e.run() == 0 and len(e.pushed) == 1 and e.summarized[0][0]["kind"] == "消息"
    # API not read (only page text here) = signature not recorded, reopened next round for an API read; if that round
    # still fails, record it (reopen only once) and dedupe by content blocks.
    assert json.loads(e.state.read_text())["conv_sigs"] == []
    assert e.run() == 0 and len(e.pushed) == 1 and json.loads(e.state.read_text())["conv_sigs"] == ["B"]


def test_fetch_retries_then_alerts_after_three_rounds_once_per_day(tmp_path):
    # Guards: alerting on a single failed fetch right after the dedicated browser starts (false alarm); persistent failures
    # going unnoticed; or multiple alerts per day.
    e = Env(tmp_path, data())
    e.run()
    calls = []

    def flaky(known):
        calls.append(1)
        raise OSError("connection refused")
    e.fetch = flaky
    assert e.run() == 1 and len(calls) == 3 and e.pushed == []       # 3 retries; no alert on round 1
    assert e.run() == 1 and len(e.pushed) == 1 and "抓不到" in e.pushed[0][0]
    assert e.run() == 1 and len(e.pushed) == 1                        # no repeat alert on the same day


def test_login_expired_alerts_immediately_without_retry(tmp_path):
    # Guards: retrying blindly / not alerting when the login expired -> the watcher dies silently.
    e = Env(tmp_path, data())
    e.run()
    n = []

    def expired(known):
        n.append(1)
        raise W.FetchError("did not land on the feed page", "login")
    e.fetch = expired
    assert e.run() == 1 and len(n) == 1 and e.pushed == []     # no alert on round 1 (one-off glitch)
    assert e.run() == 1 and len(n) == 2 and "登录失效" in e.pushed[0][0]


def test_ops_alert_goes_to_alex_only_via_system_category(tmp_path, monkeypatch):
    # Guards: login-expired alert sent via the klasso category / without to=alex -> the spouse receives it too.
    import gideon.notifyclient as nc
    calls = []
    monkeypatch.setattr(nc, "push", lambda title, body, category, rid, **kw: calls.append((category, kw.get("to"))) or "succeeded")
    W.feishu_push("t", "b", "r", to="alex", category="klasso.ops")
    assert calls == [("klasso.ops", "alex")]
    from gideon import notifycat
    assert not notifycat.get("klasso.ops").notify_sam and not notifycat.get("klasso.ops").chat_id
    assert notifycat.get("klasso").chat_id == notifycat.get("exs").chat_id      # content goes to the "EXS" family group; ops alerts do not
    e = Env(tmp_path, W.FetchError("x", "login"))
    got = []
    e.fetch = lambda k: (_ for _ in ()).throw(W.FetchError("x", "login"))
    for _ in range(2):
        W.run(fetch=e.fetch, summarize=e.summarize, push=e.push, state_path=e.state, today=TODAY, sleep=lambda s: None,
              download=e.download, alert_push=lambda t, b, r: got.append(t) or "succeeded")
    assert len(got) == 1 and e.pushed == []                      # alerts go only through alert_push, never the family channel


def test_summarize_uses_standard_chain(monkeypatch):
    # Guards: pinning the chain to local-only again (family content is not special; standard chain applies).
    seen = {}

    def fake_run_agent(task, backends=None, chain=None):
        seen["chain"], seen["prompt"] = chain, task.prompt
        from gideon.agents.runner import AgentResult
        return AgentResult(ok=False)
    monkeypatch.setattr("gideon.agents.runner.run_agent", fake_run_agent)
    assert W.summarize_real([{"kind": "动态", "when": "x", "text": "hello"}], TODAY) is None
    assert seen["chain"] is None and "2026-10-25" in seen["prompt"] and "hello" in seen["prompt"]


def test_request_id_stable_for_same_batch():
    # Guards: the same batch producing a different request_id each round, defeating executor idempotency.
    a = [{"key": "a"}, {"key": "b"}]
    assert W.request_id_for(a) == W.request_id_for(list(reversed(a)))
    assert W.request_id_for(a) != W.request_id_for([{"key": "a"}])


def _ws_server(reply_text: str):
    """Loopback fake CDP server: after the handshake reads one (masked) frame and replies with one (unmasked) frame."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    got = {}

    def serve():
        c, _ = srv.accept()
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += c.recv(4096)
        c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
        h = c.recv(2)
        n = h[1] & 0x7F
        assert h[1] & 0x80, "client frames must be masked"
        mask = c.recv(4)
        payload = b""
        while len(payload) < n:
            payload += c.recv(n - len(payload))
        got["msg"] = bytes(b ^ mask[i % 4] for i, b in enumerate(payload)).decode()
        data_ = reply_text.encode()
        if len(data_) < 126:
            c.sendall(bytes([0x81, len(data_)]) + data_)
        else:
            c.sendall(bytes([0x81, 126]) + struct.pack(">H", len(data_)) + data_)
        c.close()
        srv.close()
    threading.Thread(target=serve, daemon=True).start()
    return srv.getsockname()[1], got


def test_cdp_websocket_roundtrip_masked_send_and_long_unmasked_recv():
    # Guards: unmasked client frames rejected by Chrome; long frames (>125 bytes, e.g. full page text) with misparsed length.
    long = json.dumps({"id": 1, "result": {"x": "漢" * 200}})
    port, got = _ws_server(long)
    ws = cdp.WS("127.0.0.1", port, "/devtools/page/x")
    ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate"}))
    assert json.loads(ws.recv())["result"]["x"] == "漢" * 200
    assert json.loads(got["msg"])["method"] == "Runtime.evaluate"
    ws.close()


# ---------------------------------------------------------------- image understanding

IMG1, IMG2 = "https://imaging.klasso.example/?url=a", "https://imaging.klasso.example/?url=b"
FEED_NEW = FEED.replace("Post Feed", "Post Feed\nOct 25, 2026 9:00 AM\nField trip Friday\nComment")


def with_images(e, urls, feed=FEED_NEW):
    e.d = data(feed=feed)
    e.d["feed_images"] = [{"ts": "Oct 25, 2026 9:00 AM", "urls": urls, "total": len(urls)}]


def test_feed_post_images_go_to_qwen_and_feishu_with_captions_and_kind_label(tmp_path):
    # Guards: images not passed to the model / push without images / captions misaligned / missing the "learning journey" label.
    e = Env(tmp_path, data())
    e.run()
    with_images(e, [IMG1, IMG2])
    e.summarize_orig = e.summarize

    def summ(items, today, images=()):
        e.images_seen = list(images)
        return {"title": "秋游", "summary": "周五秋游", "todo": [], "deadline": "", "calendar": "", "images": ["通知单:带午餐", "孩子们在摘南瓜"]}
    e.summarize = summ
    assert e.run() == 0
    assert len(e.images_seen) == 2 and all(p.name.startswith(("0", "1")) for p in e.images_seen)
    assert "学习旅程" in e.pushed[0][0]
    assert [c for _, c in e.pushed_images] == ["通知单:带午餐", "孩子们在摘南瓜"]


def test_images_removed_from_fetch_means_no_images_sent(tmp_path):
    # Guards: summarize treated as having images when the fetch has none / push carries empty images.
    e = Env(tmp_path, data())
    e.run()
    e.d = data(feed=FEED_NEW)
    assert e.run() == 0 and e.images_seen == [] and e.pushed_images == []


def test_qwen_down_with_images_pushes_unreadable_notice_not_original(tmp_path):
    # Guards: pushing raw text / images when the model is unavailable; or silently swallowing (nobody knows images went unread).
    e = Env(tmp_path, data(), qwen=False)
    e.run()
    with_images(e, [IMG1, IMG2])
    assert e.run() == 0
    t, b, _ = e.pushed[0]
    assert "2 张新图未能读" in t and "Field trip" not in b and e.pushed_images == []
    st = json.loads(e.state.read_text())                           # only a generic notice pushed, content not -> gmail does not treat it as evidence
    assert st["unpushed"] and set(st["unpushed"]) <= set(st["seen"]) | set(st["msg_seen"])
    assert e.run() == 0 and len(e.pushed) == 1                     # already notified, no repeats


def test_download_failure_still_summarizes_text_and_says_images_missing(tmp_path):
    # Guards: all image downloads fail yet the model is asked anyway (hallucination), or the owner is not told images are missing.
    e = Env(tmp_path, data())
    e.run()
    with_images(e, [IMG1])
    e.bad_urls = {IMG1}
    assert e.run() == 0 and e.images_seen == []
    # has text: still summarize it; missing images are mentioned in the body
    assert "没下载到" in e.pushed[0][1]
    st = json.loads(e.state.read_text())                           # images not fully pushed -> gmail does not treat it as evidence
    assert st["unpushed"]


def test_conversation_images_and_wrong_caption_count_not_misaligned(tmp_path):
    # Guards: force-pairing when the caption count differs from the image count, attaching captions to the wrong images.
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    conv = {"sig": "B", "id": "conv.1", "full": "Ms. Morgan |10/24/2026 at 3:00 PM\n\n老师:见附图", "images": [IMG1, IMG2]}
    e.d = data(convs=[conv], sigs=["B"])

    def summ(items, today, images=()):
        e.images_seen = list(images)
        return {"title": "通知", "summary": "S", "images": ["只有一条说明"]}
    e.summarize = summ
    assert e.run() == 0
    assert len(e.pushed_images) == 2 and all("没读出" in c for _, c in e.pushed_images)
    assert e.pushed[0][0].startswith("Klasso·消息")


def test_attach_feed_images_by_timestamp_and_occurrence():
    # Guards: images of two posts with the same timestamp getting mixed up.
    items = W.parse_feed(FEED.replace("Oct 19, 2026 11:23 AM", "Oct 23, 2026 4:50 PM"))
    W.attach_feed_images(items, [{"ts": "Oct 23, 2026 4:50 PM", "urls": ["u1"], "total": 4},
                                 {"ts": "Oct 23, 2026 4:50 PM", "urls": ["u2"], "total": 1}])
    assert items[0]["images"] == ["u1"] and items[1]["images"] == ["u2"] and items[0]["images_total"] == 4


def test_download_images_only_klasso_https_and_real_images(tmp_path):
    # Guards: page content can lure us into fetching arbitrary URLs (SSRF); HTML / error pages fed to the model as images.
    calls = []

    def get(u):
        calls.append(u)
        return b"<html>" if u.endswith("bad") else b"\xff\xd8jpegdata"
    out = W.download_images(["http://evil.example/x.jpg", "https://imaging.klasso.example/?bad", IMG1], tmp_path, get=get)
    assert calls == ["https://imaging.klasso.example/?bad", IMG1] and len(out) == 1 and out[0].suffix == ".jpg"


def test_summarize_real_sends_images_on_standard_chain(monkeypatch, tmp_path):
    # Guards: images not placed in AgentTask.images, or the chain pinned to local-only again.
    seen = {}

    def fake_run_agent(task, backends=None, chain=None):
        seen["chain"], seen["images"], seen["prompt"] = chain, task.images, task.prompt
        from gideon.agents.runner import AgentResult
        return AgentResult(ok=False)
    monkeypatch.setattr("gideon.agents.runner.run_agent", fake_run_agent)
    p = tmp_path / "a.jpg"
    p.write_bytes(b"\xff\xd8x")
    assert W.summarize_real([{"kind": "消息", "when": "", "text": "hi"}], TODAY, [p]) is None
    assert seen["chain"] is None and seen["images"] == (str(p),) and "随附 1 张图片" in seen["prompt"]
    assert "action" in seen["prompt"] or "要做的事" in seen["prompt"]


class FakePage:
    def __init__(self):
        self.page = 0
        self.clicks = 0

    def evaluate(self, js):
        if "page-indicator" in js:
            return json.dumps([{"idx": 2, "ts": "Oct 19, 2026 11:23 AM", "urls": ["u0"], "total": 3}])
        return json.dumps([f"u{i}" for i in range(self.page + 1)])

    def click(self, expr):
        assert ":next-page" in expr
        self.clicks += 1
        self.page += 1


def test_carousel_pages_are_walked_to_collect_all_images():
    # Guards: carousel yields only the first image ("1 / 4" sees one image).
    pg = FakePage()
    rows = W.collect_feed_images(pg, sleep=lambda s: None)
    assert rows == [{"ts": "Oct 19, 2026 11:23 AM", "urls": ["u0", "u1", "u2"], "total": 3}] and pg.clicks == 2


def test_feishu_push_goes_through_owner_push_with_category_and_images(tmp_path):
    # Guards: klasso talking to Feishu directly again (bypassing the category table); category / images / dedupe key lost.
    p = tmp_path / "a.jpg"
    p.write_bytes(b"\xff\xd8x")
    calls = []

    def fake_push(title, body, category, rid, **kw):
        calls.append((title, body, category, rid, kw))
        return "succeeded"
    assert W.feishu_push("T", "B", "rid", [(p, "南瓜")], push=fake_push) == "succeeded"
    t, b, cat, rid, kw = calls[0]
    assert (t, b, cat, rid) == ("T", "B", "klasso", "rid") and kw["images"] == [(p, "南瓜")]
    assert kw["service"] == "klasso-watch" and kw["real"] is False


def test_feishu_push_passes_real_flag_and_exs_category(tmp_path):
    calls = []
    W.feishu_push("T", "B", "rid", real=True, to="alex", category="exs",
                  push=lambda *a, **k: calls.append((a[2], k)) or "failed")
    assert calls == [("exs", {"service": "exs-watch", "images": [], "to": "alex", "real": True})]


def test_no_direct_feishu_connection_left_in_watch():
    # Guards: someone re-adding a direct Feishu call (Feishu() / send_post).
    src = Path(W.__file__).read_text(encoding="utf-8")
    assert "connectors.feishu" not in src and "send_post" not in src


def test_caption_prefix_not_doubled():
    # Guards: the model already wrote the "图1:" (image 1:) prefix and the push adds another, doubling it.
    assert W.captions_for({"images": ["图1:南瓜", "图 2、小星星"]}, 2) == ["南瓜", "小星星"]


def test_logo_only_images_without_text_are_dropped_and_not_pushed(tmp_path):
    # Guards: not judging whether an image is informative -> logos get pushed.
    e = Env(tmp_path, data())
    e.run()
    with_images(e, [IMG1], feed=FEED.replace("Post Feed", "Post Feed\nOct 25, 2026 9:00 AM\nComment"))
    e.summarize = lambda items, today, images=(): {"title": "x", "summary": "x", "images": [{"useful": False, "caption": "Microsoft logo"}]}
    assert e.run() == 0
    assert e.pushed == [] and e.pushed_images == []
    st = json.loads(e.state.read_text())
    assert [k for k in st["seen"] if k.startswith("feed:Oct 25")] and all(k in st["unpushed"] for k in st["seen"] if k.startswith("feed:Oct 25"))  # not pushed -> gmail does not treat it as evidence
    assert e.run() == 0 and e.pushed == []                         # marked seen, not re-judged


def test_useless_images_filtered_but_text_post_still_pushed(tmp_path):
    e = Env(tmp_path, data())
    e.run()
    with_images(e, [IMG1, IMG2])
    e.summarize = lambda items, today, images=(): {"title": "秋游", "summary": "周五秋游", "images": [
        {"useful": False, "caption": "图1:贴纸"}, {"useful": True, "caption": "图2:通知单:带午餐"}]}
    assert e.run() == 0
    assert [c for _, c in e.pushed_images] == ["通知单:带午餐"] and len(e.pushed) == 1


def test_same_notice_in_two_conversations_pushed_once_across_rounds(tmp_path):
    # Guards: no cross-conversation dedupe by content hash -> Book Fair pushed once per conversation.
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    body = "Book Fair is next week, Mon-Fri in the library. Please bring a bag."
    hdr = "EXS Office |10/24/2026 at 9:00 AM\n\n"
    c1 = {"sig": "S1", "id": "conv.1", "full": "EXS Parents\n\n" + hdr + body, "images": []}
    c2 = {"sig": "S2", "id": "conv.2", "full": "K2 Class\n\n" + hdr + body, "images": []}
    e.d = data(convs=[c1, c2], sigs=["S1", "S2"])
    assert e.run() == 0 and len(e.pushed) == 1
    c3 = {"sig": "S3", "id": "conv.3", "full": "Another\n\n" + hdr + body, "images": []}
    e.d = data(convs=[c3], sigs=["S1", "S2", "S3"])
    assert e.run() == 0 and len(e.pushed) == 1


def _conv(full, sig="S", images=()):
    return {"sig": sig, "id": "conv.K2", "full": full, "images": list(images)}


M1 = "Claire Morgan |10/24/2026 at 4:10 PM\n\nClaire: Hi K2 Families, our October newsletter is ready.\n\n5:00 PM"
M2_BODY = "Claire: Parent-teacher meetings are on Oct 29 and 30."
M2 = "Claire Morgan |10/25/2026 at 9:05 AM\n\n" + M2_BODY


def _round(e, full, sig, n_img=0):
    e.d = data(convs=[_conv(full, sig, [f"https://imaging.klasso.example/{i}" for i in range(n_img)])], sigs=[sig])
    assert e.run() == 0


def test_conv_drift_images_and_new_message(tmp_path):
    # Guards: key includes list signature / image count (7->6 triggers a re-push), or the whole conversation goes to the model
    # when one message is added.
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    _round(e, M1, "S5pm", 7)
    _round(e, M1.replace("5:00 PM", "Sat"), "SSat", 6)
    assert len(e.pushed) == 1
    _round(e, M1 + "\n\n" + M2, "S2")
    assert len(e.pushed) == 2 and "Parent" in e.summarized[-1][0]["text"] and "newsletter" not in e.summarized[-1][0]["text"]


def test_conv_forget_one_message_key_pushes_only_that_one(tmp_path):
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    _round(e, M1 + "\n\n" + M2, "S1")
    st = json.loads(e.state.read_text())
    st["msg_seen"] = [k for k in st["msg_seen"] if not k.startswith(("conv.K2:" + W._h(M2_BODY), "conv.K2:id:Claire Morgan|9:05AM"))
                      and not (k.startswith("conv.K2:dt:claire morgan|") and "|9:05AM~" in k)]   # forget block keys + stable identities (including dated ones)
    st["content_seen"] = []
    e.state.write_text(json.dumps(st))
    _round(e, M1 + "\n\n" + M2, "S1")
    assert len(e.pushed) == 2 and "newsletter" not in e.summarized[-1][0]["text"]


def test_conv_header_drift_not_repushed(tmp_path):
    # Guards: the message header (sender |Yesterday at 5:00 PM 1 / 2 View Original) treated as a content block ->
    # "Yesterday" becomes a date / the counter changes, the header block key changes -> the same newsletter re-pushed.
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    body = "Hi K2 Families,\n\nOur October newsletter is ready with classroom highlights.\n\nMany blessings,"
    _round(e, f"Claire Morgan |Yesterday at 5:00 PM 1 / 2 View Original\n\n{body}", "S1", 7)
    _round(e, f"Claire Morgan |10/25/2026 at 5:00 PM 1 / 3 View Original\n\n{body}", "S2", 6)
    _round(e, f"Claire Morgan |Sat at 5:00 PM\n\n{body}", "S3", 6)
    assert len(e.pushed) == 1


def test_conv_header_regex_matches_live_sample():
    # real captured headers; removing the _HEADER check -> fails
    assert W.conv_blocks("Claire Morgan |09/16/2026 at 3:53 PM\n\nHello K2 Families, photos today.") == [
        (W.conv_blocks("Hello K2 Families, photos today.")[0][0], "Hello K2 Families, photos today.")]


# ---- conversation images belong to message blocks; old blocks' images do not ride along with new messages
OLD_MSG = "Welcome to K2!\n\nSeptember newsletter: volunteers needed, pumpkin patch trip, Welcome board."
NEW_MSG = "Nora Jones covers on Wednesday, and Thursday is Family Morning, please arrive at 8:30."
OLD_G = {"text": "Claire |09/20/2026 at 5:00 PM\n\n" + OLD_MSG, "urls": ["https://imaging.klasso.example/old1", "https://imaging.klasso.example/old2"]}
NEW_G = {"text": "Nora Jones |10/27/2026 at 5:33 PM\n\n" + NEW_MSG, "urls": ["https://imaging.klasso.example/new1", "https://imaging.klasso.example/new2"]}


def _replay(tmp_path, groups):
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    st = json.loads(e.state.read_text())
    st["msg_seen"] = [f"conv.1:{k}" for k, _ in W.conv_blocks(OLD_MSG)]       # old blocks already pushed
    e.state.write_text(json.dumps(st))
    e.d = data(convs=[{"sig": "B", "id": "conv.1", "full": OLD_G["text"] + "\n\n" + NEW_G["text"], "images": groups}], sigs=["B"])
    return e


def test_only_new_block_text_and_its_own_images_go_out(tmp_path):
    # Guards: attaching all conversation images to the push unit (no block_images filter) -> 2 old images go to the model / push.
    e = _replay(tmp_path, [OLD_G, NEW_G])
    got = []
    orig = e.summarize

    def summ(items, today, images=()):
        got.extend(p.read_bytes()[2:].decode()[-4:] for p in images)
        return orig(items, today, images)
    e.summarize = summ
    assert e.run() == 0
    assert got == ["new1", "new2"]
    assert len(e.pushed_images) == 2
    text = e.summarized[0][0]["text"]
    assert "Nora Jones" in text and "pumpkin patch" not in text and "Welcome" not in text


def test_ungrouped_or_legacy_images_not_sent_when_old_blocks_exist(tmp_path):
    e = _replay(tmp_path, [{"text": "", "urls": ["https://imaging.klasso.example/x"]}])
    assert e.run() == 0 and e.images_seen == []
    (tmp_path / "b").mkdir()
    e = _replay(tmp_path / "b", ["https://imaging.klasso.example/legacy"])
    assert e.run() == 0 and e.images_seen == []


def test_block_images_unit():
    blocks = W.conv_blocks(OLD_MSG + "\n\n" + NEW_MSG)
    allb = [(f"c:{k}", b) for k, b in blocks]
    new = {k for k, b in allb if "Nora" in b}
    assert W.block_images([OLD_G, NEW_G], allb, new) == NEW_G["urls"]
    assert W.block_images(["u"], allb, new) == []
    assert W.block_images(["u"], allb, {k for k, _ in allb}) == ["u"]


def test_every_scan_feeds_school_cache_including_baseline(tmp_path, monkeypatch):
    # Guards: content seen by the watcher (including the first baseline) not written to the school content cache.
    got = []
    monkeypatch.setattr(W, "_cache", lambda items, today: got.append([it["key"] for it in items]))
    e = Env(tmp_path, data())
    e.run()
    assert got and len(got[0]) == 3


# ---- Klasso pushes only new content -- end-to-end invariant (replay of conversation snapshots)
from pathlib import Path
FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "conv_k2_2026-10-29.json").read_text())


def _fx_bubble(m):
    return m["header"] + "\n\n" + m["text"]


def _fx_groups(msgs):
    return [{"text": _fx_bubble(m), "urls": m["urls"]} for m in msgs if m["urls"]]


def _fxconv_data(msgs, sig):
    full = "\n\n".join(_fx_bubble(m) for m in msgs)
    return data(convs=[{"sig": sig, "id": "conv.k2", "full": full, "images": _fx_groups(msgs)}], sigs=[sig])


def _fx_round(tmp_path, msgs, sig, e=None):
    if e is None:
        e = Env(tmp_path, _fxconv_data(FIXTURE["old"], "S0"))
        assert e.run() == 0                                  # first round: build baseline
    e.d = _fxconv_data(msgs, sig)
    return e


def test_text_only_new_message_pushes_zero_images_even_in_old_image_container(tmp_path):
    # Guards: attaching a whole image group because its container holds any new block / pushing all old conversation images
    # with a new message (e.g. a text-only announcement carrying 3 old images).
    old, texty = FIXTURE["old"], FIXTURE["msgs"][2]
    e = _fx_round(tmp_path, old, "S1")
    e.run()                                                  # second round (no change)
    e.d = _fxconv_data(old + [texty], "S2")
    assert e.run() == 0
    assert len(e.summarized) == 1 and e.images_seen == [] and e.pushed_images == []
    assert "Educational Assistants" in e.summarized[0][0]["text"] and "newsletter" not in e.summarized[0][0]["text"]   # old blocks: not even their text goes to the model


def test_new_image_message_pushes_only_its_own_images(tmp_path):
    # Guards: a new message with images also carrying old messages' images, or losing its own.
    old, texty, pic = FIXTURE["old"], FIXTURE["msgs"][2], FIXTURE["msgs"][3]
    e = _fx_round(tmp_path, old, "S1")
    e.run()
    e.d = _fxconv_data(old + [texty], "S2")
    e.run()
    e.d = _fxconv_data(old + [texty, pic], "S3")
    got, orig = [], e.summarize

    def summ(items, today, images=()):
        got.extend(p.read_bytes()[2:].decode()[-4:] for p in images)
        return orig(items, today, images)
    e.summarize = summ
    assert e.run() == 0
    assert len(e.pushed_images) == 2
    assert got == ["fam1", "fam2"]


def test_replay_many_rounds_with_signature_and_header_drift_never_pushes_old_images(tmp_path):
    # Guards: list signature drift / header "|3:00 PM" -> "|Yesterday at 3:00 PM" treated as a new block -> whole thread + old images re-pushed.
    msgs = FIXTURE["old"] + FIXTURE["msgs"]
    e = Env(tmp_path, _fxconv_data(msgs, "S0"))
    assert e.run() == 0
    for i, sig in enumerate(["Sat", "Sun", "5:00 PM"], 1):
        drift = [dict(m, header=m["header"].replace("|3:00 PM", "|Yesterday at 3:00 PM")) for m in msgs] if i == 2 else msgs
        e.d = _fxconv_data(drift, sig)
        e.pushed, e.pushed_images, e.images_seen = [], [], []
        assert e.run() == 0 and e.pushed == [] and e.pushed_images == []


def test_mixed_bubble_old_and_new_blocks_or_image_only_bubble_sends_no_image():
    # Guards: still sending images when an old message was edited (old and new blocks mixed) / image-only bubble (position
    # unclear) -- when unsure, do not send.
    a = "Claire |10/20/2026 at 4:00 PM\n\nFirst paragraph old text here.\n\nSecond paragraph newly added text."
    blocks = [(f"c:{k}", b) for k, b in W.conv_blocks(a)]
    new = {k for k, b in blocks if "newly" in b}
    assert W.block_images([{"text": a, "urls": ["u"]}], blocks, new) == []
    assert W.block_images([{"text": "Claire |10/20/2026 at 4:00 PM", "urls": ["u"]}], blocks, new) == []


def test_header_with_bare_time_is_not_a_content_block():
    # Guards: "Claire |3:00 PM\n1 / 2" treated as a content block, then as a new block the next day as "Yesterday at ...".
    assert W.conv_blocks("Claire Morgan |3:00 PM\n1 / 2\n\nHello K2 Families, thanks.") == W.conv_blocks("Hello K2 Families, thanks.")
    assert W.conv_blocks("Claire Morgan |11:28 AM (edited)\n\nDear K2 Families, hi.") == W.conv_blocks("Dear K2 Families, hi.")


# ---- announcement "content missing" shells: not pushed, not marked read; stable identity, replay of three captures pushes once
SHELL_1 = "Emma Clark |Yesterday at 10:48 PM\n\nAnnouncement"
SHELL_2 = "Emma Clark |10/29/2026 at 10:48 PM 1 / 1\n\nAnnouncement\n\nReply privately"
FULL_ANN = "Emma Clark |Yesterday at 10:48 PM\n\nK2 Christmas song practice: the Christmas concert is on Dec 18, please practice at home."


def _ann_round(e, full, sig):
    e.d = data(convs=[{"sig": sig, "id": "conv.ann", "full": full, "images": []}], sigs=[sig])
    return e.run()


def test_shell_only_announcement_not_pushed_not_marked_seen_and_refetched(tmp_path):
    # Guards: without the strip_shell check the shell goes to the model / push; or the shell's sig enters conv_sigs (not re-fetched).
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    assert _ann_round(e, SHELL_1, "S1") == 0
    assert e.pushed == [] and e.summarized == []
    st = json.loads(e.state.read_text())
    assert "S1" not in st["conv_sigs"] and st["shell_counts"] == {"conv.ann": 1} and not st["msg_seen"]


def test_shell_then_full_body_pushes_normally(tmp_path):
    # Guards: shell marked read / shell sig in conv_sigs -> nothing pushed even once the body loads.
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    _ann_round(e, SHELL_1, "S1")
    _ann_round(e, FULL_ANN, "S1")
    assert len(e.pushed) == 1 and "Christmas" in e.summarized[0][0]["text"]
    assert json.loads(e.state.read_text())["shell_counts"] == {}


def test_replay_478_499_507_pushes_only_the_full_text_once(tmp_path):
    # Guards: dedupe by whole-block hash (shell / full text each new) -> pushed 3 times; shell pushed after full text was pushed.
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    _ann_round(e, SHELL_1, "S478")
    _ann_round(e, FULL_ANN, "S499")
    _ann_round(e, SHELL_2, "S507")
    _ann_round(e, SHELL_2.replace("Announcement\n\nReply privately", "Announcement"), "S508")
    assert len(e.pushed) == 1 and "Christmas" in e.summarized[0][0]["text"]


def test_same_message_stable_identity_not_repushed_when_body_differs(tmp_path):
    # Guards: without the stable ident, same sender + time with a differently loaded (truncated) body is pushed as new.
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    _ann_round(e, FULL_ANN, "S1")
    _ann_round(e, "Emma Clark |10/29/2026 at 10:48 PM\n\nK2 Christmas song practice: the Christmas concert", "S2")
    assert len(e.pushed) == 1


def test_shell_for_three_rounds_alerts_owner_only_not_family(tmp_path):
    # Guards: without the SHELL_ALERT_AFTER alert there is no ops notice; or the notice goes via the family push.
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    alerts = []
    for i in range(3):
        e.d = data(convs=[{"sig": f"S{i}", "id": "conv.ann", "full": SHELL_1, "images": []}], sigs=[f"S{i}"])
        e.run(alert_push=lambda t, b, r: alerts.append(t) or "succeeded")
    assert e.pushed == [] and len([a for a in alerts if "正文" in a]) == 1


def test_header_date_variants_recognized_title_only_is_not_a_message():
    # Guards: unrecognised header = scraping fallback treats it as an empty shell -- recognising only "X at" and
    # "MM/DD/YYYY at" turns real messages in "Nov 7, 2026 1:30 PM" / "Nov 7 at 1:30 PM" format into shells; or a right
    # pane with only "Messages" / the conversation name counted as having messages.
    for hdr in ("Claire Morgan |Yesterday at 5:00 PM 1 / 2 View Original", "Teacher A |10/20/2026 at 4:00 PM", "Ms. Morgan |5:00 PM",
                "Claire Morgan | Nov 7, 2026 1:30 PM", "Claire Morgan |Nov 7 at 1:30 PM"):
        assert W.conv_has_messages(f"Messages\n\n{hdr}\n\nPlease bring a hat tomorrow."), hdr
    for page in ("Messages", "Messages\n\nGrace Young\n(Teacher of Mia)", "Book Fair | Mon-Fri 9:00 AM\n\nin the library"):
        assert not W.conv_has_messages(page), page
    assert W.drop_preamble("Messages\n\nK2 Class\n\nMs. Morgan |5:00 PM\n\nhat") == "Ms. Morgan |5:00 PM\n\nhat"


def test_strip_shell_unit_short_cjk_message_is_not_shell():
    assert W.strip_shell("老师:周三带毯子")[2] == 0
    assert W.strip_shell("Announcement")[2] == 1 and W.strip_shell(SHELL_1)[2] == 1
    assert W.strip_shell(SHELL_1 + "\n\n" + FULL_ANN.replace("10:48", "10:50"))[2] == 1


def test_summarize_with_images_falls_to_codex_when_qwen_limited(monkeypatch, tmp_path):
    # When the local model is rate-limited, Klasso image summaries fall to the next tier (images passed as images);
    # fails if the runner skips cloud tiers for images.
    import json as _json
    from gideon.agents import runner as AR
    got = {}

    class Limited:
        def run(self, task, **kw):
            return AR.Attempt("qwen", "rate_limited", "busy"), ""

    class FakeCodex:
        def run(self, task, **kw):
            got["images"] = [Path(p).read_bytes() for p in task.images]
            got["in_cwd"] = all(Path(p).parent == Path(kw["cwd"]) for p in task.images)
            return AR.Attempt("codex", "ok"), _json.dumps({"title": "T", "summary": "S", "images": [{"useful": True, "caption": "c"}]})

    class NoClaude:
        def run(self, task, **kw):
            raise AssertionError("should not reach Claude")
    monkeypatch.setattr(AR, "default_backends", lambda run=None: {"qwen": Limited(), "codex": FakeCodex(), "claude": NoClaude()})
    p = tmp_path / "a.jpg"
    p.write_bytes(b"\xff\xd8photo")
    out = W.summarize_real([{"kind": "消息", "when": "", "text": "hi"}], TODAY, [p])
    assert out and out["title"] == "T" and got["images"] == [b"\xff\xd8photo"] and got["in_cwd"]
    assert p.exists()                                     # original untouched; only the temp copy is deleted after use


def test_image_text_transcribed_cached_and_archived(tmp_path, monkeypatch):
    # Guards: attached images of announcements not transcribed / transcript not in the cache entry / original not archived to
    # the NAS (e.g. a library-day schedule only exists in an attached image).
    e = Env(tmp_path, data())
    e.run()
    with_images(e, [IMG1, IMG2])
    cached, arch, asked = [], [], []
    monkeypatch.setattr(W, "_cache", lambda items, today: cached.append(items))

    def tr(paths, ctx=""):
        asked.append(len(paths))
        return "【图1】Library Day | K: Tuesday"
    assert e.run(transcribe=tr, archive=lambda key, paths: arch.append((key, len(paths))) or "d1") == 0
    assert asked == [2] and arch and arch[0][1] == 2
    assert any("Tuesday" in it.get("image_text", "") for items in cached for it in items)


def test_image_text_failure_does_not_block_push(tmp_path, monkeypatch):
    e = Env(tmp_path, data())
    e.run()
    with_images(e, [IMG1])
    monkeypatch.setattr(W, "_cache", lambda items, today: None)
    assert e.run(transcribe=lambda paths, ctx="": "") == 0
    assert e.pushed


def test_render_keeps_org_names_english():
    # Guards: render skipping proper_nouns, so the literal Chinese rendering of a venue name gets pushed.
    t, b = W.render({"title": "示例市椭圆滑冰课报名", "summary": "示例市椭圆的学习滑冰"}, 1)
    assert "Example City Oval" in t and "Learn to Skate" in b and "示例市" not in t + b


def test_parse_feed_photo_only_post_body_is_empty_not_like():
    # Guards: the footer "Like" button text enters the body -> the model narrates a photo-only post as "the teacher liked something".
    t = "Nov 5, 2026 2:05 PM\nK2 (2026-2027)\nLike\nComment\nMia Smith\n1 / 1"
    items = W.parse_feed(t)
    assert len(items) == 1 and items[0]["text"] == ""


# ---- pre-send self-check replay (captured innerText + FEED_IMG_JS shape, signatures anonymised)
def _fx1105():
    fx = json.loads((HERE / "fixtures" / "feed_1105.json").read_text())
    old = fx["feed"][fx["feed"].index("Oct 23, 2026 4:50 PM") - len("Mia Smith\n"):]
    return fx, "Post Feed\n" + old


def _replay_1105(tmp_path, alerts, img_assets=()):
    fx, old_feed = _fx1105()
    e = Env(tmp_path, data(feed=old_feed))
    e.run()                                              # baseline: only October posts
    if img_assets:
        st = json.loads(e.state.read_text())
        st["img_assets"] = list(img_assets)
        e.state.write_text(json.dumps(st))
    e.d = data(feed=fx["feed"])
    e.d["feed_images"] = fx["feed_images"]                # 11-05 2:05 PM (body is only button text) + 11-03 song activity, 1 image each
    shots, seen_items = [], []

    def push(t, b, rid, images=()):
        shots.append((t, b, list(images)))
        return "succeeded"

    def summ(items, today, images=()):
        seen_items.append((items, list(images)))
        return {"title": "T", "summary": "S", "todo": [], "deadline": "", "calendar": "", "images": ["孩子在做手工"] * len(images)}
    rc = W.run(fetch=e.fetch, summarize=summ, push=push, state_path=e.state, today=date(2026, 11, 5), sleep=lambda s: None,
               download=e.download, alert_push=lambda t, b, rid: (alerts.append((t, b)), "succeeded")[1])
    return rc, shots, seen_items


def test_replay_1105_image_only_post_pushes_one_image_no_like_text(tmp_path):
    # Guards: button text "Like/Comment" in the model's text / a "like" pushed / image count != 1.
    alerts: list = []
    rc, shots, seen_items = _replay_1105(tmp_path, alerts)
    assert rc == 0 and alerts == []
    assert len(seen_items) == 2 and all(len(imgs) == 1 for _, imgs in seen_items)
    by_when = {items[0]["when"]: items[0] for items, _ in seen_items}
    assert by_when["Nov 5, 2026 2:05 PM"]["text"] == ""            # image-only unit: no text for the model
    assert "Like" not in by_when["Nov 3, 2026 11:20 AM"]["text"] and "Comment" not in by_when["Nov 3, 2026 11:20 AM"]["text"]
    assert len(shots) == 2 and all(len(x[2]) == 1 for x in shots)
    assert all("赞" not in t + b and "Like" not in b for t, b, _ in shots)


def test_meaningful_text_ignores_buttons_and_keeps_real_words():
    # Guards: buttons / folder tags / emoji treated as body, or real sentences swallowed as buttons.
    assert not W.meaningful_text("Like\nComment\nEveryone\nK2 (2026-2027)\nTagged Folders\n❤️\n")
    assert W.meaningful_text("Like\nField trip Friday")


def test_replay_1105_ledger_misfiltered_image_alerts_alex_and_does_not_push_family(tmp_path):
    # Guards: page has 1 image but the ledger filters it to 0 and the family is still pushed (or it is silently marked read).
    fx, _ = _fx1105()
    asset = W.A.asset_id(fx["feed_images"][0]["urls"][0])
    assert asset
    alerts: list = []
    rc, shots, seen_items = _replay_1105(tmp_path, alerts, img_assets=[asset])
    assert len(shots) == 1 and len(shots[0][2]) == 1 and len(seen_items) == 1      # 11-03 pushed as usual, 11-05 blocked
    assert seen_items[0][0][0]["when"] == "Nov 3, 2026 11:20 AM"
    assert len(alerts) == 1 and "有图但要推的图为 0" in alerts[0][0] and "1 张图" in alerts[0][1]
    # The blocked item goes into unpushed (gmail still falls back for its Klasso notification mail, not treated as pushed).
    st = json.loads((tmp_path / "seen.json").read_text())
    assert st["unpushed"] and all(k in st["seen"] or k.startswith("sent:") for k in st["unpushed"])


# ---- notification = pointer (a "Peace" drawing post followed by an empty "Mia's item was updated" card)
PEACE_URL = ("https://imaging.klasso.example/?url=http%3A%2F%2Fmagiccam-assets-us-west-2.s3.amazonaws.com%2Fus-2%2Fa%2Fb%2Fpeace-1105.jpg"
             "%3A%3A%3A1%3A%3A%3A1%3A%3A%3A1%3A%3A%3Asig.jpg&w=1080&h=1080&mode=clip")
PEACE = ("Mia Smith\nNov 5, 2026 4:29 PM\n\nTagged Folders\n\nK2 (2026-2027)\n"
         " Claire Morgan Peace: I can draw what peace looks like to me.\n\n{extra}Like\nComment\n")


def _peace_feed(extra=""):
    fx, _ = _fx1105()
    return fx["feed"].replace("Post Feed\n", "Post Feed\n" + PEACE.format(extra=extra), 1), fx["feed_images"]


def _notif(*lines):
    return "Notifications\nThursday, Nov 5\n" + "".join(f"\t{ln}\na few minutes ago\n" for ln in lines)


class _Pair:
    """Captured shape: baseline = feed + notifications before that afternoon; each later round swaps feed / notifications
    and records pushes and logs."""
    def __init__(self, tmp_path, monkeypatch):
        fx, _ = _fx1105()
        self.e = Env(tmp_path, data(feed=fx["feed"], notif=_notif()))
        self.e.d["feed_images"] = fx["feed_images"]
        self.e.run()                                     # baseline
        self.logs: list[str] = []
        monkeypatch.setattr(W, "tprint", lambda *a, **k: self.logs.append(" ".join(map(str, a))))
        self.shots: list = []
        self.summ: list = []

    def round(self, feed, notif, imgs, at=None):
        self.e.d = data(feed=feed, notif=notif)
        self.e.d["feed_images"] = imgs

        def push(t, b, rid, images=()):
            self.shots.append((t, b, list(images)))
            return "succeeded"

        def summ(items, today, images=()):
            self.summ.append((items, list(images)))
            return {"title": "T", "summary": "S", "todo": [], "deadline": "", "calendar": "", "images": ["孩子画的和平"] * len(images)}
        n0 = len(self.shots)
        rc = W.run(fetch=self.e.fetch, summarize=summ, push=push, state_path=self.e.state, today=date(2026, 11, 5), sleep=lambda s: None,
                   download=self.e.download, alert_push=lambda t, b, rid: "succeeded", **({"now": lambda: at} if at else {}))
        assert rc == 0
        return self.shots[n0:]


def test_replay_1105_item_updated_in_same_round_as_post_is_not_pushed(tmp_path, monkeypatch):
    # Guards: notification not resolved to its target post ("Mia’s item was updated." pushes another empty card).
    p = _Pair(tmp_path, monkeypatch)
    feed, imgs = _peace_feed()
    imgs = [{"ts": "Nov 5, 2026 4:29 PM", "urls": [PEACE_URL], "total": 1}] + imgs
    shots = p.round(feed, _notif("Mia’s item was updated."), imgs)
    assert [s[0].split(":")[0] for s in shots] == ["Klasso·学习旅程"] and len(shots[0][2]) == 1      # only the post itself is pushed
    assert any("not pushed" in ln and "item was updated" in ln for ln in p.logs)
    assert p.round(feed, _notif("Mia’s item was updated."), imgs) == []                            # no catch-up push next round either


def test_item_updated_next_round_for_already_pushed_unchanged_post_is_not_pushed(tmp_path, monkeypatch):
    # Guards: the post was pushed and is unchanged, yet a one-round-late "updated" notification pushes an empty card.
    p = _Pair(tmp_path, monkeypatch)
    feed, imgs = _peace_feed()
    imgs = [{"ts": "Nov 5, 2026 4:29 PM", "urls": [PEACE_URL], "total": 1}] + imgs
    assert len(p.round(feed, _notif(), imgs)) == 1
    assert p.round(feed, _notif("Mia’s item was updated."), imgs) == []
    assert any("not found" in ln or "nothing new" in ln for ln in p.logs)


def test_new_comment_notification_pushes_only_the_new_comment(tmp_path, monkeypatch):
    # Guards: a comment notification pushes the whole post (incl. the teacher's caption), or the new comment is not pushed;
    # or the target post's photo is not attached (attach again for reference even if pushed before).
    p = _Pair(tmp_path, monkeypatch)
    feed, imgs = _peace_feed()
    imgs = [{"ts": "Nov 5, 2026 4:29 PM", "urls": [PEACE_URL], "total": 1}] + imgs
    p.round(feed, _notif(), imgs)
    feed2, _ = _peace_feed(extra="Claire Morgan Mia explained her drawing to the class!\nSam 🩷\n")
    shots = p.round(feed2, _notif('Claire Morgan commented on Mia’s post: "Peace: I can draw what peace looks like to...".'), imgs)
    assert len(shots) == 1 and shots[0][0].startswith("Klasso·通知") and len(shots[0][2]) == 1
    sent = p.summ[-1][0][0]["text"]
    said = sent.split("评论原文:")[1].splitlines()[0]
    assert "Mia explained her drawing" in said and "I can draw what peace" not in said
    assert "Sam Lee" not in sent
    assert "评论原文:“Mia explained her drawing to the class!”" in shots[0][1]
    assert p.round(feed2, _notif('Claire Morgan commented on Mia’s post: "Peace: I can draw what peace looks like to...".'), imgs) == []


def test_comment_notification_for_post_pushed_same_round_is_not_pushed(tmp_path, monkeypatch):
    # Guards: after pushing a post, a minute later pushing "Claire commented on Mia's Literacy Rotation" (the comment is the
    # post caption, already pushed).
    p = _Pair(tmp_path, monkeypatch)
    feed, imgs = _peace_feed()
    imgs = [{"ts": "Nov 5, 2026 4:29 PM", "urls": [PEACE_URL], "total": 1}] + imgs
    shots = p.round(feed, _notif('Claire Morgan commented on Mia’s post: "Peace: I can draw what peace looks like to...".'), imgs)
    assert [s[0].split(":")[0] for s in shots] == ["Klasso·学习旅程"]


def test_untraceable_comment_notification_waits_then_says_unread(tmp_path, monkeypatch):
    # Guards: a comment notification whose target post cannot be found is pushed in the first round (the feed may get the
    # comment a round later), or silently swallowed after NOTIF_WAIT, or pushed without saying the comment text was not
    # read (the model may invent a comment from the quoted text).
    from datetime import datetime, timezone
    p = _Pair(tmp_path, monkeypatch)
    fx, _ = _fx1105()
    n = _notif('Claire Morgan commented on Mia’s post: "Something not on the page".')
    t0 = datetime(2026, 11, 5, 20, 0, tzinfo=timezone.utc)
    assert p.round(fx["feed"], n, fx["feed_images"], at=t0) == [] and any("not read" in ln for ln in p.logs)
    assert p.round(fx["feed"], n, fx["feed_images"], at=datetime.fromtimestamp(t0.timestamp() + 900, timezone.utc)) == []
    shots = p.round(fx["feed"], n, fx["feed_images"], at=datetime.fromtimestamp(t0.timestamp() + W.NOTIF_WAIT, timezone.utc))
    assert len(shots) == 1 and "Claire Morgan 的评论内容没读到,去 Klasso 看" in shots[0][1] and "评论原文:“" not in shots[0][1]
    assert "评论原文:没读到" in p.summ[-1][0][0]["text"]
    assert p.round(fx["feed"], n, fx["feed_images"], at=datetime.fromtimestamp(t0.timestamp() + W.NOTIF_WAIT + 900, timezone.utc)) == []


def test_untraceable_update_notification_is_not_pushed_and_logged(tmp_path, monkeypatch):
    # Guards: an "updated" (non-comment) notification without a resolvable target still pushes a one-line card.
    p = _Pair(tmp_path, monkeypatch)
    fx, _ = _fx1105()
    shots = p.round(fx["feed"], _notif("Mia’s item was updated."), fx["feed_images"])
    assert shots == [] and any("not found" in ln for ln in p.logs)


def test_source_label_never_rewritten_to_exs_portal():
    # Guards: the model saying "a notice came from the EXS parent portal" is pushed verbatim (the source is Klasso); the
    # EXS school name itself must not be altered.
    t, b = W.render({"title": "EXS 家长门户通知", "summary": "EXS 家长门户来了一条通知;EXS 书展下周开始。"}, 1, "通知")
    assert "门户" not in t + b and "Klasso" in b and "EXS 书展" in b
    assert "EXS 家长门户" in W.build_prompt([{"kind": "通知", "text": "x"}], date(2026, 11, 5))     # the prompt explicitly forbids it


def test_item_updated_with_new_image_pushes_only_the_new_image(tmp_path, monkeypatch):
    # Guards: an "updated" notification re-pushes the post's old images, or newly added images are not pushed.
    p = _Pair(tmp_path, monkeypatch)
    feed, imgs = _peace_feed()
    p.round(feed, _notif(), [{"ts": "Nov 5, 2026 4:29 PM", "urls": [PEACE_URL], "total": 1}] + imgs)
    new_url = PEACE_URL.replace("peace-1105", "peace-1105-b")
    shots = p.round(feed, _notif("Mia’s item was updated."), [{"ts": "Nov 5, 2026 4:29 PM", "urls": [PEACE_URL, new_url], "total": 2}] + imgs)
    assert len(shots) == 1 and shots[0][0].startswith("Klasso·通知") and len(shots[0][2]) == 1
    assert len(p.summ[-1][1]) == 1


def test_old_baselined_posts_images_not_in_push_ledger_are_not_new(tmp_path, monkeypatch):
    # Guards: images of baseline posts never entered the push ledger, so comparing against the ledger alone gives "updated"
    # several false candidates / pushes old images as new.
    p = _Pair(tmp_path, monkeypatch)
    fx, _ = _fx1105()
    st = json.loads(p.e.state.read_text())
    st.pop("feed_snap")                                                              # migration: pre-release state has no snapshot; commit back-fills it
    p.e.state.write_text(json.dumps(st))
    assert p.round(fx["feed"], _notif(), fx["feed_images"]) == []                   # old post with images, never pushed (baseline)
    assert p.round(fx["feed"], _notif("Mia’s item was updated."), fx["feed_images"]) == []
    assert not any("ambiguous" in ln for ln in p.logs) and any("not found" in ln for ln in p.logs)


# ---- same body in two conversations: push once; if that push fails the other must not be marked seen first
# (it would be lost too, and gmail would treat it as handled)
def _two_convs(e, text):
    e.d = data(convs=[{"sig": "S1", "id": "conv.A1", "full": text, "images": []},
                      {"sig": "S2", "id": "conv.B2", "full": text, "images": []}], sigs=["S1", "S2"])
    return e.run()


SAME = "Ms. Hughes |11/07/2026 at 9:00 AM\n\nLibrary day moves to Thursday this week, please bring your books."


def test_same_text_two_convs_pushed_once_and_both_marked(tmp_path):
    # Guards: two same-body messages each pushed; after success the second is not marked seen (re-pushed next round).
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    assert _two_convs(e, SAME) == 0 and len(e.pushed) == 1
    st = json.loads(e.state.read_text())
    assert any(k.startswith("conv.B2") for k in st["msg_seen"])      # recorded within the same round
    assert all(k in st["unpushed"] for k in st["msg_seen"] if k.startswith("sent:conv.B2"))     # but it was not pushed itself: not evidence for gmail
    assert _two_convs(e, SAME) == 0 and len(e.pushed) == 1


def test_same_text_first_push_fails_second_not_marked_seen(tmp_path):
    # Guards: the first push fails while the same-body second is already marked seen -> both lost; gmail also treats its
    # notification mail as handled via msg_seen.
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    e.push_status = "failed"
    assert _two_convs(e, SAME) == 1
    st = json.loads(e.state.read_text())
    assert not any(k.startswith("sent:") or k.startswith("conv.B2") for k in st["msg_seen"])
    e.push_status = "succeeded"
    assert _two_convs(e, SAME) == 0 and len(e.pushed) == 2


def test_content_dedupe_sent_keys_are_marked_unpushed(tmp_path):
    # Guards: for messages deduped by body hash (hash may come from the baseline / differ in attachments), sent: is taken by
    # gmail as pushed evidence -> notification mail swallowed.
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    m = {"id": "m9", "sender": "Ms. Hughes", "sender_id": "person.h", "created": "2026-11-07T17:00:00+00:00",
         "when": "Nov 7, 2026 9:00 AM", "text": SAME.split("\n\n", 1)[1], "attachments": []}
    st = json.loads(e.state.read_text())
    st["content_seen"] = [W.content_hash(W.A.message_text(m))]             # body hash already in the ledger (e.g. first baseline)
    st["api_convs"] = ["conv.C3"]
    e.state.write_text(json.dumps(st))
    e.d = data(convs=[{"sig": "S9", "id": "conv.C3", "full": SAME, "images": [], "api": [m]}], sigs=["S9"])
    e.run()
    st = json.loads(e.state.read_text())
    sents = [k for k in st["msg_seen"] if k.startswith("sent:conv.C3")]
    assert e.pushed == [] and sents and set(sents) <= set(st["unpushed"])


def test_same_text_with_own_images_marked_unpushed(tmp_path):
    # Guards: a same-round, same-body message with its own attachments is marked handled along with the first, and sent: is
    # taken as evidence -> its attachments and notification mail are lost.
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    mk = lambda i, atts: {"id": f"m{i}", "sender": "Ms. Hughes", "sender_id": "person.h", "created": f"2026-11-07T17:0{i}:00+00:00",
                          "when": f"Nov 7, 2026 9:0{i} AM", "text": SAME.split("\n\n", 1)[1], "attachments": atts}
    st = json.loads(e.state.read_text())
    st["api_convs"] = ["conv.D1", "conv.D2"]
    e.state.write_text(json.dumps(st))
    att = [{"url": "https://imaging.klasso.example/zz", "asset": "assets.klasso.example/zz.jpg", "name": "zz.jpg"}]
    e.d = data(convs=[{"sig": "T1", "id": "conv.D1", "full": SAME, "images": [], "api": [mk(1, [])]},
                      {"sig": "T2", "id": "conv.D2", "full": SAME, "images": [], "api": [mk(2, att)]}], sigs=["T1", "T2"])
    e.run()
    st = json.loads(e.state.read_text())
    d2 = [k for k in st["msg_seen"] if k.startswith("sent:conv.D2")]
    assert len(e.pushed) == 1 and (not d2 or set(d2) <= set(st["unpushed"]))


def test_over_image_cap_post_marked_unpushed(tmp_path):
    # Guards: images over the per-push limit are not sent, yet the message counts as fully pushed -> gmail treats its mail as handled.
    e = Env(tmp_path, data())
    e.run()
    n = W.MAX_IMAGES + 2
    with_images(e, [f"https://imaging.klasso.example/?url=p{i}" for i in range(n)])
    e.summarize = lambda items, today, images=(): {"title": "T", "summary": "S",
                                                    "images": [{"useful": True, "caption": f"c{i}"} for i in range(len(images))]}
    assert e.run() == 0 and "这次没发" in e.pushed[0][1]
    assert json.loads(e.state.read_text())["unpushed"]


def test_long_merged_conversation_text_marked_unpushed(tmp_path):
    # Guards: merged new messages exceed the model input limit and earlier text is not summarized, yet counted as fully
    # pushed -> gmail treats the notification mail as handled.
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    long = "Ms. Hughes |11/07/2026 at 9:00 AM\n\n" + ("Field trip details and forms. " * 400)
    e.d = data(convs=[{"sig": "L1", "id": "conv.L1", "full": long, "images": []}], sigs=["L1"])
    assert e.run() == 0 and len(e.pushed) == 1
    st = json.loads(e.state.read_text())
    assert any(k.startswith("conv:conv.L1") for k in st["unpushed"])


def test_unknown_push_result_marked_unpushed(tmp_path):
    # Guards: an unknown push result (maybe undelivered) still used by gmail as handled evidence -> neither path reaches the family.
    e = Env(tmp_path, data(sigs=["A"]), push_status="unknown")
    e.run()
    e.d = data(convs=[{"sig": "U1", "id": "conv.U1", "full": SAME, "images": []}], sigs=["U1"])
    assert e.run() == 0 and len(e.pushed) == 1
    st = json.loads(e.state.read_text())
    assert any(k.startswith("conv:conv.U1") for k in st["unpushed"])


def test_long_pdf_pushing_message_text_out_of_prompt_marked_unpushed(tmp_path):
    # Guards: PDF text appended to the body and truncated together pushes the body out of the summary, yet counted as fully
    # pushed -> gmail treats the notification mail as handled.
    e = Env(tmp_path, data(sigs=["A"]))
    e.run()
    e.d = data(convs=[{"sig": "P1", "id": "conv.P1", "full": SAME, "images": ["https://assets.klasso.example/x/notice.pdf"]}], sigs=["P1"])
    e.download = lambda urls, dest: ([], [("notice.pdf", "Long attached handbook text. " * 400)])
    assert e.run() == 0 and len(e.pushed) == 1
    assert any(k.startswith("conv:conv.P1") for k in json.loads(e.state.read_text())["unpushed"])


def _attachment_only(tmp_path, cid, names):
    """A message the API returns with attachments but no body (the scraping fallback treats header-less content as an
    empty shell, so these only go through the API path). The baseline round marks the conversation as API-read; on
    the second round this message counts as new and is pushed normally."""
    e = Env(tmp_path, data(convs=[{"sig": "A", "id": cid, "full": "", "images": [], "api": []}], sigs=["A"]))
    e.run()
    atts = [{"kind": "image" if n.endswith(".jpg") else "file", "url": "https://assets.klasso.example/x/" + n, "name": n,
             "asset": "assets.klasso.example/x/" + n} for n in names]
    m = {"id": "m-" + cid, "sender": "", "sender_id": "", "created": "2026-10-25T18:00:00+00:00", "when": "", "text": "", "attachments": atts}
    e.d = data(convs=[{"sig": "Comment", "id": cid, "full": "", "images": [], "api": [m]}], sigs=["Comment"])
    return e


def test_pdf_only_post_still_checked_for_family_day(tmp_path):
    # Guards: post body empty and the family day only in the PDF attachment -> not passed to family_cal, never written.
    e = _attachment_only(tmp_path, "conv.P2", ["a.jpg", "n.pdf"])

    def dl(urls, dest):
        (dest / "a.jpg").write_bytes(b"\xff\xd8poster")
        return [dest / "a.jpg"], [("n.pdf", "Upcoming Events\nFamily Morning: Nov. 25th")]
    e.download = dl
    got = []
    e.run(family_cal=lambda raw, mt, td: got.append(raw) or ("已加日历:2026-11-25 x", ""))
    assert got and "Family Morning: Nov. 25th" in got[0]


def test_pdf_only_post_without_images_family_day_still_written(tmp_path):
    # Guards: PDF-only posts (no body, no images) not summarized, so nobody detects the family day -> never written.
    e = _attachment_only(tmp_path, "conv.P3", ["n.pdf"])
    e.download = lambda urls, dest: ([], [("n.pdf", "Upcoming Events\nFamily Morning: Nov. 25th")])
    got = []
    e.run(family_cal=lambda raw, mt, td: got.append(raw) or ("已加日历:2026-11-25 x", ""))
    assert got and "Family Morning: Nov. 25th" in got[0] and "已加日历:2026-11-25" in e.pushed[-1][1]


def _new_post_env(tmp_path):
    e = Env(tmp_path, data())
    e.run()
    e.d = data(feed=FEED.replace("Post Feed", "Post Feed\nOct 25, 2026 9:00 AM\nParent-teacher conference Thursday.\nComment"))
    return e


CONF_EV = {"summary": "Mia 家长会 Parent-teacher conference", "start": "2026-10-29T15:00:00-07:00",
           "end": "2026-10-29T15:30:00-07:00", "all_day": False, "location": "", "uid": "u-conf", "recurrence_id": ""}


def test_suggestion_dropped_when_calendar_already_has_it(tmp_path):
    # Guards: the calendar already has the 10-29 conference but the push still suggests adding it; or run does not wire
    # cal_lookup into drop_known (or main does not pass it).
    e = _new_post_env(tmp_path)
    asked = []
    assert e.run(cal_lookup=lambda d: asked.append(d) or [CONF_EV]) == 0
    body = e.pushed[-1][1]
    assert "可加日历" not in body and "带毯子" in body and asked == [date(2026, 10, 29)]


def test_suggestion_kept_when_calendar_empty_or_unreadable(tmp_path):
    # Guards: swallowing the suggestion when the calendar lacks it / cannot be read / raises (prefer saying too much over missing it).
    for look in (lambda d: [], lambda d: None, lambda d: (_ for _ in ()).throw(RuntimeError("HA down"))):
        e = _new_post_env(tmp_path / str(id(look)))
        e.run(cal_lookup=look)
        assert "可加日历:10/29 家长会(未自动写入)" in e.pushed[-1][1]
