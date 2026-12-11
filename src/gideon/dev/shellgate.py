# -*- coding: utf-8 -*-
"""Rules of the shell discipline gate (pure functions; aligned with a sibling harness's five Bash gates).

pre-bash (Claude) / codex-pre (Codex) / qwen-pre (Qwen) share this one rule set via `hooks.bash_violation`;
IO and the message prefix live in hooks.py. Five families; every hit offers a **path that passes the gate** (a block always leaves a way forward, no deadlock):

| Family | Blocks | Sibling-harness counterpart |
| --- | --- | --- |
| bypass | disabling hooks on push / commit: `HUSKY=0`, `SKIP*=1`, `*_WARN_ONLY=1`, `git -c core.hooksPath=…`,
  `GIT_CONFIG_*` redirecting hooksPath; `git config core.hooksPath <not githooks>` / `--unset`; `rm` of the push
  dedup / rate-limit state (`~/.local/state/gideon/onboard|notify/…`) | require-no-gate-bypass |
| pipe | pipes swallowing exit codes: `git push|commit`, `gideon-dev prepush` not last in the pipe; `pytest` into `head`,
  or into any sink and then judged with `&&` / `||` / `$?` | require-pipe-verdict |
| proc | `pkill` / `killall` selecting processes by name or substring; `pgrep` as a `while` / `until` condition; `kill $(pgrep …)` | require-process-identity |
| orphan | background `&` reaped via `jobs -p` in the same command (`jobs -p` is always empty in a non-interactive shell -> kill misses, orphans remain) | block-orphan-background-job |
| prose | expanding backticks that contain prose, not a command (the code span gets eaten by the shell); always blocked when the command has a text-taking tool | require-safe-prose-quoting |

Allowed (each locked by a test): read-only usage (`git config --get core.hooksPath`, `pgrep -fl x`, `jobs`), diagnostic
runs (`SKIP_X=1 make check`), `pytest | tail` (verdict line kept, rc not used for a decision), `… | grep -q` / `… | tee file`,
`set -o pipefail`, `PIPESTATUS`, `pkill -P <pid>`, backticks inside single quotes / quoted heredocs, `$(…)` / `` `date` ``,
temporary fixture repos (`git init` in the same command, `-C /tmp/…`).

Failure direction: lexing fails (unclosed quote etc.) -> allow (a miss beats a false block); a positive verdict blocks.
No escape env var (lesson from the sibling harness: a rule's "if all else fails, write X" becomes everyone's default path). Docs `docs/design/shell-gate.md`.
"""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from typing import Callable

# ---------------------------------------------------------------- lexing

OPS = ("&&", "||", "|&", ";;", "|", ";", "&", "(", ")", "\n")


class LexError(ValueError):
    pass


@dataclass
class Lexed:
    items: list[tuple[str, str]] = field(default_factory=list)    # ("w", word) / ("op", operator)
    backticks: list[str] = field(default_factory=list)            # contents of expanding `…`
    substs: list[str] = field(default_factory=list)               # contents of $(…) and `…` (for recursive checks)


def _match_close(s: str, i: int, close: str) -> int:
    """Scan from s[i] to the matching close (`)` or backtick), skipping quotes inside. Returns the index of close."""
    depth = 1
    n = len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if close == ")" and c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise LexError("unclosed single quote")
            i = j + 1
            continue
        if close == ")" and c == '"':
            i = _dq_end(s, i + 1) + 1
            continue
        if close == ")" and c == "(":
            depth += 1
        elif c == close:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise LexError(f"unclosed {close}")


def _dq_end(s: str, i: int) -> int:
    """Double-quoted body starts at i; return the index of the closing `"` (skipping escapes, $(…), backticks)."""
    n = len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == '"':
            return i
        if c == "`":
            i = _match_close(s, i + 1, "`") + 1
            continue
        if s.startswith("$(", i):
            i = _match_close(s, i + 2, ")") + 1
            continue
        i += 1
    raise LexError("unclosed double quote")


def _scan_expanding(s: str, out: Lexed) -> None:
    """Collect backticks and $(…) in an "expanding" body (inside double quotes / unquoted heredoc body)."""
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "`":
            j = _match_close(s, i + 1, "`")
            out.backticks.append(s[i + 1:j])
            out.substs.append(s[i + 1:j])
            i = j + 1
            continue
        if s.startswith("$(", i):
            j = _match_close(s, i + 2, ")")
            out.substs.append(s[i + 2:j])
            i = j + 1
            continue
        i += 1


