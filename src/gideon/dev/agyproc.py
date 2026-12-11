# -*- coding: utf-8 -*-
"""agy process identity and session id: stdlib only, shared by `agyhooks` / `commitgate` / `cli`.

- Identity (`inspect_agy_process`): walk the parent chain to the nearest `agy` and read its **real argv** (macOS sysctl `KERN_PROCARGS2`,
  Linux `/proc/<pid>/cmdline`; ⛔ never guess from the space-joined text of `ps -o args=`: a `--agent gideon-dev` inside the prompt
  body would look like a real flag), parsed with Go flag rules (`parse_agy_argv`). A shell inside the session cannot change the parent argv.
- Session id (`session_from_env`): when agy runs inside Claude (or vice versa) both variables are set; take the one from the **nearest**
  CLI in the process chain (`nearest_cli`); if only one is set, use it.
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

#: Launchers (dispatch / ask / runner) mark `agy -p` explicitly, so it does not degrade to an interactive session where the process table is unreadable.
HEADLESS_ENV = "GIDEON_AGY_HEADLESS"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

#: Flags that take a value in `agy --help` for agy 1.5.18 (Go flag style: `--x v` / `--x=v` / `-x v`). Verified that `-p` takes a value:
#: `agy -p --agent X "…"` makes agy report "-p took "--agent" as its prompt", rc 2, no session.
AGY_VALUE_FLAGS = frozenset({
    "add-dir", "agent", "conversation", "r", "resume", "effort", "i", "prompt-interactive", "input-format",
    "json-schema", "log-file", "mode", "model", "output-format", "p", "print", "prompt", "print-timeout",
    "project", "settings",
})
#: Boolean switches in `agy --help`. Any flag outside both tables = unknown: stop parsing there and treat as "undecidable" (see parse_agy_argv).
AGY_BOOL_FLAGS = frozenset({
    "c", "continue", "dangerously-skip-permissions", "disable-slash-commands", "new-project", "remote-agent",
    "remote-control", "sandbox",
})
AGY_HEADLESS_FLAGS = frozenset({"p", "print", "prompt"})

SESSION_ENV_CLAUDE = "CLAUDE_CODE_SESSION_ID"
SESSION_ENV_AGY = "ANTIGRAVITY_CONVERSATION_ID"
#: Session id codex 0.172 exports to shell tools (= the hook input session_id; Codex dev-session receipts / claims are keyed by it)
SESSION_ENV_CODEX = "CODEX_THREAD_ID"
SESSION_ENV_EXPLICIT = "GIDEON_SESSION"


@dataclass(frozen=True)
class AgyProc:
    agent: str = ""
    headless: bool = False
    found: bool = False


def default_argv(pid: int) -> list[str] | None:
    """Real argv of the process (word boundaries and quoting intact); unreadable → None."""
    proc = Path(f"/proc/{pid}/cmdline")
    try:
        if proc.exists():
            raw = proc.read_bytes()
            return [x.decode("utf-8", "replace") for x in raw.split(b"\0")[:-1]] or None
    except OSError:
        return None
    try:
        import ctypes
        import ctypes.util
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        argmax = ctypes.c_int(0)
        size = ctypes.c_size_t(ctypes.sizeof(argmax))
        if libc.sysctl((ctypes.c_int * 2)(1, 8), 2, ctypes.byref(argmax), ctypes.byref(size), None, 0) != 0:
            return None                                    # CTL_KERN=1, KERN_ARGMAX=8
        buf = ctypes.create_string_buffer(argmax.value)
        size = ctypes.c_size_t(argmax.value)
        if libc.sysctl((ctypes.c_int * 3)(1, 49, pid), 3, buf, ctypes.byref(size), None, 0) != 0:
            return None                                    # KERN_PROCARGS2=49
        raw = buf.raw[:size.value]
    except (OSError, AttributeError, TypeError, ValueError):
        return None
    return parse_procargs2(raw)


def parse_procargs2(raw: bytes) -> list[str] | None:
    """macOS KERN_PROCARGS2 layout: int argc; exec_path\\0; some \\0 padding; argv[0]\\0 … argv[argc-1]\\0; environment…"""
    if len(raw) < 4:
        return None
    argc = int.from_bytes(raw[:4], "little", signed=True)
    rest = raw[4:]
    i = rest.find(b"\0")
    if argc <= 0 or i < 0:
        return None
    while i < len(rest) and rest[i] == 0:
        i += 1
    out: list[str] = []
    for _ in range(argc):
        j = rest.find(b"\0", i)
        if j < 0:
            return None
        out.append(rest[i:j].decode("utf-8", "replace"))
        i = j + 1
    return out


def default_ps(pid: int) -> tuple[int, str] | None:
    """`(parent pid, ps text)`; the text is only a fallback for recognizing "is this agy" when the real argv is unreadable."""
    try:
        r = subprocess.run(["ps", "-o", "ppid=,args=", "-p", str(pid)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    line = (r.stdout or "").strip()
    if r.returncode != 0 or not line:
        return None
    parts = line.split(None, 1)
    try:
        ppid = int(parts[0])
    except ValueError:
        return None
    return ppid, (parts[1] if len(parts) > 1 else "")


def is_agy(argv0: str) -> bool:
    return Path(argv0).name == "agy"


def is_codex(argv: list[str]) -> bool:
    return bool(argv) and Path(argv[0]).name == "codex"


def is_claude(argv: list[str]) -> bool:
    """Claude Code: native binary `claude`, or `@anthropic-ai/claude-code/cli.js` run by node."""
    if not argv:
        return False
    return Path(argv[0]).name == "claude" or (len(argv) > 1 and "claude-code" in argv[1])


def parse_agy_argv(argv: list[str]) -> AgyProc:
    """Real argv → AgyProc, parsed with Go flag rules: stop at the first positional / `--`; value flags consume the next word; later duplicates win.
    Undecidable (stopped on an unknown flag, or unparsed words remain after stopping — they may hide `-p`) → headless=True: no interactive
    main-session privileges; `--agent` only counts before the stop. argv[0] not agy → found=False."""
    if not argv or not is_agy(argv[0]):
        return AgyProc()
    agent, headless = "", False
    i = 1
    while i < len(argv):
        t = argv[i]
        if t == "--" or not t.startswith("-") or t == "-":
            break
        name, eq, val = t.lstrip("-").partition("=")
        if name in AGY_BOOL_FLAGS:
            i += 1
            continue
        if name not in AGY_VALUE_FLAGS:
            break                                          # unknown flag: cannot tell whether it consumes the next word, stop here
        if not eq:
            if i + 1 >= len(argv):
                break
            val = argv[i + 1]
            i += 1
        if name == "agent":
            agent = val.strip()
        elif name in AGY_HEADLESS_FLAGS:
            headless = True
        i += 1
    if i < len(argv):                                      # not fully parsed: cannot tell how agy reads the rest
        headless = True
    return AgyProc(agent=agent, headless=headless, found=True)


def _walk(pid: int | None, ps_fn, argv_fn, max_depth: int):
    """(pid, real argv or None, ps text), walking from pid up through ancestors."""
    ps = ps_fn or default_ps
    read_argv = argv_fn or default_argv
    cur = os.getpid() if pid is None else pid
    seen: set[int] = set()
    for _ in range(max_depth):
        if cur <= 1 or cur in seen:
            return
        seen.add(cur)
        row = ps(cur)
        if row is None:
            return
        ppid, text = row
        yield cur, read_argv(cur), text
        cur = ppid


def _text_is_agy(text: str) -> bool:
    head = text.split(None, 1)
    return bool(head) and is_agy(head[0])


def inspect_agy_process(
    pid: int | None = None,
    *,
    ps_fn: Callable[[int], tuple[int, str] | None] | None = None,
    argv_fn: Callable[[int], list[str] | None] | None = None,
    env: Mapping[str, str] | None = None,
    max_depth: int = 8,
) -> AgyProc:
    """Find the nearest `agy` in the parent chain and take `--agent` and `-p` from its real argv. Recognized as agy but real argv
    unreadable → identity undecidable, so use the strictest (no agent = main session, headless = no interactive privileges)."""
    env = os.environ if env is None else env
    env_headless = str(env.get(HEADLESS_ENV, "")).strip().lower() in _TRUTHY
    for _pid, argv, text in _walk(pid, ps_fn, argv_fn, max_depth):
        if argv is not None:
            info = parse_agy_argv(argv)
            if info.found:
                return AgyProc(agent=info.agent, headless=info.headless or env_headless, found=True)
        elif _text_is_agy(text):
            return AgyProc(agent="", headless=True, found=True)
    return AgyProc(agent="", headless=env_headless, found=False)


def nearest_cli(pid: int | None = None, *, ps_fn=None, argv_fn=None, max_depth: int = 16) -> str:
    """Nearest agent CLI in the process chain: `"agy"` / `"claude"` / `"codex"` / `""` (none found)."""
    for _pid, argv, text in _walk(pid, ps_fn, argv_fn, max_depth):
        if argv is not None:
            if argv and is_agy(argv[0]):
                return "agy"
            if is_claude(argv):
                return "claude"
            if is_codex(argv):
                return "codex"
        elif _text_is_agy(text):
            return "agy"
        elif text.split(None, 1) and Path(text.split(None, 1)[0]).name in ("claude", "codex"):
            return Path(text.split(None, 1)[0]).name
    return ""


def session_from_env(env: Mapping[str, str] | None = None, *, explicit: bool = True,
                     nearest_fn: Callable[[], str] | None = None) -> str:
    """Current session id: `GIDEON_SESSION` (with explicit=True, an explicit value wins) → Claude / agy / Codex (`CODEX_THREAD_ID`)
    session variables. More than one = one CLI nested in another, inheriting the outer one's: take the nearest in the process chain;
    if the nearest cannot be determined → fall back to the Claude → agy → Codex order."""
    env = os.environ if env is None else env
    if explicit and env.get(SESSION_ENV_EXPLICIT):
        return str(env[SESSION_ENV_EXPLICIT])
    have = {k: str(env.get(v) or "") for k, v in (("claude", SESSION_ENV_CLAUDE), ("agy", SESSION_ENV_AGY),
                                                    ("codex", SESSION_ENV_CODEX))}
    have = {k: v for k, v in have.items() if v}
    if len(have) > 1:
        near = (nearest_fn or nearest_cli)()
        if near in have:
            return have[near]
    return next(iter(have.values()), "")
