# -*- coding: utf-8 -*-
"""gideon.actionlinks: action links in notifications — unwrap tracking redirects, filter unsubscribe / mailto / logo,
attach to to-dos, keep credential links out of groups. To-do fixtures are Chinese family-facing text by design."""
from __future__ import annotations

from gideon import actionlinks as AL

SIGNUP = "https://www.signupgenius.com/go/EXAMPLE-0000-campus"
AWS = ("https://track.example.net/L0/https:%2F%2Fwww.signupgenius.com%2Fgo%2FEXAMPLE-0000-campus"
       "/1/010d01a2514cc34b-ef0c320a-52c8-47d7-85c9-b55bc47baac5-000000/LmA4TlCsN76yo496pXpwEUVIhbI=258")
AWS_UNSUB = ("https://track.example.net/L0/https:%2F%2Fexs.schoolportal.example%2Fannouncements%2Finbox"
             "/1/010d01a2514cc34b-ef0c320a-52c8-47d7-85c9-b55bc47baac5-000000/yGSuP-6FXuCkORQYGugRfT8kuIA=258")
# every <a> from a real school reminder mail, verbatim; plus one logo-only link
EXS_HTML = (f'<p>Email: <a href="mailto:boardclerk@portal.exampleschool.example">boardclerk@portal.exampleschool.example</a></p>'
            f'<a href="mailto:boardclerk@portal.exampleschool.example" style="x">Reply</a><p>Dear EXS Families,</p>'
            f'<p><a style="color: #e03e2d;" href="{AWS}">SIGN-UP FOR CAMPUS FACILITY PLANNING UPDATE</a></p>'
            f'<a href="https://exs.example.ca"><img src="https://exs.example.ca/logo.png"></a>'
            f'<a href="{AWS_UNSUB}">Unsubscribe</a>')


def test_awstrack_l0_unwrapped_to_real_address():
    # Red if: awstrack.me /L0/<urlencoded> is not unwrapped (the tracking URL is sent), or unwrapped to the wrong level (with the /1/<id>/<sig> tail)
    assert AL.unwrap(AWS) == SIGNUP


def test_query_redirects_unwrapped_and_plain_urls_untouched():
    # Red if: Google / Outlook safelinks / Facebook redirects are not unwrapped; or a normal page with ?redirect= is treated as a redirect
    assert AL.unwrap("https://www.google.com/url?q=https%3A%2F%2Fx.org%2Fform&sa=D") == "https://x.org/form"
    assert AL.unwrap("https://nam12.safelinks.protection.outlook.com/?url=https%3A%2F%2Fy.org%2Fpay&data=1") == "https://y.org/pay"
    assert AL.unwrap("https://l.facebook.com/l.php?u=https%3A%2F%2Fz.org%2F&h=AT") == "https://z.org/"
    plain = "https://shop.example.com/account?redirect=https://shop.example.com/cart"
    assert AL.unwrap(plain) == plain


def test_exs_mail_keeps_only_signup_link():
    # Red if: mailto / Reply / logo-only image / unsubscribe (tracking-wrapped, recognized by text) are sent as links; or SIGN-UP is lost / not recognized as an action
    got = AL.collect(EXS_HTML)
    assert [(ln.text, ln.url, ln.action, ln.private) for ln in got] == \
        [("SIGN-UP FOR CAMPUS FACILITY PLANNING UPDATE", SIGNUP, True, False)]


def test_plain_text_urls_collected_and_deduped_with_html():
    # Red if: bare URLs in plain-text-only mail are not extracted; the same URL in HTML + text counts twice; trailing punctuation sticks to the URL
    got = AL.collect(f'<a href="{AWS}">Sign up here</a>', f"Sign up: {SIGNUP}. Or https://x.org/form,")
    assert [ln.url for ln in got] == [SIGNUP, "https://x.org/form"]
    assert got[0].text == "Sign up here"


