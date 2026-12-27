# -*- coding: utf-8 -*-
"""MyCity login (login.py): steps recognised from ForgeRock callbacks, each input submitted once, allow-listed hosts, no secrets in exceptions. All fake HTTP, no network."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT, ROOT / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from services.mycity import login as L

USER = "parent@example.org"
PW = "pw-s3cret-value"
TOKEN = "AQIC5wM2LY4SfczTESTTOKEN*AAJTSQACMDE.*"


def cb(t, prompt="", _id=0, **extra):
    out = [{"name": "prompt", "value": prompt}] if prompt else []
    out += [{"name": k, "value": v} for k, v in extra.items()]
    return {"type": t, "output": out, "input": [{"name": f"IDToken{_id + 1}", "value": ""}], "_id": _id}


STEP_USER = {"authId": "a1", "callbacks": [cb("NameCallback", "User Name")], "stage": "usernamepassword"}
STEP_PW = {"authId": "a2", "callbacks": [cb("PasswordCallback", "Password", 1)]}
# Live shape: the OTP step is info/info/otp (two info blocks + one OTP input)
STEP_OTP = {"authId": "a3", "callbacks": [cb("TextOutputCallback", message="A code was sent to your email"),
                                          cb("HiddenValueCallback"), cb("PasswordCallback", "One Time Password", 2)]}
DONE = {"tokenId": TOKEN, "successUrl": "/enduser/?realm=/cor", "realm": "/cor"}


class Fake:
    """Replays responses in order; records every request (method, URL, headers, body)."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, dict(headers), json.loads(body) if body else None))
        status, d = self.replies.pop(0)
        return status, json.dumps(d).encode() if d is not None else b""


def run_login(fake, *, otp=lambda since: "123456", clock=lambda: 1000.0):
    seen = {}

    def otp_(since):
        seen["since"] = since
        return otp(since)
    tok = L.login(L.Http(send=fake), user=USER, password=lambda: PW, otp=otp_, clock=clock)
    return tok, seen


def test_happy_path_fills_each_step_once():
    # Regression: fields not filled by callback type (username / password / OTP in the wrong field), missing Accept-API-Version, OTP `since` not the password submission time
    fake = Fake((200, STEP_USER), (200, STEP_PW), (200, STEP_OTP), (200, DONE))
    tok, seen = run_login(fake)
    assert tok == TOKEN
    assert [c[0] for c in fake.calls] == ["POST"] * 4
    assert all(c[1] == L.AUTH_URL and c[2]["Accept-API-Version"] == "resource=2.1, protocol=1.0" for c in fake.calls)
    assert fake.calls[0][3] == {}
    assert fake.calls[1][3]["callbacks"][0]["input"][0]["value"] == USER
    assert fake.calls[2][3]["callbacks"][0]["input"][0]["value"] == PW
    assert fake.calls[3][3]["callbacks"][2]["input"][0]["value"] == "123456"
    assert seen["since"] == 1000.0


def test_password_rejected_is_password_kind_and_not_retried():
    # Regression: 401 not distinguished by step (rejected password treated as a network error -> resubmitted after backoff -> lockout)
    fake = Fake((200, STEP_USER), (200, STEP_PW), (401, {"code": 401, "message": "Login failure"}))
    with pytest.raises(L.LoginError) as e:
        run_login(fake)
    assert e.value.kind == "password"
    assert len(fake.calls) == 3
    assert PW not in str(e.value)


def test_otp_rejected_is_otp_kind():
    # Regression: rejected OTP treated as rejected password (would stop logins until the password changes)
    fake = Fake((200, STEP_USER), (200, STEP_PW), (200, STEP_OTP), (401, {"code": 401}))
    with pytest.raises(L.LoginError) as e:
        run_login(fake)
    assert e.value.kind == "otp"


def test_asked_for_password_again_stops_without_resubmitting():
    # Regression: password resubmitted when asked again in the same login (resubmit loop = lockout risk)
    fake = Fake((200, STEP_USER), (200, STEP_PW), (200, STEP_PW))
    with pytest.raises(L.LoginError) as e:
        run_login(fake)
    assert e.value.kind == "password"
    assert len(fake.calls) == 3


