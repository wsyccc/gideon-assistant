# -*- coding: utf-8 -*-
"""`gmail.send` (write, Alex only): send an e-mail from alex@example.com: any new mail or a reply in a thread,
multiple recipients / cc, Chinese or English body, any file attachments. Manual docs/design/gmail-send.md.

The rules are all in code (login / IMAP / idempotency key / attachment storage reuse `gmail.py`):
- Only Alex can send (actor at execution); the model chat entry needs code-pinned parameters (Feishu `ConfirmGate`); ⛔ the model doesn't pick recipients.
- Message-ID is derived from request_id: check Sent before sending, don't resend if present; an exception after handing to SMTP = outcome unknown, ⛔ no rerun.
- Read back the Sent copy: succeeded only if subject, recipients, cc, body, thread and attachments (sha256 each) all match.
# Chinese by design: error messages below reach the family through Elsa.
"""
from __future__ import annotations

import email
import hashlib
import imaplib
import json
import mimetypes
import re
import smtplib
from email import policy
from email.message import EmailMessage
from email.utils import formatdate, getaddresses

from ..core.executor import BeforeEffectError, ReadbackError
from . import gmail as G

MAX_RECIPIENTS = 10
MAX_BODY, MAX_SUBJECT = G.MAX_BODY, G.MAX_SUBJECT
SPLIT_RE = re.compile(r"[,;，；、\s]+")


def addresses(v, what: str) -> list[str]:
    """Comma-separated addresses → deduped lowercase list; one that isn't an address = send nothing (⛔ never silently drop a recipient)."""
    out = []
    for a in (x for x in SPLIT_RE.split(str(v or "")) if x):
        if not G.ADDR_RE.fullmatch(a):
            raise BeforeEffectError(f"{what}里有一个不是邮箱地址:{a[:60]}")
        out.append(a.lower())
    return list(dict.fromkeys(out))


def _check(params: dict) -> dict:
    to = addresses(params.get("to"), "收件人")
    cc = [a for a in addresses(params.get("cc"), "抄送") if a not in to]
    if not to:
        raise BeforeEffectError("没有收件人")
    if len(to) + len(cc) > MAX_RECIPIENTS:
        raise BeforeEffectError(f"收件人加抄送最多 {MAX_RECIPIENTS} 个")
    body = str(params.get("body") or "").strip()
    if not body:
        raise BeforeEffectError("正文是空的")
    if len(body) > MAX_BODY:
        raise BeforeEffectError(f"正文超过 {MAX_BODY} 字")
    subject = str(params.get("subject") or "").strip()
    if not subject or re.search(r"[\r\n]", subject) or len(subject) > MAX_SUBJECT:
        raise BeforeEffectError(f"主题必须有、不能换行、不能超过 {MAX_SUBJECT} 字")
    irt = str(params.get("in_reply_to") or "").strip()
    if irt and not G.MSGID_RE.fullmatch(irt):
        raise BeforeEffectError("in_reply_to 不是 Message-ID(形如 <xxx@yyy>)")
    names = G.attachment_names(params.get("attachments"), G.FILE_ATT_RE)
    return {"to": to, "cc": cc, "body": body, "subject": subject, "irt": irt, "names": names}


def file_names(names: list[str]) -> list[str]:
    """Name of an attachment in the mail / on the card: the original file name if any, images photo-N, others attachment-N."""
    out = []
    for i, name in enumerate(names, 1):
        ext = name.rsplit(".", 1)[1]
        out.append(G.original_name(name) or f"{'photo' if ext in G.ATT_SUBTYPE else 'attachment'}-{i}.{ext}")
    return out


def _mime(name: str) -> tuple[str, str]:
    ext = name.rsplit(".", 1)[1]
    if ext in G.ATT_SUBTYPE:
        return "image", G.ATT_SUBTYPE[ext]
    kind = mimetypes.guess_type(f"x.{ext}")[0] or "application/octet-stream"
    main, sub = kind.split("/", 1)
    # text / message types are carried byte for byte (⛔ rewritten newlines would break the sha256 readback)
    return ("application", "octet-stream") if main in ("text", "message", "multipart") else (main, sub)


