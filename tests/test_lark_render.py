# -*- coding: utf-8 -*-
"""Lark rendering layer. Each comment states which change would make it fail.
Chinese strings are model replies / inputs for the family (test data)."""
import json

import pytest

from gideon import lark_render as LR
from gideon.connectors.feishu import Feishu, FeishuError

HEADACHE = ("Alex,听起来你不太舒服 🤒\n\n**先这样照顾自己:**\n- 多喝温水 💧\n- 早点休息 🛌\n\n"
            "要是发烧或者喘不上气,[马上联系医生](https://example.com/doctor)。")
SCHEDULE = ("## 本周排期\n\n| 日期 | 事项 |\n| --- | --- |\n| 周一 | 钢琴课 🎹 |\n| 周三 | 芭蕾 |\n\n细节:来自家庭日历")
INSPECTION_REPLY = """结论:目前只有 1 个名单(Spamhaus DROP,纯 IPv4 网段),没有域名名单;大流量和 port knocking 也还没有专门检测,只有基础记录。

发生了什么:
- 名单:现在只拉 Spamhaus DROP 的 IPv4 网段(1757 条),官方注明不含域名、C2 基础设施和 IPv6;可加 Abuse.ch / FireHOL 这类域名+IP 名单。
- 流量:巡检只看得到路由器每 5 分钟的连接表快照 + server 网卡平均速率,没有全网镜像,所以「短时间大量异常上传/下载」目前测不出来。
- 敲门检测:没有专门规则,但防火墙拦截记录在数——这轮有 3 台内网设备(1.5 / 1.220 / 1.136)被拦了少量随机高端口连接,量很小、无 SSH 爆破,暂时算正常。

要你做什么:想把「加域名名单 + 流量异常检测 + 端口扫描/敲门告警」做进去的话,回「加」,我建排期派 gideon-dev。

细节:证据在 ~/services/home-network-monitor/latest.json(visibility 段写明无全网抓包)。"""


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


def test_inspection_reply_renders_complete_without_native_markdown_list():
    # Red if: the original lists go to the Markdown list component or any paragraph is lost.
    kind, encoded = LR.render(INSPECTION_REPLY, "system")[0]
    assert kind == "interactive"
    elements = json.loads(encoded)["body"]["elements"]
    assert all(el["tag"] == "div" and el["text"]["tag"] == "plain_text" for el in elements)
    assert "\n\n".join(el["text"]["content"] for el in elements) == INSPECTION_REPLY.replace("\n- ", "\n• ")


@pytest.mark.parametrize("detail", ["\n```\ncmd\n```", "\n| A |\n| --- |\n| B |", "> 引用", ":DONE:"])
def test_system_card_keeps_rich_syntax_in_details(detail):
    # Red if: code, table or quote in the details is treated as plain text.
    card = LR.build_card("结论:已查。\n\n细节:" + detail, "system")
    assert card["body"]["elements"][-1]["tag"] == "collapsible_panel"


def inspection_transport(behavior):
    sent, reads, received = [], [], {}

    def http(method, url, headers, body, timeout=20):
        if "tenant_access_token" in url:
            return {"code": 0, "tenant_access_token": "t", "expire": 3600}
        if method == "POST":
            sent.append((url, body))
            item = received.get(body["uuid"])
            if item is None:
                mid = f"om_{len(received) + 1}"
                item = received[body["uuid"]] = {
                    "message_id": mid, "msg_type": body["msg_type"], "body": {"content": body["content"]},
                    "parent_id": url.split("/")[-2],
                    "thread_id": "omt_topic",
                }
            return {"code": 0, "data": {"message_id": item["message_id"]}}
        reads.append(url)
        mid = url.split("/")[-1].split("?")[0]
        item = next(i for i in received.values() if i["message_id"] == mid)
        if item["msg_type"] == "text":
            if behavior == "incomplete-text":
                item = {**item, "body": {"content": '{"text":"只读回一截"}'}}
            if behavior == "wrong-topic":
                item = {**item, "thread_id": "omt_other"}
            return {"code": 0, "data": {"items": [item]}}
        if behavior == "unavailable":
            raise FeishuError("timeout")
        if "?" not in url or behavior == "preview":
            preview = json.dumps({"title": "目前只有 1 个名单(Spamhaus DROP", "elements": [[]]})
            return {"code": 0, "data": {"items": [{**item, "body": {"content": preview}}]}}
        assert url.endswith("?card_msg_content_type=raw_card_content")
        card = json.loads(item["body"]["content"])
        elements = card["body"]["elements"]
        if behavior in ("missing", "incomplete-text", "wrong-topic"):
            elements = elements[:1] + elements[2:]
        raw = {"schema": "2.0", "body": {"tag": "body", "property": {"elements": [
            {"tag": "div", "property": {"text": {
                "tag": "plain_text", "property": {"content": el["text"]["content"]},
            }}}
            for el in elements
        ]}}}
        if behavior == "legacy":
            raw["body"]["property"]["elements"][0]["property"]["originTag"] = "markdown"
        if behavior == "legacy-wire":
            raw["body"] = {"elements": [{"tag": "markdown", "content": INSPECTION_REPLY}]}
        content = json.dumps({"json_card": json.dumps(raw)})
        return {"code": 0, "data": {"items": [{**item, "body": {"content": content}}]}}

    return http, sent, reads


