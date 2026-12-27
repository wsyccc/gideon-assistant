# -*- coding: utf-8 -*-
"""The single client entry point for pushes to Alex: every caller goes through the executor capability `notify.owner_push`.

- `push(...)`: in-process Executor (for code running in the Gideon repo venv, same as svchealth); returns the status.
- `push_cli(...)`: subprocess `bin/gideon run notify.owner_push` (for scripts outside the repo venv: quota exporter,
  check-in); returns `{"status": ..., "ok": bool}` and never raises (a failed notification must not take the caller down).
Callers only state a `category` (see config/notify.toml); never pass a Bark URL / key / level themselves.
"""
from __future__ import annotations

import getpass
import hashlib
import subprocess
import time
import uuid
from pathlib import Path

from . import notifycat

REPO_ROOT = Path(__file__).resolve().parents[2]
CAP_ID = "notify.owner_push"


def default_request_id(category: str, title: str, body: str) -> str:
    """Fallback request_id: content hash + random suffix (no minute buckets, so a retry of the same event is not
    mistaken for a new request; the executor's 24h same-title+body dedup catches duplicates)."""
    h = hashlib.sha256(f"{category}\0{title}\0{body}".encode()).hexdigest()[:12]
    return f"push-{category}-{h}-{uuid.uuid4().hex[:8]}"


REMOTE_REPO = "~/Personal/Gideon"                    # where each machine keeps its dev clone (machines.toml dev_clone convention)
SSH_OPTS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=10")
FORWARD_TIMEOUT = 90


def forward_alias(host: str | None = None, *, reg=None, cap_id: str = CAP_ID) -> str:
    """This machine can run cap_id itself (default notify.owner_push) → "" (⛔ no forwarding); not in its runs_on (friday: dispatch machine, only codes / runs local models) → the ssh alias
    of a runs_on machine that has one (server = gateway preferred), otherwise friday's "needs Alex" reminders are simply rejected.
    Machine identity unknown / no forwardable machine registered → "" (run locally as before, the executor itself rejects, ⛔ no guessing a machine)."""
    from . import config as C
    from .hostid import HostUnknown, host_id
    try:
        here = host or host_id()
        reg = reg or C.load(check_handlers=False)
    except (HostUnknown, C.ConfigError, OSError):
        return ""
    cap = reg.capability(cap_id)
    if cap is None or not cap.runs_on or here in cap.runs_on:
        return ""
    by_id = {m.id: m for m in reg.machines}
    cands = [by_id[i] for i in cap.runs_on if i in by_id and by_id[i].ssh]
    cands.sort(key=lambda m: m.id != "server")
    return cands[0].ssh if cands else ""


def _last_json(out: str) -> dict:
    """`gideon run` prints indented multi-line JSON (possibly after other output): parse from the last `{` in column 0."""
    import json as _json
    lines = (out or "").splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("{"):
            try:
                d = _json.loads("\n".join(lines[i:]))
            except ValueError:
                continue
            return d if isinstance(d, dict) else {}
    return {}


