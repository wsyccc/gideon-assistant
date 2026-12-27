"""Elsa video and cover delivery. Persist before sending; on an unknown failure only read back."""
from __future__ import annotations

import json
import time
from pathlib import Path

from gideon import notifycat, notifyfeishu
from gideon.connectors.feishu import LARK_DEFINITE_CODES, FeishuError, post_content, uuid_for

from . import video


def _im_client(fs, timeout: int):
    import lark_oapi as lark

    client = lark.Client.builder().domain(lark.FEISHU_DOMAIN).timeout(timeout).enable_set_token(True).build()
    option = lark.RequestOption.builder().tenant_access_token(fs.token()).build()
    return client.im.v1, option


def upload_mp4(fs, path: Path, duration: int) -> str:
    from lark_oapi.api.im.v1 import CreateFileRequest, CreateFileRequestBody

    im, option = _im_client(fs, 90)
    with path.open("rb") as stream:
        body = CreateFileRequestBody.builder().file_type("mp4").file_name("klasso.mp4").duration(duration).file(stream).build()
        result = im.file.create(CreateFileRequest.builder().request_body(body).build(), option)
    if not result.success() or not result.data or not result.data.file_key:
        raise FeishuError("Klasso MP4 upload rejected")
    return result.data.file_key


def send_message(fs, chat: str, msg_type: str, content: str, uuid: str) -> str:
    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

    im, option = _im_client(fs, 20)
    body = CreateMessageRequestBody.builder().receive_id(chat).msg_type(msg_type).content(content).uuid(uuid).build()
    request = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
    result = im.message.create(request, option)
    if not result.success():
        exc = FeishuError(f"Klasso message send rejected: code={result.code}")
        exc.api = result.code in LARK_DEFINITE_CODES
        raise exc
    return (result.data and result.data.message_id) or ""


class Delivery:
    """One receipt per video; writes are protected by the outer klasso-watch round lock."""

    def __init__(self, directory: Path, save, *, fs=None, chat="", upload=upload_mp4, send=send_message):
        self.directory, self.save, self.upload, self.send = directory, save, upload, send
        self.fs, self.chat = fs, chat

    def _connect(self):
        if self.fs is None:
            table = notifycat.load()
            cat = table.categories["klasso"]
            if table.mode_for(cat) != "feishu" or not cat.chat_id:
                raise FeishuError("Klasso video needs the configured Feishu school chat")
            self.chat = cat.chat_id
            self.fs = notifyfeishu.default_fs_for(table.bots[cat.bot])
        return self.fs

    def receipt(self, asset: str) -> Path:
        return self.directory / (video.resource_key(asset) + ".json")

    def existing(self, asset: str) -> bool:
        return self.receipt(asset).is_file()

    def _matches(self, row: dict, msg: dict | None) -> bool:
        if not msg or msg.get("chat_id") != row["chat_id"] or msg.get("msg_type") != row["msg_type"] or msg.get("deleted"):
            return False
        content = json.loads((msg.get("body") or {}).get("content") or "{}")
        if row["msg_type"] == "media":
            return isinstance(content, dict) and content.get("file_key") == row["resource"]
        return video.FALLBACK in json.dumps(content, ensure_ascii=False) and (
            not row["resource"] or row["resource"] in json.dumps(content))

    def _readback(self, row: dict) -> str:
        fs = self._connect()
        if mid := row.get("message_id"):
            msg = fs.get_message_raw(mid)
            return mid if self._matches(row, msg) and msg["message_id"] == mid else ""
        # When the POST reply is lost, find it in the original chat by this upload's unique file_key / image_key; plain text cannot be matched reliably.
        if row["resource"]:
            found = [m["message_id"] for m in fs.chat_messages(row["chat_id"], start=row["started"])
                     if m.get("message_id") and self._matches(row, m)]
            if len(found) == 1:
                return found[0]
        return ""

    def reconcile(self, asset: str) -> str:
        receipt = self.receipt(asset)
        try:
            row = json.loads(receipt.read_text())
            if row["status"] == "verified":
                return "verified"
            if mid := self._readback(row):
                self.save(receipt, {**row, "status": "verified", "message_id": mid})
                return "verified"
        except (OSError, RuntimeError, KeyError, ValueError, notifycat.NotifyConfigError):
            pass
        return "unknown"

    def _send(self, asset: str, msg_type: str, content: str, resource: str) -> str:
        receipt = self.receipt(asset)
        rid = "klasso-video-" + video.resource_key(asset)
        row = {"request_id": rid, "status": "sending", "chat_id": self.chat, "msg_type": msg_type, "resource": resource, "started": int(time.time())}
        self.save(receipt, row)
        try:
            mid = self.send(self.fs, self.chat, msg_type, content, uuid_for(rid))
        except FeishuError as exc:
            if getattr(exc, "api", False):
                receipt.unlink()
                return "failed"
            return "unknown"
        except (OSError, ValueError):
            return "unknown"
        if mid:
            self.save(receipt, {**row, "message_id": mid})
        return self.reconcile(asset)

    def media(self, asset: str, path: Path, duration: int) -> str:
        if self.existing(asset):
            return self.reconcile(asset)
        try:
            key = self.upload(self._connect(), path, duration)
        except (OSError, RuntimeError, ValueError, notifycat.NotifyConfigError):
            return "failed"
        return self._send(asset, "media", json.dumps({"file_key": key}), key)

    def fallback(self, asset: str, poster: Path | None) -> str:
        if self.existing(asset):
            return self.reconcile(asset)
        try:
            fs = self._connect()
        except (OSError, RuntimeError, ValueError, notifycat.NotifyConfigError):
            return "failed"
        key = ""
        if poster:
            try:
                key = fs.upload_image(poster.read_bytes(), poster.name)
            except (OSError, FeishuError):
                pass
        blocks = [("text", video.FALLBACK)]
        if key:
            blocks.append(("img", key))
        return self._send(asset, "post", post_content("Klasso 视频", blocks), key)
