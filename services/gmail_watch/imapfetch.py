# -*- coding: utf-8 -*-
"""Read-only Gmail IMAP. ⛔ Always opened readonly, only UID SEARCH / UID FETCH BODY.PEEK[...];
never STORE / COPY / EXPUNGE. The app password is read into memory only from the secret table, ⛔ never in logs /
argv / exception text. The imaplib connection is injectable (tests use a fake)."""
from __future__ import annotations

import email
import imaplib
import re
from email import policy
from email.header import decode_header, make_header
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser

HOST, PORT = "imap.gmail.com", 993
USER = "alex@example.com"
#: The secret table **key name** (not the value). ⛔ Do not name the constant secret / password followed by a quoted
#: string: the investigation tier's content secret scan (sysagent.CONTENT_RES) would deny the whole file, and Elsa /
#: the system bot could not read this module when debugging Gmail.
APP_PW_NAME = "gmail.app_password"
SENT = '"[Gmail]/Sent Mail"'
BODY_CHARS = 12_000          # body chars to read (school newsletters run ~10k chars with dates near the end;
                             # local prefill ~1000 tok/s, so 6000 more chars cost ~2 s; watch / date check / PayPower
                             # full-text rules all use this one number)
HEADERS = "(FROM TO CC BCC SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES LIST-UNSUBSCRIBE PRECEDENCE AUTO-SUBMITTED RECEIVED)"
ALL_MAIL = "[Gmail]/All Mail"


class MailError(RuntimeError):
    """kind: login (rejected: password changed / app password deleted) / fetch (network etc., retryable). ⛔ Never include the password."""
    def __init__(self, msg: str, kind: str = "fetch"):
        super().__init__(msg)
        self.kind = kind


def load_password() -> str:
    from gideon import secretstore as SS
    try:
        return SS.load_store().get_value(APP_PW_NAME)
    except SS.SecretError as e:
        raise MailError(f"cannot read secret {APP_PW_NAME}: {e}", "fetch") from None


def connect(password: str | None = None, *, factory=imaplib.IMAP4_SSL):
    pw = password if password is not None else load_password()
    try:
        c = factory(HOST, PORT, timeout=60)
        c.login(USER, pw)
    except imaplib.IMAP4.error:
        raise MailError("Gmail IMAP login rejected (app password invalid or changed)", "login") from None
    except (OSError, imaplib.IMAP4.abort) as e:
        raise MailError(f"Gmail IMAP unreachable: {type(e).__name__}", "fetch") from None
    return c


def select_inbox(c, box: str = "INBOX") -> tuple[int, int]:
    """Open a mailbox readonly (INBOX by default; backfill may pass [Gmail]/All Mail) → (uidvalidity, uidnext)."""
    typ, _ = c.select(box if box == "INBOX" else f'"{box}"', readonly=True)
    if typ != "OK":
        raise MailError(f"select {box} failed")
    return _untagged_int(c, "UIDVALIDITY"), _untagged_int(c, "UIDNEXT")


def _untagged_int(c, key: str) -> int:
    _, data = c.response(key)
    try:
        return int(data[0].decode() if isinstance(data[0], bytes) else data[0])
    except (TypeError, ValueError, IndexError, AttributeError):
        raise MailError(f"IMAP did not return {key}") from None


def uids_after(c, last_uid: int) -> list[int]:
    typ, data = c.uid("SEARCH", None, f"UID {last_uid + 1}:*")
    if typ != "OK":
        raise MailError("UID SEARCH failed")
    ids = [int(x) for x in (data[0] or b"").split()]
    return sorted(i for i in ids if i > last_uid)            # `N:*` returns the last mail when no larger UID exists; filter it out


def uids_from(c, domain: str) -> list[int]:
    """All UIDs whose sender contains domain (read-only search; used by trade backfill)."""
    typ, data = c.uid("SEARCH", None, "FROM", domain)
    if typ != "OK":
        raise MailError("FROM search failed")
    return sorted(int(x) for x in (data[0] or b"").split())


def uids_since(c, since: str) -> list[int]:
    """since = '01-Nov-2026' (backfill after a UIDVALIDITY change)."""
    typ, data = c.uid("SEARCH", None, "SINCE", since)
    if typ != "OK":
        raise MailError("SINCE search failed")
    return sorted(int(x) for x in (data[0] or b"").split())


def _dh(v) -> str:
    try:
        return str(make_header(decode_header(str(v or "")))).strip()
    except (ValueError, LookupError):
        return str(v or "").strip()