def test_social_footer_and_view_in_browser_dropped():
    # Red if: footer social icons / "View in browser" / privacy terms are treated as action links
    html = ('<a href="https://facebook.com/exs">Facebook</a><a href="https://x.org/v">View this email in your browser</a>'
            '<a href="https://x.org/privacy">Privacy Policy</a><a href="https://x.org/e/1">View event details</a>')
    assert [ln.url for ln in AL.collect(html)] == ["https://x.org/e/1"]


def test_private_links_detected():
    # Red if: personal links with token / email params / random invoice strings are not recognized (would reach the family group); or a public signup page is treated as private
    assert AL.is_private("https://pay.example.com/invoice/8f3KzQ2mX9pLr7Tn")
    assert AL.is_private("https://x.org/rsvp?token=abc123")
    assert AL.is_private("https://x.org/form?email=alex%40example.com")
    assert not AL.is_private(SIGNUP)
    assert not AL.is_private("https://x.org/payment-info")


def test_attach_puts_link_into_click_todo_and_strips_mail_reference():
    # Red if: a to-do only says "click SIGN-UP in the mail" without the URL; or a URL already given is repeated in the links section
    s, held = AL.attach({"todo": ["点邮件里的 SIGN-UP 链接报名", "12 月 9 日 6:30 参加说明会"], "links": [AWS]}, AL.collect(EXS_HTML))
    assert s["todo"][0] == f"点 SIGN-UP 链接报名 {SIGNUP}"
    assert s["todo"][1] == "12 月 9 日 6:30 参加说明会"
    assert s["_link_rows"] == [] and held == []


def test_attach_drops_invented_links_and_lists_action_links():
    # Red if: invented / corrupted URLs (not in the source) are sent; or action links are missing from the links section when the model picked none
    links = AL.collect('<a href="https://x.org/reg">Register now</a><a href="https://x.org/about">About us</a>')
    s, _ = AL.attach({"todo": ["报名 https://x.org/reg-typo"], "links": ["https://evil.example/phish"]}, links)
    assert s["todo"] == ["报名 https://x.org/reg"]                 # bad URL removed; the real one re-added by matching 报名 (sign up) ↔ Register
    assert s["links"] == [] and s["_link_rows"] == []
    s2, _ = AL.attach({"todo": [], "links": ["https://x.org/about"]}, links)
    assert s2["_link_rows"] == [("About us", "https://x.org/about"), ("Register now", "https://x.org/reg")]


def test_attach_for_group_holds_private_links():
    # Red if: a token invoice link reaches the group body / to-dos (private links go to Alex only, never a group)
    links = AL.collect('<a href="https://pay.example.com/invoice/8f3KzQ2mX9pLr7Tn">Pay invoice</a>'
                       '<a href="https://x.org/menu">View menu</a>')
    s, held = AL.attach({"todo": ["点链接付款"], "links": ["https://pay.example.com/invoice/8f3KzQ2mX9pLr7Tn"]}, links,
                        allow_private=False)
    assert "invoice" not in repr(s)
    assert s["todo"] == ["点链接付款"]                             # ⛔ do not fall back to putting "View menu" on the payment to-do
    assert [ln.url for ln in held] == ["https://pay.example.com/invoice/8f3KzQ2mX9pLr7Tn"]
    s2, held2 = AL.attach({"todo": ["点链接付款"], "links": []}, links, allow_private=True)
    assert s2["todo"] == ["点链接付款 https://pay.example.com/invoice/8f3KzQ2mX9pLr7Tn"] and held2 == []


def test_rows_text_keeps_spaces_around_url():
    # Red if: a URL touching full-width punctuation is not linkified by Feishu
    assert AL.rows_text([("Sign up", SIGNUP), ("", "https://x.org")]) == f"· Sign up: {SIGNUP}\n· https://x.org"


def test_attach_resolves_model_tracking_link_to_real_one():
    # Red if: the model copies a tracking URL from the HTML-to-text and attach compares without unwrapping → dropped as invented, or sent as the tracking URL
    trk = "https://www.google.com/url?q=https%3A%2F%2Fexs.example.ca%2Fcampus-plan&sa=D"
    links = AL.collect(f'<a href="{trk}">Campus plan</a>')      # not an action link: only enters the links section if the model picked it
    s, _ = AL.attach({"todo": ["12 月 9 日参加说明会"], "links": [trk]}, links)
    assert s["links"] == ["https://exs.example.ca/campus-plan"]
    assert s["_link_rows"] == [("Campus plan", "https://exs.example.ca/campus-plan")]


