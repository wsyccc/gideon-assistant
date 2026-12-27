"""Block real socket connections and external command launches in the pytest process."""
import os
import re
import shlex
import socket
import sys
import tempfile
from pathlib import Path

import pytest

BLOCKED_CMDS = {"ssh", "scp", "rsync", "curl", "wget", "claude", "codex", "agy", "psql", "pm2"}
LOOPBACK = {"127.0.0.1", "::1", "localhost"}


class OutboundBlocked(pytest.fail.Exception):
    """An application's ordinary exception fallback must not swallow a seal violation into a green test."""


def _tmp_socket_psql(argv, env):
    """Allow only the local unix socket command shapes pgtmp.Cluster generates."""
    args = argv[1:]
    if len(args) != 11 or args[:1] != ["-h"] or args[2:8] != ["-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-U"]:
        return False
    if args[9] != "-d" or not all(re.fullmatch(r"[a-zA-Z0-9_]+", args[i]) for i in (8, 10)):
        return False
    if any(value and os.fsdecode(key) in {"PGHOSTADDR", "PGSERVICE"} for key, value in env.items()):
        return False
    host = args[1]
    if not host.startswith(os.sep) or "," in host:
        return False
    directory = Path(host).resolve()
    tmp_roots = {Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()}
    return directory.parent in tmp_roots and directory.name.startswith("gpg") and (directory / ".s.PGSQL.5432").is_socket()


def _shell_command(script):
    # keeps the existing check of the first shell command; real subprocesses in the suite should be called with argv.
    try:
        lexer = shlex.shlex(os.fsdecode(script), posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        return lexer.get_token() or ""
    except ValueError:
        return ""


def _guard_command(executable, argv, env):
    name = os.path.basename(os.fsdecode(executable))
    if name in {"sh", "bash", "dash", "zsh"} and len(argv) > 2 and argv[1] == "-c":
        name = os.path.basename(_shell_command(argv[2]))
    elif name == "psql" and _tmp_socket_psql(argv, os.environ if env is None else env):
        return
    if name in BLOCKED_CMDS:
        why = "would start an unreapable God Daemon in a temp PM2_HOME; stub deploy._pm2_jlist" if name == "pm2" else "would reach real machines"
        raise OutboundBlocked(f"running {name} is forbidden in tests ({why})")


def install():
    """Active from collection to session teardown; this audit is closed after pytest exits."""
    active = True
    sockets = pytest.MonkeyPatch()

    def guard_connect(connect):
        def guarded(sock, address):
            # block connect and connect_ex before the host name is resolved underneath.
            if sock.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
                if os.fsdecode(address[0]) not in LOOPBACK:
                    raise OutboundBlocked(f"external connections are forbidden in tests: {address}")
            return connect(sock, address)
        return guarded

    sockets.setattr(socket.socket, "connect", guard_connect(socket.socket.connect))
    sockets.setattr(socket.socket, "connect_ex", guard_connect(socket.socket.connect_ex))

    def audit(event, args):
        if not active:
            return
        if event in ("subprocess.Popen", "os.exec", "os.posix_spawn"):
            executable, argv, *_, env = args
            _guard_command(executable, [os.fsdecode(arg) for arg in argv], env)
        elif event == "os.system":
            _guard_command(_shell_command(args[0]), [], None)

    def uninstall():
        nonlocal active
        active = False
        sockets.undo()

    sys.addaudithook(audit)
    return uninstall