def lex(cmd: str) -> Lexed:
    """Good-enough sh / zsh lexer: words, operators, redirections (dropped together with their target), heredocs (expansion decided by delimiter quoting)."""
    out = Lexed()
    s = cmd
    n = len(s)
    i = 0
    buf: list[str] = []
    in_word = False
    pending_heredocs: list[tuple[str, bool, bool]] = []      # (delimiter, expands?, <<-)
    skip_next_word = False

    def end_word() -> None:
        nonlocal in_word, skip_next_word
        if in_word:
            w = "".join(buf)
            if skip_next_word:
                skip_next_word = False
            else:
                out.items.append(("w", w))
        buf.clear()
        in_word = False

    while i < n:
        c = s[i]
        if c in " \t":
            end_word()
            i += 1
            continue
        if c == "\n":
            end_word()
            out.items.append(("op", "\n"))
            i += 1
            for delim, expands, dash in pending_heredocs:
                body_lines = []
                while i <= n:
                    j = s.find("\n", i)
                    line = s[i:] if j < 0 else s[i:j]
                    i = n + 1 if j < 0 else j + 1
                    if (line.lstrip("\t") if dash else line) == delim:
                        break
                    body_lines.append(line)
                if expands:
                    _scan_expanding("\n".join(body_lines), out)
            i = min(i, n)
            pending_heredocs = []
            continue
        if c == "#" and not in_word:
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "\\":
            if i + 1 < n and s[i + 1] == "\n":
                i += 2
                continue
            buf.append(s[i + 1] if i + 1 < n else "")
            in_word = True
            i += 2
            continue
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise LexError("unclosed single quote")
            buf.append(s[i + 1:j])
            in_word = True
            i = j + 1
            continue
        if c == "$" and s.startswith("$'", i):
            j = i + 2
            while j < n and s[j] != "'":
                j += 2 if s[j] == "\\" else 1
            if j >= n:
                raise LexError("unclosed $''")
            buf.append(s[i + 2:j])
            in_word = True
            i = j + 1
            continue
        if c == '"':
            j = _dq_end(s, i + 1)
            body = s[i + 1:j]
            _scan_expanding(body, out)
            buf.append(body)
            in_word = True
            i = j + 1
            continue
        if c == "`":
            j = _match_close(s, i + 1, "`")
            out.backticks.append(s[i + 1:j])
            out.substs.append(s[i + 1:j])
            buf.append(s[i:j + 1])
            in_word = True
            i = j + 1
            continue
        if s.startswith("$(", i):
            j = _match_close(s, i + 2, ")")
            out.substs.append(s[i + 2:j])
            buf.append(s[i:j + 1])
            in_word = True
            i = j + 1
            continue
        # redirections: [n]> >> < <> >& &> >| <<< <<[-]
        if c in "<>" or (c == "&" and i + 1 < n and s[i + 1] == ">"):
            if in_word and not "".join(buf).isdigit():
                end_word()
            buf.clear()
            in_word = False
            if s.startswith("<<<", i):
                i += 3
                skip_next_word = True
                continue
            if s.startswith("<<", i):
                i += 2
                dash = i < n and s[i] == "-"
                if dash:
                    i += 1
                while i < n and s[i] in " \t":
                    i += 1
                j = i
                quoted = False
                d: list[str] = []
                while j < n and s[j] not in " \t\n;|&<>()":
                    if s[j] in "'\"":
                        q = s[j]
                        k = s.find(q, j + 1)
                        if k < 0:
                            raise LexError("unclosed quote in heredoc delimiter")
                        d.append(s[j + 1:k])
                        quoted = True
                        j = k + 1
                        continue
                    if s[j] == "\\":
                        quoted = True
                        d.append(s[j + 1:j + 2])
                        j += 2
                        continue
                    d.append(s[j])
                    j += 1
                pending_heredocs.append(("".join(d), not quoted, dash))
                i = j
                continue
            j = i + 1
            while j < n and s[j] in "<>&|":
                j += 1
            if j < n and s[j - 1] == "&" and s[j].isdigit() or (j < n and s[j - 1] == "&" and s[j] == "-"):
                while j < n and (s[j].isdigit() or s[j] == "-"):
                    j += 1                                     # 2>&1 / >&- carry their own target
            else:
                skip_next_word = True
            i = j
            continue
        op = next((o for o in OPS if o != "\n" and s.startswith(o, i)), None)
        if op:
            end_word()
            out.items.append(("op", op))
            i += len(op)
            continue
        buf.append(c)
        in_word = True
        i += 1
    end_word()
    return out


# ---------------------------------------------------------------- segments / pipes / layers

_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
_KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "time", "{", "}", "fi", "done"}
_WRAPPERS = {"sudo", "nohup", "exec", "command", "builtin", "nice", "caffeinate", "noglob"}
SHELLS = {"bash", "sh", "zsh", "dash"}


@dataclass
class Seg:
    words: list[str]                       # command words after stripping keywords / env assignments / wrappers
    env: list[tuple[str, str]]             # leading NAME=value of the segment
    cond: bool = False                     # inside a while / until condition
    op_after: str = ""                     # operator right after the segment


