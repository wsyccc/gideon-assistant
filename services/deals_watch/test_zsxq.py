# -*- coding: utf-8 -*-
"""zsxq read-only source: rich-text parsing / items / failure-code classification / read-only client that never leaks
the credential / rolling-renewal write-back / lifetime tracking / remind only after 2 consecutive rejected rounds (once
via Elsa, no reconnect for 24 h after delivery) / signature failures go to deals.ops / expiry reminders / wiring into
run_source and run. The zsxq API, secret store and pushes are all faked (network-sealed); post content is made up,
the response structure follows observed real responses.
Post fixtures and expected reminder / push text are Chinese by design (product I/O)."""
from __future__ import annotations

import email.message
import importlib.util
import json
from pathlib import Path

import pytest

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("deals_watch_zs", HERE / "watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)
ZS = W.ZS

NOW = 1_800_000_000.0
H = 3600
GID = "12345678901234"
TOK = "tokA-" + "a" * 32 + "_0001"
TOK2 = "tokB-" + "b" * 32 + "_0002"


def topic(tid, text="", *, gid=GID, name="楼主", comments=0, images=0, kind="talk", title=None):
    body = {"owner": {"user_id": 1, "name": name}, "text": text}
    if images:
        body["images"] = [{"image_id": i} for i in range(images)]
    t = {"topic_id": int(tid), "topic_uid": str(tid), "group": {"group_id": int(gid), "name": "测试星"}, "type": kind,
         ("question" if kind == "q&a" else "talk"): body, "comments_count": comments, "likes_count": 2,
         "create_time": "2026-11-22T12:04:59.946+0800"}
    if title is not None:
        t["title"] = title
    return t


def page(*topics) -> bytes:
    return json.dumps({"succeeded": True, "resp_data": {"topics": list(topics)}}, ensure_ascii=False).encode()


def fail(code) -> bytes:
    return json.dumps({"succeeded": False, "code": code, "info": "x"}).encode()


class Http:
    """Fake zsxq API: returns (status, [(header, value)…], body) in order; records each request's URL and headers."""

    def __init__(self, *resps):
        self.resps = list(resps)
        self.calls = []

    def __call__(self, url, headers):
        self.calls.append((url, dict(headers)))
        r = self.resps.pop(0) if len(self.resps) > 1 else self.resps[0]
        if isinstance(r, Exception):
            raise r
        status, hdrs, body = r
        m = email.message.Message()
        for k, v in hdrs:
            m[k] = v
        return status, m, body


class Secrets:
    def __init__(self, value=TOK, put_error=None):
        self.value, self.put_error, self.puts = value, put_error, []

    def get(self, name):
        if isinstance(self.value, Exception):
            raise self.value
        return self.value

    def put(self, name, value):
        self.puts.append((name, value))
        if self.put_error:
            raise self.put_error
        self.value = value
        return "sha"


def client(http, secrets=None, now=NOW):
    s = secrets or Secrets()
    return ZS.Client(get=s.get, put=s.put, http=http, clock=lambda: now), s


def ok(*topics, expire=None, cookies=()):
    hdrs = ([("X-Expire-In", str(expire))] if expire is not None else []) + [("Set-Cookie", c) for c in cookies]
    return 200, hdrs, page(*topics)


class Pusher:
    def __init__(self, *results):
        self.results = list(results) or ["succeeded"]
        self.calls = []

    def __call__(self, title, body, rid):
        self.calls.append((title, body, rid))
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]


def zsrc(**kw):
    return {"id": "zs", "title": "知识星球 · 测试星", "kind": "zsxq", "url": ZS.topics_url(GID), "match": "all",
            "keywords": [], "enabled": True, "interval_min": 110, "group_id": GID, "secret": "deals-zsxq.token",
            "remind_days": 2, **kw}


def go(st, cl, *, push=None, alert=None, now=NOW, source=None, flt=None, save=lambda: None):
    push, alert = push or Pusher(), alert or Pusher()
    logs = []
    rc = W.run_source(source or zsrc(), st, flt or {"keywords": [], "exclude": []}, now=now, fetch=None,
                      push=push, alert=alert, log=logs.append, save=save, zsxq=cl)
    return rc, push, alert, logs


# ---------------------------------------------------------------- parsing

def test_render_text_decodes_rich_tags():
    """Fails if <e> tag rendering breaks (URL-encoded title, href-only links, HTML entities, collapsing blank lines)."""
    t = ('<e type="text_bold" title="%F0%9F%9A%A8%E3%80%90Chase%E3%80%91%E5%BC%80%E5%8D%A1" />\n'
         '去 <e type="web" href="https%3A%2F%2Fbank.example%2Fapply" title="" cache="" /> 申请,'
         '<e type="hashtag" hid="1" title="%23ITIN%23" /> <e type="mention" uid="2" title="%40member42" />\n\n\n'
         '奖励 &amp; 返现 &lt;5%&gt;')
    assert ZS.render_text(t) == "🚨【Chase】开卡\n去 https://bank.example/apply 申请,#ITIN# @member42\n\n奖励 & 返现 <5%>"


def test_item_title_excerpt_link():
    """Fails if item fields break (title = first body line, excerpt continues with links replaced, image count, topic URL, zsxq's own title when only images)."""
    it = ZS.item(topic("55500000000000001", "Wells Fargo 开户 bonus 到账\n13 号 ach 1000,今天就到了 https://x.example/a",
                       name="poster1", comments=3, images=2), GID)
    assert it["id"] == "55500000000000001" and it["title"] == "Wells Fargo 开户 bonus 到账"
    assert it["link"] == f"https://wx.zsxq.com/group/{GID}/topic/55500000000000001"
    assert it["excerpt"] == "13 号 ach 1000,今天就到了 〔链接〕 〔2 张图〕" and it["author"] == "poster1"
    assert it["comments"] == 3 and "ach 1000" in it["text"] and it["categories"] == []
    only_img = ZS.item(topic("123456", "", images=1, title="成功!Perks 可以追踪到I..."), GID)
    assert only_img["title"] == "成功!Perks 可以追踪到I..." and only_img["excerpt"] == "〔1 张图〕"
    long = ZS.item(topic("123457", "长" * 70 + "尾"), GID)
    assert len(long["title"]) == ZS.TITLE_MAX and long["title"].endswith("…") and long["excerpt"].endswith("尾")
    qa = ZS.item(topic("123458", "问:IHG 年费值不值", kind="q&a"), GID)
    assert qa["title"] == "问:IHG 年费值不值"


