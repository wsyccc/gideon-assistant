# -*- coding: utf-8 -*-
"""calendar-tz-audit: daily run of calendar.audit_timezone; Bark once when a resource's embedded VTIMEZONE disagrees with tzdata.

Report-only. request_id is derived from "set of affected uids + divergence instant", so the executor dedupes the same
batch by request_id and pushes it once; only a changed set (new issues / some fixed) pushes again. If the audit itself
cannot run (HA / iCloud unreachable) -> non-zero exit, left to service-health.
"""
from __future__ import annotations

import getpass
import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


def request_id_for(mismatched: list[dict]) -> str:
    key = "|".join(sorted(f"{m['uid']}@{m['diverges_at']}" for m in mismatched))
    return "tz-audit-" + hashlib.sha256(key.encode()).hexdigest()[:16]


def message(mismatched: list[dict]) -> tuple[str, str]:
    # Bark notification read by the owner (Chinese by design).
    names = "、".join(sorted({m["summary"] for m in mismatched}))
    first = min(m["diverges_at"] for m in mismatched)[:10]
    title = f"日历内嵌时区与 tzdata 不一致:{len(mismatched)} 个重复安排"
    body = (f"自 {first} 起,HA 按资源里内嵌的旧 VTIMEZONE 算会和实际差 1 小时(iPhone 不受影响):{names}。"
            "查:bin/gideon run calendar.audit_timezone")
    return title, body


def run(execute, push) -> int:
    """execute(cap_id, params, request_id) -> Outcome-like; push(title, body, request_id) -> status. Returns exit code."""
    out = execute("calendar.audit_timezone", {}, "tz-audit-run-" + _stamp())
    if out.status != "succeeded":
        print(f"audit failed to run: {out.status} {out.message}")
        return 1
    res = out.receipt.result
    bad = res.get("mismatched") or []
    print(f"checked {res.get('checked_vtimezones')} embedded VTIMEZONEs, {len(bad)} mismatched")
    if not bad:
        return 0
    # Newly found old-timezone recurring events are first auto-converted via calendar.to_utc (UTC timing, executor
    # reads back); only those that cannot be converted are pushed to the owner.
    for uid in sorted({m["uid"] for m in bad}):
        o = execute("calendar.to_utc", {"uid": uid}, f"tz-audit-utc-{hashlib.sha256(uid.encode()).hexdigest()[:10]}-{_stamp()}")
        print(f"auto-convert to UTC {uid}: {o.status} {getattr(o, 'message', '')}")
    out2 = execute("calendar.audit_timezone", {}, "tz-audit-recheck-" + _stamp())
    if out2.status != "succeeded":
        print(f"post-conversion recheck failed to run: {out2.status} {out2.message}")
        return 1
    bad = out2.receipt.result.get("mismatched") or []
    print(f"post-conversion recheck: {len(bad)} mismatched")
    if not bad:
        return 0
    title, body = message(bad)
    st = push(title, body, request_id_for(bad))
    if st == "replayed":
        print("this batch was already notified (request_id used); not pushing again")
        return 0
    print(f"push: {st}")
    return 0 if st in ("succeeded", "unknown") else 1


def _stamp() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")


def _is_replay(message: str) -> bool:
    """The executor's request_id-replay rejection (matched as data; accepts the original or translated wording)."""
    m = message or ""
    return "已用于" in m or "already used" in m.lower()


def main() -> int:
    from gideon import config as C
    from gideon.core.executor import Executor
    from gideon.core.store import Store
    ex = Executor(C.load(), Store())

    def execute(cap, params, rid):
        return ex.execute(cap, params, principal_kind="cli", principal_id=getpass.getuser(), request_id=rid)

    def push(title, body, rid):
        from gideon import notifyclient
        out = ex.execute(notifyclient.CAP_ID, {"title": title, "body": body, "category": "calendar.issue"},
                         principal_kind="cli", principal_id=getpass.getuser(), request_id=rid)
        if out.status == "rejected" and _is_replay(out.message):
            return "replayed"
        return out.status
    return run(execute, push)


if __name__ == "__main__":
    sys.exit(main())