def test_asked_for_otp_again_stops():
    # Regression: wrong OTP -> asked again -> read another email and resubmit (two OTP emails / repeated tries)
    fake = Fake((200, STEP_USER), (200, STEP_PW), (200, STEP_OTP), (200, STEP_OTP))
    n = []
    with pytest.raises(L.LoginError) as e:
        run_login(fake, otp=lambda s: n.append(s) or "123456")
    assert e.value.kind == "otp" and len(n) == 1


def test_unknown_step_reports_shape_without_values():
    # Regression: unrecognised step filled anyway / input values leaked into alerts
    weird = {"authId": "a3", "callbacks": [cb("KbaCreateCallback", "Security question", 2)]}
    fake = Fake((200, STEP_USER), (200, STEP_PW), (200, weird))
    with pytest.raises(L.LoginError) as e:
        run_login(fake)
    assert e.value.kind == "format"
    flat = json.dumps(e.value.shape)
    assert "KbaCreateCallback" in flat and "Security question" in flat
    assert PW not in flat and USER not in flat


def test_no_otp_code_is_otp_error():
    # Regression: empty value submitted when no OTP was received
    fake = Fake((200, STEP_USER), (200, STEP_PW), (200, STEP_OTP))
    with pytest.raises(L.LoginError) as e:
        run_login(fake, otp=lambda s: None)
    assert e.value.kind == "otp" and len(fake.calls) == 3


def test_confirmation_picks_submit_not_resend():
    # Regression: confirm button picked "resend code" (an extra email on every login)
    step = {"authId": "a3", "callbacks": [cb("PasswordCallback", "Enter verification code", 2),
                                          cb("ConfirmationCallback", options=["Resend code", "Submit"], defaultOption=0)]}
    step["callbacks"][1]["input"][0]["value"] = 0
    fake = Fake((200, STEP_USER), (200, STEP_PW), (200, step), (200, DONE))
    run_login(fake)
    assert fake.calls[3][3]["callbacks"][1]["input"][0]["value"] == 1


def test_choice_picks_email():
    # Regression: SMS / default option picked when choosing the code delivery method
    step = {"authId": "a3", "callbacks": [cb("ChoiceCallback", "Send code by", 2, choices=["SMS", "Email"], defaultChoice=0)]}
    fake = Fake((200, STEP_USER), (200, step), (200, STEP_PW), (200, STEP_OTP), (200, DONE))
    run_login(fake)
    assert fake.calls[2][3]["callbacks"][0]["input"][0]["value"] == 1


def test_choice_without_email_refused():
    # Regression: no email option -> fell back to the default (SMS), code went elsewhere while waiting on Hotmail
    step = {"authId": "a3", "callbacks": [cb("ChoiceCallback", "Send code by", 2, choices=["SMS", "Voice"], defaultChoice=0)]}
    fake = Fake((200, STEP_USER), (200, step))
    with pytest.raises(L.LoginError) as e:
        run_login(fake)
    assert e.value.kind == "format" and len(fake.calls) == 2


def test_two_inputs_of_same_kind_in_one_step_refused():
    # Regression: two OTP fields in one step -> read two emails, submit twice; both password fields filled
    two = {"authId": "a3", "callbacks": [cb("PasswordCallback", "One Time Password", 2), cb("PasswordCallback", "Verification code", 3)]}
    n = []
    fake = Fake((200, STEP_USER), (200, STEP_PW), (200, two))
    with pytest.raises(L.LoginError) as e:
        run_login(fake, otp=lambda s: n.append(s) or "123456")
    assert e.value.kind == "format" and n == []


def test_non_object_callback_is_format_error():
    # Regression: a null inside callbacks -> unhandled exception escapes the login (no backoff bookkeeping)
    odd = {"authId": "a2", "callbacks": [cb("PasswordCallback", "Password", 1), None]}
    with pytest.raises(L.LoginError) as e:
        run_login(Fake((200, STEP_USER), (200, odd)))
    assert e.value.kind == "format"


