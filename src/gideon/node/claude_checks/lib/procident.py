# -*- coding: utf-8 -*-
"""procident —— tests for killing processes by name / cmdline substring, or by pid but only halfway or someone else's.
Maintained since taking it over from dev-harness (a836e90a), rules unchanged; docs docs/design/claude-checks.md.
"""
from __future__ import annotations

import os
import sys

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import shelllex as _SL
import noderuntime as _NR                          # ⛔ keep a single copy of "is this vitest run by node" (bk-xxxxxxxx)

#: commands that pick processes by something other than pid.
KILL_CMDS = frozenset({"pkill", "killall"})
#: read-only query commands (harmless alone; only a problem inside a loop condition).
QUERY_CMDS = frozenset({"pgrep"})
#: the two reserved words that turn `pgrep` into a "never-false wait condition".
LOOP_KEYWORDS = frozenset({"until", "while"})

#: pid-type selector options (with value): hitting one = selection by **identity**, allowed.
_PID_VALUE_OPTS = frozenset({"-P", "--parent", "-s", "--session", "-g", "--pgroup"})


def _args_after_cmd(stripped: list[str]) -> list[str]:
    """argv after the command word, **redirections stripped** (the operand of `2>/dev/null` is not its pattern)."""
    return _SL.strip_redirs(list(stripped[1:]))


def _selects_by_pid(args: list[str]) -> bool:
    """Whether this kill selects by **pid / ppid / session** (= identity, allowed)."""
    pats = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in _PID_VALUE_OPTS:
            return True                     # `-P <ppid>` and the like: selection by identity
        if a.startswith("--") and "=" in a and a.split("=", 1)[0] in _PID_VALUE_OPTS:
            return True
        if a.startswith("-"):
            i += 1
            continue
        pats.append(a)
        i += 1
    # no pattern at all (bare `pkill`) → not the shape we block; let the shell report its own error
    return bool(pats) and all(p.isdigit() for p in pats)


def _patterns(args: list[str]) -> list[str]:
    return [a for a in args if not a.startswith("-")]


def bare_kill_by_substring(cmd: str) -> list[dict]:
    """Returns the hits in this command string that "find someone else's process by substring / name" (empty = allow).

    Each item `{kind, cmd, patterns, why}`:
      · `kind="kill"`     —— `pkill` / `killall` killing by substring or name;
      · `kind="loop_query"` —— `pgrep` in the condition of `until`/`while` (a wait that is never false).
    """
    try:
        stream = _SL.segment_stream(cmd or "")
    except Exception:
        return []
    if not stream:
        return []
    hits: list[dict] = []
    for kind, val in stream:
        if kind != "seg":
            continue
        seg = list(val)
        try:
            stripped = _SL.strip_prefix(seg)
        except Exception:
            continue
        if not stripped:
            continue
        name = os.path.basename(stripped[0])
        # `strip_prefix` strips the **prefix** (reserved words / wrappers / assignments / leading redirections) ⇒ what was stripped is the head.
        head = seg[:len(seg) - len(stripped)]
        args = _args_after_cmd(stripped)
        if name in KILL_CMDS:
            if _selects_by_pid(args):
                continue
            pats = _patterns(args)
            if not pats:
                continue                             # bare `pkill`: the shell reports the usage error itself
            hits.append({"kind": "kill", "cmd": name, "patterns": pats,
                         "why": ("`-f <substring>`" if "-f" in args else "by process name") + " selects **everyone's** processes"})
        elif name in QUERY_CMDS:
            if not any(t in LOOP_KEYWORDS for t in head):
                continue                             # one-off diagnosis: read-only, allow
            if _selects_by_pid(args):
                # ⛔ `while pgrep -P $$; do …` waits for its own children by **identity** —— the condition is not stuck
                #   (that pid is not "whoever has this word in their cmdline"). Family ① says `-P` is identity and allowed;
                #   blocking it here would make the same rule contradict itself.
                continue
            pats = _patterns(args)
            hits.append({"kind": "loop_query", "cmd": name, "patterns": pats,
                         "why": "`pgrep` inside an `until`/`while` condition —— the shell running this loop has that "
                                "substring in its own cmdline ⇒ **the condition never turns false, spinning forever**"})
    return hits


