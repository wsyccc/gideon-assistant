# -*- coding: utf-8 -*-
"""Run fixed scripts from `gideon/node/` on a target machine over SSH: the script goes via stdin, parameters as JSON (base64).

⛔ The model never builds remote commands: only scripts registered in node/ can run, with parameters validated by the capability declaration.

Secrets: `secrets={key: value}` sends values the caller fetched from the secret table **together with the script source via stdin** -- the script
must contain exactly one line `GIDEON_SECRETS = {}  # gideon:secrets`, replaced here with a literal; ⛔ secrets never go into argv (visible to remote
`ps`) or onto the remote disk; secret values appearing in responses / errors are always masked.
"""
from __future__ import annotations

import base64
import json
import re
import shlex
from pathlib import Path

from ..core.executor import BeforeEffectError

NODE_DIR = Path(__file__).resolve().parents[1] / "node"
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "LogLevel=ERROR"]


class RemoteOutcomeUnknown(RuntimeError):
    """Transport error on a side-effecting remote call: the request may have taken effect -- the executor records unknown and never reruns."""


#: Error texts that only appear when SSH **never established a connection** -- different from "connected, command ran, dropped while
#: returning" (`Connection … closed`/`reset`/`Broken pipe`). Previously `rc==255 and "Connection" in err and not out.strip()` was taken
#: as "definitely not sent", but empty output proves nothing: the connection may drop right before the remote script prints its JSON,
#: after the side effect happened. Now only texts **explicitly saying the connection was never established** count; `out` is ignored.
_NEVER_CONNECTED_RE = re.compile(
    r"Connection refused|Connection timed out|No route to host|"
    r"Could not resolve hostname|Network is unreachable")


def _is_self(ctx, ssh_target: str) -> bool:
    try:
        from ..hostid import host_id
        here = host_id()
    except Exception:  # noqa: BLE001
        return False
    reg = getattr(ctx, "registry", None)
    m = reg.machine(here) if reg is not None else None
    return bool(m and m.ssh and m.ssh == ssh_target)


SECRETS_LINE_RE = re.compile(r"^GIDEON_SECRETS = \{\}  # gideon:secrets\b.*$", re.M)


def inject_secrets(src: str, script: str, secrets: dict[str, str]) -> str:
    """Replace the single `GIDEON_SECRETS = {}` line in the script with the values; none or several -> BeforeEffectError (before connecting)."""
    if len(SECRETS_LINE_RE.findall(src)) != 1:
        raise BeforeEffectError(f"{script} has no single GIDEON_SECRETS placeholder line; cannot inject secrets")
    lit = "GIDEON_SECRETS = " + repr({str(k): str(v) for k, v in secrets.items()})
    return SECRETS_LINE_RE.sub(lambda _m: lit, src, count=1)


def _redact(text: str, secrets: dict[str, str] | None) -> str:
    for v in (secrets or {}).values():
        if v:
            text = text.replace(v, "<打码>")  # shared redaction marker (asserted across modules)
    return text


def run_node_script(ctx, ssh_target: str, script: str, payload: dict, *, timeout: float = 60,
                    python: str = "python3", side_effect: bool = False,
                    secrets: dict[str, str] | None = None) -> dict:
    src = (NODE_DIR / script).read_text(encoding="utf-8")
    if secrets:
        src = inject_secrets(src, script, secrets)
    arg = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode()
    if _is_self(ctx, ssh_target):           # the target is this machine (e.g. reading server's scan on server): no ssh
        rc, out, err = ctx.run([python, "-", arg], input=src, timeout=timeout)
    else:
        remote = f"{shlex.quote(python)} - {shlex.quote(arg)}"
        rc, out, err = ctx.run(["ssh", *SSH_OPTS, ssh_target, remote], input=src, timeout=timeout)
    out, err = _redact(out or "", secrets), _redact(err or "", secrets)
    fail = RemoteOutcomeUnknown if side_effect else BeforeEffectError
    # rc==255 used to be judged "definitely not sent" by "Connection" in err + empty out -- both unreliable (see _NEVER_CONNECTED_RE).
    # Only texts explicitly saying the connection was never established downgrade to BeforeEffectError;
    # "Connection ... closed"/"reset"/"Broken pipe" (dropped after connecting) stay RemoteOutcomeUnknown.
    if rc == 255 and side_effect and _NEVER_CONNECTED_RE.search(err):
        fail = BeforeEffectError
    if rc == 255 or (rc != 0 and not out.strip()):
        raise fail(f"running {script} on {ssh_target} failed (rc={rc}): {err.strip()[:300]}")
    try:
        data = json.loads(out.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError) as e:
        raise fail(f"{script} output is not JSON: {out[-300:]!r}") from e
    if isinstance(data, dict) and data.get("error"):
        raise fail(f"{script}:{data['error']}")
    return data
