# -*- coding: utf-8 -*-
"""Gmail reply: the `gmail.send_reply` write capability — send one mail over SMTP, read it back from Sent over
read-only IMAP.

All rules are in code (design: docs/design/gmail-reply.md):
- **Only Alex can send**: the executing actor must be alex (Sam saying "do it" in the thread does not send); the model
  conversation entry (gateway.agent) only allows this capability when wrapped in ConfirmGate (Alex reviews the draft
  and says "do it"); see `gateway.agent.OWNER_CONFIRM_CAPS`.
- **Sender is always alex@example.com** (smtp.gmail.com:465; the password reaches memory only from secret
  `gmail.app_password`); **exactly one recipient** (⛔ no bulk / Cc); with in_reply_to the recipient must be in the
  original thread; with neither in_reply_to nor subject → reply to this person's latest mail (Re: subject +
  In-Reply-To / References), none at all = not sent; subject without in_reply_to = an explicit new mail (recipient
  given by Alex), no threading.
- **Idempotency**: the primary defense is the executor receipt (running is recorded before the side effect; the same
  request_id replays the original receipt, ⛔ no rerun); second line: the Message-ID derives from request_id and Sent
  is checked for it before sending (fallback if the receipt DB is lost; Gmail's few-second Sent delay leaves a known
  gap if the DB is lost and the retry lands within it).
- **Failure semantics**: IMAP connect / SMTP login / recipient refused = not sent (BeforeEffectError → failed); any
  exception after hand-off = unknown whether it was sent (raised → executor records unknown, ⛔ no rerun, read Sent
  first).
- **Image attachments**: `attachments` = the system-stored `<sha256>.<ext>` names (⛔ paths); content checked before sending, sha256 compared one by one on readback.
  The recipient may be a contact address written in the original mail's body (noreply notices), see `_listed_contact`. Design: docs/design/gmail-compose.md.
- IMAP is always opened readonly, only SEARCH / FETCH BODY.PEEK; ⛔ never STORE / delete / move.
Test injection points: `SMTP_FACTORY` / `IMAP_FACTORY` / `load_password` / `SLEEP`.
BeforeEffectError messages and read_thread / pin_thread reasons are relayed to Alex by Elsa and are Chinese by design.
"""
from __future__ import annotations

import contextlib
import email
import hashlib
import imaplib
import os
import re
import smtplib
import tempfile
import time
import unicodedata
from email import policy
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, parseaddr, parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote

from .. import payline
from ..core.executor import BeforeEffectError, ReadbackError

USER = "alex@example.com"
OWNER_ACTOR = "alex"
SECRET = "gmail.app_password"
SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465
IMAP_HOST, IMAP_PORT = "imap.gmail.com", 993
SENT = '"[Gmail]/Sent Mail"'
ALL = '"[Gmail]/All Mail"'
ADDR_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)+")
# glued to more address characters in front = only half an address was caught (first!last@ → last@): drop it entirely
BODY_ADDR_RE = re.compile(r"(?<![A-Za-z0-9._%+\-'!#$&*/=?^`{|}~])[A-Za-z0-9._%+\-']+@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)+")
FOOTER_RE = re.compile(r"(?i)^(unsubscribe|privacy|webmaster|postmaster|abuse|dpo|feedback|newsletter|marketing)[a-z0-9._+\-]*@")
FILE_LIKE_RE = re.compile(r"\.(png|jpe?g|gif|webp|heic|svg|css|js)$", re.I)
MSGID_RE = re.compile(r"<[^<>\s\"\\]{3,250}>")
# sender addresses that take no mail (property / system notices): cannot reply, take the recipient from the contact address in the body
NOREPLY_RE = re.compile(r"(?i)^([a-z0-9._+\-]*(no[-_.]?reply|do[-_.]?not[-_.]?reply)[a-z0-9._+\-]*|mailer-daemon|postmaster|"
                        r"notifications?|ownerupdates?|newsletters?|news|marketing)@")
# an address in a noreply notice body must be the sender's organisation, or be introduced as one to contact; "this mail was sent to x" / "account e-mail x" is the recipient's own data
CONTACT_CUE_RE = re.compile(r"(?i)\b(contact|e-?mail|reach|report|send|write|forward|submit|reply|direct|enquir|inquir|question)\w*"
                            r"|联系|发给|发送[至到给]|发至|报给|邮件至|回复|咨询")
ACCOUNT_CUE_RE = re.compile(r"(?i)(((this|the) (e-?mail|message|notice|newsletter) (was|is|has been) (sent|addressed|intended) (to|for))"
                            r"|\b(account|log-?in|sign[- ]?in|user ?name)( (e-?mail|id))?( address)?\s*(is\b|:|:)"
                            r"|\bbilled to|账户|账号|登录邮箱|用户名)[^.!?。\n]{0,30}$")
# public mail domains: same domain does not mean same organisation, ⛔ use mail written to someone else as reference
FREE_DOMAINS = {"gmail.com", "googlemail.com", "hotmail.com", "hotmail.ca", "outlook.com", "live.com", "live.ca", "msn.com",
                "yahoo.com", "yahoo.ca", "ymail.com", "rocketmail.com", "aol.com", "icloud.com", "me.com", "mac.com", "proton.me",
                "protonmail.com", "gmx.com", "gmx.net", "gmx.ca", "mail.com", "zoho.com", "yandex.com", "fastmail.com", "qq.com",
                "foxmail.com", "163.com", "126.com", "sina.com", "shaw.ca", "telus.net", "rogers.com", "bell.net", "sympatico.ca"}