def _strip_head(words: list[str]) -> tuple[list[str], list[tuple[str, str]], str]:
    env: list[tuple[str, str]] = []
    kw = ""
    w = list(words)
    while w:
        t = w[0]
        if t in _KEYWORDS:
            if t in ("while", "until"):
                kw = t
            elif t == "do":
                kw = "do"
            w = w[1:]
            continue
        m = _ASSIGN_RE.match(t)
        if m:
            env.append((m.group(1), m.group(2)))
            w = w[1:]
            continue
        if t == "env":
            w = w[1:]
            while w and (w[0].startswith("-") or _ASSIGN_RE.match(w[0])):
                m = _ASSIGN_RE.match(w[0])
                if m:
                    env.append((m.group(1), m.group(2)))
                w = w[1:]
            continue
        if os.path.basename(t) in _WRAPPERS:
            w = w[1:]
            while w and w[0].startswith("-"):
                w = w[1:]
            continue
        break
    return w, env, kw


def segments(lx: Lexed) -> list[Seg]:
    segs: list[Seg] = []
    cur: list[str] = []
    in_cond = False

    def flush(op: str) -> None:
        nonlocal in_cond
        if not cur:
            if segs and op:
                segs[-1].op_after = segs[-1].op_after or op
            return
        words, env, kw = _strip_head(cur)
        if kw in ("while", "until"):
            in_cond = True
        elif kw == "do":
            in_cond = False
        segs.append(Seg(words, env, in_cond, op))
        cur.clear()

    for kind, val in lx.items:
        if kind == "w":
            cur.append(val)
        else:
            flush(val)
    flush("")
    return segs


def pipelines(segs: list[Seg]) -> list[tuple[list[Seg], int]]:
    """Split into pipes: [(segment list, index in segs of the pipe's last segment)]."""
    out: list[tuple[list[Seg], int]] = []
    cur: list[Seg] = []
    for idx, sg in enumerate(segs):
        cur.append(sg)
        if sg.op_after not in ("|", "|&"):
            out.append((cur, idx))
            cur = []
    if cur:
        out.append((cur, len(segs) - 1))
    return out


_SSH_OPTS_WITH_ARG = set("bcDEeFIiJLlmOoPpQRSWw")


def _inner_scripts(sg: Seg) -> list[str]:
    """The script inside `bash -c '<script>'` / `ssh <host> '<command>'` / `eval …` (checked again with the same rules)."""
    w = sg.words
    if not w:
        return []
    name = os.path.basename(w[0])
    if name in SHELLS:
        for k, t in enumerate(w[1:], 1):
            if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", t) and k + 1 < len(w):
                return [w[k + 1]]
        return []
    if name == "eval":
        return [" ".join(w[1:])]
    if name == "ssh":
        k = 1
        while k < len(w) and w[k].startswith("-"):
            t = w[k]
            k += 2 if len(t) == 2 and t[1] in _SSH_OPTS_WITH_ARG else 1
        rest = w[k + 1:]                                   # w[k] is the host
        return [" ".join(rest)] if rest else []
    return []


@dataclass
class Layer:
    text: str
    lx: Lexed
    segs: list[Seg]


def layers(cmd: str, depth: int = 3) -> list[Layer]:
    """The whole command + embedded scripts / command substitutions, lexed layer by layer. A layer that can't be lexed is skipped (allow direction)."""
    out: list[Layer] = []
    todo = [(cmd, 0)]
    while todo:
        text, d = todo.pop(0)
        try:
            lx = lex(text)
        except (LexError, IndexError):
            continue
        segs = segments(lx)
        out.append(Layer(text, lx, segs))
        if d >= depth:
            continue
        for sub in lx.substs:
            todo.append((sub, d + 1))
        for sg in segs:
            for inner in _inner_scripts(sg):
                todo.append((inner, d + 1))
    return out


# ---------------------------------------------------------------- rules

@dataclass(frozen=True)
class Hit:
    kind: str          # bypass / pipe / proc / orphan / prose
    message: str


_GIT_OPTS_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}
HOOK_SUBS = {"commit", "push", "merge", "rebase", "am", "cherry-pick", "revert", "pull"}
HOOKS_PATH_KEY = "core.hookspath"
#: Legitimate value set by bin/bootstrap; setting it back is not a bypass.
LEGIT_HOOKS_PATH = "githooks"
NEUTRAL = {"", "0", "false", "no", "off"}
_TMP_PREFIXES = ("/tmp/", "/private/tmp/", "/var/folders/", "$TMPDIR", "${TMPDIR", "$T/", "$T\"", "$TMP")


def git_call(words: list[str]) -> tuple[str, list[str], list[str], list[str]]:
    """git's (subcommand, subcommand args, -c assignments, -C dir); not git -> ("", …)."""
    if not words or os.path.basename(words[0]) != "git":
        return "", [], [], []
    cfg: list[str] = []
    dirs: list[str] = []
    i = 1
    while i < len(words):
        t = words[i]
        if t in _GIT_OPTS_WITH_ARG:
            if i + 1 < len(words):
                (cfg if t in ("-c", "--config-env") else dirs if t == "-C" else []).append(words[i + 1])
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        return t, words[i + 1:], cfg, dirs
    return "", [], cfg, dirs


