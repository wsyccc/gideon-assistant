# -*- coding: utf-8 -*-
"""Synthesize one item (engine machine only): check switch and memory → sync profile → OmniVoice process synthesizes and exits → Whisper process checks words and exits → deliver audio.

Only one model in memory at a time; processes are gone after speaking, nothing resident. Any wrong step raises `VoiceFail`, `synth` turns it into `{"ok": false, "code", ...}`,
and the caller falls back to Xiaoxiao; ⛔ audio that fails the word check is not delivered. A straight line; orchestration (rewrite / find an existing recording / fall back) lives in the upper graph, no graph here."""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path

from ..config import REPO_ROOT
from . import VoiceFail, director, guard, profiles, textcheck

CONFIG = REPO_ROOT / "config" / "voice.toml"
WORKER = Path(__file__).with_name("worker.py")
SRC = Path(__file__).resolve().parents[2]
MARK = ".gideon-voice"            # only a directory containing this counts as an engine dir (purge only deletes marked ones)
OFF = "DISABLED"
SANDBOX = "/usr/bin/sandbox-exec"
NO_NETWORK = "(version 1)(allow default)(deny network*)"


def load(path: Path | None = None) -> dict:
    return tomllib.loads((path or CONFIG).read_text(encoding="utf-8"))


def home_of(cfg: dict) -> Path:
    return Path(cfg["engine"]["home"])


def engine_dir(cfg: dict, tag: str | None = None) -> Path:
    """The engine set in use (current symlink); tag = name one installed but not yet switched to (try before switching versions). Not installed → not_installed."""
    home = home_of(cfg)
    if not (home / MARK).is_file():
        raise VoiceFail("not_installed", f"{home} has no engine (run bin/gideon-voice install on {cfg['engine']['host']})", "install")
    if tag is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,60}", tag):
        raise VoiceFail("bad_request", "invalid engine tag", "install")
    cur = home / "current" if tag is None else home / "engines" / tag
    if not (cur / "engine.json").is_file() or not (cur / "venv/bin/python").exists():
        raise VoiceFail("not_installed", "engine incomplete, rerun bin/gideon-voice install", "install")
    return cur.resolve()


def engine_info(cfg: dict, tag: str | None = None) -> dict:
    return json.loads((engine_dir(cfg, tag) / "engine.json").read_text(encoding="utf-8"))


def check_enabled(cfg: dict) -> None:
    if (home_of(cfg) / OFF).exists():
        raise VoiceFail("disabled", "speech synthesis is disabled (turn on with bin/gideon-voice enable)", "install")


@contextmanager
def lock(home: Path, wait_s: float, clock=time.monotonic, *, name: str = ".lock", busy: str = "previous item not finished"):
    path, fd, end = home / name, -1, clock() + wait_s
    try:
        while True:
            if fd < 0:
                try:
                    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
                except FileNotFoundError:
                    raise VoiceFail("not_installed", "engine directory was just removed", "lock") from None
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # directory purged while queued: we hold a deleted lock file and others would create a new one → take it again
                if path.exists() and os.fstat(fd).st_ino == path.stat().st_ino:
                    break
                os.close(fd)
                fd = -1
            except BlockingIOError:
                if clock() >= end:
                    raise VoiceFail("busy", busy, "lock") from None
                time.sleep(0.05)
        yield fd
    finally:
        if fd >= 0:
            os.close(fd)


@contextmanager
def job_dir(home: Path):
    """Temp dir (700), removed whole after use; while holding the lock other job-* are leftovers of a killed run, removed too."""
    tmp = home / "tmp"
    tmp.mkdir(mode=0o700, exist_ok=True)
    for old in tmp.glob("job-*"):
        shutil.rmtree(old, ignore_errors=True)
    d = tmp / f"job-{os.getpid()}-{secrets.token_hex(4)}"
    d.mkdir(mode=0o700)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def child_env(d: Path) -> dict:
    """Child environment built from scratch: no secrets; model libraries fully offline."""
    return {"PATH": "/usr/bin:/bin", "HOME": str(d), "TMPDIR": str(d), "HF_HOME": str(d / "hf"), "LANG": "en_US.UTF-8",
            "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1",
            "TOKENIZERS_PARALLELISM": "false"}


