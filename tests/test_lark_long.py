# -*- coding: utf-8 -*-
"""Lark long-message continuation: splitting loses nothing, keeps order, conclusion first; connector first message +
thread continuation, no duplicates on retry, per-part readback; push (notify) splitting; cards / renderer never truncate.
Fake Lark throughout (network sealed). Each comment states which change would make it fail.
Chinese strings are family-facing message content (test data)."""
from __future__ import annotations

import json
import re

import pytest

from gideon import lark_cards as LC
from gideon import lark_long as LL
from gideon import lark_render as LR
from gideon.connectors.feishu import Feishu, FeishuError, card_text

TOKEN = {"code": 0, "tenant_access_token": "t", "expire": 3600}
SCHEDULE_MD = "## 本周排期\n\n| 日期 | 事项 |\n| --- | --- |\n| 周一 | 钢琴课 |\n| 周三 | 芭蕾 |"


def _flat(s: str) -> str:
    return re.sub(r"\s+", "", s)


def _paras(n: int = 60, rep: int = 10) -> str:
    return "\n\n".join(f"P{i:03d}:" + "这是一段比较长的话,用来测试分段续发。" * rep for i in range(1, n + 1))


class Lark:
    """Fake Lark: same uuid -> same message (real Lark dedups within 1 hour); replies record parent / root / thread (the
    root gets a thread_id on its first reply). fail(url, body, n) -> None normal / "net" dropped before creation /
    "net-after" created but response lost / int Lark error code."""

    def __init__(self, fail=None):
        self.msgs: dict[str, dict] = {}
        self.by_uuid: dict[str, str] = {}
        self.posts: list[tuple[str, dict]] = []
        self.fail = fail or (lambda url, body, n: None)
        self.n = 0

    def __call__(self, method, url, headers, body, timeout=20):
        if "tenant_access_token" in url:
            return TOKEN
        if method == "GET":
            mid = url.split("/messages/")[1].split("?")[0]
            m = self.msgs.get(mid)
            item = {"message_id": mid, **{k: m[k] for k in ("parent_id", "root_id", "thread_id")}, "deleted": False} if m else None
            return {"code": 0, "data": {"items": [item] if item else []}}
        self.posts.append((url, body))
        verdict = self.fail(url, body, len(self.posts))
        if verdict == "net":
            raise FeishuError("network error: TimeoutError")
        if isinstance(verdict, int):
            return {"code": verdict, "msg": "x"}
        if body["uuid"] in self.by_uuid:
            mid = self.by_uuid[body["uuid"]]
        else:
            self.n += 1
            mid = f"om_{self.n}"
            if url.endswith("/reply"):
                parent = url.split("/messages/")[1].split("/reply")[0]
                p = self.msgs.setdefault(parent, {"parent_id": None, "root_id": None, "thread_id": None, "body": None})
                root = p["root_id"] or parent
                p["thread_id"] = p["thread_id"] or f"omt_{root}"
                self.msgs[mid] = {"parent_id": parent, "root_id": root, "thread_id": p["thread_id"], "body": body}
            else:
                self.msgs[mid] = {"parent_id": None, "root_id": None, "thread_id": None, "body": body}
            self.by_uuid[body["uuid"]] = mid
        if verdict == "net-after":
            raise FeishuError("network error: TimeoutError")
        return {"code": 0, "data": {"message_id": mid, "thread_id": self.msgs[mid]["thread_id"] or ""}}

    def created(self) -> list[str]:
        return [m for m in self.msgs if self.msgs[m]["body"] is not None]


def shown(body: dict) -> str:
    c = json.loads(body["content"])
    if body["msg_type"] == "interactive":     # card header = summary of the first sentence; only count the body, never the header text twice
        return card_text({k: v for k, v in c.items() if k != "header"})
    if body["msg_type"] == "post":
        return "\n".join(e.get("text", "") for row in c["zh_cn"]["content"] for e in row)
    return c["text"]


def _upload(url, headers, data, filename):
    return {"code": 0, "data": {"image_key": "img_" + filename}}


def mk(lark, tmp_path, now=lambda: 1000.0):
    return Feishu(secret_fn=lambda: "s", http=lark, parts_dir=tmp_path / "lp", sleep=lambda s: None, now=now, upload=_upload)


