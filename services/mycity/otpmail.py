# -*- coding: utf-8 -*-
"""MyCity login OTP: read the newest City of Example City OTP email from Hotmail on demand, and afterwards move only that email to the trash.
Feature card docs/features/mycity.md, design doc docs/design/mycity.md.

- Auth reuses the deals Hotmail OAuth (`services/deals_watch/hotmail.py`: refresh token in the server secret store `deals-hotmail.refresh`);
  a new refresh token returned by Microsoft on access-token exchange is never written back here (rotation belongs to deals-watch; the old one stays valid).
- Read: read-only SELECT (EXAMINE) of Inbox and the \\Junk folder, UID SEARCH for senders containing city.example -> headers only (BODY.PEEK) per email;
  sender domain city.example, subject looks like an OTP, the receiving server's authentication result is dkim=pass header.d=city.example, server
  INTERNALDATE not earlier than the password submission, and the email was not already in the mailbox before it -> read the body (BODY.PEEK, not marked read).
- Write (owner requirement: delete OTP emails once used): `Mailbox.trash(ref)` is the only write, and only for the UID used this time:
  read-write SELECT of that folder -> UIDVALIDITY unchanged -> re-read this UID's headers and check "@city.example + OTP subject + Message-ID" ->
  `UID MOVE` to the folder flagged \\Trash -> reopen read-only (UIDVALIDITY still unchanged) and confirm the UID is gone from the source folder.
  Never STORE / EXPUNGE / COPY / touch other UIDs.
- OTP / access token never go into logs, state or exception text; state only records the first 16 hex chars of the used email's Message-ID sha256.
"""
from __future__ import annotations

import email
import hashlib
import imaplib
import re
import sys
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import policy
from email.utils import parseaddr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT, ROOT / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from services.deals_watch import hotmail as H     # reuse deals' Hotmail OAuth / IMAP connection / mail parsing (import only, never modified)

RUNS_ON = "server"
DEALS_CONFIG = ROOT / "config" / "deals.toml"
SENDER_DOMAIN = "city.example"
# Live subject: "Verification code for MyCity login". Only subjects that explicitly say verification code; never a bare code / verification
# (a barcode in a registration confirmation / "Registration code" would be submitted as the OTP and then trashed). Chinese alternative kept on purpose.
SUBJECT_RE = re.compile(r"verification\s+code|one[\s-]*time\s*pass(?:word|code)|security\s+code|\bpasscode\b|\botp\b|验证码", re.I)
SKEW_S = 60            # server receive time may be this much earlier than the password submission (clock skew)
WAIT_S = 240           # max seconds to wait for the OTP email after submitting the password
POLL_S = 8
BODY_MAX = 400_000
HDRS = "(FROM SUBJECT MESSAGE-ID)"
SCAN_HDRS = "(FROM SUBJECT MESSAGE-ID AUTHENTICATION-RESULTS)"
LOOKBACK_S = 2 * 3600  # how far back to record OTP emails already in the mailbox before submitting (older ones fail the receive-time check anyway)
INTERNAL_RE = re.compile(rb'INTERNALDATE "([^"]{10,40})"')
SAFE_BOX = re.compile(r"[A-Za-z0-9_./&+-]{1,100}")


class OtpError(Exception):
    """kind: secret / auth / client / login / http / format (as hotmail.MailError) / none (no OTP email within the wait) /
    unsigned (only OTP emails that failed sender authentication) / unreadable (received but no unique code found in the body) /
    config (mailbox not found in the registry)."""

    def __init__(self, msg: str, kind: str):
        super().__init__(msg)
        self.kind = kind


def sha16(v: str) -> str:
    return hashlib.sha256(str(v).encode("utf-8")).hexdigest()[:16]


def mailbox_user(path: Path = DEALS_CONFIG) -> str:
    """OTP mailbox = the user of the hotmail source in the deals registry authorised with `deals-hotmail.refresh` (also the MyCity username)."""
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise OtpError(f"cannot read {path.name} ({type(e).__name__})", "config") from None
    users = {str(s.get("user") or "") for s in raw.get("source") or []
             if isinstance(s, dict) and s.get("kind") == "hotmail" and s.get("secret") == H.TOKEN_NAME}
    users = {u for u in users if H.USER_RE.fullmatch(u)}
    if len(users) != 1:
        raise OtpError(f"{path.name} does not have exactly one hotmail source authorised with {H.TOKEN_NAME}", "config")
    return users.pop()


def from_examplecity(addr: str) -> bool:
    a = parseaddr(str(addr or ""))[1].lower()
    dom = a.rsplit("@", 1)[1] if "@" in a else ""
    return dom == SENDER_DOMAIN or dom.endswith("." + SENDER_DOMAIN)


def is_otp(addr: str, subject: str) -> bool:
    return from_examplecity(addr) and bool(SUBJECT_RE.search(str(subject or "")))


