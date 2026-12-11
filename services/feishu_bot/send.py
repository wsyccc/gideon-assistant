# -*- coding: utf-8 -*-
"""Feishu notification sender (Feishu backend for notify): sends a direct message as a thread root; the owner replies in the thread to interact.

  bin/gideon-python services/feishu_bot/send.py --to alex --title TITLE --body BODY [--source gideon-hosts] [--key DEDUP_KEY]

- Recipient = the open_id of the feishu principal in actors.toml (raw open_ids on the command line are not accepted).
- The body carries its own "source expert / evidence"; follow-up replies in the thread are handled by the listener, which reads the whole thread as context.
- In dev sessions (dispatch session env var set; name in core.executor.DISPATCH_SESSION_ENV) it only prints a dry-run and does not send (same do-not-disturb as notify.owner_push); --real sends.
- Existing Bark send points are not migrated here; notify.owner_push is switched over separately.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from gideon.core.executor import DISPATCH_SESSION_ENV  # noqa: E402  single source of truth for the dev-session env var name


# The thread-root message text is read by the family (Chinese by design).
def compose(title: str, body: str, source: str) -> str:
    head = f"【{title}】" + (f"(来源:{source})" if source else "")
    return f"{head}\n{body}\n\n— 在本条消息的话题里回复,我会接着办。"


def open_id_for(reg, actor_id: str) -> str:
    ids = [p.id for p in reg.principals if p.kind == "feishu" and p.actor == actor_id]
    if not ids:
        raise SystemExit(f"{actor_id} has no Feishu open_id registered (config/actors.toml [[principal]] kind=\"feishu\")")
    return ids[0]


def main(argv=None, *, fs=None, reg=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--to", default="alex")
    ap.add_argument("--title", required=True)
    ap.add_argument("--body", required=True)
    ap.add_argument("--source", default="")
    ap.add_argument("--key", default="")
    ap.add_argument("--real", action="store_true")
    a = ap.parse_args(argv)
    if reg is None:
        from gideon.config import registry
        reg = registry()
    text = compose(a.title, a.body, a.source)
    if os.environ.get(DISPATCH_SESSION_ENV) and not a.real:
        print(f"[dry-run] dev session does not send to Feishu (use --real): to={a.to}\n{text}")
        return 0
    if fs is None:
        from gideon.connectors.feishu import Feishu
        fs = Feishu()
    key = a.key or hashlib.sha256((a.to + a.title + a.body).encode()).hexdigest()[:16]
    r = fs.send_text(open_id_for(reg, a.to), text, key=key)
    if not r.get("message_id"):
        print("send returned no message_id; outcome unknown -- do NOT re-run", file=sys.stderr)
        return 2
    print(f"sent message_id={r['message_id']} thread_id={r.get('thread_id') or '-'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