def build_message(p: dict, *, orig: dict | None, msgid: str, files: list[tuple[str, bytes]]) -> EmailMessage:
    m = EmailMessage(policy=policy.SMTP.clone(max_line_length=998))   # folding a long Message-ID at 78 turns it into encoded words and breaks threading
    m["From"] = G.USER
    m["To"] = ", ".join(p["to"])
    if p["cc"]:
        m["Cc"] = ", ".join(p["cc"])
    if orig and orig["message_id"]:
        irt = p.get("irt") or orig["message_id"]      # use the verified id: with comments in the original header the literal readback would fail
        m["In-Reply-To"] = irt
        m["References"] = " ".join(x for x in (orig["references"], irt) if x)
    m["Subject"] = p["subject"]
    m["Date"] = formatdate(localtime=True)
    m["Message-ID"] = msgid
    m.set_content(p["body"])
    for (name, data), shown in zip(files, file_names([n for n, _ in files])):
        main, sub = _mime(name)
        m.add_attachment(data, maintype=main, subtype=sub, filename=shown)
    return m


def send_mail(params: dict, ctx) -> dict:
    if ctx.actor != G.OWNER_ACTOR:
        raise BeforeEffectError("从 Alex 的邮箱发信只能由 Alex 确认后发(这次不是 Alex,没发)")
    p = _check(params)
    pw = G.load_password()
    msgid = G.message_id_for(ctx.request_id)
    c = G._imap(pw)
    try:
        try:
            orig = None
            already = G._find_msgid(c, G.SENT, msgid)          # check whether already sent first: ⛔ don't say unsent if the original was deleted later
            if p["irt"] and not already:
                uids = G._find_msgid(c, G.ALL, p["irt"])
                if not uids:
                    raise BeforeEffectError(f"没找到要接的原邮件 {p['irt']}")
                orig = G._headers(c, uids[-1])
        except (imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError) as e:
            raise BeforeEffectError(f"读原邮件 / Sent 失败:{type(e).__name__}") from None
    finally:
        G._logout(c)
    files = [] if already else G._load_attachments(p["names"])
    try:
        msg = build_message(p, orig=orig, msgid=msgid, files=files)
    except (ValueError, TypeError) as e:
        raise BeforeEffectError(f"拼邮件失败:{e}") from None
    out = {"to": p["to"], "cc": p["cc"], "subject": p["subject"], "message_id": msgid, "thread": bool(p["irt"]),
           **({"attachments": len(p["names"])} if p["names"] else {})}
    if already:                         # Sent's To / Cc are as written; who was refused is only in the record made then
        lost = _refused_of(msgid)
        return {**out, "already_sent": True, **({"refused": lost} if lost else {})}
    refused = _submit(msg, [*p["to"], *p["cc"]], pw)
    if refused:
        _note_refused(msgid, refused)
    return {**out, **({"refused": refused} if refused else {})}


def _refused_path(msgid: str):
    return G.attach_dir() / f"refused-{hashlib.sha256(msgid.encode()).hexdigest()[:24]}.json"


def _note_refused(msgid: str, refused: list[str]) -> None:
    """Some addresses refused: persist right after handing to SMTP (recognised on replay if the receipt is lost). If unwritable, only this receipt has it."""
    try:
        _refused_path(msgid).write_text(json.dumps(refused), encoding="utf-8")
    except OSError:
        pass


