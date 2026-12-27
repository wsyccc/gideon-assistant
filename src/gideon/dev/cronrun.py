# -*- coding: utf-8 -*-
"""In-process wrapper for cron jobs: runs the job in the same Python process and records the health stamp afterwards.

Each cron line used to be `cmd; bin/gideon-dev health stamp <id> $?`: one Python for the job and another for the stamp (via bin/gideon-dev →
bin/gideon-python, plus a version probe). Now deploy.cron_line generates
    bin/gideon-python src/gideon/dev/cronrun.py <id> -- <command from services.toml, verbatim>
This module runs the command's entry point in place (⛔ starting another interpreter):
- `bin/gideon-python <script.py> args…` → runpy.run_path (sys.path[0] = script dir, like `python script`);
- `bin/gideon-python -m <module> args…` → runpy.run_module;
- `bin/gideon-dev` / `bin/gideon` / `bin/gideon-mcp` → run_module(gideon.dev.cli / gideon.cli / gideon.mcpgw.cli),
  putting src on PYTHONPATH as those bash entries do (inherited by children, same behaviour);
- anything else (`bash services/…` wrappers) → run as a subprocess; only the stamp process is saved.
Exit code: SystemExit follows interpreter rules (None → 0, int → low 8 bits, other → print and 1); uncaught exception prints traceback → 1;
then `svchealth.stamp(id, rc)` and exit with the same code — health semantics match the old `$?`.
A child forked by the job that returns here records no stamp (only the starting pid counts). Killed by a signal (SIGKILL / default SIGTERM)
means no stamp: the watchdog judges by "time since last success", so a missed failure doesn't affect the timeout alert.
"""
from __future__ import annotations

import os
import runpy
import subprocess
import sys
import traceback
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
ROOT = SRC.parent
MODULE_ENTRIES = {"bin/gideon-dev": "gideon.dev.cli", "bin/gideon": "gideon.cli", "bin/gideon-mcp": "gideon.mcpgw.cli"}


def _code(e: SystemExit) -> int:
    c = e.code
    if c is None:
        return 0
    if isinstance(c, int):
        return c & 0xFF
    print(c, file=sys.stderr)
    return 1


def _in_process(fn) -> int:
    try:
        fn()
    except SystemExit as e:
        return _code(e)
    except KeyboardInterrupt:
        traceback.print_exc()
        return 130
    except BaseException:  # broad on purpose — like the interpreter: uncaught exception prints traceback, exit 1
        traceback.print_exc()
        return 1
    return 0


def run(cmd: list[str], root: Path = ROOT) -> int:
    """Run the command via its entry point → exit code. cwd is set by the cron line's `cd <repo root>`."""
    head = cmd[0] if cmd else ""
    if head == "bin/gideon-python" and len(cmd) >= 3 and cmd[1] == "-m":
        mod, args = cmd[2], cmd[3:]
        sys.argv = [mod, *args]
        sys.path[0:1] = [os.getcwd(), str(root / "src")]
        return _in_process(lambda: runpy.run_module(mod, run_name="__main__", alter_sys=True))
    if head == "bin/gideon-python" and len(cmd) >= 2 and not cmd[1].startswith("-"):
        script = (root / cmd[1]).resolve() if not os.path.isabs(cmd[1]) else Path(cmd[1])
        sys.argv = [cmd[1], *cmd[2:]]
        sys.path[0] = str(script.parent)
        return _in_process(lambda: runpy.run_path(str(script), run_name="__main__"))
    if head in MODULE_ENTRIES:
        mod = MODULE_ENTRIES[head]
        src = str(root / "src")
        pp = os.environ.get("PYTHONPATH", "")
        os.environ["PYTHONPATH"] = src + (f":{pp}" if pp else "")
        sys.argv = [mod, *cmd[1:]]
        sys.path[0:1] = [os.getcwd(), src]
        return _in_process(lambda: runpy.run_module(mod, run_name="__main__", alter_sys=True))
    if not cmd:
        print("cronrun: no command to run", file=sys.stderr)
        return 2
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        rc = subprocess.run(cmd).returncode
        return 128 - rc if rc < 0 else rc   # killed by signal: Popen gives -sig, the shell's $? is 128 + sig
    except FileNotFoundError as e:           # like the shell: 127 not found, 126 not executable; still stamped
        print(f"cronrun:{e}", file=sys.stderr)
        return 127
    except OSError as e:                     # not executable (no permission / no shebang ENOEXEC / args too long…): 126 like the shell
        print(f"cronrun:{e}", file=sys.stderr)
        return 126


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] != "--":
        print("usage: cronrun.py <service id> -- <command…>", file=sys.stderr)
        return 2
    from gideon.dev import svchealth as H  # import before the job changes sys.path (stdlib only; state dir resolved lazily at stamp time)
    sid, cmd = argv[0], argv[2:]
    pid0 = os.getpid()
    rc = run(cmd)
    if os.getpid() != pid0:                # a child forked by the job came back here: don't stamp for it
        return rc
    sys.stdout.flush()
    try:
        H.stamp(sid, rc)
    except Exception as e:  # broad on purpose — a failed stamp ⛔ changes the job's exit code (as with the old trailing `; stamp`)
        print(f"cronrun: health stamp {sid} not recorded: {type(e).__name__}: {e}", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.path[0] = str(SRC)                 # run as a script, sys.path[0] is this dir (gideon/dev): use src so siblings can't shadow
    sys.exit(main(sys.argv[1:]))
