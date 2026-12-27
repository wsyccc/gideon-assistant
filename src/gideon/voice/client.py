# -*- coding: utf-8 -*-
"""Entry point for other modules: same call on any machine. On the engine machine it synthesizes directly; otherwise via ssh to the engine machine, audio returned with the result.

Unreachable / non-JSON reply / audio checksum mismatch are all `ok=False` too; callers only look at ok to decide whether to fall back to Xiaoxiao.
"""
from __future__ import annotations

import base64
import hashlib
import json
import subprocess

from .. import hostid
from . import director, engine
from .profiles import SSH

REMOTE = "Personal/Gideon/bin/gideon-voice synth --json - --inline"


def _fail(message: str, code: str = "unreachable", stage: str = "ssh") -> dict:
    return {"ok": False, "code": code, "stage": stage, "message": message, "metrics": {}}


def speak(req: dict, *, cfg: dict | None = None, run=subprocess.run, host: str | None = None) -> dict:
    """→ result of engine.synth; on success also `wav` (bytes, 24kHz mono WAV), without `wav_b64`."""
    if not isinstance(req, dict):
        return _fail("request must be a JSON object", "bad_request", "plan")
    try:
        cfg = cfg or engine.load()
        target, here = cfg["engine"]["host"], host or hostid.host_id()
    except Exception as e:                  # broken config / machine not registered: still give the caller a result it can fall back from
        return _fail(f"{type(e).__name__}: {str(e)[:200]}", "engine_error", "plan")
    if here == target:
        res = engine.synth(req, cfg=cfg, run=run, inline=True)
    else:
        limit = min(max(director.number(req.get("timeout_s")) or cfg["limits"]["timeout_s"], 1.0), 60.0)
        try:
            r = run([*SSH, target, REMOTE], input=json.dumps(req, ensure_ascii=False), capture_output=True, text=True,
                    timeout=limit + 10)
        except (OSError, subprocess.TimeoutExpired) as e:
            return _fail(f"ssh {target}:{type(e).__name__}")
        try:
            res = json.loads(r.stdout.strip().split("\n")[-1])        # split on newline only: recognized text may contain U+2028
        except (ValueError, IndexError):
            res = None
        if not isinstance(res, dict) or "ok" not in res:
            return _fail(f"{target} returned no result (exit code {r.returncode})")
    if res["ok"]:
        try:
            wav = base64.b64decode(res["audio"].pop("wav_b64"), validate=True)
            good = hashlib.sha256(wav).hexdigest() == res["audio"]["sha256"]
        except (KeyError, TypeError, ValueError, AttributeError):
            good = False
        if not good:
            return _fail("returned audio failed verification")
        res["wav"] = wav
    return res
