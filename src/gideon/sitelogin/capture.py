# -*- coding: utf-8 -*-
"""Fetch credential → store in the secret table → read back → test read once (runs on friday; the value lives only in this process's memory from ego to the secret table).

`python -m gideon.sitelogin capture <source id>` prints one JSON line (`Result.as_dict`, ⛔ no values). The server capability `login.capture`
calls it over ssh (`connectors/sitelogin.py`). All steps are deterministic code, ⛔ no model touches credential values.
Logs keep only the first 16 hex of the sha256 and the expiry time (`<state dir>/sitelogin/events.jsonl`).
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import ego as EGO
from . import probes as PR
from . import sources as SRC

HOME_TZ = "America/Vancouver"


@dataclass
class Result:
    ok: bool                        # credential stored and readback matched (a failed test read does not change it: the credential is stored)
    stage: str                      # done / source / ego / cookie / shape / invalid / store / readback
    source: str
    name: str
    message: str                    # plain wording (Chinese, read by Alex)
    stored: bool = False
    changed: bool | None = None     # differs from what was stored (None = could not compare)
    sha16: str = ""
    expires_on: str = ""            # YYYY-MM-DD (home time zone); the site's word first, else the cookie's own
    probe_ok: bool | None = None
    probe_detail: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def sha16(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _day(ts: float) -> str:
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(ts, ZoneInfo(HOME_TZ)).strftime("%Y-%m-%d")


def _store():
    from .. import secretstore
    return secretstore.load_store()


def log_event(rec: dict, *, state_dir: Path | None = None) -> None:
    """Record only source / sha16 / expiry / result stage (⛔ values); a write failure does not block the main flow."""
    from ..agents.base import state_dir as _state_dir
    try:
        d = (state_dir or _state_dir()) / "sitelogin"
        d.mkdir(parents=True, exist_ok=True)
        with (d / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": int(time.time()), **rec}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def run(source_id: str, *, ego_run: Callable | None = None, store=None, probe: Callable | None = None,
        now: Callable[[], float] = time.time, log: Callable[[dict], None] = log_event) -> Result:
    src = SRC.get(source_id)
    if src is None:
        return Result(False, "source", source_id, source_id, f"没登记这个来源({source_id!r});现在只认:{SRC.listing()}")

    def fin(res: Result) -> Result:
        log({"source": src.id, "ok": res.ok, "stage": res.stage, "sha16": res.sha16, "expires_on": res.expires_on,
             "probe_ok": res.probe_ok})
        return res

    try:
        found = EGO.parse((ego_run or EGO.run_real)(src), src)
    except EGO.EgoError as e:
        return fin(Result(False, e.stage, src.id, src.name, str(e)))
    value = found.value
    h = sha16(value)
    probe_fn = probe or PR.PROBES[src.probe]
    try:
        pre = probe_fn(src, token=value)        # test this value before storing: if the site rejects it (auth), do not overwrite the one in use
    except Exception as e:  # ⛔ exception text (may carry the value)
        pre = PR.Probe(False, f"试读出错({type(e).__name__})", kind="error")
    if not pre.ok and pre.kind == "auth":
        return fin(Result(False, "invalid", src.id, src.name,
                          f"取到的{src.name}登录凭证被站点拒了(没登录成功,或取到的是已失效的旧登录),没覆盖库里现有的。{src.relogin_hint}", sha16=h))
    if pre.ok and pre.rotated and SRC.value_ok(src, pre.rotated) and pre.rotated != value:
        value, h = pre.rotated, sha16(pre.rotated)      # the site says the login was renewed: store the new one, ⛔ not the value about to be replaced
    try:
        st = store if store is not None else _store()
        try:
            before = st.digest(src.secret)
        except Exception:  # nothing stored before / unreadable: only means "changed or not" cannot be told
            before = ""
        full = hashlib.sha256(value.encode("utf-8")).hexdigest()
        changed = (before != full) if before else None
        put_sha = st.put(src.secret, value)
        back = st.digest(src.secret)
    except Exception as e:  # ⛔ no exception text (may carry value fragments): class name only
        return fin(Result(False, "store", src.id, src.name, f"取到了登录凭证,但存进秘密表失败({type(e).__name__})", sha16=h))
    if back != full or put_sha != full:
        return fin(Result(False, "readback", src.id, src.name, "存进秘密表后读回对不上,别信这次的结果", sha16=h))
    try:
        pb = probe_fn(src)                      # read once more after storing: uses the secret-table copy, proving it works
    except Exception as e:  # already stored; a crashing test read must not lose that result
        pb = PR.Probe(False, f"试读出错({type(e).__name__})", kind="error")
    try:                                        # the site may renew the credential and write it back during the test: the returned sha16 follows what is stored now (verify compares it)
        now_sha = st.digest(src.secret)
    except Exception:
        now_sha = full
    h = (now_sha or full)[:16]
    t = now()
    exp = t + pb.expire_in_s if pb.ok and pb.expire_in_s is not None else found.expires
    res = Result(True, "done", src.id, src.name, "", stored=True, changed=changed, sha16=h,
                 expires_on=_day(exp) if exp else "", probe_ok=pb.ok, probe_detail=pb.detail)
    res.message = message(res)
    return fin(res)


def message(r: Result) -> str:
    """Plain reply to Alex (built by code, ⛔ no values). Failed stages are worded here too (the server side only relays Result)."""
    if r.ok and r.probe_ok:
        until = f",登录到 {r.expires_on} 过期" if r.expires_on else ""
        extra = "" if r.changed is not False else "(库里已经是这一个,看来没换新;如果刚重新登过,可能登到了别的号)"
        return f"{r.name}接上了{until}{extra}"
    if r.ok:
        return (f"{r.name}的登录凭证取到并存好了,但试读没通过:{r.probe_detail}。"
                + (f"登录到 {r.expires_on} 过期。" if r.expires_on else ""))
    return r.message


def main(argv: list[str] | None = None) -> int:
    a = list(sys.argv[1:] if argv is None else argv)
    if len(a) != 2 or a[0] != "capture":
        print(json.dumps({"ok": False, "stage": "source", "message": "usage: python -m gideon.sitelogin capture <source id>"}, ensure_ascii=False))
        return 2
    try:
        res = run(a[1])
    except Exception as e:  # crashed: outcome unknown (may be stored), let the caller record unknown, ⛔ no rerun; class name only
        print(json.dumps({"ok": False, "stage": "crash", "message": f"取凭证程序崩了({type(e).__name__}),可能已经存了,结果不明"},
                         ensure_ascii=False))
        return 1
    print(json.dumps(res.as_dict(), ensure_ascii=False))
    return 0 if res.ok else 1