ORG_STYLE_PER, ORG_STYLE_CHARS = 2, 600
SENTENCE_RE = re.compile(r"[.!?;]\s+|[。！？；]|\n\s*\n")
NEGATED_RE = re.compile(r"(?i)(\b(do not|don't|never|no longer)\b|请勿|不要|勿发)[^.!?。\n]{0,40}$")
ATT_RE = re.compile(r"[0-9a-f]{64}\.(jpg|png|gif|webp|heic)")     # images: gmail.send_reply carries images only
FILE_ATT_RE = re.compile(r"[0-9a-f]{64}(-[0-9a-f]{8})?\.[a-z0-9]{1,8}")   # any file: gmail.send; files with an original name get a digest of that name appended
MAX_ATTACH, MAX_ATTACH_BYTES = 10, 20_000_000     # Gmail caps a whole mail at 25MB; leave room before base64
ATTACH_KEEP_SEC = 90 * 86400     # send-confirm cards do not expire: images must outlive the card; tapping after cleanup = failed and says so, ⛔ send with images missing
ATT_SUBTYPE = {"jpg": "jpeg", "png": "png", "gif": "gif", "webp": "webp", "heic": "heic"}
MAX_BODY, MAX_SUBJECT = 1500, 200     # the body limit must let the Feishu text echo (bot.MAX_ECHO) show the whole draft; locked by a test
READBACK_TRIES, READBACK_WAIT = 6, 5.0
LATEST_SCAN = 100                # how many FROM substring hits to verify, newest first
MAX_MSGID_HEADER = 998            # a hit whose Message-ID header exceeds this = undecidable (raises; our IDs are ~50 chars; bounds _is_msgid cost)

SMTP_FACTORY = smtplib.SMTP_SSL
IMAP_FACTORY = imaplib.IMAP4_SSL
SLEEP = time.sleep


def load_password() -> str:
    from .. import secretstore as SS
    try:
        return SS.load_store().get_value(SECRET)
    except SS.SecretError as e:
        raise BeforeEffectError(f"读不到秘密 {SECRET}:{e}") from None


# ---------------------------------------------------------------- image attachments: content is pinned by the sha256 in the file name

def attach_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    p = Path(base) / "mail_attach"
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p


