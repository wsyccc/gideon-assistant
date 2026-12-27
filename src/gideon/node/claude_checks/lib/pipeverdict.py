# -*- coding: utf-8 -*-
"""pipeverdict — the single criterion for "exit code / verdict swallowed by a pipe" (pure functions).
Taken over from dev-harness, criterion unchanged; design: docs/design/claude-checks.md.
"""
from __future__ import annotations

import os
import sys

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import shelllex as _SL

#: Family 1, "rc is the only verdict" — a hit whenever it isn't the last stage (name alone is enough).
#: `push-tested`: it is the "push", rc is the only verdict on whether it went through; the corpus cases piped as
#: (`bin/push-tested origin main 2>&1 | tail -25`) are exactly that shape.
_RC_ONLY_NAMES = frozenset({"safe-push.sh", "push-tested"})
#: In family 1, ones that count only as `<name> <subcommand>` (so read-only diagnostics like `git status | head` aren't blocked).
_RC_ONLY_PAIRS = frozenset({("git", "push"), ("npm", "run")})
#: Family 2, "verdict printed at the end of output" — a hit only when the sink cuts the end off (`head`).
_TAIL_VERDICT_NAMES = frozenset({"pytest", "yarn", "brain-mutate"})
#: Family 2: modules whose `python3 -m <module>` form counts as a verdict.
_TAIL_VERDICT_PY_MODULES = frozenset({"pytest"})
#: Sinks that cut off the verdict line (⛔ don't add `tail`: it keeps the verdict, blocking it is a false positive).
TRUNCATING_SINKS = frozenset({"head"})
#: Family 3, "rc decides whether the next step runs" — git subcommands that can **stop halfway in a conflict**.
#: The criterion is "leaves an unfinished operation" (rebase-merge / MERGE_HEAD / CHERRY_PICK_HEAD …, see
#: `lib/gitinprogress.py`), ⛔ not "modifies the tree": a failed `checkout` / `switch` leaves no half state and isn't listed.
_GATES_NEXT_GIT_SUBS = frozenset({"rebase", "merge", "cherry-pick", "pull", "revert", "am"})
#: These after a pipe = whether the next step runs depends on the pipe's rc (⛔ `;` / newline don't count: the next step ignores rc then).
_GATING_OPS = frozenset({"&&", "||"})
#: A pipe starting with these keywords = it is a condition, rc decides whether the `then` / `do` part runs.
_COND_KEYWORDS = frozenset({"if", "elif", "while", "until"})

#: Human-readable names for messages.
RC_ONLY_HEADS = sorted(_RC_ONLY_NAMES | {f"{a} {b}" for a, b in _RC_ONLY_PAIRS})
TAIL_VERDICT_HEADS = sorted(_TAIL_VERDICT_NAMES | {"python3 -m pytest"})
GATES_NEXT_HEADS = sorted(f"git {s}" for s in _GATES_NEXT_GIT_SUBS)
RISKY_HEADS = sorted(set(RC_ONLY_HEADS) | set(TAIL_VERDICT_HEADS) | set(GATES_NEXT_HEADS))

_PIPE_OPS = frozenset({"|", "|&"})
_PY_NAMES = frozenset({"python", "python3", "python2"})


def has_pipefail(cmd: str) -> bool:
    """Whether the command string has `set -o pipefail` (with it the pipe rc is the whole pipe's).

    ⛔ Only forms that **really enable it**, `set` with `-o pipefail` / `-euo pipefail`;
      merely mentioning `pipefail` in text doesn't count (not an executable `set`).
    """
    try:
        segs = _SL.segments(cmd or "")
    except Exception:
        return False
    for seg in segs or []:
        toks = _SL.strip_prefix(list(seg))
        if not toks or os.path.basename(toks[0]) != "set":
            continue
        rest = toks[1:]
        for i, t in enumerate(rest):
            if t == "-o" and i + 1 < len(rest) and rest[i + 1] == "pipefail":
                return True
            if t.startswith("-") and not t.startswith("--") and "o" in t[1:] \
                    and i + 1 < len(rest) and rest[i + 1] == "pipefail":
                return True                        # `set -euo pipefail`
    return False


#: Usage / version calls are **not a verdict** (blocking `brain-mutate --help | head -40` is pure noise).
_NOT_A_VERDICT_OPTS = frozenset({"--help", "-h", "--version", "-V"})