def test_todo_url_spaced_from_fullwidth_punctuation():
    # Red if (replay of real model output): in "登记:https://…。" the full-width period sticks to the URL / it is not linkified
    s, _ = AL.attach({"todo": [f"如打算参加\uff0c先在报名页登记\uff1a{SIGNUP}\u3002"], "links": []}, AL.collect(EXS_HTML))
    assert s["todo"] == [f"如打算参加\uff0c先在报名页登记\uff1a {SIGNUP} \u3002"]
    # ASCII : , ; are part of URLs (port / query string), ⛔ never split
    assert AL._spaced("看 https://x.org:8080/a?b=1,2;c=3 和") == "看 https://x.org:8080/a?b=1,2;c=3 和"


# ---------------------------------------------------------------- review round 1

def test_malformed_and_path_only_redirects():
    # Red if: a malformed URL (unclosed [) makes unwrap / collect raise; ?url= on ordinary /r, /out paths is treated as a redirect
    assert AL.unwrap("https://[bad/x") == "https://[bad/x"
    assert AL.collect('<a href="https://[bad/x">Register</a>') == []
    page = "https://school.example.org/out?url=https://other.example.org/x"
    assert AL.unwrap(page) == page


def test_private_fragment_and_userinfo():
    # Red if: #access_token=… login links or https://user:pw@host are sent to a group as public links
    assert AL.is_private("https://x.org/login#access_token=abc")
    assert AL.is_private("https://bob:pw@x.org/files")


def test_anchor_text_cannot_smuggle_links():
    # Red if: Markdown links / another URL inside anchor text become a different clickable link in the Feishu card, bypassing the URL check
    got = AL.collect('<a href="https://x.org/reg">[Register](https://evil.example/p) now https://evil.example/q</a>')
    assert got[0].text == "Register now" and "evil" not in AL.rows_text([(got[0].text, got[0].url)])


def test_norm_keeps_path_case_and_trailing_differences():
    # Red if: two signup forms differing only in path case are treated as one and the model's pick is swapped
    links = AL.collect('<a href="https://x.org/go/AbC">Sign up A</a><a href="https://x.org/go/abc">Sign up B</a>')
    assert len(links) == 2
    s, _ = AL.attach({"todo": [], "links": ["https://x.org/go/abc"]}, links)
    assert s["links"][0] == "https://x.org/go/abc"


def test_tied_candidates_not_guessed():
    # Red if: two bills both anchored "Pay invoice" — the payment to-do gets the first one at random
    links = AL.collect('<a href="https://x.org/a">Pay invoice</a><a href="https://x.org/b">Pay invoice</a>')
    s, _ = AL.attach({"todo": ["点链接付款"], "links": []}, links)
    assert s["todo"][0] == "点链接付款"


def test_group_scrubs_private_from_all_fields_and_holds_unpicked():
    # Red if: credential links repeated in summary / key points / calendar notes reach the group; a private invoice neither picked nor in a to-do is silently dropped in group mode (Alex never gets it)
    pay = "https://pay.example.com/invoice/8f3KzQ2mX9pLr7Tn"
    links = AL.collect(f'<a href="{pay}">Pay invoice</a><a href="https://x.org/menu">View menu</a>')
    s, held = AL.attach({"summary": f"账单见 {pay}", "key": [f"付款 {pay}"], "calendar": {"notes": pay}, "todo": [], "links": []},
                        links, allow_private=False)
    assert pay not in repr(s)
    assert [ln.url for ln in held] == [pay]


def test_mask_private_for_model_prompt():
    # Red if: credential URLs in plain text are handed verbatim to the model chain (which may fall back to the cloud)
    t = AL.mask_private("付款:https://pay.example.com/invoice/8f3KzQ2mX9pLr7Tn。报名 https://x.org/reg")
    assert "8f3KzQ2" not in t and "https://x.org/reg" in t