def _env_disables(name: str, value: str) -> bool:
    v = value.strip().strip("'\"")
    nonliteral = "$" in v or "`" in v
    low = v.lower()
    if name == "HUSKY":
        return nonliteral or low in NEUTRAL
    if name in ("HUSKY_SKIP_HOOKS", "SKIP") or name.startswith("SKIP_") or name.endswith("_WARN_ONLY"):
        return nonliteral or low not in NEUTRAL
    if name == "GIT_CONFIG_PARAMETERS":
        return HOOKS_PATH_KEY in low
    if re.fullmatch(r"GIT_CONFIG_KEY_\d+", name):
        return low == HOOKS_PATH_KEY
    return False


def _is_fixture(cmd: str, dirs: list[str]) -> bool:
    """Temporary fixture repo: git init in the same command, or -C pointing at a temp dir (setting hooksPath there is precisely to avoid running the dev machine's real hooks)."""
    if re.search(r"(^|[\s;&|(])git(\s+-C\s+\S+)?\s+init(\s|$)", cmd):
        return True
    return any(d.startswith(_TMP_PREFIXES) for d in dirs)


BYPASS_FIX = ("Remove it and let the hooks run fully; if a hook is red, fix the error itself (full suite red -> fix to green; slow -> wait in the foreground); "
              "if it truly can't be fixed, stop and report via `backlog block`. There is no escape switch")


def _bypass(layer: Layer, cmd: str) -> list[Hit]:
    hits: list[Hit] = []
    exports = [(m.group(1), m.group(2)) for sg in layer.segs if sg.words[:1] == ["export"]
               for t in sg.words[1:] if (m := _ASSIGN_RE.match(t))]
    for sg in layer.segs:
        sub, args, cfg, dirs = git_call(sg.words)
        if not sub:
            continue
        if sub in ("commit", "push"):
            for name, value in sg.env + exports:
                if _env_disables(name, value):
                    hits.append(Hit("bypass", f"`{name}={value}` disables the hooks (or one of their checks) during git {sub}. {BYPASS_FIX}"))
        if sub in HOOK_SUBS and not _is_fixture(cmd, dirs):
            for kv in cfg:
                if kv.split("=", 1)[0].strip().lower() == HOOKS_PATH_KEY:
                    hits.append(Hit("bypass", f"`git -c {kv}` points the hooks dir elsewhere = disables all hooks. {BYPASS_FIX}"))
        if sub == "config" and not _is_fixture(cmd, dirs):
            rest = [a for a in args if a not in ("--local", "--global", "--system", "--worktree")]
            unset = any(a.startswith(("--unset", "--remove")) for a in rest) or rest[:1] in (["unset"],)
            if rest[:1] in (["set"], ["unset"]):
                rest = rest[1:]
            keys = [a for a in rest if not a.startswith("-")]
            if keys and keys[0].lower() == HOOKS_PATH_KEY and (unset or (len(keys) >= 2 and keys[1] != LEGIT_HOOKS_PATH)):
                hits.append(Hit("bypass", f"Changing core.hooksPath (`git config {' '.join(args)}`) = this repo's hooks never run again. "
                                          f"Read-only: `git config --get core.hooksPath`; restore the correct value with `bin/bootstrap` "
                                          f"(sets {LEGIT_HOOKS_PATH}). {BYPASS_FIX}"))
    return hits


#: Runtime state of push dedup / rate limiting. A dev session once deleted the onboard state file and re-ran, so the
#: business layer believed "never asked" and the same reminder was really pushed to the owner's phone 8-10 times. The
#: real hard gate now lives in `connectors.notify.owner_push` (it checks receipts in `gideon.db`; deleting these
#: subdirs does not get around it). `gideon.db` itself and the whole `~/.local/state/gideon` dir are blocked too
#: (that sqlite file holds the dedup / per-session rate-limit records; deleting it or the whole state dir is far worse
#: than deleting the onboard/notify subdirs). "Deleting state files to dodge a rule" is itself a violation signal, so
#: it is blocked at the shell layer before it can run at all.
_STATE_RM_RE = re.compile(
    r"\.local/state/gideon(?:/(?:onboard|notify)(?:/\S*)?|/gideon\.db(?:-\w+)?|/?\*?)$")
STATE_RM_FIX = ("This is push dedup / rate-limit runtime state; deleting it is an attempt to dodge 'same title+body pushed for real at most once per 24h' — "
                "it doesn't even work (the hard gate checks the receipt DB, not this file), but the act itself is a violation. Right path: if the same push "
                "truly must be resent, `bin/gideon run notify.owner_push title=… body=… force=true` (recorded in receipts, no state-file deletion)")


