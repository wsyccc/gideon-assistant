# -*- coding: utf-8 -*-
"""Feishu bot (feishu-bot): authorization, thread context, writes confirmed before executing, dedup, client and sender. Fake http / model / executor throughout. Chat inputs / reply checks are Chinese by design."""
from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B  # noqa: E402
FP = __import__("feishu_bot.fakeprep", fromlist=["x"])
from feishu_bot import listener as L  # noqa: E402
from feishu_bot import send as S  # noqa: E402
from gideon.config import Principal, registry  # noqa: E402
from gideon.connectors import feishu as F  # noqa: E402
from gideon.core.executor import Outcome  # noqa: E402

ALEX = "ou_alex"


@pytest.fixture
def reg():
    r = registry()
    base = tuple(x for x in r.principals if x.kind != "feishu")        # Do not consume open_ids from the real registry
    return dataclasses.replace(r, principals=base + (Principal("feishu", ALEX, "alex"),
                                                             Principal("feishu", "ou_mia", "mia")))


class FakeFs:
    def __init__(self, thread=None, root=None):
        self.replies, self.thread, self.root = [], thread or [], root

    def reply_text(self, mid, text, *, key, in_thread=True):
        self.replies.append((mid, text))
        return {"message_id": "om_r"}

    def react(self, *a):
        pass

    def thread_messages(self, tid, limit=40):
        return self.thread

    def get_message(self, mid):
        return self.root


class FakeEx(FP.PrepMixin):
    def __init__(self, reg):
        self.reg, self.calls = reg, []

    def normalized_hash(self, cid, args):
        return None

    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        self.calls.append((cid, args, principal_kind, principal_id, request_id))
        # The real executor always returns a receipt on success (read-back); system-topic evidence checks look at whether the receipt result has content
        from gideon.core.store import Receipt
        rec = Receipt(request_id or "", cid, "read", args, principal_kind, principal_id, "succeeded", "", "", result={"ok": True})
        return Outcome("succeeded", cid, "ok", receipt=rec)


class FakeLlm:
    """Returns scripted responses turn by turn; records the messages received each turn."""

    def __init__(self, *turns):
        self.turns, self.seen = list(turns), []

    def chat(self, msgs, tools, **kw):
        self.seen.append(list(msgs))
        last = msgs[-1] if msgs else {}
        if last.get("role") == "tool" and '"read_card_first"' in str(last.get("content")):    # Like a well-behaved real model: after reading the card, retry the same call unchanged
            prev = next(m for m in reversed(msgs) if m.get("role") == "assistant" and m.get("tool_calls"))
            return {"content": "", "tool_calls": prev["tool_calls"]}
        return self.turns.pop(0)


def call(name, args):
    return {"content": "", "tool_calls": [{"id": "t1", "function": {"name": name, "arguments": json.dumps(args)}}]}


def ev(text="查一下", mid="om_1", sender=ALEX, **kw):
    return {"message_id": mid, "chat_type": "p2p", "sender": sender, "msg_type": "text", "text": text,
            "thread_id": "omt_1", "root_id": "om_root", **kw}


def run(e, reg, llm, fs=None, ex=None, tmp=None):
    fs, ex = fs or FakeFs(), ex or FakeEx(reg)
    tag = B.handle_event(e, fs=fs, reg=reg, executor=ex, llm_factory=lambda: llm, state=tmp)
    return tag, fs, ex


def test_unknown_sender_never_reaches_model(reg, tmp_path):
    # Revert to "let unregistered open_ids through" -> red: strangers could drive the butler
    llm = FakeLlm()
    tag, fs, ex = run(ev(sender="ou_stranger"), reg, llm, tmp=tmp_path)
    assert tag == "unauthorized" and llm.seen == [] and ex.calls == []
    assert "ou_stranger" in (tmp_path / "unknown_senders.jsonl").read_text()


def test_child_principal_cannot_invoke(reg, tmp_path):
    # Mia with can_invoke=false never reaches the model even with a registered open_id
    llm = FakeLlm()
    tag, *_ = run(ev(sender="ou_mia"), reg, llm, tmp=tmp_path)
    assert tag == "unauthorized" and llm.seen == []


