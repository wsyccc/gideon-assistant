# -*- coding: utf-8 -*-
"""Bark fallback for pool / shared component alerts: nothing went out on Feishu (secret unreadable / NAS down / rejected) -> push to server's self-hosted Bark;
Feishu success means no Bark (⛔ never both); the same item falls back once; a Bark miss lands in the local log. Fake Feishu / fake Bark, no network.
Each test comment says "Red if" = putting the root cause back turns that test red."""
from __future__ import annotations

import json
from types import SimpleNamespace as N

import pytest

from gideon import notifycat, notifyfeishu as NF, notifyflow as PF, ownerdm as DM
from gideon.adapters import flowgraph as FG
from gideon.connectors import notify
from gideon.connectors._remote import RemoteOutcomeUnknown
from gideon.connectors.feishu import Feishu, FeishuError
from gideon.core.executor import BeforeEffectError
from gideon.core.store import Receipt
from gideon.core.executor import Outcome
from tests.test_notifyflow import LONG, Fs, _Ctx, _rec
from tests.test_notifyflow import push_env as push_env      # fixture (re-export)

GUIDE = "claude_all auth expired\nphone re-auth:https://10.0.0.3:8766/reauth/s1#k=SECRETKEY\n```bash\nmodel-accounts reauth status\n```"
PARAMS = {"title": "claude_all auth expired", "body": GUIDE, "category": "shared.accounts.alert", "service": "model-accounts/server"}


def _push(params=None, ctx=None):
    return notify.owner_push(dict(params or PARAMS), ctx or _Ctx())


# ———— nothing went out on Feishu → Bark ————

def test_before_effect_falls_back_to_bark_once_with_secret_stripped(push_env, monkeypatch):
    # Red if: a relayed category failing before send doesn't fall back to Bark (alert lost) / the Bark body carries the key fragment after the URL's # / not marked bark-fallback / two sent
    monkeypatch.setattr(NF, "deliver", lambda *a, **k: (_ for _ in ()).throw(NF.NotifyBefore("system bot cannot send: cannot get App Secret: SecretError")))
    out = _push()
    assert out["ok"] and out["channel"] == "bark-fallback" and "SecretError" in out["feishu_error"]
    (t, b), = push_env.barks
    assert "SECRETKEY" not in b and "SECRETKEY" not in t and "#<略>" in b
    assert b.startswith("[飞书没发出,这是 Bark 兜底]") and "model-accounts reauth status" in b


def test_secret_unreadable_is_before_not_unknown(push_env):
    # Red if (root cause): the unreadable Feishu App Secret (NAS DB down) only fails inside the first send and counts as "outcome unknown" → no fallback, alert lost
    def boom():
        raise RuntimeError("psql: could not connect to server")        # NAS unreachable
    http_calls = []
    push_env.fs = Feishu(app_id="cli_x", secret_fn=boom, http=lambda *a, **k: http_calls.append(a) or {})
    out = _push()
    assert out["channel"] == "bark-fallback" and "cannot get App Secret" in out["feishu_error"] and http_calls == []
    assert len(push_env.barks) == 1


def test_feishu_rejected_before_any_message_falls_back(push_env):
    # Red if: a verbatim card explicitly rejected by Feishu (nothing sent) doesn't fall back
    push_env.fs = Fs(card="api")
    out = _push()
    assert out["channel"] == "bark-fallback" and len(push_env.barks) == 1


def test_feishu_ok_never_sends_bark(push_env):
    # Red if: Bark is sent although Feishu succeeded (⛔ never both)
    out = _push()
    assert out["channel"] == "feishu" and push_env.barks == []


def test_both_fail_raises_and_names_both(push_env, monkeypatch):
    # Red if: success reported although the Bark fallback wasn't accepted either / the error doesn't mention Bark (ownerdm logs on it)
    monkeypatch.setattr(NF, "deliver", lambda *a, **k: (_ for _ in ()).throw(NF.NotifyBefore("cannot get the key")))
    monkeypatch.setattr(notify, "send", lambda *a, **k: {"ok": False, "status": 401, "reason": "bark-server rejected"})
    with pytest.raises(BeforeEffectError, match="Bark fallback was not accepted either"):
        _push()
    monkeypatch.setattr(notify, "send", lambda *a, **k: {"ok": False, "reason": "URLError"})     # no response = unknown, ⛔ don't report a definite failure
    with pytest.raises(RemoteOutcomeUnknown, match="Bark fallback got no response"):
        _push()


# ———— Feishu outcome unknown ————

