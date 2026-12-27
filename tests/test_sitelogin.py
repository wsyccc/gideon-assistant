# -*- coding: utf-8 -*-
"""Auto-storing site login credentials: source registry / ego script and output parsing / fetch credential → store → read back → probe read / intent / capability connector.
Fake ego, fake secret table and fake ssh throughout (outbound seal); credential values are made up.

Chinese by design: owner-facing result messages and the chat samples that intent / masking parse."""
from __future__ import annotations

import json
from dataclasses import dataclass

import pytest

from gideon.connectors import sitelogin as CN
from gideon.core.executor import BeforeEffectError
from gideon.sitelogin import capture as CAP
from gideon.sitelogin import ego as EGO
from gideon.sitelogin import intent as INT
from gideon.sitelogin import probes as PR
from gideon.sitelogin import sources as SRC

TOK = "tokA-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa_0001"
OTHER = "other-cookie-value-0123456789abcdef-XYZ"
Z = SRC.get("zsxq")


def ego_out(value=TOK, *, domain=".zsxq.com", expires=1_800_000_000.5, found=True, extra=""):
    d = {"found": found, "n": 1, "domain": domain, "expires": expires, "value": value} if found else {"found": False}
    return f'{extra}\n{EGO.MARK}{json.dumps(d)}\n[4 "gideon-login-zsxq" closed]'


class Store:
    def __init__(self, existing: str = "", put_error=None, back_wrong=False):
        self.vals, self.put_error, self.back_wrong = ({"deals-zsxq.token": existing} if existing else {}), put_error, back_wrong

    @staticmethod
    def _sha(v):
        import hashlib
        return hashlib.sha256(v.encode()).hexdigest()

    def digest(self, name):
        if self.back_wrong and name in self.vals:
            return "0" * 64
        return self._sha(self.vals[name]) if name in self.vals else ""

    def put(self, name, value):
        if self.put_error:
            raise self.put_error
        self.vals[name] = value
        return self._sha(value)


def ok_probe(src, token=None):
    return PR.Probe(True, "读到星球 topics 一页(20 条帖子)", 2_592_000, 20)


def run(out, *, store=None, probe=ok_probe, logs=None, now=1_800_000_000.0):
    return CAP.run("zsxq", ego_run=lambda s: out, store=store or Store(), probe=probe, now=lambda: now,
                   log=(logs.append if logs is not None else (lambda r: None)))


# ---------------------------------------------------------------- registry / ego script

def test_registry_zsxq_matches_alex_spec():
    # Zsxq = zsxq_access_token of wx.zsxq.com, stored as deals-zsxq.token; goes red if the registration (name / domain / secret name) changes
    assert (Z.cookie, Z.secret, Z.page) == ("zsxq_access_token", "deals-zsxq.token", "https://wx.zsxq.com/")
    assert SRC.domain_ok(Z, ".zsxq.com") and SRC.domain_ok(Z, "wx.zsxq.com")
    assert not SRC.domain_ok(Z, "evil-zsxq.com") and not SRC.domain_ok(Z, "zsxq.com.evil.io")
    assert SRC.get("nope") is None and "zsxq" in SRC.listing()


def test_script_only_asks_for_registered_cookie_and_prints_one_marker_line():
    # the script filters only by the registered name + domain and finishes the task; writes no files (ego touching an external disk pops a permission dialog)
    js = EGO.build_script(Z)
    assert '"zsxq_access_token"' in js and '"zsxq.com"' in js and "task.finish" in js
    assert "c.name === NAME" in js and "DOMAINS.includes(" in js          # filtering happens inside the script: other cookie values cannot leave the ego process (red if either is removed)
    for bad in ("fs.", "writeFile", "require(", "/Volumes", "import("):
        assert bad not in js
    assert js.count("console.log(") == 1 and EGO.MARK in js


def test_script_injection_safe_for_odd_registry_values():
    odd = SRC.Source(id="x", name="站", aliases=(), page='https://a.b/"; process.exit(1); //', cookie_url="https://a.b/",
                     cookie='n"; evil()//', domains=("a.b",), secret="x.y", value_re=".+", probe="zsxq")
    js = EGO.build_script(odd)
    # odd registry values all enter the script as JSON string literals (quotes escaped), never as code
    assert 'NAME = ' + json.dumps(odd.cookie) in js and "await page.goto(" + json.dumps(odd.page) + ");" in js