def check_out(cfg: dict, out: str) -> Path:
    """Audio may only land in the external-disk target and not in any git worktree (recordings / audio never enter git, no data on the main disk)."""
    p = Path(out)
    real = p.parent.resolve() / p.name
    root = home_of(cfg).parent.resolve()
    if not p.is_absolute() or p.suffix != ".wav" or not real.is_relative_to(root) or not real.parent.is_dir():
        raise VoiceFail("bad_request", f"output must be a .wav in an existing directory under {root}", "plan")
    if any((q / ".git").exists() for q in real.parents) or real.is_symlink():
        raise VoiceFail("bad_request", "audio must not be written into a git worktree", "plan")
    return real


def _worker(ctx: dict, stage: str, job: dict) -> dict:
    d = ctx["dir"]
    left = ctx["deadline"] - time.monotonic()
    job = {"mode": stage, "dir": str(d), "src": str(SRC), "cache_mb": ctx["limits"]["cache_mb"],
           "parent": os.getpid(), "ttl_s": left + 2, **job}
    f = d / f"{stage}.json"
    f.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
    argv = [str(ctx["engine"] / "venv/bin/python"), "-I", "-B", str(WORKER), str(f)]
    if sys.platform == "darwin":                # system-level network block: recordings and text cannot leave at kernel level
        argv = [SANDBOX, "-p", NO_NETWORK, *argv]
    # the engine process inherits the lock: if the parent is killed while the old process is stuck in native code, the next item cannot lock, so models never stack
    return guard.run_job(argv, d, stage, probe=ctx["probe"], limits=ctx["limits"], deadline=ctx["deadline"],
                         env=child_env(d), metrics=ctx["metrics"], keep_fds=(ctx["lock_fd"],))


def _deliver(cfg: dict, wav: Path, out: Path | None, inline: bool) -> dict:
    data = wav.read_bytes()
    res = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    if out is not None:
        _write(cfg, out, data)
        res["path"] = str(out)
    if inline:
        res["wav_b64"] = base64.b64encode(data).decode()
    return res