def test_item_rejects_foreign_or_bad_id():
    """Fails if topics from other groups or with missing / non-numeric ids get in."""
    assert ZS.item(topic("123456", "x", gid="99999999"), GID) is None
    bad = topic("123456", "x")
    bad["topic_uid"], bad["topic_id"] = "12ab", True
    assert ZS.item(bad, GID) is None
    assert ZS.item("not a dict", GID) is None


@pytest.mark.parametrize("body,kind", [
    (fail(401), "auth"), (fail(1005), "member"), (fail(1027), "member"), (fail(14210), "member"),
    (fail(1059), "sign"), (fail(500), "http"), (fail(True), "http"),
    (b"<html>blocked</html>", "format"), (b"[1, 2]", "format"),
    (json.dumps({"succeeded": True, "resp_data": {}}).encode(), "format"),
    (page(topic("123456", "x", gid="99999999")), "empty"),
])
def test_parse_failure_kinds(body, kind):
    """Fails if failure-code classification breaks (401 not treated as expired login, membership expiry reported as
    expired login asking the owner for a new credential, 1059 not treated as signature, HTML challenge page / changed structure not treated as an API change)."""
    with pytest.raises(ZS.ApiError) as e:
        ZS.parse(body, GID, "abc")
    assert e.value.kind == kind and e.value.sha == "abc"


def test_parse_empty_group_is_not_redesign():
    """Fails if an empty group (topics is an empty list) is alerted as an API change."""
    assert ZS.parse(page(), GID) == []


def test_parse_keeps_order_and_dedups():
    """Fails if API order (newest first) is shuffled or the same topic is counted twice."""
    items = ZS.parse(page(topic("333333", "c"), topic("111111", "a"), topic("333333", "c")), GID)
    assert [i["id"] for i in items] == ["333333", "111111"]


# ---------------------------------------------------------------- client

def test_client_sends_browser_headers_and_cookie():
    """Fails if request headers break (no login cookie, not browser-like, wrong Origin)."""
    http = Http(ok(topic("123456", "x"), expire=2535152))
    cl, _ = client(http)
    r = cl.get(ZS.topics_url(GID))
    url, hdrs = http.calls[0]
    assert url == f"https://api.zsxq.com/v2/groups/{GID}/topics?scope=all&count=20"
    assert hdrs["Cookie"] == f"zsxq_access_token={TOK}" and hdrs["Origin"] == "https://wx.zsxq.com"
    assert hdrs["User-Agent"].startswith("Mozilla/5.0") and "Gideon" not in hdrs["User-Agent"]
    assert r.expire_in == 2535152 and r.sha == ZS.token_sha(TOK) and r.new is None and cl.rotate(r) == ""
    assert TOK not in repr(r)


@pytest.mark.parametrize("raw,want", [("2535152", 2535152), ("abc", None), ("-5", None), ("99999999999", None), ("²", None),
                                      (str(400 * 86400), 400 * 86400)])
def test_expire_in_bounds(raw, want):
    """Fails if remaining-time parsing is loosened (absurd values overflow date maths and crash the run); date conversion survives bad values."""
    cl, _ = client(Http((200, [("X-Expire-In", raw)], page(topic("123456", "x")))))
    assert cl.get(ZS.topics_url(GID)).expire_in == want
    assert ZS.day(1e20, W.TZ) == "不知道哪天" and ZS.day(None, W.TZ) == "不知道哪天"


@pytest.mark.parametrize("url", [
    "https://evil.example/v2/groups/12345678901234/topics", "http://api.zsxq.com/v2/groups/12345678901234/topics",
    "https://api.zsxq.com/v2/topics/123/comments", "https://api.zsxq.com:8443/v2/groups/12345678901234/topics",
    "https://u:p@api.zsxq.com/v2/groups/12345678901234/topics",
])
def test_client_refuses_other_urls(url):
    """Fails if the read-only gate is loosened (other host / http / other endpoint / port / userinfo still sent with the login cookie)."""
    http = Http(ok(topic("123456", "x")))
    cl, _ = client(http)
    with pytest.raises(ZS.ApiError):
        cl.get(url)
    assert not http.calls


@pytest.mark.parametrize("status,kind", [(401, "auth"), (403, "http"), (502, "http")])
def test_client_http_status(status, kind):
    """Fails if HTTP 401 isn't treated as invalid login, or 403 (firewall) is treated as invalid login and bothers the owner."""
    cl, _ = client(Http((status, [], b"{}")))
    with pytest.raises(ZS.ApiError) as e:
        cl.get(ZS.topics_url(GID))
    assert e.value.kind == kind and e.value.sha == ZS.token_sha(TOK)


def test_client_never_leaks_token():
    """Fails if the credential reaches exception strings (secret store errors carrying the value, transport errors)."""
    cl, _ = client(Http(OSError(f"boom {TOK}")))
    with pytest.raises(ZS.ApiError) as e:
        cl.get(ZS.topics_url(GID))
    assert TOK not in str(e.value) and e.value.kind == "http"
    for bad in (RuntimeError(f"db said {TOK}"), "", "has space in it and is long enough"):
        cl, _ = client(Http(ok(topic("123456", "x"))), Secrets(bad))
        with pytest.raises(ZS.ApiError) as e:
            cl.get(ZS.topics_url(GID))
        assert e.value.kind == "secret" and TOK not in str(e.value)


def _rot(c, secrets=None):
    cl, s = client(Http(ok(topic("123456", "x"), cookies=[c])), secrets)
    return cl, s, cl.rotate(cl.get(ZS.topics_url(GID)))


def test_rotation_writes_back_only_valid_new_token():
    """Fails if rolling renewal breaks (not written back; a deletion / expired / identical / odd-character cookie written
    to the secret store; old credential lost on write failure; a credential the owner just replaced overwritten by a stale response)."""
    future = "Wed, 01 Jan 2031 00:00:00 GMT"
    cl, s, res = _rot(f"zsxq_access_token={TOK2}; Path=/; Domain=.zsxq.com")
    assert res == "ok" and s.puts == [("deals-zsxq.token", TOK2)] and cl.sha() == ZS.token_sha(TOK2)
    for c in (f"zsxq_access_token={TOK2}; Max-Age=0", f"zsxq_access_token={TOK2}; Expires=Thu, 01 Jan 1970 00:00:00 GMT",
              "zsxq_access_token=deleted", f"zsxq_access_token={TOK}; Expires={future}", "zsxq_access_token=a%2Fb%2Fcccccccccccccccccccc",
              f"other={TOK2}"):
        cl, s, res = _rot(c)
        assert res == "" and not s.puts, c
    cl, s, res = _rot(f"zsxq_access_token={TOK2}", Secrets(put_error=RuntimeError(f"x {TOK2}")))
    assert res == "failed:RuntimeError" and cl.sha() == ZS.token_sha(TOK) and TOK2 not in res
    tok3 = "tokC-" + "c" * 32 + "_0003"
    s = Secrets()
    cl, _ = client(Http(ok(topic("123456", "x"), cookies=[f"zsxq_access_token={TOK2}"])), s)
    r = cl.get(ZS.topics_url(GID))
    s.value = tok3                                       # owner replaced the credential while the request was in flight
    assert cl.rotate(r).startswith("skipped") and not s.puts and cl.sha() == ZS.token_sha(tok3)