def test_real_runner_feeds_script_by_stdin_and_reads_stdout_plus_stderr(monkeypatch):
    # when ego is not on a TTY its output is on stderr; the script goes through stdin only, never argv (visible in ps) / files
    import subprocess
    seen = {}

    def fake(argv, **kw):
        seen.update(argv=argv, kw=kw)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr=ego_out())
    monkeypatch.setattr(EGO.subprocess, "run", fake)
    out = EGO.run_real(Z)
    assert EGO.parse(out, Z).value == TOK
    assert seen["argv"][1:] == ["nodejs"] and seen["kw"]["input"] == EGO.build_script(Z) and TOK not in " ".join(seen["argv"])


@pytest.mark.parametrize("exc,word", [(FileNotFoundError(), "没有 ego-browser"), (__import__("subprocess").TimeoutExpired("x", 1), "没回")])
def test_real_runner_failures_are_plain(monkeypatch, exc, word):
    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(EGO.subprocess, "run", boom)
    with pytest.raises(EGO.EgoError) as e:
        EGO.run_real(Z)
    assert word in str(e.value) and e.value.stage == "ego"


# ---------------------------------------------------------------- parsing: cookies not in the registry are not taken

def test_parse_ok_and_session_cookie():
    f = EGO.parse(ego_out(), Z)
    assert f.value == TOK and f.domain == ".zsxq.com" and f.expires == 1_800_000_000.5
    assert EGO.parse(ego_out(expires=-1), Z).expires is None
    assert TOK not in repr(f)                                        # the value is not in repr


@pytest.mark.parametrize("out,stage", [
    ("", "ego"), ("random stderr only", "ego"), (ego_out(found=False), "cookie"),
    (ego_out(domain=".evil.com"), "shape"),                          # domain not registered: not taken
    (ego_out(domain=".zsxq.com.evil.io"), "shape"),
    (ego_out(value="short"), "shape"), (ego_out(value="has space and !!" * 3), "shape"), (ego_out(value=""), "shape"),
    (EGO.MARK + "{not json", "ego"), (EGO.MARK + "[1]", "ego"),
    (EGO.MARK + json.dumps({"found": False, "error": "flag off"}), "ego"),
])
def test_parse_refuses_anything_off_registry(out, stage):
    with pytest.raises(EGO.EgoError) as e:
        EGO.parse(out, Z)
    assert e.value.stage == stage


def test_parse_ambiguous_same_name_cookies_refused():
    # parent and subdomain each have a same-named cookie with a different value: unsure which to use → take neither (red if the dedupe check in the script is removed)
    out = EGO.MARK + json.dumps({"found": False, "ambiguous": 2})
    with pytest.raises(EGO.EgoError) as e:
        EGO.parse(out, Z)
    assert e.value.stage == "cookie" and "认不准" in str(e.value)
    assert "new Set(hit.map(c => c.value)).size > 1" in EGO.build_script(Z)


def test_parse_error_never_echoes_other_cookie_values():
    # even if ego's error / noise contains other cookie values, the error string does not carry them
    out = f"noise session={OTHER}\n" + EGO.MARK + json.dumps({"found": False, "error": "boom", "value": OTHER})
    with pytest.raises(EGO.EgoError) as e:
        EGO.parse(out, Z)
    assert OTHER not in str(e.value)


def test_no_marker_message_has_only_first_line_head():
    with pytest.raises(EGO.EgoError) as e:
        EGO.parse("ego-browser: flag disabled\nsecond", Z)
    assert "flag disabled" in str(e.value) and "second" not in str(e.value)


# ---------------------------------------------------------------- fetch credential → store → read back → probe read

