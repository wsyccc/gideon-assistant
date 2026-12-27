# -*- coding: utf-8 -*-
"""gatebypass — the single rule (pure functions) for switching a check off on push / commit (--no-verify, SKIP_*, hooksPath).
Taken over from dev-harness, rules unchanged; see docs/design/claude-checks.md.
"""
from __future__ import annotations

import os
import re
import sys
from typing import Any, Dict, List, Optional

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import cmdlayers as _OAG
import gitcommitscan as _GCS
import shelllex as _SL


#: Judged only for these two subcommands — the moment the gates run (or not).
GATED_VERBS = frozenset({"push", "commit"})

#: Values that explicitly mean "no effect": same as unset, allowed (`SKIP_MOCK_SNAPSHOT=0 git push` = not writing it).
NEUTRAL_VALUES = frozenset({"", "0", "false", "no", "off"})

#: Closed table: key → which check this env switches off (**for humans**, goes into the deny text).
#: `disabling` = when it takes effect: "truthy" = any non-neutral value; "falsy" = only 0/false disables (HUSKY is reversed).
GATE_ENVS: Dict[str, Dict[str, str]] = {
    "SKIP_MOCK_SNAPSHOT":      {"disabling": "truthy", "gate": "check:mock-snapshot"},
    "SKIP_OPENAPI_SNAPSHOT":   {"disabling": "truthy", "gate": "check:openapi-snapshot"},
    "MOCK_COVERAGE_WARN_ONLY": {"disabling": "truthy", "gate": "check:mock-coverage (downgraded to warn only)"},
    "REST_COVERAGE_WARN_ONLY": {"disabling": "truthy", "gate": "check:rest-coverage (downgraded to warn only)"},
    "SKIP_CODEGEN":            {"disabling": "truthy",
                                "gate": "codegen:check + check:mock-snapshot + check:openapi-snapshot"
                                        " (it swaps all of pre-push-check for the :no-codegen one)"},
    "HUSKY":                   {"disabling": "falsy", "gate": "**all** git hooks installed by husky"},
    "HUSKY_SKIP_HOOKS":        {"disabling": "truthy", "gate": "**all** git hooks installed by husky"},
}

#: `git -c <this prefix>=…` = points the whole hook directory elsewhere = all hooks off.
HOOKS_PATH_KEY = "core.hookspath"

_NONLITERAL = ("$", "`")


def env_disables_a_gate(name: str, value: str):
    """Does this `NAME=value` pair switch a check off. → True / False / None (cannot tell).

    ★ "Cannot tell" is its own tier, not False: in `SKIP_MOCK_SNAPSHOT=$X git push` the value is not static, yet the variable
      **exists only** to switch that gate off — collapsing to False = bypass by using a variable (same reasoning as
      `expand_word` for refs). Consumers treat None strictly, see the module header.
    """
    spec = GATE_ENVS.get((name or "").strip())
    if spec is None:
        return False
    v = (value or "").strip().strip("'\"")
    if any(ch in v for ch in _NONLITERAL):
        return None
    low = v.lower()
    if spec["disabling"] == "falsy":
        return low in NEUTRAL_VALUES
    return low not in NEUTRAL_VALUES


def _no_verify_hit(verb: str, args: List[str]):
    """A skip-verification flag among this segment's arguments. → the matched literal or None.

    ⚠ **`-n` counts only for commit**: `git push -n` is `--dry-run` (a **safe** rehearsal);
      blocking it hurts legitimate debugging. One shared table would lie in one direction or the other.
    """
    for a in args:
        if a == "--no-verify":
            return a
        if verb == "commit" and a == "-n":
            return a
    return None


def _is_hooks_path_assign(tok: str) -> bool:
    return "=" in (tok or "") and tok.split("=", 1)[0].strip().lower() == HOOKS_PATH_KEY


def _hooks_path_hit(seg) -> bool:
    """`git -c core.hooksPath=<x> …` / `git --config-env[=]core.hooksPath=<var> …` (hook directory pointed away).

    ⛔ **Assignment forms only**: most real commands containing `core.hooksPath` are
      `git config --get core.hooksPath` (**read**, routine debugging), blocking them is pure false alarm.
      `-c` has only the separated form (`-ccore.hooksPath=` is an unknown option to git, 2.54);
      `--config-env` accepts both (`--config-env=core.hooksPath=FOO` does disable pre-commit).
    """
    toks = list(seg or [])
    for i, t in enumerate(toks):
        if t in ("-c", "--config-env") and i + 1 < len(toks) and _is_hooks_path_assign(toks[i + 1]):
            return True
        if t.startswith("--config-env=") and _is_hooks_path_assign(t[len("--config-env="):]):
            return True
    return False