def describe(hits: list[dict]) -> str:
    """Render the hits into the "what your command is doing" part of the deny text."""
    lines = []
    for h in hits:
        pats = " ".join("`%s`" % p for p in h["patterns"]) or "(none)"
        lines.append(f"  · `{h['cmd']}` pattern {pats} —— {h['why']}")
    return "\n".join(lines)


# ══ Family two: killing by **pid**, but only one point / not yours (bk-xxxxxxxx) ═══════════════
#
# ## Problem
# After family one blocks `pkill -f vitest`, an agent may switch to a form it **allows**:
# `pkill -P <ppid>; pkill -P <ppid>` (selection by parent pid = identity). Two things then go wrong:
#   ① only the **direct child** = the vitest main process is killed; its fork workers are **grandchildren** that get no signal,
#      are adopted by launchd and keep holding memory (orphans, gigabytes in total);
#   ② one of those pids is the outer shell of **another subagent's** test run in the same pod —— someone else's work gets killed.
# "By pid" picks the right **identity type**, but ① selects **one point**, not a tree, and ② nobody knows whose that pid is.
#
# ## Rules (two; both need a **live look at the process table**, so IO is in the hook and this only computes on a snapshot)
#   ⓐ `orphans` / `runner_survives`: the set S that will get the signal (`kill <pid>` / `kill -- -<pgid>` /
#      `pkill -P|-g …` / `killtree <pid>`) does not cover a **test runner that forks workers** together with all its
#      descendants —— either the runner main is in S and workers are not (= orphans), or S only covers its outer shell
#      (= the runner gets no signal and keeps running). The runner shapes are in `runner_main()` (⛔ don't write another elsewhere).
#   ⓑ `not_yours`: S holds processes **confirmed** to be started by another agent (another agent still running in the session /
#      another live claude process) —— ownership rules are in `lib/procowner.py`; only its verdict is used here (`procowner.FOREIGN`).
#
# ## Range / failure direction
#   · Only **literal numeric** pid / pgid (`kill 123` / `kill -9 -- -123` / `pkill -P 123,456`). The values of `kill $PID` /
#     `kill $(…)` / `kill %1` **cannot be computed** at hook time → not judged (allowed).
#   · Non-terminating signals (`kill -0` probe / `-STOP` / `-CONT` …) are out of range.
#   · `killtree --dry-run` sends no signal → not judged.
#   · Process table unreadable / ownership undecidable → allow (can't tell ≠ someone else's). The substring rules of ⓪ are unchanged.

import re as _re
import shlex as _shlex
import signal as _signal

#: signals that don't terminate: sending them leaves no orphans and doesn't "kill someone else's work".
NON_TERMINATING_SIGNALS = frozenset({
    "0", "CONT", "STOP", "TSTP", "TTIN", "TTOU", "WINCH", "INFO", "URG", "CHLD", "CLD", "IO", "POLL",
})

KILLTREE_CMD = "killtree"

#: signal names known on this machine (without `SIG`) —— tells `pkill -<signal>` from `pkill -<option letter>`.
_SIGNAL_NAMES = frozenset(s.name[3:] for s in _signal.Signals if s.name.startswith("SIG"))

#: `pkill` options that take a value (macOS ∪ procps; the value is not a pattern).
_PKILL_VALUE_OPTS = frozenset({"-d", "-F", "-g", "-G", "-M", "-N", "-P", "-s", "-t", "-u", "-U",
                               "-O", "-r", "--signal", "--parent", "--pgroup", "--session",
                               "--euid", "--uid", "--group", "--terminal", "--pidfile"})