def test_group_holds_private_action_link_nobody_mentioned():
    # Red if: in group mode a private invoice not mentioned by the model / to-dos is silently dropped (neither in the group nor in Alex's DM)
    pay = "https://pay.example.com/invoice/8f3KzQ2mX9pLr7Tn"
    _, held = AL.attach({"todo": [], "links": []}, AL.collect(f'<a href="{pay}">Pay invoice</a>'), allow_private=False)
    assert [ln.url for ln in held] == [pay]


# ---------------------------------------------------------------- review round 2

def test_parentheses_inside_url_and_unbalanced_tail():
    # Red if: ASCII parentheses cut the URL before ( (the sig in the tail is missed); a trailing ) sticks to the URL
    assert AL.bare_urls("见 https://x.org/reset(v2)?sig=abc 和 (https://y.org/a).") == ["https://x.org/reset(v2)?sig=abc", "https://y.org/a"]
    assert "sig=abc" not in AL.mask_private("重置 https://x.org/reset(v2)?sig=abc 吧")


def test_signed_tracking_url_masked_even_if_target_public():
    # Red if: a tracking URL that itself carries a personal signature (?token=) and points to a public page — only the unwrapped URL is checked and the signed original reaches the prompt / group
    trk = "https://click.example.com/r?url=https%3A%2F%2Fx.org%2Fevent&token=abc123"
    assert "abc123" not in AL.mask_private(f"详情 {trk}")
    s, _ = AL.attach({"summary": f"详情 {trk}", "todo": [], "links": []}, [], allow_private=False)
    assert "abc123" not in s["summary"]


def test_plain_text_link_gets_context_as_anchor():
    # Red if: a bare URL in plain-text mail has no anchor text, is not recognized as an action, and the payment to-do cannot match the only payment URL
    got = AL.collect("", "Hi,\nPay here: https://pay.example.com/invoice/8f3KzQ2mX9pLr7Tn\nThanks")
    assert got[0].text == "Pay here" and got[0].action
    s, _ = AL.attach({"todo": ["请付款"], "links": []}, got)
    assert s["todo"] == ["请付款 https://pay.example.com/invoice/8f3KzQ2mX9pLr7Tn"]


def test_spacing_never_splits_embedded_url():
    # Red if: a space is inserted before an embedded return URL (?next=https://…), breaking the link in two
    u = "https://x.org/login?next=https://x.org/form"
    assert AL._spaced(f"登记 {u}") == f"登记 {u}"
    assert AL._spaced(f"登记：{u}") == f"登记： {u}"


def test_l0_only_at_path_start():
    # Red if: an ordinary page whose path / query happens to contain /L1/https:… is treated as a redirect and another URL is pushed
    u = "https://x.org/docs?ref=/L1/https:%2F%2Fevil.example%2Fp/1"
    assert AL.unwrap(u) == u



# ---------------------------------------------------------------- post-commit review

def test_fragment_route_signature_is_private():
    # Red if: the signature in an SPA route #/login?sig=… is missed and the link reaches the model / group as public
    assert AL.is_private("https://app.example.com/#/login?sig=abc123")


def test_google_redirect_needs_domain_boundary():
    # Red if: notgoogle.com/url?q=… is treated as a Google redirect and another site's URL is pushed
    u = "https://notgoogle.com/url?q=https%3A%2F%2Fevil.example%2F"
    assert AL.unwrap(u) == u
    assert AL.unwrap("https://www.google.com/url?q=https%3A%2F%2Fx.org%2F") == "https://x.org/"


def test_named_private_link_not_replaced_by_public_guess():
    # Red if: after a private bill URL named in a to-do is pulled out, a public "View" link is guessed and put in its place (wrong target)
    pay = "https://pay.example.com/invoice/8f3KzQ2mX9pLr7Tn"
    links = AL.collect(f'<a href="{pay}">Bill</a><a href="https://x.org/menu">View menu</a>')
    s, held = AL.attach({"todo": [f"查看账单 {pay}"], "links": []}, links, allow_private=False)
    assert s["todo"] == ["查看账单"] and [ln.url for ln in held] == [pay]