_GIT_CONFIG_KEY_RE = re.compile(r"^GIT_CONFIG_KEY_\d+$")


def env_points_hooks_away(name: str, value: str) -> bool:
    """Is this `NAME=value` pair an env equivalent of `-c core.hooksPath=…` (both families take effect):
    `GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git commit …`
    and `GIT_CONFIG_PARAMETERS="'core.hooksPath'='/dev/null'" git commit …`. Key names are case-insensitive (as in git).
    Non-literal value (`$X`) → False: these envs have legitimate uses (other config), do not guess."""
    n = (name or "").strip()
    v = (value or "").strip().strip("'\"")
    if any(ch in v for ch in _NONLITERAL):
        return False
    if _GIT_CONFIG_KEY_RE.match(n):
        return v.lower() == HOOKS_PATH_KEY
    if n == "GIT_CONFIG_PARAMETERS":
        return HOOKS_PATH_KEY in v.lower().replace("'", "").replace('"', "")
    return False


def _chain_exports(cmd: str) -> List[tuple]:
    """Assignments of the form `export NAME=value` in the same command → [(name, value)].

    `export SKIP_MOCK_SNAPSHOT=1 && git push` equals `SKIP_MOCK_SNAPSHOT=1 git push`;
    judging only the segment prefix = bypass by rewriting. Reuses the `assigns` collected by `scan_command` (all values of a name = strict).
    """
    sc = _GCS.scan_command(cmd)
    if not isinstance(sc, dict):
        return []
    out = []
    for k, vals in (sc.get("assigns") or {}).items():
        for v in vals:
            out.append((k, v))
    return out


def _layer_hits(cmd: str, layer: int) -> List[Dict[str, Any]]:
    stream = _SL.segment_stream(_GCS.hoist_substitutions(cmd))
    if stream is None:
        stream = _SL.segment_stream(cmd)
    if stream is None:
        return []                                   # lexer failed = cannot judge → permissive
    segs = [seg for kind, seg in stream if kind == "seg"]
    gated = []
    for seg in segs:
        sub, args, pairs = _GCS.seg_git_call(seg)
        if sub in GATED_VERBS:
            gated.append((seg, sub, args, pairs))
    if not gated:
        return []
    chain = _chain_exports(cmd)
    hits: List[Dict[str, Any]] = []
    for seg, verb, args, pairs in gated:
        hits.extend(_judge_git_call(seg, verb, args, list(pairs) + chain, layer))
    return hits


def _judge_git_call(seg, verb: str, args, env_pairs, layer, via: str = "") -> List[Dict[str, Any]]:
    """One push/commit call (argv view + its effective env pairs) → hits. Shared by the shell and source paths."""
    hits: List[Dict[str, Any]] = []
    extra = {"via": via} if via else {}
    seen = set()
    hooks_env = None
    for name, value in env_pairs:
        if hooks_env is None and env_points_hooks_away(name, value):
            hooks_env = name
        verdict = env_disables_a_gate(name, value)
        if verdict is False or name in seen:
            continue
        seen.add(name)
        hits.append(dict({"kind": "env", "verb": verb, "layer": layer, "name": name,
                          "value": value, "certain": bool(verdict),
                          "gate": GATE_ENVS[name]["gate"]}, **extra))
    nv = _no_verify_hit(verb, args)
    if nv:
        hits.append(dict({"kind": "no_verify", "verb": verb, "layer": layer, "flag": nv,
                          "certain": True, "gate": "**all** git hooks of this repo"}, **extra))
    if _hooks_path_hit(seg) or hooks_env:
        # ⛔ **no** `needs_real_repo` any more: temporary worktrees / fixtures are blocked too, see the module header.
        hits.append(dict({"kind": "hooks_path", "verb": verb, "layer": layer, "certain": True,
                          "form": hooks_env or "-c core.hooksPath=",
                          "gate": "**all** git hooks of this repo"}, **extra))
    return hits