def test_unknown_with_nothing_confirmed_still_bark_but_stays_unknown(push_env):
    # Red if: the first outcome is unknown (network dropped), delivery unconfirmed, and no Bark -> the alert is lost on a Feishu error; or reported as success (caller takes it as delivered)
    push_env.fs = Fs(card="net")
    with pytest.raises(RemoteOutcomeUnknown) as ei:
        _push()
    assert len(push_env.barks) == 1 and "Bark fallback accepted" in str(ei.value) and "do not re-run" in str(ei.value)


def test_unknown_after_first_message_delivered_does_not_bark(push_env):
    # Red if: the first Feishu message delivered, a continuation failed, and Bark is pushed too (both sent)
    push_env.fs = Fs(conts="net")
    with pytest.raises(RemoteOutcomeUnknown):
        _push({**PARAMS, "body": LONG})
    assert push_env.barks == []


def test_push_edge_unknown_verbatim_vs_plain():
    # Red if: only "verbatim relay + fallback + delivery unconfirmed" gets the extra push; ordinary categories (no fallback) / delivered ones don't
    t = notifycat.load()
    ver, urg = t.categories["shared.ops"], t.categories["checkin.failed"]
    app = PF.app()
    assert FG.route(app, "feishu", {"cat": ver, "unknown": NF.NotifyUnknown("x", [])}) == "also"
    assert FG.route(app, "feishu", {"cat": ver, "unknown": NF.NotifyUnknown("x", [{"message_id": "m"}])}) == "finish"
    assert FG.route(app, "feishu", {"cat": ver, "feishu_err": "x"}) == "fallback"
    assert FG.route(app, "feishu", {"cat": ver, "res": NF.Result(), "out": {}}) == "finish"
    assert FG.route(app, "feishu", {"cat": urg, "unknown": NF.NotifyUnknown("x", [])}) == "finish"


# ———— fall back only once ————

def test_same_alert_not_pushed_again_after_bark_fallback(push_env):
    # Red if: an alert already pushed via Bark fallback comes again within 24h (pool retry / resend after NAS recovery) and goes to Feishu or Bark again
    first = _Ctx(rid="r1")
    push_env.fs = Fs(card="api")
    out1 = _push(ctx=first)
    assert out1["channel"] == "bark-fallback" and len(push_env.barks) == 1
    push_env.fs = Fs()                                              # Feishu is back
    out2 = _push(ctx=_Ctx([_rec("r1", PARAMS, out1)], rid="r2"))
    assert out2["deduped"] and len(push_env.barks) == 1 and push_env.fs.log == []


# ———— bark_view ————

def test_bark_view_verbatim_only_strips_truncates_prefixes():
    # Red if: non-relay categories are rewritten too / URL key fragments stay / over-long not cut (Bark takes 1500) / no reason for using Bark
    t = notifycat.load()
    assert PF.bark_view(t.categories["gmail"], "t", GUIDE, "x") == ("t", GUIDE)
    cat = t.categories["shared.ops"]
    tt, b = PF.bark_view(cat, "see https://h/p#k=S1", GUIDE + "\n" + "长" * 3000, "飞书没发出")
    assert "S1" not in tt and "SECRETKEY" not in b and b.startswith("[飞书没发出]\n") and len(b) < 1500
    assert "bin/gideon receipts" in b


# ———— entry point: return / log ————

def _bark_out(status="succeeded", result=None, error=""):
    res = result if result is not None else {"ok": True, "channel": "bark-fallback", "feishu_error": "system bot cannot send: cannot get App Secret", "code": 200}
    rec = Receipt("rid-1", "notify.owner_push", "write", {}, "alex", "cli:alex", status, "", "", result=res,
                  verify={"server_ack": 200}, error=error, replayed=False)
    return Outcome(status, "notify.owner_push", error, receipt=rec)


def _send_args(tmp_path):
    f = tmp_path / "b.md"
    f.write_text(GUIDE, encoding="utf-8")
    return N(category="shared.accounts.alert", source="model-accounts", title="", body_file=str(f), request_id="", real=False,
             evidence="", force=False, dry_run=False)


def test_cli_reports_bark_fallback_channel_and_logs_it(tmp_path, monkeypatch, capsys):
    # Red if: the fallback delivered but the return doesn't show Bark was used (caller thinks Feishu did / retries for lack of message_id)
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    rc = DM.cmd_send(_send_args(tmp_path), execute=lambda *a: _bark_out())
    j = json.loads(capsys.readouterr().out)
    assert rc == 0 and j["ok"] and j["channel"] == "bark-fallback" and j["message_id"] == "" and "App Secret" in j["feishu_error"]
    log = json.loads((tmp_path / "owner-dm" / "sent.jsonl").read_text().splitlines()[0])
    assert log["channel"] == "bark-fallback"


