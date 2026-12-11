# -*- coding: utf-8 -*-
"""Feishu group chats: fixtures reused from test_bot. Chat inputs are Chinese by design."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json
from types import SimpleNamespace

T = importlib.import_module("feishu_bot.test_bot")
FakeLlm, ev, run, reg = T.FakeLlm, T.ev, T.run, T.reg
B, F = T.B, T.F
L = importlib.import_module("feishu_bot.listener")
ELSA, SAM = F.ELSA_OPEN_ID, "ou_sam_xxx"


class ThreadFs(T.FakeFs):
    def __init__(self):
        super().__init__()
        self.in_thread = []

    def reply_text(self, mid, text, *, key, in_thread=True):
        self.in_thread.append(in_thread)
        return super().reply_text(mid, text, key=key, in_thread=in_thread)


def test_group_at_elsa_processed_in_thread(reg, tmp_path):
    # Remove the group branch in bot.py / say without in_thread=True / judging "ignore" even when Elsa is @-ed -> red
    llm = FakeLlm({"content": "好"})
    tag, fs, _ = run(ev(chat_type="group", mention_ids=[ELSA]), reg, llm, fs=ThreadFs(), tmp=tmp_path)
    assert tag == "replied" and fs.replies[0][0] == "om_1" and fs.in_thread == [True]


def test_group_without_any_at_is_processed(reg, tmp_path):
    # Design decision: no @ at all in a group -> Elsa handles it; reverting to "ignore without @" (old rule) -> red
    llm = FakeLlm({"content": "好"})
    tag, fs, _ = run(ev(chat_type="group", mention_ids=[]), reg, llm, fs=ThreadFs(), tmp=tmp_path)
    assert tag == "replied" and fs.replies and llm.seen


def test_group_only_at_someone_else_ignored(reg, tmp_path):
    # Only @Sam (addressed to Sam) -> Elsa ignores it; "handle if there is any mention" (old mentioned=bool(mentions)) -> red
    llm = FakeLlm()
    tag, fs, _ = run(ev(chat_type="group", mention_ids=[SAM]), reg, llm, tmp=tmp_path)
    assert tag == "ignored-group" and llm.seen == [] and fs.replies == []


def test_group_at_sam_and_elsa_processed(reg, tmp_path):
    # @Sam and @Elsa together -> handle; changing the rule to "ignore if anyone else is mentioned" or only checking the first mention -> red
    llm = FakeLlm({"content": "好"})
    tag, fs, _ = run(ev(chat_type="group", mention_ids=[SAM, ELSA]), reg, llm, fs=ThreadFs(), tmp=tmp_path)
    assert tag == "replied" and fs.replies


def test_group_self_id_comes_from_fs_not_display_name(reg, tmp_path):
    # The bot's own id fetched live (fs.self_ids, /bot/v3/info) takes priority; ignoring fs.self_ids and using only the constant -> red
    class Fs(ThreadFs):
        def self_ids(self):
            return ("ou_live_elsa",)
    assert not B.group_ignored({"chat_type": "group", "mention_ids": ["ou_live_elsa"]}, Fs())
    assert B.group_ignored({"chat_type": "group", "mention_ids": [SAM]}, Fs())
    # Live fetch fails -> fall back to the registered ELSA_OPEN_ID; removing the fallback -> red
    class Down(ThreadFs):
        def self_ids(self):
            raise RuntimeError("net")
    assert not B.group_ignored({"chat_type": "group", "mention_ids": [ELSA]}, Down())


def test_group_bot_sender_and_system_bot_ignored(reg, tmp_path):
    # Bot-sent group messages (pushed with include_bot permission) are ignored; the system bot does not join groups; removing either condition -> red
    llm = FakeLlm()
    tag, fs, _ = run(ev(chat_type="group", mention_ids=[], sender_type="app"), reg, llm, tmp=tmp_path)
    assert tag == "ignored-group" and llm.seen == []
    assert B.group_ignored({"chat_type": "group", "mention_ids": []}, None, "system")
    assert not B.group_ignored({"chat_type": "p2p", "mention_ids": [SAM]}, None)


def test_listener_sdk_event_carries_mention_ids():
    # SDK events carry the list of mention ids (not a bool); reverting to bool / missing open_id -> red
    men = [SimpleNamespace(key="@_user_1", name="Sam", id=SimpleNamespace(open_id=SAM, union_id="on_t", user_id=None)),
           SimpleNamespace(key="@_user_2", name="Elsa", id=SimpleNamespace(open_id=ELSA, union_id=None, user_id=None))]
    m = SimpleNamespace(message_id="om_1", chat_type="group", message_type="text", thread_id="omt", root_id="",
                        content=json.dumps({"text": "@_user_1 @_user_2 看下"}), mentions=men)
    s = SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id=T.ALEX, union_id=""))
    d = L.event_to_dict(SimpleNamespace(event=SimpleNamespace(message=m, sender=s)))
    assert d["mention_ids"] == [SAM, "on_t", ELSA] and d["sender_type"] == "user" and d["text"] == "看下"


def test_listener_api_replay_carries_mention_ids():
    # API replay (startup orphan replay) also carries the id list; reverting to bool -> red
    item = {"message_id": "om_2", "chat_id": "oc", "msg_type": "text", "body": {"content": json.dumps({"text": "x"})},
            "sender": {"id": T.ALEX, "sender_type": "user"},
            "mentions": [{"key": "@_user_1", "id": SAM, "id_type": "open_id", "name": "Sam"}]}
    d = L.item_to_event(item)
    assert d["mention_ids"] == [SAM] and L.item_to_event({**item, "mentions": None})["mention_ids"] == []


def test_feishu_self_ids_reads_bot_info_and_caches():
    # /bot/v3/info has bot at the top level (not under data); going through _call for data -> nothing -> red; failures are not cached, successes are
    calls = []

    def http(method, url, headers, body, timeout=20):
        if "tenant_access_token" in url:
            return {"code": 0, "tenant_access_token": "t", "expire": 7200}
        calls.append(url)
        return {"code": 0, "bot": {"open_id": "ou_me", "app_name": "Elsa"}} if len(calls) > 1 else {"code": 99}
    t = [0.0]
    c = F.Feishu(secret_fn=lambda: "S", http=http, now=lambda: t[0])
    assert c.self_ids() == ()
    assert c.self_ids() == () and len(calls) == 1      # Just failed: do not hit the API again (remove the backoff -> red)
    t[0] += F.SELF_IDS_RETRY_S + 1
    assert c.self_ids() == ("ou_me",) and c.self_ids() == ("ou_me",) and len(calls) == 2


def test_group_unknown_sender_logged_not_modeled(reg, tmp_path):
    # Group stranger reaching the model / replying "未授权" ("unauthorized") in the group -> red
    llm = FakeLlm()
    tag, fs, _ = run(ev(chat_type="group", mention_ids=[ELSA], sender="ou_stranger"), reg, llm, tmp=tmp_path)
    assert tag == "unauthorized" and llm.seen == [] and fs.replies == []
    assert "ou_stranger" in (tmp_path / "unknown_senders.jsonl").read_text()


def test_exit_gate_blocks_tool_call_text(reg, tmp_path):
    # say exit gate: replies from any path with tool-call traces are never sent; removing the gate in bot.say -> red
    llm = FakeLlm({"content": "<tool_call><function=calendar__events>"}, {"content": "<tool_call><function=x>"})
    tag, fs, _ = run(ev(chat_type="group", mention_ids=[ELSA]), reg, llm, fs=ThreadFs(), tmp=tmp_path)
    assert fs.replies and all("<tool_call>" not in r[1] and "<function=" not in r[1] for r in fs.replies)


def test_group_gate_offline_mode_never_calls_network():
    # The listener callback thread uses live=False: only cache + registered id, no network; live=False still calling self_ids -> red
    net = []

    class Fs:
        def self_ids(self):
            net.append(1)
            return ("ou_live",)

        def cached_self_ids(self):
            return ()
    assert not B.group_ignored({"chat_type": "group", "mention_ids": [ELSA]}, Fs(), live=False)
    assert B.group_ignored({"chat_type": "group", "mention_ids": [SAM]}, Fs(), live=False)
    assert net == []
    c = F.Feishu(secret_fn=lambda: (_ for _ in ()).throw(AssertionError("fetched a token")), now=lambda: 0)
    assert c.cached_self_ids() == ()


def test_listener_callback_prefilters_offline():
    # The callback closure inside run_bot cannot run alone: pin "prefilter_ignored before buffering, buffer with burst_key, confirm words via solo_word unbuffered";
    # removing the prefilter / reverting to thread_key / removing solo -> red
    import inspect
    src = inspect.getsource(L.run_bot)
    body = src[src.index("def on_message"):src.index("def on_card")]
    assert body.index("prefilter_ignored(e, fs, bot_id, kick)") < body.index("enqueue(e)")
    assert "burst.add(burst_key(e), e, solo=replay or bool(e.get(\"judge_live\")) or solo_word(e), pre=mark)" in src


class _CacheFs:
    def __init__(self, cached=()):
        self.cached, self.live_calls = cached, 0

    def cached_self_ids(self):
        return self.cached

    def self_ids(self):
        self.live_calls += 1
        self.cached = ("ou_real_elsa",)
        return self.cached


def test_prefilter_judges_every_message_even_without_cached_id():
    # With no cached id, "only @-ing others" must never be dropped (the registered id may be stale); mark judge_live and send to the worker alone (never batched);
    # dropping it outright / not marking judge_live -> red
    started = []
    fs = _CacheFs()
    kick = L.self_id_refresher(fs, start=started.append)
    e = {"chat_type": "group", "mention_ids": [SAM]}
    assert not L.prefilter_ignored(e, fs, "elsa", kick) and e["judge_live"] is True
    assert not L.prefilter_ignored({"chat_type": "group", "mention_ids": [ELSA]}, fs, "elsa", kick)
    assert not L.prefilter_ignored({"chat_type": "group", "mention_ids": []}, fs, "elsa", kick)
    assert fs.live_calls == 0 and len(started) == 1      # No network inside the callback; only one background refetch (none started again before the lock is released)
    started[0]()
    # Once the real id is fetched in the background, judge by it: a wrong registered constant self-heals; not kicking a refetch -> red
    assert not L.prefilter_ignored({"chat_type": "group", "mention_ids": ["ou_real_elsa"]}, fs, "elsa", kick)
    assert len(started) == 1
    assert L.prefilter_ignored({"chat_type": "group", "mention_ids": [SAM]}, fs, "elsa", kick)   # With cache: only @-ing others is dropped right away


def test_group_confirm_word_without_at_does_not_execute(reg, tmp_path):
    # Since the bot replies in groups without @: "做" ("do") said to someone else must never confirm Elsa's held write; removing the "must @Elsa in groups" rule -> red
    call = T.call
    args = {"title": "x", **T.FP.NORM}
    llm = FakeLlm(call("calendar__create_event", args), {"content": "好"})
    g = dict(chat_type="group", mention_ids=[ELSA])
    _, fs, ex = run(ev("建", **g), reg, llm, fs=ThreadFs(), tmp=tmp_path)
    tag, *_ = run(ev("做", mid="om_2", chat_type="group", mention_ids=[]), reg, FakeLlm(), ex=ex, fs=fs, tmp=tmp_path)
    assert tag == "pending-needs-at" and ex.calls == []
    tag, *_ = run(ev("做", mid="om_3", **g), reg, FakeLlm(), ex=ex, fs=fs, tmp=tmp_path)
    assert tag == "confirmed" and len(ex.calls) == 1


def test_feishu_self_ids_network_error_falls_back_quietly():
    # real_http network errors raise FeishuError: self_ids must catch it, return () and back off; narrowing the catch to miss FeishuError -> red (exception escapes to the worker)
    n = []

    def http(method, url, headers, body, timeout=20):
        if "tenant_access_token" in url:
            return {"code": 0, "tenant_access_token": "t", "expire": 7200}
        n.append(url)
        raise F.FeishuError("网络错误:TimeoutError")
    c = F.Feishu(secret_fn=lambda: "S", http=http, now=lambda: 0)
    assert c.self_ids() == () and c.self_ids() == () and len(n) == 1
    assert not B.group_ignored({"chat_type": "group", "mention_ids": [ELSA]}, c)
