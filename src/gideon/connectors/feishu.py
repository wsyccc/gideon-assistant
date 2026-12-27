# -*- coding: utf-8 -*-
"""Lark (international Feishu) channel: send messages, reply in threads, read thread context.

- stdlib urllib only; tenant_access_token cached in memory (refreshed 5 minutes early). The App Secret is fetched
  only via secretstore into memory - never written to disk, argv, logs or exception text.
- Success is judged by `code == 0` in the returned JSON.
- Every outgoing message carries a uuid (same business key -> same uuid; Lark dedups within 1 hour), so
  network-layer retries never double-send.
- `http` is injectable (tests use a fake, network sealed); the real HTTP lives only in `real_http`.
- Long messages are never truncated: if one message cannot hold it (`lark_long.PART_CHARS`), the first part goes out
  as usual and the rest continue in order in a thread under it (`thread_parts`), each part with its own uuid + ledger
  (retries never duplicate), read back part by part; see `docs/design/lark-long.md`.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from urllib.parse import unquote

from ..core import turnlock

APP_ID = "cli_example02"
ELSA_OPEN_ID = "ou_example03"     # Elsa bot's own open_id (read back via GET /bot/v3/info; not secret). Fallback for group @-mention detection
SECRET_NAME = "lark.gideon.app_secret"
BASE = "https://open.larksuite.com/open-apis"
PART_GAP_S = 0.3            # pause between continuation parts (Lark rate limit: 5 msgs/s per chat)
PART_RETRY_S = (1.0, 3.0)   # retry delays (same uuid) for a continuation part with unknown outcome (inside the 1h dedup window, no duplicates)
TOKEN_INVALID = (99991663, 99991668)
SELF_IDS_RETRY_S = 600      # how long to wait after /bot/v3/info fails before retrying (registered ELSA_OPEN_ID is the fallback meanwhile)


# Lark error codes meaning "definitely rejected, no message created" (params / permission / target / content / rate
# limit / token; per the Open Platform messaging docs). Only these set api=True and allow a downgraded resend; other
# codes (platform internal errors, unknown codes, -1 for non-JSON, proxy 502) are outcome-unknown and never resent.
LARK_DEFINITE_CODES = frozenset({230001, 230002, 230006, 230013, 230017, 230018, 230019, 230020, 230022, 230025, 230027,
                                 230028, 230099, 99991400, 99991663, 99991668, 99991672, 99991679})


class FeishuError(RuntimeError):
    """Never carries token / secret. api=True means the API definitely rejected it (code != 0, nothing sent), so a downgraded resend is safe; network errors are outcome-unknown, never downgraded."""
    api = False


class _RecoveryCancelled(FeishuError):
    api = True  # no resend request has gone out yet; the ledger can drop this claim.


def real_http(method: str, url: str, headers: dict, body: dict | None, timeout: float = 20) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode() or "{}")
        except ValueError:
            return {"code": -1, "msg": f"HTTP {e.code}"}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise FeishuError(f"network error: {type(e).__name__}") from None


def real_upload(url: str, headers: dict, data: bytes, filename: str, timeout: float = 60) -> dict:
    """Multipart upload of one image (fields image_type=message + image). Success is still judged by the JSON code."""
    import os
    boundary = "----gideon" + os.urandom(8).hex()
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"image_type\"\r\n\r\nmessage\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{filename}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    h = {**headers, "Content-Type": f"multipart/form-data; boundary={boundary}"}
    req = urllib.request.Request(url, data=body, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode() or "{}")
        except ValueError:
            return {"code": -1, "msg": f"HTTP {e.code}"}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise FeishuError(f"network error: {type(e).__name__}") from None


MAX_RESOURCE = 20_000_000


def real_download(url: str, headers: dict, timeout: float = 60) -> tuple[int, bytes]:
    """GET binary (original image in a message) -> (HTTP status, content); truncated beyond MAX_RESOURCE for the caller to judge. Read-only, raises FeishuError on failure."""
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(MAX_RESOURCE + 1)
    except urllib.error.HTTPError as e:
        return e.code, e.read(2000)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise FeishuError(f"network error: {type(e).__name__}") from None


def load_secret(name: str = SECRET_NAME) -> str:
    from .. import secretstore
    return secretstore.load_store().get_value(name)


def uuid_for(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:48]


def post_content(title: str, blocks: list) -> str:
    """Rich-text (post) content: each block is ("text", text) or ("img", image_key), one paragraph each, in order.
    Text is never truncated (post limit 150KB; over-long push bodies are split by notifyfeishu first)."""
    rows = []
    for kind, val in blocks:
        rows.append([{"tag": "text", "text": val}] if kind == "text" else [{"tag": "img", "image_key": val}])
    return json.dumps({"zh_cn": {"title": title[:100], "content": rows}}, ensure_ascii=False)


class Feishu:
    def __init__(self, *, app_id: str = APP_ID, secret_fn=load_secret, http=real_http, now=time.time, upload=real_upload,
                 style: str = "", download=real_download, parts_dir=None, sleep=time.sleep):
        self.style = style or ("elsa" if app_id == APP_ID else "system")     # render style: Elsa cards teal, system blue
        self.app_id, self._secret_fn, self._http, self._now, self._upload = app_id, secret_fn, http, now, upload
        self._download, self._parts_dir, self._sleep = download, parts_dir, sleep
        self._tok, self._exp = "", 0.0
        self._self_ids: tuple = ()
        self._self_fail_at = -1e18

    def token(self) -> str:
        if self._tok and self._now() < self._exp - 300:
            return self._tok
        try:
            secret = self._secret_fn()
        except Exception as e:  # noqa: BLE001 - report only the type, never text that may contain values
            raise FeishuError(f"cannot get App Secret: {type(e).__name__}") from None
        d = self._http("POST", f"{BASE}/auth/v3/tenant_access_token/internal",
                       {"Content-Type": "application/json"}, {"app_id": self.app_id, "app_secret": secret})
        if d.get("code") != 0 or not d.get("tenant_access_token"):
            raise FeishuError(f"tenant token exchange failed: code={d.get('code')} {str(d.get('msg'))[:80]}")
        self._tok, self._exp = d["tenant_access_token"], self._now() + int(d.get("expire", 3600))
        return self._tok

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        h = {"Authorization": f"Bearer {self.token()}", "Content-Type": "application/json; charset=utf-8"}
        d = self._http(method, f"{BASE}{path}", h, body)
        if d.get("code") in TOKEN_INVALID:              # token invalid -> refresh once and retry
            self._tok = ""
            h["Authorization"] = f"Bearer {self.token()}"
            d = self._http(method, f"{BASE}{path}", h, body)
        if d.get("code") != 0:
            e = FeishuError(f"{method} {path.split('?')[0]} failed: code={d.get('code')} {str(d.get('msg'))[:120]}")
            e.api = d.get("code") in LARK_DEFINITE_CODES   # see LARK_DEFINITE_CODES
            raise e
        return d.get("data") or {}

    def _rendered(self, path: str, base: dict, text: str, key: str, prefix: str) -> dict:
        """Shared by every text outlet (thread reply / DM / group / push). Fits in one -> `_render_one`; otherwise the
        first part goes out via the original outlet and the rest via `thread_parts` in its thread; the result also has
        parts (message_ids, first part first) and readback (per-part read back)."""
        from .. import lark_long
        parts = lark_long.split(text)
        if len(parts) == 1:
            return self._render_one(path, base, parts[0], key, prefix)
        lab = lark_long.label(parts)
        led = self._ledger(f"{prefix}:{key}", lab)
        first = self._run_part(led, 0, lambda: self._render_one(path, base, lab[0], key, prefix, skip=led.rejected(0),
                                                                on_reject=lambda mt: led.reject(0, mt), unclear=led.unclear(0),
                                                                on_unclear=lambda mt: led.mark_unclear(0, mt)))
        rest = self.thread_parts(first.get("message_id", ""), [(t, None) for t in lab[1:]], key=key, ledger=led)
        return {**first, "parts": rest["parts"], "readback": rest["readback"]}

    def _ledger(self, key: str, texts: list):
        from .. import lark_long
        return lark_long.Ledger(self._parts_dir or lark_long.default_dir(), key, texts, now=self._now)

    def _run_part(self, led, idx: int, send, retries: int = 0) -> dict:
        """Send one part via the ledger. Unknown outcome (network error / no id) still inside the dedup window -> retry
        in place with the same uuid `retries` times (Lark dedups by uuid); definite rejection or an expired window
        raises. lark_long exceptions become FeishuError (api=False = outcome unknown)."""
        from .. import lark_long
        turnlock.check()          # a turn abandoned on timeout: ⛔ send continuation parts either
        err: FeishuError | None = None
        for attempt in range(retries + 1):
            try:
                return led.run(idx, send)
            except lark_long.Stale as e:
                raise FeishuError(str(e)) from None
            except lark_long.Unclear as e:
                err = FeishuError(str(e))
            except FeishuError as e:
                if e.api:
                    raise
                err = e
            if attempt < retries:
                self._sleep(PART_RETRY_S[min(attempt, len(PART_RETRY_S) - 1)])
        raise err or FeishuError("continuation outcome unknown")

    def thread_parts(self, first_mid: str, items: list, *, key: str, ledger=None) -> dict:
        """Continuation parts of a long message: items = [(text, card or None)] (text already labelled "续 k/m", "cont. k/m"), replied
        in order into the first message's thread (reply_in_thread; if the first message is itself in a thread, the same
        thread). A definitely rejected card falls back to text; each part's uuid = key:partN, the ledger records sent
        parts, retries skip them, and unknown parts past the dedup window are never resent. Read back per part after
        sending (`part_readback`).
        -> {parts: [first, parts...], readback: [ok / ...]}; a mid-way failure raises FeishuError with partial = {parts: sent}."""
        if not first_mid:
            raise FeishuError("first message returned no message_id; cannot continue (outcome unknown)")
        led = ledger or self._ledger(f"thread:{key}", [t for t, _ in items])
        mids: list[str] = []
        for k, (text, card) in enumerate(items, 1):
            def send(text=text, card=card, pk=f"{key}:part{k + 1}", k=k):
                if card is not None and "card" not in led.rejected(k):
                    try:
                        return self.reply_card(first_mid, card, key=pk, in_thread=True)
                    except FeishuError as e:
                        if not e.api:
                            led.mark_unclear(k, "card")
                            raise               # network error: outcome unknown, never resend in another format
                        if "card" in led.unclear(k):
                            raise               # card outcome was unknown last time (may have arrived): even if rejected now, do not fall back to text
                        led.reject(k, "card")   # retries go straight to text, never back to the card (another uuid, possible duplicate)
                return self._render_one(f"/im/v1/messages/{first_mid}/reply", {"reply_in_thread": True}, text, pk, "reply",
                                        skip=led.rejected(k), on_reject=lambda mt, k=k: led.reject(k, mt),
                                        unclear=led.unclear(k), on_unclear=lambda mt, k=k: led.mark_unclear(k, mt))
            if led.sent(k) is None:
                self._sleep(PART_GAP_S)
            try:
                r = self._run_part(led, k, send, retries=len(PART_RETRY_S))
            except FeishuError as e:
                e.partial = {"parts": [first_mid, *mids]}
                raise
            mids.append(r.get("message_id", ""))
        return {"parts": [first_mid, *mids], "readback": self.parts_readback(first_mid, mids)}

    def _raw_or_error(self, mid: str, *, raw_card: bool = False):
        try:
            if mid:
                return self.get_message_raw(mid, raw_card=True) if raw_card else self.get_message_raw(mid)
        except (FeishuError, OSError, ValueError) as e:
            return f"error:{type(e).__name__}"

    def content_readback(self, mids: list, text: str, *, body_only: bool = False) -> list:
        """`text` was sent as the messages mids: read back each rendered message and check the body is there. -> per part ok /
        missing-content / unverified (unreadable, recalled, part count mismatch). Read-only, never raises."""
        from .. import lark_long

        parts = [text] if len(mids) == 1 else lark_long.label(lark_long.split(text))     # one message (long card): check the whole text
        if len(parts) != len(mids):
            return ["unverified"] * len(mids)
        out = []
        for mid, part in zip(mids, parts, strict=True):
            raw = self._raw_or_error(mid, raw_card=True) if mid else None
            if not isinstance(raw, dict) or raw.get("deleted") or raw.get("message_id") != mid:
                out.append("unverified")
                continue
            gone = missing_lines(part, visible_text(raw, body_only=body_only)) + missing_links(part, raw)
            if gone:
                print(f"feishu: readback missing body text {mid}: {len(gone)} place(s)", file=sys.stderr)
            out.append("missing-content" if gone else "ok")
        return out

    def parts_readback(self, first_mid: str, mids: list) -> list:
        """Read back each part by id (first part first): -> ok / missing / deleted / not-in-thread (continuation not in
        the first message's thread) / error:<type>. A continuation is in the thread if its parent_id / root_id is the
        first message, or it shares the first message's thread_id. Read-only, never raises."""
        first = self._raw_or_error(first_mid)
        thread = first.get("thread_id") if isinstance(first, dict) else ""
        out = []
        for mid, m in [(first_mid, first)] + [(x, self._raw_or_error(x)) for x in mids]:
            if isinstance(m, str):
                out.append(m)
            elif not m:
                out.append("missing")
            elif m.get("deleted"):
                out.append("deleted")
            elif mid != first_mid and first_mid not in (m.get("parent_id"), m.get("root_id")) \
                    and not (thread and m.get("thread_id") == thread):
                out.append("not-in-thread")
            else:
                out.append("ok")
        return out

    def _render_one(self, path: str, base: dict, text: str, key: str, prefix: str, skip=(), on_reject=None,
                    unclear=(), on_unclear=None) -> dict:
        """One message: Markdown -> lark_render picks the format; an API rejection downgrades card -> post -> text without
        losing content. When retrying split long messages: skip = formats definitely rejected before (skipped, never
        retried with a new uuid), on_reject(format) records new rejections; unclear = formats sent before with unknown
        outcome: if rejected now, do not downgrade (the earlier one may have arrived; another format = another uuid =
        duplicate), on_unclear records new ones."""
        from .. import lark_render
        chain = [(mt, c) for mt, c in lark_render.render(text, self.style) if mt not in skip] or lark_render.render(text, self.style)[-1:]
        last: FeishuError | None = None
        for mt, content in chain:
            try:
                d = self._call("POST", path, {**base, "msg_type": mt, "content": content,
                                              "uuid": uuid_for(f"{prefix}:{key}" + ("" if mt == "text" else ":" + mt))})
                return {"message_id": d.get("message_id", ""), "thread_id": d.get("thread_id", ""), "msg_type": mt}
            except FeishuError as e:
                if not e.api:
                    if on_unclear:
                        on_unclear(mt)
                    raise                   # network error: outcome unknown, never resend in another format
                if mt in unclear:
                    raise                   # this format had an unknown outcome before: even if rejected now, do not switch format
                if on_reject:
                    on_reject(mt)
                last = e
        raise last or FeishuError("no format left to send")

    # ---------------------------------------------------------------- send
    def send_text(self, open_id: str, text: str, *, key: str, id_type: str = "open_id") -> dict:
        """Send to a person (open_id by default) or a group (id_type="chat_id"); in a DM it becomes the thread root. -> {message_id, thread_id}. key determines the dedup uuid."""
        return self._rendered(f"/im/v1/messages?receive_id_type={id_type}", {"receive_id": open_id}, text, key, "send")

    def upload_image(self, data: bytes, filename: str = "image.jpg") -> str:
        """Upload an image to Lark and return image_key (raises FeishuError; uploads are not idempotent, a retry just uploads another copy, harmless)."""
        d = self._upload(f"{BASE}/im/v1/images", {"Authorization": f"Bearer {self.token()}"}, data, filename)
        key = (d.get("data") or {}).get("image_key", "") if d.get("code") == 0 else ""
        if not key:
            raise FeishuError(f"image upload failed: code={d.get('code')} {str(d.get('msg'))[:80]}")
        return key

    def send_post(self, open_id: str, title: str, blocks: list, *, key: str, id_type: str = "open_id") -> dict:
        """Send a mixed text+image message (DM or group). -> {message_id, thread_id}. key determines the dedup uuid."""
        d = self._call("POST", f"/im/v1/messages?receive_id_type={id_type}",
                       {"receive_id": open_id, "msg_type": "post", "content": post_content(title, blocks),
                        "uuid": uuid_for("post:" + key)})
        return {"message_id": d.get("message_id", ""), "thread_id": d.get("thread_id", "")}

    def reply_text(self, message_id: str, text: str, *, key: str, in_thread: bool = True,
                   cancelled: Callable[[], bool] | None = None) -> dict:
        path = f"/im/v1/messages/{message_id}/reply"
        base = {"reply_in_thread": in_thread}
        result = self._rendered(path, base, text, key, "reply")
        if self.style == "system" and (result.get("parts") or result["msg_type"] == "interactive"):
            self._check_system_reply(result, path, base, text, cancelled)
        return result

    def _check_system_reply(self, result: dict, path: str, base: dict, text: str,
                            cancelled: Callable[[], bool] | None) -> None:
        from .. import lark_long, lark_render

        first = result["message_id"]
        mids = result.get("parts") or [first]
        parts = lark_long.label(lark_long.split(text))
        statuses = result.get("readback")
        body_mids = list(mids)
        for idx, (mid, part) in enumerate(zip(mids, parts, strict=True)):
            paragraphs = lark_render.system_card_paragraphs(part)
            if not paragraphs or lark_render.classify(part) != "card":
                continue
            if statuses is None:
                statuses = ["ok"] * len(mids)
            if statuses[idx] != "ok":
                continue
            if not mid:
                statuses[idx] = "missing"
                continue
            raw = self._raw_or_error(mid, raw_card=True)
            if not isinstance(raw, dict) or raw.get("deleted") or raw.get("message_id") != mid:
                statuses[idx] = "unverified"
                continue
            if raw.get("msg_type") in ("post", "text"):   # the card was rejected on send and already downgraded
                continue
            body = _plain_card_body(raw) if raw.get("msg_type") == "interactive" else None
            if body is None:
                statuses[idx] = "unverified"
            elif _readback_text(body) != _readback_text("\n".join(paragraphs)):
                target = path if idx == 0 else f"/im/v1/messages/{first}/reply"
                reply = base if idx == 0 else {"reply_in_thread": True}
                recovered_mid, statuses[idx] = self._recover_card_text(target, reply, raw, lark_render.strip_md(part), cancelled)
                if recovered_mid and statuses[idx] == "ok":
                    body_mids[idx] = recovered_mid
        if statuses is not None:
            result["readback"] = statuses
        if body_mids != mids:
            result["body_message_ids"] = body_mids

    def _recover_card_text(self, path: str, base: dict, card: dict, text: str,
                           cancelled: Callable[[], bool] | None) -> tuple[str, str]:
        key = f"card-text-recovery:{self.app_id}:{card['message_id']}"
        content = json.dumps({"text": text}, ensure_ascii=False)

        def send() -> dict:
            self._sleep(PART_GAP_S)
            if cancelled and cancelled():
                raise _RecoveryCancelled("original reply was voided")
            return self._call("POST", path, {**base, "msg_type": "text", "content": content, "uuid": uuid_for(key)})

        try:
            sent = self._run_part(self._ledger(key, [text]), 0, send)
        except _RecoveryCancelled:
            return "", "superseded"
        except (FeishuError, OSError, ValueError):
            return "", "text-recovery-unverified"
        mid = sent["message_id"]
        raw = self._raw_or_error(mid)
        if (isinstance(raw, dict) and raw.get("message_id") == mid and not raw.get("deleted")
                and raw.get("msg_type") == "text" and _message_content(raw).get("text") == text
                and _same_reply_topic(card, raw, path.rsplit("/", 2)[-2], base["reply_in_thread"])):
            return mid, "ok"
        return mid, "text-recovery-unverified"

    def send_card(self, open_id: str, card: dict, *, key: str, id_type: str = "open_id") -> dict:
        """Send a card (DM / group, category cards). API rejection raises FeishuError(api=True); the caller falls back to text / post."""
        d = self._call("POST", f"/im/v1/messages?receive_id_type={id_type}",
                       {"receive_id": open_id, "msg_type": "interactive", "content": json.dumps(card, ensure_ascii=False),
                        "uuid": uuid_for("card:" + key)})
        return {"message_id": d.get("message_id", ""), "thread_id": d.get("thread_id", ""), "msg_type": "interactive"}

    def reply_card(self, message_id: str, card: dict, *, key: str, in_thread: bool = True) -> dict:
        """Reply in a thread with a card carrying buttons (for actions awaiting confirmation). API rejection raises FeishuError(api=True); the caller downgrades to text."""
        d = self._call("POST", f"/im/v1/messages/{message_id}/reply",
                       {"reply_in_thread": in_thread, "msg_type": "interactive",
                        "content": json.dumps(card, ensure_ascii=False), "uuid": uuid_for(f"replycard:{key}")})
        return {"message_id": d.get("message_id", ""), "thread_id": d.get("thread_id", "")}

    def update_card(self, message_id: str, card: dict) -> None:
        """Replace a sent card entirely (requires config.update_multi=true; the result card drops its buttons)."""
        self._call("PATCH", f"/im/v1/messages/{message_id}", {"content": json.dumps(card, ensure_ascii=False)})

    def react(self, message_id: str, emoji_type: str = "OnIt") -> None:
        """Add an emoji reaction to the original message (requires reactions:write_only)."""
        self._call("POST", f"/im/v1/messages/{message_id}/reactions", {"reaction_type": {"emoji_type": emoji_type}})

    def urgent(self, message_id: str, open_ids: list[str], *, id_type: str = "open_id") -> None:
        """In-app urgent flag (requires im:message.urgent); raises FeishuError on failure, the caller decides whether it matters."""
        self._call("PATCH", f"/im/v1/messages/{message_id}/urgent_app?user_id_type={id_type}", {"user_id_list": open_ids})

    # ---------------------------------------------------------------- read
    def cached_self_ids(self) -> tuple:
        """Cache only, never hits the network (used in the long-connection callback thread; Lark requires a reply within 3s)."""
        return self._self_ids

    def self_ids(self) -> tuple:
        """This bot's id (open_id) as it appears in group-message mentions: GET /bot/v3/info, cached only on success;
        returns () on failure (caller falls back). That API puts `bot` at the top level (not under data), so _call is
        not used. Read-only."""
        if self._self_ids:
            return self._self_ids
        if self._now() - self._self_fail_at < SELF_IDS_RETRY_S:     # failed recently: do not hit a broken API on every message and stall the worker pool
            return ()
        try:
            d = self._http("GET", f"{BASE}/bot/v3/info", {"Authorization": f"Bearer {self.token()}"}, None, timeout=5)
        except (FeishuError, OSError, ValueError):      # network / token / bad JSON: undecidable now, retry after SELF_IDS_RETRY_S
            d = {}
        oid = str(((d or {}).get("bot") or {}).get("open_id") or "") if (d or {}).get("code") == 0 else ""
        if oid:
            self._self_ids = (oid,)
        else:
            self._self_fail_at = self._now()
        return self._self_ids

    def message_resource(self, message_id: str, file_key: str, kind: str = "image") -> bytes:
        """Fetch the original image file from a user's message (im:resource scope; used to receive photos for
        marketplace selling). Read-only; API rejection / non-binary / over 20MB -> FeishuError."""
        from urllib.parse import quote
        url = f"{BASE}/im/v1/messages/{quote(message_id, safe='')}/resources/{quote(file_key, safe='')}?type={quote(kind, safe='')}"
        status, data = self._download(url, {"Authorization": f"Bearer {self.token()}"})
        if status != 200 or data[:1] == b"{":
            code = ""
            try:
                code = str(json.loads(data.decode("utf-8", "replace")).get("code", ""))
            except ValueError:
                pass
            raise FeishuError(f"fetching message image failed: HTTP {status} code={code}")
        if len(data) > MAX_RESOURCE:
            raise FeishuError("message image exceeds 20MB")
        return data

    def thread_messages(self, thread_id: str, limit: int = 40) -> list[dict]:
        """The **latest** `limit` messages in a thread (-> ascending by time). Ascending pagination stops at the oldest messages, so fetch the first page in descending order and reverse."""
        n = min(limit, 50)
        d = self._call("GET", f"/im/v1/messages?container_id_type=thread&container_id={thread_id}"
                              f"&sort_type=ByCreateTimeDesc&page_size={n}")
        return [parse_message(m) for m in reversed(d.get("items") or [])]

    def thread_items(self, thread_id: str, limit: int = 40) -> list[dict]:
        """The latest limit **raw** message items of a thread (ascending by time; used by mail sending to take images / files from the thread)."""
        url = (f"/im/v1/messages?container_id_type=thread&container_id={thread_id}"
               f"&sort_type=ByCreateTimeDesc&page_size={min(limit, 50)}")
        out: list[dict] = []
        token = ""
        for _ in range(10):                            # page through everything: ⛔ silently missing attachments sent earlier
            d = self._call("GET", url + (f"&page_token={token}" if token else ""))
            out += d.get("items") or []
            token = str(d.get("page_token") or "")
            if not d.get("has_more"):
                return list(reversed(out))
            if not token:                              # says there is a next page but gives no token: ⛔ treat as complete
                break
        raise FeishuError("thread too long, cannot fetch all attachments")

    def list_chats(self) -> list[str]:
        """chat_ids of groups the bot is in (DMs not included; DM chat_ids are derived from handled messages)."""
        d = self._call("GET", "/im/v1/chats?page_size=50")
        return [c["chat_id"] for c in d.get("items") or [] if c.get("chat_id")]

    def chat_messages(self, chat_id: str, *, start: int, limit: int = 100) -> list[dict]:
        """Raw message items (with thread_id) in a chat after `start` (seconds), newest page first; read-only."""
        d = self._call("GET", f"/im/v1/messages?container_id_type=chat&container_id={chat_id}"
                              f"&start_time={start}&sort_type=ByCreateTimeDesc&page_size={min(limit, 50)}")
        return d.get("items") or []

    def get_message_raw(self, message_id: str, *, raw_card: bool = False, user_id_type: str = "") -> dict | None:
        """Raw API message item (chat_type / thread_id / body), used to replay leftover messages at startup."""
        args = [a for a in ("card_msg_content_type=raw_card_content" if raw_card else "",
                            f"user_id_type={user_id_type}" if user_id_type else "") if a]
        query = "?" + "&".join(args) if args else ""
        items = self._call("GET", f"/im/v1/messages/{message_id}{query}").get("items") or []
        return items[0] if items else None

    def chat_mode(self, chat_id: str) -> str:
        """chat_mode from the chat info (p2p / group / topic; read-only). Message items lack chat_type, so replaying
        leftover messages fills it from here. Do not use the returned chat_type: it means private / public group, not DM / group."""
        return str(self._call("GET", f"/im/v1/chats/{chat_id}").get("chat_mode") or "")

    def get_message(self, message_id: str) -> dict | None:
        d = self._call("GET", f"/im/v1/messages/{message_id}")
        items = d.get("items") or []
        return parse_message(items[0]) if items else None


_MENTION = re.compile(r"@_user_\d+\s*")


_TEXT_TAGS = (None, "markdown", "md", "text", "plain_text", "lark_md", "a", "div")
_POST_TAGS = ("text", "a", "md", "code_block")   # e-mails / URLs read back as `a` elements: ⛔ taking only text (drops them entirely)
_CONTAINER_KEYS = ("elements", "columns", "fields", "rows", "body", "header", "title", "text", "content")


def _json_object(value) -> dict:
    try:
        obj = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


def _message_content(message: dict) -> dict:
    return _json_object(_json_object(message.get("body")).get("content"))


def _readback_text(text: str) -> str:
    return " ".join(text.split())


def _same_reply_topic(card: dict, reply: dict, parent: str, in_thread: bool) -> bool:
    if card.get("chat_id") and reply.get("chat_id") and card["chat_id"] != reply["chat_id"]:
        return False
    if in_thread and card.get("thread_id") and reply.get("thread_id"):
        return card["thread_id"] == reply["thread_id"]
    return parent in (reply.get("parent_id"), reply.get("root_id"))


def _plain_card_body(message: dict) -> str | None:
    """Extract only the parsed card body. The default preview and unparseable raw readbacks count as unknown."""
    card = _json_object(_message_content(message).get("json_card"))
    body = _json_object(card.get("body"))
    elements = _json_object(body.get("property")).get("elements", body.get("elements"))
    if card.get("schema") != "2.0" or not isinstance(elements, list):
        return None
    for element in elements:
        node = _json_object(element)
        tag = _json_object(node.get("property")).get("originTag", node.get("tag"))
        if tag == "markdown":
            return None     # old Markdown cards resumed across versions can't be checked for missing text with the new bullets.

    def strings(node):
        if isinstance(node, list):
            for child in node:
                yield from strings(child)
        elif isinstance(node, dict):
            for key, child in node.items():
                if key == "content" and isinstance(child, str):
                    yield child
                elif key in ("elements", "property", "text"):
                    yield from strings(child)

    return "\n".join(strings(elements))


# read back the rendered body: `parts_readback` only proves the message exists; missing lines / dropped columns / replaced text still counted as delivered
_TEXT_KEYS = ("content", "data", "text", "title")          # keys holding visible text in the readback JSON
#: in table nodes these keys carry structure / style, ⛔ cell text (else column name c1 could stand in for a "1")
_STYLE_KEYS = ("tag", "id", "name", "data_type", "width", "horizontal_align", "vertical_align", "format", "element_id")
_MD_MARKS = re.compile(r"[\s*_`~#>•|\\-]+")                 # stripped from both sides: these symbols don't match before and after rendering
_MD_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_LINE_LEAD = re.compile(r"^\s*(?:(?:[-*+•]|\d{1,2}[.、)])\s+|(?:细节|详情)\s*[::]|#{1,6}\s+|>\s?)+")


def visible_text(message: dict, *, body_only: bool = False) -> str:
    """A read-back message (cards need `raw_card=True`) -> its visible text joined. Every string in table nodes is kept (cell formats vary).
    body_only = skip card title and buttons (when the body is elsewhere in the card, ⛔ let the title stand in for missing lines)."""
    content = _message_content(message)
    nodes = [(content, False)]
    if message.get("msg_type") == "interactive" and "json_card" in content:
        nodes = [(_json_object(content.get("json_card")), False), (_json_object(content.get("json_attachment")), True)]
    out: list[str] = []

    def walk(n, cells: bool) -> None:
        if isinstance(n, list):
            for x in n:
                walk(x, cells)
        elif isinstance(n, dict):
            if body_only and n.get("tag") in ("button", "action", "actions"):
                return
            cells = cells or n.get("tag") == "table"
            for k, v in sorted(n.items(), key=lambda kv: kv[0] != "header"):     # the API may order keys alphabetically: title first
                if not isinstance(v, str):
                    walk(v, cells)
                elif cells and k not in _STYLE_KEYS:
                    out.append(f"\x00{v}\x00")
                elif k in _TEXT_KEYS:
                    out.append(v)
    for node, cells in nodes:
        if body_only and isinstance(node, dict):
            node = {k: v for k, v in node.items() if k not in ("header", "title")}    # drop only the card's own title
        walk(node, cells)
    return "".join(out)


def missing_lines(text: str, shown: str) -> list[str]:
    """Which lines / cells of the sent Markdown body are absent from the read-back visible text (empty = all there). Matched forward in original order,
    each place counts once: a missing repeat or swapped rows / columns count as missing."""
    have = _MD_MARKS.sub("", _MD_LINK.sub(r"\1", shown))      # same normalisation on both sides (readback may still be raw Markdown)
    wants = []
    for line in text.replace("\r\n", "\n").split("\n"):
        s = line.strip()
        if s.startswith("```") or ("|" in s and _is_table_sep(s)):
            continue
        for cell in s.split("|"):
            want = _MD_MARKS.sub("", _MD_LINK.sub(r"\1", _LINE_LEAD.sub("", cell.strip())))
            if want:
                wants.append((want, cell.strip()))
    gone, pos = [], 0
    for want, cell in wants:
        at = have.find(want, pos)
        if at < 0:
            gone.append(cell)
        else:
            pos = at + len(want)
    return gone


def missing_links(text: str, message: dict) -> list[str]:
    """Markdown link targets of the body not found in the read-back message (link replaced / turned into plain text)."""
    targets = [m.group(2) for m in _MD_LINK.finditer(text)]
    if not targets:
        return []
    got: list[str] = []

    def walk(n) -> None:
        if isinstance(n, dict):
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for x in n:
                walk(x)
        elif isinstance(n, str):
            got.append(unquote(n))
    content = _message_content(message)
    walk(content)
    for key in ("json_card", "json_attachment"):
        if key in content:
            walk(_json_object(content.get(key)))
    return [t for t in targets if not any(unquote(t) in v for v in got)]


def _is_table_sep(line: str) -> bool:
    return bool(re.fullmatch(r"\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?", line))


def card_text(card) -> str:
    """Card JSON -> text: title + text inside markdown / div / column_set / table / collapsible panels / buttons.
    Accepts both raw 2.0 (header/body.elements) and the flat shape read back from the API (title + 2D elements array)."""
    out: list[str] = []

    def walk(n) -> None:
        if isinstance(n, list):
            for x in n:
                walk(x)
        elif isinstance(n, dict):
            tag = n.get("tag")
            if tag in ("img", "hr"):
                return
            for k, v in n.items():
                if isinstance(v, str):
                    if k in ("content", "text") and tag in _TEXT_TAGS and v.strip():
                        out.append(v.strip())
                    elif k.startswith("c") and k[1:].isdigit() and v.strip():     # table cells in a row
                        out.append(v.strip())
                elif isinstance(v, (dict, list)) and k in _CONTAINER_KEYS + ("header_title",):
                    walk(v)
    if isinstance(card, dict):
        walk(card.get("header") or card.get("title"))
        walk(card.get("body") or card.get("elements"))
        if isinstance(card.get("title"), str) and card["title"].strip():
            out.insert(0, card["title"].strip())
    return "\n".join(out)


def parse_message(m: dict) -> dict:
    """API message item -> {id, from_bot, sender, text, ts} (non-text messages get a placeholder; placeholders are Chinese because the text feeds Chinese conversation context); ones with images also get images = count."""
    mt = m.get("msg_type", "")
    content = _message_content(m)
    if mt == "text":
        text = _MENTION.sub("", str(content.get("text", ""))).strip()
    elif mt == "post":
        if "content" not in content:        # with a language layer (zh_cn), take the inner one
            content = next((v for v in content.values() if isinstance(v, dict)), {})
        rows = ["".join(str(e.get("text", "")) for e in row if e.get("tag") in _POST_TAGS)
                for row in (content.get("content") or [])]
        text = "\n".join([content.get("title", ""), *rows]).strip()
    elif mt == "interactive":
        text = card_text(content) or "[interactive消息]"
    else:
        text = f"[{mt or '未知'}消息]"
    images = 1 if mt == "image" else 0
    if mt == "post":          # the receive API has top-level content; a language layer (zh_cn) is accepted too
        images = sum(e.get("tag") == "img" for row in (content.get("content") or []) for e in row)
    s = m.get("sender") or {}
    return {"id": m.get("message_id", ""), "from_bot": s.get("sender_type") == "app",
            "sender": s.get("id", ""), "text": text, "ts": m.get("create_time", ""), **({"images": images} if images else {})}