# ---------------------------------------------------------------- splitting

def test_short_text_is_one_part_and_break_never_leaks():
    # Fails if short text is split / the forced split marker (form feed) is sent as-is
    t = "短回复" + LL.BREAK + "待确认的操作(还没执行)"
    assert LL.split(t) == ["短回复\n\n待确认的操作(还没执行)"]
    assert LL.label(["只一段"]) == ["只一段"]


def test_long_paragraphs_split_lossless_in_order_on_paragraph_boundaries():
    # Fails if over-long text is truncated, paragraphs reordered or cut mid-paragraph, or a part exceeds one message
    t = _paras()
    parts = LL.split(t)
    assert len(parts) >= 3 and all(len(p) <= LL.PART_BODY for p in parts)
    assert _flat("".join(parts)) == _flat(t)
    assert all(p.startswith("P") and p.endswith("。") for p in parts)


def test_long_line_cut_between_items_never_inside_link():
    # Fails if long detail lines (deals live-search style "  • 【board】[title](link)...") are truncated or split inside [text](link)
    item = "• 【信用卡】[CSR 的 stubhub credit 帖子 {i} 标题](https://www.uscardforum.com/t/topic/{i})(美卡论坛 · 11月14日发帖):" + "开头几句话。" * 6
    line = "细节:" + "  ".join(item.format(i=i) for i in range(80))
    parts = LL.split("结论:搜到 80 条\n" + line)
    links = re.compile(r"\[[^\]\n]+\]\(https?://[^)\s]+\)")
    assert sum(len(links.findall(p)) for p in parts) == 80
    assert all(p.count("](") == len(links.findall(p)) for p in parts)
    assert _flat("".join(parts)) == _flat("结论:搜到 80 条\n" + line)


def test_cut_never_lands_inside_link_even_when_only_marks_are_inside():
    # Fails if the only breakable punctuation is inside link text and the split lands in the link, breaking both parts
    line = "".join(f"[第{i}帖。标题里有句号](https://www.uscardforum.com/t/topic/{i})" + "后面没有任何标点的文字" * 12 for i in range(60))
    parts = LL.split(line)
    links = re.compile(r"\[[^\]\n]+\]\(https?://[^)\s]+\)")
    assert len(parts) >= 2 and sum(len(links.findall(p)) for p in parts) == 60
    assert all(p.count("[") == p.count("](") == len(links.findall(p)) for p in parts)
    assert "".join(parts) == line


def test_line_starting_with_link_moves_whole_link_to_next_part():
    # Fails if a line starting with a link that does not fit is hard-cut mid-link (moving the whole link to the next part would fit)
    link = "[" + "很长的帖子标题" * 220 + "](https://www.uscardforum.com/t/topic/1)"
    t = "开头一段。" * 500 + "\n" + link + "后面的文字" * 600
    parts = LL.split(t)
    links = re.compile(r"\[[^\]\n]+\]\(https?://[^)\s]+\)")
    assert sum(len(links.findall(p)) for p in parts) == 1 and all(p.count("](") == len(links.findall(p)) for p in parts)


def test_more_note_never_inserted_inside_code_block():
    # Fails if the first part has a "细节:" (details) line inside a code block and the notice is inserted into the code
    first = "结论:x\n```\n细节:这是代码里的字符串\n```\n后面"
    out = LL.with_more(first, 2)
    assert out.startswith(first) and out.endswith(LL.more_note(2))


def test_first_part_carries_conclusion_and_front_of_long_detail():
    # Fails if a very long detail line right after the conclusion leaves the first part with only the conclusion
    t = "结论:一句话\n发生了什么:经过\n要你做什么:不用你做\n细节:" + "很长的细节。" * 2000
    parts = LL.split(t)
    assert parts[0].startswith("结论:一句话") and len(parts[0]) > LL.PART_BODY // 2


def test_table_split_repeats_header_and_keeps_every_row():
    # Fails if an over-long table loses rows, continuation parts lack the header, or rows are reordered
    head = "| 日期 | 事项 |\n| --- | --- |"
    t = "## 排期\n\n" + head + "\n" + "\n".join(f"| R{i:03d} | " + "值" * 40 + " |" for i in range(200))
    parts = LL.split(t)
    assert len(parts) >= 2 and all(head in p for p in parts)
    rows = [r for p in parts for r in re.findall(r"R\d{3}", p)]
    assert rows == [f"R{i:03d}" for i in range(200)]
    assert all(LR.parse(p)[-1].kind == "table" for p in parts)


