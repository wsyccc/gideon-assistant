# -*- coding: utf-8 -*-
"""Local codex binary is broken (new version dies with Illegal instruction on this CPU) → roll back to the last working version, pin, report once.

Cause: codex auto-upgraded and on a machine whose CPU lacks AVX `codex exec` hit SIGILL as soon as tokio worker threads ran
(exit 132, kernel `trap invalid opcode`); `codex --version` and app-server initialize still worked, so "can it run" only shows by actually
starting an exec turn. The whole codex chain failed until `~/.codex/packages/standalone/current` was pointed back by hand.

Three things (guide `docs/design/codex-binary-guard.md`):
1. `is_sigill`: return code / output says "this program cannot run on this CPU" — blame the **program on the machine**, not the account: runner / dispatch / relay
   seeing it never report a pool cooldown or switch account (it would crash the same), just self-heal + switch engine.
2. `probe`: start one `codex exec` turn with a **provider pointing at a dead local port** (no network, no model, no login): a bad version SIGILLs in ~1.3s,
   a good one keeps reconnecting; surviving `PROBE_WINDOW_S` past `turn.started` counts as runnable (then killed).
3. `heal`: version at `current` is broken → try other installed versions newest first, atomically repoint to the first that runs (temp link + rename), read back;
   record the bad one as pinned (if codex points back to it, the scheduled check just reverts it, no new report); report each bad version once (plain words, system bot).
Never edit `~/.codex/config.toml` (the auto-update switch belongs to dev-harness; message dev-harness to coordinate before turning auto-update off).
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .base import clean_env, state_dir

#: codex standalone install root (`current` → `releases/<version>-<platform>`; `~/.local/bin/codex` → `current/bin/codex`)
DEFAULT_STANDALONE = Path.home() / ".codex" / "packages" / "standalone"
#: a good version keeps reconnecting to the dead port; surviving this long without SIGILL = runnable (bad one crashed in ~1.3s)
PROBE_WINDOW_S = 8.0
#: max wait from process start to `turn.started` (not reached = error, not runnable); the window counts from turn.started
PROBE_STARTUP_S = 30.0
#: local discard port, nobody listening: the probe request only fails to connect, nothing leaves the machine
DEAD_PROVIDER_URL = "http://127.0.0.1:9/v1"
SIGILL_EXS = (-int(signal.SIGILL), 128 + int(signal.SIGILL))     # child killed by signal = -4; via shell / timeout = 132
PROXY_ENV = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")
SIGILL_RE = re.compile(r"illegal instruction|invalid opcode|\bSIGILL\b", re.I)

OK, SIGILL, ERROR = "ok", "sigill", "error"
#: system bot notification category (config/notify.toml)
NOTIFY_CATEGORY = "codex.binary"
#: structured fault kind (`fault.kind` in relay / dispatch): the engine is broken on this machine, not the account
BROKEN = "broken"


def is_sigill(returncode: int | None, text: str = "") -> bool:
    """Whether this codex exit means "the program cannot run on this CPU" (SIGILL). Pure function."""
    if returncode is not None and returncode in SIGILL_EXS:
        return True
    return bool(text and SIGILL_RE.search(text))


def _version_key(name: str) -> tuple:
    m = re.match(r"(\d+(?:\.\d+)*)", name)
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def version_of(release: str) -> str:
    """`0.177.0-x86_64-unknown-linux-musl` → `0.177.0`。"""
    m = re.match(r"(\d+(?:\.\d+)*)", release or "")
    return m.group(1) if m else (release or "?")


def current_release(root: Path) -> str:
    """Release directory name `current` points to; not a link / unreadable → ""."""
    try:
        return Path(os.readlink(root / "current")).name
    except OSError:
        return ""


def releases(root: Path) -> list[str]:
    """Installed release directories (newest first)."""
    try:
        names = [p.name for p in (root / "releases").iterdir() if (p / "bin" / "codex").exists()]
    except OSError:
        return []
    return sorted(names, key=_version_key, reverse=True)


def exe_of(root: Path, release: str) -> Path:
    return root / "releases" / release / "bin" / "codex"


def usable_exe(exe: str, root: Path | None = None) -> str:
    """When the caller pinned a release path (`GIDEON_CODEX_BIN=…/releases/<bad>/bin/codex`), self-heal changes `current`:
    a path inside `releases/` that is not the current one → `current/bin/codex`; other paths unchanged."""
    root = root or DEFAULT_STANDALONE
    try:
        real, rel_root = Path(exe).resolve(), (root / "releases").resolve()
        cur = (root / "current").resolve()
    except OSError:
        return exe
    if rel_root in real.parents and cur not in real.parents and (root / "current" / "bin" / "codex").exists():
        return str(root / "current" / "bin" / "codex")
    return exe


def probe_argv(codex_exe: Path | str) -> list[str]:
    """Command line of the offline probe turn: provider on a dead local port, no retries, prompt from stdin."""
    provider = ('model_providers.gideon_probe={name="gideon_probe",base_url="%s",wire_api="responses",'
                'request_max_retries=0,stream_max_retries=0}' % DEAD_PROVIDER_URL)
    return [str(codex_exe), "exec", "-c", 'model_provider="gideon_probe"', "-c", provider,
            "--skip-git-repo-check", "--ephemeral", "--json", "-"]


def probe(codex_exe: Path | str, *, window_s: float = PROBE_WINDOW_S, startup_s: float = PROBE_STARTUP_S,
          popen=subprocess.Popen,
          clock: Callable[[], float] = time.monotonic, nap: Callable[[float], None] = time.sleep) -> tuple[str, str]:
    """Run one offline `codex exec` (dead-port provider, throwaway CODEX_HOME) to see whether it SIGILLs → (`ok`/`sigill`/`error`, detail).
    Never raises. Killed by SIGILL within the window = sigill; reached `turn.started` (the bad version crashed right after it) and survived window_s
    (a good one keeps reconnecting; killed) = ok; any other exit within the window (args rejected / cannot start), or alive but never reaching a turn (stuck at startup)
    = error — neither counted as bad nor used as a rollback target. The process group is always cleaned up.
    CODEX_HOME must not be in /tmp (codex refuses to create helper files), use ~/.cache; drop proxy variables so dead-port requests never leave via a proxy."""
    cache = Path.home() / ".cache"
    home = Path(tempfile.mkdtemp(prefix="gideon-codexprobe-", dir=str(cache) if cache.is_dir() else None))
    env = {k: v for k, v in clean_env().items() if k.lower() not in PROXY_ENV}
    env["CODEX_HOME"] = str(home)
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"
    proc = None
    out_path = home / "probe-out.jsonl"
    try:
        try:
            with open(out_path, "wb") as out:      # atomicio: ok(subprocess output, removed with the dir after probing)
                proc = popen(probe_argv(codex_exe), cwd=str(home), env=env, stdin=subprocess.PIPE,
                             stdout=out, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            return ERROR, f"cannot start: {e}"
        with contextlib.suppress(OSError, ValueError, AttributeError):
            proc.stdin.write(b"hi\n")
            proc.stdin.close()
        # window counts from turn.started: startup takes 10+ s under load (under 8 s without a turn was observed), counting from process start would misjudge
        give_up, started = clock() + startup_s, None
        while True:
            rc = proc.poll()
            if rc is not None:
                return (SIGILL, f"rc={rc}(Illegal instruction)") if is_sigill(rc) else (ERROR, f"rc={rc} (did not survive the window)")
            if started is None:
                try:
                    if b'"turn.started"' in out_path.read_bytes():
                        started = clock()
                except OSError:
                    pass
            if started is not None and clock() - started >= window_s:
                return OK, f"survived {window_s:g}s past turn.started without crashing"
            if started is None and clock() >= give_up:
                return ERROR, f"no turn.started within {startup_s:g}s (stuck at startup)"
            nap(0.2)
    finally:
        pid = getattr(proc, "pid", 0) if proc is not None else 0
        if isinstance(pid, int) and pid > 1:   # never killpg(0): that is our own process group
            with contextlib.suppress(OSError):
                os.killpg(pid, signal.SIGKILL)
            with contextlib.suppress(OSError, subprocess.TimeoutExpired, AttributeError):
                proc.wait(timeout=10)
        shutil.rmtree(home, ignore_errors=True)


def repoint(root: Path, release: str, *, expect: str | None = None) -> bool:
    """Atomically repoint `current` to `releases/<release>` (temp link in the same dir + rename), confirm by reading back.
    `expect`: current should still point to it before the change; if codex itself switched during the probe → don't overwrite (next check looks again), return False."""
    if expect is not None and current_release(root) != expect:
        return False
    tmp = root / f".current.gideon-{os.getpid()}"
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    os.symlink(str(root / "releases" / release), str(tmp))
    os.replace(str(tmp), str(root / "current"))
    return current_release(root) == release and (root / "current" / "bin" / "codex").exists()


