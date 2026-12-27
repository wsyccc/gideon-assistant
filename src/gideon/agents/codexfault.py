# -*- coding: utf-8 -*-
"""codex cannot start on this machine (sandbox / execution environment fault, not an account problem) → alert after two identical faults in a row, ⛔ no silent fallback.

Why: a codex whose sandbox cannot launch makes code review quietly drop to the next tier every time, and nobody notices codex never came up.
Same family as `codexbin` (SIGILL = the binary cannot run on this CPU): blame the machine, ⛔ not the account / ⛔ no account switch.

- `signature(text)`: is the failure text a "local sandbox / execution environment cannot start" → normalized signature line (numbers and hex masked, one fault one signature); otherwise "".
- `note_fault(sig)`: same signature seen the `ALERT_AFTER`th time in a row and not yet reported in this streak → report once via the system bot (`NOTIFY_CATEGORY`);
  a changed signature restarts the count; a failed report is retried next time. `note_success()`: codex ran a round here → reset (the next streak may alert again).
State lives in `<state dir>/agents/codex-local-fault.json`, one per machine (the fault belongs to the machine).
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import socket
import sqlite3
import subprocess
import time
import contextlib
from pathlib import Path
from typing import Callable

from .base import state_dir

#: system bot notify category (a verbatim relay category in config/notify.toml; `gideon-owner-dm send` only accepts shared.*)
NOTIFY_CATEGORY = "shared.ops"
#: identical local faults in a row before alerting (the first may be a blip)
ALERT_AFTER = 2
#: signatures of a local sandbox / execution environment that cannot start (codex fs sandbox helper, macOS sandbox-exec, Linux bwrap)
#: only codex's own sandbox helper / session start errors (⛔ not bare sandbox-exec: / bwrap: text: rate limit / auth failure bodies may quote it)
FAULT_RE = re.compile(r"fs sandbox helper failed|failed to load AGENTS\.md instructions", re.I)


def signature(text: str) -> str:
    """Known local fault in the failure text → normalized signature line (≤200 chars, tail); unknown → "". Pure."""
    for line in (text or "").splitlines():
        if FAULT_RE.search(line):
            from .creds import scrub                     # the signature goes into state and alert body: scrub keys / tokens / credential URLs first
            s = re.sub(r"https?://\S+", "URL", scrub(line.strip()))
            s = re.sub(r"\b0x[0-9a-f]+\b|\b[0-9a-f]{8,}\b", "H", s, flags=re.I)
            return re.sub(r"\d+", "N", s)[-200:]        # tail: the specific cause is at the end of the wrapper error line
    return ""


def state_path() -> Path:
    return state_dir() / "agents" / "codex-local-fault.json"


def _load(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def alert_text(host: str, sig: str, n: int) -> tuple[str, str]:
    # Chinese by design: push text read by the owner.
    return (f"{host} 上的 codex 连续 {n} 次起不来(本机故障),调用已改走下一档",
            f"codex 在 {host} 这台机器上连续 {n} 次因同样的本机原因起不来(不是号限流 / 没额度):\n{sig}\n"
            "代码审查等调用会改走下一档(Claude / agy),这段时间 codex 一直没用上。这条只报一次;"
            "codex 在这台机器上成功跑一轮后才会再计。要处理:在这台机器上复现 `codex exec`(主会话能做)。")


def _default_notify(title: str, body: str) -> bool:
    """Send via `gideon-owner-dm send` (verbatim DM to the owner, no model rewrite → never loops back to codex). On friday the executor's `notify.owner_push`
    is not in runs_on, so call server's copy over ssh as the owner-dm doc says (server / mac / rusty call locally). Exit 0 delivered / 3 outcome unknown (⛔ no retry) both count as reported."""
    from ..config import REPO_ROOT
    from ..hostid import HostUnknown, host_id
    args = ["send", "--category", NOTIFY_CATEGORY, "--source", "codex-local-fault", "--title", title]
    try:
        here = host_id()
    except HostUnknown:
        here = ""
    try:
        if here in ("server", "mac", "rusty"):
            argv = [str(REPO_ROOT / "bin" / "gideon-owner-dm"), *args]
        else:
            argv = ["ssh", "server-remote", "~/Personal/Gideon/bin/gideon-owner-dm " + " ".join(shlex.quote(a) for a in args)]
        p = subprocess.run(argv, input=body, capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.SubprocessError):
        return False
    return p.returncode in (0, 3)


@contextlib.contextmanager
def _locked(p: Path):
    """Count / alert / reset share one file lock (concurrent failures lose no count; a late fault write never overwrites a success reset)."""
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_name(p.name + ".lock"), "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


SENDING_STALE_S = 600


def note_fault(sig: str, *, notify: Callable[[str, str], bool] | None = _default_notify, host: str | None = None,
               path: Path | None = None, now: Callable[[], float] = time.time) -> dict:
    """Record one local fault; alert on the ALERT_AFTER-th in a row (same signature, streak not yet reported). → current state {sig, n, alerted}.
    Bookkeeping errors (disk full / permissions) only return {}, ⛔ never raise: they must not change the caller's result. Mark "sending" (`sending`=time) before sending: hitting the same fault while sending /
    another process failing at once will not send twice; `alerted` is recorded only on success; send failed / raised / process killed (treated as unsent after `SENDING_STALE_S`) → report next time."""
    p = path or state_path()
    try:
        with _locked(p):
            st = _load(p)
            if st.get("sig") == sig:
                st["n"] = int(st.get("n") or 0) + 1
            else:
                st = {"sig": sig, "n": 1, "alerted": False}
            busy = bool(st.get("sending")) and now() - float(st["sending"]) < SENDING_STALE_S
            send = st["n"] >= ALERT_AFTER and not st.get("alerted") and not busy and notify is not None
            token = now()
            if send:
                st["sending"] = token
            _save(p, st)
        if send:
            title, body = alert_text(host or socket.gethostname(), sig, st["n"])
            try:
                ok = bool(notify(title, body))
            except (OSError, RuntimeError, ValueError, LookupError, TypeError, sqlite3.Error, subprocess.SubprocessError):   # a notify channel error must not escape the bookkeeping
                ok = False
            with _locked(p):
                cur = _load(p)
                if cur.get("sig") == sig and cur.get("sending") == token:   # only touch this send's own mark, ⛔ not a new streak's state after a reset
                    cur.pop("sending", None)
                    cur["alerted"] = ok
                    _save(p, cur)
                    st = cur
        return st
    except OSError:
        return {}


def note_success(*, path: Path | None = None) -> None:
    """codex ran a round successfully here: reset the streak (writes nothing when there is no record; errors do not raise — a success must not be lost to bookkeeping)."""
    p = path or state_path()
    try:
        with _locked(p):
            if _load(p):
                _save(p, {})
    except OSError:
        pass