def test_code_block_blank_lines_and_spacing_kept():
    # Fails if splitting a code block loses blank lines or strips whitespace around split points (changes multi-line strings)
    inner = [f"line {i}" if i % 3 else "" for i in range(400)] + ["s = '" + "a  b " * 900 + "'"]
    t = "```\n" + "\n".join(inner) + "\n```"
    parts = LL.split(t)
    got = "".join(p[len("```\n"):-len("\n```")] + "\n" for p in parts)
    assert got.replace("\n", "") == "".join(inner) and got.count("\n") >= len(inner)
    assert sum(1 for p in parts for ln in p.split("\n")[1:-1] if ln == "") == inner.count("")


def test_code_block_split_each_part_has_balanced_fences():
    # Fails if a split code block has unbalanced fences (the rest renders as code) or loses lines
    t = "```py\n" + "\n".join(f"x{i} = {i}  # " + "c" * 50 for i in range(200)) + "\n```"
    parts = LL.split(t)
    assert len(parts) >= 2 and all(p.startswith("```py") and p.endswith("```") and p.count("```") == 2 for p in parts)
    assert [int(n) for p in parts for n in re.findall(r"^x(\d+) =", p, re.M)] == list(range(200))


def test_no_break_point_hard_cut_still_lossless():
    # Fails if a very long string with no punctuation / spaces loses its tail
    t = "啊" * 20000
    parts = LL.split(t)
    assert "".join(parts) == t and all(len(p) <= LL.PART_BODY for p in parts)


def test_forced_break_keeps_tail_whole_in_last_part():
    # Fails if a confirmation echo (draft with blank lines) is split across two parts so Alex cannot see it whole
    echo = "待确认的操作(还没执行):\n1. 回邮件\nbody:\n" + "\n\n".join("草稿第%d段。" % i * 30 for i in range(8)) + "\n回复「做」执行;回复别的内容则作废。"
    assert len(echo) < LL.PART_BODY
    parts = LL.split(_paras() + LL.BREAK + echo)
    assert parts[-1] == echo and all("待确认的操作" not in p for p in parts[:-1])


def test_label_first_note_before_detail_fold_and_continuation_heads():
    # Fails if the first part lacks "没发完" (not finished), the notice is hidden inside the "细节:" fold, or parts lack / misnumber "续 k/m"
    lab = LL.label(["结论:x\n细节:一些细节", "第二段", "第三段"])
    assert LL.more_note(2) in lab[0] and lab[0].index(LL.more_note(2)) < lab[0].index("细节:")
    assert lab[1].startswith("〔续 1/2〕\n第二段") and lab[2].startswith("〔续 2/2〕\n第三段")
    assert LR.parse(lab[0])[-1].kind == "details" and LL.more_note(2) not in LR.parse(lab[0])[-1].text


# ---------------------------------------------------------------- connector: first message + thread continuation

def test_long_reply_first_in_thread_then_parts_in_order_complete(tmp_path):
    # Fails if a long reply is truncated / parts are not in the first message's thread / out of order / share a uuid (deduped away) / results lack part ids and readback
    lark = Lark()
    t = _paras()
    r = mk(lark, tmp_path).reply_text("om_w", t, key="k")
    urls = [u for u, _ in lark.posts]
    first = r["message_id"]
    assert urls[0].endswith("/om_w/reply") and all(u.endswith(f"/{first}/reply") for u in urls[1:])
    assert all(b["reply_in_thread"] is True for _, b in lark.posts)
    assert len({b["uuid"] for _, b in lark.posts}) == len(lark.posts) == len(r["parts"]) >= 3
    texts = [shown(b) for _, b in lark.posts]
    m = len(texts) - 1
    assert LL.more_note(m) in texts[0]
    assert all(LL.cont_head(k, m) in texts[k] and texts[k].index(LL.cont_head(k, m)) < texts[k].index("P") for k in range(1, m + 1))
    assert re.findall(r"P\d{3}", "".join(texts)) == [f"P{i:03d}" for i in range(1, 61)]
    assert r["parts"][0] == first and r["readback"] == ["ok"] * len(r["parts"])