def test_rotation_not_written_when_response_is_refusal():
    """Fails if a rejected HTTP 200 response (401 / signature failure) carrying Set-Cookie is written back (only write after a successful parse)."""
    st = {"seen": ["1"]}
    s = Secrets()
    for body in (fail(401), fail(1059)):
        cl, _ = client(Http((200, [("Set-Cookie", f"zsxq_access_token={TOK2}")], body)), s)
        go(st, cl)
    assert not s.puts


# ---------------------------------------------------------------- lifetime / invalidation / expiry

def test_life_records_and_survives_bad_state():
    """Fails if lifetime tracking breaks (first-success time overwritten, expiry not derived from X-Expire-In, bad state crashes the run, unbounded growth)."""
    st = {"tokens": {"zz": 1, "0123456789abcdef": {"first_ok": "x", "last_ok": True}}}
    ZS.note_ok(st, "aaaaaaaaaaaaaaaa", NOW, 100)
    ZS.note_ok(st, "aaaaaaaaaaaaaaaa", NOW + 50, None)
    e = ZS.life(st)["aaaaaaaaaaaaaaaa"]
    assert e == {"first_ok": NOW, "last_ok": NOW + 50, "expire_at": NOW + 100, "dead_at": None}
    assert "zz" not in st["tokens"] and ZS.life(st)["0123456789abcdef"]["first_ok"] is None
    for i in range(10):
        ZS.note_ok(st, f"{i:016x}", NOW + 100 + i, None)
    assert len(st["tokens"]) == ZS.LIFE_CAP and f"{9:016x}" in st["tokens"]


def test_skip_dead_and_expiring_windows():
    """Fails if dead-token skipping breaks (skips after a new credential, still skips after 24 h, skips without a delivered reminder) or the expiry window / once-only rule breaks."""
    st = {}
    ZS.note_dead(st, "a" * 16, NOW, "401", skip=False)
    assert ZS.skip_dead(st, "a" * 16, NOW + 1) is None and ZS.life(st)["a" * 16]["dead_at"] == NOW
    ZS.note_dead(st, "a" * 16, NOW, "401", skip=True)
    assert ZS.skip_dead(st, "a" * 16, NOW + 2 * H) == pytest.approx(22 * H)
    assert ZS.skip_dead(st, "b" * 16, NOW + 2 * H) is None
    assert ZS.skip_dead(st, "a" * 16, NOW + 24 * H) is None
    ZS.note_ok(st, "b" * 16, NOW, 3 * ZS.DAY_S)
    assert "dead" not in st
    assert ZS.expiring(st, "b" * 16, NOW, 2) is None
    assert ZS.expiring(st, "b" * 16, NOW + ZS.DAY_S + 1, 2) == pytest.approx(2 * ZS.DAY_S - 1)
    assert ZS.expiring(st, "b" * 16, NOW + ZS.DAY_S + 1, 0) is None
    st["expiring_told"] = "b" * 16
    assert ZS.expiring(st, "b" * 16, NOW + ZS.DAY_S + 1, 2) is None


def test_reminders_pass_plain_gate_as_is():
    """Fails if reminder text fails the push exit gate (would be rewritten by a model, losing the replacement command) or the steps lack the secret / cookie name."""
    e = {"first_ok": NOW - 29 * ZS.DAY_S, "last_ok": NOW, "expire_at": NOW + ZS.DAY_S}
    for title, body in (ZS.dead_msg("知识星球 · 美卡101", "code 401:未认证(登录过期或被登出)", e, rounds=2,
                                    secret="deals-zsxq.token", tz=W.TZ),
                        ZS.expiring_msg("知识星球 · 美卡101", 1.5 * ZS.DAY_S, e, secret="deals-zsxq.token", tz=W.TZ),
                        ZS.dead_msg("知识星球 · 美卡101", "HTTP 401", {}, rounds=3, secret="x.y", tz=W.TZ)):
        assert W.plain_problem(body) is None, body
        assert len(title) <= 80 and body.splitlines()[-1].startswith("细节:")
        last = body.splitlines()[-1]
        # the reminder only asks Alex to log in in friday's ego and say so; ⛔ no manual steps like F12 cookie copying / secret put / mktemp (red if they come back)
        assert "friday 的 ego" in last and "说一声" in last
        for bad in ("F12", "secret put", "mktemp", "zsxq_access_token", "cookie", "Cookie", "复制 "):
            assert bad not in body, bad
    for title, body in (ZS.member_msg("知识星球 · 美卡101", "code 1027:没有续期,内容过期", rounds=2),
                        ZS.sign_msg("知识星球 · 美卡101", "code 1059:X-Signature 校验失败", rounds=2, url=ZS.topics_url(GID))):
        assert W.plain_problem(body) is None, body
        assert len(title) <= 80 and "secret put" not in body                 # membership / signature issues: a new credential won't help
    assert "deals-zsxq.token" not in ZS.expiring_msg("x", 0, {}, secret="deals-zsxq.token", tz=W.TZ)[1]   # the system writes the secret name itself, Alex never touches it
    # days left are said as the nearest whole day: with remind_days = 2 it fires just under 2 days, floor would call 1.99 days "1 天" (red if back to floor)
    for left, said in ((1.99, "还有约 2 天到期"), (1.4, "还有约 1 天到期"), (1.0, "还有约 1 天到期"), (0.99, "还有不到 1 天到期")):
        assert said in ZS.expiring_msg("星", left * ZS.DAY_S, e, secret="s.t", tz=W.TZ)[0], left


