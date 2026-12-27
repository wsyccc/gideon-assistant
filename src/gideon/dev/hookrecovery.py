"""Hook dispatch independent of the modules loaded by the worktree gates."""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

EVENTS = ("session-context", "pre-bash", "post-edit", "pre-write", "post-read", "codex-pre", "codex-post", "codex-stop",
          "qwen-pre", "pre-agent", "stop", "agy-session-start", "agy-pre", "agy-post", "agy-stop", "calib-gate")
PRE_EVENTS = {"pre-bash", "pre-write", "pre-agent", "codex-pre", "qwen-pre", "agy-pre", "calib-gate"}
SHELL_TOOLS = {"Bash", "exec_command", "shell", "local_shell", "run_shell_command"}
ROOT = Path(__file__).resolve().parents[3]


def run(event: str) -> int:
    try:
        from . import hooks
    except SyntaxError as error:
        return recover(event, sys.stdin.read() if not sys.stdin.isatty() else "", error)
    return hooks.main(event)


def _shell_command(event: str, data: dict) -> str:
    if event == "agy-pre":
        call = data.get("toolCall") or {}
        args = call.get("args") or {}
        if call.get("name") == "run_command" and not args.get("IsDaemon"):
            return args.get("CommandLine") or args.get("command") or ""
        return ""
    if event in ("pre-bash", "calib-gate") or (event in ("codex-pre", "qwen-pre") and data.get("tool_name") in SHELL_TOOLS):
        cmd = (data.get("tool_input") or {}).get("command")
        if isinstance(cmd, list) and all(isinstance(arg, str) for arg in cmd):
            if len(cmd) == 3 and cmd[0] in ("bash", "sh", "/bin/bash", "/bin/sh") and cmd[1] in ("-c", "-lc"):
                return cmd[-1]
            return shlex.join(cmd)
        return cmd or ""
    return ""


def _block_cli(executable: str) -> bool:
    if executable in ("bin/gideon-dev", "./bin/gideon-dev", str(ROOT / "bin/gideon-dev")):
        return True
    path = Path(executable)
    if not path.is_absolute() or path.parts[-2:] != ("bin", "gideon-dev"):
        return False
    try:
        git = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return git.returncode == 0 and path == Path(git.stdout.strip()).parent / "bin/gideon-dev"


def _workdir(event: str, data: dict) -> Path:
    if event == "agy-pre":
        args = (data.get("toolCall") or {}).get("args") or {}
        workspaces = data.get("workspacePaths") or []
        return Path(args.get("Cwd") or data.get("cwd") or next(iter(workspaces), "") or Path.cwd()).resolve()
    args = data.get("tool_input") or {}
    directory = args.get("directory") if event == "qwen-pre" else args.get("workdir")
    return Path(directory or args.get("cwd") or data.get("cwd") or Path.cwd()).resolve()


def _valid_block(argv: list[str]) -> bool:
    if argv[1:3] == ["backlog", "block"]:
        return _block_cli(argv[0])
    if argv[1:3] != ["relay", "block"] or not _block_cli(argv[0]):
        return False
    from .relaystate import SESSION_ID

    opts = {}
    args = iter(argv[3:])
    for token in args:
        name, sep, value = token.partition("=")
        if name not in ("--session", "--reason") or name in opts:
            return False
        opts[name] = value if sep else next(args, "")
    sid = opts.get("--session", os.environ.get("CLAUDE_CODE_SESSION_ID", ""))
    return bool(opts.get("--reason") and SESSION_ID.fullmatch(sid))


def _allowed(command: str, cwd: Path, source: str) -> bool:
    if not isinstance(command, str) or any(ch in command for ch in "\n\r$`\\"):
        return False
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split, lexer.commenters = True, ""
    argv = list(lexer)
    if not argv or any(re.fullmatch(r"[();<>|&]+", token) for token in argv):
        return False
    if argv[0] == "git":
        args = argv[1:]
        if args[:2] == ["-C", str(ROOT)]:
            args = args[2:]
            cwd = ROOT
        if cwd != ROOT:
            return False
        if args in (["rebase", "--abort"], ["rebase", "--continue"]):
            return True
        if source and args in (["restore", "--ours", "--", source], ["restore", "--theirs", "--", source],
                               ["restore", "--source=HEAD", "--", source]):
            return True
        flags = {"status": {"--short", "-s", "--branch", "-b", "--porcelain"},
                 "diff": {"--stat", "--name-only", "--name-status", "--cached", "--staged", "--check"}}
        return bool(args and args[0] in flags and set(args[1:]) <= flags[args[0]])
    return cwd == ROOT and _valid_block(argv)


def recover(event: str, raw: str, error: SyntaxError) -> int:
    path = Path(error.filename or "?").resolve()
    source = str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else ""
    detail = f"{source or path.name}:{error.lineno}"
    why = (f"Gideon hook failed to load (SyntaxError, {detail}). Repo files may contain conflict markers. "
           "Fix the conflict first, then run git rebase --continue, or run git rebase --abort. "
           "You can look with git status / git diff first, or wrap up with backlog block / relay block. ")
    if source:
        why += f"To take one side of this file, use git restore --ours or --theirs with target -- {shlex.quote(source)}."
    try:
        data = json.loads(raw or "{}")
        allowed = _allowed(_shell_command(event, data), _workdir(event, data), source)
    except (AttributeError, OSError, SyntaxError, TypeError, ValueError):
        allowed = False
    if event == "agy-pre":
        print(json.dumps({"decision": "allow"} if allowed else {"decision": "deny", "reason": why}, ensure_ascii=False))
        return 0
    print(why, file=sys.stderr)
    return 2 if event in PRE_EVENTS and not allowed else 0


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in EVENTS:
        print("unknown Gideon hook event", file=sys.stderr)
        sys.exit(2)
    sys.exit(run(sys.argv[1]))
