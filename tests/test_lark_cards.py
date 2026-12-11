# -*- coding: utf-8 -*-
"""Category cards: each replayed category renders to the expected msg_type + structure; notifyfeishu.deliver really goes through send_card, rejection falls back to text.
Chinese titles / bodies are family-facing push content (test data)."""
import json
import re
from dataclasses import dataclass
from datetime import date

from gideon import lark_cards as LC
from gideon import lark_render as LR
from gideon.connectors.feishu import FeishuError
from gideon.gateway import daybrief as DB


def tags(c):
    return json.dumps(c, ensure_ascii=False)


def test_school_card_deadline_tag_todo_images_calendar():
    c = LC.card_for("klasso", "Klasso·班级通知:周五春游", "周五全班去植物园\n要做:带水杯;签同意书\n截止:11月5日\n可加日历:11/8 9:00 植物园(未自动写入)\n(共 2 条)",
                    service="klasso-watch", images=[("img_k1", "集合照片")])
    assert c["schema"] == "2.0" and c["header"]["title"]["content"] == "周五春游" and c["header"]["subtitle"]["content"] == "Klasso·班级通知"
    t = tags(c)
    assert "截止 11月5日" in t and "• 带水杯" in t and "• 签同意书" in t and "img_k1" in t and "可加日历" in t and "共 2 条" in t
    # same class -> same colour; different channels may differ
    c2 = LC.card_for("klasso", "Klasso·班级通知:别的事", "x")
    assert c2["header"]["template"] == c["header"]["template"]


def test_mail_card_from_points_todo():
    body = "来自:钢琴学校(Ms Lee <lee@piano.ca>)\n钢琴课改到周三\n重点:\n· 改到周三 4 点\n· 地点不变\n截止:周二\n要你做:\n· 回复确认\n链接:https://x.ca"
    c = LC.card_for("gmail", "钢琴老师改课", body, service="gmail-watch")
    t = tags(c)
    assert c["header"]["template"] == "orange" and "**来自** 钢琴学校" in t and "• 改到周三 4 点" in t and "🙋 要你做" in t and "• 回复确认" in t
    none = LC.card_for("gmail", "促销", "来自:x\n要你做:不用做什么")
    assert none["header"]["template"] == "wathet" and "不用做什么" in tags(none)


def test_mail_card_draft_expanded():
    c = LC.card_for("gmail", "t", "来自:a\n要你做:回信\n回信草稿:好的,周三见")
    p = [e for e in c["body"]["elements"] if e["tag"] == "collapsible_panel"][0]
    assert p["expanded"] is True and "周三见" in tags(p)


def test_dispatch_card_item_title_result_tag():
    c = LC.card_for("dispatch", "bl-2def1b4c「全功能回复格式改版」卡住了,要你看", "卡在:Lark 后台没订阅\n已自动试过:重启\n要你做:看上面的卡点并拍板\n    证据:relay blocked")
    assert c["header"]["title"]["content"] == "bl-2def1b4c 全功能回复格式改版" and c["header"]["template"] == "red"
    t = tags(c)
    assert "要你看" in t and "**卡在** Lark 后台没订阅" in t and "collapsible_panel" in t and "relay blocked" in t


def test_dispatch_card_done_green_and_summary_rows():
    c = LC.card_for("dispatch", "Gideon 派活:自愈汇总", "自动处理 / 恢复 2 件(没打扰你):\n- bl-aaaaaaaa 恢复:x\n- bl-bbbbbbbb 恢复:y")
    assert "bl-aaaaaaaa" in tags(c) and c["header"]["subtitle"]["content"] == "Gideon 派活"
    d = LC.card_for("dispatch", "bl-2def1b4c「x」已完成", "ok")
    assert d["header"]["template"] == "green"


def test_severity_card_levels_and_collapsed_evidence():
    crit = LC.card_for("swscan.risk", "🚨 软件漏洞:新增 2 条高危(swscan)", "[mac] openssl critical 1 条公告\n[ubuntu4] curl high 2 条公告")
    assert crit["header"]["template"] == "red" and "严重" in tags(crit) and "• [mac] openssl" not in tags(crit)
    net = LC.card_for("netsec.risk", "家庭网络异常需复核 (1)", "server-remote 家庭网络巡检\n需要复核;这不是已经确认入侵。\n外联 {\"ip\": \"1.2.3.4\"}\n查看:ssh server-remote 'cat latest.txt'")
    t = tags(net)
    assert net["header"]["template"] == "orange" and "真风险" in t and "高危" in t
    panel = [e for e in net["body"]["elements"] if e["tag"] == "collapsible_panel"][0]
    # evidence is expanded when it fits (no extra tap), collapsed only when long. Fails if panels go back to always-collapsed
    assert panel["expanded"] is True and "latest.txt" in tags(panel)
    long_ev = "server-remote 家庭网络巡检\n" + "\n".join(f"外联 {{\"ip\": \"1.2.3.{i}\"}}" + "x" * 40 for i in range(60))
    big = [e for e in LC.card_for("netsec.risk", "家庭网络异常需复核 (60)", long_ev)["body"]["elements"] if e["tag"] == "collapsible_panel"]
    assert big and big[0]["expanded"] is False
    minor = LC.card_for("netsec.minor", "巡检运行提醒 (1)", "采集超时")
    assert minor["header"]["template"] == "blue" and "提醒" in tags(minor)