# ---------------------------------------------------------------- replay of an expiry sequence
# the credential's expiry time (state tokens.expire_at, derived from X-Expire-In, every read points at the same moment) and the executor
# receipt time of the reminder round; read every 2 hours. REAL_LOGGED = the "N days left" values of those 35 rounds in watch.log, matching one by one.
REAL_EXPIRE_AT = 1797875374.5
REAL_REMIND_AT = 1797703846.0                    # 2026-12-19T18:10:46Z
REAL_LOGGED = ("2.9 2.8 2.7 2.7 2.6 2.5 2.4 2.3 2.2 2.2 2.1 2.0 1.9 1.8 1.7 1.7 1.6 1.5 1.4 1.3 1.2 1.2 1.1 1.0 "
               "0.9 0.8 0.7 0.7 0.6 0.5 0.4 0.3 0.2 0.2 0.1").split()
REAL_CROSS = 11                                  # first round at ≤ 2 days (logged as "2.0 天")


def test_replay_1219_expiring_reminds_exactly_once_then_new_token_gets_its_own():
    """That X-Expire-In sequence through the whole run_source: one reminder on the first round with ≤ 2 days left, none in the next 23 rounds, and the log says it was pushed
    (reading only the later part still shows it was sent); after a new credential, the old "reminded" mark does not block the new credential's own reminder.
    Red if: no reminder / early reminder / reminder every round / the old mark blocks the new credential / the text goes back to F12 steps."""
    st, secrets, push = {"seen": ["100001"]}, Secrets(), Pusher()

    def read(at, expire_at):
        cl = client(Http(ok(topic("100001", "x"), expire=int(expire_at - at))), secrets, now=at)[0]
        return go(st, cl, push=push, now=at)[3]

    sent_at, lines = [], []
    for k, logged in enumerate(REAL_LOGGED):
        before = len(push.calls)
        logs = read(REAL_REMIND_AT + (k - REAL_CROSS) * 2 * H, REAL_EXPIRE_AT)
        lines.append(next(m for m in logs if "login token has" in m))
        assert f"has {logged} days left" in lines[-1], k
        sent_at += [k] * (len(push.calls) - before)
    assert sent_at == [REAL_CROSS]
    title, body, rid = push.calls[0]
    assert "还有约 2 天到期(12月21日)" in title and "friday 的 ego" in body and "说一声" in body
    assert "F12" not in body and "secret put" not in body and "token-expiring" in rid
    told = "expiry reminder for this token already raised"
    assert not any(told in m for m in lines[:REAL_CROSS + 1]) and all(told in m for m in lines[REAL_CROSS + 1:])

    secrets.value = TOK2                         # Alex switched to a new one (30 days)
    new_expire = REAL_EXPIRE_AT + 30 * ZS.DAY_S
    logs = read(REAL_EXPIRE_AT - H, new_expire)
    assert len(push.calls) == 1 and not any(told in m for m in logs)
    read(new_expire - int(1.9 * ZS.DAY_S), new_expire)
    read(new_expire - int(1.8 * ZS.DAY_S), new_expire)
    assert len(push.calls) == 2 and push.calls[1][2] != rid and "token-expiring" in push.calls[1][2]


# ---------------------------------------------------------------- run_source wiring

def test_baseline_then_push_new_only():
    """Fails if the zsxq source breaks "first run only builds a baseline, then push only new", or the push lacks a clickable topic URL / poster / opening lines, or the body fails the gate."""
    st = {}
    cl, _ = client(Http(ok(topic("200002", "旧帖二"), topic("200001", "旧帖一"), expire=20 * ZS.DAY_S)))
    rc, push, _, _ = go(st, cl)
    assert rc == 0 and not push.calls and st["seen"] == ["200002", "200001"]
    cl, _ = client(Http(ok(topic("200003", "Amex 商白 NLL 300k\n需要登录后查看", name="member42"), topic("200002", "旧帖二"),
                           expire=20 * ZS.DAY_S)))
    rc, push, _, logs = go(st, cl, now=NOW + 2 * H)
    assert rc == 0 and len(push.calls) == 1
    title, body, rid = push.calls[0]
    assert "1 条新的" in title and rid.startswith("deals-zs-")
    assert f"[Amex 商白 NLL 300k](https://wx.zsxq.com/group/{GID}/topic/200003)(member42):需要登录后查看" in body
    assert W.plain_problem(body) is None
    assert any("20.0 days left" in m for m in logs)
    rc, push, _, _ = go(st, client(Http(ok(topic("200003", "Amex"), expire=20 * ZS.DAY_S)))[0], now=NOW + 4 * H)
    assert not push.calls


def test_keywords_match_in_body_text():
    """Fails if match=keywords only looks at titles (zsxq keywords are often in the body)."""
    st = {"seen": ["1"]}
    cl, _ = client(Http(ok(topic("300001", "今天的数据点\n申请 Chase Sapphire 秒批"), topic("300002", "别的事"))))
    rc, push, _, _ = go(st, cl, source=zsrc(match="keywords", keywords=["Sapphire"]))
    assert len(push.calls) == 1 and "今天的数据点" in push.calls[0][1] and "别的事" not in push.calls[0][1]


def test_auth_fail_two_rounds_reminds_once_then_backs_off():
    """Fails if the invalid-login reminder breaks (reminds on round 1, goes via the system bot instead of Elsa, reminds
    repeatedly for one credential, keeps hitting zsxq every 2 h after delivery, no recheck after 24 h, still skips after a new credential)."""
    st = {"seen": ["1"]}
    http = Http((200, [], fail(401)))
    rc, push, alert, _ = go(st, client(http)[0])
    assert rc == 1 and not push.calls and not alert.calls and st["refused"]["n"] == 1
    rc, push, alert, _ = go(st, client(http)[0], now=NOW + 2 * H)
    assert rc == 1 and len(push.calls) == 1 and not alert.calls
    title, body, rid = push.calls[0]
    assert "登录过期了" in title and "token-dead" in rid and "连续 2 次" in body
    assert st["dead"]["sha"] == ZS.token_sha(TOK) and st["dead_told"] == ZS.token_sha(TOK)
    n = len(http.calls)
    rc, push, alert, logs = go(st, client(http)[0], now=NOW + 4 * H)
    assert rc == 0 and len(http.calls) == n and not push.calls and any("skipping this round" in m for m in logs)
    rc, push, alert, _ = go(st, client(http)[0], now=NOW + 27 * H)                 # recheck once after 24 h: still rejected, no new reminder
    assert len(http.calls) == n + 1 and not push.calls and not alert.calls
    http2 = Http(ok(topic("400001", "新帖"), expire=30 * ZS.DAY_S))
    rc, push, _, _ = go(st, client(http2, Secrets(TOK2))[0], now=NOW + 28 * H)    # owner replaced the credential: read immediately
    assert rc == 0 and http2.calls and "dead" not in st and "refused" not in st
    assert ZS.life(st)[ZS.token_sha(TOK)]["dead_at"] == NOW + 2 * H and ZS.life(st)[ZS.token_sha(TOK2)]["first_ok"]


