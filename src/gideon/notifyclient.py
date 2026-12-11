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


def push(title: str, body: str, category: str, request_id: str | None = None, *, force: bool = False,
         service: str = "", evidence: str = "", images=(), to: str = "", real: bool = False, mail: dict | None = None,
         klasso: dict | None = None, evidence_files=()) -> str:
    """Push via the executor; returns the status (succeeded / failed / unknown / ...).
    service / evidence / images ([(local path, caption)]) / to are used only by the Feishu outlet; real = send for real
    even from a dev session; mail = the source email of a mail notification (from_addr / from_name / message_id /
    subject), recorded in notify_ctx; klasso = the Klasso teacher conversation (conv_id / teacher / teacher_id),
    recorded in notify_ctx so a thread reply can be routed back to the teacher; evidence_files = this run's evidence
    screenshots (local paths), snapshotted + hashed into notify_ctx so the system bot can recognise them."""
    import json as _json
    from . import config as C
    from .core.executor import Executor
    from .core.store import Store
    rid = request_id or default_request_id(category, title, body)
    out = Executor(C.load(), Store()).execute(
        CAP_ID, {"title": title, "body": body, "category": category, **({"force": True} if force else {}),
                 **({"service": service} if service else {}), **({"evidence": evidence} if evidence else {}),
                 **({"images": _json.dumps([[str(p), c] for p, c in images], ensure_ascii=False)} if images else {}),
                 **({"to": to} if to else {}), **({"real": True} if real else {}),
                 **({"mail": _json.dumps(mail, ensure_ascii=False)} if mail else {}),
                 **({"klasso": _json.dumps(klasso, ensure_ascii=False)} if klasso else {}),
                 **({"evidence_files": _json.dumps([str(p) for p in evidence_files], ensure_ascii=False)} if evidence_files else {})},
        principal_kind="cli", principal_id=getpass.getuser(), request_id=rid)
    if out.status not in ("succeeded", "failed", "unknown"):
        print(f"Push not executed: {out.status} {out.message}")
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