def test_brief_card_colors():
    ok = LC.card_for("wifi.channel", "Wi-Fi 2.4G 已换信道", "拥堵。读回:ch6")
    bad = LC.card_for("wifi.channel", "⚠ Wi-Fi 换信道读回不符(不重试)", "x")
    fail = LC.card_for("checkin.failed", "悟空打卡失败 ⚠️", "phase 未完成")
    done = LC.card_for("checkin.ok", "悟空打卡完成 ✅", "朋友圈已发")
    assert (ok["header"]["template"], bad["header"]["template"], fail["header"]["template"], done["header"]["template"]) == ("green", "orange", "red", "green")


def test_unknown_category_falls_back_to_notice_and_never_raises():
    c = LC.card_for("whatever", "标题", "正文", evidence="证据行")
    assert c["header"]["template"] == "blue" and "证据行" in tags(c)
    assert LC.card_for("gmail", None, None)["schema"] == "2.0"      # layout error -> generic card, no exception


def test_timetable_and_backlog_markdown_render_as_interactive_table():
    b = {"date": date(2026, 11, 2), "events": [{"summary": "钢琴课", "start": {"dateTime": "2026-11-02T14:15:00"}, "location": "Willow Lane"}], "duplicates": [], "school": {"open": True}, "notes": []}
    md = DB.render(b)
    assert "| 时间 | 事项 | 地点 |" in md and "钢琴课" in md
    kind, content = LR.render(md)[0]
    assert kind == "interactive" and json.loads(content)["body"]["elements"][-1]["tag"] != "x"
    assert any(e["tag"] == "table" for e in json.loads(content)["body"]["elements"])

    @dataclass
    class It:
        id: str
        title: str
        status: str
        priority: str = "P1"
        expert: str = "gideon-dev"
    bm = LC.backlog_md([It("bl-1", "a|b", "doing"), It("bl-2", "c", "open"), It("bl-3", "d", "open")])
    assert bm.index("在办") < bm.index("待办") and bm.count("| 单号 |") == 2 and "a/b" in bm
    k2, c2 = LR.render(bm)[0]
    assert k2 == "interactive" and sum(e["tag"] == "table" for e in json.loads(c2)["body"]["elements"]) == 2


def test_card_samples_dry_run_prints_every_kind_without_sending(capsys, monkeypatch):
    """gideon.dev.card_samples: without --real it only prints; covers every category sample + timetable + backlog table, no Lark connection."""
    from gideon.dev import card_samples
    monkeypatch.setattr("gideon.config.registry", lambda: None)
    assert card_samples.main([]) == 0
    out = capsys.readouterr().out
    for cat in ("klasso", "gmail", "dispatch", "swscan.risk", "netsec.risk", "wifi.channel", "checkin.ok", "timetable", "backlog"):
        assert f"[dry-run] {cat}" in out
    assert "\n已发 " not in out


REAL_1101 = ("bl-2def1b4c「全功能回复格式改版」做完了\n    证据:verified:tests/test_lark_cards.py 10 条 提交 9ecd0ab(⚠ 审查欠账待处理:bl-aaaa1111)\n"
             "bl-8e25ab06「待确认改卡片按钮」卡住了,要你看\n    证据:blocked:Lark 后台没订阅")


def test_dispatch_summary_rows_fold_and_no_housekeeping():
    """A real summary body -> one row per item, tag colours, folded evidence, no housekeeping markers, subtitle does not repeat the title."""
    c = LC.card_for("dispatch", "Gideon 派活:都做完了", REAL_1101)
    t = tags(c)
    assert c["header"]["title"]["content"] == "都做完了" and c["header"]["subtitle"]["content"] != "Gideon 派活"
    assert c["header"]["template"] == "red"
    assert "**全功能回复格式改版** <font color='grey'>bl-2def1b4c</font>" in t and "text_tag color='green'" in t and "text_tag color='red'" in t
    assert t.count("collapsible_panel") == 2 and "9ecd0ab" in t
    assert "审查欠账" not in t and "闸缺口" not in t
    outside = [e["content"] for e in c["body"]["elements"] if e["tag"] == "markdown"]
    assert not any("9ecd0ab" in o or "10 条" in o for o in outside)