def test_auth_reminder_failed_retries_next_round():
    """Fails if a failed reminder push still marks the token dead and skips (never retried, owner never told) or the request_id isn't changed (executor replays the old failure)."""
    st = {"seen": ["1"]}
    http = Http((200, [], fail(401)))
    go(st, client(http)[0])
    _, push, _, _ = go(st, client(http)[0], now=NOW + 2 * H, push=Pusher("failed"))
    assert len(push.calls) == 1 and "dead" not in st and "dead_told" not in st
    _, push2, _, _ = go(st, client(http)[0], now=NOW + 4 * H)
    assert len(push2.calls) == 1 and push2.calls[0][2] != push.calls[0][2] and st["dead_told"]


class Exec:
    """Fake executor: the same request_id only replays the first result (no resend); sends = actually sent."""

    def __init__(self):
        self.seen, self.sends = {}, []

    def __call__(self, title, body, rid):
        if rid not in self.seen:
            self.sends.append((title, body, rid))
            self.seen[rid] = "succeeded"
        return self.seen[rid]


@pytest.mark.parametrize("reached", [True, False])
def test_reminder_crash_mid_push_resent_with_same_id(reached):
    """Exit after the reminder is persisted: fails if the next round re-pushes with a new request_id / changed text
    (executor already got it -> duplicate) or assumes delivery (executor never got it -> owner never told). Correct: re-push the same request_id and content; the executor decides replay vs send."""
    st = {"seen": ["1"]}
    http = Http((200, [], fail(401)))
    go(st, client(http)[0])
    ex, saved = Exec(), {}

    def crash(title, body, rid):
        if reached:
            ex(title, body, rid)                          # the executor already sent it, then the process was killed
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        go(st, client(http)[0], now=NOW + 2 * H, push=crash, save=lambda: saved.update(json.loads(json.dumps(st))))
    rid = saved["remind_inflight"]["rid"]
    go(saved, client(http)[0], now=NOW + 4 * H, push=ex)
    assert len(ex.sends) == 1 and ex.sends[0][2] == rid
    assert saved["dead_told"] == ZS.token_sha(TOK) and "remind_inflight" not in saved and saved["dead"]


def test_member_expired_reminds_once_without_backoff():
    """Fails if membership expiry breaks (asks the owner for a new login credential, reminds repeatedly, pauses 24 h like an expired login so renewal doesn't resume)."""
    st = {"seen": ["1"]}
    http = Http((200, [], fail(1027)))
    go(st, client(http)[0])
    _, push, alert, _ = go(st, client(http)[0], now=NOW + 2 * H)
    assert len(push.calls) == 1 and "会员" in push.calls[0][0] and "secret put" not in push.calls[0][1]
    assert "member" in push.calls[0][2] and "dead" not in st and not alert.calls
    n = len(http.calls)
    _, push, _, _ = go(st, client(http)[0], now=NOW + 4 * H)
    assert len(http.calls) == n + 1 and not push.calls                  # read as usual, no new reminder
    _, push, _, _ = go(st, client(Http(ok(topic("700001", "续费后的新帖"))))[0], now=NOW + 6 * H)
    assert len(push.calls) == 1 and "member_told" not in st              # resumed: a later expiry must remind again


def test_sign_failure_goes_to_ops_and_streaks_reset():
    """Fails if signature failures break (bother the owner via Elsa, alert on round 1, alert several times a day, alert
    not in three plain-language lines) or consecutive counts mix kinds / credentials (unreadable + rejected, or old credential rejected once + new once, adding up to 2)."""
    st = {"seen": ["1"]}
    sign = Http((200, [], fail(1059)))
    go(st, client(sign)[0])
    _, push, alert, _ = go(st, client(sign)[0], now=NOW + 2 * H)
    assert not push.calls and len(alert.calls) == 1 and "签名" in alert.calls[0][0]
    assert W.plain_problem(alert.calls[0][1]) is None
    _, push, alert, _ = go(st, client(sign)[0], now=NOW + 4 * H)
    assert not alert.calls                                              # no second alert the same day
    st2 = {"seen": ["1"]}
    go(st2, client(Http((200, [], fail(401))))[0])
    go(st2, client(Http((502, [], b"")))[0], now=NOW + 2 * H)
    _, push, alert, _ = go(st2, client(Http((200, [], fail(401))))[0], now=NOW + 4 * H)
    assert not push.calls and st2["refused"]["n"] == 1
    go(st2, client(Http((200, [], fail(1059))))[0], now=NOW + 6 * H)
    _, push, _, _ = go(st2, client(Http((200, [], fail(401))))[0], now=NOW + 8 * H)
    assert not push.calls and st2["refused"] == {"kind": "auth", "sha": ZS.token_sha(TOK), "n": 1}
    _, push, _, _ = go(st2, client(Http((200, [], fail(401))), Secrets(TOK2))[0], now=NOW + 10 * H)
    assert not push.calls and st2["refused"]["n"] == 1                   # new credential counts from 1


def test_empty_group_baselines_then_pushes_first_post():
    """Fails if an empty group is treated as an API change, or the first post is swallowed as the baseline."""
    st = {}
    rc, push, alert, _ = go(st, client(Http(ok()))[0])
    assert rc == 0 and st["seen"] == [] and not alert.calls
    rc, push, _, _ = go(st, client(Http(ok(topic("800001", "第一帖"))))[0], now=NOW + 2 * H)
    assert len(push.calls) == 1 and "第一帖" in push.calls[0][1]


def test_secret_missing_counts_as_fetch_failure():
    """Fails if a missing credential in the secret store breaks (not counted as failure, no alert, alerted as a site change)."""
    st = {"seen": ["1"]}
    alert = Pusher()
    for k in range(W.ALERT_AFTER):
        go(st, client(Http(ok()), Secrets(RuntimeError("down")))[0], now=NOW + k * 2 * H, alert=alert)
    assert len(alert.calls) == 1 and "取不到登录凭证" in alert.calls[0][0]
    st2 = {"seen": ["1"]}
    rc, _, _, _ = go(st2, None)
    assert rc == 1 and st2["fails"] == 1