def _head_of(toks: list[str]) -> tuple[str, str]:
    """Command position of a stage → `(normalised name, family)`; `("", "")` if not a verdict command.

    Family: `"rc_only"` = rc is the only verdict (hit whenever not the last stage);
        `"tail_verdict"` = verdict printed at the end of output (hit only when the sink cuts the end);
        `"gates_next"` = rc decides whether the next step runs (hit only when the pipe is followed by `&&`/`||` or is a condition).
    """
    if not toks:
        return "", ""
    name = os.path.basename(toks[0])
    args = [t for t in toks[1:] if t not in ("(", ")")]
    if any(a in _NOT_A_VERDICT_OPTS for a in args):
        return "", ""                              # `--help` / `--version`: no verdict to lose
    if name in _RC_ONLY_NAMES:
        return name, "rc_only"
    if name in _TAIL_VERDICT_NAMES:
        return name, "tail_verdict"
    if name in _PY_NAMES:
        for i, t in enumerate(args):
            if t == "-m" and i + 1 < len(args) and args[i + 1] in _TAIL_VERDICT_PY_MODULES:
                return f"python3 -m {args[i + 1]}", "tail_verdict"
        return "", ""
    for a, b in _RC_ONLY_PAIRS:
        if name != a:
            continue
        sub = _first_subcommand(a, args)
        if sub == b:
            return f"{a} {b}", "rc_only"
        if a == "git" and sub in _GATES_NEXT_GIT_SUBS:
            return f"git {sub}", "gates_next"
        return "", ""
    return "", ""


def _first_subcommand(name: str, args: list[str]) -> str:
    """The subcommand in `<name> [top-level options…] <subcommand> …` (`""` if undeterminable).

    ⛔ **Don't write it as "the first token not starting with `-`"**:
      some of `git`'s top-level options **take a value** — in `git -C ~/Work/acme-backend push …`,
      if `-C` is skipped as valueless, the first non-option token is that **directory**, the subcommand becomes
      `~/Work/acme-backend` ≠ `push` ⇒ the whole thing is **allowed**. The corpus has **29** commands of this shape
      (`git -C ~/Work/acme-backend push -u origin fix/5640400 2>&1 | tail -20`),
      with the **same problem** as the pipe incidents; `git -c k=v push | tail` leaks likewise.
    ⇒ The value-taking option table is `lib/shelllex._GIT_TOP_VALUE_OPTS` (**the repo already has it**,
      used by `gitcommitscan` / `write_targets`) — ⛔ don't copy a second, incomplete one here.
    """
    skip_val = _SL._GIT_TOP_VALUE_OPTS if name == "git" else frozenset()
    i = 0
    while i < len(args):
        t = args[i]
        if t in skip_val:
            i += 2                                 # this option consumes the next token
            continue
        if t.startswith("-"):
            i += 1                                 # `--opt=val` / valueless switch
            continue
        return t
    return ""


def _is_predicate_sink(toks: list[str]) -> bool:
    """Last stage is `grep -q …` = the whole pipe is a yes/no question anyway (listed as legitimate)."""
    if not toks:
        return False
    if os.path.basename(toks[0]) not in ("grep", "egrep", "fgrep", "rg", "ug", "ugrep"):
        return False
    return any(t == "-q" or t == "--quiet" or (t.startswith("-") and not t.startswith("--") and "q" in t[1:])
               for t in toks[1:])


def _is_tee_to_file(toks: list[str]) -> bool:
    """Last stage is `tee <file>` = rc is still lost but the output **stays on disk** and can be checked later → allowed."""
    if not toks or os.path.basename(toks[0]) != "tee":
        return False
    return any(not t.startswith("-") for t in _SL.strip_redirs(list(toks[1:])))


def _pipelines(cmd: str):
    """Split a command string into **pipelines** → `[(stages, whether the next step looks at its rc), …]`.

    stages = `[stage tokens, …]` (length 1 = not a pipe); second item = this pipeline's rc **decides whether the next step runs**:
    followed by `&&` / `||` (skipping closing `)`: a subshell's rc is that of its last pipeline), or the pipeline starts with
    `if`/`elif`/`while`/`until` (it is a condition). ⚠ `{ …; }` groups aren't recognised (`;` comes first), not seen in the corpus, a known gap.
    """
    try:
        stream = _SL.segment_stream(cmd or "")
    except Exception:
        return []
    if not stream:
        return []
    out = []
    cur: list = []
    prev_pipe = False
    closing = False                                # pipeline just ended, still skipping its trailing `)`

    def _cond(pipe) -> bool:
        first = pipe[0] if pipe else []
        return bool(first) and first[0] in _COND_KEYWORDS

    for kind, val in stream:
        if kind == "seg":
            closing = False
            if prev_pipe and cur:
                cur.append(list(val))
            else:
                if cur:
                    out.append((cur, _cond(cur)))
                cur = [list(val)]
            prev_pipe = False
            continue
        prev_pipe = val in _PIPE_OPS
        if prev_pipe:
            continue
        if cur:                                    # end of this pipeline: look at the operator right after
            if val == ")":
                closing = True
                out.append((cur, _cond(cur)))
                cur = []
                continue
            out.append((cur, _cond(cur) or val in _GATING_OPS))
            cur = []
            continue
        if closing and out:
            if val == ")":
                continue
            if val in _GATING_OPS:
                pipe, gated = out[-1]
                out[-1] = (pipe, True)
            closing = False
    if cur:
        out.append((cur, _cond(cur)))
    return out