def parse_headers(raw: bytes) -> dict:
    m = email.message_from_bytes(raw, policy=policy.compat32)
    frm = parseaddr(_dh(m.get("From")))
    to_pairs = [(n, a) for n, a in getaddresses([_dh(m.get("To"))]) if a]
    to = [a for _, a in to_pairs]
    cc = [a for _, a in getaddresses([_dh(m.get("Cc")), _dh(m.get("Bcc"))]) if a]     # Bcc only exists in our own sent copy; Bcc counts as a recipient
    return {"from_name": frm[0], "from_addr": frm[1].lower(), "to": [t.lower() for t in to], "cc": [t.lower() for t in cc],
            # display name of each To entry ("Sam Lee <alex@example.com>"): how the sender addresses this mailbox; reference only (identity is by address)
            "to_named": [[" ".join(n.split()), a.lower()] for n, a in to_pairs if n.strip()],
            "subject": _dh(m.get("Subject")), "date": _dh(m.get("Date")),
            "message_id": (m.get("Message-ID") or "").strip(),
            "in_reply_to": (m.get("In-Reply-To") or "").strip(), "references": (m.get("References") or "").strip(),
            "bulk": bool(m.get("List-Unsubscribe") or (m.get("Precedence") or "").lower() in ("bulk", "list", "junk")),
            "auto": (m.get("Auto-Submitted") or "no").strip().lower() != "no",
            "received": bool(m.get("Received"))}


def _fetch_item(c, uid: int, what: str) -> tuple[bytes, bytes] | None:
    """→ (FETCH response header, data); None = server said OK but returned no data (the mail left this mailbox after
    SEARCH — archived / deleted — and Gmail answers `OK [None]`). ⛔ Never treat None as an empty mail: blank
    headers would be classified and pushed as an "empty mail"."""
    typ, data = c.uid("FETCH", str(uid), what)
    if typ != "OK":
        raise MailError(f"FETCH {uid} failed")
    items = [d for d in data or () if isinstance(d, tuple) and len(d) > 1]
    if not items:
        return None
    meta = b" ".join((d[0] if isinstance(d[0], bytes) else str(d[0]).encode()) if isinstance(d, tuple) else d
                     for d in data if isinstance(d, (tuple, bytes)))   # attributes may follow the literal (trailing b' X-GM-MSGID n)'); look at both
    return meta, (items[0][1] or b"")


def _fetch_raw(c, uid: int, part: str) -> bytes | None:
    got = _fetch_item(c, uid, f"(BODY.PEEK[{part}])")
    return None if got is None else got[1]


def fetch_headers(c, uid: int) -> dict:
    """gone=True: the mail is no longer in this mailbox (no headers; callers must not treat it as mail). gm_msgid: Gmail's global message id (for reading it from All Mail)."""
    got = _fetch_item(c, uid, f"(X-GM-MSGID BODY.PEEK[HEADER.FIELDS {HEADERS}])")
    h = parse_headers(b"" if got is None else got[1])
    gm = re.search(rb"X-GM-MSGID (\d+)", got[0]) if got else None
    h.update(uid=uid, gone=got is None, gm_msgid=gm.group(1).decode() if gm else "")
    return h