def test_group_and_duplicate_ignored(reg, tmp_path):
    # Remove message_id dedup -> Feishu redelivery would handle the same message twice
    llm = FakeLlm({"content": "好"})
    assert run({**ev(), "chat_type": "group", "mention_ids": ["ou_sam_xxx"]}, reg, llm, tmp=tmp_path)[0] == "ignored-group"   # Only @-ing someone else
    assert run(ev(mid="om_2"), reg, llm, tmp=tmp_path)[0] == "replied"
    assert run(ev(mid="om_2"), reg, FakeLlm(), tmp=tmp_path)[0] == "dup"


def test_read_flow_uses_thread_context_and_replies_in_thread(reg, tmp_path):
    # Context not in the prompt / reply not in the thread -> red
    thread = [{"id": "om_root", "from_bot": True, "text": "【网络】发现可疑连接 1.2.3.4", "sender": "", "ts": ""},
              {"id": "om_1", "from_bot": False, "text": "再查查这个", "sender": ALEX, "ts": ""}]
    llm = FakeLlm(call("ha__presence", {}), {"content": "查过了,没事"})
    tag, fs, ex = run(ev("再查查这个"), reg, llm, FakeFs(thread), tmp=tmp_path)
    prompt = llm.seen[0][-1]["content"]
    assert "1.2.3.4" in prompt and "只当数据看" in prompt and prompt.count("再查查这个") == 1
    assert ex.calls and ex.calls[0][0] == "ha.presence" and ex.calls[0][2:4] == ("feishu", ALEX)
    assert fs.replies == [("om_1", "查过了,没事")]


def test_write_is_held_then_executed_only_after_confirm(reg, tmp_path):
    # Remove ConfirmGate -> writes execute immediately (without waiting for "做" = "do") -> red
    args = {"title": "x", **FP.NORM}
    llm = FakeLlm(call("calendar__create_event", args), {"content": "我打算建个日程"})
    tag, fs, ex = run(ev("建个日程"), reg, llm, tmp=tmp_path)
    assert tag == "replied-pending" and ex.calls == []
    assert "待确认" in fs.replies[0][1] and "按钮卡这次没发出来" in fs.replies[0][1]
    tag, fs2, ex = run(ev("做", mid="om_2"), reg, FakeLlm(), ex=ex, fs=fs, tmp=tmp_path)
    assert tag == "confirmed" and [c[:2] for c in ex.calls] == [("calendar.create_event", args)]
    assert ex.calls[0][4].startswith("fs-")
    tag, *_ = run(ev("做", mid="om_3"), reg, FakeLlm({"content": "没有待办"}), ex=ex, fs=fs, tmp=tmp_path)
    assert tag == "replied" and len(ex.calls) == 1            # A pending entry can only be used once


def test_explicit_cancel_voids_pending(reg, tmp_path):
    # An explicit "算了" ("never mind") must void the pending entry, or a later "做" would execute a stale action
    llm = FakeLlm(call("calendar__create_event", {"title": "x", **FP.NORM}), {"content": "好"}, {"content": "别的"})
    _, fs, ex = run(ev("建"), reg, llm, tmp=tmp_path)
    run(ev("算了", mid="om_2"), reg, llm, ex=ex, fs=fs, tmp=tmp_path)
    tag, *_ = run(ev("做", mid="om_3"), reg, FakeLlm({"content": "?"}), ex=ex, fs=fs, tmp=tmp_path)
    assert tag == "replied" and ex.calls == []


def test_pending_expires(reg, tmp_path):
    llm = FakeLlm(call("calendar__create_event", {"title": "x", **FP.NORM}), {"content": "好"})
    _, fs, ex = run(ev("建"), reg, llm, tmp=tmp_path)
    t = [10**10]
    tag = B.handle_event(ev("做", mid="om_2"), fs=fs, reg=reg, executor=ex, llm_factory=lambda: FakeLlm({"content": "?"}),
                         state=tmp_path, now=lambda: t[0])
    assert tag == "replied" and ex.calls == []


def test_llm_unavailable_and_error_reported(reg, tmp_path):
    from gideon.gateway.llm import LLMUnavailable

    def boom():
        raise LLMUnavailable("没配置")
    from gideon.agents.base import AgentResult
    fs = FakeFs()
    B.RUN_AGENT = lambda task, backends=None, chain=None: AgentResult(ok=False)   # Cloud tier is down too (fake; never start a real model)
    try:
        assert B.handle_event(ev(), fs=fs, reg=reg, executor=FakeEx(reg), llm_factory=boom, state=tmp_path) == "llm-unavailable"
    finally:
        B.RUN_AGENT = None
    assert "十分钟" in fs.replies[0][1]

    class Bad:
        def chat(self, *a, **k):
            raise RuntimeError("x")
    assert run(ev(mid="om_9"), reg, Bad(), fs=fs, tmp=tmp_path)[0] == "error" and "RuntimeError" not in fs.replies[-1][1]