# ── Source path: git calls written inside programs ──────────────────────────────────────────────
#
# The shape of the problem:
#   cat > /tmp/…/probe.py <<'EOF'
#   …
#   subprocess.run(["git", "-C", wt, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "probe"], check=True)
#   EOF
#   cd … && bin/harness-python /tmp/…/probe.py
# The shell lexer treats heredoc bodies as **data** (rightly, `shelllex` header ★heredoc), so the per-segment pass above
# sees no git call. We do not "parse Python / JS"; only two **closed** literal shapes are recognised (provable rules,
# no guessing): argv list literals and string literals handed to a shell. argv built from variables is out of reach (module header).

#: Placeholder for a non-literal element in argv. Not starting with `-` ⇒ in subcommand position `git_sub` takes it as the
#: subcommand (not push/commit ⇒ ignored); as a `-C` value it is consumed normally — neither direction invents a hit.
OPAQUE = "\x00"

#: Calls that hand to a shell (a string literal first argument is a shell command). Closed table —
#: Python `os.system` / `os.popen` / `subprocess.*` (a shell only with `shell=True`, but `git … commit --no-verify`
#: in the string is already the intent, so shell= is not examined) / `commands.getoutput`;
#: Node `child_process.exec(Sync)`。
_SHELL_CALL_RE = re.compile(
    r"\b(?:system|popen|run|call|check_call|check_output|Popen|getoutput|getstatusoutput|execSync|exec)"
    r"\s*\(\s*(?=[rRbBuUfF]{0,2}['\"])")
#: Start of an argv list literal: the first element after `[` / `(` is the string `git` (or a path ending `/git`).
_ARGV_OPEN_RE = re.compile(r"[\[\(]\s*(?=[rRbBuUfF]{0,2}['\"])")
#: The split "program + argument list" shape such as `spawnSync('git', [...])` / `execFile("git", [...])`.
_PROG_THEN_LIST_RE = re.compile(r"(?=[rRbBuUfF]{0,2}['\"](?:[^'\"\s]*/)?git['\"]\s*,\s*\[)")
#: Bounds for one literal / one scan (bounded: pathological input must not slow PreToolUse).
_MAX_LITERAL = 4000
_MAX_ELEMS = 64


def _read_str_literal(text: str, i: int):
    """Is `text[i]` the start of a string literal (r/b/u/f prefixes, single/double/triple quotes) → (value, end) or None."""
    j = i
    while j < len(text) and j - i < 2 and text[j] in "rRbBuUfF":
        j += 1
    if j >= len(text) or text[j] not in "'\"":
        return None
    raw = "r" in text[i:j].lower()
    q = text[j]
    triple = text[j:j + 3] == q * 3
    delim = q * 3 if triple else q
    k = j + len(delim)
    out = []
    limit = min(len(text), k + _MAX_LITERAL)
    while k < limit:
        if text.startswith(delim, k):
            return "".join(out), k + len(delim)
        ch = text[k]
        if ch == "\\" and k + 1 < len(text):
            out.append(text[k + 1] if not raw else text[k:k + 2])
            k += 2
            continue
        if ch == "\n" and not triple:
            return None                                 # a single-quoted literal does not span lines: not a literal, do not force it
        out.append(ch)
        k += 1
    return None