def _sig_name(tok: str) -> str:
    """`9` / `KILL` / `SIGKILL` / `kill` → canonical name (`KILL`); unrecognised → upper-cased as is (treated as terminating)."""
    t = (tok or "").strip().upper()
    if t.startswith("SIG"):
        t = t[3:]
    if t.isdigit():
        if t == "0":
            return "0"
        try:
            return _signal.Signals(int(t)).name[3:]
        except ValueError:
            return t
    return t


def _terminating(sig: str) -> bool:
    return _sig_name(sig) not in NON_TERMINATING_SIGNALS


def _parse_kill(args: list):
    """`kill` arguments → `(signal, pids, pgids)`; listing signals / unparseable → None."""
    sig, sig_set, end_opts, seen_operand = "TERM", False, False, False
    pids: list = []
    pgids: list = []
    i = 0
    while i < len(args):
        a = args[i]
        if not end_opts and not seen_operand:
            if a == "--":
                end_opts = True
                i += 1
                continue
            if a in ("-l", "-L"):
                return None
            if not sig_set and a in ("-s", "-n"):
                if i + 1 >= len(args):
                    return None
                sig, sig_set = args[i + 1], True
                i += 2
                continue
            if not sig_set and a.startswith("-") and len(a) > 1:
                sig, sig_set = a[1:], True
                i += 1
                continue
        seen_operand = True
        # ⚠ two special numbers (kill(2)): `-1` = sent to **every process you may signal** (broadcast); `0` / `-0` = sent to **this command's own process group**
        #   (each Claude Bash call is its own group = it can only hit this command). ⛔ Don't read `-1` as "process group 1" or `0` as "pid 0".
        if a == "-1":
            pgids.append(-1)                    # broadcast, recognised separately by kill_intents
        elif a in ("0", "-0"):
            pass
        elif _re.fullmatch(r"-\d+", a):
            pgids.append(int(a[1:]))
        elif a.isdigit():
            pids.append(int(a))
        i += 1
    return sig, pids, pgids


def _parse_pkill(args: list):
    """`pkill` arguments → dict; can't select (`-v` inverse / session only / unparseable) → None."""
    sig = "TERM"
    i = 0
    # `pkill -9 -P 1` / `pkill -KILL -P 1`: the signal can only be the **first** argument (same on macOS and procps).
    if args and args[0].startswith("-") and len(args[0]) > 1 and not args[0].startswith("--"):
        cand = args[0][1:]
        if cand.isdigit() or _sig_name(cand) in _SIGNAL_NAMES:
            sig = cand
            i = 1
    out = {"sig": sig, "ppids": [], "pgids": [], "patterns": [], "full": False, "icase": False,
           "exact": False, "newest": False, "oldest": False}
    while i < len(args):
        a = args[i]
        name, _eq, val = a.partition("=")
        if a.startswith("-") and len(a) > 1 and a not in _PKILL_VALUE_OPTS and not (_eq and name in _PKILL_VALUE_OPTS):
            if a.startswith("--"):
                if a == "--full":
                    out["full"] = True
                elif a == "--inverse":
                    return None
                i += 1
                continue
            for ch in a[1:]:
                if ch == "v":
                    return None
                out["full"] |= ch == "f"
                out["icase"] |= ch == "i"
                out["exact"] |= ch == "x"
                out["newest"] |= ch == "n"
                out["oldest"] |= ch == "o"
            i += 1
            continue
        if a in _PKILL_VALUE_OPTS or (_eq and name in _PKILL_VALUE_OPTS):
            opt = name if _eq else a
            if _eq:
                value = val
                i += 1
            else:
                if i + 1 >= len(args):
                    return None
                value = args[i + 1]
                i += 2
            if opt == "--signal":
                out["sig"] = value
                continue
            nums = [v for v in value.split(",") if v]
            if opt in ("-P", "--parent"):
                if not all(v.isdigit() for v in nums):
                    return None
                out["ppids"] += [int(v) for v in nums]
            elif opt in ("-g", "--pgroup"):
                if not all(v.isdigit() for v in nums):
                    return None
                out["pgids"] += [int(v) for v in nums if int(v) != 0]
            continue
        out["patterns"].append(a)
        i += 1
    if not out["ppids"] and not out["pgids"]:
        return None                       # not selected by pid-type identity —— that family belongs to `bare_kill_by_substring` above
    return out