def test_happy_path_stores_reads_back_probes_and_reports_expiry_without_value():
    logs, st = [], Store()
    r = run(ego_out(), store=st, logs=logs)
    assert r.ok and r.stage == "done" and r.stored and r.probe_ok and r.changed is None
    assert st.vals["deals-zsxq.token"] == TOK
    assert r.sha16 == CAP.sha16(TOK) and r.expires_on == "2027-02-14"        # the site says 30 days left (2592000 s): takes precedence over the cookie's own time
    assert "接上了" in r.message and "2027-02-14" in r.message
    blob = json.dumps(r.as_dict(), ensure_ascii=False) + json.dumps(logs, ensure_ascii=False)
    assert TOK not in blob and r.sha16 in blob                               # the value appears in no output / log, only sha16


def test_expiry_falls_back_to_cookie_time_when_site_says_nothing():
    r = run(ego_out(expires=1_805_000_000), probe=lambda s: PR.Probe(True, "ok", None, 1))
    assert r.expires_on == "2027-03-13" and "2027-03-13" in r.message


def test_same_value_as_before_is_told_plainly():
    r = run(ego_out(), store=Store(existing=TOK))
    assert r.ok and r.changed is False and "没换新" in r.message
    r2 = run(ego_out(), store=Store(existing="old-" + TOK))
    assert r2.changed is True and "没换新" not in r2.message


def test_probe_failed_keeps_stored_but_says_so_and_still_no_value():
    bad = lambda s, token=None: PR.Probe(False, "星球回的内容认不出帖子", kind="format")  # (login accepted, only the read failed: credential still stored)
    st = Store()
    r = run(ego_out(), store=st, probe=bad)
    assert r.ok and r.stored and r.probe_ok is False and st.vals["deals-zsxq.token"] == TOK
    assert "试读没通过" in r.message and "接上了" not in r.message and TOK not in r.message


def test_site_rejecting_the_new_login_does_not_overwrite_the_working_one():
    # probe with the new value before storing: the planet explicitly rejecting it (auth) = a stale old login was fetched / login failed → don't overwrite the one in use (red if the pre-store probe is removed)
    calls = []

    def probe(src, token=None):
        calls.append(token)
        return PR.Probe(False, "星球说登录无效", kind="auth") if token else PR.Probe(True, "ok", 100, 1)
    st = Store(existing="old-" + TOK)
    r = run(ego_out(), store=st, probe=probe)
    assert not r.ok and r.stage == "invalid" and not r.stored and st.vals["deals-zsxq.token"] == "old-" + TOK
    assert calls == [TOK] and TOK not in json.dumps(r.as_dict()) and "没覆盖" in r.message


def test_pre_probe_non_auth_failures_still_store_and_probe_crash_keeps_result():
    st = Store()
    seq = iter([PR.Probe(False, "读不到星球", kind="http"), RuntimeError(f"boom {TOK}")])

    def probe(src, token=None):
        x = next(seq)
        if isinstance(x, Exception):
            raise x
        return x
    r = run(ego_out(), store=st, probe=probe)
    assert r.ok and r.stored and r.probe_ok is False and "RuntimeError" in r.probe_detail and TOK not in json.dumps(r.as_dict())


def test_site_rotated_login_before_store_is_what_gets_stored():
    NEW = "tokNEW-" + "n" * 30
    st = Store()
    r = run(ego_out(), store=st, probe=lambda s, token=None: PR.Probe(True, "ok", 100, 1, rotated=NEW if token else ""))
    assert r.ok and st.vals["deals-zsxq.token"] == NEW and r.sha16 == CAP.sha16(NEW)       # never store an old value about to be replaced
    junk = run(ego_out(), store=Store(), probe=lambda s, token=None: PR.Probe(True, "ok", 100, 1, rotated="bad value!" if token else ""))
    assert junk.sha16 == CAP.sha16(TOK)                                                    # a "new credential" from the site with the wrong shape = not trusted


def test_returned_sha16_follows_store_after_post_probe_rotation():
    # if the site renews during the post-store probe and the DB now holds a new value, the sha16 returned to the executor must be the DB's current one, else verify readback never matches → a real success is recorded unknown
    NEW = "tokNEW-" + "m" * 30
    st = Store()

    def probe(src, token=None):
        if token is None:
            st.vals["deals-zsxq.token"] = NEW
        return PR.Probe(True, "ok", 100, 1)
    r = run(ego_out(), store=st, probe=probe)
    assert r.ok and r.sha16 == CAP.sha16(NEW)


