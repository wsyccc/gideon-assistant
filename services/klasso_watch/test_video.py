import json
import struct
import subprocess
import sys
from types import SimpleNamespace

import pytest

from gideon.connectors.feishu import FeishuError, uuid_for
from services.klasso_watch import klasso_api as A
from services.klasso_watch import video, video_sample
from services.klasso_watch import video_delivery
from services.klasso_watch.test_api import W
from services.klasso_watch.video_delivery import Delivery


VIDEO = "https://assets.klasso.example/example/teacher.mp4"
COVER = "https://assets.klasso.example/example/cover.jpg"


def test_parse_message_video():
    # Red: videoUrl is ignored, or the same original is also processed as an ordinary attachment.
    item = {"videoUrl": VIDEO + "?sig=one", "compositeImageUrl": COVER, "attachment": {"url": VIDEO + "?sig=two"}}
    message = {"id": "msg.video", "item": item}
    body = {"data": {"conversation": {"conversation": {"id": "conv.example", "messagesConnection": {"edges": [{"message": message}]}}}}}
    _, [parsed] = A.parse_conversation(json.dumps(body))
    assert parsed["attachments"] == [
        {"kind": "video", "url": VIDEO + "?sig=one", "name": "", "asset": A.asset_id(VIDEO), "cover": COVER},
        {"kind": "image", "url": COVER, "name": "", "asset": A.asset_id(COVER)},
    ]


def test_parse_video_feed_and_detail():
    # Red: only the cover or the first page is read, or a new signature counts the same video again.
    first = {"videoUrl": VIDEO + "?sig=one", "composite_image_url": COVER}
    second = {"video_url": VIDEO.replace("teacher", "other")}
    it = {"item_id": "item.example", "num_pages": 3, "pages": {"objects": [first, second, {"video_url": VIDEO + "?sig=two"}]}}
    detail = A.parse_item_json(json.dumps({"status": "OK", "response": {"item": it}}))
    it["pages"] = {"objects": [first]}
    [feed] = A.parse_feed_json(json.dumps({"status": "OK", "response": {"items": {"objects": [{"item": it}]}}}))
    assert [a["asset"] for a in detail["videos"]] == [A.asset_id(VIDEO), A.asset_id(second["video_url"])]
    assert feed["videos"] == detail["videos"][:1] and feed["videos"][0]["cover"] == COVER


def test_late_message_response_adds_video_without_replacing_text():
    # Red: the fetch window reads the text of an id first, and the video that arrives later is dropped.
    first = [{"id": "msg.same", "text": "teacher text", "attachments": []}]
    v = A.video_attachment({"videoUrl": VIDEO})
    A.merge_captured(first, [{"id": "msg.same", "text": "preview", "attachments": [v]}])
    assert first == [{"id": "msg.same", "text": "teacher text", "attachments": [v]}]


def test_capture_real_shape_strips_private_fields_and_url_signatures(tmp_path):
    # Red: raw signatures, person ids or message text land in the fixture, or it cannot replay after redaction.
    msg = {"id": "private-id", "content": "private-text", "item": {"videoUrl": VIDEO + ":::expiry:::secret?token=secret",
           "compositeImageUrl": COVER + "?token=secret", "credential": "secret"}}
    raw = {"data": {"conversation": {"conversation": {"id": "private-conv", "messagesConnection": {"edges": [{"message": msg}]}}}}}
    path = tmp_path / "message.json"
    video_sample.capture(tmp_path, "message", [{"body": json.dumps(raw)}], W.save_state, lambda msg: None)
    saved = path.read_text()
    assert all(s not in saved for s in ("secret", "private", "teacher.mp4", ":::"))
    assert A.parse_conversation(saved)[1][0]["attachments"][0]["kind"] == "video"
    video_sample.capture(tmp_path, "message", [{"body": "{}"}], W.save_state, lambda msg: None)
    assert path.read_text() == saved


def _box(tag: bytes, payload: bytes):
    return struct.pack(">I4s", 8 + len(payload), tag) + payload


def _clip(*, duration=1500, handler=b"vide"):
    header = _box(b"mvhd", bytes(12) + struct.pack(">II", 1000, duration))
    track = _box(b"trak", _box(b"mdia", _box(b"hdlr", bytes(8) + handler)))
    return _box(b"ftyp", b"isom" + bytes(4)) + _box(b"moov", header + track)


def test_inspect_video_checks_size_duration_and_video_track(tmp_path, monkeypatch):
    # Red: any file is taken as MP4, audio or zero duration is accepted, or a file exactly at the limit is judged too big.
    path = tmp_path / "clip.mp4"
    path.write_bytes(_clip())
    monkeypatch.setattr(video, "MAX_BYTES", path.stat().st_size)
    assert video.inspect_video(path) == ("ready", 1500)
    path.write_bytes(_clip() + _box(b"mdat", b"1"))
    assert video.inspect_video(path) == ("compress", 1500)
    path.write_bytes(_clip(handler=b"soun"))
    assert video.inspect_video(path) == ("compress", 0)
    path.write_bytes(_clip(duration=0))
    assert video.inspect_video(path) == ("compress", 0)
    path.write_bytes(b"<html>bad</html>")
    assert video.inspect_video(path) == ("compress", 0)


def test_archive_original_and_verify_hash(tmp_path):
    # Red: a compressed path or an unverified direct write is archived as the original.
    original = tmp_path / "original"
    original.write_bytes(_clip())
    calls = []

    def run(argv, *, stdin, capture_output, timeout):
        calls.append((argv, stdin.read()))
        return type("SSHResult", (), {"returncode": 1})()

    assert not video.archive(A.asset_id(VIDEO), original, run=run)
    args, data = calls[0]
    assert data == _clip() and "gideon/school-videos/" in args[-1]
    assert "original.part" in args[-1] and "sha256sum" in args[-1] and "&& check" in args[-1]