def _image_ext(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"GIF8":
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1", b"msf1"):
        return "heic"
    return ""


def save_attachment(data: bytes) -> str:
    """Write image bytes to disk → attachment name `<sha256>.<ext>` (send params accept only this name, ⛔ paths); not an image → ValueError."""
    ext = _image_ext(data)
    if not ext:
        raise ValueError("不是认得的图片格式")
    return _store(data, ext)


def save_file(data: bytes, filename: str = "") -> str:
    """Write any file's bytes to disk (gmail.send attachments) → `<sha256>.<ext>`; the original name is recorded in `<name>.name` (used when sending).
    Content recognised as an image is treated as one (extension follows content); empty file → ValueError."""
    if not data:
        raise ValueError("文件是空的")
    base = re.sub(r"[\x00-\x1f/\\]+", "_", str(filename or "")).strip(" .")[-120:]
    ext = _image_ext(data) or (base.rsplit(".", 1)[-1].lower() if "." in base else "")
    ok = re.fullmatch(r"[a-z0-9]{1,8}", ext) and ext != "name"          # .name is the suffix of the original-name record
    # same content, different original names are stored separately: ⛔ a later upload renaming an attachment in an older draft
    name = _store(data, ext if ok else "bin", "-" + hashlib.sha256(base.encode()).hexdigest()[:8] if base else "")
    if base:                                  # atomic swap: ⛔ a pending card being sent must not read an empty name
        fd, tmp = tempfile.mkstemp(suffix=".tmp", dir=attach_dir())
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(base)
        os.replace(tmp, attach_dir() / f"{name}.name")
    return name


def original_name(name: str) -> str:
    """The original file name recorded when the attachment was stored ("" = none)."""
    try:
        return (attach_dir() / f"{name}.name").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _store(data: bytes, ext: str, tag: str = "") -> str:
    name = f"{hashlib.sha256(data).hexdigest()}{tag}.{ext}"
    path = attach_dir() / name
    fd, tmp = tempfile.mkstemp(suffix=".tmp", dir=path.parent)     # each writer has its own temp file: concurrent saves of one image ⛔ publish a partial one
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    _prune_attachments(path.parent)
    return name


def _prune_attachments(folder: Path) -> None:
    """Delete expired attachments (failed / cancelled drafts must not pile up). A failed delete does not affect this save."""
    old = time.time() - ATTACH_KEEP_SEC
    for f in folder.iterdir():
        with contextlib.suppress(OSError):
            stem = f.name.removesuffix(".name")
            if (FILE_ATT_RE.fullmatch(stem) or f.suffix == ".tmp") and f.stat().st_mtime < old:
                f.unlink()


def digest_of(name: str) -> str:
    """The content sha256 pinned in the attachment name."""
    return name.split(".")[0].split("-")[0]


def attachment_names(v, pattern: re.Pattern = ATT_RE) -> list[str]:
    names = list(dict.fromkeys(x for x in str(v or "").split(",") if x))
    if len(names) > MAX_ATTACH:
        raise BeforeEffectError(f"附件最多 {MAX_ATTACH} 个")
    if any(not pattern.fullmatch(n) for n in names):
        raise BeforeEffectError("attachments 只能是系统存下来的附件名")
    return names


def _load_attachments(names: list[str]) -> list[tuple[str, bytes]]:
    out, total = [], 0
    with contextlib.suppress(OSError):                    # size check first (unreadable ones are reported one by one below)
        total = sum((attach_dir() / n).stat().st_size for n in names)
    if total > MAX_ATTACH_BYTES:
        raise BeforeEffectError(f"附件合计超过 {MAX_ATTACH_BYTES // 1_000_000}MB,少带几张")
    for n in names:
        try:
            data = (attach_dir() / n).read_bytes()
        except OSError:
            raise BeforeEffectError(f"附件 {n[:12]}… 读不到(可能清掉了),请重新发一次") from None
        if hashlib.sha256(data).hexdigest() != digest_of(n):
            raise BeforeEffectError(f"附件 {n[:12]}… 内容和登记的对不上")
        out.append((n, data))
    return out


def _full(c, uid: int) -> bytes:
    typ, data = c.uid("FETCH", str(uid), "(BODY.PEEK[])")
    if typ != "OK":
        raise imaplib.IMAP4.error(f"FETCH {uid} body failed")
    return next((d[1] for d in data if isinstance(d, tuple) and len(d) > 1), b"")


def body_addresses(c, uid: int, sender: str = "") -> list[str]:
    """Addresses written in this mail's body (in order, deduplicated; ones in quoted older mail don't count); too large / unreadable body → [].
    With sender (looking for a contact address in a noreply notice) keep only contact-like ones: same organisation, or introduced as one to contact."""
    size = _fetch_attr(c, uid, "RFC822.SIZE")
    if size and int(size) > MAX_FETCH_BYTES:
        return []
    raw = _full(c, uid)
    out: list[str] = []
    for text in _contact_texts(raw) if raw else []:
        for m in BODY_ADDR_RE.finditer(text):
            # take the whole local part: o'connor@ cut to connor@, équipe@ cut to quipe@ = addresses the body never listed
            if _glued(text, m.start() - 1) or _glued(text, m.end()):
                continue
            a = m.group(0).lstrip("'").lower()
            # addresses the send gate rejects are no candidates; header@2x.png is an image file name; footer unsubscribe / privacy mailboxes are not contacts
            if not ADDR_RE.fullmatch(a) or FILE_LIKE_RE.search(a) or FOOTER_RE.match(a):
                continue
            if not sender or _is_contact(a, sender, text[max(0, m.start() - 120):m.start()]):
                out.append(a)
    return list(dict.fromkeys(out))


def _glued(text: str, i: int) -> bool:
    """Is position i an accented / Greek / Cyrillic letter (address caught partially); Chinese right next to an address is normal and doesn't count."""
    if not 0 <= i < len(text) or text[i].isascii():
        return False
    return unicodedata.category(text[i])[0] == "M" or unicodedata.name(text[i], "").startswith(("LATIN", "GREEK", "CYRILLIC"))


def _same_org(a: str, b: str) -> bool:
    x, y = a.rsplit("@", 1)[-1], b.rsplit("@", 1)[-1]
    if x in FREE_DOMAINS or y in FREE_DOMAINS:       # public mail: same domain is not the same organisation
        return False
    return x == y or x.endswith("." + y) or y.endswith("." + x)


def _is_contact(addr: str, sender: str, before: str) -> bool:
    before = SENTENCE_RE.split(before)[-1]       # a contact cue only covers its own sentence
    if ACCOUNT_CUE_RE.search(before) or NEGATED_RE.search(before):
        return False
    return _same_org(addr, sender) or bool(CONTACT_CUE_RE.search(before))


def message_id_for(request_id: str) -> str:
    """Same request_id → same Message-ID (pre-send Sent check against double sends; read-back looks it up)."""
    return f"<gideon.{hashlib.sha256(request_id.encode()).hexdigest()[:24]}@gmail.com>"


def _dh(v) -> str:
    try:
        return str(make_header(decode_header(str(v or "")))).strip()
    except (ValueError, LookupError):
        return str(v or "").strip()


def _addr(v: str) -> str:
    a = parseaddr(str(v or ""))[1].strip().lower()
    return a if ADDR_RE.fullmatch(a) else ""


def _imap(password: str):
    try:
        c = IMAP_FACTORY(IMAP_HOST, IMAP_PORT, timeout=60)
    except (OSError, imaplib.IMAP4.error, imaplib.IMAP4.abort) as e:
        raise BeforeEffectError(f"Gmail IMAP 连不上:{type(e).__name__}") from None
    try:
        c.login(USER, password)
    except imaplib.IMAP4.error:
        _close(c)
        raise BeforeEffectError("Gmail IMAP 登录被拒(应用专用密码失效或被改)") from None
    except (OSError, imaplib.IMAP4.abort) as e:
        _close(c)
        raise BeforeEffectError(f"Gmail IMAP 连不上:{type(e).__name__}") from None
    return c


def _close(c) -> None:
    """A connection whose login failed: close the socket directly (LOGOUT is not possible without a login)."""
    try:
        c.shutdown()
    except (OSError, AttributeError):
        pass


def _logout(c) -> None:
    try:
        c.logout()
    except (imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError):   # cleanup failure does not affect the result
        pass


def _select(c, box: str) -> None:
    typ, _ = c.select(box, readonly=True)
    if typ != "OK":
        raise imaplib.IMAP4.error(f"select {box} failed")


def _search(c, *crit) -> list[int]:
    typ, data = c.uid("SEARCH", None, *crit)
    if typ != "OK":
        raise imaplib.IMAP4.error("SEARCH failed")
    return sorted(int(x) for x in (data[0] or b"").split())


def _find_msgid(c, box: str, mid: str) -> list[int]:
    """Find by Message-ID (standard HEADER first, then Gmail's X-GM-RAW rfc822msgid:), **returning only uids whose
    Message-ID header equals mid exactly** (IMAP HEADER search is a substring match, so `<a@x>` would hit another mail
    whose header contains it; each hit's header is fetched and verified, newest LATEST_SCAN at most). Shared by the
    original lookup / pre-send Sent check / read-back. mid has passed MSGID_RE.
    Header read failure, or more than LATEST_SCAN hits without a verified match → raises IMAP4.error (undecidable;
    ⛔ never "not found", or the pre-send check would double-send)."""
    _select(c, box)
    uids = _exact_msgid(c, _search(c, "HEADER", "Message-ID", f'"{mid}"'), mid)
    if not uids:
        try:                                        # only an unsupported Gmail-specific search counts as not found
            raw = _search(c, "X-GM-RAW", f'"rfc822msgid:{mid[1:-1]}"')
        except imaplib.IMAP4.error:
            raw = []
        uids = _exact_msgid(c, raw, mid)
    return uids


def _only_comments(v: str) -> bool:
    """v consists only of whitespace and (comments) (nested, with quoted-pairs; parentheses balanced). Single linear scan (headers are attacker-controlled)."""
    depth, esc = 0, False
    for ch in v:
        if esc:                                     # inside a comment `\x` is a quoted-pair; `\)` does not close it
            esc = False
        elif depth and ch == "\\":
            esc = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            if not depth:
                return False
            depth -= 1
        elif not depth and not ch.isspace():
            return False
    return depth == 0 and not esc


def _is_msgid(raw: str, mid: str) -> bool:
    """The Message-ID header value is mid: the full mid appears in the header with only whitespace / RFC 5322 comments
    around it. ⛔ Never strip comments from the whole header first: parentheses inside a msg-id (e.g. a domain literal
    `[a(b)]`) are not comments. Callers reject headers over MAX_MSGID_HEADER first (attacker-controlled; many repeats
    of the target would make per-occurrence checks quadratic)."""
    i = raw.find(mid)
    while i >= 0:
        if _only_comments(raw[:i]) and _only_comments(raw[i + len(mid):]):
            return True
        i = raw.find(mid, i + 1)
    return False


def _exact_msgid(c, uids: list[int], mid: str) -> list[int]:
    """Hits whose Message-ID header equals mid exactly (only whitespace / comments around it), in ascending order."""
    hit = []
    for u in uids[-LATEST_SCAN:]:
        raw = _headers(c, u)["message_id"]
        if not raw.strip():                         # hit by Message-ID search but the header is unreadable = FETCH returned no data, undecidable
            raise imaplib.IMAP4.error(f"uid {u}: Message-ID header unreadable, undecidable")
        if len(raw) > MAX_MSGID_HEADER:            # an overlong header is undecidable (⛔ never "no match": the pre-send check would allow a double send)
            raise imaplib.IMAP4.error(f"uid {u}: Message-ID header is {len(raw)} chars, over {MAX_MSGID_HEADER}, undecidable")
        if _is_msgid(raw, mid):
            hit.append(u)
    if not hit and len(uids) > LATEST_SCAN:
        raise imaplib.IMAP4.error(f"{len(uids)} Message-ID substring hits, no exact match among the latest {LATEST_SCAN}, undecidable")
    return hit


def _headers(c, uid: int) -> dict:
    typ, data = c.uid("FETCH", str(uid), "(BODY.PEEK[HEADER.FIELDS (FROM REPLY-TO TO CC SUBJECT MESSAGE-ID REFERENCES DATE)])")
    if typ != "OK":
        raise imaplib.IMAP4.error(f"FETCH {uid} failed")
    raw = next((d[1] for d in data if isinstance(d, tuple) and len(d) > 1), b"")
    m = email.message_from_bytes(raw, policy=policy.compat32)
    people = {a.lower() for _, a in getaddresses([_dh(m.get(k)) for k in ("From", "Reply-To", "To", "Cc")]) if a}
    return {"uid": uid, "from": _addr(_dh(m.get("From"))), "people": people, "subject": _dh(m.get("Subject")),
            "message_id": (m.get("Message-ID") or "").strip(), "references": " ".join((m.get("References") or "").split()),
            "ts": _ts(m.get("Date"))}


def _ts(v) -> float | None:
    try:
        return parsedate_to_datetime(str(v)).timestamp() if v else None
    except (TypeError, ValueError, IndexError):
        return None


def _check_params(params: dict) -> tuple[str, str, str, str]:
    to = str(params.get("to") or "").strip()
    if not ADDR_RE.fullmatch(to):
        raise BeforeEffectError("收件人只能是一个邮箱地址(⛔ 群发 / 抄送)")
    body = str(params.get("body") or "").strip()
    if not body:
        raise BeforeEffectError("正文是空的")
    if len(body) > MAX_BODY:
        raise BeforeEffectError(f"正文超过 {MAX_BODY} 字")
    subject = str(params.get("subject") or "").strip()
    if re.search(r"[\r\n]", subject) or len(subject) > MAX_SUBJECT:
        raise BeforeEffectError(f"主题不能换行、不能超过 {MAX_SUBJECT} 字")
    irt = str(params.get("in_reply_to") or "").strip()
    if irt and not MSGID_RE.fullmatch(irt):
        raise BeforeEffectError("in_reply_to 不是 Message-ID(形如 <xxx@yyy>)")
    return to.lower(), body, subject, irt


def _resolve_thread(c, to: str, irt: str, subject: str) -> dict | None:
    """→ headers of the mail to reply to. in_reply_to given → that mail; subject but no in_reply_to = an explicit new
    mail → None; neither → this person's latest mail (inbox or archived), none → None."""
    if irt:
        uids = _find_msgid(c, ALL, irt)
        if not uids:
            raise BeforeEffectError(f"没找到要回复的原邮件 {irt}")
        h = _headers(c, uids[-1])
        if to not in h["people"] and not _listed_contact(c, uids[-1], h, to):
            raise BeforeEffectError(f"收件人 {to} 不在原邮件线程里(原邮件来自 {h['from'] or '?'})")
        return h
    if subject:
        return None
    return _latest_from(c, to)


def _listed_contact(c, uid: int, h: dict, to: str) -> bool:
    """The recipient is not in the original headers but the body says to write to it (property notice "please send to the manager at …"): accepted only when the sender address takes no mail,
    or the body address shares the sender's domain; the address must equal one in the body exactly."""
    sender = h["from"]
    if not sender or not (NOREPLY_RE.match(sender) or sender.split("@")[1] == to.split("@")[1]):
        return False
    return to in body_addresses(c, uid, sender)


def _latest_from(c, to: str, before: float | None = None) -> dict | None:
    """Latest mail in All Mail whose sender is **exactly** `to` (IMAP FROM is a substring match: alice@ hits malice@, so
    each full address is verified). before (unix seconds) = only mail sent before then (old cards recorded only the
    address: reply to the mail present when the card was pushed, ⛔ not a later new thread; unreadable Date is skipped)."""
    _select(c, ALL)
    uids = _search(c, "FROM", f'"{to}"')
    for uid in reversed(uids[-LATEST_SCAN:]):
        h = _headers(c, uid)
        if h["from"] == to and (before is None or (h["ts"] is not None and h["ts"] <= before)):
            return h
    if len(uids) > LATEST_SCAN:                  # scan incomplete: cannot claim "no mail from them"
        raise BeforeEffectError(f"{to} 的近 {LATEST_SCAN} 封 FROM 命中里没有完全匹配的;请给 in_reply_to 指定回哪封,或给主题当新邮件")
    return None


def reply_subject(orig_subject: str) -> str:
    base = (orig_subject or "").strip()
    return base if re.match(r"(?i)\s*re\s*:", base) else f"Re: {base}"


def pin_thread(args: dict) -> tuple[dict | None, str]:
    """Pin the mail being answered **before** parking for confirmation (called by the Feishu ConfirmGate): fill
    in_reply_to + "Re: <original subject>", so the confirmation card shows which mail is answered and exactly that one
    is sent (⛔ never looked up as "the latest" only after confirmation).
    → (pinned args, "") or (None, reason for Alex in Chinese). Subject without in_reply_to = new mail, returned as-is."""
    try:
        to, _, subject, irt = _check_params(args)
        if subject and not irt:
            return dict(args), ""
        c = _imap(load_password())
        try:
            orig = _resolve_thread(c, to, irt, "")
        finally:
            _logout(c)
    except BeforeEffectError as e:
        return None, str(e)
    except (imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError) as e:
        return None, f"现在读不了 Gmail,没法确定回哪封:{type(e).__name__}"
    if orig is None:
        return None, f"和 {to} 没有来信可接;要写新邮件请给主题 subject"
    if not orig["message_id"]:
        return None, "原邮件没有 Message-ID,接不上线程;要发请给主题 subject 当新邮件"
    return {**args, "in_reply_to": orig["message_id"], "subject": subject or reply_subject(orig["subject"])}, ""


def build_message(*, to: str, body: str, subject: str, orig: dict | None, msgid: str,
                  files: list[tuple[str, bytes]] | None = None) -> EmailMessage:
    m = EmailMessage(policy=policy.SMTP)
    m["From"] = USER
    m["To"] = to
    subj = subject
    if orig:
        subj = subject or reply_subject(orig["subject"])
        if orig["message_id"]:
            m["In-Reply-To"] = orig["message_id"]
            m["References"] = " ".join(x for x in (orig["references"], orig["message_id"]) if x)
    m["Subject"] = subj
    m["Date"] = formatdate(localtime=True)
    m["Message-ID"] = msgid
    m.set_content(body)
    for i, (name, data) in enumerate(files or (), 1):
        ext = name.rsplit(".", 1)[1]
        m.add_attachment(data, maintype="image", subtype=ATT_SUBTYPE[ext], filename=f"photo-{i}.{ext}")
    return m


def send_reply(params: dict, ctx) -> dict:
    if ctx.actor != OWNER_ACTOR:
        raise BeforeEffectError("Gmail 回信只能由 Alex 确认后发(这次不是 Alex,没发)")
    to, body, subject, irt = _check_params(params)
    names = attachment_names(params.get("attachments"))
    pw = load_password()
    msgid = message_id_for(ctx.request_id)
    c = _imap(pw)
    try:
        try:
            orig = _resolve_thread(c, to, irt, subject)
            if orig is None and not subject:
                raise BeforeEffectError(f"和 {to} 没有来信可接,新邮件要给主题 subject")
            already = _find_msgid(c, SENT, msgid)
        except (imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError) as e:
            raise BeforeEffectError(f"读原邮件 / Sent 失败:{type(e).__name__}") from None
    finally:
        _logout(c)
    files = [] if already else _load_attachments(names)      # already sent last time: still acknowledged even if the attachments were cleaned up
    try:
        msg = build_message(to=to, body=body, subject=subject, orig=orig, msgid=msgid, files=files)
    except (ValueError, TypeError) as e:
        raise BeforeEffectError(f"拼邮件失败:{e}") from None
    out = {"to": to, "subject": str(msg["Subject"]), "message_id": msgid,
           "in_reply_to": orig["message_id"] if orig else "", "thread": bool(orig),
           **({"attachments": len(names)} if names else {})}
    if already:                                    # it was actually sent last time (receipt lost): do not send again
        return {**out, "already_sent": True}
    try:
        s = SMTP_FACTORY(SMTP_HOST, SMTP_PORT, timeout=60)
    except (OSError, smtplib.SMTPException) as e:
        raise BeforeEffectError(f"连不上 Gmail SMTP:{type(e).__name__}") from None
    try:
        try:
            s.login(USER, pw)
        except (smtplib.SMTPException, OSError) as e:
            raise BeforeEffectError(f"Gmail SMTP 登录失败:{type(e).__name__}") from None
        try:
            refused = s.send_message(msg, from_addr=USER, to_addrs=[to])
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused) as e:
            raise BeforeEffectError(f"Gmail 拒收这个收件人 / 发件人:{type(e).__name__}") from None
        if refused:
            raise BeforeEffectError(f"Gmail 拒收收件人 {to}")
    finally:
        try:
            s.quit()
        except (smtplib.SMTPException, OSError):   # a quit failure after hand-off does not change the result
            pass
    return out