def signed(raw: bytes) -> bool:
    """Is the receiving server's authentication result a DKIM pass for city.example? Only the topmost Authentication-Results counts (the receiving
    server prepends it; forged headers inside the email come after). Outlook writes `dkim=pass (signature was verified) header.d=city.example;`."""
    try:
        got = email.message_from_bytes(raw or b"", policy=policy.compat32).get_all("Authentication-Results") or []
        top = " ".join(str(got[0]).split()).lower() if got else ""
    except Exception:                                    # broken headers = not authenticated
        return False
    for clause in top.split(";"):
        words = clause.split()
        if words and words[0] == "dkim=pass":
            dom = next((w[len("header.d="):] for w in words if w.startswith("header.d=")), "")
            if dom == SENDER_DOMAIN or dom.endswith("." + SENDER_DOMAIN):
                return True
    return False


_NEAR = re.compile(r"(?:code|passcode|password|otp|pin|验证码)[^0-9A-Za-z]{0,3}(?:\w+[^0-9A-Za-z]{1,3}){0,4}?(\d{4,8})(?!\d)", re.I)
_LONE = re.compile(r"(?<![\d\-()/.,#$])\b(\d{6,8})\b(?![\d\-/,]|\.\d)")


def extract_code(text: str) -> str | None:
    """Body -> OTP. First a 4-8 digit number within a few words after code / passcode / OTP etc.; if not unique, the only standalone 6-8 digit number in the email.
    Unreadable / not unique -> None (never guess)."""
    t = str(text or "")[:20000]
    near = {m.group(1) for m in _NEAR.finditer(t)}
    if len(near) == 1:
        return near.pop()
    if near:                                             # two different numbers next to the prompt word: ambiguous, never fall back to "the unique long number"
        return None
    lone = set(_LONE.findall(t))
    if len(lone) == 1:
        return lone.pop()
    return None


def _when(meta: bytes) -> float | None:
    m = INTERNAL_RE.search(meta or b"")
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1).decode("ascii").strip(), "%d-%b-%Y %H:%M:%S %z").timestamp()
    except (ValueError, UnicodeDecodeError):
        return None


def _since_day(ts: float) -> str:
    d = datetime.fromtimestamp(ts, timezone.utc).date() - timedelta(days=1)
    return f"{d.day:02d}-{H.MONTHS[d.month - 1]}-{d.year}"


def _quote(box: str) -> str:
    return box if SAFE_BOX.fullmatch(box) else '"' + box.replace("\\", "\\\\").replace('"', '\\"') + '"'


@dataclass(frozen=True)
class Ref:
    """The email used: folder, UIDVALIDITY, UID, Message-ID (sha goes into state), subject (for logs), server receive time."""
    box: str
    uidvalidity: int | None
    uid: int
    mid: str
    subject: str
    at: float


def used_key(ref: Ref) -> str:
    """Key for recording "used": Message-ID if present, else folder + UIDVALIDITY + UID (scan dedupe and watch bookkeeping use the same key)."""
    return sha16(ref.mid or f"{ref.box}:{ref.uidvalidity}:{ref.uid}")


_LIST_RE = re.compile(rb'^\(([^)]*)\)\s+(?:"[^"]*"|NIL)\s+(.+)$')