def push_via_server(alias: str, params: dict, rid: str, *, run=subprocess.run, env: dict | None = None,
                    result: dict | None = None, cap_id: str = CAP_ID) -> str:
    """Over ssh, run `bin/gideon run notify.owner_push` in the dev clone on alias (its executor does idempotency / dedup / read-back); returns status.
    params are all string args (the same set `push` builds for the executor); the dev-session marker (GIDEON_DISPATCH_SESSION) is passed along,
    so dry-run no-disturb still applies remotely. Never raises: ssh itself failing (rc 255) / remote non-zero with no result = failed (retryable, server dedups identical text for 24h); timeout / rc 0 but unreadable result = unknown (may have been delivered, ⛔ no resend)."""
    import shlex
    envs = " ".join(f"{k}={shlex.quote(v)}" for k, v in (env or {}).items() if v)
    kv = [f"{k}={v}" for k, v in params.items()]
    cmd = (f"cd {REMOTE_REPO} && {envs + ' ' if envs else ''}bin/gideon run {shlex.quote(cap_id)} {shlex.join(kv)} "
           f"--request-id {shlex.quote(rid)}")
    try:
        p = run(["ssh", *SSH_OPTS, alias, cmd], capture_output=True, text=True, timeout=FORWARD_TIMEOUT,
                stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return "unknown"
    except (OSError, subprocess.SubprocessError):
        return "failed"
    j = _last_json(getattr(p, "stdout", "") or "")
    st = str(j.get("status") or "") or ("unknown" if getattr(p, "returncode", 1) == 0 else "failed")
    rec = j.get("receipt") if isinstance(j.get("receipt"), dict) else {}
    if result is not None and isinstance(rec.get("result"), dict):
        result.update(rec["result"])
    if st not in ("succeeded", "failed", "unknown"):
        print(f"Push not executed (via {alias}): {st} {str(j.get('message') or '')[:120]}")
    return st


def push(title: str, body: str, category: str, request_id: str | None = None, *, force: bool = False,
         service: str = "", evidence: str = "", images=(), to: str = "", real: bool = False, mail: dict | None = None,
         klasso: dict | None = None, evidence_files=(), reply_to: dict | None = None, result: dict | None = None,
         run=subprocess.run, alias: str | None = None) -> str:
    """Push via the executor; returns the status (succeeded / failed / unknown / ...).
    service / evidence / images ([(local path, caption)]) / to are used only by the Feishu outlet; real = send for real
    even from a dev session; mail = the source email of a mail notification (from_addr / from_name / message_id /
    subject), recorded in notify_ctx; klasso = the Klasso teacher conversation (conv_id / teacher / teacher_id),
    recorded in notify_ctx so a thread reply can be routed back to the teacher; evidence_files = this run's evidence
    screenshots (local paths), snapshotted + hashed into notify_ctx so the system bot can recognise them;
    reply_to = the message Alex asked in (origin from `gideon.replyto`), Alex's copy is replied in that thread;
    result = pass a dict to receive the execution result (deliveries etc., tells the caller whether it went to the thread or fell back to a DM).
    This machine not in the capability's runs_on (friday) → forwarded over ssh to server's executor (`push_via_server`; alias auto by default, "" = force local):
    text only (local-path images / evidence_files can't cross), idempotency / dedup / read-back happen on server, the return is still the status."""
    import json as _json
    rid = request_id or default_request_id(category, title, body)
    params = {"title": title, "body": body, "category": category, **({"force": True} if force else {}),
              **({"service": service} if service else {}), **({"evidence": evidence} if evidence else {}),
              **({"images": _json.dumps([[str(p), c] for p, c in images], ensure_ascii=False)} if images else {}),
              **({"to": to} if to else {}), **({"real": True} if real else {}),
              **({"mail": _json.dumps(mail, ensure_ascii=False)} if mail else {}),
              **({"klasso": _json.dumps(klasso, ensure_ascii=False)} if klasso else {}),
              **({"reply_to": _json.dumps(reply_to, ensure_ascii=False)} if reply_to else {}),
              **({"evidence_files": _json.dumps([str(p) for p in evidence_files], ensure_ascii=False)} if evidence_files else {})}
    alias = forward_alias() if alias is None else alias
    if alias:       # this machine is not in runs_on (friday): send via server's existing outlet; local-path images / evidence screenshots can't cross, text only
        import os as _os
        from .core.executor import DISPATCH_SESSION_ENV
        fwd = {k: ("true" if v is True else v) for k, v in params.items() if k not in ("images", "evidence_files")}
        return push_via_server(alias, fwd, rid, run=run, result=result,
                               env={DISPATCH_SESSION_ENV: _os.environ.get(DISPATCH_SESSION_ENV, "")})
    from . import config as C
    from .core.executor import Executor
    from .core.store import Store
    out = Executor(C.load(), Store()).execute(CAP_ID, params, principal_kind="cli", principal_id=getpass.getuser(),
                                              request_id=rid)
    if out.status not in ("succeeded", "failed", "unknown"):
        print(f"Push not executed: {out.status} {out.message}")
    if result is not None and getattr(out, "receipt", None) is not None and isinstance(out.receipt.result, dict):
        result.update(out.receipt.result)
    return out.status


def push_cli(title: str, body: str, category: str, request_id: str | None = None, *,
             force: bool = False, run=subprocess.run, timeout: int = 60, evidence_files=()) -> dict:
    import json as _json
    rid = request_id or default_request_id(category, title, body)
    files = [str(p) for p in evidence_files]
    argv = [str(REPO_ROOT / "bin" / "gideon"), "run", CAP_ID, f"title={title}", f"body={body}",
            f"category={category}", *(["force=true"] if force else []),
            *([f"evidence_files={_json.dumps(files, ensure_ascii=False)}"] if files else []), "--request-id", rid]
    try:
        r = run(argv, capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        return {"ok": False, "status": "error", "reason": type(e).__name__, "request_id": rid}
    ok = getattr(r, "returncode", 1) == 0
    return {"ok": ok, "status": "succeeded" if ok else "failed", "request_id": rid, "at": int(time.time())}