def headers_blank(h: dict) -> bool:
    """Fully blank headers: no sender / subject / date / Message-ID and no Received (delivered mail always has Received) → not processable mail."""
    return not (h.get("from_addr") or h.get("subject") or h.get("date") or h.get("message_id") or h.get("received"))


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.skip += 1
        elif tag in ("br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4"):
            self.parts.append("\n")
        elif tag == "a":
            from gideon import actionlinks as AL
            href = AL.unwrap(dict(attrs).get("href") or "")    # unwrap tracking redirects; ⛔ never truncate (the model would copy a half URL as a broken link)
            if href.startswith("http") and len(href) <= AL.MAX_URL:
                # links carrying personal credentials (invoices / tokens) stay out of the body, which goes to the model chain (possibly cloud); code re-adds them by anchor text. The placeholder text is part of the Chinese model input.
                self.parts.append(" (个人链接) " if AL.is_private(href) else f" ({href}) ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    p = _Text()
    p.feed(html or "")
    text = re.sub(r"[ \t\xa0]+", " ", "".join(p.parts))
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def _safe_text(part) -> str:
    try:
        return part.get_content()
    except (LookupError, ValueError, KeyError):
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")


_PLACEHOLDER = re.compile(r"best viewed in html|view (this )?(email |message )?in (a |your )?(web )?browser|enable html|html (version|email)|无法显示|请.{0,6}浏览器", re.I)


def _pick_text(plain: str, html_text: str) -> str:
    """Plain text is a placeholder ("best viewed in HTML" etc.) or much shorter than the HTML text → use the HTML text.
    The placeholder regex also matches Chinese placeholders (by design)."""
    if not plain:
        return html_text
    if html_text and (len(plain) < 300 and _PLACEHOLDER.search(plain) or len(plain) * 4 < len(html_text)):
        return html_text
    return plain


def clip(text: str, n: int = BODY_CHARS) -> tuple[str, bool]:
    """→ (first n chars, truncated?). A cut inside a word / number backs off to the previous whitespace, ⛔ never
    leaving half a date / amount ("December 17" cut to "December 1" would be taken as source text by the date check
    / family days); with no whitespace, drop the trailing digit run."""
    if len(text) <= n:
        return text, False
    cut = text[:n]
    if not text[n].isspace():
        i = max(cut.rfind(" "), cut.rfind("\n"), cut.rfind("\t"))
        cut = cut[:i] if i > 0 else re.sub(r"[0-9.,$€£¥]+$", "", cut)
    return cut, True


def parse_body(raw: bytes) -> dict:
    """Whole mail → {text, attachments:[{name,type,size,data}]}; only image attachments carry data (for the vision model; the caller caps the count)."""
    m = email.message_from_bytes(raw, policy=policy.default)
    plain, html, atts = [], [], []
    for part in m.walk():
        if part.is_multipart():
            continue
        ctype, name = part.get_content_type(), part.get_filename() or ""
        disp = part.get_content_disposition() or ""
        if ctype == "text/plain" and not name and disp != "attachment":
            plain.append(_safe_text(part))
        elif ctype == "text/html" and not name and disp != "attachment":
            html.append(_safe_text(part))
        elif name or disp in ("attachment", "inline"):
            try:
                data = part.get_payload(decode=True) or b""
            except (ValueError, LookupError):
                data = b""
            atts.append({"name": _dh(name), "type": ctype, "size": len(data), "data": data if ctype.startswith("image/") else b""})
    text = _pick_text("\n".join(plain).strip(), html_to_text("\n".join(html)))
    links = list(dict.fromkeys(re.findall(r"https?://app\.klasso\.example/[^\s\"'<>]+", "\n".join(html))))   # Klasso links in the HTML (for cross-source dedup; all kept after dedup, never truncated)
    text, cut = clip(re.sub(r"\n\s*\n+", "\n", text))
    from gideon import actionlinks as AL
    # action links: from HTML <a> and bare URLs in plain text, redirects unwrapped; when the plain-text body is used, URLs only live here
    actions = AL.collect("\n".join(html), "\n".join(plain))
    return {"text": text, "truncated": cut, "attachments": atts, "links": links, "actions": actions}


def fetch_body(c, uid: int) -> dict:
    """gone=True: the mail is no longer in this mailbox (an empty body does not mean an empty mail)."""
    raw = _fetch_raw(c, uid, "")
    return {**parse_body(raw or b""), "gone": raw is None}


def _all_mail_uid(c, h: dict) -> int | None:
    """Find the mail in the selected All Mail by X-GM-MSGID (preferred) / Message-ID. ⛔ Args are regex-validated before entering the IMAP command."""
    by_gm = bool(re.fullmatch(r"\d{1,20}", h.get("gm_msgid") or ""))
    if by_gm:
        typ, data = c.uid("SEARCH", None, "X-GM-MSGID", h["gm_msgid"])
    elif re.fullmatch(r"<[^\s\"<>\\]{3,250}>", h.get("message_id") or ""):
        typ, data = c.uid("SEARCH", None, "HEADER", "Message-ID", f'"{h["message_id"]}"')
    else:
        return None
    if typ != "OK":                                       # search failure ≠ missing mail: raise, the caller retries next run (⛔ not skipped as gone)
        raise MailError("All Mail search failed")
    ids = [int(x) for x in ((data or [b""])[0] or b"").split()]
    if by_gm:
        return ids[-1] if ids else None
    for u in reversed(ids):                               # HEADER search is a substring match: verify exact Message-ID per mail
        got = fetch_headers(c, u)
        if not got["gone"] and got["message_id"] == h["message_id"]:
            return u
    return None


def fetch_body_any(c, uid: int, h: dict) -> dict:
    """Mail unreadable in INBOX (archived / deleted after SEARCH) → read it from [Gmail]/All Mail by X-GM-MSGID /
    Message-ID; truly not found → gone=True (caller does not push, records gone); select / search / reselecting INBOX
    failing raises MailError (caller retries next run, ⛔ not gone)."""
    body = fetch_body(c, uid)
    if not body["gone"]:
        return body
    typ, _ = c.select(f'"{ALL_MAIL}"', readonly=True)
    try:
        if typ != "OK":
            raise MailError("select All Mail failed")
        u = _all_mail_uid(c, h)
        if u is None:
            return body
        found = fetch_body(c, u)
        return {**found, "from_all_mail": not found["gone"]}
    finally:
        typ, _ = c.select("INBOX", readonly=True)
        if typ != "OK":
            raise MailError("reselecting INBOX after All Mail read failed")


def has_sent_to(c, addr: str) -> bool:
    """Whether we have ever sent mail to this address (the "prior correspondence" signal). Sent unreadable → False.
    ⛔ addr is regex-validated before entering the IMAP command."""
    if not re.fullmatch(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+", addr or ""):
        return False
    try:
        typ, _ = c.select(SENT, readonly=True)
        if typ != "OK":
            return False
        typ, data = c.uid("SEARCH", None, "TO", f'"{addr}"')
        return typ == "OK" and bool((data[0] or b"").strip())
    except (imaplib.IMAP4.error, OSError):
        return False
    finally:
        try:
            c.select("INBOX", readonly=True)
        except (imaplib.IMAP4.error, OSError):
            pass