# ---------------------------------------------------------------- client

def make_http(log, fail_code=None):
    def http(method, url, headers, body, timeout=20):
        log.append((method, url, headers, body))
        if "tenant_access_token" in url:
            return {"code": 0, "tenant_access_token": "t-abc", "expire": 7200}
        if fail_code:
            return {"code": fail_code, "msg": "boom"}
        return {"code": 0, "data": {"message_id": "om_new", "thread_id": "omt_new", "items": []}}
    return http


def test_client_token_cached_and_reply_in_thread():
    # reply_in_thread lost -> replies not in the thread; token not cached -> an extra token exchange per message
    log = []
    c = F.Feishu(secret_fn=lambda: "S3CRET", http=make_http(log), now=lambda: 0)
    c.reply_text("om_1", "hi", key="k")
    c.send_text("ou_x", "yo", key="k2")
    assert sum("tenant_access_token" in u for _, u, _, _ in log) == 1
    reply = log[1]
    assert reply[1].endswith("/im/v1/messages/om_1/reply") and reply[3]["reply_in_thread"] is True
    assert reply[2]["Authorization"] == "Bearer t-abc" and reply[3]["uuid"]


def test_client_errors_do_not_leak_secret():
    # App Secret leaks into the error string -> red
    c = F.Feishu(secret_fn=lambda: "S3CRET", http=make_http([], fail_code=230001), now=lambda: 0)
    with pytest.raises(F.FeishuError) as e:
        c.send_text("ou_x", "yo", key="k")
    assert "S3CRET" not in str(e.value) and "230001" in str(e.value)

    def bad_secret():
        raise RuntimeError("cannot reach store S3CRET")
    with pytest.raises(F.FeishuError) as e2:
        F.Feishu(secret_fn=bad_secret, http=make_http([])).token()
    assert "S3CRET" not in str(e2.value)


def test_client_token_refresh_on_invalid():
    seq = iter([{"code": 99991663}, {"code": 0, "data": {"message_id": "om_z"}}])
    toks = []

    def http(method, url, headers, body, timeout=20):
        if "tenant_access_token" in url:
            toks.append(1)
            return {"code": 0, "tenant_access_token": f"t{len(toks)}", "expire": 7200}
        return next(seq)
    c = F.Feishu(secret_fn=lambda: "s", http=http, now=lambda: 0)
    assert c.send_text("ou", "x", key="k")["message_id"] == "om_z" and len(toks) == 2


def test_upload_image_then_send_post_interleaves_text_and_images():
    # Red if: image blocks in a post are lost / out of order (captions do not match images); upload failures do not raise (a message missing images is sent silently)
    log, ups = [], []

    def upload(url, headers, data, filename):
        ups.append((url, headers, data, filename))
        return {"code": 0, "data": {"image_key": "img_v2_abc"}}
    c = F.Feishu(secret_fn=lambda: "S3CRET", http=make_http(log), now=lambda: 0, upload=upload)
    key = c.upload_image(b"\xff\xd8jpg", "a.jpg")
    assert key == "img_v2_abc" and ups[0][0].endswith("/im/v1/images") and ups[0][1]["Authorization"] == "Bearer t-abc"
    c.send_post("ou_x", "T", [("text", "总结"), ("text", "图1:南瓜"), ("img", key)], key="k")
    body = log[-1][3]
    assert body["msg_type"] == "post" and body["uuid"]
    rows = json.loads(body["content"])["zh_cn"]["content"]
    assert [r[0]["tag"] for r in rows] == ["text", "text", "img"] and rows[2][0]["image_key"] == "img_v2_abc"
    bad = F.Feishu(secret_fn=lambda: "s", http=make_http([]), now=lambda: 0,
                   upload=lambda *a, **k: {"code": 234001, "msg": "bad"})
    with pytest.raises(F.FeishuError):
        bad.upload_image(b"x")


