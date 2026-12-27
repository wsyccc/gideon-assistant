# -*- coding: utf-8 -*-
"""`bin/gideon-dev doctor …`: inspect intervention records (who triggered, why, what was done, which item was filed)
plus the scheduled-step entry point.

- `list [--status S] [--days N]`: list cases; `show <case>`: full record of one case; `ledger [--days N]`: cloud /
  local call ledger and today's usage;
- `run [--real] [--case ID]`: scheduled step (server cron passes --real; without it = dry-run: classify / call models /
  validate and print, but never send to Feishu / file items / edit cases);
- `facts --mid M`: send / receive facts (read before concluding); `post --mid M --text T [--corrects OLD_MSG] [--real]`: post a correction into the original thread;
- `trigger --source S --text T [--mid MSG_ID] [--bot system|elsa]`: hand a Gideon failure to doctor, manually or from
  another service.
"""
from __future__ import annotations

import argparse
import json
import time

from . import run as R
from . import store as S


def build() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="gideon-dev doctor")
    sub = ap.add_subparsers(dest="verb", required=True)
    x = sub.add_parser("list", help="list intervention cases")
    x.add_argument("--status", default="")
    x.add_argument("--days", type=int, default=7)
    x = sub.add_parser("show", help="full record of one case")
    x.add_argument("id")
    x = sub.add_parser("ledger", help="call ledger + today's cloud usage")
    x.add_argument("--days", type=int, default=1)
    x = sub.add_parser("run", help="scheduled step: process due cases")
    x.add_argument("--real", action="store_true", help="really send to Feishu / file backlog items (for cron; without it = dry-run, like gapwatch)")
    x.add_argument("--case", default="")
    x = sub.add_parser("trigger", help="hand a Gideon failure to doctor (capability failure / alert / blocked dispatch)")
    x.add_argument("--source", required=True)
    x.add_argument("--text", required=True)
    x.add_argument("--mid", default="", help="Feishu message id of the notification (if given, reply in its thread)")
    x.add_argument("--bot", default="system", choices=("system", "elsa"))
    x = sub.add_parser("replay", help="file a case from an existing Alex message in a thread (same criteria; live-test replay / events before the hook shipped)")
    x.add_argument("--mid", required=True)
    x.add_argument("--thread-id", required=True)
    x.add_argument("--bot", default="elsa", choices=("elsa",))
    x = sub.add_parser("facts", help="read before concluding: which bot received it, all thread messages, routing log, pending items and receipts (read-only, run on the host running the bot)")
    x.add_argument("--mid", required=True, help="message id of the asker's sentence")
    x = sub.add_parser("post", help="post a correction into the original thread (the only entry from a session; checked by code before sending, without --real only prints)")
    x.add_argument("--mid", required=True, help="message id of the asker's sentence")
    x.add_argument("--text", required=True)
    x.add_argument("--corrects", default="", help="id of the doctor message to correct (when review overturns its conclusion)")
    x.add_argument("--bot", default="", choices=("", "elsa", "system"), help="default = the bot that received the sentence")
    x.add_argument("--real", action="store_true")
    return ap


def _row(c: dict) -> str:
    t = time.strftime("%m-%d %H:%M", time.localtime(c.get("ts", 0)))
    bl = f" → {c['backlog']}" if c.get("backlog") else ""
    return f"{c['id']}  {t}  {c.get('status', ''):<11} {c.get('bot', ''):<6} {c.get('level', ''):<6} {c.get('rule', ''):<12} " \
           f"「{(c.get('text') or '')[:40]}」{bl}"


def main(argv=None) -> int:
    a = build().parse_args(argv)
    if a.verb == "list":
        since = time.time() - a.days * 86400
        rows = sorted((c for c in S.cases().values() if c.get("ts", 0) >= since and (not a.status or c.get("status") == a.status)),
                      key=lambda c: c.get("ts", 0))
        for c in rows:
            print(_row(c))
        print(f"{len(rows)} cases; cloud used today {len(S.cloud_cases_on(S.day(time.time())))} / {R.MAX_PER_DAY}")
        return 0
    if a.verb == "show":
        c = S.get(a.id)
        if c is None:
            print(f"no such case: {a.id}")
            return 1
        print(json.dumps(c, ensure_ascii=False, indent=1))
        return 0
    if a.verb == "ledger":
        since = S.day(time.time() - (a.days - 1) * 86400)
        for r in S.ledger(since):
            print(json.dumps(r, ensure_ascii=False))
        print(f"cloud used today {len(S.cloud_cases_on(S.day(time.time())))} / {R.MAX_PER_DAY} cases")
        return 0
    if a.verb == "facts":
        from . import facts as FX
        d = R.readonly_deps()
        print(FX.collect(a.mid, fs_for=d.fs_for, feishu_dir=d.feishu_dir, log_dir=d.log_dir).text())
        return 0
    if a.verb == "post":
        from .say import post
        rc, line = post(a.mid, a.text, R.readonly_deps(), corrects=a.corrects, bot=a.bot, real=a.real)
        print(line)
        return rc
    if a.verb == "run":
        return R.main_tick(a.real, a.case)
    if a.verb == "trigger":
        from .hook import trigger_error
        c = trigger_error(source=a.source, text=a.text, mid=a.mid, bot=a.bot)
        print(f"handed to doctor: {c['id']} (processed on the next doctor run)")
        return 0
    if a.verb == "replay":
        from ..config import registry
        from .hook import replay
        c, why = replay(R.default_deps(False).fs_for(a.bot), registry().principals, mid=a.mid, thread_id=a.thread_id, bot=a.bot)
        print(f"case filed {c['id']} ({why}; processed on the next doctor run)" if c else f"no case filed: {why}")
        return 0 if c else 1
    return 2