class Feishu:
    def __init__(self, *, uncertain=False):
        self.posts = []
        self.reads = []
        self.ok = False
        self.uncertain = uncertain
        self.messages = []

    def send(self, fs, chat, msg_type, content, uuid):
        assert fs is self
        self.posts.append({"receive_id": chat, "msg_type": msg_type, "content": content, "uuid": uuid})
        if self.uncertain:
            raise FeishuError("send status unclear")
        return "om_video"

    def get_message_raw(self, mid):
        self.reads.append(mid)
        row = self.posts[-1]
        return {"message_id": mid, "msg_type": row["msg_type"] if self.ok else "file", "chat_id": row["receive_id"],
                "body": {"content": row["content"]}}

    def chat_messages(self, chat, *, start):
        return self.messages

    def upload_image(self, data, filename):
        assert data == b"cover"
        return "img_cover"


def test_delivery_readback_replays_by_message_id_without_resending(tmp_path):
    # Red: resending on trust in the POST reply or a wrong first read-back type; the real path must send media with the UUID of the request_id.
    fs = Feishu()
    delivery = Delivery(tmp_path, W.save_state, fs=fs, chat="oc_family", upload=lambda fs, path, duration: "file_clip", send=fs.send)
    asset = A.asset_id(VIDEO)
    assert delivery.media(asset, tmp_path / "clip.mp4", 1500) == "unknown"
    saved = json.loads(delivery.receipt(asset).read_text())
    assert saved["message_id"] == "om_video" and saved["status"] == "sending"
    assert fs.posts[0] == {"receive_id": "oc_family", "msg_type": "media", "content": '{"file_key": "file_clip"}',
                           "uuid": uuid_for(saved["request_id"])}
    fs.ok = True
    assert delivery.media(asset, tmp_path / "other.mp4", 10) == "verified"
    assert delivery.fallback(asset, None) == "verified"
    assert len(fs.posts) == 1 and fs.reads == ["om_video", "om_video"]


def test_delivery_uncertain_never_posts_a_cover_or_resends(tmp_path):
    # Red: swapping the cover or resending after a network timeout, so the user gets it twice.
    fs = Feishu(uncertain=True)
    delivery = Delivery(tmp_path, W.save_state, fs=fs, chat="oc_family", upload=lambda fs, path, duration: "file_clip", send=fs.send)
    assert delivery.media("asset", tmp_path / "clip.mp4", 1500) == "unknown"
    assert delivery.fallback("asset", None) == "unknown" and len(fs.posts) == 1
    fs.ok = True
    msg = fs.get_message_raw("om_video")
    fs.messages = [{**msg, "chat_id": "other-chat"}, msg]
    assert delivery.reconcile("asset") == "verified" and len(fs.posts) == 1


def test_cover_fallback_sends_image_and_text(tmp_path):
    # Red: the cover or hint is dropped, or success is reported without a Feishu read-back.
    fs = Feishu()
    fs.ok = True
    poster = tmp_path / "cover.jpg"
    poster.write_bytes(b"cover")
    delivery = Delivery(tmp_path, W.save_state, fs=fs, chat="oc_family", send=fs.send)
    assert delivery.fallback("asset", poster) == "verified"
    msg = fs.posts[0]
    assert msg["msg_type"] == "post"
    assert "img_cover" in msg["content"] and video.FALLBACK in json.dumps(json.loads(msg["content"]), ensure_ascii=False)


def test_feishu_sdk_uses_mp4_upload_and_media_send(tmp_path, monkeypatch):
    # Red: the SDK is passed the wrong file type, duration or receiver type, or loses the UUID.
    def upload(req, option):
        body = req.body
        assert (body.file_type, body.duration, body.file.read()) == ("mp4", 1500, b"clip")
        return SimpleNamespace(success=lambda: True, data=SimpleNamespace(file_key="file_clip"))

    def send(req, option):
        body = req.body
        assert req.queries == [("receive_id_type", "chat_id")]
        assert (body.receive_id, body.msg_type, body.uuid, json.loads(body.content)) == ("oc_family", "media", "uuid", {"file_key": "file_clip"})
        return SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_video"))

    im = SimpleNamespace(file=SimpleNamespace(create=upload), message=SimpleNamespace(create=send))
    monkeypatch.setattr(video_delivery, "_im_client", lambda fs, timeout: (im, None))
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"clip")
    assert video_delivery.upload_mp4(None, path, 1500) == "file_clip"
    assert video_delivery.send_message(None, "oc_family", "media", '{"file_key":"file_clip"}', "uuid") == "om_video"


def test_video_wiring_in_standalone_watch_entrypoint(tmp_path):
    # Red: cron starts watch.py by file path and main imports services before the repo root is on sys.path.
    script = """
import importlib.util
import sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("klasso_entry", sys.argv[1])
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)
watch.FG.prune_records = lambda: None
watch.default_state_path = lambda: Path(sys.argv[2]) / "seen.json"
def run(**kwargs):
    assert "video_delivery" in kwargs and "video_archive" in kwargs
    return 0
watch.run = run
raise SystemExit(watch.main([]))
"""
    result = subprocess.run([sys.executable, "-I", "-c", script, W.__file__, str(tmp_path)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("url", ["http://assets.klasso.example/video.mp4", "https://assets.klasso.example.example.org/video.mp4"])
def test_download_rejects_non_klasso_https(tmp_path, url):
    # Red: a network request accepts an arbitrary or non-HTTPS URL.
    assert not video.download(url, tmp_path / "clip", opener=object())
