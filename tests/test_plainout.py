# -*- coding: utf-8 -*-
"""The "plain language" exit gate covers push bodies / bot replies. Replays three real-world shapes; removing the
gate fails these tests. Chinese strings are gate inputs/outputs (Chinese by design)."""
from __future__ import annotations

import pytest

from gideon import plainout as P
from gideon.connectors import notify as N

SAMPLES = {
    "netsec": ("家庭网络需复核", "swscan: 10.0.1.7 命中 GHSA-xxxx-1234,见 /home/alex/services/home-network-monitor/report.json,unconverged"),
    "dispatch": ("跑完了", "dispatch bl-8c70118e verified:tests/test_lark_cards.py::test_row_tag_b 绿,Qwen 审稿通过 run_dispatch()"),
    "klasso": ("Klasso 总结", "今天 Mia 画了画。详见 ~/cache/klasso/2026-11-03.json 与 CVE-2026-1234"),
}


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.delenv(P.OFF_ENV, raising=False)


@pytest.mark.rule_fixture("safety.plain-output")
@pytest.mark.parametrize("k", SAMPLES)
def test_replay_gate_gives_three_part_plain(k):
    title, body = SAMPLES[k]
    assert P.problem(body) is not None            # deliberately non-compliant: original is not plain language
    out = P.gate(body, title=title, rewrite=lambda _p: "")     # model rewrite fails -> code template
    assert P.problem(out) is None
    assert out.startswith("结论:") and "要你做什么:" in out
    secs, _ = P.split(out)
    for h in P.HEADS:
        assert not P.JARGON_RE.search(secs[h]) and not P.INTERNAL_RE.search(secs[h])


def test_gate_uses_model_rewrite_when_good():
    good = "结论:没事。\n发生了什么:查过了。\n要你做什么:不用你做"
    assert P.gate("乱七八糟 GHSA-1", title="t", rewrite=lambda _p: good) == good


def test_gate_passes_compliant_and_off(monkeypatch):
    ok = "结论:好了。\n发生了什么:修完了。\n要你做什么:不用你做"
    assert P.gate(ok, rewrite=lambda _p: 1 / 0) == ok
    monkeypatch.setenv(P.OFF_ENV, "off")
    assert P.gate("GHSA-1 raw") == "GHSA-1 raw"


def test_owner_push_body_goes_through_gate(monkeypatch):
    seen = {}
    monkeypatch.setattr(P, "default_rewrite", lambda: (lambda _p: ""))
    monkeypatch.setattr(N, "send", lambda ctx, title, body, **kw: seen.update(body=body) or {"ok": True})
    monkeypatch.setattr(N, "_recent_duplicate", lambda *a, **k: None)
    title, body = SAMPLES["netsec"]
    N.owner_push({"title": title, "body": body}, object())
    assert seen["body"].startswith("结论:") and "GHSA" not in seen["body"].split("细节:")[0]


# ---- family-content pushes must not say "not a problem / not a fault / all normal"

@pytest.mark.parametrize("bad", ["不是问题", "不是故障", "一切正常", "没有问题"])
def test_family_push_conclusion_ban_phrases_blocked(bad):
    # Fails if: the family check is removed -> these phrases pass through
    txt = f"结论:{bad},老师发了一条动态\n发生了什么:有一张照片\n要你做什么:不用你做"
    assert P.problem(txt) is None                       # ordinary (system) pushes are unaffected
    assert bad in (P.problem(txt, family=True) or "")


def test_family_gate_rewrites_and_template_never_says_ban_phrase():
    bad = "结论:不是问题,老师发了空动态\n发生了什么:只有一张照片\n要你做什么:不用你做"
    seen = []

    def rw(prompt):
        seen.append(prompt)
        return "结论:老师发了 Mia 的一张照片\n发生了什么:照片里她在画画\n要你做什么:不用你做"
    out = P.gate(bad, title="Klasso", rewrite=rw, family=True)
    assert "不是问题" not in out and "老师发了 Mia" in out and "不是故障" in seen[0]
    out2 = P.gate(bad, title="Klasso", rewrite=lambda _p: "", family=True)
    assert not P.FAMILY_BAN_RE.search(out2)


def test_internal_codes_and_hashes_count_as_jargon_but_ticket_ids_do_not():
    # Snake_case code names and hashes once leaked verbatim into a card. Fails if JARGON_RE loses the snake_case / hash branches
    assert P.problem("结论:卡住了\n发生了什么:service_stale 没过\n要你做什么:不用你做") is not None
    assert P.problem("结论:卡住了\n发生了什么:跑的是8a388f1c\n要你做什么:不用你做") is not None
    assert P.problem("结论:bl-a7ba0de6 卡住了\n发生了什么:等了 600 秒\n要你做什么:不用你做") is None
    assert P.scrub("常驻服务:service_stale feishu-bot 跑的是 8a388f1c") == "常驻服务: feishu-bot 跑的是"
    assert P.problem("结论:卡住了\n发生了什么:留着:/home/alex/x\n要你做什么:不用你做") is not None     # path after a full-width colon
    assert P.problem("结论:卡住了\n发生了什么:看 bin/gideon-dev\n要你做什么:开/关都行") is not None    # relative path
    assert P.problem("结论:好了\n发生了什么:灯可以开/关\n要你做什么:不用你做") is None                 # Chinese slash does not count