def _parse_killtree(args: list):
    if "--dry-run" in args or "-h" in args or "--help" in args:
        return None
    roots, i = [], 0
    while i < len(args):
        a = args[i]
        if a == "--grace":
            i += 2
            continue
        if a.isdigit():
            roots.append(int(a))
        i += 1
    return roots or None


def kill_intents(cmd: str) -> list:
    """Every place in this command that "sends a terminating signal by pid-type identity" (lexical, pure function).

    Each item `{cmd, text, sig, pids, pgids, ppids, patterns, full, icase, exact, newest, oldest, roots}`
    (only the keys matching `cmd` are filled). ⛔ **By-substring** forms like `pkill -f <substring>` are not here (the family above handles them).
    """
    try:
        stream = _SL.segment_stream(cmd or "")
    except Exception:
        return []
    out: list = []
    for kind, val in stream or []:
        if kind != "seg":
            continue
        seg = list(val)
        try:
            stripped = _SL.strip_prefix(seg)
        except Exception:
            continue
        if not stripped:
            continue
        name = os.path.basename(stripped[0])
        args = _args_after_cmd(stripped)
        text = " ".join(stripped)
        if name == "kill":
            got = _parse_kill(args)
            if not got:
                continue
            sig, pids, pgids = got
            broadcast = -1 in pgids
            pgids = [g for g in pgids if g > 0]
            if (pids or pgids or broadcast) and _terminating(sig):
                out.append({"cmd": "kill", "text": text, "sig": _sig_name(sig), "pids": pids, "pgids": pgids,
                            "broadcast": broadcast})
        elif name == "pkill":
            got = _parse_pkill(args)
            if got and _terminating(got["sig"]):
                got.update(cmd="pkill", text=text, sig=_sig_name(got["sig"]))
                out.append(got)
        elif name == KILLTREE_CMD:
            roots = _parse_killtree(args)
            if roots:
                out.append({"cmd": KILLTREE_CMD, "text": text, "sig": "TERM", "roots": roots})
    return out


def _proc_name(command: str) -> str:
    """Approximation of the "process name" `pkill` matches without `-f`: basename of argv0 (kernel comm is at most 15/16 chars)."""
    first = (command or "").strip().split(" ", 1)[0]
    return os.path.basename(first)[:16]


def resolve_targets(intent: dict, table: dict) -> set:
    """The set of pids in snapshot `table` (`{pid: killtree.Row}`) that this kill **directly** signals."""
    import killtree as _KT
    c = intent.get("cmd")
    if c == "kill":
        s = {p for p in intent.get("pids", ()) if p in table}
        groups = set(intent.get("pgids", ()))
        s |= {p for p, row in table.items() if row.pgid in groups}
        return s
    if c == KILLTREE_CMD:
        return _KT.tree_members(table, intent.get("roots", ()))
    if c != "pkill":
        return set()
    rows = list(table.values())
    if intent.get("ppids"):
        want = set(intent["ppids"])
        rows = [r for r in rows if r.ppid in want]
    if intent.get("pgids"):
        want = set(intent["pgids"])
        rows = [r for r in rows if r.pgid in want]
    pats = intent.get("patterns") or []
    if pats:
        try:
            rx = _re.compile(pats[0], _re.IGNORECASE if intent.get("icase") else 0)
        except _re.error:
            rx = None                                   # won't compile → don't narrow by pattern (over-counting = stricter)
        if rx is not None:
            def hit(r):
                text = r.command if intent.get("full") else _proc_name(r.command)
                return bool(rx.fullmatch(text) if intent.get("exact") else rx.search(text))
            rows = [r for r in rows if hit(r)]
    if rows and (intent.get("newest") or intent.get("oldest")):
        aged = [r for r in rows if r.age_s >= 0] or rows
        rows = [min(aged, key=lambda r: r.age_s) if intent.get("newest") else max(aged, key=lambda r: r.age_s)]
    return {r.pid for r in rows}