def test_expiring_reminder_once_and_not_after_rotation():
    """Fails if expiry reminders break (no reminder, reminder every round, no retry after a failed push, reminding about the old credential right after replacement, reminding with remind_days=0)."""
    st = {"seen": ["100001"]}
    near = ok(topic("100001", "x"), expire=int(1.5 * ZS.DAY_S))
    _, push, _, _ = go(st, client(Http(near))[0], push=Pusher("failed"))
    assert len(push.calls) == 1 and "到期" in push.calls[0][0] and "expiring_told" not in st
    _, push, _, _ = go(st, client(Http(near))[0], now=NOW + 2 * H)
    assert len(push.calls) == 1 and "token-expiring" in push.calls[0][2] and st["expiring_told"]
    _, push, _, _ = go(st, client(Http(near))[0], now=NOW + 4 * H)
    assert not push.calls
    st = {"seen": ["100001"]}
    _, push, _, _ = go(st, client(Http(near))[0], source=zsrc(remind_days=0))
    assert not push.calls
    st = {"seen": ["100001"]}
    _, push, _, logs = go(st, client(Http(ok(topic("100001", "x"), expire=3600, cookies=[f"zsxq_access_token={TOK2}"])))[0])
    assert not push.calls and any("written back to the secret store" in m for m in logs)


# ---------------------------------------------------------------- registration / run / peek

def _cfg(tmp_path, text):
    p = tmp_path / "deals.toml"
    p.write_text(text, encoding="utf-8")
    return W.load_config(p)


def test_config_validation(tmp_path):
    """Fails if zsxq registration checks are loosened (missing group_id, hand-written url, invalid secret name, remind_days out of range) or the URL isn't built by code."""
    base = '[[source]]\nid = "z"\nkind = "zsxq"\n'
    cfg = _cfg(tmp_path, base + f'group_id = "{GID}"\n')
    s = cfg["sources"][0]
    assert s["url"] == ZS.topics_url(GID) and s["match"] == "all" and s["secret"] == "deals-zsxq.token"
    assert s["remind_days"] == 2
    for bad in (base, base + 'group_id = "abc"\n', base + f'group_id = "{GID}"\nurl = "https://api.zsxq.com/x"\n',
                base + f'group_id = "{GID}"\nsecret = "Bad Name"\n', base + f'group_id = "{GID}"\nremind_days = 30\n',
                base + f'group_id = "{GID}"\nremind_days = true\n'):
        with pytest.raises(W.ConfigError):
            _cfg(tmp_path, bad)


def test_run_wires_client_per_source(tmp_path):
    """Fails if run doesn't give the zsxq client to zsxq sources (or gives it to RSS sources), or a zsxq source goes through fetch."""
    cfg = _cfg(tmp_path, f'[[source]]\nid = "z"\nkind = "zsxq"\ngroup_id = "{GID}"\n')
    made = []

    def factory(s):
        made.append(s["id"])
        return client(Http(ok(topic("500001", "x"))))[0]

    def no_fetch(u, ua):
        raise AssertionError("zsxq source must not use RSS fetch")
    path = tmp_path / "state.json"
    rc = W.run(cfg, path, now=NOW, fetch=no_fetch, push=Pusher(), alert=Pusher(), log=lambda *_: None, zsxq=factory)
    assert rc == 0 and made == ["z"] and json.loads(path.read_text())["z"]["seen"] == ["500001"]


def test_peek_shows_items_and_days_left(tmp_path):
    """Fails if peek breaks (doesn't show topics / days left, or reads / writes state)."""
    cfg = _cfg(tmp_path, f'[[source]]\nid = "z"\nkind = "zsxq"\ngroup_id = "{GID}"\n')
    logs = []
    rc = W.peek(cfg, "z", log=logs.append,
                zsxq=lambda s: client(Http(ok(topic("600001", "标题行\n正文"), expire=10 * ZS.DAY_S)))[0])
    assert rc == 0 and any("标题行" in m and "/topic/600001" in m for m in logs)
    assert "10.0 days left" in logs[-1] and not (tmp_path / "state.json").exists()
    logs.clear()
    assert W.peek(cfg, "z", log=logs.append, zsxq=lambda s: client(Http((200, [], fail(401))))[0]) == 1
    assert "auth" in logs[-1]


# ---------------------------------------------------------------- regressions: bad characters, rotation, counters

def test_bad_chars_stripped_before_push_and_terminal():
    """Fails if lone surrogates (crash UTF-8 encoding of the push, losing the whole batch) / control chars (terminal escapes printed by --peek) reach items verbatim."""
    raw = json.dumps({"succeeded": True, "resp_data": {"topics": [
        topic("900001", "坏字\ud800符\x1b[31m红\x07\n正文\x00", name="名\udfff字\x1b]0;x")]}})
    it = ZS.parse(raw.encode(), GID)[0]
    for v in (it["title"], it["excerpt"], it["author"], it["text"]):
        v.encode("utf-8")
        assert "\x1b" not in v and "\x07" not in v and "\x00" not in v
    assert it["title"] == "坏字符[31m红" and it["author"] == "名字]0;x"


def test_rotation_kept_when_accepted_but_unparseable():
    """Fails if the new credential returned by zsxq is dropped when the API accepted the request (succeeded) but the topic shape is unrecognised (the old one may already be void)."""
    s = Secrets()
    cl, _ = client(Http((200, [("Set-Cookie", f"zsxq_access_token={TOK2}")], page(topic("123456", "x", gid="99999999")))), s)
    rc, _, _, _ = go({"seen": ["1"]}, cl)
    assert rc == 1 and s.puts == [("deals-zsxq.token", TOK2)]


def test_refused_rounds_break_fetch_failure_streak():
    """Fails if a rejected round doesn't reset the "consecutive fetch failures" counter (unreadable / rejected / unreadable / rejected / unreadable alerted as 3 consecutive unreadable rounds)."""
    st, alert = {"seen": ["1"]}, Pusher()
    for k, resp in enumerate([(502, [], b""), (200, [], fail(1059)), (502, [], b""), (200, [], fail(1027)), (502, [], b"")]):
        go(st, client(Http(resp))[0], now=NOW + k * 2 * H, alert=alert)
    assert not alert.calls and st["fails"] == 1


