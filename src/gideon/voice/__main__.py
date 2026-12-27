# -*- coding: utf-8 -*-
"""bin/gideon-voice command line: the last line is always JSON; exit code 0 = ok, 1 = clear failure, 2 = usage error."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import sys
import tempfile
from pathlib import Path

from .. import hostid
from . import VoiceFail, clips, engine, guard, install, upgrade


def _request(a: argparse.Namespace) -> dict:
    if a.json:
        raw = sys.stdin.read() if a.json == "-" else Path(a.json).read_text(encoding="utf-8")
        req = json.loads(raw)
    else:
        req = {"text": a.text}
    if isinstance(req, dict):
        req |= {k: v for k, v in (("voice_id", a.voice), ("mood", a.mood), ("timeout_s", a.timeout)) if v is not None}
    return req


def _out_path(raw: str) -> Path:
    out = Path(raw).resolve()
    if out.suffix != ".wav" or any((p / ".git").exists() for p in out.parents):
        raise VoiceFail("bad_request", "--out must be a .wav outside any git worktree", "plan")
    return out


def _speak(cfg: dict, a: argparse.Namespace) -> dict:
    """The whole voice-speak graph (any machine). Audio goes to --out (600, never inside a git worktree)."""
    from . import speakflow
    out = _out_path(a.out) if a.out else None
    res = speakflow.speak(a.text, origin=a.origin, voice_id=a.voice, mood=a.mood, alert=a.alert, cfg=cfg)
    wav = res.pop("wav", None)
    if wav:
        res |= {"bytes": len(wav), "sha256": hashlib.sha256(wav).hexdigest()}
        if out:
            out = _out_path(a.out)           # synthesis takes tens of seconds; check the destination again before writing
            fd, part = tempfile.mkstemp(dir=out.parent, suffix=".part")     # 600; replace the old file only once fully written
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(wav)
                os.replace(part, out)
            finally:
                Path(part).unlink(missing_ok=True)
            res["path"] = str(out)
    return res


def _switch(cfg: dict, on: bool) -> bool:
    """Disable / enable: flag on the engine host + flag on the NAS (other machines stop playing the recording library by it). Disable local first then NAS; enable reversed."""
    home = engine.home_of(cfg)
    if not (home / engine.MARK).is_file():
        raise VoiceFail("not_installed", "engine not installed", "install")
    with engine.lock(home, 30, name=".switch.lock", busy="another disable / enable is not finished"):     # interleaved, the two flags would disagree
        if not (home / engine.MARK).is_file():      # purged while queued: the NAS flag stays
            raise VoiceFail("not_installed", "engine not installed", "install")
        if not on:
            enabled = install.set_enabled(cfg, False)
            clips.set_enabled(cfg, False)
            return enabled
        clips.set_enabled(cfg, True)
        return install.set_enabled(cfg, True)


def _stop(signum, _frame) -> None:
    raise SystemExit(128 + signum)      # run finally: stop the child, delete the temp directory


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gideon-voice", description="local speech synthesis (docs/design/voice-engine.md)")
    ap.add_argument("--config", type=Path, help="use another voice.toml (for acceptance)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("synth", help="synthesize one line and check the words")
    src = s.add_mutually_exclusive_group(required=True)
    src.add_argument("--text")
    src.add_argument("--json", help="director sheet JSON file, - = stdin")
    s.add_argument("--voice")
    s.add_argument("--mood")
    s.add_argument("--timeout", type=float, help="total time limit in seconds (1-60)")
    s.add_argument("--out", help="where to write the audio (a .wav at the external-disk location)")
    s.add_argument("--inline", action="store_true", help="put the audio in audio.wav_b64 of the result")
    s.add_argument("--min-free", type=int, help="for acceptance: raise the free floor (only stricter)")
    s.add_argument("--expect", help="for acceptance: check against these words")
    s.add_argument("--engine-tag", help="when changing version: try an engine installed but not switched to")
    i = sub.add_parser("install", help="install an engine and switch to it (idempotent)")
    i.add_argument("--models-from", type=Path, help="directory with existing models; copied if checksums match, no download")
    sub.add_parser("status")
    t = sub.add_parser("selftest", help="without loading the model, check post-processing / tag whitelist / tones / offline")
    t.add_argument("--engine-tag", help="check an engine installed but not switched to")
    q = sub.add_parser("speak", help="run the whole graph: rewrite → find an existing recording → synthesize only if none → store (any machine)")
    q.add_argument("--text", required=True)
    q.add_argument("--origin", required=True, help="broadcast / departure / chat; anything else is always Xiaoxiao")
    q.add_argument("--voice")
    q.add_argument("--mood")
    q.add_argument("--alert", action="store_true", help="safety alert (always Xiaoxiao)")
    q.add_argument("--out", help="where to write the audio (.wav)")
    u = sub.add_parser("upgrade", help="check for a new version: install alongside → smoke test → switch only if it passes (major versions ask first)")
    u.add_argument("--scheduled", action="store_true", help="the scheduled tick: once a day, only inside the window")
    u.add_argument("--check", action="store_true", help="only show what can be upgraded, change nothing")
    u.add_argument("--allow", default="", help="major versions approved, such as mlx-audio-0.7")
    u.add_argument("--retry", action="store_true", help="retry a version that failed and was given up")
    sub.add_parser("rollback", help="switch back to the previous engine")
    sub.add_parser("disable")
    sub.add_parser("enable")
    p = sub.add_parser("purge", help="disable and delete completely; by default only list")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--nas", action="store_true", help="also delete the voice profiles and recording library on the NAS (unrecoverable)")
    a = ap.parse_args(argv)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _stop)
    try:
        cfg = engine.load(a.config)
        if a.cmd == "speak":
            res = _speak(cfg, a)
        elif (h := hostid.host_id()) != cfg["engine"]["host"]:
            raise VoiceFail("bad_request", f"runs only on {cfg['engine']['host']} (this is {h}); other machines use gideon.voice.client.speak", "host")
        elif a.cmd == "synth":
            if a.min_free is not None:
                cfg["limits"]["min_free_pct"] = max(a.min_free, cfg["limits"]["min_free_pct"])
            try:
                req = _request(a)
            except (OSError, ValueError):
                raise VoiceFail("bad_request", "request unreadable or not JSON", "plan") from None
            res = engine.synth(req, cfg=cfg, out=a.out, inline=a.inline, expect=a.expect, tag=a.engine_tag)
        elif a.cmd == "install":
            if install.kept_auto(cfg):          # the one in use was auto-upgraded: repair it, ⛔ do not go back to the version pinned in the repo
                res = {"ok": True, "engine": install.repair(cfg), "kept": "version installed by auto-upgrade"}
            else:
                install.build(cfg, source=a.models_from)
                res = {"ok": True, "engine": install.switch(cfg, cfg["engine"]["tag"])}
        elif a.cmd == "upgrade":
            res = upgrade.run(cfg, scheduled=a.scheduled, check_only=a.check, allow=a.allow, retry=a.retry)
        elif a.cmd == "rollback":
            res = upgrade.rollback(cfg)
        elif a.cmd == "status":
            res = install.status(cfg, guard.MacProbe())
        elif a.cmd == "selftest":
            res = engine.selftest(cfg, tag=a.engine_tag)
        elif a.cmd in ("disable", "enable"):
            res = {"ok": True, "enabled": _switch(cfg, a.cmd == "enable")}
        else:
            res = install.purge(cfg, yes=a.yes, nas=a.nas)
    except VoiceFail as e:
        res = {"ok": False, "code": e.code, "stage": e.stage, "message": e.message}
    except Exception as e:                      # broken config etc.: still give the caller JSON so it can fall back to Xiaoxiao
        res = {"ok": False, "code": "engine_error", "stage": "", "message": f"{type(e).__name__}: {str(e)[:200]}"}
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