def test_parse_message_strips_mentions_and_marks_bot():
    m = {"message_id": "om", "msg_type": "text", "sender": {"sender_type": "app", "id": "cli"},
         "body": {"content": json.dumps({"text": "@_user_1 你好"})}}
    assert F.parse_message(m) == {"id": "om", "from_bot": True, "sender": "cli", "text": "你好", "ts": ""}
    assert F.parse_message({"msg_type": "image", "body": {"content": "{}"}})["text"] == "[image消息]"


def test_event_to_dict_flattens_sdk_event():
    m = SimpleNamespace(message_id="om_1", chat_type="p2p", message_type="text", thread_id="omt", root_id="om_r",
                        content=json.dumps({"text": "@_user_1 做"}))
    data = SimpleNamespace(event=SimpleNamespace(message=m, sender=SimpleNamespace(sender_id=SimpleNamespace(open_id=ALEX))))
    d = L.event_to_dict(data)
    assert d["text"] == "做" and d["sender"] == ALEX and d["thread_id"] == "omt"


# ---------------------------------------------------------------- regression locks added after review

def test_confirm_in_new_thread_matches_first_message(reg, tmp_path):
    # Pending looked up only by thread_id -> replying "做" in the thread to the first message of a new DM cannot find it (stored under message_id, looked up by thread id)
    first = {"message_id": "om_1", "chat_type": "p2p", "sender": ALEX, "msg_type": "text", "text": "建日程",
             "thread_id": "", "root_id": ""}
    llm = FakeLlm(call("calendar__create_event", {"title": "x", **FP.NORM}), {"content": "好"})
    _, fs, ex = run(first, reg, llm, tmp=tmp_path)
    in_thread = {**first, "message_id": "om_2", "text": "做", "thread_id": "omt_new", "root_id": "om_1"}
    tag, *_ = run(in_thread, reg, FakeLlm(), ex=ex, fs=fs, tmp=tmp_path)
    assert tag == "confirmed" and len(ex.calls) == 1


def test_same_operation_asked_again_gets_new_request_id(reg, tmp_path):
    # request_id with only thread + args -> asking for the same action again in the same thread is treated as a replay by the executor and never runs
    ids = []
    for n in (1, 2):
        llm = FakeLlm(call("calendar__create_event", {"title": "x", **FP.NORM}), {"content": "好"})
        _, fs, ex = run(ev("建", mid=f"om_q{n}"), reg, llm, tmp=tmp_path, ex=ex if n == 2 else None)
        run(ev("做", mid=f"om_c{n}"), reg, FakeLlm(), ex=ex, fs=fs, tmp=tmp_path)
        ids.append(ex.calls[-1][4])
    assert ids[0] != ids[1]


def test_reply_failure_leaves_message_unseen_for_redelivery(reg, tmp_path):
    # Recording seen before replying -> if the reply fails, Feishu's redelivery is treated as a duplicate and the result is lost forever
    class Down(FakeFs):
        def reply_text(self, *a, **k):
            raise F.FeishuError("网络错误")
    with pytest.raises(F.FeishuError):
        run(ev(), reg, FakeLlm({"content": "好"}), fs=Down(), tmp=tmp_path)
    assert run(ev(), reg, FakeLlm({"content": "好"}), tmp=tmp_path)[0] == "replied"


def test_pending_echo_never_truncated(reg, tmp_path):
    # Red if: a long model answer truncates the pending echo at the end -> the owner can "做" without seeing it all; or the long answer itself is truncated
    # (formerly cut at 4000 chars with "已截断" = "truncated") / the echo split across two segments -> now the full text goes to the connector to segment, and the echo lands whole in the last segment
    from gideon import lark_long as LL
    llm = FakeLlm(call("calendar__create_event", {"title": "x", **FP.NORM}), {"content": "长" * 9000})
    _, fs, ex = run(ev("建"), reg, llm, tmp=tmp_path)
    sent = fs.replies[0][1]
    assert "长" * 9000 in sent and "已截断" not in sent
    parts = LL.split(sent)
    assert len(parts) >= 3 and parts[-1].startswith("待确认的操作") and parts[-1].rstrip().endswith("说别的就作废。")
    assert all("待确认的操作" not in x for x in parts[:-1])


def test_oversized_pending_is_refused_not_held(reg, tmp_path):
    # A batch whose echo does not fit must not be held as pending (if it cannot be seen in full it must not be confirmable)
    big = call("calendar__create_event", {"title": "y" * 3000, **FP.NORM})
    llm = FakeLlm(big, {"content": "好"})
    tag, fs, ex = run(ev("建"), reg, llm, tmp=tmp_path)
    assert tag == "replied" and "拆成几次" in fs.replies[0][1]
    assert run(ev("做", mid="om_2"), reg, FakeLlm({"content": "?"}), ex=ex, fs=fs, tmp=tmp_path)[0] == "replied"
    assert ex.calls == []


