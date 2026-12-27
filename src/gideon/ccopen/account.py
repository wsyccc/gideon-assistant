# -*- coding: utf-8 -*-
"""Account picking: only ask the pool (`pick_owner_session` picks / `account_env` for a named account); Gideon neither ranks accounts nor tracks quota.

The MacBook has no pool key, so the `broker_ssh` machine (has the key and a Gideon clone) asks on its behalf: `BROKER` is fed to its
`bin/gideon-python`. The pool's reply carries no credentials (only the config directory and token **file paths**); tokens never pass through here.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable

from .target import Refused

SSH_BATCH = ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ClearAllForwardings=yes")
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")

BROKER = r'''
import base64, json, sys
sys.path.insert(0, "src")
from gideon.agents import poolclient as P
req = json.loads(base64.b64decode(sys.argv[1]).decode("utf-8"))
try:
    out = P.call(req["tool"], req["args"])
    out = {"ok": True, "reply": {k: out.get(k) for k in ("rc", "result", "remote")}}
except P.PoolUnreachable as e:
    out = {"ok": False, "error": "pool unreachable: %s" % e}
except P.PoolAuthError as e:
    out = {"ok": False, "error": "pool key wrong or missing: %s" % e}
except P.PoolToolError as e:
    d = e.detail
    r = d.get("result") if isinstance(d, dict) else None
    out = {"ok": False, "error": "pool refused: %s" % ((r or {}).get("error") if isinstance(r, dict) else str(d)[:300])}
except P.PoolError as e:
    out = {"ok": False, "error": "pool API error: %s" % e}
print(json.dumps(out, ensure_ascii=False))
'''


def _is_default_dir(path: str) -> bool:
    home = os.path.expanduser("~")
    return os.path.normpath(path.replace("~", home, 1)) == os.path.join(home, ".claude")


def parse(reply: dict) -> dict:
    """Pool reply -> the account info target.py needs; anything that would open a logged-out session raises Refused."""
    result = reply.get("result") or {}
    remote = reply.get("remote")
    if reply.get("rc") != 0 or result.get("ok") is False:
        raise Refused("pool picked no usable account: %s" % (result.get("error") or result.get("why") or "no reason given"))
    name = result.get("name") or ""
    if not NAME_RE.match(name):
        raise Refused("no account name in the pool reply")
    login = result.get("login") or {}
    if login.get("ok") is not True:      # not stated counts as not logged in
        raise Refused("account %s is not logged in (pool: %s); not opening a logged-out session" % (name, login.get("reason") or "no reason given"))
    if not isinstance(remote, dict) or not remote.get("usable_remotely"):
        why = remote.get("why") if isinstance(remote, dict) else ""
        raise Refused("pool did not deliver account %s's credentials to this machine: %s" % (name, why or "no remote in the reply"))
    env = remote.get("env") or {}
    config_dir = env.get("CLAUDE_CONFIG_DIR") or ""
    if config_dir and _is_default_dir(config_dir):
        config_dir = ""       # ⛔ never set the default dir explicitly: claude would then use a different .claude.json
    files = remote.get("env_from_files") or {}
    if "CLAUDE_CODE_OAUTH_TOKEN" not in files:
        raise Refused("pool gave no credential location for account %s; not opening a logged-out session" % name)
    pick = result.get("pick") or {}
    return {"name": name, "email": result.get("email") or "", "config_dir": config_dir, "token_files": files,
            "unset": sorted(k for k, v in env.items() if not v),
            "env": {k: v for k, v in env.items() if v and k != "CLAUDE_CONFIG_DIR"},
            "warning": ("pool says no account has enough quota left right now: %s" % pick.get("reason", "")) if pick.get("degraded") else "",
            "reason": pick.get("reason", "") or login.get("reason", "")}


def ask(broker_ssh: str, broker_repo: str, machine: str, name: str = "",
        run: Callable = subprocess.run) -> dict:
    """Empty name = let the pool pick for an owner session; non-empty = that account (the pool still decides whether it is usable)."""
    if name and not NAME_RE.match(name):
        raise Refused("invalid account name: %r" % name)
    req = ({"tool": "account_env", "args": {"family": "claude", "name": name, "machine": machine}} if name
           else {"tool": "pick_owner_session", "args": {"machine": machine}})
    repo = broker_repo[2:] if broker_repo.startswith("~/") else broker_repo
    command = "cd %s && exec bin/gideon-python - %s" % (
        shlex.quote(repo), base64.b64encode(json.dumps(req).encode()).decode())
    try:
        r = run([*SSH_BATCH, broker_ssh, command], input=BROKER, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise Refused("cannot ask the pool: connecting to %s failed (%s)" % (broker_ssh, type(e).__name__)) from None
    try:
        out = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        tail = (r.stderr or "").strip().splitlines()[-1:] or ["no output"]
        raise Refused("cannot ask the pool: asking via %s failed (rc=%s, %s)" % (broker_ssh, r.returncode, tail[0][:200])) from None
    if not out.get("ok"):
        raise Refused(out.get("error") or "pool gave no reason")
    return parse(out.get("reply") or {})