def test_long_dm_send_continues_under_the_dm_message(tmp_path):
    # Fails if DM / group continuation parts are sent as separate new messages (not under the first message's thread)
    lark = Lark()
    r = mk(lark, tmp_path).send_text("ou_x", _paras(), key="k")
    assert "receive_id_type=open_id" in lark.posts[0][0] and lark.posts[0][1]["receive_id"] == "ou_x"
    assert all(u.endswith(f"/{r['message_id']}/reply") for u, _ in lark.posts[1:]) and r["readback"][-1] == "ok"


def test_short_message_unchanged_single_send(tmp_path):
    # Fails if a message that fits gets labels / an extra message / extra readbacks
    lark = Lark()
    r = mk(lark, tmp_path).reply_text("om_w", "好的,已经记下了。", key="k")
    assert len(lark.posts) == 1 and "parts" not in r and json.loads(lark.posts[0][1]["content"])["text"] == "好的,已经记下了。"


def test_transient_lost_response_retried_in_place_same_uuid(tmp_path):
    # Fails if one lost response (unknown outcome) abandons the whole message, or the in-place retry changes uuid (duplicate)
    lark = Lark(lambda url, body, n: "net-after" if n == 2 else None)
    r = mk(lark, tmp_path).reply_text("om_w", _paras(), key="k")
    uu = [b["uuid"] for _, b in lark.posts]
    assert uu[1] == uu[2] and len(lark.created()) == len(r["parts"]) and r["readback"] == ["ok"] * len(r["parts"])


def test_retry_after_lost_response_sends_no_duplicate(tmp_path):
    # Fails if, with part 2 never answering, a retry resends the sent first part or resends part 2 with a new uuid (duplicate)
    lark = Lark(lambda url, body, n: "net-after" if n in (2, 3, 4) else None)
    with pytest.raises(FeishuError) as ei:
        mk(lark, tmp_path).reply_text("om_w", _paras(), key="k")
    assert not ei.value.api and ei.value.partial["parts"] == ["om_1"]
    lark.fail = lambda *a: None
    r = mk(lark, tmp_path).reply_text("om_w", _paras(), key="k")            # new process (new instance) resumes from the ledger
    assert sum(1 for u, _ in lark.posts if u.endswith("/om_w/reply")) == 1          # first part sent only once
    assert len(lark.created()) == len(r["parts"]) and r["readback"] == ["ok"] * len(r["parts"])
    assert len({b["uuid"] for _, b in lark.posts[1:5]}) == 1                        # the unknown part 2 always keeps its uuid


def test_unknown_part_past_dedup_window_is_not_resent(tmp_path):
    # Fails if an unknown part past Lark's 1-hour dedup window is resent with the old uuid (no longer deduped -> duplicate)
    clock = [1000.0]
    lark = Lark(lambda url, body, n: "net-after" if n in (2, 3, 4) else None)
    with pytest.raises(FeishuError):
        mk(lark, tmp_path, now=lambda: clock[0]).reply_text("om_w", _paras(), key="k")
    clock[0] += LL.UUID_SAFE_S + 1
    lark.fail = lambda *a: None
    n = len(lark.posts)
    with pytest.raises(FeishuError) as ei:
        mk(lark, tmp_path, now=lambda: clock[0]).reply_text("om_w", _paras(), key="k")
    assert not ei.value.api and "dedup window" in str(ei.value) and len(lark.posts) == n


def test_unknown_then_rejected_part_stays_unknown(tmp_path):
    # Fails if part 2's first send was unknown (actually delivered), the retry is rate-limit rejected, the unknown record is cleared and it is resent after the window
    clock = [1000.0]
    lark = Lark(lambda url, body, n: "net-after" if n == 2 else (230020 if n > 2 else None))
    with pytest.raises(FeishuError) as ei:
        mk(lark, tmp_path, now=lambda: clock[0]).reply_text("om_w", _paras(), key="k")
    assert ei.value.api
    clock[0] += LL.UUID_SAFE_S + 1
    lark.fail = lambda *a: None
    n = len(lark.posts)
    with pytest.raises(FeishuError) as ei:
        mk(lark, tmp_path, now=lambda: clock[0]).reply_text("om_w", _paras(), key="k")
    assert "dedup window" in str(ei.value) and len(lark.posts) == n and len(lark.created()) == 2