def test_username_asked_again_before_password_is_not_bad_password():
    # Regression: asked for the username again before the password was ever submitted, recorded as "password rejected" (watch would stop logging in until Alex changes a password that is actually fine)
    with pytest.raises(L.LoginError) as e:
        run_login(Fake((200, STEP_USER), (200, STEP_USER)))
    assert e.value.kind == "format"
    with pytest.raises(L.LoginError) as e:
        run_login(Fake((200, STEP_USER), (200, STEP_PW), (200, STEP_USER)))
    assert e.value.kind == "password"


@pytest.mark.parametrize("t,prompt", [("ValidatedCreatePasswordCallback", "Password"), ("PasswordCallback", "New Password"),
                                      ("PasswordCallback", "Confirm password")])
def test_create_password_step_is_not_filled(t, prompt):
    # Regression: "set new password / confirm password" fields filled as the login password (current password submitted as a new one)
    new = {"authId": "a2", "callbacks": [cb(t, prompt, 1)]}
    fake = Fake((200, STEP_USER), (200, new))
    with pytest.raises(L.LoginError) as e:
        run_login(fake)
    assert e.value.kind == "format" and len(fake.calls) == 2 and PW not in json.dumps(fake.calls)


@pytest.mark.parametrize("t,bad", [("ChoiceCallback", {"output": 5}), ("PasswordCallback", {"input": {"name": "IDToken1"}}),
                                   ("PasswordCallback", {"input": 7})])
def test_odd_output_or_input_shape_is_format_error(t, bad):
    # Regression: output / input not a list -> TypeError / KeyError escapes the login (no backoff, no alert)
    step = {"authId": "a2", "callbacks": [{**cb(t, "Password", 1), **bad}]}
    with pytest.raises(L.LoginError) as e:
        run_login(Fake((200, STEP_USER), (200, step)))
    assert e.value.kind == "format"


def test_token_after_last_allowed_step_is_taken():
    # Regression: tokenId returned after the MAX_STEPS-th step still reported as "too many steps" (no token, no logout)
    go = {"authId": "a9", "callbacks": [cb("ConfirmationCallback", options=["Continue"], defaultOption=0)]}
    go["callbacks"][0]["input"][0]["value"] = 0
    fake = Fake((200, STEP_USER), (200, STEP_PW), (200, STEP_OTP), *[(200, go)] * (L.MAX_STEPS - 3), (200, DONE))
    tok, _ = run_login(fake)
    assert tok == TOKEN
    fake = Fake((200, STEP_USER), (200, STEP_PW), (200, STEP_OTP), *[(200, go)] * (L.MAX_STEPS - 2))
    with pytest.raises(L.LoginError) as e:
        run_login(fake)
    assert e.value.kind == "format"


def test_bad_token_rejected():
    # Regression: a tokenId containing a newline used as a request header
    fake = Fake((200, STEP_USER), (200, STEP_PW), (200, STEP_OTP), (200, {"tokenId": "abc\r\nX-Evil: 1"}))
    with pytest.raises(L.LoginError) as e:
        run_login(fake)
    assert e.value.kind == "format"


def test_server_error_is_http_kind():
    # Regression: 5xx treated as rejected password (logins stop until the password changes)
    fake = Fake((200, STEP_USER), (200, STEP_PW), (503, None))
    with pytest.raises(L.LoginError) as e:
        run_login(fake)
    assert e.value.kind == "http"


def test_url_allowlist():
    # Regression: allow-list relaxed (tokenId / password sent to another host)
    for bad in ("http://login.city.example/x", "https://evil.example.com/x", "https://login.city.example:8443/x",
                "https://u:p@api.city.example/x"):
        with pytest.raises(L.LoginError):
            L.check_url(bad)
    L.check_url(L.ACTIVITIES_URL)