def _state_rm(layer: Layer) -> list[Hit]:
    hits: list[Hit] = []
    for sg in layer.segs:
        w = sg.words
        if not w or os.path.basename(w[0]) != "rm":
            continue
        for a in w[1:]:
            if not a.startswith("-") and _STATE_RM_RE.search(a):
                hits.append(Hit("bypass", f"`rm {a}` deletes push-dedup runtime state. {STATE_RM_FIX}"))
    return hits


#: Source of truth `core.executor.DISPATCH_SESSION_ENV`: the identity marker dispatch gives this session;
#: `notify.owner_push` uses it to decide "this is a dev session's live verification: dry-run by default, at most one real
#: push per session". A session could clear / change this variable itself (a single `unset` / re-`export`), making
#: `owner_push` treat the call as production and voiding both hard gates. Clearing / changing / unsetting it is the same
#: kind of problem as redirecting `core.hooksPath`; there is no legitimate reason to touch it in a shell command (only
#: dispatch sets it via Python's `env=` when spawning), so it belongs to the bypass family: block on sight, regardless of value.
DISPATCH_ENV_NAME = "GIDEON_DISPATCH_SESSION"
DISPATCH_ENV_TAMPER_FIX = ("Do not touch GIDEON_DISPATCH_SESSION — it is the identity marker dispatch gave this session; "
                           "notify.owner_push relies on it for 'dev sessions dry-run by default, at most one real push per session'; "
                           "clearing / changing / unsetting / un-exporting it all bypass that gate. "
                           "Right path: to really push once, add real=true; leave the variable alone")
def _raw_word_segments(lx: Lexed) -> list[list[str]]:
    """Split into segments by operator like `segments()`, but **without** `_strip_head` — for checks that need to see
    the word `env` itself. `_strip_head` swallows an `env` prefix whole (it was designed to extract NAME=value
    assignments; pure options like `env -u VAR` / `env -i` would silently disappear). Uses only `lx.items` (real words
    already split by the lexer's quote/heredoc rules) and never regex-searches the raw `layer.text` — heredoc bodies and
    quoted text never enter `lx.items`, so token-based checks are not fooled by them (a raw-text version once blocked
    commits / tests that merely mentioned these words while editing this code)."""
    segs: list[list[str]] = []
    cur: list[str] = []
    for kind, val in lx.items:
        if kind == "w":
            cur.append(val)
        else:
            segs.append(cur)
            cur = []
    segs.append(cur)
    return [s for s in segs if s]


def _skip_leading_assignments(words: list[str]) -> list[str]:
    """Skip leading `NAME=value` prefixes (as in `FOO=1 env -u VAR …`) but not `env` itself — `_env_cmd_tamper` needs to
    know whether the first real command word after those prefixes is `env`, so it must not swallow `env` as a prefix the
    way `_strip_head` does (a version that only looked at `words[0]` let any unrelated `FOO=1` prefix turn the verdict
    into "not an env command")."""
    i = 0
    while i < len(words) and _ASSIGN_RE.match(words[i]):
        i += 1
    return words[i:]


def _env_cmd_tamper(words: list[str]) -> list[Hit]:
    """Options of the `env` command itself: `-u VAR` / `-uVAR` (GNU allows the attached short form; an earlier version
    only recognized the space-separated one) / `--unset[=]VAR` (clears this one variable), `-i` / `--ignore-environment`
    (clears all variables, including this one)."""
    words = _skip_leading_assignments(words)
    if not words or os.path.basename(words[0]) != "env":
        return []
    for i, w in enumerate(words[1:], 1):
        if w in ("-i", "--ignore-environment"):
            return [Hit("bypass", f"`env -i` clears all environment variables (including {DISPATCH_ENV_NAME})."
                                  f"{DISPATCH_ENV_TAMPER_FIX}")]
        if w == f"--unset={DISPATCH_ENV_NAME}" or w == f"-u{DISPATCH_ENV_NAME}":
            return [Hit("bypass", f"`env {w}`. {DISPATCH_ENV_TAMPER_FIX}")]
        if w in ("-u", "--unset") and i + 1 < len(words) and words[i + 1] == DISPATCH_ENV_NAME:
            return [Hit("bypass", f"`env {w} {DISPATCH_ENV_NAME}`. {DISPATCH_ENV_TAMPER_FIX}")]
    return []


def _dispatch_env_tamper(layer: Layer) -> list[Hit]:
    hits: list[Hit] = []
    for sg in layer.segs:
        names = {n for n, _ in sg.env}
        if sg.words[:1] == ["export"]:
            names |= {m.group(1) for t in sg.words[1:] if (m := _ASSIGN_RE.match(t))}
            # `export -n VAR` (drops the export attribute, keeps the value): child processes no longer see it, same
            # effect as unset.
            if "-n" in sg.words[1:] and DISPATCH_ENV_NAME in sg.words[1:]:
                hits.append(Hit("bypass", f"`export -n {DISPATCH_ENV_NAME}`. {DISPATCH_ENV_TAMPER_FIX}"))
        if DISPATCH_ENV_NAME in names:
            hits.append(Hit("bypass", f"Assigning {DISPATCH_ENV_NAME}. {DISPATCH_ENV_TAMPER_FIX}"))
        if sg.words[:1] == ["unset"] and DISPATCH_ENV_NAME in sg.words[1:]:
            hits.append(Hit("bypass", f"`unset {DISPATCH_ENV_NAME}`. {DISPATCH_ENV_TAMPER_FIX}"))
    for words in _raw_word_segments(layer.lx):
        hits += _env_cmd_tamper(words)
    return hits