def _skip_balanced(text: str, i: int) -> int:
    """`text[i]` is an opening bracket → index after the matching one (skipping string literals); unmatched → len(text)."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = [pairs[text[i]]]
    k = i + 1
    limit = min(len(text), i + _MAX_LITERAL)
    while k < limit and stack:
        ch = text[k]
        if ch in "'\"":
            lit = _read_str_literal(text, k)
            if lit is not None:
                k = lit[1]
                continue
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch == stack[-1]:
            stack.pop()
        k += 1
    return k


def _parse_seq(text: str, i: int):
    """`text[i]` is `[` or `(` → (elements, end) or None. Element = literal value; in elements with non-literal parts
    those become `OPAQUE` (`"core.hooksPath=" + d` → `core.hooksPath=\\x00`, the key stays recognisable)."""
    close = "]" if text[i] == "[" else ")"
    elems: List[str] = []
    cur: List[str] = []
    k = i + 1
    limit = min(len(text), i + _MAX_LITERAL)

    def _flush():
        if cur:
            elems.append("".join(cur))
            cur.clear()

    while k < limit:
        ch = text[k]
        if ch.isspace() or ch == "\\" and k + 1 < len(text) and text[k + 1] == "\n":
            k += 1 if ch.isspace() else 2
            continue
        if ch == close:
            _flush()
            return elems, k + 1
        if ch == ",":
            _flush()
            if len(elems) >= _MAX_ELEMS:
                return None
            k += 1
            continue
        lit = _read_str_literal(text, k)
        if lit is not None:
            cur.append(lit[0])
            k = lit[1]
            continue
        if ch in "([{":
            k = _skip_balanced(text, k)
        else:
            m = re.match(r"[A-Za-z0-9_.]+|.", text[k:])
            k += len(m.group(0))
        if not cur or cur[-1] != OPAQUE:
            cur.append(OPAQUE)
    return None


def _is_git_prog(v: str) -> bool:
    return isinstance(v, str) and OPAQUE not in v and os.path.basename(v) == "git"


def code_git_argvs(text: Any) -> List[List[str]]:
    """Source text → git argv list literals in it (deduped, order kept). Pure.
    Two shapes: `["git", …]` / `("git", …)`, and program and argument list written apart, `spawnSync('git', [...])`."""
    if not isinstance(text, str) or "git" not in text:
        return []
    out: List[List[str]] = []
    seen = set()

    def _add(argv):
        key = tuple(argv)
        if key not in seen:
            seen.add(key)
            out.append(list(argv))

    for m in _ARGV_OPEN_RE.finditer(text):
        first = _read_str_literal(text, m.end())     # read only the first element: not git → do not parse the list (bounded)
        if not first or not _is_git_prog(first[0]):
            continue
        got = _parse_seq(text, m.start())
        if got and got[0] and _is_git_prog(got[0][0]):
            _add(got[0])
    for m in _PROG_THEN_LIST_RE.finditer(text):
        lit = _read_str_literal(text, m.start())
        if not lit:
            continue
        k = text.index("[", lit[1])
        got = _parse_seq(text, k)
        if got:
            _add(["git"] + got[0])
    return out


def code_shell_strings(text: Any) -> List[str]:
    """Source text → the **git-containing** string literals handed to a shell (`os.system("git …")` etc.). Pure."""
    if not isinstance(text, str) or "git" not in text:
        return []
    out: List[str] = []
    for m in _SHELL_CALL_RE.finditer(text):
        lit = _read_str_literal(text, m.end())
        if lit and "git" in lit[0] and lit[0] not in out:
            out.append(lit[0])
    return out


def _unescape_quotes(text: str) -> str:
    """Source escaped inside shell double quotes, like `python3 -c "subprocess.run([\\"git\\", …])"` → unescape and scan."""
    return text.replace('\\"', '"').replace("\\'", "'")


def code_hits(text: Any, layer: int = 0) -> List[Dict[str, Any]]:
    """git calls in source text (heredoc body / `-c` code / script file) → hits. Pure, no disk."""
    if not isinstance(text, str) or "git" not in text:
        return []
    hits: List[Dict[str, Any]] = []
    variants = [text]
    if '\\"' in text or "\\'" in text:
        variants.append(_unescape_quotes(text))
    seen_argv = set()
    seen_sh = set()
    for t in variants:
        for argv in code_git_argvs(t):
            if tuple(argv) in seen_argv:
                continue
            seen_argv.add(tuple(argv))
            sub, args, _pairs = _GCS.seg_git_call(argv)
            if sub in GATED_VERBS:
                hits.extend(_judge_git_call(argv, sub, args, [], layer, via="code"))
        for s in code_shell_strings(t):
            if s in seen_sh:
                continue
            seen_sh.add(s)
            try:
                for h in _layer_hits(s, layer):
                    h["via"] = "code"
                    hits.append(h)
            except Exception:
                continue
    return hits


# ── Script file path: the file Bash runs (the hook reads the disk, here only paths) ──────────────

#: Interpreters that run the next argument as a script (basename; `_is_interp` puts `python3.12` in the python family).
SCRIPT_INTERPRETERS = frozenset({"python", "python2", "python3", "pypy3", "harness-python",
                                 "node", "ruby", "perl", "bash", "sh", "zsh", "dash"})
#: Their body **is shell**: besides the source path, also judge it segment by segment as shell commands.
SHELL_INTERPRETERS = frozenset({"bash", "sh", "zsh", "dash"})
#: After these, what follows is not a script file (code is in the command string, already scanned by the source path / module / stdin).
_INTERP_STOP = frozenset({"-c", "-m", "-e", "--eval", "-p", "--print", "-", "-s"})
#: Options taking a value (the value is not the script path).
_INTERP_VALUE_OPTS = frozenset({"-W", "-X", "-Q", "-r", "--require", "--import", "--loader",
                                "-o", "-O", "-I", "--inspect-port"})


def _is_interp(prog: str) -> Optional[str]:
    b = os.path.basename(prog or "")
    if b in SCRIPT_INTERPRETERS:
        return b
    if re.match(r"^python3\.\d+$", b):
        return "python3"
    return None


def script_paths(cmd: Any, cwd: str = "") -> List[Dict[str, str]]:
    """Files the command **runs as scripts** → `[{"path": absolute path, "shell": "1"|""}]` (deduped, order kept). Pure, no disk.

    Two forms: interpreter + file (`python3 probe.py` / `bin/harness-python /tmp/x.py` / `bash x.sh`),
    and running a path directly (`./probe.py` / `/tmp/x/run.sh`, command position containing `/`).
    Relative paths resolve against the **latest literal `cd` in the same string**, else the payload's `cwd`; after an
    unresolvable `cd $X` relative paths are dropped (no guessing; miss direction). Peels `bash -lc` / `ssh` with the same `command_layers`.
    """
    if not isinstance(cmd, str) or not cmd.strip():
        return []
    out: List[Dict[str, str]] = []
    seen = set()
    try:
        layers = _OAG.command_layers(cmd)
    except Exception:
        layers = [cmd]
    for layer in layers or [cmd]:
        try:
            segs = _SL.segments(layer) or []
        except Exception:
            continue
        base: Optional[str] = cwd or ""
        for seg in segs:
            s = _SL.strip_prefix(seg)
            if not s:
                continue
            if s[0] == "cd":
                tgt = s[1] if len(s) > 1 else "~"
                if any(ch in tgt for ch in _NONLITERAL):
                    base = None
                    continue
                tgt = os.path.expanduser(tgt)
                base = tgt if os.path.isabs(tgt) else (os.path.join(base, tgt) if base else None)
                continue
            prog = s[0]
            kind = _is_interp(prog)
            path = None
            if kind:
                i = 1
                while i < len(s):
                    t = s[i]
                    if t in _INTERP_STOP:
                        break
                    if t in _INTERP_VALUE_OPTS:
                        i += 2
                        continue
                    if t.startswith("-"):
                        i += 1
                        continue
                    path = t
                    break
            elif "/" in prog:
                path = prog
            if not path or any(ch in path for ch in _NONLITERAL):
                continue
            path = os.path.expanduser(path)
            if not os.path.isabs(path):
                if not base:
                    continue
                path = os.path.join(base, path)
            path = os.path.normpath(path)
            if path in seen:
                continue
            seen.add(path)
            out.append({"path": path, "shell": "1" if kind in SHELL_INTERPRETERS else ""})
    return out


def script_hits(text: Any, shell: bool = False) -> List[Dict[str, Any]]:
    """Script file body → hits. The source path always applies; also judged as shell commands when `shell=True` (or an sh shebang).
    ⛔ Non-shell scripts are **not** judged as shell: a doc line in a Python file, `git commit --no-verify is banned`, would be
       read by the shell lexer as a real command — a false block."""
    if not isinstance(text, str) or "git" not in text:
        return []
    first = text.split("\n", 1)[0]
    if first.startswith("#!") and re.search(r"\b(?:ba|z|da)?sh\b", first):
        shell = True
    hits = code_hits(text)
    if shell:
        for h in bypass_hits(text):
            if h not in hits:
                hits.append(h)
    return hits


def bypass_hits(cmd: Any) -> List[Dict[str, Any]]:
    """Command string → hits (empty = no bypass found). Pure: no disk, no git.

    Judged layer by layer (the push in `bash -lc '<script>'` / `ssh <host> '<script>'` is one token outside) —
    reuses `cmdlayers.command_layers` (same peeling, same depth limit), ⛔ no second copy.
    """
    if not isinstance(cmd, str) or not cmd.strip():
        return []
    out: List[Dict[str, Any]] = []
    try:
        layers = _OAG.command_layers(cmd)
    except Exception:
        layers = [cmd]
    for i, layer in enumerate(layers or [cmd]):
        try:
            out.extend(_layer_hits(layer, i))
        except Exception:
            continue                                # one layer failing = that layer unjudged, not the whole command
    # Source path: scan the **whole original text** once (heredoc bodies / `-c` code / those inside `bash -lc` are all in it),
    # not layer by layer — inner layers are substrings, per-layer scans only repeat hits.
    try:
        out.extend(code_hits(cmd))
    except Exception:
        pass                                        # source path failing = cannot judge → permissive (shell path already done)
    return out
