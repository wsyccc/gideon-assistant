# -*- coding: utf-8 -*-
"""Klasso via its own data API: dedupe by message id, attachments attributed to their exact message, image fingerprint
ledger as a fallback, API failure falls back to scraping and alerts once.
Fixtures mirror the shape of a real ss2_gql `conversation` response captured read-only via CDP (ids / names / links all fake).
Fetch / download / summarize / push are all injected fakes (network-sealed)."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from datetime import datetime, timezone
from datetime import date
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("klasso_watch_api_t", HERE / "watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)
A = W.A
cdp = importlib.import_module("cdp")

TODAY = date(2026, 10, 31)
NOW = datetime(2026, 10, 31, 12, 0, tzinfo=timezone.utc)
CID = "conv.TESTCONV0001"
TEACHER = "person.teacher-0001"


def jpg(seed: int, size=(200, 160), fmt="JPEG") -> bytes:
    """Make a structured image: seed picks the pattern (different seed = different content); the same seed may change format / size (= recompression of the same image)."""
    from PIL import Image, ImageDraw
    im = Image.new("L", (400, 320), 255)
    d = ImageDraw.Draw(im)
    for i in range(12):
        x, y = (seed * 37 + i * 61) % 340, (seed * 53 + i * 29) % 260
        d.rectangle([x, y, x + 20 + (seed * i) % 40, y + 15 + (seed + i * 7) % 40], fill=(seed * 19 + i * 40) % 200)
    buf = io.BytesIO()
    im.resize(size).save(buf, fmt)
    return buf.getvalue()


def url(name: str, sig: str = "s1") -> str:
    return f"https://assets.klasso.example/us-2/a/b/c/{name}?Signature={sig}&Expires=1"


def gmsg(mid, text, created, img=None, att=None, removed=False):
    item = None
    if img or att:
        item = {"id": "item.x", "primaryType": "collection", "compositeImageUrl": img, "attachment": ({"url": att, "sourceUrl": None} if att else None)}
    return {"message": {"id": mid, "contentPreview": text[:50], "createDate": created, "authorId": TEACHER, "isRemoved": removed,
                        "content": text, "item": item}}


def body(msgs, cid=CID):
    return json.dumps({"data": {"conversation": {"conversation": {"id": cid, "messagesConnection": {"edges": msgs}}}}})


PEOPLE = json.dumps({"data": {"person1": {"person": {"id": TEACHER, "displayName": "Ms. Teacher"}}}})


def api_msgs(msgs):
    return A.parse_captured([{"url": "u", "body": PEOPLE}, {"url": "u", "body": body(msgs)}])[CID]


# Fictional sample message bodies (Chinese test data; alert texts asserted below are the watcher's Chinese pushes).
OLD = gmsg("msg.OLD", "10月的日历请查收,谢谢各位家长", "2026-10-20T20:00:00.100", img=url("oct-calendar.jpg"))
NEW = gmsg("msg.NEW", "家长会后通知:附件是11月日历,请看", "2026-10-31T01:00:00.100", img=url("nov-calendar.jpg"))
IMGS = {"oct-calendar.jpg": jpg(1), "nov-calendar.jpg": jpg(2)}


class Env:
    def __init__(self, tmp_path):
        self.state = tmp_path / "seen.json"
        self.pushed, self.alerts, self.summ, self.dl_urls, self.pushed_imgs, self.docs = [], [], [], [], [], []
        self.imgs = dict(IMGS)

    def download(self, urls, dest):
        self.dl_urls += urls
        out = []
        for i, u in enumerate(urls):
            for name, b in self.imgs.items():
                if f"/{name}?" in u:
                    p = dest / f"{i}.jpg"
                    p.write_bytes(b)
                    out.append(p)
        return out, list(self.docs)

    def summarize(self, items, today, images=()):
        self.summ.append((items, [Path(p).read_bytes() for p in images]))
        return {"title": "T", "summary": "S", "images": [{"useful": True, "caption": f"c{i}"} for i in range(len(images))]}

    def push(self, t, b, rid, images=()):
        self.pushed.append((t, b))
        self.pushed_imgs = [Path(p).read_bytes() for p, _ in images]
        return "succeeded"

    def alert(self, t, b, rid):
        self.alerts.append(t)
        return "succeeded"

    def run(self, convs, today=TODAY, now=NOW):
        d = {"feed": "Post Feed\n", "notifications": "Notifications\n", "convs": convs, "conv_sigs": [c["sig"] for c in convs], "feed_images": []}
        return W.run(fetch=lambda known: d, summarize=self.summarize, push=self.push, state_path=self.state, today=today,
                     sleep=lambda s: None, download=self.download, alert_push=self.alert, now=lambda: now)


def conv(sig, msgs):
    return {"sig": sig, "id": CID, "full": "x", "images": [], "api": api_msgs(msgs) if msgs is not None else None}


# ---------------------------------------------------------------- parsing

def test_parse_conversation_ids_sender_and_own_attachments():
    # Red if: message id / sender name / attachment ownership parsed wrong (attachment on another message, removed message kept)
    ms = api_msgs([OLD, NEW, gmsg("msg.GONE", "撤回的消息内容在这里", "2026-10-21T00:00:00", removed=True),
                   gmsg("msg.PDF", "看附件", "2026-10-22T00:00:00", att=url("notice.pdf"))])
    assert [m["id"] for m in ms] == ["msg.OLD", "msg.PDF", "msg.NEW"]
    nov = ms[2]
    assert nov["sender"] == "Ms. Teacher" and nov["when"].startswith("Oct 30, 2026")           # UTC 01:00 -> 6 PM local, previous day
    assert [a["asset"] for a in nov["attachments"]] == ["assets.klasso.example/us-2/a/b/c/nov-calendar.jpg"]
    assert [a["kind"] for a in ms[1]["attachments"]] == ["file"]


def test_parse_failures_return_none_not_raise():
    # Red if: a changed shape / non-JSON raises and kills the round instead of returning None (caller falls back to scraping)
    assert A.parse_conversation("not json") is None
    assert A.parse_conversation(json.dumps({"data": {"conversation": None}})) is None
    assert A.parse_captured([{"url": "u", "body": json.dumps({"data": {"getCount": {"count": "0"}}})}]) is None


def test_asset_id_ignores_signature():
    # Red if: the signed query is part of asset identity -> a re-signed URL looks like a new image
    assert A.asset_id(url("a.jpg", "s1")) == A.asset_id(url("a.jpg", "zzz")) != A.asset_id(url("b.jpg"))


# ---------------------------------------------------------------- replay: new message with image / old image / re-signed

def test_replay_new_message_pushes_its_calendar_image_old_image_zero(tmp_path):
    # Red if: the new message's November calendar image isn't pushed, or the old message's (October calendar) image is re-pushed
    e = Env(tmp_path)
    assert e.run([conv("A", None)]) == 0                       # first round = baseline (no push even if the API is unreadable)
    e.alerts.clear()
    assert e.run([conv("B", [OLD])]) == 0                      # first API read of this conversation: OLD is > 3 days old -> silently marked seen
    assert e.pushed == []
    assert e.run([conv("C", [OLD, NEW])]) == 0
    assert len(e.pushed) == 1 and e.pushed_imgs == [IMGS["nov-calendar.jpg"]]
    assert all("oct-calendar" not in u for u in e.dl_urls) and any("nov-calendar" in u for u in e.dl_urls)
    assert e.run([conv("D", [OLD, NEW])]) == 0 and len(e.pushed) == 1       # already-pushed ids are not pushed again


def test_same_image_new_signed_url_is_known_not_pushed_again(tmp_path):
    # Red if: the same image with a new signed URL (even a new asset name) is pushed again
    e = Env(tmp_path)
    e.run([conv("A", None)])
    e.run([conv("B", [OLD])])
    e.run([conv("C", [OLD, NEW])])
    n = len(e.pushed)
    again = gmsg("msg.AGAIN", "再发一遍附件", "2026-10-31T10:00:00", img=url("renamed-nov.jpg", "other-sig"))
    e.imgs["renamed-nov.jpg"] = IMGS["nov-calendar.jpg"]       # byte-identical
    e.run([conv("D", [OLD, NEW, again])])
    assert len(e.pushed) == n + 1 and e.pushed_imgs == []     # new message text is pushed, the image is not
    recompressed = gmsg("msg.RECOMP", "又一遍", "2026-10-31T11:00:00", img=url("recomp.png", "x"))
    e.imgs["recomp.png"] = jpg(2, size=(300, 240), fmt="PNG")   # same image rescaled + new format: different bytes, same perceptual hash
    e.run([conv("E", [OLD, NEW, again, recompressed])])
    assert len(e.pushed) == n + 2 and e.pushed_imgs == []


def test_wrong_attribution_old_image_on_new_message_not_resent(tmp_path):
    # Red if: when the API wrongly attaches an old image to a new message, the ledger fails to catch it and the old image is re-pushed
    e = Env(tmp_path)
    e.run([conv("A", None)])
    e.run([conv("B", [OLD])])
    e.run([conv("C", [OLD, NEW])])
    mis = gmsg("msg.MIS", "只有文字的新消息正文", "2026-10-31T09:00:00", img=url("oct-calendar.jpg", "q"))   # old image (October calendar, different signature) wrongly attached to a new message
    e.run([conv("D", [OLD, NEW, mis])])
    assert e.pushed_imgs == []


def test_different_month_calendar_not_mistaken_for_known(tmp_path):
    # Red if: the perceptual-hash threshold is too loose and a different image counts as already pushed (missed image)
    a, b = A.fingerprint(jpg(1)), A.fingerprint(jpg(2))
    assert not A.fp_known(b, [a]) and A.fp_known(A.fingerprint(jpg(1, (300, 240), "PNG")), [a])


def test_catchup_recent_message_with_unpushed_image_on_first_api_read(tmp_path):
    # Red if: a message whose text was pushed earlier but whose image was not cannot get its November calendar image backfilled on the first API read
    e = Env(tmp_path)
    e.run([conv("A", None)])
    e.alerts.clear()
    assert e.run([conv("B", [OLD, NEW])]) == 0
    assert len(e.pushed) == 1 and e.pushed_imgs == [IMGS["nov-calendar.jpg"]]
    assert "补发" in e.summ[0][0][0]["when"]


def test_catchup_with_known_image_pushes_nothing(tmp_path):
    # Red if: a backfill item whose image was already pushed re-pushes its text (duplicate)
    e = Env(tmp_path)
    e.run([conv("A", None)])
    e.run([conv("B", [NEW])])
    n = len(e.pushed)
    e2 = conv("C", [NEW])
    st = json.loads(e.state.read_text())
    st["api_convs"] = []
    st["msg_seen"] = [k for k in st["msg_seen"] if not k.startswith("api:")]
    e.state.write_text(json.dumps(st))
    e.run([e2])
    assert len(e.pushed) == n


# ---------------------------------------------------------------- API failure fallback

def web(sig, body, at="10/30/2026 at 3:00 PM"):
    """Right pane scraped by the web fallback when the API is unread: on the real page every message has a "sender |time" header (fixtures/conv_k2_2026-10-29.json)."""
    return {"sig": sig, "id": CID, "full": f"Messages\n\nMs. Teacher |{at}\n\n{body}", "images": [], "api": None}


def test_api_failure_falls_back_to_scrape_and_alerts_after_two_rounds_once(tmp_path):
    # Red if: one unread round already alerts (a single jitter); 2 consecutive rounds don't alert; every round alerts (spam);
    # after recovery, 2 more bad rounds the next day don't alert again; no web fallback when the API is unread (real messages missed)
    e = Env(tmp_path)
    e.run([conv("A", None)])
    assert e.alerts == []                                                                   # first unread round: a single jitter doesn't alert
    e.run([web("B", "老师:周三带毯子")])
    assert len(e.pushed) == 1 and e.alerts == ["Klasso 接口读取失败,已退回网页抓取"]       # 2nd consecutive round -> alert once; real messages from the web are still pushed
    e.run([web("C", "老师:周五带水杯和帽子", "10/30/2026 at 4:00 PM")])
    assert len(e.pushed) == 2 and len(e.alerts) == 1                                        # same outage: no repeat alert
    e.run([conv("D", [OLD])])                                                               # API recovered -> reset
    e.run([web("E", "老师:下周一放假的通知在这里", "10/30/2026 at 5:00 PM")])
    assert len(e.alerts) == 1                                                               # one bad round after recovery: still no alert
    nxt, later = date(2026, 11, 1), datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    e.run([web("F", "老师:周二穿运动服", "10/31/2026 at 9:00 AM")], today=nxt, now=later)
    assert e.alerts.count("Klasso 接口读取失败,已退回网页抓取") == 2                         # 2nd consecutive round (next day) -> may alert again
    assert e.alerts[2:] == ["Klasso 监看好几个小时没完整跑完一轮"]                           # next day ok_ts has been stuck 24h: separate alert
    st = json.loads(e.state.read_text())
    assert st["api_fail_rounds"] == 2 and st["api_alerted"] is True


def test_api_alert_same_day_merged_with_search_alert(tmp_path):
    # Red if: school.klasso_search already pushed "Klasso API unreadable" today and the watcher pushes another after 2 bad rounds (same-day alerts of one kind must merge)
    e = Env(tmp_path)
    W.save_state(tmp_path / W.OPS_LEDGER, {"klasso-api": TODAY.isoformat()})
    e.run([conv("A", None)])
    e.run([web("B", "老师:周三带毯子")])
    assert e.alerts == [] and len(e.pushed) == 1
    assert json.loads(e.state.read_text())["api_alerted"] is True                          # counts as alerted today: no catch-up alert for this one even if still broken tomorrow


# Replay of an API-jitter incident: seen.json holds only one earlier API message for this conversation; at 12:00 the API was not captured and the right pane only yielded "Messages",
# which used to push an empty "Klasso message (no body)" to the family and alert immediately; from 12:15 the API recovered with the same message id
CID_1122 = "conv.01EXAMPLECONVERSATION00006"
T_1122 = "person.00000000-0000-4000-8000-000000000002"
DAY_1122, AT_1200 = date(2026, 11, 22), datetime(2026, 11, 22, 19, 0, tzinfo=timezone.utc)


def _api_1122(*msgs):
    edges = [{"message": {"id": mid, "contentPreview": text[:50], "content": text, "createDate": created, "authorId": T_1122, "isRemoved": False, "item": None}}
             for mid, text, created in msgs]
    people = json.dumps({"data": {"p": {"person": {"id": T_1122, "displayName": "Ms. Morgan"}}}})
    return A.parse_captured([{"url": "u", "body": people}, {"url": "u", "body": body(edges, CID_1122)}])[CID_1122]


MSG_1117 = ("msg.01M7KQP9D9XK2HOMEREADING", "Hello K2 Parents, Home Reading starts Monday.", "2026-11-17T03:09:29.897000+00:00")


def _round_1122(e, sig, api=None, full="Messages", n=0):
    return e.run([{"sig": sig, "id": CID_1122, "full": full, "images": [], "api": api}], today=DAY_1122, now=AT_1200.replace(minute=15 * n))


def test_replay_1122_api_jitter_with_title_only_page_not_pushed_not_alerted(tmp_path):
    # Red if: the web fallback captures only the pane title "Messages" (no message header) and still pushes it to the family; or one API jitter alerts;
    # or the block is marked seen / the conversation signature advances (no refetch); or old messages are re-pushed after recovery
    e = Env(tmp_path)
    _round_1122(e, "S0", api=_api_1122(MSG_1117))                                          # baseline (API mode)
    _round_1122(e, "S1", api=_api_1122(MSG_1117), n=1)                                     # 11:45: no new message in the API
    assert _round_1122(e, "S2", n=2) == 0                                                  # 12:00: API not captured + page shows only "Messages"
    st = json.loads(e.state.read_text())
    assert e.pushed == [] and e.summ == [] and e.alerts == []
    assert f"{CID_1122}:{W._h('Messages')}#0" not in st["msg_seen"] and "S2" not in st["conv_sigs"]
    assert st["shell_counts"] == {CID_1122: 1} and st["api_fail_rounds"] == 1
    _round_1122(e, "S2", api=_api_1122(MSG_1117), n=3)                                     # 12:15: API recovered, same message
    st = json.loads(e.state.read_text())
    assert e.pushed == [] and e.alerts == [] and st["api_fail_rounds"] == 0 and st["shell_counts"] == {}


def test_replay_1122_two_rounds_of_shell_alert_alex_once_still_no_family_push(tmp_path):
    # Red if: 2 unread rounds don't alert; or the alert also pushes the empty shell to the family; or a real new message (after recovery) isn't pushed
    e = Env(tmp_path)
    _round_1122(e, "S0", api=_api_1122(MSG_1117))
    _round_1122(e, "S1", n=1)
    _round_1122(e, "S1", n=2)
    assert e.pushed == [] and e.alerts == ["Klasso 接口读取失败,已退回网页抓取"]
    new = ("msg.01M7Z9NEWMSG0000000000", "Reminder: Family Morning is this Thursday at 8:30.", "2026-11-22T18:40:00.000000+00:00")
    _round_1122(e, "S2", api=_api_1122(MSG_1117, new), n=3)
    assert len(e.pushed) == 1 and "Family Morning" in e.summ[-1][0][0]["text"] and "Home Reading" not in e.summ[-1][0][0]["text"]


def test_api_note_reaches_watch_log(tmp_path, capsys):
    # Red if: fetch's "why it was unread" note doesn't reach run via conv_item -> watch.log can't tell a timeout from a shape change
    e = Env(tmp_path)
    e.run([{**conv("A", None), "api_note": "waited 9.5s after opening, no API response captured for this conversation"}])
    assert "waited 9.5s after opening" in capsys.readouterr().out


def test_web_messages_differing_only_in_first_line_both_pushed(tmp_path):
    # Red if: the web fallback text no longer has a conversation title line but content_hash still skips the first line ->
    # two messages differing only in the first line are treated as one notice and the second is marked handled without a push
    e = Env(tmp_path)
    e.run([conv("A", None)])
    rest = "\nPlease bring sunscreen, a water bottle and a hat for the field trip."
    e.run([web("B", "Monday: K2 field trip to the farm." + rest)])
    c2 = {**web("C", "Tuesday: K1 field trip to the farm." + rest, "10/30/2026 at 4:00 PM"), "id": "conv.TESTCONV0002"}
    e.run([c2])
    assert len(e.pushed) == 2


def test_ops_ledger_written_before_send_reverted_on_failure_and_never_moves_back(tmp_path):
    # Red if: the ledger is written only after pushing (process dies after a successful push -> another entry point pushes again with a new request_id); a failed push isn't rolled back (no alert for the rest of today);
    # a slow entry point crossing midnight overwrites the new date with the old one (another push next day); a ledger write failure kills the round
    led = tmp_path / W.OPS_LEDGER
    during = []
    assert W.ops_alert_once("klasso-api", "2026-11-22", lambda: during.append(W.load_state(led)) or "failed", ledger=led, log=lambda *a: None) == "failed"
    assert during == [{"klasso-api": "2026-11-22"}] and W.load_state(led) == {}
    assert W.ops_alert_once("klasso-api", "2026-11-23", lambda: "succeeded", ledger=led, log=lambda *a: None) == "succeeded"
    assert W.ops_alert_once("klasso-api", "2026-11-22", lambda: "succeeded", ledger=led, log=lambda *a: None) == "merged"
    assert W.load_state(led) == {"klasso-api": "2026-11-23"}
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        assert W.ops_alert_once("klasso-api", "2026-11-22", lambda: "succeeded", ledger=ro / W.OPS_LEDGER, log=lambda *a: None) == "succeeded"
    finally:
        ro.chmod(0o700)


def test_failed_api_alert_retried_next_round_with_new_request_id(tmp_path):
    # Red if: after a failed alert push the ledger is rolled back, but the executor replays the same fixed request_id (still failed) -> never delivered that day
    e = Env(tmp_path)
    rids, status = [], ["failed", "succeeded"]

    def alert(t, b, rid):
        rids.append(rid)
        return status.pop(0)
    e.alert = alert
    e.run([conv("A", None)])
    e.run([web("B", "老师:周三带毯子")])                                                      # round 2: alert, push fails
    e.run([web("C", "老师:周五带水杯和帽子", "10/30/2026 at 4:00 PM")])                    # round 3: push again with a new request_id
    assert len(rids) == 2 and rids[0] != rids[1] and json.loads(e.state.read_text())["api_alerted"] is True


def test_unopened_click_round_does_not_advance_ok_ts(tmp_path):
    # Red if: a conversation click didn't navigate (it was unread this round) yet the round counts as complete and advances ok_ts -> gmail trusts it and nobody covers the missed message
    e = Env(tmp_path)
    e.run([conv("A", [OLD])])
    d = {"feed": "Post Feed\n", "notifications": "Notifications\n", "convs": [], "conv_sigs": [], "feed_images": [], "conv_unopened": 1}
    W.run(fetch=lambda known: d, summarize=e.summarize, push=e.push, state_path=e.state, today=TODAY, sleep=lambda s: None,
          download=e.download, alert_push=e.alert, now=lambda: NOW.replace(hour=13))
    assert json.loads(e.state.read_text()).get("ok_ts", 0) < NOW.replace(hour=13).timestamp()


def test_short_message_block_key_ignores_header_date_drift():
    # Red if: with only a short body like "Thanks!" the fallback block hashes the header too -> "Yesterday" turning into "Sat" makes a new block that is re-pushed
    k1 = W.conv_blocks("Ms. Teacher |Yesterday at 5:00 PM\n\nThanks!")
    assert k1 == W.conv_blocks("Ms. Teacher |Sat at 5:00 PM\n\nThanks!") == W.conv_blocks("Ms. Teacher |10/24/2026 at 5:00 PM\n\nThanks!")


def test_web_fallback_title_block_alone_is_not_a_new_message(tmp_path):
    # Red if: with message headers present, the pane title / conversation name before them ("Messages", "K2 Class") still counts as a content block -> a title change pushes a "no body" block
    e = Env(tmp_path)
    e.run([conv("A", None)])
    e.run([web("B", "老师:周三带毯子")])
    assert len(e.pushed) == 1
    renamed = web("C", "老师:周三带毯子")
    renamed["full"] = "Messages\n\nK2 Class - Ms. Teacher\n\n" + renamed["full"].split("\n\n", 1)[1]
    e.run([renamed])
    assert len(e.pushed) == 1


def test_fallback_scrape_images_still_go_through_ledger(tmp_path):
    # Red if: the web fallback (feed images) bypasses the fingerprint ledger and re-sends an already-pushed image
    e = Env(tmp_path)
    e.run([conv("A", None)])
    e.run([conv("B", [OLD])])
    e.run([conv("C", [OLD, NEW])])
    assert e.pushed_imgs == [IMGS["nov-calendar.jpg"]]
    e.imgs["feed-img.jpg"] = IMGS["nov-calendar.jpg"]          # the same image appears in the feed (new signature, new asset name)
    d = {"feed": "Post Feed\nOct 30, 2026 4:50 PM\n老师发了新的班级动态内容\nComment", "notifications": "Notifications\n",
         "convs": [], "conv_sigs": [], "feed_images": [{"ts": "Oct 30, 2026 4:50 PM", "urls": [url("feed-img.jpg")], "total": 1}]}
    n = len(e.pushed)
    W.run(fetch=lambda k: d, summarize=e.summarize, push=e.push, state_path=e.state, today=TODAY, sleep=lambda s: None,
          download=e.download, alert_push=e.alert, now=lambda: NOW)
    assert len(e.pushed) == n + 1 and e.pushed_imgs == []


# ---------------------------------------------------------------- PDF / download

def _pdf(text: str) -> bytes:
    stream = f"BT /F1 18 Tf 20 100 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offs)
    return out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, x)


def test_download_attachments_pdf_text_images_and_host_gate(tmp_path):
    # Red if: no text extracted from a PDF attachment / image not saved / a non-Klasso domain downloaded
    blobs = {"notice.pdf": _pdf("Pizza Day Friday"), "a.jpg": jpg(3)}
    seen = []

    def get(u):
        seen.append(u)
        return next(b for n, b in blobs.items() if f"/{n}?" in u)
    imgs, docs = W.download_attachments([url("notice.pdf"), url("a.jpg"), "https://evil.example.com/x.jpg"], tmp_path, get=get)
    assert len(imgs) == 1 and docs and "Pizza Day Friday" in docs[0][1] and docs[0][0] == "notice.pdf"
    assert all("evil" not in u for u in seen)


def test_pdf_text_goes_into_summary_prompt_and_cache(tmp_path):
    # Red if: extracted PDF text isn't passed to the summarizer (only image / body)
    e = Env(tmp_path)
    e.docs = [("notice.pdf", "Pizza Day Friday")]
    e.run([conv("A", None)])
    e.run([conv("B", [OLD])])
    pdfmsg = gmsg("msg.PDF", "看附件通知", "2026-10-31T05:00:00", att=url("notice.pdf"))
    e.run([conv("C", [OLD, pdfmsg])])
    assert "Pizza Day Friday" in e.summ[-1][0][0]["text"]


def test_download_attachments_marks_truncated_pdf(tmp_path):
    # Red if: PDF text over PDF_PROMPT_CHARS is silently cut without PDF_CUT_MARK (run can't tell the rest wasn't pushed);
    #           or a short PDF is also marked truncated
    long_txt = " ".join(f"w{i}" for i in range(3000))           # far beyond 4000 chars
    blobs = {"long.pdf": _pdf(long_txt), "short.pdf": _pdf("Pizza Day Friday")}
    _, docs = W.download_attachments([url("long.pdf"), url("short.pdf")], tmp_path,
                                     get=lambda u: next(b for n, b in blobs.items() if f"/{n}?" in u))
    got = dict(docs)
    assert got["long.pdf"].endswith(W.PDF_CUT_MARK) and len(got["long.pdf"]) == W.PDF_PROMPT_CHARS + len(W.PDF_CUT_MARK)
    assert not got["short.pdf"].endswith(W.PDF_CUT_MARK)


def _pdf_run(tmp_path, docs):
    e = Env(tmp_path)
    e.docs = docs
    e.run([conv("A", None)])
    e.run([conv("B", [OLD])])
    pdfmsg = gmsg("msg.PDF", "看附件通知", "2026-10-31T05:00:00.100", att=url("notice.pdf"))
    e.run([conv("C", [OLD, pdfmsg])])
    st = json.loads(e.state.read_text())
    sk = f"sent:{CID}|person.teacher-0001|2026-10-31T05:00:00.100"
    return e, st, sk


def test_truncated_pdf_message_goes_to_unpushed(tmp_path):
    # Red if: only the first PDF_PROMPT_CHARS of a PDF were pushed but the message isn't recorded in unpushed
    #           -> gmail treats it as proof the Klasso notification email was handled, skips it, and nobody pushes the rest
    e, st, sk = _pdf_run(tmp_path, [("notice.pdf", "x" * W.PDF_PROMPT_CHARS + W.PDF_CUT_MARK)])
    assert e.pushed and sk in st["msg_seen"] and sk in st["unpushed"]


def test_full_pdf_message_is_evidence_not_unpushed(tmp_path):
    # Red if: an untruncated PDF message is also recorded in unpushed (gmail never accepts the proof -> every PDF message re-pushed by the fallback)
    e, st, sk = _pdf_run(tmp_path, [("notice.pdf", "Pizza Day Friday")])
    assert e.pushed and sk in st["msg_seen"] and sk not in st.get("unpushed", [])


# ---------------------------------------------------------------- CDP capture

def test_cdp_net_bodies_reads_matching_responses_only_once():
    # Red if: capture reads non-matching APIs / reads a response twice / doesn't decode base64 bodies
    pg = object.__new__(cdp.Page)
    pg.events = [
        {"method": "Network.responseReceived", "params": {"requestId": "1", "response": {"url": "https://reloaded-api.klasso.example/ss2_gql?x=1"}}},
        {"method": "Network.responseReceived", "params": {"requestId": "2", "response": {"url": "https://app.klasso.example/api/other"}}},
        {"method": "Network.dataReceived", "params": {}},
    ]
    calls = []

    def call(m, **kw):
        calls.append((m, kw["requestId"]))
        return {"body": "e30=", "base64Encoded": True}
    pg.call = call
    got = pg.net_bodies(W.API_URL_RE)
    assert got == [{"url": "https://reloaded-api.klasso.example/ss2_gql?x=1", "body": "{}"}]
    assert pg.net_bodies(W.API_URL_RE) == [] and calls == [("Network.getResponseBody", "1")]


def test_cdp_never_sends_write_requests():
    # Red if: capture code uses CDP methods that send / modify requests (only Network.enable / getResponseBody allowed)
    src = (HERE / "cdp.py").read_text()
    for bad in ("Network.setRequestInterception", "Fetch.", "Network.emulateNetworkConditions", "Network.loadNetworkResource"):
        assert bad not in src


def test_same_message_id_with_changed_text_not_repushed(tmp_path):
    # Red if: dedupe identity isn't the message id (text-block hash) -> a late-loaded / edited / shifted message is re-pushed as new
    e = Env(tmp_path)
    e.run([conv("A", None)])
    e.run([conv("B", [OLD])])
    e.run([conv("C", [OLD, NEW])])
    n = len(e.pushed)
    edited = gmsg("msg.NEW", "家长会后通知(已编辑):附件是11月日历,请看,另外午餐垫别忘了", "2026-10-31T01:00:00.100", img=url("nov-calendar.jpg", "fresh-sig"))
    e.run([conv("D", [OLD, edited])])
    assert len(e.pushed) == n


def test_asset_id_imaging_uses_inner_s3_key_not_bare_host():
    # Red if: imaging links always have path / -> every image shares one id -> after one push all later feed images count as pushed
    def im(key, sig="s1"):
        from urllib.parse import quote
        return "https://imaging.klasso.example/?url=" + quote(f"http://magiccam.s3.amazonaws.com/us-2/{key}.jpg:::{sig}:::1209600", safe="") + "&w=150"
    assert A.asset_id(im("a")) == A.asset_id(im("a", "zzz")) == "magiccam.s3.amazonaws.com/us-2/a.jpg"
    assert A.asset_id(im("a")) != A.asset_id(im("b"))
    assert A.asset_id("https://imaging.klasso.example/") == ""          # a bare host is not an identity


# ---------------------------------------------------------------- feed / notifications / conversation-list APIs (used by school_search)
# Shapes mirror real api/person/parent/feed, notifications and ss2_gql conversations responses captured read-only via CDP (names / ids / links fake).
# Entry kinds and missing-part names (动态 / 通知 / 会话预览 / 消息 / 会话列表 / 最新会话全文) are Chinese data by design.
FEED_URL_ = "https://app.klasso.example/api/person/parent/feed?limit=8&_xsrf=x"
NOTIF_URL_ = "https://app.klasso.example/api/person/parent/notifications?clear_unread_count=true"
GQL_URL_ = "https://reloaded-api.klasso.example/ss2_gql?_xsrf=x"


def feed_body(items):
    return json.dumps({"status": "OK", "error_dict": {}, "response": {"items": {"objects": [{"type": "item", "item": it} for it in items], "last_key": "k"}}})


def feed_item(iid, ts, comments=(), tags=("Kid A",), img="https://assets.klasso.example/us-2/a/b/img1.jpg:::1:::sig"):
    return {"obj_type": "item", "item_id": iid, "create_date": ts, "class_name": "K2 (2026-2027)", "main_image_url": img,
            "people_tags": {"objects": [{"display_name": t} for t in tags]},
            "pages": {"objects": [{"composite_image_url": img}, {"composite_image_url": "https://evil.example/x.jpg"}]},
            **({"comments": {"objects": [{"text": t, "type": "text", "author": {"display_name": who}} for who, t in comments]}} if comments else {})}


def notif_body(objs):
    return json.dumps({"status": "OK", "response": {"sections": [{"name": "Thursday, November 05", "objects": objs}]}})


def convlist_body(convs):
    return json.dumps({"data": {"conversationsSearch": {"conversationsConnection": {"edges": [{"conversation": c} for c in convs]}}}})


def conv_entry(cid, mid, preview, created, name="Ms Teacher", label=None, hidden=False):
    return {"id": cid, "label": label, "isHidden": hidden, "author": {"displayName": name},
            "messagesConnection": {"edges": [{"message": {"id": mid, "contentPreview": preview, "createDate": created, "isRemoved": False}}]}}


# Red if: feed text ignores comments (the teacher's caption is a comment) / key isn't the item id / time format breaks when_day / non-Klasso image URLs slip in
def test_parse_feed_json_text_from_comments_and_item_id_key():
    out = A.parse_feed_json(feed_body([feed_item("item.1", 1792799457.5, [("Teacher T", "Pumpkin Investigation"), ("Parent P", "❤️")]),
                                       feed_item("item.2", 1792023413.2)]))
    assert [x["key"] for x in out] == ["item:item.1", "item:item.2"]
    assert out[0]["kind"] == "动态" and "Teacher T: Pumpkin Investigation" in out[0]["text"] and "Kid A" in out[0]["text"]
    assert out[0]["when"] == A._epoch_local(1792799457.5) and out[0]["when"].startswith("Oct ") and ", 2026 " in out[0]["when"]
    assert out[0]["images"] == ["https://assets.klasso.example/us-2/a/b/img1.jpg:::1:::sig"]


# Red if: a wrong shape raises / an error response is treated as "no feed" (empty list)
def test_site_parsers_return_none_on_wrong_shape():
    for bad in ("", "nope", json.dumps({"status": "ERROR", "response": {}}), json.dumps({"status": "OK", "response": {"items": 3}})):
        assert A.parse_feed_json(bad) is None and A.parse_notifications_json(bad) is None
    assert A.parse_conversation_list(json.dumps({"data": {"conversation": {}}})) is None
    assert A.parse_feed_json(feed_body([])) == []                       # truly empty feed = empty list, distinct from "unreadable"


# Red if: notification html tags not stripped / entities not unescaped / key isn't the notification id
def test_parse_notifications_json_strips_html():
    out = A.parse_notifications_json(notif_body([{"id": "notification.9", "html": "<b>Teacher T</b> commented on Kid’s post: &quot;Concert&quot;.",
                                                  "timestamp": 1793930421.0}]))
    assert out == [{"kind": "通知", "key": "notif:notification.9", "when": A._epoch_local(1793930421.0),
                    "text": 'Teacher T commented on Kid’s post: "Concert".'}]


# Red if: preview key isn't the message id (new message overwrites old preview) / hidden conversations included / name and label lost
def test_parse_conversation_list_previews():
    out = A.parse_conversation_list(convlist_body([
        conv_entry("conv.1", "msg.1", "Dear K2 Families,\n\n​\n\nconcert on Friday", "2026-11-05T23:07:19.949000+00:00"),
        conv_entry("conv.2", "msg.2", "Library info", "2026-11-02T22:20:00+00:00", name="Ms Lib", label="Library and ThinkLab"),
        conv_entry("conv.3", "msg.3", "hidden", "2026-11-01T00:00:00+00:00", hidden=True)]))
    assert [x["key"] for x in out] == ["convprev:msg.1", "convprev:msg.2"]
    assert out[0]["text"] == "Ms Teacher\nDear K2 Families,\nconcert on Friday" and out[0]["when"].startswith("Nov 5, 2026")
    assert out[1]["text"].startswith("Ms Lib · Library and ThinkLab\n")


# Red if: a kind is missed in mixed captures / the auto-opened conversation's full text is dropped / overlapping feed items duplicated / missing kinds not reported
def test_parse_site_bodies_mixed_and_missing():
    fb = feed_body([feed_item("item.1", 1792799457.5, [("T", "Pumpkin")])])
    bodies = [{"url": FEED_URL_, "body": fb}, {"url": FEED_URL_, "body": fb},
              {"url": NOTIF_URL_, "body": notif_body([{"id": "notification.1", "html": "x posted", "timestamp": 1792799460}])},
              {"url": GQL_URL_, "body": json.dumps({"data": {"getCount": {}}})},
              {"url": GQL_URL_, "body": convlist_body([conv_entry("conv.1", "msg.1", "hello", "2026-11-05T23:07:19+00:00")])},
              {"url": GQL_URL_, "body": body([gmsg("msg.1", "hello families, concert Friday", "2026-11-05T23:07:19.949000+00:00")])},
              {"url": "https://api2.amplitude.com/2/httpapi", "body": "{}"}]
    items, missing = A.parse_site_bodies(bodies)
    assert missing == []
    assert [(x["kind"], x["key"]) for x in items] == [("动态", "item:item.1"), ("通知", "notif:notification.1"),
                                                      ("会话预览", "convprev:msg.1"), ("消息", "msg:msg.1")]
    assert "concert Friday" in items[-1]["text"]
    _, missing = A.parse_site_bodies([{"url": FEED_URL_, "body": fb}])
    assert missing == ["通知", "会话列表"]
    _, missing = A.parse_site_bodies([{"url": FEED_URL_, "body": "<html>login</html>"}])
    assert "动态" in missing


# Red if: when the last message is an image (no text preview) and the full text is missing it isn't reported; changed item shape (none recognized) is treated as "no feed / notifications"
def test_missing_full_conv_even_without_text_preview_and_unrecognized_entries():
    fb = feed_body([feed_item("item.1", 1792799457.5)])
    nb = notif_body([{"id": "notification.1", "html": "x", "timestamp": 1}])
    cl = convlist_body([conv_entry("conv.1", "msg.1", "", "2026-11-05T23:07:19+00:00")])
    _, missing = A.parse_site_bodies([{"url": FEED_URL_, "body": fb}, {"url": NOTIF_URL_, "body": nb}, {"url": GQL_URL_, "body": cl}])
    assert missing == ["最新会话全文"]
    assert A.parse_feed_json(json.dumps({"status": "OK", "response": {"items": {"objects": [{"type": "item", "thing": {}}]}}})) is None
    assert A.parse_notifications_json(json.dumps({"status": "OK", "response": {"sections": [{"objects": [{"text": "x"}]}]}})) is None


# Red if: changed list / notification shape is treated as "none"; a preview-only API result poses as full text without reporting missing; preview-only old messages are dropped and unsearchable
def test_shape_changes_and_preview_only_full_text_reported():
    assert A.parse_conversation_list(json.dumps({"data": {"conversationsSearch": {"conversationsConnection": {"edges": [{"conv": {}}]}}}})) is None
    assert A.parse_conversation_list(convlist_body([])) == []
    assert A.parse_notifications_json(json.dumps({"status": "OK", "response": {"sections": [{"name": "x", "items": []}]}})) is None
    m = {"message": {"id": "msg.1", "contentPreview": "short preview", "createDate": "2026-11-05T23:07:19+00:00", "authorId": TEACHER}}
    items, missing = A.parse_site_bodies([{"url": FEED_URL_, "body": feed_body([])},
                                          {"url": NOTIF_URL_, "body": notif_body([])},
                                          {"url": GQL_URL_, "body": convlist_body([conv_entry("conv.1", "msg.1", "short preview", "2026-11-05T23:07:19+00:00")])},
                                          {"url": GQL_URL_, "body": body([m])}])
    assert "最新会话全文" in missing and [x["key"] for x in items] == ["convprev:msg.1"]
    m0 = {"message": {"id": "msg.0", "contentPreview": "older preview only", "createDate": "2026-11-01T23:07:19+00:00", "authorId": TEACHER}}
    m2 = gmsg("msg.2", "full body text", "2026-11-05T23:07:19.949000+00:00")
    items, missing = A.parse_site_bodies([{"url": FEED_URL_, "body": feed_body([])}, {"url": NOTIF_URL_, "body": notif_body([])},
                                          {"url": GQL_URL_, "body": body([m0, m2])}])
    assert missing == ["会话列表", "最新会话全文"] and sorted((x["kind"], x["key"]) for x in items) == [("会话预览", "convprev:msg.0"), ("消息", "msg:msg.2")]


# Red if: a text preview followed by a text-less attachment version of the same message loses the text
def test_textless_version_does_not_replace_preview():
    pre = {"message": {"id": "msg.1", "contentPreview": "short", "createDate": "2026-11-05T23:07:19+00:00", "authorId": TEACHER}}
    att = gmsg("msg.1", "", "2026-11-05T23:07:19+00:00", img=url("p.jpg"))
    att["message"]["contentPreview"] = ""
    r = A.parse_captured([{"url": GQL_URL_, "body": body([pre])}, {"url": GQL_URL_, "body": body([att])}])
    assert [(m["text"], m.get("preview_only")) for m in r[CID]] == [("short", True)]


# Red if: for the same key, only the first (shorter) of the list preview and in-conversation preview is kept, losing the other's text
def test_same_key_keeps_longer_preview():
    pre = {"message": {"id": "msg.1", "contentPreview": "short preview but longer than list one", "createDate": "2026-11-05T23:07:19+00:00", "authorId": TEACHER}}
    items, _ = A.parse_site_bodies([{"url": FEED_URL_, "body": feed_body([])}, {"url": NOTIF_URL_, "body": notif_body([])},
                                    {"url": GQL_URL_, "body": convlist_body([conv_entry("conv.1", "msg.1", "short", "2026-11-05T23:07:19+00:00")])},
                                    {"url": GQL_URL_, "body": body([pre])}])
    assert [x["key"] for x in items] == ["convprev:msg.1"] and "longer than list one" in items[0]["text"]


# Red if: a preview without sender / label has no header line and dedupe eats the first body line as a header
def test_preview_without_name_keeps_first_line():
    out = A.parse_conversation_list(convlist_body([conv_entry("conv.1", "msg.1", "edited first line\nsame tail", "2026-11-05T23:07:19+00:00", name="")]))
    assert out[0]["text"] == "\nedited first line\nsame tail"
    hits = {"convprev:msg.1": out[0], "msg:msg.1": {"text": "x | y\n\noriginal first line\nsame tail"}}
    assert A.shadowed(hits, set(hits)) == set()


# Red if: merging non-preview entries of the same key (e.g. two single-line copies of a notification) drops the first line as a header
def test_same_key_notifications_merge_whole_text():
    n1 = notif_body([{"id": "notification.1", "html": "original notice", "timestamp": 1}])
    n2 = notif_body([{"id": "notification.1", "html": "updated notice", "timestamp": 1}])
    items, _ = A.parse_site_bodies([{"url": FEED_URL_, "body": feed_body([])}, {"url": NOTIF_URL_, "body": n1}, {"url": NOTIF_URL_, "body": n2}])
    assert [x["text"] for x in items] == ["original notice\nupdated notice"]


# Red if: merging list and in-conversation previews of one message drops a sender unique to the latter's header
def test_preview_merge_keeps_both_headers():
    pre = {"message": {"id": "msg.1", "contentPreview": "hello families", "createDate": "2026-11-05T23:07:19+00:00", "authorId": TEACHER}}
    items, _ = A.parse_site_bodies([{"url": FEED_URL_, "body": feed_body([])}, {"url": NOTIF_URL_, "body": notif_body([])},
                                    {"url": GQL_URL_, "body": convlist_body([conv_entry("conv.1", "msg.1", "hello families", "2026-11-05T23:07:19+00:00", name="", label="Library")])},
                                    {"url": GQL_URL_, "body": PEOPLE}, {"url": GQL_URL_, "body": body([pre])}])
    head = items[0]["text"].partition("\n")[0]
    assert "Library" in head and "Ms. Teacher" in head


def _site(*gql):
    return A.parse_site_bodies([{"url": FEED_URL_, "body": feed_body([])}, {"url": NOTIF_URL_, "body": notif_body([])}]
                               + [{"url": GQL_URL_, "body": g} for g in gql])


def _pre(mid, text, created="2026-11-05T23:07:19+00:00"):
    return {"message": {"id": mid, "contentPreview": text, "createDate": created, "authorId": TEACHER}}


# Red if: parse_captured starts merging / picking versions (klasso_watch uses it in production; behaviour must stay: first copy of a message wins)
def test_parse_captured_unchanged_first_arrival_kept():
    r = A.parse_captured([{"url": GQL_URL_, "body": body([_pre("msg.1", "short")])},
                          {"url": GQL_URL_, "body": body([gmsg("msg.1", "full body", "2026-11-05T23:07:19+00:00")])}])
    assert [m["text"] for m in r[CID]] == ["short"]


# Red if: only one of the preview and full-text versions is kept (can't tell which is newer; dropping either may lose content); preview-only not reported missing; pure-attachment messages falsely reported missing
def test_search_keeps_every_version_and_reports_preview_only():
    items, missing = _site(body([_pre("msg.1", "edited rehearsal")]), body([gmsg("msg.1", "full body about concert", "2026-11-05T23:07:19+00:00")]))
    assert sorted(x["key"] for x in items) == ["convprev:msg.1", "msg:msg.1"] and "最新会话全文" in missing
    att = gmsg("msg.3", "", "2026-11-05T23:09:19+00:00", img=url("p.jpg"))
    att["message"]["contentPreview"] = ""
    items, missing = _site(body([att, gmsg("msg.2", "full", "2026-11-05T23:07:19+00:00")]))
    assert missing == ["会话列表"] and [x["key"] for x in items] == ["msg:msg.2"]


# Red if: one of several non-overlapping texts for a key is dropped; a name unique to a preview header is lost; one of two full texts of a message is dropped
def test_same_key_versions_merged_losslessly():
    items, _ = _site(convlist_body([conv_entry("conv.1", "msg.1", "edited: rehearsal", "2026-11-05T23:07:19+00:00", name="", label="Library")]),
                     PEOPLE, body([_pre("msg.1", "original long text about the concert")]))
    assert len(items) == 1 and "concert" in items[0]["text"] and "rehearsal" in items[0]["text"]
    head = items[0]["text"].partition("\n")[0]
    assert "Library" in head and "Ms. Teacher" in head
    items, _ = _site(body([gmsg("msg.1", "first full", "2026-11-05T23:07:19+00:00")]), body([gmsg("msg.1", "second full", "2026-11-05T23:07:19+00:00")]))
    assert len(items) == 1 and "first full" in items[0]["text"] and "second full" in items[0]["text"]


# Red if: a list preview not matching the full text (edited / out of sync) still claims the latest full conversation was searched
def test_list_preview_mismatch_reports_missing():
    _, missing = _site(convlist_body([conv_entry("conv.1", "msg.1", "edited text", "2026-11-05T23:07:19+00:00")]),
                       body([gmsg("msg.1", "original body", "2026-11-05T23:07:19+00:00")]))
    assert missing == ["最新会话全文"]
    _, missing = _site(convlist_body([conv_entry("conv.1", "msg.1", "original", "2026-11-05T23:07:19+00:00")]),
                       body([gmsg("msg.1", "original body", "2026-11-05T23:07:19+00:00")]))
    assert missing == []


# Red if: comparison includes the full text's header (sender / time), so with body "Bob" and sender "Alice" a preview "Alice" falsely matches
def test_preview_compared_with_message_body_only():
    alice = json.dumps({"data": {"p": {"person": {"id": TEACHER, "displayName": "Alice"}}}})
    items, missing = _site(alice, convlist_body([conv_entry("conv.1", "msg.1", "Alice", "2026-11-05T23:07:19+00:00")]),
                           body([gmsg("msg.1", "Bob", "2026-11-05T23:07:19+00:00")]))
    assert missing == ["最新会话全文"]
    hits = {x["key"]: x for x in items}
    assert A.shadowed(hits, set(hits)) == set()


# Red if: Klasso's trailing "..." on truncated previews never matches the full text -> real data always falsely reports the latest full text missing
def test_truncated_preview_with_ellipsis_matches_full():
    full = "Dear K2 Families, I wanted to let you know that I will be away tomorrow. She will continue with the planned learning"
    items, missing = _site(convlist_body([conv_entry("conv.1", "msg.1", "Dear K2 Families,\n\n\u200b\n\nI wanted to let you know that I will be away tomorrow. She will continue...",
                                                     "2026-11-05T23:07:19+00:00")]),
                           body([gmsg("msg.1", full, "2026-11-05T23:07:19+00:00")]))
    assert missing == []
    hits = {x["key"]: x for x in items}
    assert A.shadowed(hits, set(hits)) == {"convprev:msg.1"}


# Red if: a message with both a preview-only version and a matching full version is still reported missing (false alert)
def test_preview_only_version_with_matching_full_not_missing():
    _, missing = _site(body([_pre("msg.1", "original...")]), body([gmsg("msg.1", "original body", "2026-11-05T23:07:19+00:00")]))
    assert missing == ["会话列表"]
    _, missing = _site(body([_pre("msg.1", "original...")]))
    assert missing == ["会话列表", "最新会话全文"]


# Red if: previews "hello..." and "hello world" merge into two paragraphs and falsely report missing; the first paragraph of a message without sender / time is cut as a header
def test_truncated_previews_merge_and_headless_message_body():
    items, missing = _site(convlist_body([conv_entry("conv.1", "msg.1", "hello...", "2026-11-05T23:07:19+00:00")]),
                           body([_pre("msg.1", "hello world")]), body([gmsg("msg.1", "hello world", "2026-11-05T23:07:19+00:00")]))
    assert missing == []
    m = gmsg("msg.2", "first para\n\nsecond para", "")
    m["message"]["authorId"] = ""
    items, missing = _site(convlist_body([conv_entry("conv.1", "msg.2", "first para second...", "")]), body([m]))
    assert missing == [] and [x for x in items if x["key"] == "msg:msg.2"][0]["text"] == "\n\nfirst para\n\nsecond para"


# ---------------------------------------------------------------- full text is markdown, preview is plain text
# Shape mirrors a real class announcement (names / links fake): the full conversation content is turndown-style
# markdown: bold heading right after \xa0, bold links, bold blank line `**​\n**`, paragraph gaps `\n\n​\n\n`; the list contentPreview is plain text, truncated with "...".
MD_FULL = ("Dear K2 Families,\n\n​\n\nWe hope you’re having a wonderful weekend!\n\n​\n\n"
           "We’re excited to invite you to watch our\xa0**K2 November Highlights**. This short video captures some of the special moments, "
           "learning, and fun your child experienced throughout this month — including our Remembrance Day activities.\n\n​\n\n"
           "You can watch the highlights here:\n\n​\n**https://youtu.be/TESTVIDEO01**\n\n**​\n**\n\n"
           "We hope you enjoy seeing the joy and growth.\n\n​\n\nWarm regards,\n\n​\n\nMs. Teacher")
MD_PREV = ("Dear K2 Families,\nWe hope you’re having a wonderful weekend!\nWe’re excited to invite you to watch our\xa0K2 November Highlights. "
           "This short video captures some of the special moments, learning, a...")


# Red if: markdown isn't stripped from the full text before comparing -> one bold word makes the latest full text look unread and two searches in a row falsely alert the owner;
# or the stripping modifies the stored / pushed original
def test_replay_1121_bold_full_text_matches_plain_preview():
    items, missing = _site(convlist_body([conv_entry("conv.1", "msg.1", MD_PREV, "2026-11-21T23:50:00+00:00")]),
                           body([gmsg("msg.1", MD_FULL, "2026-11-21T23:50:00+00:00")]))
    assert missing == []
    hits = {x["key"]: x for x in items}
    assert A.shadowed(hits, set(hits)) == {"convprev:msg.1"}              # search results report only the full text
    assert "**K2 November Highlights**" in hits["msg:msg.1"]["text"]       # markup stripped only for comparison; entry text untouched


# Red if: only ** is stripped, not other turndown markup (_italic_, [text](link), \- escapes, *   lists, 1.  numbering, `code`, ![img](src)) -> such messages still falsely report missing;
# escaped literals (\_ \* \[ \-) not restored / removed as syntax, _ inside `code` removed, literal ~ / ~~ (paired or not) removed, a literal "- " after a zero-width space
# treated as a list marker, or \" in a link title not recognized -> mismatch with the literal preview
@pytest.mark.parametrize("full,prev", [
    ("Please read _Chicka Chicka Boom Boom_ and _Chrysanthemum_ at home", "Please read Chicka Chicka Boom Boom and Chrysanthemum at home"),
    ("Fill in [K2 Field Trip\xa0 – Fill out form](https://forms.example/r/TEST01) by Friday", "Fill in K2 Field Trip\xa0 – Fill out form by Friday"),
    ("Bring:\n\n*   **Muddy Buddy**: labelled\n*   Snack & Lunch\n\n\\- Ms. T", "Bring:\nMuddy Buddy: labelled\nSnack & Lunch\n- Ms. T"),
    ("Door code A\\_12, file\\_name.pdf, use \\[A\\](B) about ~30 min", "Door code A_12, file_name.pdf, use [A](B) about ~30 min"),
    ("Steps:\n\n1.  Return books\n2.  Bring a bag\n\n1\\. not a list", "Steps:\nReturn books\nBring a bag\n1. not a list"),
    ("Volunteer\n\n\\*Criminal record check is required.\\* Thanks", "Volunteer\n*Criminal record check is required.* Thanks"),
    ("Wednesday, room `K2-B`, see ![map](https://assets.example/m.png)", "Wednesday, room K2-B, see map"),
    ("Gate code `A_12` and `` `b` ``, today", "Gate code A_12 and `b`, today"),
    ("about ~~30 min, ~~old~~ new", "about ~~30 min, ~~old~~ new"),
    ("Code ~~A12~~ is valid", "Code ~~A12~~ is valid"),                                                # paired literal ~~
    ("Thanks!\n\n\u200b- Ms. T", "Thanks!\n- Ms. T"),
    ("See [form](https://forms.example/f \"Sign \\\"up\\\"\") now", "See form now"),
])
def test_markdown_full_text_matches_plain_preview(full, prev):
    items, missing = _site(convlist_body([conv_entry("conv.1", "msg.1", prev, "2026-11-21T23:50:00+00:00")]),
                           body([gmsg("msg.1", full, "2026-11-21T23:50:00+00:00")]))
    assert missing == []
    hits = {x["key"]: x for x in items}
    assert A.shadowed(hits, set(hits)) == {"convprev:msg.1"}


# Red if: stripping goes too far (flattening words / letters only) -> a genuinely different preview (edited, renamed) counts as read and gets hidden
def test_markdown_strip_still_reports_real_mismatch():
    full = MD_FULL.replace("K2 November Highlights", "K2 October Highlights")
    items, missing = _site(convlist_body([conv_entry("conv.1", "msg.1", MD_PREV, "2026-11-21T23:50:00+00:00")]),
                           body([gmsg("msg.1", full, "2026-11-21T23:50:00+00:00")]))
    assert missing == ["最新会话全文"]
    hits = {x["key"]: x for x in items}
    assert A.shadowed(hits, set(hits)) == set()
    _, missing = _site(convlist_body([conv_entry("conv.1", "msg.1", "Door code A12", "2026-11-21T23:50:00+00:00")]),      # preview changed the code: the literal _ is content
                       body([gmsg("msg.1", "Door code A\\_12", "2026-11-21T23:50:00+00:00")]))
    assert missing == ["最新会话全文"]


# Red if: _md_text strips paired ~~ as strikethrough again; turndown does not escape ~, so literal "Code ~~A12~~" is indistinguishable from strikethrough,
# and no real sample contains ~ at all => keep ~~ as is; stripping would hide an edited preview "Code A12" as read
# (missing not reported), and strikethrough around `code` containing ~~ would close early into "ab~~"
@pytest.mark.parametrize("full,prev", [
    ("Code ~~A12~~ is valid", "Code A12 is valid"),
    ("Bring ~~red~~ paper", "Bring red paper"),
])
def test_paired_literal_tildes_not_treated_as_strikethrough(full, prev):
    items, missing = _site(convlist_body([conv_entry("conv.1", "msg.1", prev, "2026-11-21T23:50:00+00:00")]),
                           body([gmsg("msg.1", full, "2026-11-21T23:50:00+00:00")]))
    assert missing == ["最新会话全文"]
    hits = {x["key"]: x for x in items}
    assert A.shadowed(hits, set(hits)) == set()


# Red if: ~~ is paired as strikethrough again -> strikethrough around `code` containing ~~ ("~~`a~~b`~~") closes inside the code, giving "ab~~";
# or ~~ inside `code` is modified
def test_tildes_around_inline_code_kept_verbatim():
    assert A._md_text("~~`a~~b`~~ ok") == "~~a~~b~~ ok"
    assert A._md_text("say `x ~~ y` and ~~z~~") == "say x ~~ y and ~~z~~"


# Red if: markdown stripping is applied in _merge_text (both copies are the same kind; not needed) -> a new version that only changed a link target / A_12 -> A12 is dropped as identical
def test_merge_keeps_versions_differing_only_in_link_or_literal_underscore():
    items, _ = _site(body([gmsg("msg.1", "Sign up [here](https://forms.example/OLD) by Friday", "2026-11-21T23:50:00+00:00")]),
                     body([gmsg("msg.1", "Sign up [here](https://forms.example/NEW) by Friday", "2026-11-21T23:50:00+00:00")]))
    assert [x["key"] for x in items] == ["msg:msg.1"] and "OLD" in items[0]["text"] and "NEW" in items[0]["text"]
    items, _ = _site(body([gmsg("msg.1", "Door code A\\_12", "2026-11-21T23:50:00+00:00")]), body([gmsg("msg.1", "Door code A12", "2026-11-21T23:50:00+00:00")]))
    assert "A\\_12" in items[0]["text"] and "A12" in items[0]["text"]


def test_catchup_skipped_whole_message_is_marked_unpushed(tmp_path):
    # Red if: a backfill item on a first conversation read is skipped entirely because its images were pushed (text not pushed), yet gmail treats sent: as proof -> notification email swallowed
    e = Env(tmp_path)
    e.run([conv("A", None)])
    e.run([conv("B", [NEW])])
    n = len(e.pushed)
    st = json.loads(e.state.read_text())
    st["api_convs"] = []
    st["msg_seen"] = []                                     # not even legacy text blocks: take the backfill branch, not the legacy branch
    st["img_assets"] = []                                   # asset-id ledger lost, fingerprint ledger intact: attachment counts as "new" -> backfill; fingerprint recognizes it after download
    st["seen"] = [k for k in st["seen"] if not k.startswith("conv:")]
    e.state.write_text(json.dumps(st))
    e.run([conv("C", [NEW])])
    st = json.loads(e.state.read_text())
    sents = [k for k in st["msg_seen"] if k.startswith("sent:")]
    assert len(e.pushed) == n and sents and set(sents) <= set(st.get("unpushed", []))


def test_silent_first_read_identity_goes_to_unpushed_and_ledger_start_kept(tmp_path):
    # Red if: old messages silently marked on a first read aren't recorded in unpushed (invisible to gmail's ambiguity check); the ledger start is reset each round (old sent: counted as proof again)
    e = Env(tmp_path)
    e.run([conv("A", None)])
    st = json.loads(e.state.read_text())
    assert st["unpushed_since"] > 0
    st["unpushed_since"] = since = 123.0                    # ledger started long ago
    e.state.write_text(json.dumps(st))
    e.run([conv("B", [OLD])])                               # old message in a new conversation: silently marked seen
    st = json.loads(e.state.read_text())
    sk = f"sent:{CID}|person.teacher-0001|2026-10-20T20:00:00.100"
    assert sk in st["unpushed"] and sk not in st["msg_seen"]
    assert st["unpushed_since"] == since


def test_ledger_truncation_moves_start_past_dropped_records(tmp_path):
    # Red if: after truncating unpushed / msg_seen the start doesn't move -> dropped records (unpushed / adjacent messages) are invisible, gmail's ambiguity check misses them and accepts wrong proof;
    #           or truncation moves the start to "now" -> msg_seen sits at its cap and proof is never accepted
    e = Env(tmp_path)
    e.run([conv("A", None)])
    st = json.loads(e.state.read_text())
    st["unpushed"] = [f"sent:x|p|2026-11-01T00:00:{i % 60:02d}+00:00" for i in range(W.MSG_SEEN_CAP)]
    st["msg_seen"] = ["sent:y|p|2026-11-02T00:00:00+00:00"] + [f"api:{i}" for i in range(W.MSG_SEEN_CAP - 1)]
    st["unpushed_since"] = 123.0
    e.state.write_text(json.dumps(st))
    e.run([conv("B", [OLD])])                               # record a few more -> both ledgers exceed their caps and get truncated
    st = json.loads(e.state.read_text())
    from datetime import datetime
    assert len(st["unpushed"]) == W.MSG_SEEN_CAP
    assert st["unpushed_since"] == datetime.fromisoformat("2026-11-02T00:00:00+00:00").timestamp() + 1

def test_new_conversation_message_spools_whole_conversation_for_convo_cal(tmp_path):
    # Red if: a conversation read via the API isn't handed in full (incl. old messages) to convo-cal for cancellations / time changes; after a failed delivery the next round doesn't retry (missed forever without new messages)
    e = Env(tmp_path)
    got = []

    def run(convs):
        d = {"feed": "Post Feed\n", "notifications": "Notifications\n", "convs": convs, "conv_sigs": [c["sig"] for c in convs], "feed_images": []}
        return W.run(fetch=lambda known: d, summarize=e.summarize, push=e.push, state_path=e.state, today=TODAY, sleep=lambda s: None,
                     download=e.download, alert_push=e.alert, now=lambda: NOW, convo_spool=lambda cid, ms: got.append((cid, [m["id"] for m in ms])))
    run([conv("A", None)])                                     # API unread: nothing to deliver
    assert got == []
    run([conv("B", [OLD])])
    run([conv("C", [OLD, NEW])])
    assert got[-1] == (CID, ["msg.OLD", "msg.NEW"])
    run([conv("D", [OLD, NEW])])                               # deliver every round even without new messages (retries a failed delivery; convo-cal doesn't rewrite unchanged content)
    assert len(got) == 3


# ---------------------------------------------------------------- shared handled ledger

LONG = gmsg("msg.LONG", "Dear K2 Families, we are excited to share some wonderful news about our grade two teacher today.",
            "2026-10-31T01:00:00.100")


def _run_with_ledger(e, convs, lg):
    d = {"feed": "Post Feed\n", "notifications": "Notifications\n", "convs": convs, "conv_sigs": [c["sig"] for c in convs], "feed_images": []}
    return W.run(fetch=lambda known: d, summarize=e.summarize, push=e.push, state_path=e.state, today=TODAY,
                 sleep=lambda s: None, download=e.download, alert_push=e.alert, now=lambda: NOW, ledger=lg)


def test_pushed_message_snippet_recorded_for_gmail(tmp_path):
    # Red if: pushed messages are not recorded in the ledger → Gmail's Klasso notification mail can only be matched by time window (missed ones were pushed again)
    from gideon.msgentry import ledger as L
    lg = lambda: L.open_ledger(tmp_path / "ledger.json", now=NOW.timestamp())
    e = Env(tmp_path)
    _run_with_ledger(e, [conv("A", None)], lg)
    _run_with_ledger(e, [conv("B", [OLD])], lg)
    _run_with_ledger(e, [conv("C", [OLD, LONG])], lg)
    assert len(e.pushed) == 1
    with lg() as led:
        text = '"Ms. Teacher: Dear K2 Families, we are excited to share some wonderful news about our grade two teacher today."'
        assert led.snip_hit(text, by="klasso", refs=[CID])                     # recorded under this conversation (Gmail checks the conversation the mail links to)
        assert not led.snip_hit(text, by="klasso", refs=["conv.OTHERCONV0001"])


def test_snippet_not_recorded_when_push_incomplete_and_images_never_covered(tmp_path):
    # Red if: snippets recorded on unknown / partial push (Gmail swallows that notification mail as pushed); an item with an image is "covered" by the text-only mail fallback (image lost)
    from gideon.msgentry import ledger as L
    lg = lambda: L.open_ledger(tmp_path / "ledger.json", now=NOW.timestamp())
    e = Env(tmp_path)
    e.push = lambda t, b, rid, images=(): e.pushed.append((t, b)) or "unknown"
    _run_with_ledger(e, [conv("A", None)], lg)
    _run_with_ledger(e, [conv("B", [OLD])], lg)
    _run_with_ledger(e, [conv("C", [OLD, LONG])], lg)
    with lg() as led:
        assert led.snip_hit("Dear K2 Families, we are excited to share some wonderful news about our grade two teacher today.",
                            by="klasso") is None
        led.add_body("Dear K2 Families, we are excited to share some wonderful news about our grade two teacher today.", by="gmail-fallback", ref=CID)
    item = {"kind": "消息", "key": f"conv:{CID}:api:x", "snip_texts": ["Dear K2 Families, we are excited to share some wonderful news "
                                                                     "about our grade two teacher today."]}
    assert W.snip_ref(item) == CID and W.snip_covered(item, lg)
    assert not W.snip_covered({**item, "images": ["https://x/1.jpg"]}, lg)


def test_message_already_pushed_by_gmail_fallback_not_pushed_again(tmp_path):
    # Red if: Gmail already pushed the same item via the notification mail and klasso-watch pushes it again after reading (two copies); and what it pushed must not serve as Gmail evidence (goes to unpushed)
    from gideon.msgentry import ledger as L
    lg = lambda: L.open_ledger(tmp_path / "ledger.json", now=NOW.timestamp())
    e = Env(tmp_path)
    _run_with_ledger(e, [conv("A", None)], lg)
    _run_with_ledger(e, [conv("B", [OLD])], lg)
    with lg() as led:
        led.add_body("Klasso: Ms. Teacher: Dear K2 Families, we are excited to share some wonderful news about our grade two teacher "
                     "today. https://app.klasso.example/messaging_app_redirect/c/conv.TESTCONV0001/", by="gmail-fallback", ref=CID)
    _run_with_ledger(e, [conv("C", [OLD, LONG])], lg)
    assert e.pushed == []
    st = json.loads(e.state.read_text())
    assert any(k.startswith(f"sent:{CID}|") and "2026-10-31T01:00" in k for k in st["unpushed"])
    _run_with_ledger(e, [conv("D", [OLD, LONG])], lg)                    # recorded as seen: not pushed next round either
    assert e.pushed == []


def test_preview_only_message_not_recorded_nor_covered():
    # Red if: the API gave only a preview (full text unread) yet it is recorded as full text → Gmail's full mail hits the preview and skips; or the preview is "covered" by the fallback body and not pushed
    item = {"kind": "消息", "key": f"conv:{CID}:api:x", "snip_texts": [], "snip_preview": True, "text": "Dear K2 Families, we are excited"}
    assert W.snip_texts(item) == []
    from gideon.msgentry import ledger as L
    lg = L.memory_ledger(now=NOW.timestamp())
    with lg() as led:
        led.add_body("Dear K2 Families, we are excited to share some wonderful news about our grade two teacher today.",
                     by="gmail-fallback", ref=CID)
    assert not W.snip_covered({**item, "snip_texts": ["Dear K2 Families, we are excited to share some wonderful news"]}, lg)