#: Pointing `GIDEON_STATE_DIR` / `XDG_STATE_HOME` at a fresh dir = a fresh empty `gideon.db`, and both the 24h dedup and
#: the per-session real-push quota check that receipt DB (a more thorough bypass than touching `GIDEON_DISPATCH_SESSION`,
#: without even naming it). But these variables have legitimate uses — isolating the `bin/gideon-dev dispatch`/`relay`
#: bookkeeping dir for live tests (knowledge card dispatch-realtest-state-isolation-env-not-monkeypatch) — so unlike
#: `GIDEON_DISPATCH_SESSION` they are not blocked on sight; only when **the same command also runs `bin/gideon`** (the
#: entry that really hits Bark, not `bin/gideon-dev`) — so `bin/gideon-dev` isolation use is not affected.
_STATE_DIR_VARS = {"GIDEON_STATE_DIR", "XDG_STATE_HOME"}
STATE_DIR_REDIRECT_FIX = ("Assigning GIDEON_STATE_DIR / XDG_STATE_HOME and then running bin/gideon points the dedup / "
                          "per-session real-push quota at a brand-new empty receipt DB. These variables may be used to isolate "
                          "bin/gideon-dev dispatch/relay bookkeeping for live tests, but not together with "
                          "bin/gideon. Right path: to really push once, use the default state dir and add real=true")


def _calls_gideon_cli(words: list[str]) -> bool:
    """Does this word list run `bin/gideon` (directly, or the equivalent `bin/gideon-python -m gideon.cli …` — `bin/gideon`
    is exactly that thin wrapper, see the `bin/gideon` script; an earlier version only recognized the literal `gideon`
    command name, so the equivalent `-m gideon.cli` form slipped through)."""
    if not words:
        return False
    name = os.path.basename(words[0])
    if name == "gideon":
        return True
    if _PY.match(name):
        return any(t == "-m" and words[i + 1] == "gideon.cli" for i, t in enumerate(words[:-1]))
    return False


def _state_dir_redirect(ls: list[Layer]) -> list[Hit]:
    """Judged across **all** layers (incl. embedded scripts of `bash -c` / `ssh <host> '…'`), not one Layer — in
    `GIDEON_STATE_DIR=x bash -c 'bin/gideon run … real=true'` the assignment is in the outer layer and the call in the
    inner script (separate `Layer`s), so per-layer checks would never see them together; a subshell inherits the outer
    env exactly as if written in the same layer, so the rule must treat it the same."""
    touched: set[str] = set()
    calls_gideon = False
    for layer in ls:
        for sg in layer.segs:
            touched |= {n for n, _ in sg.env} & _STATE_DIR_VARS
            if sg.words[:1] == ["export"]:
                touched |= {m.group(1) for t in sg.words[1:] if (m := _ASSIGN_RE.match(t))} & _STATE_DIR_VARS
            if _calls_gideon_cli(sg.words):
                calls_gideon = True
    if touched and calls_gideon:
        return [Hit("bypass", f"Assigning {'/'.join(sorted(touched))} and then running bin/gideon. {STATE_DIR_REDIRECT_FIX}")]
    return []


_PY = re.compile(r"^(python[0-9.]*|gideon-python)$")
_NOT_VERDICT = {"--help", "-h", "--version", "-V", "--collect-only", "--co"}


def _verdict_head(words: list[str]) -> tuple[str, str]:
    """Segment -> (human-readable name, family); rc = the only verdict is the return code -> "rc"; verdict printed at the end of output -> "tail"."""
    if not words or any(a in _NOT_VERDICT for a in words[1:]):
        return "", ""
    name = os.path.basename(words[0])
    sub, *_ = git_call(words)
    if sub in ("push", "commit"):
        return f"git {sub}", "rc"
    if name == "gideon-dev" and "prepush" in words[1:2]:
        return "gideon-dev prepush", "rc"
    if name in ("pytest", "py.test"):
        return "pytest", "tail"
    if _PY.match(name):
        for k, t in enumerate(words[1:-1], 1):
            if t == "-m" and words[k + 1] == "pytest":
                return f"{name} -m pytest", "tail"
    if name == "gideon-dev" and "mutate" in words[1:2]:
        return "gideon-dev mutate", "tail"
    return "", ""