# ── shape table of test runners (main process) that fork workers —— **the only copy** ─────────────────────────
#: the vitest main process rewrites `process.title` to `node (vitest)` (workers are `node (vitest N)`, not the main one).
#: "is this column the vitest main title" and "is the exe a Node runtime" are **not judged here** —— single source of truth
#: `lib/noderuntime.py` (the pod reaper `pods/bin/pod_process_cleanup.py` calls the same one; bk-xxxxxxxx).
#: path tails of entry scripts (before argv is rewritten / other runners).
_RUNNER_ENTRY_TAILS = (
    ("vitest", ("/vitest/vitest.mjs", "/.bin/vitest", "/vitest/dist/cli.js", "/vitest/dist/cli-wrapper.js")),
    ("jest", ("/jest/bin/jest.js", "/jest-cli/bin/jest.js", "/.bin/jest")),
    ("mocha", ("/mocha/bin/mocha.js", "/mocha/bin/_mocha", "/mocha/bin/mocha", "/.bin/mocha", "/.bin/_mocha")),
)
_PLAYWRIGHT_TAILS = ("/playwright/cli.js", "/@playwright/test/cli.js", "/playwright-core/cli.js", "/.bin/playwright")
_RUNNER_ARGV0 = {"vitest": "vitest", "jest": "jest", "mocha": "mocha", "pytest": "pytest", "py.test": "pytest"}


def runner_main(command: str) -> str:
    """Whether that `ps` column is the **main process of a test runner that forks workers** —— if so return the runner name, else `""`.

    Recognised: vitest (incl. the rewritten title `node (vitest)`) / jest / mocha / playwright test / pytest (xdist workers
    are its children). ⛔ A worker itself (`node (vitest 3)`) is not the main process: killing one worker leaves no orphans.
    ⛔ The shell of `npx vitest` / `npm exec vitest` / `yarn vitest` is not the main process —— the one under it is
    (shell killed while the main process keeps running is handled by the `runner_survives` leg).
    """
    cmd = (command or "").strip()
    if not cmd:
        return ""
    if _NR.is_vitest_main_title(cmd):
        return "vitest"
    try:
        toks = _shlex.split(cmd)
    except ValueError:
        toks = cmd.split()
    if not toks:
        return ""
    a0 = os.path.basename(toks[0])
    if a0 in _RUNNER_ARGV0:
        if a0 == "playwright":
            return "playwright" if "test" in toks[1:4] else ""
        return _RUNNER_ARGV0[a0]
    if a0 == "playwright":
        return "playwright" if "test" in toks[1:4] else ""
    for j, t in enumerate(toks[1:4], start=1):        # the entry script is only in the first few argv positions (node <entry> …)
        t = t.replace("\\", "/")
        for name, tails in _RUNNER_ENTRY_TAILS:
            if t.endswith(tails):
                return name
        if t.endswith(_PLAYWRIGHT_TAILS) and "test" in toks[j + 1:j + 3]:
            return "playwright"
        # `python -m pytest …` / `python …/bin/pytest …`. The macOS framework Python shows argv0 in ps as
        # `…/Python.app/Contents/MacOS/Python` (capitalised) ⇒ case-insensitive.
        if os.path.basename(t) in ("pytest", "py.test") and _re.fullmatch(r"python[0-9.]*", a0, _re.I):
            return "pytest"
    return ""