@pytest.mark.parametrize("behavior", ["complete", "missing", "unavailable", "preview", "legacy", "legacy-wire",
                                      "incomplete-text", "wrong-topic"])
def test_system_inspection_reply_checks_readback_and_only_recovers_confirmed_loss(tmp_path, behavior):
    # Red if: only head and tail are checked, the default card placeholder is read back, missing text is not resent, or a network loss counts as a missing paragraph.
    http, sent, reads = inspection_transport(behavior)
    fs = Feishu(secret_fn=lambda: "s", http=http, style="system", parts_dir=tmp_path)
    out = fs.reply_text("om_origin", INSPECTION_REPLY, key="inspection")
    assert out["message_id"] == "om_1" and len(reads) >= 1
    if behavior in ("complete", "unavailable", "preview", "legacy", "legacy-wire"):
        assert [body["msg_type"] for _, body in sent] == ["interactive"]
        assert (out["readback"] == ["ok"]) == (behavior == "complete")
    else:
        assert [body["msg_type"] for _, body in sent] == ["interactive", "text"]
        assert sent[0][0] == sent[1][0] and all(body["reply_in_thread"] for _, body in sent)
        assert sent[0][1]["uuid"] != sent[1][1]["uuid"]
        assert json.loads(sent[1][1]["content"]) == {"text": INSPECTION_REPLY.replace("\n- ", "\n• ")}
        assert out.get("body_message_ids") == (["om_2"] if behavior == "missing" else None)
        assert (out["readback"] == ["ok"]) == (behavior == "missing")
        assert reads[-1].endswith("/om_2")
        again = fs.reply_text("om_origin", INSPECTION_REPLY, key="inspection")
        assert again == out
        assert [body["msg_type"] for _, body in sent] == ["interactive", "text", "interactive"]


def test_system_reply_recovery_stops_if_new_turn_arrives_during_readback(tmp_path):
    # Red if: a new message arrives while the card is read back and the old answer is still resent.
    http, sent, reads = inspection_transport("missing")
    fs = Feishu(secret_fn=lambda: "s", http=http, style="system", parts_dir=tmp_path, sleep=lambda _: None)
    out = fs.reply_text("om_origin", INSPECTION_REPLY, key="superseded", cancelled=lambda: bool(reads))
    assert out["readback"] == ["superseded"]
    assert [body["msg_type"] for _, body in sent] == ["interactive"]


def test_long_system_reply_checks_and_recovers_each_card_in_the_original_thread(tmp_path):
    # Red if: only the first card is checked or the resend goes to another thread.
    from gideon import lark_long

    http, sent, _ = inspection_transport("missing")
    pauses = []
    fs = Feishu(secret_fn=lambda: "s", http=http, style="system", parts_dir=tmp_path, sleep=pauses.append)
    text = "\n\n".join([INSPECTION_REPLY] * 14)
    out = fs.reply_text("om_origin", text, key="long-inspection")
    count = len(lark_long.split(text))
    assert count > 1 and len(out["body_message_ids"]) == count
    assert out["readback"] == ["ok"] * count
    assert len(pauses) == 2 * count - 1 and min(pauses) >= 0.3
    card_targets = [url for url, body in sent if body["msg_type"] == "interactive"]
    text_targets = [url for url, body in sent if body["msg_type"] == "text"]
    assert card_targets == text_targets