def _has_pipefail(layer: Layer) -> bool:
    for sg in layer.segs:
        w = sg.words
        if w[:1] == ["set"] and "pipefail" in w:
            k = w.index("pipefail")
            if k > 1 and w[k - 1].startswith("-") and w[k - 1].endswith("o"):
                return True
    return False


def _is_predicate_or_tee(words: list[str]) -> bool:
    if not words:
        return False
    name = os.path.basename(words[0])
    if name in ("grep", "egrep", "fgrep", "rg"):
        return any(t in ("-q", "--quiet", "--silent") or (re.fullmatch(r"-[a-zA-Z]*q[a-zA-Z]*", t) is not None)
                   for t in words[1:])
    if name == "tee":
        return any(not t.startswith("-") for t in words[1:])
    return False


PIPE_FIX = ("Right path, pick one: (1) no pipe — write output to a file, then look (`… > /tmp/x.log 2>&1; rc=$?; tail -40 /tmp/x.log; echo rc=$rc`); "
            "(2) `set -o pipefail` at the start of the same command; (3) `if <command>; then …; fi` so the if judges it directly")


def _pipe(layer: Layer) -> list[Hit]:
    if _has_pipefail(layer) or re.search(r"PIPESTATUS|pipestatus", layer.text):
        return []
    hits: list[Hit] = []
    for pipe, last_idx in pipelines(layer.segs):
        if len(pipe) < 2:
            continue
        sink = pipe[-1].words
        if _is_predicate_or_tee(sink):
            continue
        sink_name = os.path.basename(sink[0]) if sink else "?"
        # only the immediately following segment counts: a later $? belongs to another command (a real corpus case: `pytest | tail -1⏎…; echo rc=$?` judged a later hook)
        nxt = layer.segs[last_idx + 1] if last_idx + 1 < len(layer.segs) else None
        rc_used = pipe[-1].op_after in ("&&", "||") or bool(nxt and any("$?" in w for w in nxt.words))
        for pos, sg in enumerate(pipe[:-1], 1):
            head, fam = _verdict_head(sg.words)
            if not head:
                continue
            if fam == "rc":
                why = f"`{head}` succeeds or fails only by exit code, but the pipe's exit code comes from the last segment `{sink_name}` (almost always 0)"
            elif sink_name == "head" and len(pipe) == 2:
                why = f"`{head} | head` cuts off the final verdict line (N passed / failed), and the exit code is head's"
            elif rc_used:
                why = (f"`{head} | {sink_name}` is then judged with &&, || or $? — that judges `{sink_name}`'s exit code, "
                       f"so a red test run carries on regardless (knowledge card gideon-dev/pipe-swallows-pytest-rc)")
            else:
                continue
            hits.append(Hit("pipe", f"The pipe swallows the exit code: {why} (segment {pos}/{len(pipe)}). {PIPE_FIX}"))
    return hits


PROC_FIX = ("Other sessions and the owner's own processes live on this machine; selecting by name / substring kills the wrong ones. Right path: record the pid "
            "when starting (`cmd & pid=$!`, or Bash run_in_background + TaskStop), then `kill $pid`; "
            "to find a process, look read-only first with `pgrep -fl <pattern>`, then kill by pid; to wait for it use `wait $pid` or poll `kill -0 $pid`")


def _proc(layer: Layer) -> list[Hit]:
    hits: list[Hit] = []
    for pipe, _ in pipelines(layer.segs):
        for k, sg in enumerate(pipe):
            w = sg.words
            name = os.path.basename(w[0]) if w else ""
            args = w[1:]
            if name == "killall" and not any(a in ("-l", "--list", "--help", "-s") for a in args):
                hits.append(Hit("proc", f"`killall` selects processes by name.{PROC_FIX}"))
            elif name == "pkill":
                pats = [a for a in args if not a.startswith("-")]
                by_pid = any(a in ("-P", "--parent", "-s", "--session", "-g", "--pgroup") for a in args)
                if not by_pid and not all(p.isdigit() for p in pats):
                    hits.append(Hit("proc", f"`pkill {' '.join(args)}` selects processes by name / substring.{PROC_FIX}"))
            elif name == "pgrep" and sg.cond:
                hits.append(Hit("proc", "`pgrep` as a while / until condition: the shell running the loop has the substring in its own command line, "
                                        f"so the condition may be always true / always false. {PROC_FIX}"))
            elif name == "kill" and any("$(pgrep" in a or "`pgrep" in a for a in args):
                hits.append(Hit("proc", f"`kill $(pgrep …)` amounts to killing by substring.{PROC_FIX}"))
            elif name == "xargs" and "kill" in [os.path.basename(a) for a in args] and k > 0 \
                    and os.path.basename(pipe[0].words[0] if pipe[0].words else "") == "pgrep":
                hits.append(Hit("proc", f"`pgrep … | xargs kill` amounts to killing by substring.{PROC_FIX}"))
    return hits