def test_cli_both_failed_logged_locally_and_stderr(tmp_path, monkeypatch, capsys):
    # Red if: neither Feishu nor Bark delivered but only an exit code returns, no reason in the local log / stderr (silent loss)
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    err = "Feishu send failed (cannot get the key); Bark fallback was not accepted either: {'ok': False, 'reason': 'URLError'}"
    rc = DM.cmd_send(_send_args(tmp_path), execute=lambda *a: _bark_out("failed", {}, err))
    cap = capsys.readouterr()
    assert rc == 1 and "Bark fallback" in cap.err
    log = json.loads((tmp_path / "owner-dm" / "sent.jsonl").read_text().splitlines()[0])
    assert log["status"] == "failed" and "Bark fallback was not accepted either" in log["error"] and "SECRETKEY" not in json.dumps(log)


def test_pool_notify_dry_run_error_with_body_not_logged(tmp_path, monkeypatch):
    # Red if: the dev session dry-run error carries the body (with the URL key) and is logged verbatim to sent.jsonl
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    req = {"source": "model-accounts", "event": "e", "route": "alert", "title": "t", "text": GUIDE, "machine": "server", "at": "1"}
    DM.pool_notify(req, execute=lambda *a: _bark_out("failed", {}, "dry-run (dev sessions do not really push Bark): body=" + GUIDE))
    assert "SECRETKEY" not in (tmp_path / "owner-dm" / "sent.jsonl").read_text(encoding="utf-8")


def test_fakes_are_not_real_feishu_errors():
    # safety: the FeishuError built in tests matches production (no api attribute = unknown / before send)
    assert not getattr(FeishuError("x"), "api", False)


def test_send_untitled_first_line_secret_url_not_logged(tmp_path, monkeypatch):
    # Red if: send with no title → title taken from the first body line (a key URL with `#k=`) → into sent.jsonl (the pool path blocked it early, send didn't)
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    f = tmp_path / "b.md"
    f.write_text("https://10.0.0.3:8766/reauth/s1#k=SECRETKEY\nbody", encoding="utf-8")
    a = _send_args(tmp_path)
    a.body_file = str(f)
    DM.cmd_send(a, execute=lambda *a_: _bark_out())
    assert "SECRETKEY" not in (tmp_path / "owner-dm" / "sent.jsonl").read_text(encoding="utf-8")


# ———— dev-review round 1 ————

@pytest.mark.parametrize("filler", ["长", '"', "\\", "\n"])
def test_bark_view_cuts_by_json_wire_bytes(filler):
    # Red if: cut by characters / raw bytes, a Chinese body (3 bytes) or quotes / backslashes / newlines (longer after JSON escaping)
    # make the JSON of title + body sent to Bark exceed the APNs 4096-byte limit → the fallback is rejected too
    cat = notifycat.load().categories["shared.ops"]
    t, b = PF.bark_view(cat, "标" * 120, filler * 3000, "x")
    assert PF._wire_bytes(t, b) <= PF.FALLBACK_WIRE_BYTES and "bin/gideon receipts" in b


@pytest.mark.parametrize("scheme", ["https", "HTTPS", "Http"])
def test_scrub_fragments_any_scheme_case_and_bare_key(scheme):
    # Red if: only lowercase http(s) recognized, so an uppercase-scheme auth link carries its key into Bark / APNs; a scheme-less #k= fragment is missed
    out = PF.scrub_fragments(f"{scheme}://h/p#k=SECRETKEY and #K=OTHERKEY")
    assert "SECRETKEY" not in out and "OTHERKEY" not in out


def test_log_fields_skips_dry_run_echo_and_scrubs():
    # Red if: the body echoed by a dev session dry-run happens to contain "Bark fallback" and the key URL is written to log / stderr verbatim
    j = {"error": "dry-run (dev sessions do not really push Bark): body='Bark fallback https://h/p#k=SECRETKEY'"}
    assert DM._log_fields(j) == {"channel": ""}
    j = {"ok": False, "error": "Feishu send failed (x); Bark fallback was not accepted either: https://h/p#k=SECRETKEY"}
    assert "SECRETKEY" not in DM._log_fields(j)["error"]


def test_log_fields_no_stderr_when_bark_accepted(capsys):
    # Red if: Feishu outcome unknown but the Bark fallback accepted (overall still unknown), stderr wrongly says "neither Feishu nor the Bark fallback delivered"
    j = {"ok": False, "status": "unknown", "error": "alex send outcome unknown: timeout; already delivered []; Bark fallback accepted, do not re-run"}
    assert "Bark fallback" in DM._log_fields(j)["error"]
    assert capsys.readouterr().err == ""