def _write(cfg: dict, out: Path, data: bytes) -> None:
    """Hold the directory handle first, verify it is the target directory, then only use the handle: swapping the path for a symlink midway cannot redirect the write."""
    try:
        dfd = os.open(out.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:                                 # gone / turned into a symlink
        raise VoiceFail("bad_request", "output directory changed, not writing", "deliver") from None
    part = f".{out.name}.{secrets.token_hex(8)}.part"
    try:
        if check_out(cfg, str(out)) != out or not os.path.samestat(os.fstat(dfd), os.stat(out.parent)):
            raise VoiceFail("bad_request", "output directory changed, not writing", "deliver")
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(part, out.name, src_dir_fd=dfd, dst_dir_fd=dfd)
        with os.fdopen(os.open(out.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd), "rb") as f:
            if f.read() != data:
                raise VoiceFail("engine_error", "audio read back differs after writing", "deliver")
    finally:
        try:
            os.unlink(part, dir_fd=dfd)
        except FileNotFoundError:
            pass
        os.close(dfd)


def _synth(cfg: dict, req: dict, res: dict, *, probe, run, out: str | None, inline: bool, expect: str | None,
           tag: str | None) -> None:
    limits = cfg["limits"]
    timeout = director.number(req.get("timeout_s")) or limits["timeout_s"]
    deadline = time.monotonic() + min(max(timeout, 1.0), 60.0)
    home, voice = home_of(cfg), req.get("voice_id") or cfg["engine"]["default_voice"]
    engine_dir(cfg, tag)                       # report not_installed first (the lock file lives in the engine dir)
    check_enabled(cfg)
    if out is None and not inline:
        raise VoiceFail("bad_request", "give out or inline", "plan")
    dest = check_out(cfg, out) if out is not None else None
    with lock(home, min(limits["lock_wait_s"], deadline - time.monotonic())) as held:
        check_enabled(cfg)                     # may have been disabled / switched / removed while queued: decide which set is in use only after locking
        engine = engine_dir(cfg, tag)
        res["engine"] = {k: engine_info(cfg, tag).get(k) for k in ("tag", "mlx_audio", "model_revision")}
        _run_locked(cfg, req, res, held=held, engine=engine, voice=voice, deadline=deadline, probe=probe, run=run, dest=dest,
                    inline=inline, expect=expect)


def _run_locked(cfg: dict, req: dict, res: dict, *, held: int, engine: Path, voice: str, deadline: float, probe, run,
                dest: Path | None, inline: bool, expect: str | None) -> None:
    limits, home = cfg["limits"], home_of(cfg)
    with job_dir(home) as d:
        res["metrics"]["free_pct"] = probe.free_pct()
        guard.ensure_free(probe, limits, "memory")
        prof = profiles.sync(cfg, home, voice, run, deadline=deadline)
        res["voice"] = {"voice_id": voice, "version": prof["profile"]["version"], "sha": prof["sha"], "source": prof["source"]}
        todo = director.plan(prof["profile"], req)
        res["notes"], res["text"] = todo["notes"], todo["text"]
        res["moods"] = [s["mood"] for s in todo["segments"]]
        ctx = {"dir": d, "deadline": deadline, "limits": limits, "engine": engine, "probe": probe, "metrics": res["metrics"],
               "lock_fd": held}
        wav = d / "out.wav"
        tail = director.number(prof["profile"].get("trailing_silence_s")) or 0.25
        res["audio"] = _worker(ctx, "synth", {
            "model": str(engine / "models/omnivoice"), "ref_dir": prof["ref_dir"], "segments": todo["segments"],
            "pause_s": todo["pause_s"], "tail_s": min(tail, 1.0), "out": str(wav)})
        got = _worker(ctx, "asr", {"model": str(engine / "models/whisper"), "wav": str(wav), "text": expect or todo["text"]})
        res["check"] = {"heard": got["heard"], **textcheck.judge(got["want_n"], got["heard_n"], got["want_py"], got["heard_py"])}
        if not res["check"]["ok"]:
            raise VoiceFail("verify_failed", "spoken words do not match the text:" + ";".join(res["check"]["diffs"][:3]), "asr")
        if time.monotonic() >= deadline:
            raise VoiceFail("timeout", "past the deadline after word check, not delivering", "deliver")
        if expect is not None:                  # passing against other words does not mean the original was spoken correctly
            raise VoiceFail("bad_request", "--expect is only for testing a failed word check; no audio is delivered with it", "deliver")
        res["audio"] |= _deliver(cfg, wav, dest, inline)


def synth(req: dict, *, cfg: dict | None = None, probe=None, run=subprocess.run, out: str | None = None,
          inline: bool = False, expect: str | None = None, tag: str | None = None) -> dict:
    """req = director sheet (design doc "request"). Always returns a dict: ok=True with audio; ok=False with code / stage / message.
    expect is for acceptance only: check against other words to take the real "word check failed" path. tag is for version switching: try an installed, not yet active set."""
    cfg = cfg or load()
    t0, res = time.monotonic(), {"ok": False, "metrics": {}}
    try:
        if not isinstance(req, dict):
            raise VoiceFail("bad_request", "request must be a JSON object", "plan")
        _synth(cfg, req, res, probe=probe or guard.MacProbe(), run=run, out=out, inline=inline, expect=expect, tag=tag)
        res["ok"] = True
    except VoiceFail as e:
        res |= {"code": e.code, "stage": e.stage, "message": e.message}
        res.get("audio", {}).pop("wav_b64", None)
    except Exception as e:                      # on any surprise still give the caller a result it can fall back from
        res |= {"code": "engine_error", "stage": "", "message": f"{type(e).__name__}: {str(e)[:200]}"}
    stages = [m for m in res["metrics"].values() if isinstance(m, dict) and "peak_gb" in m]
    res["metrics"] |= {"wall_s": round(time.monotonic() - t0, 2), "peak_gb": max((m["peak_gb"] for m in stages), default=0.0),
                       "min_free_pct": min((m["min_free_pct"] for m in stages), default=None),
                       "swapouts_delta": sum(m["swapouts_delta"] or 0 for m in stages), "leftover": any(m["leftover"] for m in stages)}
    return res


def selftest(cfg: dict, probe=None, tag: str | None = None) -> dict:
    """No model loaded: check post-processing, tag whitelist and offline mode in the engine venv. Run before and after switching engines."""
    home = home_of(cfg)
    engine_dir(cfg, tag)                       # recognise the engine dir before touching its tmp
    metrics: dict = {}
    with lock(home, 10) as held, job_dir(home) as d:
        ctx = {"dir": d, "deadline": time.monotonic() + 60, "limits": cfg["limits"], "engine": engine_dir(cfg, tag),
               "probe": probe or guard.MacProbe(), "metrics": metrics, "lock_fd": held}
        return {**_worker(ctx, "selftest", {}), "metrics": metrics["selftest"]}