def verify_reply(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Read-back: Sent has this Message-ID with a matching recipient (Gmail's Sent lags a few seconds; poll a few times).
    Password / IMAP errors propagate; still not in Sent after several tries → ReadbackError: the executor write graph re-reads with backoff;
    ⛔ never conclude "not sent" — SMTP accepted it, Sent is just slow."""
    msgid = str(result.get("message_id") or "")
    if not MSGID_RE.fullmatch(msgid):
        return False, {"error": "结果里没有 Message-ID"}
    c = _imap(load_password())
    try:
        for i in range(READBACK_TRIES):
            uids = _find_msgid(c, SENT, msgid)
            if uids:
                h = _headers(c, uids[-1])
                ok = result.get("to") in h["people"]
                seen = {"sent_uid": uids[-1], "message_id": h["message_id"] or msgid, "subject": h["subject"], "to_ok": ok}
                want = sorted(n.split(".")[0] for n in attachment_names(params.get("attachments")))
                if want:                                   # check attachments by content one by one: the mail in Sent really carries these
                    got = _sent_digests(c, uids[-1])
                    seen.update(attachments=len(got), attachments_ok=got == want)
                    ok = ok and got == want
                return ok, seen
            if i < READBACK_TRIES - 1:
                SLEEP(READBACK_WAIT)
        raise ReadbackError(f"Sent 里没读到 {msgid}(Gmail 落 Sent 可能还没到,稍后再读)")
    finally:
        _logout(c)


def _sent_digests(c, uid: int) -> list[str]:
    raw = _full(c, uid)
    if not raw:                                  # no body returned ≠ no attachments: read again later
        raise ReadbackError("Sent 里那封正文没读到,附件稍后再核")
    msg = email.message_from_bytes(raw, policy=policy.default)
    return sorted(hashlib.sha256(p.get_payload(decode=True) or b"").hexdigest() for p in msg.iter_attachments())


# ---------------------------------------------------------------- read-only: thread + Alex's past replies
THREAD_MAX, THREAD_CHARS = 10, 1500       # thread: newest mails at or before the anchor, and body chars kept per mail
TARGET_CHARS = 8000                       # body limit for the target mail; over = not fully read (complete=false)
LATER_MAX = 3                             # newest incoming mails after the anchor (excluding Alex's), listed as a notice, never the reply target
STYLE_MAX, STYLE_SCAN = 3, 30             # Alex's past replies to this person: how many for tone, how many to scan
MAX_FETCH_BYTES = 3_000_000               # mail larger than this (usually attachments): headers only
QUOTE_RE = re.compile(r"(?im)^(on .{0,200}wrote:|在 .{0,120}写道[::]|-{2,} ?original message ?-{2,}|from: .+@.+)\s*$")
TAG_RE = re.compile(r"<[^>]+>")


def _fetch_attr(c, uid: int, item: str) -> str:
    """FETCH one simple attribute (X-GM-THRID / RFC822.SIZE) → value string, missing = ""."""
    typ, data = c.uid("FETCH", str(uid), f"({item})")
    if typ != "OK":
        raise imaplib.IMAP4.error(f"FETCH {uid} {item} failed")
    for d in data or ():
        s = d[0] if isinstance(d, tuple) else d
        s = s.decode() if isinstance(s, bytes) else str(s or "")
        m = re.search(re.escape(item) + r" \(?(\d+)", s)
        if m:
            return m.group(1)
    return ""


def strip_quoted(text: str) -> str:
    """Strip quoted old mail from a reply (after "On … wrote:" / "> …"), keeping only this mail's own text."""
    m = QUOTE_RE.search(text or "")
    body = (text or "")[: m.start()] if m else (text or "")
    lines = [ln for ln in body.splitlines() if not ln.lstrip().startswith(">")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _drop_blockquotes(html: str) -> str:
    """Remove quoted older mail blocks from HTML (nesting counted by depth, one pass)."""
    depth, out = 0, []
    for part in re.split(r"(?i)(</?blockquote\b[^>]*>)", html):
        low = part[:12].lower()
        if low.startswith("<blockquote"):
            depth += 1
        elif low.startswith("</blockquote"):
            depth = max(0, depth - 1)
        elif not depth:
            out.append(part)
    return " ".join(out)


# mail-client containers quoting older mail (the only marker when there is no blockquote or separator line); forwarded mail is not a quote
QUOTE_BOX_RE = re.compile(r"(?i)<div\b[^>]*(class=[\"'][^\"']*(gmail_quote|yahoo_quoted)|id=[\"'](divRplyFwdMsg|appendonsend))[^>]*>")
MAILTO_RE = re.compile(r"(?is)<a\b[^>]*?href\s*=\s*[\"']\s*mailto:([^\"'?>]+)[^>]*>(.*?)</a>")


def _html_text(t: str) -> str:
    import html as _h
    t = _drop_blockquotes(t)
    t = _h.unescape(TAG_RE.sub(" ", re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", t)))
    return re.sub(r"[ \t]+", " ", t)


def _part_text(part) -> str | None:
    try:
        return str(part.get_content())
    except (LookupError, ValueError, KeyError):
        return None


def _text_of(raw: bytes) -> str | None:
    """Body text; unparsable → None (callers treat it as "source not read")."""
    m = email.message_from_bytes(raw, policy=policy.default)
    part = m.get_body(preferencelist=("plain", "html"))
    if part is None:                                   # no text part (attachments only) = body not read, ⛔ not an empty mail
        return None
    t = _part_text(part)
    if t is None or part.get_content_type() != "text/html":
        return t
    return _html_text(t)


def _contact_texts(raw: bytes) -> list[str]:
    """Body used to find contact addresses: both plain text and HTML (the address may only be in a mailto link), quoted older mail removed."""
    m = email.message_from_bytes(raw, policy=policy.default)
    out = []
    for kind in ("plain", "html"):
        part = m.get_body(preferencelist=(kind,))
        t = _part_text(part) if part is not None else None
        if t is None:
            continue
        if part.get_content_type() == "text/html":
            box = QUOTE_BOX_RE.search(t)
            if box and "forwarded message" not in t[box.start():box.start() + 600].lower():
                t = t[:box.start()]
            t = _html_text(MAILTO_RE.sub(lambda x: f"{x.group(2)} {unquote(x.group(1))} ", t))
        out.append(strip_quoted(t))
    return out


def _message(c, uid: int, chars: int = THREAD_CHARS) -> dict:
    """One mail: headers + date + body without quotes (headers only when too large). Placeholder texts are Chinese prompt content."""
    h = _headers(c, uid)
    typ, data = c.uid("FETCH", str(uid), "(BODY.PEEK[HEADER.FIELDS (DATE)])")
    raw = next((d[1] for d in data if isinstance(d, tuple) and len(d) > 1), b"") if typ == "OK" else b""
    date = _dh(email.message_from_bytes(raw, policy=policy.compat32).get("Date"))
    size = _fetch_attr(c, uid, "RFC822.SIZE")
    text, read = "(邮件太大,正文没读)", False
    if size and int(size) <= MAX_FETCH_BYTES:
        typ, data = c.uid("FETCH", str(uid), "(BODY.PEEK[])")
        if typ != "OK":
            raise imaplib.IMAP4.error(f"FETCH {uid} body failed")
        full = next((d[1] for d in data if isinstance(d, tuple) and len(d) > 1), b"")
        body = _text_of(full) if full else None        # FETCH OK without a body = not read, ⛔ not an empty mail
        clean = None if body is None else strip_quoted(body)
        text, read = ("(正文解析不了,没读到)", False) if clean is None else (clean[:chars], True)
        cut = clean is not None and len(clean) > chars
    else:
        cut = False
    # payment / receipt: amount and method extracted by code from the full text (before truncation), so readers (Elsa / escalation tier) ⛔ never guess "which card"
    pay = payline.facts(h["subject"], clean or "") if read else {}
    return {"uid": uid, "from": h["from"], "alex": h["from"] == USER, "people": sorted(h["people"]),
            "subject": h["subject"], "message_id": h["message_id"], "date": date, "text": text, "read": read, "cut": cut,
            **({"payment": pay["line"]} if pay else {})}


def _style(c, who: str, skip: set[str]) -> list[dict]:
    """Alex's latest mails to `who` in Sent (each recipient verified by full address: IMAP TO is a substring match), excluding ones already listed in the thread."""
    _select(c, SENT)
    out = []
    hits = sorted(set(_search(c, "TO", f'"{who}"')) | set(_search(c, "CC", f'"{who}"')))
    for u in reversed(hits[-STYLE_SCAN:]):
        h = _headers(c, u)
        if who not in h["people"] or h["message_id"] in skip:
            continue
        m = _message(c, u)
        if m["read"] and m["text"]:
            out.append({"date": m["date"], "subject": m["subject"], "text": m["text"]})
        if len(out) >= STYLE_MAX:
            break
    return out


def _org_style(c, anchor: int, contact: str) -> list[dict]:
    """Never wrote to the contact named in the notice: use Alex's mail to the same organisation — tone, plus facts Alex stated such as the unit number.
    Same organisation only when "the organisation's own no-mail notice body says to write to someone on the same domain" (one mail domain is not one company: the public-domain list is incomplete)."""
    domain = contact.rsplit("@", 1)[-1]
    _select(c, ALL)
    sender = _headers(c, anchor)["from"]
    if domain in FREE_DOMAINS or not NOREPLY_RE.match(sender) or not sender.endswith("@" + domain) \
            or contact not in body_addresses(c, anchor, sender):
        return []
    _select(c, SENT)
    out: list[dict] = []
    for uid in reversed(_search(c, "TO", f'"@{domain}"')[-ORG_STYLE_PER * 3:]):
        if len(out) < ORG_STYLE_PER and any(p.endswith("@" + domain) for p in _headers(c, uid)["people"]):
            m = _message(c, uid)
            if m["read"] and m["text"]:
                out.append({"date": m["date"], "subject": m["subject"], "text": m["text"][:ORG_STYLE_CHARS]})
    return out


def read_thread(params: dict, ctx) -> dict:
    """gmail.read_thread (read-only): find the original by Message-ID (or sender address = their latest mail), read the
    whole Gmail thread (received + sent, X-GM-THRID), then Alex's past replies to them in Sent (for tone). → thread /
    past replies / the to and in_reply_to the reply should use. Not found = found=false + reason; unreachable / login
    rejected / read failure = raises with the specific step (⛔ never a vague "Gmail not connected")."""
    if ctx.actor != OWNER_ACTOR:
        raise BeforeEffectError("读 Gmail 线程只给 Alex(这是他的邮箱)")
    mid = str(params.get("message_id") or "").strip()
    addr = _addr(str(params.get("address") or ""))
    before = float(params["before"]) if str(params.get("before") or "").isdigit() else None
    contact = _addr(str(params.get("contact") or ""))        # writing to the contact in the notice body: take tone from old mail to them
    if mid and not MSGID_RE.fullmatch(mid):
        raise BeforeEffectError("message_id 不是 Message-ID(形如 <xxx@yyy>)")
    if not mid and not addr:
        raise BeforeEffectError("要给 message_id 或 address(发件人邮箱)之一")
    c = _imap(load_password())
    try:
        try:
            if mid:
                uids = _find_msgid(c, ALL, mid)
                if not uids:
                    return {"found": False, "reason": f"Gmail 全部邮件里没找到 Message-ID {mid} 这封"}
                anchor = uids[-1]
                if addr and _headers(c, anchor)["from"] != addr:   # the notified mail is not from this person ⇒ ⛔ never silently switch to their older mail
                    return {"found": False, "reason": f"Message-ID {mid} 这封的发件人不是 {addr},对不上,不知道回哪封"}
                if not addr:                           # reply to the sender of the notified mail (later replies by others in a multi-party thread do not change it)
                    sender = _headers(c, anchor)["from"]
                    addr = sender if sender != USER else ""
            else:
                h = _latest_from(c, addr, before)
                if h is None:
                    return {"found": False, "reason": f"Gmail 全部邮件里没有 {addr} 的来信" + ("(通知那时以前)" if before else "")}
                anchor = h["uid"]
            _select(c, ALL)
            t = _fetch_attr(c, anchor, "X-GM-THRID")
            tuids = sorted(set(_search(c, "X-GM-THRID", t) if t else []) | {anchor})
            # the window ends at the anchor (the notified mail / this person's latest before `before`) ⇒ the anchor is
            # always read and the reply target never moves past it; newer mail in the thread is listed as `later`,
            # only mentioned in the prompt
            msgs = [_message(c, u) for u in [u for u in tuids if u <= anchor][-THREAD_MAX:]]
            after = [u for u in tuids if u > anchor]
            inbound = [u for u in after if _headers(c, u)["from"] != USER]
            later = [_message(c, u) for u in inbound[-LATER_MAX:]]          # newest incoming mails; the total is given as later_total
            them = [m for m in msgs if not m["alex"] and (not addr or m["from"] == addr)]
            target = them[-1] if them else None       # no mail from this person at or before the anchor → no guessing, complete=false
            if target and target["cut"]:              # target longer than the thread excerpt → re-read with the large limit; still over = not fully read
                full = _message(c, target["uid"], TARGET_CHARS)
                msgs = [full if m is target else m for m in msgs]
                target = full
            if msgs[-1]["alex"] and msgs[-1]["cut"]:    # replying under their own sent mail: also read it in full with the large limit
                _select(c, ALL)
                msgs[-1] = _message(c, anchor, TARGET_CHARS)
            who = addr or (target["from"] if target else "") or next((p for p in msgs[-1]["people"] if p != USER), "")
            seen = {m["message_id"] for m in msgs + later}
            if contact:
                style = _style(c, contact, seen) or _org_style(c, anchor, contact)
            else:
                style = _style(c, who, seen) if who else []
        except BeforeEffectError:
            raise
        except (imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError) as e:
            raise BeforeEffectError(f"读 Gmail 线程这一步失败:{type(e).__name__} {str(e)[:120]}") from None
    finally:
        _logout(c)
    last = target or msgs[-1]
    # complete = the target body was really read; otherwise callers treat the source as unread (⛔ no draft: dates / options would be invented)
    gap = ("线程里没有对方的来信,不知道回哪封" if target is None
           else f"要回的那封 {target['message_id']} 正文超过 {TARGET_CHARS} 字,没读全" if target["read"] and target["cut"]
           else "" if target["read"] else f"要回的那封 {target['message_id']} {target['text'].strip('()')}")
    return {"found": True, "complete": not gap, **({"incomplete": gap} if gap else {}),
            "thread_id": t, "messages": msgs, "later": later, "later_total": len(inbound), "style": style,
            "reply": {"to": who, "in_reply_to": last["message_id"], "subject": reply_subject(last["subject"])}}
