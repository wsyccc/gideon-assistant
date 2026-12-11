# -*- coding: utf-8 -*-
"""Sample cards for each notification category, sent to Alex to preview the rendering: one per category, via the
matching bot (Elsa / system), to Alex only.

  bin/gideon-python src/gideon/dev/card_samples.py          # dry-run: print the card structures only
  bin/gideon-python src/gideon/dev/card_samples.py --real   # really send (allowed from dev sessions; alex only)

Sample content is fabricated demo data (titles contain 「样例」, "sample") and triggers no real workflow; message_ids are printed
as evidence after sending.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))

# Sample card titles/bodies are family-facing (Chinese by design).
SAMPLES = [
    ("klasso", "Klasso·班级通知:样例·周五春游",
     "周五全班去植物园,请准时 8:30 到校集合。\n要做:带水杯和午餐;周四前签同意书\n截止:周四\n可加日历:周五 8:30 植物园春游(未自动写入)\n(共 2 条)"),
    ("gmail", "样例·钢琴老师改课",
     "来自:钢琴学校(老师 <teacher@example.com>)\n本周课改到周三 16:00。\n重点:\n· 改到周三 16:00\n· 地点不变\n截止:周二\n要你做:\n· 回复确认能否到场\n回信草稿:好的,周三 16:00 我们会准时到,谢谢!"),
    ("dispatch", "bl-00000000「样例·全功能回复格式改版」卡住了,要你看",
     "卡在:Lark 后台还没订阅卡片回调\n已自动试过:重启 feishu-bot\n要你做:看上面的卡点并拍板(回我一句即可)\n    证据:relay blocked 样例"),
    ("dispatch", "Gideon 派活:都做完了",
     "bl-2def1b4c「全功能回复格式改版」做完了\n    证据:verified:tests/test_lark_cards.py 10 条 提交 9ecd0ab(⚠ 审查欠账待处理:bl-aaaa1111)\n"
     "bl-8e25ab06「待确认改卡片按钮」卡住了,要你看\n    证据:blocked:Lark 后台没订阅卡片回调"),
    ("swscan.risk", "🚨 样例·软件漏洞:新增 2 条高危 / 2 个包(swscan)",
     "[mac] openssl critical 1 条公告 · 2 个环境\n[ubuntu4] curl high 2 条公告 · 1 个环境\n查看:ssh ubuntu4 'apt list --upgradable'"),
    ("netsec.risk", "样例·家庭网络异常需复核 (1)",
     "server-remote 家庭网络巡检\n需要复核;这不是已经确认入侵。\n外联异常 {\"client_ip\": \"10.0.1.50\", \"destination\": \"203.0.113.9\"}\n查看:ssh server-remote 'cat latest.txt'"),
    ("wifi.channel", "样例·Wi-Fi 2.4G 已换信道", "信道 11 拥堵(邻居 7 个)。写入 ssh rc=0;读回:ch6 ok"),
    ("checkin.ok", "样例·悟空打卡完成 ✅", "朋友圈已发 + 截图已上传,本周打卡闭环"),
]


@dataclass
class _It:
    id: str
    title: str
    status: str
    priority: str = "P1"
    expert: str = "gideon-dev"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", action="store_true")
    ap.add_argument("--only", default="", help="only card samples whose title contains this substring (skips Markdown samples)")
    a = ap.parse_args(argv)
    from gideon import lark_cards as LC
    from gideon import notifycat, notifyfeishu as NF
    from gideon.config import registry
    from gideon.gateway import daybrief as DB
    table, reg = notifycat.load(), registry()
    fss: dict = {}
    out = []
    for n, (cat_id, title, body) in enumerate(SAMPLES):
        if a.only and a.only not in title:
            continue
        cat = table.categories[cat_id]
        bot = table.bots[cat.bot]
        card = LC.card_for(cat_id, title, body, service="card-samples")
        if not a.real:
            print(f"[dry-run] {cat_id} via {bot.id}:\n{json.dumps(card, ensure_ascii=False)[:600]}")
            continue
        fs = fss.setdefault(bot.id, NF.default_fs_for(bot))
        t = NF.targets_for(cat, bot, reg, only=("alex",))[0]
        r = fs.send_card(t.receive_id, card, key=f"samples-2def1b4c:{cat_id}:{n}", id_type=t.id_type)
        out.append((cat_id, bot.id, r["message_id"]))
    # Reply-style samples (timetable / backlog) go Markdown -> lark_render card, via the system bot
    brief = {"date": date(2026, 11, 2), "events": [
        {"summary": "钢琴课", "start": "2026-11-02T14:15:00", "location": "Example City 社区中心"},
        {"summary": "芭蕾", "start": "2026-11-02T16:40:00"}], "duplicates": [], "school": {"open": True}, "notes": []}
    md = {"timetable": DB.render(brief), "backlog": LC.backlog_md([
        _It("bl-aaaaaaaa", "样例·在办的一条", "doing", "P0"), _It("bl-bbbbbbbb", "样例·待办 A", "open"), _It("bl-cccccccc", "样例·待办 B", "open", "P2")])}
    if a.only:
        md = {}
    sysbot = table.bots["system"]
    for name, text in md.items():
        if not a.real:
            print(f"[dry-run] {name}:\n{text}")
            continue
        cat = table.categories["dispatch"]
        t = NF.targets_for(cat, sysbot, reg, only=("alex",))[0]
        fs = fss.setdefault("system", NF.default_fs_for(sysbot))
        r = fs.send_text(t.receive_id, "【样例】" + ("今天做啥(时间表)\n" if name == "timetable" else "排期列表(分组表格)\n") + text, key=f"samples-2def1b4c:{name}", id_type=t.id_type)
        out.append((name, "system", r["message_id"]))
    for row in out:
        print("sent", *row)
    return 0


if __name__ == "__main__":
    sys.exit(main())