# Regression: the original was a three-way guess (phone offline), and the rewrite invented "confirmed ... not a router
# or network problem" before pushing it.
ORIG_1115 = "手机连不上了:手机不在网络上(No route to host):没电 / 关机 / 掉 Wi-Fi / 换了 IP。2026-11-15 20:50:02 MST。"
BAD_1115 = ("结论:查清楚了,手机跟家里网络完全断开了,不是路由器或网络本身的问题。\n"
            "发生了什么:系统找不到手机,最可能是手机没电、关机、或者 Wi-Fi 掉了。\n"
            "要你做什么:看一眼手机是不是没电了或 Wi-Fi 断了,重新连上就行。\n"
            "细节:发现时间 2026-11-15 20:50 MST。")


def test_rewrite_that_turns_guess_into_certainty_is_rejected():
    # Fails if: facts_problem stops blocking certainty phrases absent from the original
    assert "定论" in P.facts_problem(ORIG_1115, BAD_1115)
    good = BAD_1115.replace("查清楚了,手机跟家里网络完全断开了,不是路由器或网络本身的问题", "手机连不上了,可能没电、关机或掉了 Wi-Fi")
    assert P.facts_problem(ORIG_1115, good) is None
    # certainty already present in the original is not blocked
    assert P.facts_problem("已查明:证书过期。", "结论:已查明是证书过期。") is None
    # a rewrite dropping the negation of "不确定是" ("not sure it is") adds certainty and must be blocked; fails if CERTAIN_RE ignores preceding negations
    assert "定论" in (P.facts_problem("还不确定是路由器的事。", "结论:确定是路由器的事。") or "")
    assert P.facts_problem("还不确定是路由器的事。", "结论:还不确定是路由器的事。") is None


def test_plainify_skips_certainty_rewrite_to_next_tier():
    # tier 1 invents certainty -> rejected, tier 2 used; fails if plainify accepts BAD_1115
    outs = iter([BAD_1115, BAD_1115.replace("查清楚了,手机跟家里网络完全断开了,不是路由器或网络本身的问题",
                                            "手机连不上了,可能没电、关机或掉了 Wi-Fi")])
    got = P.plainify(ORIG_1115, rewrite=lambda prompt: next(outs))
    assert "查清楚" not in got and "可能没电" in got
    assert "查没查清楚" not in P.REWRITE_PROMPT


# ---------------------------------------------------------------- links
SIGNUP = "https://www.signupgenius.com/go/EXAMPLE-0000-campus"
MAIL = ("来自:Board Clerk <noreply@schoolportal.example>\nEXS 提醒 12 月 9 日晚的校园规划说明会。\n"
        f"要你做:\n· 点 SIGN-UP 报名 {SIGNUP}\n链接:\n· Campus plan: https://exs.example.ca/plan?a=1")


def test_url_in_section_is_not_jargon():
    # Fails if: URLs are treated as technical paths -> the whole push is rewritten / falls back and links are moved or dropped
    ok = f"结论:EXS 说明会提醒\n发生了什么:12 月 9 日晚开说明会\n要你做什么:点 SIGN-UP 报名 {SIGNUP}"
    assert P.problem(ok) is None
    assert P.problem("结论:x\n发生了什么:改了 /home/alex/a/b\n要你做什么:不用你做") is not None   # real paths are still blocked


def test_rewrite_cannot_invent_or_alter_links_and_lost_links_come_back():
    # Fails if: a rewrite with an invented / corrupted URL is sent; or the rewrite drops the original sign-up URL
    bad = f"结论:说明会\n发生了什么:12 月 9 日\n要你做什么:报名 {SIGNUP}-x"
    good = "结论:EXS 校园规划说明会\n发生了什么:12 月 9 日晚开会\n要你做什么:去报名"
    seen = []

    def rw(prompt):
        seen.append(prompt)
        return bad if len(seen) == 1 else good
    out = P.gate(MAIL, title="t", rewrite=rw)
    assert len(seen) == 2 and "多出了原文没有的链接" in seen[1]
    assert out.startswith(good) and out.endswith(f"链接: {SIGNUP} https://exs.example.ca/plan?a=1")


def test_template_fallback_keeps_full_links_without_stubs():
    # Fails if: the fallback template leaves half a URL ("https:/") or drops it
    out = P.gate(MAIL, title="EXS 说明会", rewrite=lambda p: "")
    assert "https:/ " not in out and not out.rstrip().endswith("https:/")
    assert out.splitlines()[-1] == f"链接: {SIGNUP} https://exs.example.ca/plan?a=1"



def test_rewrite_keeping_link_with_digits_is_accepted():
    # Fails if: a rewrite keeping a URL containing digits verbatim gets rejected because those digits count as "new
    # facts", pushing every email notification with a link down to the fallback template
    good = f"结论:EXS 校园规划说明会\n发生了什么:12 月 9 日晚开会\n要你做什么:点 SIGN-UP 报名 {SIGNUP}"
    seen = []
    out = P.gate(MAIL, title="t", rewrite=lambda p: seen.append(p) or good)
    assert len(seen) == 1 and out.startswith(good)



def test_url_with_internal_word_still_passes():
    # Fails if: reviewer / codex inside a URL makes the whole text count as "internal process words" and go to a model
    # rewrite (which would send DM credentials out with the rewrite)
    ok = "结论:有个链接\n发生了什么:学校发的\n要你做什么:点 https://x.org/reviewer/form?id=12"
    assert P.problem(ok) is None
