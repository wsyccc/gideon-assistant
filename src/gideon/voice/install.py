# -*- coding: utf-8 -*-
"""Install / switch / disable / delete the engine (engine machine only). Install = build a new set under engines/<tag>/, write engine.json only after checksums pass, then switch `current` atomically;
auto-upgrade (`upgrade.py`) builds another set alongside with `build_candidate` → smoke test → `switch`; on failure the old one stays in use.
`switch` also records the tag in use on the NAS; other machines look up the clip library by it."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from ..config import REPO_ROOT
from . import VoiceFail, clips, engine, profiles

REQS = REPO_ROOT / "requirements-voice.txt"
LOCK = {"name": ".install.lock", "busy": "another install / delete is running"}
IMPORTS = "import mlx_audio, pypinyin, scipy, soundfile"
TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,60}")
NAS_DIR = re.compile(r"(/volume1/homes/ai_agent/gideon/voice[a-z0-9-]*)/profiles")
CALL_TIMEOUT = 3600            # a hung pip / download must not hold the install lock forever
# don't load site (-S) while running pip online: .pth startup code of installed packages is not executed; then add the package dir back so pip sees it
PIP_NO_SITE = ("import runpy,sys,sysconfig; sys.path.append(sysconfig.get_path('purelib')); "
               "runpy.run_module('pip', run_name='__main__', alter_sys=True)")
PARTS = ("engine.json", "venv/bin/python", "models/omnivoice", "models/whisper")


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        while b := f.read(8 << 20):
            h.update(b)
    return h.hexdigest()


def _call(run, argv: list[str], what: str, env: dict | None = None):
    try:
        r = run(argv, capture_output=True, text=True, env=env, timeout=CALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise VoiceFail("timeout", f"{what}: exceeded {CALL_TIMEOUT} s", "install") from None
    if r.returncode != 0:
        raise VoiceFail("engine_error", f"{what} failed: {(r.stderr or r.stdout or '').strip()[-300:]}", "install")
    return r


def ensure_home(cfg: dict) -> Path:
    home = engine.home_of(cfg)
    if not home.parent.is_dir():
        raise VoiceFail("not_installed", f"external disk not mounted: {home.parent}", "install")
    if home.is_dir() and any(home.iterdir()) and not (home / engine.MARK).is_file():
        raise VoiceFail("not_installed", f"{home} already holds something else, leaving it alone", "install")
    home.mkdir(mode=0o700, exist_ok=True)
    home.chmod(0o700)
    (home / engine.MARK).touch(mode=0o600)
    for sub in ("engines", "tmp", "profiles"):
        (home / sub).mkdir(mode=0o700, exist_ok=True)
    return home


def fetch_model(name: str, spec: dict, dest: Path, source: Path | None, run) -> None:
    """File by file: present with the right checksum -> skip; a correct one in source -> copy (⛔ source untouched); otherwise download the pinned revision."""
    for rel, want in spec["files"].items():
        f = dest / rel
        if f.is_file() and _sha(f) == want:
            continue
        f.parent.mkdir(parents=True, exist_ok=True)
        part = f.with_name(f.name + ".part")
        src = source / spec["repo"].split("/")[1] / rel if source else None
        if src is not None and src.is_file() and _sha(src) == want:      # stale local file: download the pinned revision instead
            shutil.copyfile(src, part)
        else:
            url = f"https://huggingface.co/{spec['repo']}/resolve/{spec['revision']}/{rel}"
            _call(run, ["/usr/bin/curl", "-sfL", "--retry", "3", "-o", str(part), url], f"download {name}/{rel}")
        if (got := _sha(part)) != want:
            part.unlink()
            raise VoiceFail("engine_error", f"{name}/{rel} checksum mismatch ({got[:12]})", "install")
        os.replace(part, f)


def build(cfg: dict, *, source: Path | None = None, run=subprocess.run, reqs: Path = REQS) -> Path:
    """Build one engine set (idempotent) without switching. An installed one also gets model checksums and a test import verified, and is repaired if broken."""
    tag = cfg["engine"]["tag"]
    if not TAG.fullmatch(tag):
        raise VoiceFail("bad_request", "invalid engine tag", "install")
    home = ensure_home(cfg)
    with engine.lock(home, 5, **LOCK):          # two installs writing the same venv / .part would corrupt it
        # repairing the set in use: hold the synthesis lock too, don't rebuild its venv halfway through speaking
        d = home / "engines" / tag              # an installed set (in use, or being tried with --engine-tag) may have readers
        in_use = (d / "engine.json").is_file() or (home / "current").resolve() == d.resolve()
        with engine.lock(home, 90) if in_use else contextlib.nullcontext():
            return _build(cfg, home, tag, source=source, run=run, reqs=reqs)


def _build(cfg: dict, home: Path, tag: str, *, source: Path | None, run, reqs: Path) -> Path:
    d, reqs_sha = home / "engines" / tag, _sha(reqs)
    info = d / "engine.json"
    pinned = {"requirements_sha": reqs_sha, "model_revision": cfg["models"]["omnivoice"]["revision"],
              "asr_revision": cfg["models"]["whisper"]["revision"]}
    py = d / "venv/bin/python"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home / "tmp"), "TMPDIR": str(home / "tmp"), "PIP_NO_CACHE_DIR": "1",
           "PIP_DISABLE_PIP_VERSION_CHECK": "1", "LANG": "en_US.UTF-8"}
    if info.is_file():
        old = json.loads(info.read_text("utf-8"))
        if all(old.get(k) == v for k, v in pinned.items()):
            if py.exists() and run([str(py), "-I", "-B", "-c", IMPORTS], capture_output=True, text=True, env=env).returncode == 0:
                for name, spec in cfg["models"].items():
                    fetch_model(name, spec, d / "models" / name, source, run)
                return d
            shutil.rmtree(d / "venv", ignore_errors=True)       # dependencies missing: rebuild the venv
        elif (home / "current").resolve() == d.resolve():
            raise VoiceFail("bad_request", "the engine in use is not modified in place: change [engine].tag when dependencies or models change", "install")
    info.unlink(missing_ok=True)
    d.mkdir(mode=0o700, exist_ok=True)
    if not py.exists():
        _call(run, [getattr(sys, "_base_executable", "") or sys.executable, "-m", "venv", str(d / "venv")], "create venv", env)
    _call(run, [*_pip_install(py), "-r", str(reqs)], "install dependencies", env)
    _call(run, [str(py), "-I", "-B", "-c", IMPORTS], "test import after install", env)
    for name, spec in cfg["models"].items():
        fetch_model(name, spec, d / "models" / name, source, run)
    pins = dict(re.findall(r"^([A-Za-z0-9_-]+)==(\S+)$", reqs.read_text("utf-8"), re.M))
    data = {"tag": tag, "python": sys.version.split()[0], **pinned, "mlx": pins.get("mlx"),
            "mlx_audio": pins.get("mlx-audio"), "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    part = info.with_suffix(".part")
    part.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(part, info)
    return d


def _child_env(home: Path) -> dict:
    return {"PATH": "/usr/bin:/bin", "HOME": str(home / "tmp"), "TMPDIR": str(home / "tmp"), "PIP_NO_CACHE_DIR": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1", "LANG": "en_US.UTF-8"}


def _pip_install(py: Path) -> list[str]:
    return [str(py), "-S", "-c", PIP_NO_SITE, "install", "-q", "--only-binary", ":all:"]


def _boxed() -> list[str]:
    """Network-less sandbox prefix (macOS only; the engine machine is friday)."""
    return [engine.SANDBOX, "-p", engine.NO_NETWORK] if sys.platform == "darwin" else []


def _git_sha1(p: Path) -> str:
    h = hashlib.sha1(f"blob {p.stat().st_size}\0".encode())
    with p.open("rb") as f:
        while b := f.read(8 << 20):
            h.update(b)
    return h.hexdigest()


def matches(p: Path, want: dict) -> bool:
    """Whether the local file is the upstream one: sha256 for large files, git blob checksum for small ones (all upstream gives)."""
    if not p.is_file():
        return False
    return _sha(p) == want["sha256"] if want.get("sha256") else _git_sha1(p) == want.get("git_sha1")


def _take_files(repo: str, revision: str, tree: dict, dest: Path, have: Path, run) -> dict:
    """Fill dest per the upstream list: hard-link files identical to the set in use (weight files are only replaced whole), download and verify the rest -> {file: sha256}."""
    out = {}
    for rel, want in tree.items():
        f, old = dest / rel, have / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        if matches(old, want):
            os.link(old, f)
        else:
            part = f.with_name(f.name + ".part")
            url = f"https://huggingface.co/{repo}/resolve/{revision}/{rel}"
            _call(run, ["/usr/bin/curl", "-sfL", "--retry", "3", "-o", str(part), url], f"download {rel}")
            if not matches(part, want):
                part.unlink()
                raise VoiceFail("engine_error", f"{rel} downloaded with a wrong checksum", "install")
            os.replace(part, f)
        out[rel] = _sha(f)
    return out


def current_files(cfg: dict, info: dict) -> dict:
    """Model list of the set in use {model: {file: sha256}}; auto-upgraded sets record it in engine.json, pinned ones use the config."""
    return info.get("files") or {n: dict(spec["files"]) for n, spec in cfg["models"].items()}


def build_candidate(cfg: dict, cand: dict, *, run=subprocess.run, reqs: Path = REQS) -> Path:
    """Install a new version alongside, modelled on the set in use (cand = {"tag", "mlx_audio", "revision", "tree" | None}), without switching. Removed entirely if it fails.
    Dependencies: first the list of the set in use, then upgrade mlx-audio alone (others move only if it requires higher); the test import runs in a network-less sandbox."""
    tag = cand["tag"]
    if not TAG.fullmatch(tag) or not re.fullmatch(r"[0-9]+(\.[0-9]+)*(\.post[0-9]+)?", cand["mlx_audio"]):
        raise VoiceFail("bad_request", "invalid engine tag / version number", "install")
    home = ensure_home(cfg)
    with engine.lock(home, 5, **LOCK):
        cur, info = engine.engine_dir(cfg), engine.engine_info(cfg)     # which set is in use only counts once the lock is held
        d = home / "engines" / tag
        if d.resolve() == cur:
            raise VoiceFail("bad_request", "this set is in use, not modified in place", "install")
        shutil.rmtree(d, ignore_errors=True)                  # leftovers of an unfinished / failed-smoke-test install
        d.mkdir(mode=0o700)
        try:
            env, py = _child_env(home), d / "venv/bin/python"
            if cand.get("tree") is None and cand["revision"] != info["model_revision"]:
                raise VoiceFail("busy", "the set in use was just switched, check again next time", "install")
            pip = _pip_install(py)
            base = cur / "requirements.txt" if (cur / "requirements.txt").is_file() else reqs
            _call(run, [getattr(sys, "_base_executable", "") or sys.executable, "-m", "venv", str(d / "venv")], "create venv", env)
            _call(run, [*pip, "-r", str(base)], "install dependencies", env)
            _call(run, [*pip, f"mlx-audio=={cand['mlx_audio']}"], f"install mlx-audio {cand['mlx_audio']}", env)
            # from here the new packages are in the venv and starting this Python runs their startup code: always in the network-less sandbox
            box = _boxed()
            _call(run, [*box, str(py), "-m", "pip", "check"], "dependency check", env)
            frozen = _call(run, [*box, str(py), "-m", "pip", "freeze"], "record dependency list", env).stdout
            (d / "requirements.txt").write_text(frozen, encoding="utf-8")
            _call(run, [*box, str(py), "-I", "-B", "-c", IMPORTS], "test import after install", env)
            old = current_files(cfg, info)
            tree = cand.get("tree") or {rel: {"sha256": sha} for rel, sha in old["omnivoice"].items()}
            files = {}
            for name, spec in cfg["models"].items():
                mine = name == "omnivoice"
                files[name] = _take_files(
                    spec["repo"], cand["revision"] if mine else info["asr_revision"],
                    tree if mine else {rel: {"sha256": sha} for rel, sha in old[name].items()},
                    d / "models" / name, cur / "models" / name, run)
            pins = dict(re.findall(r"^([A-Za-z0-9_-]+)==(\S+)$", frozen, re.M))
            if pins.get("mlx-audio") != cand["mlx_audio"]:
                raise VoiceFail("engine_error", f"installed mlx-audio is {pins.get('mlx-audio')}", "install")
            data = {"tag": tag, "python": sys.version.split()[0], "requirements_sha": _sha(d / "requirements.txt"),
                    "model_revision": cand["revision"], "asr_revision": info["asr_revision"], "mlx": pins.get("mlx"),
                    "mlx_audio": pins["mlx-audio"], "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "auto": True, "base_tag": cfg["engine"]["tag"], "from": info["tag"], "files": files}
            part = d / "engine.json.part"
            part.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(part, d / "engine.json")
        except BaseException:
            shutil.rmtree(d, ignore_errors=True)
            raise
    return d


def discard(cfg: dict, tag: str) -> None:
    """Delete an auto-installed engine set that is not in use (failed its smoke test)."""
    home = engine.home_of(cfg)
    if not TAG.fullmatch(tag):
        return
    with engine.lock(home, 5, **LOCK), engine.lock(home, 90):
        d = home / "engines" / tag
        if d.resolve() != (home / "current").resolve():
            shutil.rmtree(d, ignore_errors=True)


def prune(cfg: dict, keep: set[str]) -> list[str]:
    """Remove old auto-installed engine sets; the one in use, those in keep and the repo-pinned one stay."""
    home, gone = engine.home_of(cfg), []
    with engine.lock(home, 5, **LOCK), engine.lock(home, 90):
        used = (home / "current").resolve()
        for d in sorted((home / "engines").iterdir()):
            if d.name in keep or d.name == cfg["engine"]["tag"] or d.resolve() == used:
                continue
            try:
                auto = json.loads((d / "engine.json").read_text("utf-8")).get("auto")
            except (OSError, ValueError):
                auto = True                                   # leftovers of an unfinished install
            if auto:
                shutil.rmtree(d, ignore_errors=True)
                gone.append(d.name)
    return gone


def _current_info(cfg: dict) -> tuple[Path, dict]:
    """Directory and engine.json of the set in use; the venv need not exist (repair runs exactly when the venv is broken)."""
    d = (engine.home_of(cfg) / "current").resolve()
    return d, json.loads((d / "engine.json").read_text("utf-8"))


def kept_auto(cfg: dict) -> dict | None:
    """engine.json of the set in use if it was auto-upgraded and the repo pin hasn't moved since (re-running install must not revert it)."""
    try:
        info = _current_info(cfg)[1]
    except (OSError, ValueError):
        return None
    return info if info.get("auto") and info.get("base_tag") == cfg["engine"]["tag"] else None


