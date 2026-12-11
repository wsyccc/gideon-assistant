# -*- coding: utf-8 -*-
"""Read-only Hotmail mailbox: config validation / read-only IMAP wrapper / token refresh and failure kinds / inbox read
(newest first, Message-ID dedup, bodies only for unseen mail) / web-version link and excerpt / refresh-token write-back
(when due, re-read before write, read-back) / no alert when unauthorized / auth rejected 2 rounds -> one Elsa reminder /
IMAP login rejected 3 rounds -> deals.ops / sender filter / device-code authorization (real IMAP login before storing) /
no secret leaks / wiring into run and peek. Microsoft endpoints, IMAP, secret store and push are all fakes (network
sealed); mail content is invented. Chinese subjects / bodies are test data for the Chinese user-facing push."""
from __future__ import annotations

import hashlib
import imaplib
import importlib.util
import json
from email.message import EmailMessage
from pathlib import Path

import pytest

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("deals_watch_hm", HERE / "watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)
HM = W.HM

NOW = 1_800_000_000.0           # 2027-01-15
H = 3600
USER = "someone@hotmail.com"
RT = "fake.refresh.AAAA!1111*bbbb$$"
RT2 = "fake.refresh.CCCC!2222*dddd$$"
ACC = "fake-access-zzzz-9999"
DEV = "fake-device-code-qqqq-7777"


def mail(subject="RBC 开户送 $300", frm="RBC Royal Bank <offers@email.rbc.com>", mid="<m1@rbc.com>", text="开户存 $1000 满 90 天送 $300",
         html=None, date="Fri, 15 Jan 2027 10:00:00 +0000") -> bytes:
    m = EmailMessage()
    m["From"], m["Subject"], m["Date"] = frm, subject, date
    if mid:
        m["Message-ID"] = mid
    m.set_content(text)
    if html:
        m.add_alternative(html, subtype="html")
    return m.as_bytes()


class Imap:
    """Fake Outlook IMAP: msgs = {uid: raw mail}; records every command. gone = uids moved after SEARCH (FETCH returns OK
    with no data)."""

    def __init__(self, msgs=None, *, reject=False, sizes=None, gone=(), search_typ="OK", select_typ="OK", uidvalidity=77):
        self.msgs, self.reject, self.sizes, self.gone = dict(msgs or {}), reject, dict(sizes or {}), set(gone)
        self.search_typ, self.select_typ, self.uidvalidity = search_typ, select_typ, uidvalidity
        self.calls, self.auth = [], None

    def response(self, key):
        return key, [None if self.uidvalidity is None else str(self.uidvalidity).encode()]

    def authenticate(self, mech, cb):
        self.auth = (mech, cb(b""))
        if self.reject:
            raise imaplib.IMAP4.error("AUTHENTICATE failed.")
        return "OK", [b"done"]

    def select(self, box, readonly=False):
        self.calls.append(("select", box, readonly))
        return self.select_typ, [str(len(self.msgs)).encode()]

    def uid(self, cmd, *args):
        self.calls.append((cmd, *args))
        if cmd == "SEARCH":
            return self.search_typ, [" ".join(str(u) for u in sorted(self.msgs)).encode()]
        uid, what = int(args[0]), args[1]
        if uid in self.gone or uid not in self.msgs:
            return "OK", [None]
        raw = self.msgs[uid]
        if "HEADER.FIELDS" in what:
            hdr = raw.split(b"\n\n", 1)[0] + b"\n\n"
            size = self.sizes.get(uid, len(raw))
            sz = "" if size is None else f"RFC822.SIZE {size} "            # None = server reported no size
            return "OK", [(f"{uid} (UID {uid} {sz}BODY[HEADER.FIELDS {HM.HDRS}] {{{len(hdr)}}}".encode(), hdr), b")"]
        part = __import__("re").fullmatch(r"\(BODY\.PEEK\[\]<0\.(\d+)>\)", what)   # partial fetch: server returns only the first N bytes
        if part:
            raw = raw[:int(part.group(1))]
        return "OK", [(f"{uid} (UID {uid} BODY[] {{{len(raw)}}}".encode(), raw), b")"]

    def logout(self):
        self.calls.append(("logout",))
        return "BYE", []

    def fetched_bodies(self):
        return [c[1] for c in self.calls if c[0] == "FETCH" and c[2].startswith("(BODY.PEEK[]")]


class Post:
    """Fake Microsoft login endpoint: returns (status, JSON) in order; the last one repeats."""

    def __init__(self, *resps):
        self.resps, self.calls = list(resps), []

    def __call__(self, url, form):
        self.calls.append((url, dict(form)))
        r = self.resps.pop(0) if len(self.resps) > 1 else self.resps[0]
        if isinstance(r, Exception):
            raise r
        return r


OK_TOKEN = (200, {"access_token": ACC, "refresh_token": RT2, "expires_in": 3600})


class Secrets:
    def __init__(self, value=RT, *, has_error=None, put_error=None, put_ret=None):
        self.value, self.has_error, self.put_error, self.put_ret, self.puts = value, has_error, put_error, put_ret, []

    def has(self, name):
        if self.has_error:
            raise self.has_error
        return self.value is not None

    def get(self, name):
        return self.value

    def put(self, name, value):
        self.puts.append((name, value))
        if self.put_error:
            raise self.put_error
        self.value = value
        return self.put_ret if self.put_ret is not None else hashlib.sha256(value.encode()).hexdigest()


def client(imap, post=None, secrets=None):
    s = secrets or Secrets()
    return HM.Client(user=USER, has=s.has, get=s.get, put=s.put, post=post or Post(OK_TOKEN), imap=lambda: imap,
                     clock=lambda: NOW)


class Pusher:
    def __init__(self, status="succeeded"):
        self.status, self.calls = status, []

    def __call__(self, title, body, rid, **kw):
        self.calls.append((title, body, rid))
        self.kw = getattr(self, "kw", []) + [kw]
        return self.status


def hsrc(senders=(), **kw):
    s = {"id": "hm", "title": "Hotmail 邮箱", "kind": "hotmail", "match": "all", "keywords": [], "enabled": True,
         "interval_min": 30, **W._hotmail_cfg("hm", {"user": USER, "senders": list(senders)})}
    s.update(kw)
    return s


def go(st, cl, *, push=None, alert=None, now=NOW, source=None, flt=None, logs=None):
    logs = [] if logs is None else logs
    return W.run_source(source or hsrc(), st, flt or {"keywords": [], "exclude": []}, now=now, fetch=None,
                        push=push or Pusher(), alert=alert or Pusher(), log=logs.append, mail=cl)


# ---------------------------------------------------------------- config

def _cfg(tmp_path, text):
    p = tmp_path / "deals.toml"
    p.write_text(text, encoding="utf-8")
    return W.load_config(p)


def test_config_validation(tmp_path):
    """Fails if: the address is not validated / a hand-written url is allowed / client_id unchecked / malformed senders
    accepted / senders without keywords rejected / default is not match-all."""
    good = f'[[source]]\nid = "hm"\nkind = "hotmail"\nuser = "{USER}"\n'
    s = _cfg(tmp_path, good)["sources"][0]
    assert s["match"] == "all" and s["secret"] == HM.TOKEN_NAME and s["client_id"] == HM.CLIENT_ID
    assert s["url"].startswith("imaps://outlook.office365.com:993/")
    only_senders = good + 'match = "keywords"\nsenders = ["RBC.com", "@email.td.com", "deals@x.ca"]\n'
    assert _cfg(tmp_path, only_senders)["sources"][0]["senders"] == ["rbc.com", "@email.td.com", "deals@x.ca"]
    for bad in (good.replace(USER, "not-an-address"), good + 'url = "https://x.example/"\n',
                good + 'client_id = "THUNDERBIRD"\n', good + 'senders = ["rbc com"]\n', good + 'secret = "Bad Name"\n',
                good + 'match = "keywords"\n'):
        with pytest.raises(W.ConfigError):
            _cfg(tmp_path, bad)


# ---------------------------------------------------------------- read-only wrapper

def test_readonly_shell_refuses_writes_and_marking_seen():
    """Fails if the wrapper allows STORE / COPY / MOVE / EXPUNGE, a mark-as-read FETCH (BODY[] / RFC822), or a non-readonly
    select."""
    im = Imap({1: mail()})
    ro = HM.ReadOnly(im)
    ro.select("INBOX")
    assert im.calls[-1] == ("select", "INBOX", True)
    for cmd in ("STORE", "COPY", "MOVE", "EXPUNGE", "APPEND"):
        with pytest.raises(HM.MailError):
            ro.uid(cmd, "1", "+FLAGS", "(\\Deleted)")
    for what in ("(BODY[])", "(RFC822)", "(BODY[TEXT])", "(BINARY[1])", "(UID BODY[HEADER])"):
        with pytest.raises(HM.MailError):
            ro.uid("FETCH", "1", what)
    assert ro.uid("FETCH", "1", "(BODY.PEEK[])")[0] == "OK"
    assert ro.uid("FETCH", "1", f"(RFC822.SIZE BODY.PEEK[HEADER.FIELDS {HM.HDRS}])")[0] == "OK"
    assert not any(hasattr(ro, n) for n in ("store", "copy", "expunge", "append", "create", "delete", "move"))
    assert not [c for c in im.calls if c[0] not in ("select", "FETCH")]


# ---------------------------------------------------------------- token refresh

def test_refresh_results_and_kinds():
    """Fails if: success misses the new refresh token / the same token counts as new; invalid_grant is not auth (no
    re-auth reminder); invalid_client is not client; 5xx is not http; 200 without a token is not format; the error message
    contains a token or Microsoft's full description."""
    assert HM.refresh(Post(OK_TOKEN), HM.CLIENT_ID, RT) == (ACC, RT2)
    assert HM.refresh(Post((200, {"access_token": ACC, "refresh_token": RT})), HM.CLIENT_ID, RT) == (ACC, "")
    p = Post(OK_TOKEN)
    HM.refresh(p, HM.CLIENT_ID, RT)
    assert p.calls[0][0] == HM.TOKEN_URL and p.calls[0][1]["grant_type"] == "refresh_token" and p.calls[0][1]["scope"] == HM.SCOPE
    cases = [((400, {"error": "invalid_grant", "error_description": "AADSTS70000: secret trace 123 " + RT}), "auth"),
             ((400, {"error": "interaction_required"}), "auth"),
             ((401, {"error": "invalid_client"}), "client"),
             ((503, {}), "http"),
             ((200, {"token_type": "Bearer"}), "format")]
    for resp, kind in cases:
        with pytest.raises(HM.MailError) as ei:
            HM.refresh(Post(resp), HM.CLIENT_ID, RT)
        assert ei.value.kind == kind and ei.value.sha == HM.token_sha(RT)
        assert RT not in str(ei.value) and "trace" not in str(ei.value)
    with pytest.raises(HM.MailError) as ei:
        HM.refresh(Post((400, {"error": "invalid_grant", "error_description": "AADSTS70000: x"})), HM.CLIENT_ID, RT)
    assert "AADSTS70000" in str(ei.value)


def test_http_post_only_microsoft_login(monkeypatch):
    """Fails if http_post sends to another host / plain http / a URL with a port (leaking the secret), or follows redirects."""
    import urllib.request as UR
    monkeypatch.setattr(UR, "build_opener", lambda *a: (_ for _ in ()).throw(AssertionError("must not connect")))
    for url in ("https://evil.example/token", "http://login.microsoftonline.com/x", "https://login.microsoftonline.com:444/x",
                "https://u:p@login.microsoftonline.com/x"):
        with pytest.raises(HM.MailError):
            HM.http_post(url, {"refresh_token": RT})
    with pytest.raises(HM.MailError):
        HM._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://evil.example/")


# ---------------------------------------------------------------- reading the inbox

def test_latest_newest_first_dedup_and_bodies_only_for_unknown():
    """Fails if: not newest first / exceeds limit / copies with the same Message-ID appear twice / bodies fetched for seen
    mail (slow, pointless) / a moved mail becomes an empty item / oversized mail bodies fetched / the XOAUTH2 string lacks the
    configured address and fresh access token / search is not the last 30 days."""
    msgs = {1: mail(mid="<old@x>", subject="旧"), 2: mail(mid="<seen@x>", subject="见过"), 3: mail(mid="<dup@x>", subject="副本旧"),
            4: mail(mid="<dup@x>", subject="副本新"), 5: mail(mid="<big@x>", subject="大"), 6: mail(mid="<gone@x>"),
            7: mail(mid="<new@x>", subject="新")}
    im = Imap(msgs, sizes={5: HM.BODY_MAX + 1}, gone={6})
    items = client(im).latest({"<seen@x>"}, limit=7)
    assert [it["title"] for it in items] == ["新", "大", "副本新", "见过", "旧"]
    assert im.fetched_bodies() == ["7", "4", "1"]
    assert len(client(Imap(msgs)).latest((), limit=2)) == 2        # limit caps the newest uids looked at, not the item count
    assert items[0]["excerpt"].startswith("开户存") and items[1]["excerpt"] == "" and items[3]["excerpt"] == ""
    assert im.auth == ("XOAUTH2", f"user={USER}\x01auth=Bearer {ACC}\x01\x01".encode())
    search = next(c for c in im.calls if c[0] == "SEARCH")
    assert search[2:] == ("SINCE", HM.since(NOW, HM.SINCE_DAYS)) and HM.since(NOW, 30) == "16-Dec-2026"
    assert im.calls[0] == ("select", "INBOX", True) and im.calls[-1] == ("logout",)
    assert len(client(Imap(msgs)).latest((), bodies=False)) == 6
    assert client(Imap({})).latest(()) == []


def test_item_view_link_excerpt_and_fallback_id():
    """Fails if: the web-version link is missed / the unsubscribe link is taken; the excerpt keeps zero-width filler, link
    notes or the "view in browser" line; without a Message-ID the id changes per round; encoded subjects are not decoded;
    the sender name is not in 【】."""
    html = ('<html><body><div style="display:none">限时‌͏‌‌ 优惠</div>'
            '<p><a href="https://click.rbc.com/view?id=9">View this email in your browser</a></p>'
            '<p>开户存 $1000 满 90 天送 $300 <a href="https://rbc.com/offer">立即申请</a></p>'
            '<a href="https://rbc.com/unsub">Unsubscribe</a></body></html>')
    raw = mail(subject="=?utf-8?b?" + __import__("base64").b64encode("RBC 送 $300".encode()).decode() + "?=", mid=None,
               text="Having trouble? View in browser\n开户存 $1000", html=html)
    h = HM.IM.parse_headers(raw.split(b"\n\n", 1)[0])
    mid = HM.msg_id(h)
    assert mid.startswith("h:") and mid == HM.msg_id(HM.IM.parse_headers(raw.split(b"\n\n", 1)[0]))
    it = HM.item(h, mid, raw)
    assert it["title"] == "RBC 送 $300" and it["categories"] == ["RBC Royal Bank"] and it["from_addr"] == "offers@email.rbc.com"
    assert it["link"] == "https://click.rbc.com/view?id=9"
    assert "‌" not in it["excerpt"] and "http" not in it["excerpt"] and "browser" not in it["excerpt"]
    assert "$300" in it["excerpt"] and len(it["excerpt"]) <= HM.EXCERPT_MAX
    plain = HM.item(h, mid, mail(html='<a href="https://rbc.com/unsub">退订</a>'))
    assert plain["link"] == "" and plain["nolink"]
    assert HM.item(h, mid, b"\xff\xfe garbage")["title"] == "RBC 送 $300"


def test_sender_hits():
    """Fails if: a domain misses subdomains / matches another domain (evilrbc.com) / full addresses compare as substrings."""
    assert HM.sender_hits("offers@email.rbc.com", ["rbc.com"]) == ["rbc.com"]
    assert HM.sender_hits("offers@rbc.com", ["@rbc.com", "offers@rbc.com"]) == ["@rbc.com", "offers@rbc.com"]
    assert HM.sender_hits("x@evilrbc.com", ["rbc.com"]) == []
    assert HM.sender_hits("xoffers@rbc.com", ["offers@rbc.com"]) == []
    assert HM.sender_hits("", ["rbc.com"]) == []


def test_login_and_connect_errors():
    """Fails if: IMAP login rejection is not login (no mailbox-settings alert) / connection failure is not http / secret store
    failure is not secret / missing secret is not unauthorized."""
    with pytest.raises(HM.MailError) as ei:
        client(Imap({}, reject=True)).latest(())
    assert ei.value.kind == "login" and ei.value.sha == HM.token_sha(RT)

    def boom():
        raise OSError("dns")
    s = Secrets()
    with pytest.raises(HM.MailError) as ei:
        HM.Client(user=USER, has=s.has, get=s.get, put=s.put, post=Post(OK_TOKEN), imap=boom).latest(())
    assert ei.value.kind == "http"
    with pytest.raises(HM.MailError) as ei:
        client(Imap({}), secrets=Secrets(has_error=RuntimeError("db down " + RT))).sha()
    assert ei.value.kind == "secret" and RT not in str(ei.value)
    with pytest.raises(HM.MailError) as ei:
        client(Imap({}), secrets=Secrets(None)).sha()
    assert ei.value.kind == "unauthorized"
    with pytest.raises(HM.MailError) as ei:
        client(Imap({}), secrets=Secrets("has space")).sha()
    assert ei.value.kind == "secret"
    with pytest.raises(HM.MailError) as ei:
        client(Imap({1: mail()}, search_typ="NO")).latest(())
    assert ei.value.kind == "http"


# ---------------------------------------------------------------- refresh-token write-back

def test_rotate_due_conditional_and_readback():
    """Fails if: the store is written every round / not written when due / a fresh re-authorization is overwritten / a failed
    write or read-back mismatch counts as success."""
    s = Secrets()
    cl = client(Imap({}), secrets=s)
    cl.latest(())
    res, rec = cl.rotate(None, NOW)                      # first time seeing this authorization: clock starts now, no write
    assert res == "" and rec == {"sha": HM.token_sha(RT), "at": NOW} and not s.puts
    assert cl.rotate(rec, NOW + HM.ROTATE_S - 1)[0] == "" and not s.puts
    res, rec2 = cl.rotate(rec, NOW + HM.ROTATE_S)
    assert res == "ok" and s.puts == [(HM.TOKEN_NAME, RT2)] and rec2 == {"sha": HM.token_sha(RT2), "at": NOW + HM.ROTATE_S}
    assert cl.rotate(rec2, NOW + 3 * HM.ROTATE_S)[0] == ""   # nothing new after the write

    s2 = Secrets()
    cl2 = client(Imap({}), secrets=s2)
    cl2.latest(())
    s2.value = "fake.reauthorized.EEEE!3333"           # the owner re-authorized meanwhile
    res, rec3 = cl2.rotate({"sha": HM.token_sha(RT), "at": NOW - HM.ROTATE_S}, NOW)
    assert res.startswith("skipped") and not s2.puts and rec3["sha"] == HM.token_sha("fake.reauthorized.EEEE!3333")

    for bad in (Secrets(put_error=RuntimeError("x " + RT2)), Secrets(put_ret="0" * 64)):
        cl3 = client(Imap({}), secrets=bad)
        cl3.latest(())
        res, rec4 = cl3.rotate({"sha": HM.token_sha(RT), "at": NOW - HM.ROTATE_S}, NOW)
        assert res.startswith("failed") and RT2 not in res and rec4["sha"] == HM.token_sha(RT)
    old = {"sha": HM.token_sha(RT), "at": float("nan")}
    assert client(Imap({})).rotate(old, NOW)[1]["at"] == NOW


# ---------------------------------------------------------------- wiring into run_source

def test_unauthorized_skips_quietly():
    """Fails if: not-yet-authorized counts as a failure (3 rounds would page deals.ops) / a push is recorded / the log does not
    say how to authorize."""
    st, push, alert, logs = {}, Pusher(), Pusher(), []
    for _ in range(4):
        assert go(st, client(Imap({1: mail()}), secrets=Secrets(None)), push=push, alert=alert, logs=logs) == 0
    assert not push.calls and not alert.calls and not st.get("fails") and "seen" not in st
    assert any("not authorized yet" in m and "auth" in m for m in logs)


def test_baseline_then_push_new_only():
    """Fails if: the first round pushes (would push the whole old inbox) / the first round fetches bodies / new mail is not
    pushed / the body fails the plain-language gate / no web link or sender / pushed mail is pushed again."""
    html = '<p><a href="https://click.rbc.com/v/1">View in browser</a></p><p>开户送 $300</p>'
    msgs = {1: mail(mid="<a@x>", subject="旧信")}
    st, push = {}, Pusher()
    im = Imap(msgs)
    assert go(st, client(im), push=push) == 0 and st["seen"] == ["<a@x>"] and not push.calls and not im.fetched_bodies()
    msgs[2] = mail(mid="<b@x>", subject="RBC 开户送 $300", html=html)
    im2 = Imap(msgs)
    assert go(st, client(im2), push=push) == 0
    assert im2.fetched_bodies() == ["2"] and len(push.calls) == 1
    title, body, rid = push.calls[0]
    assert "Hotmail 邮箱" in title and W.plain_problem(body) is None
    assert "[RBC 开户送 $300](https://click.rbc.com/v/1)" in body and "【RBC Royal Bank】" in body and "封新邮件" in body
    assert st["seen"][:2] == ["<b@x>", "<a@x>"] and rid.startswith("deals-hm-")
    assert go(st, client(Imap(msgs)), push=push) == 0 and len(push.calls) == 1


def test_failed_push_keeps_content_and_no_link_wording():
    """Fails if: a failed push is not retried / the pending entry stores the full text / the retry fetches the body again /
    the no-web-version wording says "no original post link"."""
    msgs = {1: mail(mid="<a@x>")}
    st = {}
    go(st, client(Imap(msgs)))
    msgs[2] = mail(mid="<b@x>", subject="TD 送 $500")
    assert go(st, client(Imap(msgs)), push=Pusher("failed")) == 1
    assert st["pending"][0]["item"]["id"] == "<b@x>" and "text" not in st["pending"][0]["item"]
    push, im = Pusher(), Imap(msgs)
    go(st, client(im), push=push)
    assert not im.fetched_bodies() and len(push.calls) == 1 and "TD 送 $500" in push.calls[0][1]
    assert "到 Hotmail 收件箱看原信" in push.calls[0][1] and "原帖" not in push.calls[0][1]
    assert "pending" not in st and "<b@x>" in st["seen"]


def test_sender_filter_and_keywords():
    """Fails if: with match=keywords a configured sender is not a hit / other senders are pushed / keywords ignore the body."""
    msgs = {1: mail(mid="<a@x>")}
    src = hsrc(senders=["rbc.com"], match="keywords")
    st = {}
    go(st, client(Imap(msgs)), source=src)
    msgs[2] = mail(mid="<b@x>", frm="RBC <offers@email.rbc.com>", subject="月报")
    msgs[3] = mail(mid="<c@x>", frm="Spam <x@spam.example>", subject="广告")
    msgs[4] = mail(mid="<d@x>", frm="Fido <x@fido.ca>", subject="账单", text="iPhone 优惠")
    push = Pusher()
    go(st, client(Imap(msgs)), source=src, push=push, flt={"keywords": ["iPhone"], "exclude": []})
    body = push.calls[0][1]
    assert "月报" in body and "账单" in body and "广告" not in body and "⭐(rbc.com)" in body and "⭐(iPhone)" in body
    assert {"<b@x>", "<c@x>", "<d@x>"} <= set(st["seen"])


def test_auth_refused_two_rounds_reminds_once():
    """Fails if: one rejection triggers a reminder / no reminder / a reminder every round for the same authorization / the
    reminder fails the plain-language gate / no re-auth instructions / "reminded" not cleared after a working re-auth."""
    refused = Post((400, {"error": "invalid_grant", "error_description": "AADSTS70008: expired"}))
    st, push, alert = {"seen": ["<a@x>"]}, Pusher(), Pusher()
    assert go(st, client(Imap({}), post=refused), push=push, alert=alert) == 1 and not push.calls
    go(st, client(Imap({}), post=refused), push=push, alert=alert)
    assert len(push.calls) == 1 and not alert.calls
    title, body, rid = push.calls[0]
    assert "授权失效" in title and W.plain_problem(body) is None and HM.AUTH_CMD in body and "AADSTS70008" in body
    assert st["dead_told"] == HM.token_sha(RT) and st["fails"] == 0
    for _ in range(3):
        go(st, client(Imap({}), post=refused), push=push, alert=alert)
    assert len(push.calls) == 1
    go(st, client(Imap({}), secrets=Secrets(RT2)), push=push, alert=alert)   # new authorization, working again
    assert "dead_told" not in st and "refused" not in st


def test_reminder_failed_retries_next_round():
    """Fails if a failed reminder push is recorded as reminded (the owner would never get it)."""
    refused = Post((400, {"error": "invalid_grant"}))
    st = {"seen": []}
    go(st, client(Imap({}), post=refused))
    go(st, client(Imap({}), post=refused), push=Pusher("failed"))
    assert "dead_told" not in st
    push = Pusher()
    go(st, client(Imap({}), post=refused), push=push)
    assert len(push.calls) == 1 and st["dead_told"] == HM.token_sha(RT)


def test_login_refused_and_client_rejected_go_to_ops_after_three():
    """Fails if an IMAP login rejection / app rejection alerts on the first round, does not alert after 3, or is worded as
    "cannot open"."""
    for kw in ({"imap": Imap({}, reject=True)}, {"imap": Imap({}), "post": Post((400, {"error": "invalid_client"}))}):
        st, alert = {"seen": []}, Pusher()
        for _ in range(3):
            go(st, client(kw["imap"], post=kw.get("post")), alert=alert)
        assert len(alert.calls) == 1 and "登录被拒" in alert.calls[0][0] and st["fails"] == 3


def test_secrets_never_leak_into_logs_pushes_or_state():
    """Fails if the refresh token / access token / device code shows up in logs, pushes, alerts or the state file."""
    logs, push, alert = [], Pusher(), Pusher()
    st = {}
    msgs = {1: mail(mid="<a@x>")}
    go(st, client(Imap(msgs)), logs=logs, push=push, alert=alert)
    msgs[2] = mail(mid="<b@x>")
    go(st, client(Imap(msgs)), logs=logs, push=push, alert=alert)
    for post in (Post((400, {"error": "invalid_grant", "error_description": RT})), Post(HM.MailError("cannot reach Microsoft login: OSError", "http"))):
        for _ in range(3):
            go(st, client(Imap({}), post=post), logs=logs, push=push, alert=alert)
    for _ in range(3):
        go(st, client(Imap({}, reject=True)), logs=logs, push=push, alert=alert)
    cl = client(Imap(msgs), post=Post((200, {"device_code": DEV, "user_code": "ABCD-EFGH",
                                              "verification_uri": "https://www.microsoft.com/link", "expires_in": 900}), OK_TOKEN))
    HM.authorize(cl, notify=lambda t, b, w: push(t, b, w), log=logs.append, sleep=lambda s: None, clock=lambda: NOW)
    blob = json.dumps([logs, push.calls, alert.calls, st], ensure_ascii=False)
    for secret in (RT, RT2, ACC, DEV):
        assert secret not in blob


# ---------------------------------------------------------------- device-code authorization

DEVCODE = (200, {"device_code": DEV, "user_code": "ABCD-EFGH", "verification_uri": "https://www.microsoft.com/link",
                 "expires_in": 900, "interval": 5})


def test_authorize_flow_stores_only_after_imap_login():
    """Fails if: stored before consent / stored without a real IMAP login first / the stored value is not the new refresh
    token / slow_down does not widen the interval / the code is not sent to the owner or fails the plain-language gate /
    completion is not reported."""
    post = Post(DEVCODE, (400, {"error": "authorization_pending"}), (400, {"error": "slow_down"}), OK_TOKEN)
    s, im, sent, naps = Secrets(None), Imap({1: mail(), 2: mail()}), [], []
    cl = HM.Client(user=USER, has=s.has, get=s.get, put=s.put, post=post, imap=lambda: im)
    rc = HM.authorize(cl, notify=lambda t, b, w: sent.append((t, b, w)) or "succeeded", log=lambda m: None,
                      sleep=naps.append, clock=lambda: NOW)
    assert rc == 0 and s.puts == [(HM.TOKEN_NAME, RT2)] and naps == [5, 5, 10]
    assert post.calls[0][0] == HM.DEVICE_URL and post.calls[0][1]["scope"] == HM.SCOPE
    assert post.calls[1][1] == {"grant_type": "urn:ietf:params:oauth:grant-type:device_code", "client_id": HM.CLIENT_ID,
                                "device_code": DEV}
    assert im.auth[1] == f"user={USER}\x01auth=Bearer {ACC}\x01\x01".encode() and ("select", "INBOX", True) in im.calls
    (t1, b1, w1), (t2, b2, w2) = sent
    assert w1 == "code" and "ABCD-EFGH" in b1 and "(https://www.microsoft.com/link)" in b1 and USER in b1
    assert w2 == "done" and "2 封" in b2
    assert W.plain_problem(b1) is None and W.plain_problem(b2) is None


@pytest.mark.parametrize("resps, imap, secrets, rc", [
    ((DEVCODE, (400, {"error": "authorization_declined"})), Imap({}), Secrets(None), 3),
    ((DEVCODE, (400, {"error": "expired_token"})), Imap({}), Secrets(None), 3),
    ((DEVCODE, (400, {"error": "invalid_client"})), Imap({}), Secrets(None), 1),
    ((DEVCODE, OK_TOKEN), Imap({}, reject=True), Secrets(None), 1),
    ((DEVCODE, OK_TOKEN), Imap({}, select_typ="NO"), Secrets(None), 1),
    ((DEVCODE, OK_TOKEN), Imap({}), Secrets(None, put_ret="0" * 64), 1),
    ((DEVCODE, OK_TOKEN), Imap({}), Secrets(None, put_error=RuntimeError("db")), 4),   # the write may have landed: outcome unknown, not reported as void
    (((200, {"user_code": "X"}),), Imap({}), Secrets(None), 1),
])
def test_authorize_failures_do_not_store_or_claim_success(resps, imap, secrets, rc):
    """Fails if declined / expired / app rejected / IMAP login fails / inbox cannot open / store read-back mismatches still
    returns 0 or sends "authorized"; or the token is stored although IMAP login failed."""
    sent = []
    cl = HM.Client(user=USER, has=secrets.has, get=secrets.get, put=secrets.put, post=Post(*resps), imap=lambda: imap)
    assert HM.authorize(cl, notify=lambda t, b, w: sent.append(w) or "succeeded", log=lambda m: None,
                        sleep=lambda s: None, clock=lambda: NOW) == rc
    assert "done" not in sent
    if rc == 3 or isinstance(imap, Imap) and imap.reject:
        assert not secrets.puts


def test_device_poll_expires_and_tolerates_brief_network_errors():
    """Fails if: polling does not stop at expiry / gives up after one network error / never gives up on persistent errors."""
    t = [NOW]

    def sleep(s):
        t[0] += s
    dev = {"device_code": DEV, "expires_in": 60, "interval": 5}
    with pytest.raises(HM.MailError) as ei:
        HM.device_poll(Post((400, {"error": "authorization_pending"})), HM.CLIENT_ID, dev, sleep=sleep, clock=lambda: t[0])
    assert ei.value.kind == "expired"
    net = HM.MailError("unreachable", "http")
    got = HM.device_poll(Post(net, net, OK_TOKEN), HM.CLIENT_ID, dev, sleep=lambda s: None, clock=lambda: NOW)
    assert got["refresh_token"] == RT2
    with pytest.raises(HM.MailError) as ei:
        HM.device_poll(Post(net), HM.CLIENT_ID, dev, sleep=lambda s: None, clock=lambda: NOW)
    assert ei.value.kind == "http"


def test_device_start_rejects_odd_links():
    """Fails if a non-Microsoft (or http) authorization link is sent to the owner."""
    for uri in ("https://evil.example/link", "http://www.microsoft.com/link", "https://microsoft.com.evil.example/x",
                "https://u@www.microsoft.com/link"):
        with pytest.raises(HM.MailError):
            HM.device_start(Post((200, {**DEVCODE[1], "verification_uri": uri})), HM.CLIENT_ID)
    d = HM.device_start(Post((200, {**DEVCODE[1], "expires_in": 10 ** 9, "interval": True})), HM.CLIENT_ID)
    assert d["expires_in"] == HM.POLL_MAX_S and d["interval"] == 5


def test_messages_pass_plain_gate():
    """Fails if the authorize / done / expired messages fail the outbound plain-language gate (would be rewritten by a model,
    possibly losing the link and code)."""
    dev = HM.device_start(Post(DEVCODE), HM.CLIENT_ID)
    for title, body in (HM.auth_msg(USER, dev), HM.done_msg(USER, None), HM.done_msg(USER, 12),
                        HM.dead_msg("Hotmail 邮箱", "Microsoft rejected this authorization (invalid_grant AADSTS70008)", rounds=2, user=USER)):
        assert W.plain_problem(body) is None, body
        assert len(title) <= 80


# ---------------------------------------------------------------- run / peek

def test_run_wires_mail_client_per_source(tmp_path):
    """Fails if run does not hand a mail client to kind=hotmail sources (the round would fail with "no mail client")."""
    cfg = _cfg(tmp_path, f'[[source]]\nid = "hm"\nkind = "hotmail"\nuser = "{USER}"\n')
    made = []

    def factory(src):
        made.append(src["id"])
        return client(Imap({1: mail()}))
    state = tmp_path / "state.json"
    assert W.run(cfg, state, now=NOW, fetch=None, push=Pusher(), alert=Pusher(), sleep=lambda s: None,
                 log=lambda m: None, mail=factory) == 0
    assert made == ["hm"] and json.loads(state.read_text())["hm"]["seen"] == ["<m1@rbc.com>"]


def test_peek_lists_without_writing_secret(tmp_path):
    """Fails if: peek writes the secret store / does not list mail and web links / does not explain how to authorize."""
    cfg = _cfg(tmp_path, f'[[source]]\nid = "hm"\nkind = "hotmail"\nuser = "{USER}"\n')
    s, logs = Secrets(), []
    html = '<a href="https://click.rbc.com/v/1">View online</a>'
    assert W.peek(cfg, "hm", log=logs.append, mail=lambda src: client(Imap({1: mail(html=html)}), secrets=s)) == 0
    out = "\n".join(logs)
    assert "RBC 开户送 $300" in out and "https://click.rbc.com/v/1" in out and "1 messages" in out and not s.puts
    logs.clear()
    assert W.peek(cfg, "hm", log=logs.append, mail=lambda src: client(Imap({}), secrets=Secrets(None))) == 1
    assert HM.AUTH_CMD in logs[-1]


# ---------------------------------------------------------------- review hardening, part 1

def test_imap_connection_verifies_certificate(monkeypatch):
    """Fails if the Outlook connection has no ssl_context (imaplib defaults to no certificate check, so an impostor gets the
    access token) or skips hostname verification."""
    got = {}

    def fake(host, port, *, ssl_context=None, timeout=None):
        got.update(host=host, port=port, ctx=ssl_context)
        return "conn"
    monkeypatch.setattr(HM.imaplib, "IMAP4_SSL", fake)
    assert HM.connect_imap() == "conn" and (got["host"], got["port"]) == (HM.HOST, HM.PORT)
    assert got["ctx"] is not None and got["ctx"].verify_mode == HM.ssl.CERT_REQUIRED and got["ctx"].check_hostname
    assert HM.Client(user=USER)._imap is HM.connect_imap


def test_real_secret_store_only_on_server(monkeypatch):
    """Fails if another host (--peek on a laptop) reads / writes the refresh token, or an unidentified host is allowed."""
    for hid in (lambda: "mac", lambda: (_ for _ in ()).throw(RuntimeError("unknown host"))):
        with pytest.raises(HM.MailError) as ei:
            HM._secretstore(host_id=hid)
        assert ei.value.kind == "secret" and HM.RUNS_ON in str(ei.value)
    # tests under services/ are outside the tests/conftest.py network seal: set the host id to mac so the default client is
    # refused here (never touches the real secret store)
    monkeypatch.setenv("GIDEON_HOST_ID", "mac")
    with pytest.raises(HM.MailError) as ei:
        HM.Client(user=USER).sha()
    assert ei.value.kind == "secret" and "only read / written on server" in str(ei.value)


def test_authorize_writes_secret_inside_watch_lock():
    """Fails if authorization writes the secret store without the deals-watch lock (a round's write-back could interleave and
    overwrite the fresh authorization)."""
    events = []
    s = Secrets(None)

    class Lock:
        def __enter__(self):
            events.append("lock")

        def __exit__(self, *a):
            events.append("unlock")
    orig = s.put
    s.put = lambda n, v: (events.append("put"), orig(n, v))[1]
    cl = HM.Client(user=USER, has=s.has, get=s.get, put=s.put, post=Post(DEVCODE, OK_TOKEN), imap=lambda: Imap({}))
    assert HM.authorize(cl, log=lambda m: None, sleep=lambda x: None, clock=lambda: NOW, lock=Lock) == 0
    assert events == ["lock", "put", "unlock"]


def test_authorize_stops_when_code_not_delivered():
    """Fails if the flow still waits 15 minutes after the code failed to send via Elsa."""
    post = Post(DEVCODE, OK_TOKEN)
    s = Secrets(None)
    cl = HM.Client(user=USER, has=s.has, get=s.get, put=s.put, post=post, imap=lambda: Imap({}))
    assert HM.authorize(cl, notify=lambda t, b, w: "failed", log=lambda m: None, sleep=lambda x: None, clock=lambda: NOW) == 1
    assert [c[0] for c in post.calls] == [HM.DEVICE_URL] and not s.puts


def test_non_ascii_message_id_does_not_abort_round():
    """Fails if a non-ASCII Message-ID makes imapfetch raise and abort the round (every round while it stays in the window)."""
    raw = (b"From: RBC <a@rbc.com>\nSubject: hi\nDate: Fri, 15 Jan 2027 10:00:00 +0000\n"
           b"Message-ID: <\xe4\xbd\xa0@x>\n\nbody\n")
    h = HM.headers(raw.split(b"\n\n")[0] + b"\n\n")
    assert h["message_id"] and h["from_addr"] == "a@rbc.com" and h["subject"] == "hi"
    items = client(Imap({1: raw, 2: mail(mid="<ok@x>")})).latest(())
    assert len(items) == 2 and items[1]["title"] == "hi"


def test_fallback_id_includes_size_and_sent_time_in_line():
    """Fails if two mails without Message-ID, same sender / date / subject but different sizes, share an id (one silently
    dropped); or the push line lacks the send time (two same-subject same-excerpt mails would be merged by the push
    service's 24h content dedup)."""
    h = {"from_addr": "a@x", "date": "d", "subject": "s"}
    assert HM.msg_id(h, 100) != HM.msg_id(h, 200) and HM.msg_id(h, 100) == HM.msg_id(dict(h), 100)
    a = HM.item(HM.headers(mail(date="Fri, 15 Jan 2027 10:00:00 +0000").split(b"\n\n")[0]), "<a>", None)
    b = HM.item(HM.headers(mail(date="Fri, 15 Jan 2027 18:30:00 +0000").split(b"\n\n")[0]), "<b>", None)
    la, lb = W.post_line(a, [], W._tail(a)), W.post_line(b, [], W._tail(b))
    from datetime import datetime, timezone
    want = [datetime(2027, 1, 15, hh, mm, tzinfo=timezone.utc).astimezone(W.TZ) for hh, mm in ((10, 0), (18, 30))]
    assert la != lb and f"({want[0].month}-{want[0].day} {want[0]:%H:%M})" in la   # family time zone (computed from tzdata, no hard-coded offset)
    assert f"({want[1].month}-{want[1].day} {want[1]:%H:%M})" in lb
    assert W._sent(None) == "" and W._sent(float("inf")) == "" and W._sent(True) == ""


def test_forwarded_attachment_mail_not_used_as_body():
    """Fails if the body / web link of an attached message (message/rfc822) is used for the outer mail."""
    inner = EmailMessage()
    inner["From"], inner["Subject"] = "Other <o@other.com>", "INNER"
    inner.set_content("INNERTEXT")
    inner.add_alternative('<a href="https://other.com/view">View in browser</a> INNERTEXT', subtype="html")
    outer = EmailMessage()
    outer["From"], outer["Subject"], outer["Message-ID"] = "RBC <a@rbc.com>", "外层", "<outer@x>"
    outer.set_content("外层正文 $300")
    outer.add_attachment(inner)
    text, link = HM.body(outer.as_bytes())
    assert "外层正文" in text and "INNERTEXT" not in text and link == ""


def test_keywords_and_exclude_see_full_subject_and_sender():
    """Fails if keywords / exclude words only see the truncated subject and sender (words past the cut are missed, so
    exclusions fail)."""
    long_subj = "限时" * 45 + " Rogers"
    msgs = {1: mail(mid="<a@x>")}
    st = {}
    go(st, client(Imap(msgs)))
    msgs[2] = mail(mid="<b@x>", subject=long_subj, text="x")
    msgs[3] = mail(mid="<c@x>", subject="限时" * 45 + " 广告", text="x")
    push = Pusher()
    go(st, client(Imap(msgs)), push=push, source=hsrc(match="keywords", keywords=["Rogers"]),
       flt={"keywords": [], "exclude": ["广告"]})
    assert len(push.calls) == 1 and "⭐(Rogers)" in push.calls[0][1] and push.calls[0][1].count("细节:") == 1
    assert "<c@x>" in st["seen"]


def test_gap_note_only_when_window_overflows():
    """Fails if, with a baseline from an empty inbox, >30 mails between rounds give no possible-gap note; or a non-full
    window (everything seen) still claims a gap."""
    st = {}
    go(st, client(Imap({})))
    assert st["seen"] == []
    msgs = {i: mail(mid=f"<m{i}@x>", subject=f"第 {i} 封") for i in range(1, 36)}
    push = Pusher()
    go(st, client(Imap(msgs)), push=push)
    assert "可能有漏" in push.calls[0][1]
    st2, push2 = {"seen": ["<old@x>"]}, Pusher()
    go(st2, client(Imap({i: msgs[i] for i in range(1, 4)})), push=push2)
    assert "可能有漏" not in push2.calls[0][1]


def test_dry_run_client_never_writes_back():
    """Fails if a dev-session dry-run (write_back=False) writes a new refresh token to the real store when due."""
    s = Secrets()
    cl = HM.Client(user=USER, has=s.has, get=s.get, put=s.put, post=Post(OK_TOKEN), imap=lambda: Imap({}), write_back=False)
    cl.latest(())
    assert cl.rotate({"sha": HM.token_sha(RT), "at": NOW - 10 * HM.ROTATE_S}, NOW)[0] == "" and not s.puts
    assert W._mail_client(hsrc()).write_back is False and W._mail_client(hsrc(), write_back=True).write_back is True


def test_unfinished_reminder_dropped_after_reauthorization():
    """Fails if an unrecorded expiry reminder from last round is re-sent after re-authorization (nagging about the old
    one); is not re-sent when the authorization is unchanged; or is dropped when the store is unreadable this round."""
    def inflight(sha):
        return {"remind_inflight": {"key": "dead_told", "sha": sha, "rid": "rid-1", "title": "t", "body": "b"}, "seen": []}
    st, push = inflight(HM.token_sha(RT)), Pusher()
    go(st, client(Imap({}), secrets=Secrets(RT2)), push=push)
    assert not push.calls and "remind_inflight" not in st
    st, push = inflight(HM.token_sha(RT)), Pusher()
    go(st, client(Imap({})), push=push)
    assert [c[2] for c in push.calls] == ["rid-1"] and "remind_inflight" not in st
    st, push = inflight(HM.token_sha(RT)), Pusher()
    go(st, client(Imap({}), secrets=Secrets(has_error=RuntimeError("db"))), push=push)
    assert not push.calls and st["remind_inflight"]["rid"] == "rid-1"


# ---------------------------------------------------------------- review hardening, part 2

def test_excerpt_regex_bounded_on_long_whitespace():
    """Fails if the link-note regex has \\s* on both ends (quadratic on long whitespace, one mail stalls the round) / the
    excerpt scans the whole body instead of the start."""
    import time as T
    t0 = T.monotonic()
    HM.LINK_NOTE_RE.sub(" ", " " * 200_000 + "x")
    assert T.monotonic() - t0 < 1.0
    assert "TAIL" not in HM.excerpt("开头" + " " * HM.EXCERPT_SCAN + "TAIL")


def test_mail_push_bypasses_content_dedupe_feeds_do_not():
    """Fails if mail pushes lack force (a second same-minute same-subject mail would be swallowed by the 24h content dedup
    yet marked seen)."""
    msgs = {1: mail(mid="<a@x>")}
    st = {}
    go(st, client(Imap(msgs)))
    msgs[2] = mail(mid="<b@x>")
    push = Pusher()
    go(st, client(Imap(msgs)), push=push)
    assert push.kw == [{"force": True}]


def test_view_link_host_must_be_plain():
    """Fails if a web link host with userinfo / markdown syntax is accepted (a sender could close the card link early and
    show something else)."""
    for href in ("https://a.com](https://evil.example", "https://user@a.com/v", "https://a.com)x/v", "https://[::1]/v",
                 "https://a.com:x/v", "javascript://a.com/v"):
        assert HM.view_link(f'<a href="{href}">View in browser</a>') == "", href
    assert HM.view_link('<a href="https://a.com:8443/v?x=1">View online</a>') == "https://a.com:8443/v?x=1"


def test_link_host_with_gate_words_dropped():
    """Fails if a web link whose host contains gate-blocked words (codex etc.) is kept (the whole body would fail the gate
    and be rewritten, losing links)."""
    html = '<a href="https://mail.codex-deals.example/v/1">View in browser</a>'
    msgs = {1: mail(mid="<a@x>")}
    st = {}
    go(st, client(Imap(msgs)))
    msgs[2] = mail(mid="<b@x>", html=html)
    push = Pusher()
    go(st, client(Imap(msgs)), push=push)
    body = push.calls[0][1]
    assert W.plain_problem(body) is None and "codex" not in body and "到 Hotmail 收件箱看原信" in body


def test_missing_message_id_uses_mailbox_slot():
    """Fails if two mails without Message-ID (same sender / date / subject / size, different bodies) share an id."""
    raw = mail(mid=None, text="正文甲")
    raw2 = mail(mid=None, text="正文乙")
    items = client(Imap({1: raw, 2: raw2})).latest(())
    assert [it["id"] for it in items] == ["u:77:2", "u:77:1"]
    assert HM.msg_id({"subject": "s"}, 10) .startswith("h:")


def test_baseline_floor_keeps_old_mail_from_resurfacing():
    """Fails if, with a baseline of the newest 30, deleting a few new mails lets older ones slide in and get pushed as new;
    mail arriving after the baseline must still be pushed."""
    msgs = {i: mail(mid=f"<m{i}@x>", subject=f"第 {i} 封") for i in range(1, 36)}
    st = {}
    go(st, client(Imap(msgs)))
    assert st["floor"] == {"v": 77, "uid": 35} and len(st["seen"]) == 30
    for i in range(31, 36):
        del msgs[i]
    push = Pusher()
    go(st, client(Imap(msgs)), push=push)
    assert not push.calls
    msgs[36] = mail(mid="<m36@x>", subject="第 36 封")
    go(st, client(Imap(msgs)), push=push)
    assert len(push.calls) == 1 and "第 36 封" in push.calls[0][1] and "第 5 封" not in push.calls[0][1]


def test_uidvalidity_change_rebaselines_without_pushing():
    """Fails if, after the server renumbers UIDs (UIDVALIDITY change), the old floor / seen set is used and old mail is
    pushed as new."""
    msgs = {1: mail(mid="<a@x>")}
    st = {}
    go(st, client(Imap(msgs)))
    msgs.update({2: mail(mid="<b@x>"), 3: mail(mid="<c@x>")})
    push, logs = Pusher(), []
    assert go(st, client(Imap(msgs, uidvalidity=78)), push=push, logs=logs) == 0
    assert not push.calls and st["floor"] == {"v": 78, "uid": 3}
    assert any("UIDVALIDITY" in m for m in logs)
    go(st, client(Imap(msgs, uidvalidity=78)), push=push)          # next round: old mail under the new numbering is below the floor, not pushed
    assert not push.calls


def test_body_read_is_capped_even_without_reported_size(monkeypatch):
    """Fails if, without RFC822.SIZE, the whole mail is loaded before the size check (cap does not bound the download); or
    an over-cap partial fetch is still parsed."""
    monkeypatch.setattr(HM, "BODY_MAX", 500)
    big = mail(mid="<big@x>", text="很长" * 1000)
    im = Imap({1: big}, sizes={1: None})
    items = client(im).latest(())
    fetch = [c for c in im.calls if c[0] == "FETCH" and c[2].startswith("(BODY.PEEK[]")]
    assert fetch[0][2] == "(BODY.PEEK[]<0.501>)" and items[0]["excerpt"] == ""


def test_keywords_see_long_body():
    """Fails if the body is truncated to 6000 chars before filtering (later keywords / exclusions missed)."""
    raw = mail(mid="<a@x>", text="填充 " * 5000 + " Rogers")
    it = client(Imap({1: raw})).latest(())[0]
    assert W.kw_hits(" ".join([it["title"], *it["categories"], it["text"]]), ["Rogers"]) == ["Rogers"]


# ---------------------------------------------------------------- store-only mode

def test_notify_false_never_pushes_new_or_old_pending_and_stores_new_mail(tmp_path):
    """Store-only marketing mailbox. Fails if: a notify = false source pushes new mail / pending pushes from before the
    config change are still pushed / new mail is not handed to cache (local store) / unpushed new mail is not marked seen
    (new again next round)."""
    msgs = {1: mail(mid="<a@x>", subject="旧信")}
    st, push, stored, logs = {}, Pusher(), [], []
    src = hsrc(notify=False)
    W.run_source(src, st, {"keywords": [], "exclude": []}, now=NOW, fetch=None, push=push, alert=Pusher(), log=logs.append,
                 mail=client(Imap(msgs)), cache=lambda s, items: stored.append([it["id"] for it in items]))
    assert not push.calls and stored == []                               # first round builds the baseline: no push, no store (bodies not read)
    st["pending"] = [{"item": {"id": "<old@x>", "title": "改登记前没推成的", "link": "", "categories": ["x"]}, "hits": [], "tries": 1}]
    msgs[2] = mail(mid="<b@x>", subject="Costco 本周特价")
    W.run_source(src, st, {"keywords": [], "exclude": []}, now=NOW + H, fetch=None, push=push, alert=Pusher(), log=logs.append,
                 mail=client(Imap(msgs)), cache=lambda s, items: stored.append([it["id"] for it in items]))
    assert not push.calls and stored == [["<b@x>"]]
    assert "<b@x>" in st["seen"] and "<old@x>" in st["seen"] and "pending" not in st and "inflight" not in st
    assert any("stored without pushing" in m for m in logs)
    W.run_source(src, st, {"keywords": [], "exclude": []}, now=NOW + 2 * H, fetch=None, push=push, alert=Pusher(),
                 log=logs.append, mail=client(Imap(msgs)), cache=lambda s, items: stored.append([it["id"] for it in items]))
    assert not push.calls and stored == [["<b@x>"]]                      # next round: no longer new


def test_notify_true_still_pushes_and_also_stores(tmp_path):
    """Fails if a default (notify = true) mail source stops pushing, or pushes without storing locally (missing from live
    search)."""
    msgs = {1: mail(mid="<a@x>", subject="旧信")}
    st, push, stored = {}, Pusher(), []
    go(st, client(Imap(msgs)), push=push)
    msgs[2] = mail(mid="<b@x>")
    W.run_source(hsrc(), st, {"keywords": [], "exclude": []}, now=NOW + H, fetch=None, push=push, alert=Pusher(),
                 log=lambda m: None, mail=client(Imap(msgs)), cache=lambda s, items: stored.append([it["id"] for it in items]))
    assert len(push.calls) == 1 and stored == [["<b@x>"]]


def test_real_config_hotmail_is_store_only_and_notify_validated(tmp_path):
    """Fails if a configured mailbox forwards marketing mail raw again (it must be store-only or model-judged) / notify as
    a string is accepted / notify = false on a non-mail source is accepted (no local store to go to, read and lost). The
    public config registers no mailbox, so the first check is vacuous there."""
    cfg = W.load_config()
    hm = [s for s in cfg["sources"] if s["kind"] == "hotmail"]
    assert all(s["notify"] is False or s["judge"] is True for s in hm)
    assert all(s["notify"] is True for s in cfg["sources"] if s["kind"] != "hotmail")
    with pytest.raises(W.ConfigError, match="notify"):
        _cfg(tmp_path, f'[[source]]\nid = "hm"\nkind = "hotmail"\nuser = "{USER}"\nnotify = "no"\n')
    with pytest.raises(W.ConfigError, match="notify"):
        _cfg(tmp_path, '[[source]]\nid = "f"\nurl = "https://f.example/x.rss"\nmatch = "all"\nnotify = false\n')
    assert _cfg(tmp_path, f'[[source]]\nid = "hm"\nkind = "hotmail"\nuser = "{USER}"\n')["sources"][0]["notify"] is True


def test_store_put_private_dedup_capped_and_rebuilt_for_other_user(tmp_path, monkeypatch):
    """Fails if: the store is readable by other local accounts (0644) / one mail stored twice / not newest-first capped at
    STORE_MAX / another mailbox's old store mixes in / a corrupt file makes storing raise (should rebuild) / a failed write
    leaves a temp file with mail bodies."""
    import os
    import stat
    monkeypatch.setattr(HM, "STORE_MAX", 3)
    p = HM.store_file(tmp_path, "hm")
    it = lambda i, t="x": {"id": f"<{i}@x>", "title": t, "categories": ["RBC"], "from_addr": "a@rbc.com", "text": "正文" * 5000,
                           "link": "https://click.rbc.com/v", "excerpt": "e", "published": "p", "sent_at": NOW}
    assert HM.store_put(p, USER, [it(1), it(2)], NOW) == 2 and stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert HM.store_put(p, USER, [it(3), it(1, "改了")], NOW + 1) == 3
    d = HM.store_load(p)
    assert [m["id"] for m in d["mails"]] == ["<3@x>", "<1@x>", "<2@x>"] and d["mails"][1]["title"] == "改了"
    assert len(d["mails"][0]["text"]) == HM.STORE_TEXT_MAX and d["user"] == USER
    assert HM.store_put(p, USER, [it(4)], NOW + 2) == 3 and [m["id"] for m in HM.store_load(p)["mails"]][0] == "<4@x>"
    assert HM.store_put(p, "other@hotmail.com", [it(9)], NOW + 3) == 1                  # other mailbox: old entries do not mix in
    p.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(HM.StoreError):
        HM.store_load(p)
    assert HM.store_put(p, USER, [it(5)], NOW + 4) == 1
    with pytest.raises(ValueError):
        HM.store_file(tmp_path, "../x")
    monkeypatch.setattr(HM.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        HM.store_put(p, USER, [it(6)], NOW + 5)
    assert [x.name for x in tmp_path.iterdir()] == [p.name]
    monkeypatch.undo()
    old_tmp = tmp_path / f".{p.name}.99999.tmp"                         # temp copy with bodies left by a killed run
    old_tmp.write_text("正文", encoding="utf-8")
    HM.store_put(p, USER, [it(7)], NOW + 6)
    assert not old_tmp.exists()


def test_local_store_writes_mail_store_for_hotmail_and_star_cache_for_zsxq(tmp_path, monkeypatch):
    """Fails if main's cache (_local_store) stores nothing for mail sources / stores in the wrong place / treats a mailbox
    as a zsxq group."""
    W._local_store(tmp_path, hsrc(), [{"id": "<z@x>", "title": "t", "categories": ["c"]}])
    assert [m["id"] for m in HM.store_load(HM.store_file(tmp_path, "hm"))["mails"]] == ["<z@x>"]
    got = []
    monkeypatch.setattr(W.ZS, "cache_put", lambda path, gid, items, now: got.append((path.name, gid)))
    W._local_store(tmp_path, {"id": "zs", "kind": "zsxq", "group_id": "123"}, [])
    assert got == [("zs" + W.ZS.CACHE_SUFFIX, "123")]


@pytest.mark.parametrize("notify", [False, True])
def test_store_failure_keeps_mail_content_in_state_until_stored_even_after_it_scrolls_out(notify):
    """When storing new mail fails: store-only mode would mark it seen and never store it; relying on a rescan loses it once
    it scrolls out of the newest 30; push mode would not re-store pushed mail either. Fails if: unstored mail is not kept
    with content in state (store_pending) / not stored next round (mail no longer in the window) / kept after it is
    stored / store-only mode pushes on store failure / body in state not truncated."""
    msgs = {1: mail(mid="<a@x>", subject="旧信")}
    st, push, stored, logs = {}, Pusher(), [], []
    src = hsrc(notify=notify)
    go(st, client(Imap(msgs)), push=push, source=src)
    msgs[2] = mail(mid="<b@x>", subject="新信", text="正文" * 5000)

    def broken(s, items):
        raise OSError("disk full")
    W.run_source(src, st, {"keywords": [], "exclude": []}, now=NOW + H, fetch=None, push=push, alert=Pusher(), log=logs.append,
                 mail=client(Imap(msgs)), cache=broken)
    assert len(push.calls) == (1 if notify else 0) and "<b@x>" in st["seen"]
    assert [t["id"] for t in st["store_pending"]] == ["<b@x>"] and len(st["store_pending"][0]["text"]) == HM.STORE_TEXT_MAX
    assert any("keeping content for next round" in m for m in logs)
    st = json.loads(json.dumps(st))                                      # round-trip through disk
    del msgs[2]                                                          # next round it is no longer in the inbox window
    W.run_source(src, st, {"keywords": [], "exclude": []}, now=NOW + 2 * H, fetch=None, push=push, alert=Pusher(),
                 log=logs.append, mail=client(Imap(msgs)), cache=lambda s, items: stored.append([it["id"] for it in items]))
    assert stored == [["<b@x>"]] and "store_pending" not in st and len(push.calls) == (1 if notify else 0)


def test_store_put_read_io_error_raises_instead_of_overwriting(tmp_path, monkeypatch):
    """A transient I/O error (permission / disk) on reading the old store must not be treated as corruption and rebuilt,
    overwriting the whole store with this batch. Fails if it writes although the read failed."""
    p = HM.store_file(tmp_path, "hm")
    it = {"id": "<1@x>", "title": "t", "categories": ["c"]}
    HM.store_put(p, USER, [it], NOW)
    before = p.read_bytes()
    real = HM.Path.read_text
    monkeypatch.setattr(HM.Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(PermissionError("nope"))
                        if self == p else real(self, *a, **k))
    with pytest.raises(HM.StoreError) as e:
        HM.store_put(p, USER, [{"id": "<2@x>", "title": "t2", "categories": ["c"]}], NOW + 1)
    assert e.value.io and p.read_bytes() == before


def test_config_rejects_hotmail_id_too_long_for_store_file(tmp_path):
    """Fails if config accepts a source id too long for the store filename (every new mail would fail to store)."""
    long_id = "h" + "m" * 120
    with pytest.raises(W.ConfigError, match="too long"):
        _cfg(tmp_path, f'[[source]]\nid = "{long_id}"\nkind = "hotmail"\nuser = "{USER}"\n')
    assert HM.store_id_ok("h") and not HM.store_id_ok(long_id) and not HM.store_id_ok("../x")


def test_peek_notify_false_says_nothing_will_be_pushed():
    """Fails if --peek marks store-only mail as "push" and counts it, unlike the real run."""
    logs = []
    assert W._peek_hotmail(hsrc(notify=False), {"filter": {"keywords": [], "exclude": []}}, client(Imap({1: mail()})),
                           log=logs.append) == 0
    assert "would push 0 (notify = false: store only" in logs[-1] and logs[0].startswith("store")