def test_bark_config_missing_is_named_bark_fallback_failure(push_env, monkeypatch):
    # Red if: with no local Bark config / ssh down the Bark exception is raised as is → the error lacks "Bark fallback", ownerdm neither logs nor writes stderr
    monkeypatch.setattr(NF, "deliver", lambda *a, **k: (_ for _ in ()).throw(NF.NotifyBefore("cannot get the key")))
    monkeypatch.setattr(notify, "send", lambda *a, **k: (_ for _ in ()).throw(BeforeEffectError("bark_push.py: no Bark config on the server")))
    with pytest.raises(BeforeEffectError, match="Feishu send failed.*Bark fallback was not accepted either.*no Bark config"):
        _push()
    monkeypatch.setattr(notify, "send", lambda *a, **k: (_ for _ in ()).throw(RemoteOutcomeUnknown("ssh dropped")))
    with pytest.raises(RemoteOutcomeUnknown, match="Bark fallback got no response"):
        _push()


def test_non_json_feishu_response_is_before_not_escape(push_env):
    # Red if: a non-JSON 200 from Feishu on token refresh (JSONDecodeError) escapes the graph → the executor records unknown, Bark is skipped
    def http(*a, **k):
        raise json.JSONDecodeError("Expecting value", "<html>", 0)
    push_env.fs = Feishu(app_id="cli_x", secret_fn=lambda: "s", http=http)
    out = _push()
    assert out["channel"] == "bark-fallback" and "JSONDecodeError" in out["feishu_error"] and len(push_env.barks) == 1


class _JsonBoomFs(Fs):
    """First send (card) or continuation (conts) replies a non-JSON 200 → the connector raises JSONDecodeError (not FeishuError)."""

    def __init__(self, where, **kw):
        super().__init__(**kw)
        self.where = where

    def send_card(self, *a, **k):
        if self.where == "card":
            raise json.JSONDecodeError("Expecting value", "<html>", 0)
        return super().send_card(*a, **k)

    def thread_parts(self, *a, **k):
        if self.where == "conts":
            raise json.JSONDecodeError("Expecting value", "<html>", 0)
        return super().thread_parts(*a, **k)


def test_non_json_on_first_send_is_unknown_with_bark(push_env):
    # Red if: a non-JSON reply on the first send (JSONDecodeError) escapes the graph: no Bark fallback, not reported as unknown
    push_env.fs = _JsonBoomFs("card")
    with pytest.raises(RemoteOutcomeUnknown, match="Bark fallback accepted"):
        _push()
    assert len(push_env.barks) == 1


def test_non_json_after_first_delivered_keeps_deliveries_and_no_bark(push_env):
    # Red if: the first message has its message_id, a continuation replies non-JSON, the delivered list is cleared and Bark pushed → the same alert on both
    push_env.fs = _JsonBoomFs("conts")
    with pytest.raises(RemoteOutcomeUnknown, match="message_id") as ei:
        _push({**PARAMS, "body": LONG})
    assert push_env.barks == [] and "do not re-run" in str(ei.value)


def test_to_other_person_never_barks_alex(push_env, monkeypatch):
    # Red if: caller names to=sam, Feishu fails before send with "no recipients" → the fallback pushes the body to Alex, who was not named
    monkeypatch.setattr(NF, "deliver", lambda *a, **k: (_ for _ in ()).throw(NF.NotifyBefore("no recipients")))
    with pytest.raises(BeforeEffectError):
        _push({**PARAMS, "to": "sam"})
    assert push_env.barks == []
    assert _push({**PARAMS, "to": "alex,sam"})["channel"] == "bark-fallback"


def test_dedup_hit_keeps_bark_fallback_channel_in_cli_json():
    # Red if: after a fallback, a same-text dedup hit under another request_id loses channel; the caller sees ok=true with no message_id and no channel
    dup = _rec("r1", PARAMS, {"ok": True, "channel": "bark-fallback", "feishu_error": "x"})
    res = PF._dedup_out(dup)
    assert res["dedup_channel"] == "bark-fallback"
    rec = Receipt("rid-2", "notify.owner_push", "write", {}, "alex", "cli:alex", "succeeded", "", "", result=res,
                  verify={}, error="", replayed=False)
    _, j = DM.summarize(Outcome("succeeded", "notify.owner_push", "", receipt=rec))
    assert j["channel"] == "bark-fallback" and j["deduped"] and j["message_id"] == ""


