# -*- coding: utf-8 -*-
"""Voice profiles: the source of truth is on the NAS; the local external disk only keeps a following cache (700 / 600). Each synthesis compares checksums first and re-fetches only on change.

NAS unreadable → use the cache (result marked `source=cache`); NAS says the voice does not exist → delete the local cache too. ⛔ Never into git, never off the home machines.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

from . import VoiceFail
from .director import VOICE_ID, check_profile

REF_ID = re.compile(r"[A-Za-z0-9_-]{1,40}")
NAME = re.compile(rf"profile\.json|ref/{REF_ID.pattern}\.wav")
SSH = ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", "-o", "LogLevel=ERROR")
MAX_BYTES = 40 << 20
GONE, NO_ROOT, NO_ENTER = 44, 45, 46


def _digest_lines(d: Path) -> dict[str, str]:
    return {str(p.relative_to(d)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted([d / "profile.json", *(d / "ref").glob("*.wav")]) if p.is_file()}


def voice_sha(digests: dict[str, str]) -> str:
    """Fingerprint of a voice: checksums of the profile + every reference clip; changes whenever any of them does (the clip library is separated by it)."""
    lines = "\n".join(f"{v} {k}" for k, v in sorted(digests.items()))
    return hashlib.sha256(lines.encode()).hexdigest()[:16]


def _digests(listing: str) -> dict[str, str]:
    """`sha256sum` output → {file name: checksum}, only profile and reference clips."""
    out = {}
    for line in listing.splitlines():
        sha, _, name = line.partition("  ")
        if re.fullmatch(r"[0-9a-f]{64}", sha) and NAME.fullmatch(name):
            out[name] = sha
    return out


def fingerprint(cfg: dict, voice: str, run=subprocess.run, *, flag: str, tag_file: str = "",
                timeout: float = 8) -> dict | None:
    """Only ask the NAS "which version is this voice now", without fetching clips (for other machines looking up the clip library). → {"version", "sha", "disabled"[, "engine_tag"]};
    unreadable / no such voice / bad profile → None. flag = disable flag file; tag_file = the engine machine's record of the version in use (absent if never recorded)."""
    if not isinstance(voice, str) or not VOICE_ID.fullmatch(voice):
        return None
    # the record exists but cannot be read = the whole call fails: ⛔ do not treat it as never recorded and use the old tag pinned in the repo
    mark = f'[ ! -e {tag_file} ] || {{ t=$(tr -d "[:space:]" < {tag_file}) && [ -n "$t" ] && echo "ENGINE $t"; }} || exit 1; ' if tag_file else ""
    r = _ssh(cfg, f"cd {cfg['profiles']['dir']}/{voice} || exit {GONE}; [ -e {flag} ] && echo DISABLED; {mark}"
                  "sha256sum profile.json ref/*.wav && echo ---- && cat profile.json", run, timeout)
    if r is None or r.returncode != 0:
        return None
    listing, sep, body = r.stdout.decode("utf-8", "replace").partition("----\n")
    digests = _digests(listing)
    try:
        version = json.loads(body)["version"]
    except (ValueError, KeyError, TypeError):
        return None
    if not sep or "profile.json" not in digests or not isinstance(version, str):
        return None
    res = {"version": version, "sha": voice_sha(digests), "disabled": "DISABLED" in listing.splitlines()}
    tag = next((x[7:].strip() for x in listing.splitlines() if x.startswith("ENGINE ")), "")
    return {**res, "engine_tag": tag} if tag else res