def test_activities_sends_raw_token_and_maps_errors():
    # Regression: Authorization prefixed (a CorCustomer prefix returns 401 live) / 401 treated as a network error
    fake = Fake((200, [{"CourseBarcodeNumber": "1"}]))
    assert L.activities(L.Http(send=fake), TOKEN) == [{"CourseBarcodeNumber": "1"}]
    m, url, h, _ = fake.calls[0]
    assert (m, url, h["Authorization"]) == ("GET", L.ACTIVITIES_URL, TOKEN)
    with pytest.raises(L.LoginError) as e:
        L.activities(L.Http(send=Fake((401, None))), TOKEN)
    assert e.value.kind == "api"
    with pytest.raises(L.LoginError) as e:
        L.activities(L.Http(send=Fake((200, None))), TOKEN)
    assert e.value.kind == "api"


def test_activities_400_logs_redacted_body_and_request_shape():
    # Red if: a 400 logs only the status / request header values, credentials or personal data in the response get logged.
    reply = {"error": "Missing parameter: calendarRange", "clientName": "Example Child",
             "detail": f"Rejected {TOKEN} for {USER}",
             "echo": {"password": PW, "verificationCode": "135790", "cookie": {"sid": "private-cookie"}}}
    logs = []
    with pytest.raises(L.LoginError, match="HTTP 400") as e:
        L.activities(L.Http(send=Fake((400, reply))), TOKEN, log=logs.append)
    assert e.value.kind == "api"
    [line] = logs
    assert all(part in line for part in ("GET", L.ACTIVITIES_URL, "Accept", "Authorization", "Missing parameter: calendarRange"))
    assert all(secret not in line for secret in (TOKEN, USER, PW, "Example Child", "135790", "private-cookie"))


@pytest.mark.parametrize("status", [400, 503])
def test_only_activities_400_logs_text_body(status):
    # Red if: plain text from a proxy is dropped / bodies of other failures are logged / a multi-line response becomes several log lines.
    raw = ("Bad request: header absent\r\nsecret=private-value\n" + "x " * 800).encode()
    logs = []
    with pytest.raises(L.LoginError, match=f"HTTP {status}"):
        L.activities(L.Http(send=lambda *args: (status, raw)), TOKEN, log=logs.append)
    if status == 503:
        assert logs == []
    else:
        [line] = logs
        assert "Bad request: header absent" in line and "private-value" not in line
        assert "\n" not in line and len(line) < 1500


def test_session_logs_out_even_when_fetch_fails():
    # Regression: no logout when fetching fails (session lingers until idle expiry)
    fake = Fake((200, STEP_USER), (200, STEP_PW), (200, STEP_OTP), (200, DONE), (200, {"result": "Successfully logged out"}))

    def boom(h, t):
        raise L.LoginError("x", "api")
    with pytest.raises(L.LoginError):
        L.session(boom, user=USER, password=lambda: PW, otp=lambda s: "123456", http=L.Http(send=fake))
    m, url, h, _ = fake.calls[-1]
    assert url == L.LOGOUT_URL and h[L.COOKIE] == TOKEN


def test_password_only_on_server_and_never_in_error():
    # Regression: password read from the secret store when not on the server (password pulled to another machine) / exception text contains the secret
    got = []
    with pytest.raises(L.LoginError) as e:
        L.read_password(host_id=lambda: "mac", get=lambda n: got.append(n) or PW)
    assert e.value.kind == "secret" and got == []
    assert L.read_password(host_id=lambda: "server", get=lambda n: PW) == PW

    def boom(n):
        raise RuntimeError("db said " + PW)
    with pytest.raises(L.LoginError) as e:
        L.read_password(host_id=lambda: "server", get=boom)
    assert PW not in str(e.value)
    with pytest.raises(L.LoginError):
        L.read_password(host_id=lambda: "server", get=lambda n: "two\nlines")


def test_password_digest_never_raises():
    # Regression: sha lookup error raises (whole run crashes, the rejected-password stop no longer works)
    def boom(n):
        raise RuntimeError("down")
    assert L.password_digest(boom) == ""
    assert L.password_digest(lambda n: "abc") == "abc"