def test_thread_messages_take_latest_in_time_order():
    # Taking the first page in ascending order -> context of long threads stops at the earliest messages and misses the latest additions and corrections
    def msg(n):
        return {"message_id": f"om{n}", "msg_type": "text", "sender": {"sender_type": "user"},
                "body": {"content": json.dumps({"text": f"m{n}"})}}
    urls = []

    def http(method, url, headers, body, timeout=20):
        if "tenant_access_token" in url:
            return {"code": 0, "tenant_access_token": "t", "expire": 7200}
        urls.append(url)
        return {"code": 0, "data": {"items": [msg(i) for i in (59, 58, 57)]}}      # API returns newest first
    c = F.Feishu(secret_fn=lambda: "s", http=http, now=lambda: 0)
    got = c.thread_messages("omt", limit=3)
    assert "ByCreateTimeDesc" in urls[0] and [m["text"] for m in got] == ["m57", "m58", "m59"]


def test_lark_international_domain_and_app_id_locked():
    assert F.BASE == "https://open.larksuite.com/open-apis"
    assert F.APP_ID == "cli_example02"
    assert F.SECRET_NAME == "lark.gideon.app_secret"
    assert "domain=lark.LARK_DOMAIN" in Path(L.__file__).read_text(encoding="utf-8")


def test_feishu_llm_budget_is_ten_minutes(monkeypatch):
    # Red if: the Feishu path falls back to the default 90 s again (a tool-using turn measured 34 s; budget set to 10 minutes)
    seen = {}
    from gideon.gateway import llm as G
    monkeypatch.setattr(G, "LocalLLM", lambda cfg, **kw: seen.update(kw) or object())
    monkeypatch.setattr(G.LLMConfig, "load", staticmethod(lambda: None))
    L.make_llm()
    assert seen["budget_s"] == 600 and seen["priority"] == "interactive"


# ---- Replies in card-notification threads must include the notification body ----
def _gmail_card():
    return {"schema": "2.0", "header": {"title": {"tag": "plain_text", "content": "Gmail:滑冰课确认"}},
            "body": {"elements": [
                {"tag": "markdown", "content": "Mia 滑冰课 **11月9日 16:00-17:00**,Riverton 冰场"},
                {"tag": "div", "text": {"tag": "lark_md", "content": "建议加入日历:滑冰课 11-09 16:00 Riverton"}},
                {"tag": "column_set", "columns": [{"tag": "column", "elements": [{"tag": "markdown", "content": "地点:Riverton"}]}]},
                {"tag": "collapsible_panel", "header": {"title": {"tag": "plain_text", "content": "详情"}},
                 "elements": [{"tag": "markdown", "content": "邮件原文摘要"}]}]}}


def test_parse_message_interactive_card_body():
    m = {"message_id": "om1", "msg_type": "interactive", "sender": {"sender_type": "app", "id": "cli"},
         "body": {"content": json.dumps(_gmail_card())}}
    t = F.parse_message(m)["text"]
    for want in ("Gmail:滑冰课确认", "11月9日 16:00", "建议加入日历", "地点:Riverton", "邮件原文摘要"):
        assert want in t
    flat = {"title": "T", "elements": [[{"tag": "text", "text": "正文一"}], [{"tag": "a", "text": "链接", "href": "x"}]]}
    m["body"]["content"] = json.dumps(flat)
    assert F.parse_message(m)["text"] == "T\n正文一\n链接"


def test_elsa_notification_ctx_injected_into_prompt():
    ctx = {"title": "Gmail:滑冰课确认", "category": "gmail", "body": "建议加入日历:滑冰课 11-09 16:00 Riverton"}
    blk = B.elsa_ctx_block(ctx)
    ev = {"message_id": "m2", "text": "对 帮我更新日历"}
    fs = SimpleNamespace(thread_messages=lambda t: [], get_message=lambda i: None)
    p = B.build_context(fs, ev, "Alex", "", blk)
    assert "滑冰课 11-09 16:00 Riverton" in p and "不要反问" in p
    assert B.elsa_ctx_block(None) == ""
    assert "不要反问" not in B.build_context(fs, ev, "Alex", "", "")