class Mailbox:
    """One IMAP connection per login. Read-only methods: special / scan / read_code; the only write: trash(ref). conn = imaplib connection already logged in via XOAUTH2."""

    def __init__(self, conn):
        self._c = conn
        self.unsigned = 0                                # OTP envelopes skipped by the last scan for failing sender authentication
        self.blind: set[str] = set()                     # folders whose old mail could not be seen before submitting: take no code from them this time
        self.junk = ""                                   # junk folder name found while recording old mail: scan the same one later (never re-detect)

    # ---------------- read-only

    def special(self, flag: str, default: str) -> str:
        """Name of the folder flagged (\\Trash / \\Junk) in LIST; none -> default."""
        try:
            typ, data = self._c.list()
        except Exception:                                # LIST error: treat as absent (use default name)
            return default
        for ln in data or []:
            m = _LIST_RE.match(ln if isinstance(ln, bytes) else str(ln).encode())
            if not m or flag.lower().encode() not in m.group(1).lower().split():
                continue
            name = m.group(2).strip()
            if name.startswith(b'"') and name.endswith(b'"'):
                name = name[1:-1].replace(b'\\"', b'"').replace(b"\\\\", b"\\")
            return name.decode("utf-8", "replace")
        return default

    def _examine(self, box: str) -> int | None:
        typ, _ = self._c.select(_quote(box), readonly=True)
        if typ != "OK":
            raise OtpError(f"read-only open of {box} failed", "http")
        return H._count(self._c.response("UIDVALIDITY")[1])

    def _fetch(self, uid: int, what: str):
        if re.search(r"BODY\[|BINARY\[|RFC822(?!\.SIZE)", re.sub(r"BODY\.PEEK\[", "", what), re.I):
            raise OtpError("only BODY.PEEK allowed (no read flag)", "format")
        typ, data = self._c.uid("FETCH", str(int(uid)), what)
        if typ != "OK":
            raise OtpError(f"fetching message {uid} failed", "http")
        items = [d for d in data or () if isinstance(d, tuple) and len(d) > 1]
        if not items:
            return None
        meta = b" ".join((d[0] if isinstance(d[0], bytes) else str(d[0]).encode()) if isinstance(d, tuple) else d
                         for d in data if isinstance(d, (tuple, bytes)))
        return meta, items[0][1] or b""

    def existing(self, now: float) -> list[str]:
        """OTP emails already in the mailbox (bookkeeping keys): recorded **before** submitting the password and excluded while waiting, so the previous
        login's code is never submitted as this one's when the new code is late (only one submission). Unauthenticated ones are recorded too."""
        self.blind = set()
        try:
            junk = self.junk = self.special("\\Junk", "Junk")
            keys = [used_key(r) for r in self.scan(now - LOOKBACK_S, boxes=("INBOX",), trusted_only=False)]
            try:
                keys += [used_key(r) for r in self.scan(now - LOOKBACK_S, boxes=(junk,), trusted_only=False)]
            except OtpError:                             # old mail cannot be recorded: new and old codes there are indistinguishable, skip it this time
                self.blind.add(junk)
            return keys
        except (imaplib.IMAP4.error, OSError) as e:      # never include the exception text
            raise OtpError(f"Hotmail read error: {type(e).__name__}", "http") from None

    def scan(self, since: float, used=(), boxes=None, *, trusted_only: bool = True) -> list[Ref]:
        """City of Example City OTP emails in Inbox + \\Junk received after since - SKEW_S (newest first); used = Message-ID shas already used.
        trusted_only: skip emails failing sender authentication (`signed`), only counting them in self.unsigned."""
        out: list[Ref] = []
        used = set(used)
        self.unsigned = 0
        for i, box in enumerate(boxes or ("INBOX", self.junk or self.special("\\Junk", "Junk"))):
            if boxes is None and box in self.blind:
                continue
            try:
                v = self._examine(box)
                typ, data = self._c.uid("SEARCH", None, "SINCE", _since_day(since), "FROM", SENDER_DOMAIN)
                if typ != "OK":
                    raise OtpError(f"search in {box} failed", "http")
            except OtpError:
                if i == 0:                                   # inbox cannot be opened = unreadable this time; a failing junk folder does not affect inbox mail
                    raise
                continue
            uids = sorted({int(x) for x in ((data or [b""])[0] or b"").split() if x.isdigit()}, reverse=True)[:20]
            for uid in uids:
                got = self._fetch(uid, f"(INTERNALDATE BODY.PEEK[HEADER.FIELDS {SCAN_HDRS}])")
                if got is None:
                    continue
                h, at = H.headers(got[1]), _when(got[0])
                addr, subj, mid = h.get("from_addr") or h.get("from") or "", h.get("subject") or "", h.get("message_id") or ""
                if at is None or at < since - SKEW_S or not is_otp(addr, subj):
                    continue
                ref = Ref(box, v, uid, mid, str(subj)[:120], at)
                if used_key(ref) in used:
                    continue
                if trusted_only and not signed(got[1]):
                    self.unsigned += 1
                    continue
                out.append(ref)
        return sorted(out, key=lambda r: -r.at)

    def read_code(self, ref: Ref) -> str | None:
        v = self._examine(ref.box)
        if ref.uidvalidity is None or v != ref.uidvalidity:      # folder rebuilt: the same UID no longer refers to that email
            raise OtpError("folder UIDVALIDITY changed (or unreadable)", "unreadable")
        got = self._fetch(ref.uid, f"(BODY.PEEK[]<0.{BODY_MAX}>)")
        if got is None:
            return None
        text, _ = H.body(got[1])
        return extract_code(text)

    # ---------------- the only write: move the used email to the trash

    def trash(self, ref: Ref) -> str:
        """-> "moved" / "gone" (already gone before moving) / "refused:<why untouched>" / "unknown:<moved but read-back not confirmed>"."""
        to = self.special("\\Trash", "")
        if not to:
            return "refused: no folder flagged \\Trash"
        if to.upper() == ref.box.upper():
            return "refused: email already in the trash"
        typ, _ = self._c.select(_quote(ref.box))           # read-write open (MOVE needs it)
        if typ != "OK":
            return f"refused: cannot open {ref.box}"
        v = H._count(self._c.response("UIDVALIDITY")[1])
        if ref.uidvalidity is None or v != ref.uidvalidity:
            return "refused: folder UIDVALIDITY changed, UID no longer refers to the same email"
        got = self._fetch(ref.uid, f"(BODY.PEEK[HEADER.FIELDS {HDRS}])")
        if got is None:
            return "gone"
        h = H.headers(got[1])
        if not is_otp(h.get("from_addr") or h.get("from") or "", h.get("subject") or ""):
            return "refused: this UID is not a City of Example City OTP email"
        if (h.get("message_id") or "") != ref.mid:
            return "refused: this UID's Message-ID does not match the email used"
        try:
            typ, _ = self._c.uid("MOVE", str(int(ref.uid)), _quote(to))
        except Exception as e:                           # connection dropped after the command was sent: unknown whether it moved
            return f"unknown: MOVE interrupted ({type(e).__name__})"
        if typ != "OK":
            return "refused: server rejected MOVE"
        try:
            if self._examine(ref.box) != ref.uidvalidity:    # folder rebuilt after reopening: not finding the UID does not mean it moved
                return "unknown: folder UIDVALIDITY changed on read-back"
            typ, data = self._c.uid("SEARCH", None, "UID", str(int(ref.uid)))
        except Exception as e:                           # read-back error = unknown
            return f"unknown: read-back error ({type(e).__name__})"
        left = {int(x) for x in ((data or [b""])[0] or b"").split() if x.isdigit()}
        return "moved" if typ == "OK" and ref.uid not in left else "unknown: still in source folder on read-back"

    def close(self) -> None:
        H._quiet_logout(self._c)