def test_site_expire_in_zero_is_not_replaced_by_cookie_time():
    r = run(ego_out(expires=1_900_000_000), probe=lambda s, token=None: PR.Probe(True, "ok", 0, 1))
    assert r.expires_on == "2027-01-15"                    # X-Expire-In: 0 = expires now; never treat it as unstated and use the cookie's 2030


def test_cli_main_crash_prints_unknown_stage_not_traceback(monkeypatch, capsys):
    monkeypatch.setattr(CAP, "run", lambda sid: (_ for _ in ()).throw(RuntimeError(f"x {TOK}")))
    assert CAP.main(["capture", "zsxq"]) == 1
    out = capsys.readouterr().out
    d = json.loads(out)
    assert d["ok"] is False and d["stage"] == "crash" and TOK not in out and "RuntimeError" in d["message"]


def test_no_cookie_means_nothing_stored_and_says_so():
    st, logs = Store(), []
    r = run(ego_out(found=False), store=st, logs=logs)
    assert not r.ok and r.stage == "cookie" and not r.stored and st.vals == {}
    assert "没有" in r.message and "知识星球" in r.message and logs[0]["ok"] is False


def test_other_cookie_values_never_reach_store():
    # even if ego output carries other cookie values (script altered): only registered domain + correct shape in the marker line count, not one byte of anything else is stored
    st = Store()
    r = run(f"{OTHER}\nsession={OTHER}\n" + ego_out(domain=".other.com"), store=st)
    assert not r.ok and r.stage == "shape" and st.vals == {} and OTHER not in json.dumps(r.as_dict())


def test_store_failure_reports_class_only_not_error_text():
    r = run(ego_out(), store=Store(put_error=RuntimeError(f"psql: value {TOK} too long")))
    assert not r.ok and r.stage == "store" and "RuntimeError" in r.message and TOK not in json.dumps(r.as_dict())


def test_readback_mismatch_is_not_success():
    r = run(ego_out(), store=Store(back_wrong=True))
    assert not r.ok and r.stage == "readback"


def test_unknown_source_is_refused():
    r = CAP.run("nope", ego_run=lambda s: "", store=Store(), probe=ok_probe)
    assert not r.ok and r.stage == "source" and "zsxq" in r.message


def test_ego_runner_failure_is_a_clean_result():
    def boom(src):
        raise EGO.EgoError("这台机器上没有 ego-browser", "ego")
    r = CAP.run("zsxq", ego_run=boom, store=Store(), probe=ok_probe, log=lambda r: None)
    assert not r.ok and r.stage == "ego" and "ego-browser" in r.message


# ---------------------------------------------------------------- probe read (Zsxq)

class FakeZS:
    class ApiError(Exception):
        def __init__(self, kind):
            self.kind = kind

    def __init__(self, kind=None, accepted=True, parse_error=False, reject_kind="auth"):
        self._kind, self._acc, self._perr, self._rej = kind, accepted, parse_error, reject_kind
        self.client_kw = None

    def Client(self, **kw):  # (mimics zsxq.Client's constructor: records how it was built)
        self.client_kw = kw
        return FakeClient()

    def topics_url(self, gid):
        return f"https://api.zsxq.com/v2/groups/{gid}/topics"

    def accepted(self, body):
        return self._acc

    def parse(self, body, gid, sha):
        if not self._acc:                      # real zsxq.parse: succeeded not true → raises ApiError classified by failure code
            raise self.ApiError(self._rej)
        if self._perr:
            raise self.ApiError("format")
        return [1, 2, 3]


@dataclass
class Reply:
    body: bytes = b"{}"
    sha: str = "x"
    expire_in: int | None = 100
    new: str | None = None


class FakeClient:
    def __init__(self, exc=None, new=None, rotate_result="ok"):
        self.exc, self.urls, self.new, self.rotated, self.rotate_result = exc, [], new, [], rotate_result

    def get(self, url):
        self.urls.append(url)
        if self.exc:
            raise self.exc
        return Reply(new=self.new)

    def rotate(self, reply):
        self.rotated.append(reply.new)
        return self.rotate_result


