# -*- coding: utf-8 -*-
"""Lark rendering layer. Each comment states which change would make it fail.
Chinese strings are model replies / inputs for the family (test data)."""
import json

from gideon import lark_render as LR
from gideon.connectors.feishu import Feishu, FeishuError

HEADACHE = ("Alex,听起来你不太舒服 🤒\n\n**先这样照顾自己:**\n- 多喝温水 💧\n- 早点休息 🛌\n\n"
            "要是发烧或者喘不上气,[马上联系医生](https://example.com/doctor)。")
SCHEDULE = ("## 本周排期\n\n| 日期 | 事项 |\n| --- | --- |\n| 周一 | 钢琴课 🎹 |\n| 周三 | 芭蕾 |\n\n细节:来自家庭日历")


def test_short_chat_is_text_without_symbols():
    # Fails if strip_md is removed (** left in plain text)
    chain = LR.render("好的 **Alex**,我记下了")
    assert chain[0][0] == "text"
    assert json.loads(chain[0][1])["text"] == "好的 Alex,我记下了"


def test_headache_replay_is_post_md_no_raw_symbols_in_fallback():
    # Replay of a real care-advice reply: bold / list / link -> post (md); the downgraded text must not contain ** or "- "
    chain = LR.render(HEADACHE)
    assert chain[0][0] == "post"
    assert json.loads(chain[0][1])["zh_cn"]["content"][0][0]["tag"] == "md"
    txt = json.loads(chain[-1][1])["text"]
    assert chain[-1][0] == "text" and "**" not in txt and "](" not in txt and "\n- " not in txt
    assert "🤒" in txt


def test_table_becomes_card_table_component():
    # Fails if table detection / rendering is removed (no table component, table degrades to post)
    chain = LR.render(SCHEDULE)
    assert [t for t, _ in chain] == ["interactive", "post", "text"]
    card = json.loads(chain[0][1])
    assert card["schema"] == "2.0"
    tags = [e["tag"] for e in card["body"]["elements"]]
    assert "table" in tags and "collapsible_panel" in tags
    tbl = next(e for e in card["body"]["elements"] if e["tag"] == "table")
    assert [c["display_name"] for c in tbl["columns"]] == ["日期", "事项"] and len(tbl["rows"]) == 2
    assert card["header"]["title"]["content"] == "本周排期"


def test_tone_colors():
    # urgent content -> red header; system bot default blue; Elsa teal
    assert LR.tone_for("🔴 紧急告警") == "red"
    assert LR.tone_for("没事", "system") == "blue"
    assert LR.tone_for("没事", "elsa") == "turquoise"


def test_check_rejects_leftover_markdown_and_oversize():
    # Fails if check lets leftover symbols / oversized cards through
    assert LR.check("text", json.dumps({"text": "**x**"})) is not None
    assert LR.check("interactive", json.dumps({"x": "a" * 31000})) is not None
    assert LR.check("text", json.dumps({"text": "好"})) is None


def test_prompt_block_has_guide_and_persona():
    # Fails if the injected prompt content is removed
    assert "Markdown" in LR.prompt_block("elsa") and "Elsa" in LR.prompt_block("elsa")
    assert "不卖萌" in LR.prompt_block("system")


class FakeHttp:
    def __init__(self, reject=()):
        self.reject, self.sent = set(reject), []

    def __call__(self, method, url, headers, body, timeout=20):
        if "tenant_access_token" in url:
            return {"code": 0, "tenant_access_token": "t", "expire": 3600}
        self.sent.append((url, body))
        if body["msg_type"] in self.reject:
            return {"code": 230099, "msg": "bad content"}
        return {"code": 0, "data": {"message_id": "om_1", "thread_id": "th_1"}}


def mk(http, style=""):
    return Feishu(secret_fn=lambda: "s", http=http, style=style)


def test_all_exits_use_render_and_degrade():
    # reply / DM / group outlets all go through the renderer; card rejected -> post -> text, nothing lost; fails if any outlet bypasses it
    for call in (lambda f: f.reply_text("om_0", SCHEDULE, key="k"),
                 lambda f: f.send_text("ou_1", SCHEDULE, key="k"),
                 lambda f: f.send_text("oc_1", SCHEDULE, key="k", id_type="chat_id")):
        h = FakeHttp()
        assert call(mk(h))["msg_type"] == "interactive"
        assert h.sent[0][1]["msg_type"] == "interactive" and json.loads(h.sent[0][1]["content"])["schema"] == "2.0"
        h = FakeHttp(reject={"interactive"})
        assert call(mk(h))["msg_type"] == "post"
        h = FakeHttp(reject={"interactive", "post"})
        r = call(mk(h))
        assert r["msg_type"] == "text" and "钢琴课" in h.sent[-1][1]["content"]
        assert [b["msg_type"] for _, b in h.sent] == ["interactive", "post", "text"]


def test_network_error_does_not_degrade():
    # network error = unknown outcome; resending in another format would duplicate -> send once and raise
    calls = []

    def http(method, url, headers, body, timeout=20):
        if "tenant_access_token" in url:
            return {"code": 0, "tenant_access_token": "t", "expire": 3600}
        calls.append(body["msg_type"])
        raise FeishuError("network error: TimeoutError")
    try:
        mk(http).send_text("ou", SCHEDULE, key="k")
        raise AssertionError("expected an exception")
    except FeishuError:
        pass
    assert calls == ["interactive"]


def test_non_lark_error_codes_do_not_degrade():
    # Fails if a non-JSON HTTP error (real_http records code=-1) or a proxy {"code": 502} is treated as a definite Lark
    #          rejection -> resent in another format with a new uuid, so Alex gets two when Lark actually accepted the
    #          first; platform-internal / unknown codes (e.g. 1000040) are unknown too; only definite rejection codes
    #          (230099 etc.) downgrade as usual
    for code, degrade in ((-1, False), (502, False), (1000040, False), (230099, True), (230001, True)):
        calls = []

        def http(method, url, headers, body, timeout=20, code=code):
            if "tenant_access_token" in url:
                return {"code": 0, "tenant_access_token": "t", "expire": 3600}
            calls.append(body["msg_type"])
            if len(calls) == 1:
                return {"code": code, "msg": "x"}
            return {"code": 0, "data": {"message_id": "om_1"}}
        try:
            r = mk(http).send_text("ou", SCHEDULE, key="k")
            assert degrade and r["msg_type"] == "post"
        except FeishuError as e:
            assert not degrade and not e.api
        assert calls == (["interactive", "post"] if degrade else ["interactive"])


def test_reply_in_thread_flag_kept_and_plain_text_unchanged():
    # Fails if reply_in_thread is lost; notifications without Markdown stay plain text (existing notifications unchanged)
    h = FakeHttp()
    mk(h).reply_text("om_0", "【标题】来源专家:x", key="k")
    url, body = h.sent[0]
    assert url.endswith("/om_0/reply") and body["reply_in_thread"] is True and body["msg_type"] == "text"
    assert json.loads(body["content"])["text"] == "【标题】来源专家:x"