def test_log_fields_unsure_bark_does_not_claim_undelivered(capsys):
    # Red if: the Bark request went out but the reply was cut (may be accepted), yet stderr says "neither delivered"
    j = {"ok": False, "status": "unknown", "error": "Feishu send failed (x); Bark fallback got no response, outcome unknown (may have been accepted): ssh dropped"}
    DM._log_fields(j)
    err = capsys.readouterr().err
    assert "unconfirmed" in err and "neither Feishu nor" not in err
    DM._log_fields({"ok": False, "status": "failed", "error": "Feishu send failed (x); Bark fallback was not accepted either: {}"})
    assert "neither Feishu nor" in capsys.readouterr().err


# ———— dev-review round 3 ————

def test_title_from_scrubs_before_stripping_hash():
    # Red if: no title and the first body line starts with #k=: title_from strips the hash first, the later scrub misses k=<key>, the title carries the key into Bark / log
    assert "SECRETKEY" not in DM.title_from("#k=SECRETKEY\nbody")
    assert "SECRETKEY" not in DM.title_from("https://h/p#k=SECRETKEY\nbody")
    assert DM.title_from("# Plain title\nbody") == "Plain title"


def test_overlong_command_line_rejection_never_barks(push_env):
    # Red if: a pre-send content rejection (over-long command line) is treated as "Feishu unavailable", falls back to Bark, is cut and recorded as success
    body = "x\n```\n" + "a" * (NF.VERBATIM_LINE_MAX + 1) + "\n```"
    with pytest.raises(BeforeEffectError, match="command lines exceed"):
        _push({**PARAMS, "body": body})
    assert push_env.barks == []


def test_alex_dm_only_route_rejection_never_barks():
    # Red if: the Elsa-DM-only face.enroll route is wrong and the Feishu-failure fallback sends title + body to Bark
    t = notifycat.load()
    ver = t.categories["shared.ops"]
    with pytest.raises(NF.NotifyRejected):
        NF.deliver(ver, t, title="t", body="b", rid="r", reg=N(principals=[]), evidence="face-enroll:xx",
                   fs_for=lambda bot: Fs(), sdir=None)
    # the whole owner_push path: content rejection doesn't reach Bark (see the overlong case above, same `except NotifyRejected` branch)


def test_bark_script_preflight_error_is_before_effect(monkeypatch):
    # Red if: Bark unconfigured (script returns error before requesting) is raised as RemoteOutcomeUnknown due to side_effect=True → pool gets 202 and never retries
    from gideon.connectors import _remote
    ctx = N(run=lambda argv, input=None, timeout=None: (0, '{"error": "no Bark config on the server"}', ""), registry=None)
    with pytest.raises(BeforeEffectError, match="no Bark config"):
        _remote.run_node_script(ctx, "server-remote", "bark_push.py", {"title": "t"}, side_effect=True, script_error_before=True)
    with pytest.raises(RemoteOutcomeUnknown):       # other scripts as before
        _remote.run_node_script(ctx, "server-remote", "bark_push.py", {"title": "t"}, side_effect=True)


def test_image_upload_non_json_is_before_effect(tmp_path):
    # Red if: a non-JSON reply on image upload (JSONDecodeError) escapes / is marked unknown; it should be a before-send failure
    img = tmp_path / "a.png"
    img.write_bytes(b"x")

    class Boom(Fs):
        def upload_image(self, data, name):
            raise json.JSONDecodeError("Expecting value", "<html>", 0)
    t = notifycat.load()
    with pytest.raises(NF.NotifyBefore):
        NF.deliver(t.categories["shared.ops"], t, title="t", body="b", rid="r", reg=N(principals=[]),
                   images=[(str(img), "c")], fs_for=lambda bot: Boom(), sdir=tmp_path)


def test_bark_cut_notice_does_not_pin_server():
    # Red if: the cut notice hardcodes server receipts, though when called from mac / rusty the full text is not on server
    assert "server" not in PF._BARK_CUT


def test_notify_send_preflight_error_is_before_effect():
    # Red if: notify.send lacks script_error_before (Bark unconfigured reported as unknown outcome)
    ctx = N(run=lambda argv, input=None, timeout=None: (0, '{"error": "no Bark config on the server"}', ""), registry=None)
    with pytest.raises(BeforeEffectError, match="no Bark config"):
        notify.send(ctx, "t", "b")
    ctx = N(run=lambda argv, input=None, timeout=None: (255, "", "Connection reset by peer"), registry=None)
    with pytest.raises(RemoteOutcomeUnknown):         # disconnect after connecting: Bark may have accepted, still unknown
        notify.send(ctx, "t", "b")