def test_rejected_format_not_retried_after_fallback_unknown(tmp_path):
    # Fails if a rejected continuation card falls back to text whose response is lost, and the retry starts from the card again (another uuid) -> two copies
    lark = Lark(lambda url, body, n: 230099 if body["msg_type"] == "interactive" else ("net-after" if body["msg_type"] == "text" else None))
    items = [("〔续 1/1〕\n正文", LC.card("t", "blue", [LC.md("正文")]))]
    with pytest.raises(FeishuError):
        mk(lark, tmp_path).thread_parts("om_root", items, key="k")
    lark.fail = lambda *a: None
    mk(lark, tmp_path).thread_parts("om_root", items, key="k")
    kinds = [b["msg_type"] for _, b in lark.posts]
    assert kinds.count("interactive") == 1 and len(lark.created()) == 1


def test_card_unclear_then_rejected_does_not_fall_back_to_text(tmp_path):
    # Fails if a sent continuation card's response is lost, the same-uuid retry is rate-limit rejected, and it downgrades to text (another uuid) -> two copies
    def fail(url, body, n):
        if body["msg_type"] == "interactive":
            return "net-after" if n == 1 else 230020
        return None
    lark = Lark(fail)
    with pytest.raises(FeishuError):
        mk(lark, tmp_path).thread_parts("om_root", [("〔续 1/1〕\n正文", LC.card("t", "blue", [LC.md("正文")]))], key="k")
    assert {b["msg_type"] for _, b in lark.posts} == {"interactive"} and len(lark.created()) == 1


def test_text_part_unclear_format_then_rejected_does_not_degrade(tmp_path):
    # Fails if a text part rendered as a card loses its response, the retry is rejected, and it downgrades to post (another uuid) -> two copies
    def fail(url, body, n):
        if body["msg_type"] == "interactive":
            return "net-after" if n == 1 else 230020
        return None
    lark = Lark(fail)
    with pytest.raises(FeishuError):
        mk(lark, tmp_path).thread_parts("om_root", [("〔续 1/1〕\n" + SCHEDULE_MD, None)], key="k")
    assert {b["msg_type"] for _, b in lark.posts} == {"interactive"} and len(lark.created()) == 1