def _ssh(cfg: dict, script: str, run, timeout: float) -> subprocess.CompletedProcess | None:
    try:
        return run([*SSH, cfg["profiles"]["host"], script], capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _within(deadline: float | None, cap: float) -> float:
    """Max wait for this ssh step: at most cap, and at most the time left for the whole request (deadline is in time.monotonic terms)."""
    if deadline is None:
        return cap
    if (left := deadline - time.monotonic()) <= 0:
        raise VoiceFail("timeout", "time limit reached while reading the voice profile", "profile")
    return min(cap, left)


def _pull(cfg: dict, voice: str, want: dict[str, str], cache: Path, run, deadline: float | None) -> bool:
    """→ False = connection lost mid-fetch (cache untouched)."""
    root = cfg["profiles"]["dir"]
    # head truncates on the NAS side: an oversized clip is never read whole into local memory; once truncated the checksum below will not match
    r = _ssh(cfg, f"tar cf - -C {root}/{voice} {' '.join(sorted(want))} | head -c {MAX_BYTES + 1}", run, _within(deadline, 15))
    if r is None or r.returncode != 0:
        return False
    if len(r.stdout) > MAX_BYTES:
        raise VoiceFail("nas_unavailable", "voice profile too large", "profile")
    new = cache.with_name(f".new-{voice}-{os.getpid()}")
    shutil.rmtree(new, ignore_errors=True)
    (new / "ref").mkdir(parents=True, mode=0o700)
    try:
        with tarfile.open(fileobj=io.BytesIO(r.stdout)) as t:
            for m in t:
                if m.isfile() and m.name in want:
                    f = new / m.name
                    f.write_bytes(t.extractfile(m).read())
                    f.chmod(0o600)
        if _digest_lines(new) != want:
            raise VoiceFail("nas_unavailable", "fetched voice profile fails its checksum", "profile")
        load_local(new, voice)                  # replace the cache only if the new profile itself is usable, so offline use still has the previous one
        old = cache.with_name(f".old-{voice}-{os.getpid()}")
        if cache.exists():
            cache.rename(old)
        new.rename(cache)
        cache.chmod(0o700)
        shutil.rmtree(old, ignore_errors=True)
        return True
    except tarfile.TarError:
        raise VoiceFail("nas_unavailable", "fetched voice profile is broken", "profile") from None
    finally:
        shutil.rmtree(new, ignore_errors=True)


def load_local(d: Path, voice: str) -> dict:
    try:
        prof = json.loads((d / "profile.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise VoiceFail("profile_bad", "cannot read profile.json", "profile") from None
    texts = prof.get("ref_texts") if isinstance(prof, dict) else None
    if not isinstance(texts, dict) or prof.get("voice_id") != voice or not isinstance(prof.get("version"), str):
        raise VoiceFail("profile_bad", "bad voice_id / version / ref_texts in the profile", "profile")
    if not all(REF_ID.fullmatch(i) and isinstance(t, str) for i, t in texts.items()):
        raise VoiceFail("profile_bad", "ref_texts keys must be clip names and values must be text", "profile")
    lost = [i for i in texts if not (d / "ref" / f"{i}.wav").is_file()]
    if lost:
        raise VoiceFail("profile_bad", f"missing reference clips {','.join(lost)}", "profile")
    check_profile(prof)
    return prof


def sync(cfg: dict, home: Path, voice: str, run=subprocess.run, *, deadline: float | None = None) -> dict:
    """→ {"profile", "ref_dir", "sha"(fingerprint of profile + clips), "source": nas | cache}"""
    if not isinstance(voice, str) or not VOICE_ID.fullmatch(voice):
        raise VoiceFail("bad_request", "invalid voice name", "profile")
    base = home / "profiles"
    base.mkdir(mode=0o700, exist_ok=True)
    cache, root = base / voice, cfg["profiles"]["dir"]
    for half in base.glob(f".new-{voice}-*"):   # clip copies left by a fetch that was killed midway
        shutil.rmtree(half, ignore_errors=True)
    for left in base.glob(f".old-{voice}-*"):   # killed midway through swapping the cache: put the previous one back
        if cache.exists():
            shutil.rmtree(left, ignore_errors=True)
        else:
            left.rename(cache)
    r = _ssh(cfg, f"cd {root} || exit {NO_ROOT}; [ -e {voice} ] || exit {GONE}; cd {voice} || exit {NO_ENTER}; "
                  "sha256sum profile.json ref/*.wav", run, _within(deadline, 8))
    source = "nas"
    if r is not None and r.returncode == GONE:
        shutil.rmtree(cache, ignore_errors=True)
        raise VoiceFail("profile_missing", f"{voice} is not on the NAS", "profile")
    if r is None or r.returncode != 0:
        if not cache.is_dir():
            raise VoiceFail("nas_unavailable", f"cannot read the NAS and there is no local cache of {voice}", "profile")
        source = "cache"
    else:
        want = _digests(r.stdout.decode("utf-8", "replace"))
        if "profile.json" not in want:
            raise VoiceFail("profile_bad", "the profile on the NAS has no profile.json", "profile")
        if not cache.is_dir() or _digest_lines(cache) != want:
            if not _pull(cfg, voice, want, cache, run, deadline):
                if not cache.is_dir():
                    raise VoiceFail("nas_unavailable", "failed to fetch the voice profile", "profile")
                source = "cache"
    return {"profile": load_local(cache, voice), "ref_dir": str(cache / "ref"),
            "sha": voice_sha(_digest_lines(cache)), "source": source}