def swallowed_rc(cmd: str) -> list[dict]:
    """Return the places in this command string where "rc is swallowed by a pipe" (empty = allow).

    Each item `{head, family, position, of, sink}`: `head` = the verdict command, `family` = its family,
    `position`/`of` = which stage of the pipe / how many, `sink` = command of the last stage (where rc actually comes from).
    """
    if not cmd or not cmd.strip():
        return []
    try:
        if has_pipefail(cmd):
            return []
        hits: list[dict] = []
        for pipe, gates_next in _pipelines(cmd):
            if len(pipe) < 2:
                continue
            try:
                last = _SL.strip_prefix(list(pipe[-1]))
            except Exception:
                continue
            if _is_predicate_sink(last):
                continue
            tee = _is_tee_to_file(last)            # family 3 doesn't get this exemption: the next step runs immediately, a saved log doesn't help
            sink = os.path.basename(last[0]) if last else "?"
            for i, seg in enumerate(pipe[:-1]):
                try:
                    toks = _SL.strip_prefix(list(seg))
                except Exception:
                    continue
                head, family = _head_of(toks)
                if not head:
                    continue
                if family == "gates_next":
                    # Family 3 hits only when "the pipe's rc decides whether the next step runs".
                    if not gates_next:
                        continue
                    hits.append({"head": head, "family": family, "position": i + 1,
                                 "of": len(pipe), "sink": sink})
                    continue
                if tee:
                    continue
                # Family 2 hits only when the verdict line is cut off — `tail`/`grep -v` keep it, blocking would be a false positive.
                if family == "tail_verdict" and sink not in TRUNCATING_SINKS:
                    continue
                # Family 2 also requires `head` **directly** after it (a pipe of exactly two stages).
                # ⛔ Why (this shape was 45% of the old criterion's hits = 1091/2442):
                #   in `pytest … | grep -E '^E ' | head -40` the verdict line is **dropped by grep**,
                #   `head` only trims further — removing `| head` loses **exactly the same** information, while the cheapest way
                #   the gate teaches is just "delete the head" ⇒ and the output becomes unbounded. **A gate shouldn't teach that.**
                #   A filter in between = the author **deliberately** chose to see only some lines, not the silently swallowed verdict this gate targets.
                #   ⇒ Count only when `head` directly eats that command's own output (`of == 2`).
                #   Family 1 unaffected: `git push | grep … | head` is still blocked (rc is the only verdict, regardless of output).
                if family == "tail_verdict" and len(pipe) != 2:
                    continue
                hits.append({"head": head, "family": family, "position": i + 1,
                             "of": len(pipe), "sink": sink})
        return hits
    except Exception:
        return []


def describe(hits: list[dict]) -> str:
    """The "where your command's rc comes from" part of the deny message."""
    lines = []
    for h in hits:
        if h.get("family") == "gates_next":
            lines.append(f"  · `{h['head']}` is stage {h['position']}/{h['of']} of a pipe, and this pipe's rc decides "
                         f"**whether the next step runs** (followed by `&&`/`||`, or it is an `if`/`while` condition) — that rc is "
                         f"`{h['sink']}`'s: if `{h['head']}` stops halfway in a conflict, the next step **still runs**, on a half-done tree "
                         f"(seen: push-tested run on the detached HEAD of a half-finished rebase). "
                         f"Drop the pipe: `{h['head']} … > /tmp/x.log 2>&1 && <next step>`")
            continue
        if h.get("family") == "tail_verdict":
            lines.append(f"  · `{h['head']}` is stage {h['position']}/{h['of']} of a pipe, and the last stage is "
                         f"`{h['sink']}` — it cuts the **verdict line** (`N passed/failed`, "
                         f"`--- 共 N 条:x ok …`) off the end, and rc is `{h['sink']}`'s ⇒ you **can't tell**")
            continue
        lines.append(f"  · `{h['head']}` is stage {h['position']}/{h['of']} of a pipe — "
                     f"the exit code comes from the last stage `{h['sink']}` (almost always 0), "
                     f"so you **won't see** `{h['head']}` failing")
    return "\n".join(lines)