def test_keywords_see_full_text_and_pending_drops_it():
    """Fails if watched keywords are only searched in the truncated body (missing words at the end of long posts) or the pending queue stores full text (state grows with long posts)."""
    st = {"seen": ["1"]}
    long = "开头一行\n" + "铺垫" * 5000 + " Sapphire"
    cl, _ = client(Http(ok(topic("910001", long))))
    _, push, _, _ = go(st, cl, push=Pusher("failed"), source=zsrc(match="keywords", keywords=["Sapphire"]))
    assert len(push.calls) == 1 and st["pending"] and "text" not in st["pending"][0]["item"]


def test_reminder_request_ids_never_collide_across_state_copies():
    """Fails if the reminder request_id is just a counter (a dev dry-run on a copy of production state would collide with
    the production id -> the executor replays the dry-run's failure and the real reminder is never sent)."""
    rids = []
    for _ in range(2):
        st = {"seen": ["1"], "pushes": 7, "refused": {"kind": "auth", "sha": ZS.token_sha(TOK), "n": 1}}
        _, push, _, _ = go(st, client(Http((200, [], fail(401))))[0])
        rids.append(push.calls[0][2])
    assert rids[0] != rids[1] and all(r.startswith("deals-zs-token-dead-") for r in rids)


# ---------------------------------------------------------------- request signing (added after observed 1059 rejections)

def test_requests_carry_web_client_signature():
    """Fails if signature headers break (algorithm / concatenation differs from the web client, timestamp not current,
    wrong request-id format, identical every time, device id changing every time). Expected value computed
    independently from the web client algorithm: SHA1(full URL + " " + unix seconds + " " + X-Request-Id)."""
    import hashlib
    nonces = iter(["0123456789abcdef" * 2, "fedcba9876543210" * 2])
    s = Secrets()
    http = Http(ok(topic("123456", "x")))
    cl = ZS.Client(get=s.get, put=s.put, http=http, clock=lambda: 1795341391.7, nonce=lambda: next(nonces))
    cl.get(ZS.topics_url(GID))
    h = http.calls[0][1]
    rid = "012345678-9abc-def0-1234-56789abcdef"
    assert h["X-Request-Id"] == rid and h["X-Timestamp"] == "1795341391" and h["X-Version"] == "2.99.0"
    want = hashlib.sha1(f"{ZS.topics_url(GID)} 1795341391 {rid}".encode()).hexdigest()
    assert h["X-Signature"] == want
    assert ZS.sign_headers("https://a/b?x='1'", ts=1, rid="r", aduid="d")["X-Signature"] == \
        hashlib.sha1("https://a/b?x=%271%27 1 r".encode()).hexdigest()
    cl.get(ZS.topics_url(GID))
    h2 = http.calls[1][1]
    assert h2["X-Request-Id"] != rid and h2["X-Aduid"] == h["X-Aduid"] and len(h["X-Aduid"]) == 36
    assert TOK not in h["X-Aduid"] and TOK not in h["X-Signature"]


# ---------------------------------------------------------------- local topic cache (live deals search looks here instead of hitting zsxq per question)

def test_cache_put_merges_dedups_keeps_newest_and_rebuilds_bad(tmp_path, monkeypatch):
    """Fails if the cache breaks (two copies of one id / newly read reply counts don't replace old ones / not keeping
    the newest by publish time / no trimming over the cap / broken file or another group's file not rebuilt / non-atomic write)."""
    p = ZS.cache_file(tmp_path, "zsxq-meika101")
    assert p.name == "zsxq-meika101.topics.json" and ZS.cache_load(p) is None
    with pytest.raises(ValueError):
        ZS.cache_file(tmp_path, "../etc")
    a = ZS.parse(page(topic("300001", "CSR stubhub 玩法\n正文一", comments=1), topic("300002", "别的")), GID)
    assert ZS.cache_put(p, GID, a, NOW) == 2
    b = ZS.parse(page(topic("300001", "CSR stubhub 玩法\n正文一", comments=9)), GID)
    assert ZS.cache_put(p, GID, b, NOW + H) == 2
    d = ZS.cache_load(p)
    assert d["group_id"] == GID and [t["id"] for t in d["topics"]].count("300001") == 1
    assert next(t for t in d["topics"] if t["id"] == "300001")["comments"] == 9 and "正文一" in d["topics"][0]["text"]
    assert not list(tmp_path.glob(".*.tmp"))
    monkeypatch.setattr(ZS, "CACHE_MAX", 2)
    newer = dict(topic("300003", "最新的"), create_time="2026-11-23T08:00:00.000+0800")
    older = dict(topic("300004", "最老的"), create_time="2026-01-01T08:00:00.000+0800")
    ZS.cache_put(p, GID, ZS.parse(page(newer, older), GID), NOW + 2 * H)
    assert [t["id"] for t in ZS.cache_load(p)["topics"]][0] == "300003" and len(ZS.cache_load(p)["topics"]) == 2
    assert "300004" not in [t["id"] for t in ZS.cache_load(p)["topics"]]
    p.write_text("{坏的", encoding="utf-8")
    with pytest.raises(ZS.CacheError):
        ZS.cache_load(p)
    assert ZS.cache_put(p, GID, a, NOW) == 2                                # broken file: rebuilt from this page
    assert ZS.cache_put(p, "99999999", ZS.parse(page(topic("400001", "x", gid="99999999")), "99999999"), NOW) == 1


def test_run_stores_star_page_locally_and_cache_failure_never_blocks_push():
    """Fails if run_source doesn't cache a page it read (live search couldn't find zsxq posts) / caches on failure (an empty page overwriting it) / a cache error delays the push."""
    got = []
    st = {"seen": ["1"]}
    cl, _ = client(Http(ok(topic("700001", "新帖 stubhub"))))
    push = Pusher()
    rc = W.run_source(zsrc(), st, {"keywords": [], "exclude": []}, now=NOW, fetch=None, push=push, alert=Pusher(),
                      log=lambda *_: None, zsxq=cl, cache=lambda s, items: got.append((s["id"], [i["id"] for i in items])))
    assert rc == 0 and got == [(zsrc()["id"], ["700001"])] and len(push.calls) == 1

    def boom(s, items):
        raise OSError("disk full")
    logs, push2 = [], Pusher()
    cl, _ = client(Http(ok(topic("700002", "又一帖"))))
    rc = W.run_source(zsrc(), {"seen": ["1"]}, {"keywords": [], "exclude": []}, now=NOW, fetch=None, push=push2, alert=Pusher(),
                      log=logs.append, zsxq=cl, cache=boom)
    assert rc == 0 and len(push2.calls) == 1 and any("not stored locally" in m for m in logs)
    got.clear()
    cl, _ = client(Http((200, [], fail(401))))
    W.run_source(zsrc(), {"seen": ["1"]}, {"keywords": [], "exclude": []}, now=NOW, fetch=None, push=Pusher(), alert=Pusher(),
                 log=lambda *_: None, zsxq=cl, cache=lambda s, items: got.append(items))
    assert got == []