def orphan_findings(intent: dict, targets: set, table: dict) -> list:
    """Rule ⓐ: whether `targets` (the set to be signalled) covers each affected runner together with all descendants."""
    import killtree as _KT
    closure = set(targets) | _KT.descendants(table, targets)
    out = []
    for r in sorted(closure):
        row = table.get(r)
        kind = runner_main(row.command) if row else ""
        if not kind:
            continue
        under = _KT.descendants(table, {r})
        left = under - set(targets)
        if r not in targets:
            out.append({"kind": "runner_survives", "intent": intent, "runner": r, "runner_kind": kind,
                        "left": sorted({r} | left)})
        elif left:
            out.append({"kind": "orphans", "intent": intent, "runner": r, "runner_kind": kind,
                        "left": sorted(left)})
    return out


def ownership_findings(intent: dict, targets: set, owner_of) -> list:
    """Rule ⓑ: those in `targets` **confirmed** to be started by another agent (`owner_of(pid) -> procowner.Owner`)."""
    import procowner as _PO
    groups: dict = {}
    for pid in sorted(targets):
        try:
            o = owner_of(pid)
        except Exception:                               # can't tell = not someone else's
            continue
        if o.kind in _PO.FOREIGN:
            groups.setdefault((o.kind, o.agent, o.wrapper), (o, []))[1].append(pid)
    return [{"kind": "not_yours", "intent": intent, "owner": o, "pids": pids}
            for (o, pids) in groups.values()]


def judge_pid_kills(cmd: str, table: dict, owner_of=None) -> list:
    """Top-level rule of family two: returns hits (empty = allow). `owner_of=None` = don't judge ownership (no session context)."""
    hits: list = []
    for intent in kill_intents(cmd):
        if intent.get("broadcast"):
            hits.append({"kind": "broadcast", "intent": intent})      # no need for the process table: everyone gets hit
            continue
        targets = resolve_targets(intent, table)
        if not targets:
            continue
        hits += orphan_findings(intent, targets, table)
        if owner_of is not None:
            hits += ownership_findings(intent, targets, owner_of)
    return hits


def _mb(table: dict, pids) -> str:
    kb = sum(max(0, getattr(table.get(p), "rss_kb", 0) or 0) for p in pids)
    return "about %.1fGB" % (kb / 1048576.0) if kb >= 1048576 else "about %dMB" % (kb // 1024)


def describe_pid_hits(hits: list, table: dict) -> str:
    """Family-two hits → the "what your command is doing" part of the deny text (pid / owner / memory, checkable facts)."""
    lines = []
    for h in hits:
        text = h["intent"].get("text", "")
        if h["kind"] == "orphans":
            lines.append("  · `%s` kills %s main process pid %d, but the %d processes under it (fork workers etc., %s) "
                         "get no signal —— once the main process dies, launchd adopts them and they keep holding memory (orphans)."
                         % (text, h["runner_kind"], h["runner"], len(h["left"]), _mb(table, h["left"])))
        elif h["kind"] == "runner_survives":
            lines.append("  · `%s` only reaches its outer process; %s main process pid %d and its %d descendants **get no signal at all** "
                         "and keep running (%s)." % (text, h["runner_kind"], h["runner"], len(h["left"]) - 1,
                                       _mb(table, h["left"])))
        elif h["kind"] == "broadcast":
            lines.append("  · the `-1` in `%s` is a **broadcast**: the signal goes to **every** process you may signal —— all agents on the machine, the owner's sessions "
                         "and resident services all get it." % text)
        elif h["kind"] == "not_yours":
            o = h["owner"]
            shown = (o.command or "").replace("\n", " ⏎ ")
            if len(shown) > 120:
                shown = shown[:117] + "…"
            lines.append("  · `%s` touches pid %s, which **you did not start** —— it is %s (outer shell pid %d, command `%s`). %s"
                         % (text, ",".join(map(str, h["pids"][:8])) + ("…" if len(h["pids"]) > 8 else ""),
                            o.label or "someone else's", o.wrapper, shown, o.why))
    return "\n".join(lines)