def test_zsxq_probe_reads_one_topics_page():
    cl = FakeClient()
    p = PR.zsxq(Z, module=FakeZS(), group="123456789", client=cl)
    assert p.ok and p.items == 3 and p.expire_in_s == 100 and cl.urls == ["https://api.zsxq.com/v2/groups/123456789/topics"]


@pytest.mark.parametrize("kind,word", [("auth", "登录无效"), ("member", "会员"), ("sign", "签名"), ("secret", "读不到刚存"), ("http", "读不到星球")])
def test_zsxq_probe_failure_kinds_are_plain(kind, word):
    zs = FakeZS()
    p = PR.zsxq(Z, module=zs, group="123456789", client=FakeClient(zs.ApiError(kind)))
    assert not p.ok and word in p.detail


@pytest.mark.parametrize("rej,kind", [("auth", "auth"), ("member", "member"), ("sign", "sign"), ("http", "http"), ("format", "format")])
def test_zsxq_probe_rejected_200_is_classified_by_failure_code_only_auth_blocks_storing(rej, kind):
    # failure codes inside a 200: expired membership / signature failure / non-JSON are not "login invalid", so the pre-store probe must not block storing on them (red if all treated as auth)
    p = PR.zsxq(Z, module=FakeZS(accepted=False, reject_kind=rej), group="123456789", client=FakeClient())
    assert not p.ok and p.kind == kind


def test_zsxq_probe_unparsable_page_is_a_probe_failure_not_a_crash():
    # accepted but posts unrecognizable (redesign): probe fails while the login itself is accepted (kind=format, pre-store probe won't refuse storing on it); red if parse's ApiError fallback is removed
    p = PR.zsxq(Z, module=FakeZS(parse_error=True), group="123456789", client=FakeClient())
    assert not p.ok and p.kind == "format"


def test_zsxq_probe_after_store_writes_back_rotated_login_but_pre_store_probe_never_writes():
    cl = FakeClient(new="rotated-token-xxxxxxxxxxxxxxxxxxxxxxxxxxxx")
    PR.zsxq(Z, module=FakeZS(), group="123456789", client=cl)                      # post-store probe: the site returned a new credential → write it back
    assert cl.rotated == ["rotated-token-xxxxxxxxxxxxxxxxxxxxxxxxxxxx"]
    cl2 = FakeClient(new="rotated-token-yyyyyyyyyyyyyyyyyyyyyyyyyyyy")
    PR.zsxq(Z, token=TOK, module=FakeZS(), group="123456789", client=cl2)           # pre-store probe: never write anything
    assert cl2.rotated == []


def test_zsxq_probe_rotate_write_failure_is_not_reported_as_success():
    cl = FakeClient(new="rotated-token-xxxxxxxxxxxxxxxxxxxxxxxxxxxx", rotate_result="failed:OSError")
    p = PR.zsxq(Z, module=FakeZS(), group="123456789", client=cl)
    assert not p.ok and p.kind == "rotate" and "写回秘密表没成功" in p.detail
    assert PR.zsxq(Z, module=FakeZS(), group="123456789", client=FakeClient(new="r" * 30, rotate_result="skipped:已换")).ok


def test_zsxq_probe_pre_store_returns_rotated_login_for_caller_to_store():
    p = PR.zsxq(Z, token=TOK, module=FakeZS(), group="123456789", client=FakeClient(new="rotated-token-zzzzzzzzzzzzzzzzzzzzzzzzzzzz"))
    assert p.ok and p.rotated == "rotated-token-zzzzzzzzzzzzzzzzzzzzzzzzzzzz" and "rotated-token" not in repr(p)


def test_zsxq_probe_with_token_uses_that_value_and_never_the_store():
    zs = FakeZS()
    PR.zsxq(Z, token=TOK, module=zs, group="123456789")
    assert zs.client_kw["get"]("any") == TOK and zs.client_kw["put"]("a", "b") is None


def test_zsxq_probe_group_comes_from_deals_toml(tmp_path):
    cfg = tmp_path / "deals.toml"
    cfg.write_text('[[source]]\nkind = "zsxq"\nsecret = "deals-zsxq.token"\ngroup_id = "123456789"\n', encoding="utf-8")
    assert PR.group_for("deals-zsxq.token", cfg) == "123456789" and PR.group_for("nope.nope", cfg) == ""