def test_store_is_private_and_only_real_rounds_write_it(tmp_path, monkeypatch):
    """Fails if the cache file is readable by other local accounts (0644) or a dev dry-run writes the production cache (trying another group would replace it wholesale)."""
    import os
    import stat
    p = ZS.cache_file(tmp_path, "zs")
    ZS.cache_put(p, GID, ZS.parse(page(topic("800001", "x")), GID), NOW)
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    seen = []
    monkeypatch.setattr(W, "run", lambda *a, **kw: seen.append(kw.get("cache")) or 0)
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("GIDEON_DISPATCH_SESSION", "x")
    assert W.main(["--source", "zsxq-meika101"]) == 0 and seen[-1] is None          # dev dry-run: no caching
    assert W.main(["--source", "zsxq-meika101", "--real"]) == 0 and callable(seen[-1])
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION")
    assert W.main(["--source", "zsxq-meika101"]) == 0 and callable(seen[-1])         # scheduled job (not a dev session): cache


# ---------------------------------------------------------------- in-group full-text search (live search covers the whole history, not just the cache)

def search_page(*topics) -> bytes:
    """Observed in-group search response shape: topics in resp_data.topics have no group field, plus index / highlight_words."""
    ts = [{k: v for k, v in t.items() if k != "group"} for t in topics]
    return json.dumps({"succeeded": True, "resp_data": {"index": len(ts), "topics": ts, "intercepted_count": 0,
                                                        "highlight_words": ["西南"]}}, ensure_ascii=False).encode()


def test_search_url_whitelisted_signed_and_parsed():
    """Fails if: the search URL isn't in the read-only allowlist (Client rejects it) / keyword not encoded / signature not
    computed over the full URL with query / results dropped as another group's for lacking a group field / results with
    another group's group accepted / empty, overlong or control-char keywords still build a URL."""
    import hashlib
    url = ZS.search_url(GID, "西南 航空")
    assert url == f"https://api.zsxq.com/v2/search/groups/{GID}/topics?keyword=%E8%A5%BF%E5%8D%97%20%E8%88%AA%E7%A9%BA&count=30"
    s = Secrets()
    http = Http((200, [], search_page(topic("111111", "muse帮忙西南航空大法全过程\n步骤在图里", images=9),
                                      topic("222222", "别的星球的", gid="99999999999"))))
    cl = ZS.Client(get=s.get, put=s.put, http=http, clock=lambda: 1795341391.7, nonce=lambda: "0123456789abcdef" * 2)
    r = cl.get(url)
    h = http.calls[0][1]
    assert h["X-Signature"] == hashlib.sha1(f"{url} 1795341391 {h['X-Request-Id']}".encode()).hexdigest()
    assert h["Cookie"] == f"zsxq_access_token={TOK}"
    got = ZS.parse(r.body, GID, r.sha, search=True)
    assert [i["id"] for i in got] == ["111111", "222222"]          # missing group filled with the searched group (both belong to it)
    assert got[0]["link"] == f"https://wx.zsxq.com/group/{GID}/topic/111111" and "9 张图" in got[0]["excerpt"]
    foreign = json.dumps({"succeeded": True, "resp_data": {"topics": [topic("333333", "x", gid="99999999999")]}}).encode()
    with pytest.raises(ZS.ApiError):                              # a topic carrying another group's group is still rejected
        ZS.parse(foreign, GID, search=True)
    with pytest.raises(ZS.ApiError):                              # without search=True (the watch path) only topics with this group are accepted
        ZS.parse(search_page(topic("555555", "x")), GID)
    for bad in ("", " ", "x" * 31, "a\x00b", "a\x7fb"):
        with pytest.raises(ValueError):
            ZS.search_url(GID, bad)
    with pytest.raises(ValueError):
        ZS.search_url("abc", "西南")


@pytest.mark.parametrize("url", [
    "https://api.zsxq.com/v2/search/groups/123/topics?keyword=x", "https://api.zsxq.com/v2/search/topics?keyword=x",
    "https://api.zsxq.com/v2/search/groups/12345678901234/topics/x", "http://api.zsxq.com/v2/search/groups/12345678901234/topics",
])
def test_client_refuses_other_search_urls(url):
    """Fails if the search allowlist is loosened (other endpoints / odd group id / http)."""
    http = Http(ok(topic("123456", "x")))
    cl, _ = client(http)
    with pytest.raises(ZS.ApiError):
        cl.get(url)
    assert not http.calls


def test_search_failure_codes_same_as_topics():
    """In-group search rejections are also 200 + code: 401 / 1059 / membership codes must map to auth / sign / member (live search uses this to stop trying further keywords)."""
    for code, kind in ((401, "auth"), (1059, "sign"), (14210, "member")):
        with pytest.raises(ZS.ApiError) as e:
            ZS.parse(fail(code), GID, search=True)
        assert e.value.kind == kind


def test_rotation_rereads_and_writes_under_shared_lock(tmp_path):
    """Fails if the watch and live-search processes each write back a new credential without "re-read still old -> write"
    under one lock: both pass the check and a late stale response overwrites the fresh credential. Here another file
    descriptor tries to grab the same lock at the moment of re-read / write and must fail."""
    import fcntl
    lock = tmp_path / "zsxq-rotate.lock"
    seen = []

    def probe():
        with open(lock, "a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.append("free")
                fcntl.flock(f, fcntl.LOCK_UN)
            except BlockingIOError:
                seen.append("held")

    s = Secrets()
    http = Http(ok(topic("123456", "x"), cookies=[f"zsxq_access_token={TOK2}; Max-Age=2592000"]))

    def get(name):
        probe()
        return s.get(name)

    def put(name, value):
        probe()
        return s.put(name, value)
    cl = ZS.Client(get=get, put=put, http=http, clock=lambda: NOW, lock_path=lock)
    r = cl.get(ZS.topics_url(GID))
    seen.clear()
    assert cl.rotate(r) == "ok" and s.value == TOK2
    assert seen == ["held", "held"]
    assert ZS.rotate_lock_path().name == "zsxq-rotate.lock"
