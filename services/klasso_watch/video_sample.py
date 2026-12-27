"""Keep the minimal API structure of the first video-bearing JSON captured; no credentials, people, body text or object ids are written."""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

from . import klasso_api as api

VIDEO_FIELDS = ("videoUrl", "video_url")
COVER_FIELDS = ("compositeImageUrl", "composite_image_url", "main_image_url")


def _fragment(item: dict) -> dict:
    def clean(url: str, label: str) -> str:
        u = urlsplit(url)
        ext = Path(u.path.split(":::")[0]).suffix.lower()
        ext = ext if ext in {".mp4", ".mov", ".webm", ".jpg", ".jpeg", ".png", ".webp", ".m3u8"} else ""
        host = u.hostname if u.hostname and u.hostname.endswith(".klasso.example") else "asset.example.invalid"
        return f"{u.scheme}://{host}/example/{label}{ext}"

    frag = {}
    for key in (*VIDEO_FIELDS, *COVER_FIELDS):
        if isinstance(item.get(key), str) and item[key]:
            frag[key] = clean(item[key], "video" if key in VIDEO_FIELDS else "cover")
        elif key in item and item[key] is None:
            frag[key] = None
    return frag


def _has_video(item: dict) -> bool:
    return any(isinstance(item.get(k), str) and item[k] for k in VIDEO_FIELDS)


def sample_fragment(kind: str, raw: str) -> dict:
    if kind == "message":
        conv = json.loads(raw)["data"]["conversation"]["conversation"]
        for edge in conv["messagesConnection"]["edges"]:
            message = edge.get("message") or {}
            item = message.get("item") or {}
            if not message.get("isRemoved") and _has_video(item):
                conv = {"id": "conv.fixture", "messagesConnection": {"edges": [{"message": {"id": "msg.fixture", "item": _fragment(item)}}]}}
                return {"data": {"conversation": {"conversation": conv}}}
        return {}
    response = api._ok_response(raw) or {}
    items = [response.get("item")] if kind == "detail" else [o.get("item") for o in api._objs(response.get("items"))]
    for item in items:
        if not isinstance(item, dict):
            continue
        page = next((p for p in api._objs(item.get("pages")) if _has_video(p)), None)
        if _has_video(item) or page:
            post = {"item_id": "item.fixture", **_fragment(item)}
            if page:
                post["pages"] = {"objects": [_fragment(page)]}
            payload = {"item": post} if kind == "detail" else {"items": {"objects": [{"item": post}]}}
            return {"status": "OK", "response": payload}
    return {}


def capture(directory: Path, kind: str, responses: list[dict], save, log) -> None:
    path = directory / f"{kind}.json"
    if path.exists():
        return
    for response in responses:
        try:
            sample = sample_fragment(kind, response.get("body", ""))
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            continue
        if sample:
            try:
                save(path, sample)
                log(f"Klasso saved a sanitized video API sample {path.name}")
            except OSError:
                log(f"Klasso could not save the sanitized video API sample {path.name}")
            return