# ───────────────────────── pin table + self-heal ─────────────────────────
def guard_dir() -> Path:
    return state_dir() / "agents" / "codexbin"


def load_state(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and isinstance(d.get("bad"), dict) else {"bad": {}}
    except (OSError, ValueError):
        return {"bad": {}}


def _save_state(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


@dataclass
class HealResult:
    #: ok (current runs) / rolled_back (bad version just found and rolled back) / repinned (pinned bad version pointed back again, reverted) /
    #: no_good (broken, nothing to roll back to) / probe_error (cannot probe current, unknown) / changed (codex switched versions during the probe, untouched) / no_install (not a standalone install)
    action: str
    current: str = ""         # release dir current points to after the fix
    bad: str = ""             # bad release dir found / replaced this time
    detail: str = ""
    notified: bool = False
    probes: dict = field(default_factory=dict)

    @property
    def fixed(self) -> bool:
        """current now points to a runnable version (fixed / was fine)."""
        return self.action in (OK, "rolled_back", "repinned")

    def line(self) -> str:
        s = f"codexbin:{self.action} current={version_of(self.current)}"
        if self.bad:
            s += f" bad={version_of(self.bad)}"
        return s + (f" {self.detail}" if self.detail else "")


def notice_text(host: str, bad: str, good: str) -> tuple[str, str]:
    """Plain-language system bot message (title, body). Empty good = no version to roll back to."""
    # Chinese by design: message the owner reads.
    bv = version_of(bad)
    why = f"codex 自己升级到 {bv} 后,在 {host} 这台机器上一启动就崩(Illegal instruction:这台 CPU 不支持新版用到的指令)。"
    if good:
        gv = version_of(good)
        return (f"{host} 上的 codex {bv} 跑不了,已自动退回 {gv}",
                why + f"已自动退回 {gv},并钉住:之后它再换回 {bv} 会被自动改回。号没坏,不用处理;"
                      f"codex 出了更新的版本、能跑就会照常用上。")
    return (f"{host} 上的 codex {bv} 跑不了,也没有能退回的版本",
            why + "本机没有别的能跑的版本可退;这段时间 Gideon 用模型会跳过 codex、改用别的。"
                  f"要恢复:在 {host} 装回一个旧版 codex(主会话能做)。")


def _default_notify(title: str, body: str) -> bool:
    from .. import notifyclient
    return notifyclient.push(title, body, NOTIFY_CATEGORY) in ("succeeded", "unknown")


def _notify_pending(st: dict, root: Path, notify, host: str) -> bool:
    """Report pinned bad versions not yet reported, one by one (mark notified on success; on failure keep for next time). → whether anything was sent."""
    if notify is None:
        return False
    sent = False
    cur = current_release(root)
    for rel, entry in st["bad"].items():
        if entry.get("notified"):
            continue
        # no rollback target recorded but current is another runnable version (codex switched during the probe): report that, never "nothing to roll back to"
        good = entry.get("rolled_back_to") or (cur if cur and cur != rel and cur not in st["bad"] else "")
        title, body = notice_text(entry.get("host") or host, rel, good)
        try:
            ok = bool(notify(title, body))
        except (OSError, RuntimeError, ValueError, LookupError, TypeError):   # cannot send: notified stays False, next check reports again
            ok = False
        entry["notified"] = ok
        sent = sent or ok
    return sent


def heal(root: Path | None = None, *, state_path: Path | None = None, probe_fn=None,
         notify: Callable[[str, str], bool] | None = _default_notify, host: str | None = None,
         now: Callable[[], float] = time.time, force_probe: bool = True) -> HealResult:
    """Self-check + self-heal (shared by the scheduled job and callers that just saw SIGILL). Idempotent: current runs → change nothing.
    `force_probe=False`: skip probing when current is not pinned (cheap tier of the scheduled job; callers that just saw SIGILL pass True)."""
    root = root or DEFAULT_STANDALONE
    probe_fn = probe_fn or probe
    host = host or socket.gethostname().split(".")[0]
    if not current_release(root) or not (root / "releases").is_dir():
        return HealResult("no_install", detail=f"{root} is not a codex standalone install")
    spath = state_path or guard_dir() / "state.json"
    spath.parent.mkdir(parents=True, exist_ok=True)
    with open(spath.with_name("heal.lock"), "a+", encoding="utf-8") as lk:    # atomicio: ok(advisory lock only)
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        cur = current_release(root)                  # someone may have fixed it while we waited for the lock
        st = load_state(spath)
        bad: dict = st["bad"]
        probes: dict = {}
        pinned = cur in bad
        if not pinned:
            why = "not in the pin table, not probed"
            if force_probe:
                verdict, why = probe_fn(exe_of(root, cur))
                probes[version_of(cur)] = f"{verdict} {why}"
            if force_probe and verdict == ERROR:   # cannot probe (file gone / cannot start): don't report "runnable", callers must not retry on it
                return HealResult("probe_error", current=cur, detail=why, probes=probes)
            if not force_probe or verdict != SIGILL:
                # current runs; a rollback whose report failed earlier is reported now (not only when it breaks again)
                notified = _notify_pending(st, root, notify, host)
                if notified:
                    _save_state(spath, st)
                return HealResult(OK, current=cur, detail=why, probes=probes, notified=notified)
            bad[cur] = {"host": host, "detected_at": now(), "why": why, "notified": False}
            _save_state(spath, st)               # persist the pin first: if killed mid repoint / notify, the next check still knows it
        good = ""
        for rel in releases(root):
            if rel == cur or rel in bad:
                continue
            verdict, why = probe_fn(exe_of(root, rel))
            probes[version_of(rel)] = f"{verdict} {why}"
            if verdict == OK:
                good = rel
                break
            if verdict == SIGILL:                    # older bad version found along the way: pin it, no separate report
                bad[rel] = {"host": host, "detected_at": now(), "why": why, "notified": True}
        moved = False
        if good:
            try:
                moved = repoint(root, good, expect=cur)
            except OSError as e:
                probes["repoint"] = f"repoint failed: {e}"
        now_cur = current_release(root)
        if not moved and now_cur != cur:         # codex switched versions during the probe: don't overwrite or report; next check looks at the new one
            _save_state(spath, st)
            return HealResult("changed", current=now_cur, bad=cur, detail=f"current was changed to {now_cur} during the probe",
                              probes=probes)
        entry = bad[cur]
        entry["rolled_back_to"] = good if moved else ""
        entry["last_seen"] = now()
        _save_state(spath, st)                   # persist the repoint result before notifying
        notified = _notify_pending(st, root, notify, host)
        _save_state(spath, st)
        action = ("repinned" if pinned else "rolled_back") if moved else "no_good"
        return HealResult(action, current=current_release(root), bad=cur,
                          detail="; ".join(f"{k}: {v}" for k, v in probes.items())[:400], notified=notified,
                          probes=probes)


def heal_quietly(**kw) -> HealResult | None:
    """For callers (runner / dispatch / relay) that just saw SIGILL: never raises (failing to fix must not take the caller down)."""
    try:
        return heal(**kw)
    except (OSError, RuntimeError, ValueError, LookupError, TypeError, subprocess.SubprocessError):
        return None


def main(argv: list[str] | None = None) -> int:
    """`bin/gideon-python services/codex_binary_guard/run.py [check|status] [--probe]`: the scheduled job runs `check --probe`
    (one real offline exec to probe current, ~8s); without `--probe` only the pin table counts. status prints the pin table, read-only."""
    import argparse
    ap = argparse.ArgumentParser(prog="codexbin")
    ap.add_argument("cmd", nargs="?", default="check", choices=("check", "status"))
    ap.add_argument("--probe", action="store_true", help="really run one offline exec to probe current (~8s, no network)")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        print(json.dumps({"current": current_release(DEFAULT_STANDALONE), "releases": releases(DEFAULT_STANDALONE),
                          **load_state(guard_dir() / "state.json")}, ensure_ascii=False, indent=1))
        return 0
    r = heal(force_probe=a.probe)
    print(r.line())
    return 0          # nothing to roll back to (no_good) was already reported by DM; don't use a non-zero exit so the watchdog re-reports hourly (report once)


if __name__ == "__main__":
    raise SystemExit(main())