def repair(cfg: dict, *, run=subprocess.run) -> dict:
    """Repair the auto-installed set in use: verify model files against its own list and re-download missing ones; rebuild the venv from its own list if dependencies are missing."""
    home = ensure_home(cfg)
    with engine.lock(home, 5, **LOCK), engine.lock(home, 90):
        d, info = _current_info(cfg)
        env, py = _child_env(home), d / "venv/bin/python"
        probe = [*_boxed(), str(py), "-I", "-B", "-c", IMPORTS]
        if not py.exists() or run(probe, capture_output=True, text=True, env=env).returncode != 0:
            shutil.rmtree(d / "venv", ignore_errors=True)
            _call(run, [getattr(sys, "_base_executable", "") or sys.executable, "-m", "venv", str(d / "venv")], "create venv", env)
            _call(run, [*_pip_install(py), "-r", str(d / "requirements.txt")], "install dependencies", env)
        for name, spec in cfg["models"].items():
            rev = info["model_revision" if name == "omnivoice" else "asr_revision"]
            fetch_model(name, {"repo": spec["repo"], "revision": rev, "files": info["files"][name]}, d / "models" / name,
                        None, run)
    return info


def switch(cfg: dict, tag: str, *, run=subprocess.run) -> dict:
    """Atomically switch current -> engines/<tag> and read back. A running synthesis holds the lock; switch after it finishes.
    Record the tag on the NAS first (no record, no switch); if swapping the symlink fails, record the old one again."""
    home = engine.home_of(cfg)
    if not TAG.fullmatch(tag) or not (home / "engines" / tag / "engine.json").is_file():
        raise VoiceFail("not_installed", f"no installed engine {tag}", "install")
    d = home / "engines" / tag
    with engine.lock(home, 5, **LOCK), engine.lock(home, 90):      # check and switch under one lock, no reinstall in between
        if not all((d / p).exists() for p in PARTS):
            raise VoiceFail("not_installed", f"engine {tag} lacks the interpreter or a model, not switching (old one stays); re-run install", "install")
        before = (home / "current").resolve().name if (home / "current").exists() else ""
        try:
            clips.set_engine_tag(cfg, tag, run)
            link = home / f".current-{os.getpid()}"
            link.unlink(missing_ok=True)
            link.symlink_to(Path("engines") / tag)
            os.replace(link, home / "current")
        except (VoiceFail, OSError):        # the mark may already be written (disconnect during read-back): write the old one back
            with contextlib.suppress(VoiceFail):
                clips.set_engine_tag(cfg, before, run)
            raise
    return engine.engine_info(cfg)