def test_ledger_holds_lock_while_sending_same_part(tmp_path):
    # Fails if the lock is released after claiming and two processes send the same part (clearing each other's records -> duplicate after the window)
    import threading
    import time as _t
    calls = []

    def send():
        calls.append(1)
        _t.sleep(0.3)
        return {"message_id": "om_x"}
    out = []
    ts = [threading.Thread(target=lambda: out.append(LL.Ledger(tmp_path, "k", ["a", "b"]).run(1, send))) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(calls) == 1 and [o["message_id"] for o in out] == ["om_x", "om_x"]


def test_missing_message_id_is_unclear_not_recorded_sent(tmp_path):
    # Fails if code 0 without a message_id is recorded as sent (later retries would skip the part forever)
    class NoId(Lark):
        def __call__(self, method, url, headers, body, timeout=20):
            r = super().__call__(method, url, headers, body, timeout)
            if method == "POST" and len(self.posts) >= 2 and "data" in r:
                r = {"code": 0, "data": {}}
            return r
    lark = NoId()
    with pytest.raises(FeishuError) as ei:
        mk(lark, tmp_path).reply_text("om_w", _paras(), key="k")
    assert not ei.value.api and "message_id" in str(ei.value)
    led = LL.Ledger(tmp_path / "lp", "reply:k", LL.label(LL.split(_paras())))
    assert led.sent(0) is not None and led.sent(1) is None


def test_ledger_concurrent_instances_do_not_clobber(tmp_path):
    # Fails if the ledger overwrites with each instance's startup snapshot, so one process erases the other's delivery records
    a = LL.Ledger(tmp_path, "k", ["x", "y"])
    b = LL.Ledger(tmp_path, "k", ["x", "y"])
    a.run(0, lambda: {"message_id": "om_a"})
    b.run(1, lambda: {"message_id": "om_b"})
    c = LL.Ledger(tmp_path, "k", ["x", "y"])
    assert c.sent(0)["message_id"] == "om_a" and c.sent(1)["message_id"] == "om_b"


def test_rejected_part_is_sent_on_retry_once(tmp_path):
    # Fails if a definitely rejected (unsent) part is recorded as sent / left unknown (retries after the window skip or refuse it, losing it);
    #         or a sent part is sent again on retry
    clock = [1000.0]
    lark = Lark(lambda url, body, n: 230099 if n in (2, 3, 4) else None)    # part 2 rejected as card / post / text
    with pytest.raises(FeishuError) as ei:
        mk(lark, tmp_path, now=lambda: clock[0]).reply_text("om_w", _paras(), key="k")
    assert ei.value.api
    clock[0] += LL.UUID_SAFE_S + 1
    lark.fail = lambda *a: None
    r = mk(lark, tmp_path, now=lambda: clock[0]).reply_text("om_w", _paras(), key="k")
    assert len(lark.created()) == len(r["parts"]) and r["readback"] == ["ok"] * len(r["parts"])


def test_readback_flags_missing_and_outside_thread(tmp_path):
    # Fails if continuation parts outside the first message's thread / unreadable still report ok (push verify relies on this)
    lark = Lark()
    fs = mk(lark, tmp_path)
    r = fs.send_text("ou_x", _paras(), key="k")
    lark.msgs[r["parts"][1]].update(parent_id="om_other", root_id="om_other", thread_id="omt_other")
    del lark.msgs[r["parts"][2]]
    rb = fs.parts_readback(r["parts"][0], r["parts"][1:])
    assert rb[0] == "ok" and rb[1] == "not-in-thread" and rb[2] == "missing"


def test_part_card_rejected_falls_back_to_text_network_error_does_not(tmp_path):
    # Fails if a rejected continuation card drops the part, or a network error (unknown) also resends as text (possible duplicate)
    lark = Lark(lambda url, body, n: 230099 if body["msg_type"] == "interactive" else None)
    out = mk(lark, tmp_path).thread_parts("om_root", [("〔续 1/1〕\n正文", LC.card("t", "blue", [LC.md("正文")]))], key="k")
    assert [b["msg_type"] for _, b in lark.posts] == ["interactive", "text"] and out["readback"][-1] == "ok"
    lark = Lark(lambda url, body, n: "net" if body["msg_type"] == "interactive" else None)
    with pytest.raises(FeishuError):
        mk(lark, tmp_path).thread_parts("om_root", [("〔续 1/1〕\n正文", LC.card("t", "blue", [LC.md("正文")]))], key="k2")
    assert {b["msg_type"] for _, b in lark.posts} == {"interactive"} and len({b["uuid"] for _, b in lark.posts}) == 1


# ---------------------------------------------------------------- renderer / cards never truncate

def test_render_text_fallback_not_truncated():
    # Fails if the plain-text downgrade cuts after 4000 chars (old behaviour)
    t = "x" * 4100 + "尾巴"
    assert json.loads(LR.render(t, force_text=True)[0][1])["text"].endswith("尾巴")


def test_cards_keep_full_evidence_dispatch_body_and_long_title():
    # Fails if the evidence panel is cut at 1200 chars / dispatch card body at 1800 / titles over 60 chars keep only 60
    ev = "证据行。" * 600
    c = LC.card_for("netsec.minor", "巡检", "• 一条", evidence=ev)
    assert ev in json.dumps(c, ensure_ascii=False)
    body = "派活正文。" * 600
    c = LC.card_for("dispatch", "bl-12345678「标题」做完了", body)
    assert body in json.dumps(c, ensure_ascii=False)
    long_title = "标" * 80
    c = LC.card_for("misc", long_title, "正文")
    assert c["header"]["title"]["content"].endswith("…") and long_title in json.dumps(c["body"], ensure_ascii=False)


def test_mark_more_and_mark_part():
    # Fails if the first card lacks the "没发完" notice / it comes after the footer / continuation titles lack "续 k/m" or it is cut
    c = LC.mark_more(LC.card_for("misc", "标题", "正文"), 2)
    els = c["body"]["elements"]
    assert LL.more_note(2) in els[-2]["content"] and "在本条消息的话题里回复" in els[-1]["content"]
    p = LC.mark_part(LC.card_for("misc", "很" * 70, "第二段"), 1, 2)
    assert p["header"]["title"]["content"].startswith("〔续 1/2〕") and len(p["header"]["title"]["content"]) <= LC.TITLE_MAX
    assert not any("在本条消息的话题里回复" in str(e.get("content", "")) for e in p["body"]["elements"])


# ---------------------------------------------------------------- push (notify) splitting

def _push(tmp_path, lark, body, cat_id="deals", table=None, title="撸毛 · 实时搜:超长回放", **kw):
    from gideon import notifycat, notifyfeishu
    table = table or notifycat.load()
    cat = table.categories[cat_id]
    from gideon.config import registry
    (tmp_path / "fs").mkdir(exist_ok=True)
    return notifyfeishu.deliver(cat, table, title=title, body=body, rid="rid-1", reg=registry(), only=("alex",),
                                fs_for=lambda bot: mk(lark, tmp_path), sdir=tmp_path / "fs", **kw)


def _deals_body(n: int = 40) -> str:
    rows = [f"细节:• 【信用卡】[帖子 L{i:02d}](https://www.uscardforum.com/t/topic/{i})(美卡论坛 · 11月14日发帖):" + "开头几句话。" * 25
            for i in range(n)]
    return "\n".join(["结论:你问的 x,搜到 40 条", "发生了什么:实时搜的", "要你做什么:办之前看原帖", *rows])


def test_long_push_first_card_then_continuation_cards_in_its_thread(tmp_path):
    # Fails if long pushes are truncated (cards / text used to be cut at 4000), parts are not in the first message's thread,
    #         the category card layout is not reused, delivery lacks part ids and readback, or verify ignores readback
    from gideon.connectors import notify as N
    lark = Lark()
    res = _push(tmp_path, lark, _deals_body())
    d = res.deliveries[0]
    first = d["message_id"]
    kinds = [b["msg_type"] for _, b in lark.posts]
    assert kinds == ["interactive"] * len(lark.posts) and len(d["parts"]) == len(lark.posts) >= 3
    assert all(u.endswith(f"/{first}/reply") for u, _ in lark.posts[1:])
    cards = [json.loads(b["content"]) for _, b in lark.posts]
    m = len(cards) - 1
    assert LL.more_note(m) in json.dumps(cards[0], ensure_ascii=False)
    assert all(c["header"]["title"]["content"].startswith(LL.cont_head(k, m)) for k, c in enumerate(cards[1:], 1))
    seen = re.findall(r"L\d{2}", "".join(card_text(c) for c in cards))
    assert seen == [f"L{i:02d}" for i in range(40)]
    assert d["parts_readback"] == ["ok"] * len(d["parts"])
    ok, info = N.verify_push({}, {"channel": "feishu", "ok": True, **res.as_dict()}, None)
    assert ok and info["parts"][0]["parts"] == d["parts"]
    bad = {**d, "parts_readback": ["ok", "not-in-thread"] + ["ok"] * (len(d["parts"]) - 2)}
    assert not N.verify_push({}, {"channel": "feishu", "ok": True, "deliveries": [bad]}, None)[0]
    short = {**d, "parts_readback": d["parts_readback"][:-1]}
    assert not N.verify_push({}, {"channel": "feishu", "ok": True, "deliveries": [short]}, None)[0]


def test_long_push_continuation_failure_is_unknown_with_sent_parts(tmp_path):
    # Fails if a mid-way network drop counts as success / the delivered list lacks the first message and sent parts (the caller must not re-run)
    from gideon import notifyfeishu
    lark = Lark(lambda url, body, n: "net" if n >= 3 else None)
    with pytest.raises(notifyfeishu.NotifyUnknown) as ei:
        _push(tmp_path, lark, _deals_body())
    d = ei.value.deliveries[0]
    assert d["parts"] == ["om_1", "om_2"] and "continuation send outcome unknown" in str(ei.value)


def test_nested_split_keys_never_collide(tmp_path):
    # Fails if an over-long first header (long title) is split again in the connector and both continuations share key:partN -> same uuid, Lark dedups content away
    from gideon import notifycat, notifyfeishu
    from gideon.config import registry
    lark = Lark(lambda url, body, n: 230099 if body["msg_type"] == "interactive" else None)
    table = notifycat.load()
    (tmp_path / "fs").mkdir()
    notifyfeishu.deliver(table.categories["deals"], table, title="超长标题" * 1200, body=_deals_body(), rid="rid-2", reg=registry(),
                         only=("alex",), fs_for=lambda bot: mk(lark, tmp_path), sdir=tmp_path / "fs")
    ok = [b for u, b in lark.posts]
    assert len({b["uuid"] for b in ok if b["msg_type"] != "interactive"}) == len([b for b in ok if b["msg_type"] != "interactive"])
    seen = re.findall(r"L\d{2}", "".join(shown(lark.msgs[m]["body"]) for m in lark.created()))
    assert seen == [f"L{i:02d}" for i in range(40)]


def test_first_send_split_by_connector_failure_reports_sent_parts(tmp_path):
    # Fails if the first message (long title, card rejected -> text) is split in the connector, drops mid-way, and NotifyUnknown's delivered list misses sent parts
    from gideon import notifycat, notifyfeishu
    from gideon.config import registry
    lark = Lark(lambda url, body, n: 230099 if body["msg_type"] == "interactive" else ("net" if "/reply" in url else None))
    table = notifycat.load()
    (tmp_path / "fs").mkdir()
    with pytest.raises(notifyfeishu.NotifyUnknown) as ei:
        notifyfeishu.deliver(table.categories["deals"], table, title="超长标题" * 1200, body=_deals_body(), rid="rid-3", reg=registry(),
                             only=("alex",), fs_for=lambda bot: mk(lark, tmp_path), sdir=tmp_path / "fs")
    d = ei.value.deliveries[0]
    assert d["message_id"] == lark.created()[0] and d["parts"] == lark.created()[:1]


def test_image_captions_count_against_first_message(tmp_path):
    # Fails if captions are not counted in the first message's capacity (long captions + body overflow it and the whole push fails)
    for i in range(3):
        (tmp_path / f"p{i}.jpg").write_bytes(b"x")
    imgs = [(str(tmp_path / f"p{i}.jpg"), "图注很长。" * 200) for i in range(3)]
    lark = Lark()
    _push(tmp_path, lark, _deals_body(), images=imgs)
    first = card_text(json.loads(lark.posts[0][1]["content"]))
    assert len(first) <= LL.PART_CHARS


def test_long_evidence_folded_into_body_parts(tmp_path):
    # Fails if very long evidence is stuffed whole into the first message (card panel / text header), overflowing it so the push fails
    lark = Lark()
    ev = "证据原文一行。" * 1500
    res = _push(tmp_path, lark, "结论:x\n发生了什么:y\n要你做什么:不用你做", evidence=ev)
    first = json.dumps(json.loads(lark.posts[0][1]["content"]), ensure_ascii=False)
    assert len(first.encode()) < LR.MAX_CARD and len(res.deliveries[0]["parts"]) >= 3
    assert _flat("".join(shown(lark.msgs[m]["body"]) for m in lark.created())).count("证据原文一行。") == 1500


def test_dispatch_summary_continuation_keeps_evidence_tails(tmp_path):
    # Fails if continuation parts reuse the dispatch summary layout and drop a carried-over "证据:" (evidence) tail (no item row before it) while delivery checks still pass
    rows = []
    for i in range(12):
        rows += [f"bl-{i:08x}「第 {i} 单」做完了", f"证据:E{i:02d} " + "测试与实测记录。" * 180]
    lark = Lark()
    _push(tmp_path, lark, "\n".join(rows), cat_id="dispatch", title="Gideon 派活:都做完了")
    text = "".join(card_text(json.loads(b["content"])) for _, b in lark.posts)
    assert len(lark.posts) >= 3 and re.findall(r"E\d{2}", text) == [f"E{i:02d}" for i in range(12)]


def test_short_push_has_no_parts(tmp_path):
    # Fails if a push that fits is continued / carries "没发完"
    lark = Lark()
    res = _push(tmp_path, lark, "结论:一条\n发生了什么:x\n要你做什么:不用你做")
    assert len(lark.posts) == 1 and "parts" not in res.deliveries[0]
    assert "没发完" not in lark.posts[0][1]["content"]