def test_dispatch_summary_all_done_green():
    c = LC.card_for("dispatch", "Gideon 派活:都做完了", REAL_1101.split("\nbl-8e25")[0])
    assert c["header"]["template"] == "green" and "审查欠账" not in tags(c)


def test_row_tag_by_status_not_body_words():
    """A verified item whose body contains a test name with "失败" (failed) must not be tagged blocked; refused states what blocked it."""
    body = ("bl-78aa198a「日历时区巡检」做完了\n    证据:bl-78aa198a verified:test_audit.py 转换失败仍推 实测:server 跑通\n"
            "bl-459d6527「公网 MCP」没派出去\n    证据:bl-459d6527 refused:依赖 bl-178f2ae0 未完成(安全审查)")
    c = LC.card_for("dispatch", "Gideon 派活:两单", body)
    t = tags(c)
    assert LC._row_tag("做完了", "bl-78aa198a verified:转换失败仍推") == ("完成", "green")
    assert LC._row_tag("没派出去", "bl-459d6527 refused:依赖 x") == ("卡住", "red")
    assert LC._row_tag("做完了", "verified:实测: n/a — 无") == ("要你看", "orange")
    assert "依赖 bl-178f2ae0" in t and "没派出去:" in t
    one = LC.card_for("dispatch", "Gideon 派活:一单", body.split("\nbl-459")[0])
    assert one["header"]["template"] == "green"


# ---- the four plain-language sections must not drop body text (reverting to the old parse layout turns all red) ----

def _texts(node):
    if isinstance(node, dict):
        for v in node.values():
            yield from _texts(v)
    elif isinstance(node, list):
        for v in node:
            yield from _texts(v)
    elif isinstance(node, str):
        yield node


def _norm(t):
    return re.sub(r"[\s·•\-*;；]+", "", t)


def assert_covers(c, body):
    flat = _norm("".join(_texts(c)))
    for ln in body.split("\n"):
        if ln.strip():
            content = re.split(r"[:：]", ln, maxsplit=1)[-1] if re.match(r"^\s*[^\s:：·•\-*]{1,8}\s*[:：]", ln) and not ln.lstrip().startswith("http") else ln
            if LC.is_nothing(content):      # "不用你做" (nothing for you to do) renders as the green "不用做什么" tag
                continue
            assert _norm(content) in flat, f"text dropped: {ln!r}"


PLAIN_BODY = "结论:ABC 协会 2027 开始征稿\n发生了什么:协会发来征稿通知\n· 截稿 3 月\n要你做什么:不用你做\n细节:链接 https://x.ca\n新标签:谁也没见过的内容\n散行也要在"


def test_every_layout_keeps_all_body_lines():
    bodies = [PLAIN_BODY, "来自:a\n" + PLAIN_BODY, "要做:带水杯;签字\n截止:周五\n" + PLAIN_BODY, "要你做什么:回信\n细节:x"]
    for cat in ("gmail", "klasso", "exs", "dispatch", "netsec.risk", "wifi.channel", "nope"):
        for b in bodies:
            assert_covers(LC.card_for(cat, "标题", b), b)


def test_plain_four_sections_layout_and_green_nothing():
    for cat in ("gmail", "klasso", "nope"):
        t = tags(LC.card_for(cat, "t", PLAIN_BODY))
        assert "ABC 协会 2027 开始征稿" in t and "**发生了什么**" in t and "<text_tag color='green'>不用做什么" in t
    c = LC.card_for("gmail", "t", "结论:x\n要你做什么:\n· 回复确认")
    assert c["header"]["template"] == "orange" and "🙋 要你做什么" in tags(c)


def test_school_card_shows_calendar_added_before_suggestion():
    # Fails if "已加日历" (added to calendar) is treated as an unknown label and pushed to the end / mixed with "可加日历" (can add), so the family cannot tell the family day is already on the calendar
    c = LC.card_for("klasso", "Klasso·消息:K2 班 11 月通讯", "通讯\n已加日历:2026-11-25 Mia 学校家庭日(EXS)(全天)\n"
                    "可加日历:11-13 Hero Day(未自动写入)", service="klasso-watch")
    t = tags(c)
    assert "📅 已加日历" in t and "2026-11-25 Mia 学校家庭日" in t and t.index("已加日历") < t.index("可加日历")


def test_bullets_keep_semicolons_inside_urls():
    # Fails if a URL in a to-do with legitimate semicolons (query string) is split into two items, leaving a broken link
    out = LC._bullets("点这里付款 https://x.org/p?a=1;b=2;再交表")
    assert out == "• 点这里付款 https://x.org/p?a=1;b=2\n• 再交表"



def test_bullets_keep_parentheses_and_semicolons_in_url():
    # Fails if ASCII parentheses in a URL stop detection and the query-string semicolons split the link
    assert LC._bullets("重置 https://x.org/reset(v2)?a=1;b=2") == "• 重置 https://x.org/reset(v2)?a=1;b=2"