def set_enabled(cfg: dict, on: bool) -> bool:
    flag = engine.home_of(cfg) / engine.OFF
    if not (flag.parent / engine.MARK).is_file():
        raise VoiceFail("not_installed", "engine not installed", "install")
    flag.unlink(missing_ok=True) if on else flag.touch(mode=0o600)
    return not flag.exists()


def status(cfg: dict, probe) -> dict:
    home = engine.home_of(cfg)
    out = {"home": str(home), "enabled": not (home / engine.OFF).exists(), "free_pct": probe.free_pct(),
           "profiles_cached": sorted(p.name for p in (home / "profiles").glob("[a-z]*") if p.is_dir())}
    try:
        return {**out, "ok": True, "engine": engine.engine_info(cfg)}
    except VoiceFail as e:
        return {**out, "ok": False, "code": e.code, "message": e.message}


def purge(cfg: dict, *, yes: bool, nas: bool, run=subprocess.run, library=None) -> dict:
    """Disable and delete entirely: the local engine directory; nas=True also the voice profiles and clip library on the NAS (irreversible). yes=False only lists."""
    home = engine.home_of(cfg)
    m = NAS_DIR.fullmatch(cfg["profiles"]["dir"])
    if nas and not m:
        raise VoiceFail("bad_request", "the NAS directory is not a voice directory, not deleting", "purge")
    marked = (home / engine.MARK).is_file()
    res = {"ok": True, "dry_run": not yes, "local": str(home) if marked else None, "nas": m.group(1) if nas else None}
    if home.exists() and not marked:
        raise VoiceFail("bad_request", f"{home} is not an engine directory (no mark), not deleting", "purge")
    if not yes:
        return res
    lib = None
    if nas:                                     # find out first whether it can be deleted, not after the local part is already gone
        lib = library or clips.default_library(cfg)
        if lib is None:
            raise VoiceFail("nas_unavailable", "cannot reach the NAS database, nothing deleted", "purge")
        lib.check()
    if marked:
        # same lock as enable / disable: the flag must not be removed midway through the purge
        with engine.lock(home, 30, name=".switch.lock", busy="another disable / enable is not finished"):
            with engine.lock(home, 5, **LOCK):      # exit untouched if an install is running, don't disable for nothing
                if nas:
                    clips.set_enabled(cfg, False, run)  # flag first: an ingest in progress on another machine withdraws itself
                set_enabled(cfg, False)             # disable first: later requests can't get in, then wait for the running one
                with engine.lock(home, 90):
                    shutil.rmtree(home)
        if home.exists():
            raise VoiceFail("engine_error", f"{home} not fully deleted", "purge")
    elif nas:
        clips.set_enabled(cfg, False, run)
    if not nas:                                     # other machines only look at the NAS flag; also write it on a re-run after local removal
        try:
            clips.set_enabled(cfg, False, run)
        except VoiceFail:                           # NAS unreachable doesn't block local removal, but say so
            res["warning"] = "NAS disable flag not written: other machines will still play old clips from the library; re-run purge when the NAS is back"
    if nas:
        d = m.group(1)
        try:
            lib.forget_all()                    # delete records (incl. vectors) first, then files
        except VoiceFail:
            raise
        except Exception as e:
            raise VoiceFail("nas_unavailable", f"clip records not deleted ({type(e).__name__}), NAS untouched (local already deleted)", "purge") from None
        r = profiles._ssh(cfg, f"rm -rf -- {d}/profiles {d}/clips {d}/{clips.FLAG} {d}/{clips.TAG_FILE} && rmdir {d}; "
                               f"test ! -e {d}", run, 60)
        if r is None or r.returncode != 0:
            raise VoiceFail("nas_unavailable", f"NAS {d} not fully deleted (local already deleted)", "purge")
    return res