# ---------------------------------------------------------------- intent (local Qwen via runner; model stub)

@dataclass
class SR:
    ok: bool
    value: object = None


def fake_rs(source=None, ok=True):
    seen = []

    def f(task, model, **kw):
        seen.append(task)
        return SR(ok, model(source=source) if (ok and source is not None) else None)
    f.seen = seen
    return f


def test_intent_redacts_long_token_like_strings_before_any_model_sees_them():
    # when Qwen is unavailable the runner escalates to cloud tiers: cookie values Alex pasted into the message / context must not leave (red if redact is removed)
    f = fake_rs("zsxq")
    INT.which_source(f"知识星球登好了 {TOK}", f"上下文 cookie={OTHER} 提醒", run_structured=f)
    p = f.seen[0].prompt
    assert TOK not in p and OTHER not in p and "<长串已隐藏>" in p and "知识星球登好了" in p


@pytest.mark.parametrize("said", ["知识星球登好了", "美卡101 我重新登了", "登了"])
def test_intent_returns_registered_source_and_asks_with_medium_thinking_local_first(said):
    f = fake_rs("zsxq")
    assert INT.which_source(said, "刚提醒:知识星球快到期", run_structured=f) == "zsxq"
    t = f.seen[0]
    assert t.think in ("medium", "high", "xhigh") and t.tools == "none" and t.priority == "interactive"
    assert said in t.prompt and "zsxq=知识星球" in t.prompt


def test_mask_tokens_hides_bare_credential_shapes_but_not_urls_or_own_ids():
    s = f"cookie={TOK} 还有 {OTHER} 回复 om_x100b00000000000000000000000002a2 排期 bl-1fb204d5 网址 https://a.b/{TOK}"
    out = INT.mask_tokens(s)
    assert TOK not in out.replace("https://a.b/" + TOK, "") and OTHER not in out
    assert "om_x100b00000000000000000000000002a2" in out and "bl-1fb204d5" in out and out.count("<长串已隐藏>") == 2


def test_intent_none_or_failure_or_bogus_id_is_none():
    assert INT.which_source("怎么登录知识星球", run_structured=fake_rs("none")) is None
    assert INT.which_source("x", run_structured=fake_rs(None, ok=False)) is None
    with pytest.raises(ValueError):
        INT.Which(source="twitter")                                   # a source id made up by the model fails validation (runner re-asks with the reason)


# ---------------------------------------------------------------- capability connector (server side; ssh via fake ctx.run)

class Ctx:
    def __init__(self, actor="alex", rc=0, out="", err="", self_host=False):
        self.actor, self.calls = actor, []
        self._r = (rc, out, err)
        self.registry = None

    def run(self, argv, **kw):
        self.calls.append((argv, kw))
        return self._r


def good_json(**kw):
    d = {"ok": True, "stage": "done", "source": "zsxq", "name": "知识星球", "message": "知识星球接上了,登录到 2027-02-14 过期",
         "stored": True, "changed": True, "sha16": CAP.sha16(TOK), "expires_on": "2027-02-14", "probe_ok": True, "probe_detail": "读到"}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False)


def test_connector_only_alex_and_only_registered_sources():
    with pytest.raises(BeforeEffectError):
        CN.capture({"source": "zsxq"}, Ctx(actor="sam", out=good_json()))
    c = Ctx(out=good_json())
    for bad in ("twitter", "", "zsxq; rm -rf /", "../x"):
        with pytest.raises(BeforeEffectError):
            CN.capture({"source": bad}, c)
    assert c.calls == []                                              # unknown source / not Alex: not even ssh is issued


def test_connector_runs_remote_module_on_friday_and_returns_value_free_result():
    c = Ctx(out="noise\n" + good_json())
    res = CN.capture({"source": "zsxq"}, c)
    argv = c.calls[0][0]
    assert argv[0] == "ssh" and "friday" in argv and "gideon.sitelogin capture zsxq" in argv[-1]
    assert res["sha16"] == CAP.sha16(TOK) and res["expires_on"] == "2027-02-14" and "value" not in res
    assert TOK not in json.dumps(res)