def _here(host_id) -> str:
    if host_id is None:
        from gideon.hostid import host_id
    try:
        return host_id()
    except Exception:                                    # cannot identify this machine = not the server
        return "?"


def _refresh_token(get=None, host_id=None) -> str:
    here = _here(host_id)
    if here != RUNS_ON:
        raise OtpError(f"Hotmail auth is only readable on {RUNS_ON}, this host is {here}", "secret")
    if get is None:
        from gideon import secretstore
        get = secretstore.get
    try:
        v = str(get(H.TOKEN_NAME) or "").strip()
    except Exception as e:                               # never include the exception text
        raise OtpError(f"secret store unavailable for {H.TOKEN_NAME} ({type(e).__name__})", "secret") from None
    if not H.RT_RE.fullmatch(v):
        raise OtpError(f"secret {H.TOKEN_NAME} does not look like a refresh token", "secret")
    return v


def connect(user: str, *, get=None, host_id=None, post=H.http_post, imap=H.connect_imap) -> Mailbox:
    """refresh token (read-only) -> access token -> XOAUTH2 login to Outlook -> Mailbox."""
    rt = _refresh_token(get, host_id)
    try:
        access, _new = H.refresh(post, H.CLIENT_ID, rt)  # _new is never written back: rotation belongs to deals-watch
    except H.MailError as e:
        raise OtpError(str(e), e.kind) from None
    try:
        c = imap()
    except Exception as e:                               # never include the exception text
        raise OtpError(f"cannot reach the Outlook mail server: {type(e).__name__}", "http") from None
    try:
        c.authenticate("XOAUTH2", lambda _chal: H.xoauth2(user, access))
    except Exception as e:                               # IMAP4.error / abort / OSError: login failed
        H._quiet_logout(c)
        raise OtpError(f"Outlook rejected the IMAP login ({type(e).__name__})", "login") from None
    return Mailbox(c)


def wait_code(box: Mailbox, since: float, *, used=(), clock=time.time, sleep=time.sleep, wait_s: float = WAIT_S,
              poll_s: float = POLL_S, log=lambda s: None) -> tuple[str, Ref]:
    """Wait for an OTP email received after since -> (code, that email). Newest email has no readable code -> unreadable (never fall back to an older one); wait exhausted -> none."""
    deadline = clock() + wait_s
    while True:
        try:
            refs = box.scan(since, used)
            ref = refs[0] if refs else None
            code = box.read_code(ref) if ref else None
        except (imaplib.IMAP4.error, OSError) as e:      # abort is a subclass of error; never include the exception text
            raise OtpError(f"Hotmail read error: {type(e).__name__}", "http") from None
        if ref:                                          # never put the subject into logs / errors: some OTPs are written in the subject
            if code:
                log(f"OTP email: {ref.box} UID {ref.uid}")
                return code, ref
            raise OtpError(f"OTP email ({ref.box} UID {ref.uid}) body has no unique code", "unreadable")
        if clock() >= deadline:
            if box.unsigned:
                raise OtpError(f"received {box.unsigned} OTP emails, but none passed DKIM authentication for city.example; not used", "unsigned")
            raise OtpError(f"no City of Example City OTP email {int(wait_s)} s after submitting the password", "none")
        sleep(poll_s)