def _refused_of(msgid: str) -> list[str]:
    try:
        return list(json.loads(_refused_path(msgid).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return []


def _lines(text: str) -> str:
    """Compare bodies by paragraph: ignore only newline style, trailing spaces and leading / trailing blank lines."""
    return "\n".join(x.rstrip() for x in str(text or "").splitlines()).strip("\n")


def _submit(msg: EmailMessage, rcpts: list[str], pw: str) -> list[str]:
    """Hand to SMTP → refused addresses (partly refused = the rest was sent, ⛔ not "unsent"). All refused / cannot connect = not sent."""
    try:
        s = G.SMTP_FACTORY(G.SMTP_HOST, G.SMTP_PORT, timeout=60)
    except (OSError, smtplib.SMTPException) as e:
        raise BeforeEffectError(f"连不上 Gmail SMTP:{type(e).__name__}") from None
    try:
        try:
            s.login(G.USER, pw)
        except (smtplib.SMTPException, OSError) as e:
            raise BeforeEffectError(f"Gmail SMTP 登录失败:{type(e).__name__}") from None
        try:
            refused = s.send_message(msg, from_addr=G.USER, to_addrs=rcpts)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused) as e:
            raise BeforeEffectError(f"Gmail 拒收收件人 / 发件人:{type(e).__name__}") from None
        except smtplib.SMTPDataError as e:          # whole mail refused at DATA (disallowed attachment type …) = not sent
            raise BeforeEffectError(f"Gmail 拒收这封邮件(代码 {e.smtp_code},常见于不允许的附件类型)") from None
        return sorted(refused or ())
    finally:
        try:
            s.quit()
        except (smtplib.SMTPException, OSError):   # a failing quit after hand-over doesn't change the result
            pass


def _sent_copy(c, uid: int) -> dict:
    raw = G._full(c, uid)
    if not raw:
        raise ReadbackError("Sent 里那封正文没读到,稍后再核")
    m = email.message_from_bytes(raw, policy=policy.default)
    who = {k: sorted({a.lower() for _, a in getaddresses([str(m.get(k) or "")]) if a}) for k in ("To", "Cc")}
    atts = sorted(hashlib.sha256(part.get_payload(decode=True) or b"").hexdigest() for part in m.iter_attachments())
    body = m.get_body(preferencelist=("plain",))
    return {"to": who["To"], "cc": who["Cc"], "subject": " ".join(str(m.get("Subject") or "").split()), "digests": atts,
            "body": _lines(body.get_content() if body else ""),
            "irt": str(m.get("In-Reply-To") or "").strip()}


def verify_mail(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Read back Sent: subject, recipients, cc, attachments all match. Not in Sent yet / unreadable → ReadbackError, the executor backs off and rereads."""
    msgid = str(result.get("message_id") or "")
    if not G.MSGID_RE.fullmatch(msgid):
        return False, {"error": "结果里没有 Message-ID"}
    p = _check(params)
    c = G._imap(G.load_password())
    try:
        for i in range(G.READBACK_TRIES):
            uids = G._find_msgid(c, G.SENT, msgid)
            if uids:
                got = _sent_copy(c, uids[-1])
                want = sorted(G.digest_of(n) for n in p["names"])
                checks = {"subject_ok": got["subject"] == " ".join(p["subject"].split()),
                          "to_ok": got["to"] == sorted(p["to"]), "cc_ok": got["cc"] == sorted(p["cc"]),
                          "attachments_ok": got["digests"] == want,
                          "body_ok": got["body"] == _lines(p["body"]),
                          "thread_ok": (p["irt"] in G.MSGID_RE.findall(got["irt"])) if p["irt"] else not got["irt"]}
                seen = {"sent_uid": uids[-1], "message_id": msgid, "subject": got["subject"], "to": got["to"],
                        "cc": got["cc"], "attachments": len(got["digests"]), **checks}
                refused = result.get("refused") or _refused_of(msgid)
                if refused:
                    seen["refused"] = refused
                return all(checks.values()) and not refused, seen
            if i < G.READBACK_TRIES - 1:
                G.SLEEP(G.READBACK_WAIT)
        raise ReadbackError(f"Sent 里没读到 {msgid}(Gmail 落 Sent 可能还没到,稍后再读)")
    finally:
        G._logout(c)