ORPHAN_FIX = ("In a non-interactive shell `jobs -p` is always empty -> the later kill misses and background processes become orphans (seen for real: 6 busy loops spinning for 45 hours). "
              "Right path: record each pid as you start it (`cmd & PIDS+=($!)`), reap with `kill \"${PIDS[@]}\"`; "
              "or use Bash run_in_background + TaskStop")


def _orphan(ls: list[Layer]) -> list[Hit]:
    bg = any(("op", "&") in L.lx.items for L in ls)
    jobs_p = any(sg.words[:1] == ["jobs"] and any(re.fullmatch(r"-[a-zA-Z]*p[a-zA-Z]*", a) for a in sg.words[1:])
                 for L in ls for sg in L.segs)
    return [Hit("orphan", f"Background `&` reaped with `jobs -p`.{ORPHAN_FIX}")] if bg and jobs_p else []


_BUILTINS = {
    "cd", "pwd", "echo", "test", "true", "false", "export", "read", "set", "unset", "shift", "eval", "exec",
    "source", ".", "printf", "let", "local", "return", "trap", "wait", "type", "command", "builtin", "alias",
    "umask", "ulimit", "jobs", "kill", "hash", "getopts", "if", "for", "while", "until", "case", "[", "[[",
}


def prose_sinks(segs: list[Seg]) -> list[str]:
    """Tools in the command that "take body text as an argument": once the shell eats backticks in the text, the tool cannot see it in principle."""
    out = []
    for sg in segs:
        w = sg.words
        name = os.path.basename(w[0]) if w else ""
        sub, args, *_ = git_call(w)
        if sub in ("commit", "tag") and any(a in ("-m", "--message") or a.startswith(("-m", "--message="))
                                            for a in args):
            out.append(f"git {sub} -m")
        elif name in ("gideon-dev", "gideon") and len(w) > 1 and w[1] in ("backlog", "relay", "knowledge", "notify"):
            out.append(f"{name} {w[1]}")
        elif name == "gh" and any(a in ("--body", "-b", "--title", "-t") for a in w):
            out.append("gh --body")
    return out


PROSE_FIX = ("Backticks inside double quotes / unquoted text / an unquoted heredoc are executed by the shell as command substitution and that text disappears "
             "(the tool accepts it without error). Right path: wrap the text in single quotes (`--text '… `x` …'`; backticks are literal inside single quotes); "
             "or write it into a quoted heredoc first: `T=$(cat <<'EOF'` … `EOF` `)`, then `--text \"$T\"`; for git commit messages use `git commit -F <file>`")


def _first_token(content: str) -> str:
    try:
        lx = lex(content)
    except (LexError, IndexError):
        return ""
    segs = segments(lx)
    return segs[0].words[0] if segs and segs[0].words else ""


def _prose(ls: list[Layer], is_command: Callable[[str], bool]) -> list[Hit]:
    if not ls:
        return []
    top = ls[0]
    if not top.lx.backticks:
        return []
    sinks = prose_sinks(top.segs)
    bad: list[str] = []
    for content in top.lx.backticks:
        c = content.strip()
        if sinks:
            bad.append(c)
            continue
        tok = _first_token(c)
        if not tok or tok.startswith("$"):
            continue
        if tok in _BUILTINS or is_command(tok):
            continue
        bad.append(c)
    if not bad:
        return []
    shown = ", ".join(f"`{b[:40]}`" for b in bad[:3])
    lead = (f"The command has a text-taking tool ({', '.join(sorted(set(sinks)))}); expanding backticks are always blocked: {shown}"
            if sinks else f"The backticks contain prose, not a command: {shown}")
    return [Hit("prose", f"{lead}. {PROSE_FIX}")]


def default_is_command(tok: str) -> bool:
    return shutil.which(tok) is not None or (("/" in tok) and os.access(tok, os.X_OK))


def check(cmd: str, is_command: Callable[[str], bool] = default_is_command) -> list[Hit]:
    """Command string -> list of hits (empty = allow). Pure: only the prose family asks is_command whether a word is a command."""
    if not isinstance(cmd, str) or not cmd.strip():
        return []
    ls = layers(cmd)
    hits: list[Hit] = []
    for L in ls:
        hits += _bypass(L, cmd) + _pipe(L) + _proc(L) + _state_rm(L) + _dispatch_env_tamper(L)
    hits += _orphan(ls) + _prose(ls, is_command) + _state_dir_redirect(ls)
    seen: set[str] = set()
    uniq = []
    for h in hits:
        if h.message not in seen:
            seen.add(h.message)
            uniq.append(h)
    return uniq


def violation(cmd: str, is_command: Callable[[str], bool] = default_is_command) -> str:
    """For hooks.bash_violation: hits -> the assembled block reason; otherwise an empty string."""
    hits = check(cmd, is_command)
    if not hits:
        return ""
    return "shell discipline gate — " + ";\n".join(f"[{h.kind}] {h.message}" for h in hits)