@pytest.mark.parametrize("stage", ["ego", "cookie", "shape", "source", "invalid"])
def test_connector_before_stages_are_failed_not_unknown(stage):
    with pytest.raises(BeforeEffectError) as e:
        CN.capture({"source": "zsxq"}, Ctx(rc=1, out=good_json(ok=False, stage=stage, stored=False, message="没有登录 cookie")))
    assert "没有登录 cookie" in str(e.value)


@pytest.mark.parametrize("stage", ["store", "readback"])
def test_connector_store_stage_errors_are_unknown_not_failed(stage):
    with pytest.raises(RuntimeError) as e:
        CN.capture({"source": "zsxq"}, Ctx(rc=1, out=good_json(ok=False, stage=stage, stored=False, message="存库出错")))
    assert not isinstance(e.value, BeforeEffectError)                 # the DB may already have changed: outcome unknown, never rerun


def test_connector_transport_cases():
    with pytest.raises(BeforeEffectError):                            # never connected to friday = nothing done
        CN.capture({"source": "zsxq"}, Ctx(rc=255, err="ssh: connect to host friday port 22: Connection refused"))
    for rc, err in ((124, "超时 150s"), (255, "Connection to friday closed by remote host"), (1, "Traceback")):
        with pytest.raises(RuntimeError) as e:                        # connected but no result: may already be stored
            CN.capture({"source": "zsxq"}, Ctx(rc=rc, err=err))
        assert not isinstance(e.value, BeforeEffectError)
    with pytest.raises(BeforeEffectError):                            # program cannot run at all = nothing done
        CN.capture({"source": "zsxq"}, Ctx(rc=1, err="No module named gideon.sitelogin"))
    with pytest.raises(BeforeEffectError):
        CN.capture({"source": "zsxq"}, Ctx(rc=1, err="sh: line 0: cd: /x/Gideon: No such file or directory"))
    # a "No such file" reported by the probe after storing (missing config file) is not "nothing done": outcome unknown
    with pytest.raises(RuntimeError) as e:
        CN.capture({"source": "zsxq"}, Ctx(rc=1, err="FileNotFoundError: [Errno 2] No such file or directory: 'config/deals.toml'"))
    assert not isinstance(e.value, BeforeEffectError)
    with pytest.raises(RuntimeError) as e:                            # the fetch program itself crashed (crash stage): outcome unknown
        CN.capture({"source": "zsxq"}, Ctx(rc=1, out=good_json(ok=False, stage="crash", stored=False, message="崩了")))
    assert not isinstance(e.value, BeforeEffectError)
    with pytest.raises(BeforeEffectError):                            # site rejected the new login, not overwritten: nothing done
        CN.capture({"source": "zsxq"}, Ctx(rc=1, out=good_json(ok=False, stage="invalid", stored=False, message="被站点拒了")))


def test_verify_read_error_raises_so_executor_retries_readback_instead_of_marking_unknown(monkeypatch):
    from gideon import secretstore

    def boom(*a, **k):
        raise OSError(f"pg down {TOK}")
    monkeypatch.setattr(secretstore, "load_store", boom)
    with pytest.raises(RuntimeError) as e:
        CN.verify({"source": "zsxq"}, {"sha16": "ab" * 8}, None)
    assert TOK not in str(e.value)


def test_verify_compares_sha16_with_secret_table(monkeypatch):
    class St:
        def digest(self, n):
            assert n == "deals-zsxq.token"
            return "ab" * 32

    from gideon import secretstore
    monkeypatch.setattr(secretstore, "load_store", lambda *a, **k: St())
    assert CN.verify({"source": "zsxq"}, {"sha16": "ab" * 8}, None)[0] is True
    assert CN.verify({"source": "zsxq"}, {"sha16": "cd" * 8}, None)[0] is False
    assert CN.verify({"source": "zsxq"}, {}, None)[0] is False and CN.verify({"source": "x"}, {"sha16": "a"}, None)[0] is False


def test_capability_registered_as_write_with_verify_and_friday():
    from gideon.config import registry as load_registry
    cap = load_registry().capability("login.capture")
    assert cap.kind == "write" and "friday" in cap.runs_on and cap.verify and cap.handler.endswith("sitelogin:capture")
