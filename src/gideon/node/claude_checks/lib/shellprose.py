# -*- coding: utf-8 -*-
"""shellprose: the single rule for "backticks in prose get executed as commands by the shell" (pure functions).
Taken over from dev-harness, rule unchanged; manual docs/design/claude-checks.md.
"""
from __future__ import annotations

import os
import shutil
from typing import Callable, List, Optional

# shell builtins / keywords: `which` doesn't find them but they are commands, allow (so `` `cd x && pwd` `` isn't blocked by mistake).
_BUILTINS = {
    "cd", "pwd", "echo", "test", "true", "false", "export", "read", "set", "unset", "shift",
    "eval", "exec", "source", ".", "printf", "let", "local", "return", "trap", "wait", "type",
    "command", "builtin", "alias", "umask", "ulimit", "times", "jobs", "kill", "hash", "getopts",
    "if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case", "esac",
    "function", "select", "time", "[", "[[",
}


#: Tools that "take prose as argv": once the shell eats their body, the tool **cannot in principle** notice.
#: ⛔ Membership isn't hand-picked: **its implementation uses `lib/atfile`** (= it offers the `@<file>` way).
#:   The parity lock `tests/test_shellprose.py::test_prose_sinks_are_exactly_the_at_file_consumers`
#:   **recomputes** this set from the repo and compares: editing the table without the implementation turns it red.
#: ⚠ Holds both CLI names (`bin/<name>`) and module names (`python3 -m <mod>`): both ways of calling a tool must be recognised.
PROSE_SINKS = frozenset({
    "brain-backlog", "brain-improve", "brain-need", "findings", "larkx", "podstate",
    "remote-shim",                       #server's larkx forwarder: `remote-shim larkx <server> dm --markdown @f`
                                         # that is larkx's body path (local @file -> stdin, same rule as lib/atfile)
    "brainbacklog",                      #`python3 -m brainbacklog` (implementation package of brain-backlog / brain-improve)
    "commit-mine", "commitmine",          #`--old @f` / `--new @f` (hunk anchor and replacement text; full of backticks / quotes, via atfile)
    # `resume --note` / `say --text` / `done --note` / `block --reason` / `ack --how` / `start --task`(bk-xxxxxxxx):
    # `resume --note` / `say --text` / `done --note` / `block --reason` / `ack --how` / `start --task`:
    # real commands quoted in backticks here were executed by the shell; the loose tier ("looks like a command: allow") misses them.
    "autodev-dispatch", "expert-dispatch", "autodevdispatch",
    "prd-change-ack", "prdack",           #`mismatch --basis @f` (team-visible basis text)
    # `python3 -m teamrules.planctx skeleton|check --plan @f` (a pod's plan text).
    # `dev-review` itself takes no body: it is listed because the parity lock works per **package** (`bin/dev-review` runs
    # `-m teamrules.reviewctx`, and teamrules has planctx using atfile). The only cost is blocking backticks in dev-review
    # commands too: it has no body argument, so a backtick there can only be command substitution, never legitimate.
    "teamrules", "dev-review",
})

#: Names counted as "python interpreter" in command position (`-m <module>` is taken from after it).
_PY_RE = __import__("re").compile(r"^python(?:\d+(?:\.\d+)?)?$")


def prose_sinks_invoked(cmd: str) -> frozenset:
    """-> body-taking tools appearing in **command position** of this command (empty = none => no strict mode). Never raises.

    ⛔ "Is it invoked" looks at **command position** only, not substrings: in `grep larkx x.md` / `echo "larkx dm"` that
        `larkx` isn't being invoked. Command position comes from the shared lexer `shelllex` (`segment` -> `strip_keywords` ->
        `strip_prefix`); ⛔ don't write another here: command position being taken by something else (leading redirects /
        reserved words / env assignments / wrappers ...) has bitten repeatedly, and `shelllex` has those fixed.
    Unparseable -> empty set = **no strict mode** (fail-open: fall back to not having this tier rather than lock people out).
    """
    try:
        try:
            from shelllex import segments, strip_keywords, strip_prefix
        except Exception:
            from .shelllex import segments, strip_keywords, strip_prefix
        segs = segments(cmd or "")
        if not segs:
            return frozenset()
        found = set()
        for seg in segs:
            s = strip_prefix(strip_keywords(seg))
            if not s:
                continue
            name = os.path.basename(s[0])
            if name in PROSE_SINKS:
                found.add(name)
            if not _PY_RE.match(name):
                continue
            for i in range(1, len(s)):                    #`python3 -m <module>` / `-m<module>`
                mod = ""
                if s[i] == "-m" and i + 1 < len(s):
                    mod = s[i + 1]
                elif s[i].startswith("-m") and len(s[i]) > 2 and not s[i].startswith("--"):
                    mod = s[i][2:]
                if mod:
                    top = mod.split(".")[0]
                    if top in PROSE_SINKS:
                        found.add(top)
                    break
        return frozenset(found)
    except Exception:
        return frozenset()


def _expandable_mask(cmd: str) -> List[bool]:
    """-> per character: "would the shell expand a backtick here". Inside single quotes / `\\`-escaped -> False.

    ★ Unlike `shelllex._unquoted_spans`, which **merges** single and double quotes into "quoted": here they must be separate,
        since backticks inside double quotes **still expand** (exactly the failure shape); merging would miss them all.
    """
    out: List[bool] = []
    sq = dq = False
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\\" and not sq and i + 1 < n:
            out.append(False); out.append(False); i += 2; continue     #neither of the two escaped characters expands
        if sq:
            out.append(False)
            if c == "'":
                sq = False
            i += 1; continue
        if c == "'" and not dq:
            sq = True; out.append(False); i += 1; continue
        if c == '"':
            dq = not dq
        out.append(True); i += 1
    return out


def _heredoc_mask(body: str) -> List[bool]:
    """In an unquoted heredoc body backticks **expand everywhere**: only `\\` escaping stops them.

    ⛔ Don't lazily reuse `_expandable_mask`: in a heredoc body `'` and `"` **are not quotes** (bash does no quote handling
        there). Scanning prose containing `don't` with it would mark every later backtick as "in single quotes"
        -> real cases silently missed while the output looks normal.
    """
    out: List[bool] = []
    i, n = 0, len(body)
    while i < n:
        if body[i] == "\\" and i + 1 < n:
            out.append(False); out.append(False); i += 2; continue
        out.append(True); i += 1
    return out


#: Where a hit is: the command itself (unquoted / in double quotes) or an unquoted heredoc body.
#: ⛔ A quoted heredoc body is **never** a hit (excluded whole): the message has to say so, see `explain`.
WHERE_COMMAND = "command"
WHERE_HEREDOC = "unquoted-heredoc"


def _collect(text: str, mask: List[bool], is_command, hits: List[dict], *,
             strict: bool = False, line0: int = 1, where: str = WHERE_COMMAND) -> None:
    """Find backtick pairs in `text` per `mask`; contents that don't look like a command go into `hits` (in place, ordered).

    `strict=True` (a body-taking tool is in the command) -> **everything** goes into hits, command-looking or not:
    in that tier "looks like a command" is exactly what a **quoted command** looks like, so allowing it misses by design.
    Each entry `{"text", "line", "where"}`: `line` = line of the opening backtick in the **original command** (`line0` = line
    of `text`'s first line; if `text` had bodies stripped it must be with `keep_lines=True`, else line numbers shift).
    """
    open_at = -1
    for i, ch in enumerate(text):
        if ch != "`" or not mask[i]:
            continue
        if open_at < 0:
            open_at = i
        else:
            body = text[open_at + 1:i]
            if strict or not _looks_like_command(body, is_command):
                hits.append({"text": body, "line": line0 + text.count("\n", 0, open_at),
                             "where": where})
            open_at = -1


def _looks_like_command(body: str, is_command: Optional[Callable[[str], bool]] = None) -> bool:
    """Is the **first token** of the backtick content a real command (can't tell = "yes" = allow, fail-open)."""
    body = (body or "").strip()
    if not body:
        return False                       #empty backticks: not a command, probably a typo
    tok = body.split()[0]
    tok = tok.strip("(){};|&")
    if not tok or tok.startswith("$"):
        return True                        #dynamic command name -> can't tell -> allow
    if tok in _BUILTINS:
        return True
    if is_command is not None:
        return bool(is_command(tok))
    if "/" in tok:                         #explicit path: counts only if executable
        return os.access(os.path.expanduser(tok), os.X_OK)
    return shutil.which(tok) is not None


def _regions(cmd: str) -> list:
    """Heredoc regions this gate accepts, from the **current shell** view (`shelllex.heredoc_regions(current_shell=True)`).

    ★ Why not the default view: the default asks "is the body data for **all** downstream gates" and refuses when unclear;
        this gate only asks "will the **current shell** substitute inside the body". The answers differ for two shapes, where
        the default view leaks a whole quoted heredoc body back into the command -> false block:
            · `git commit -m "$(cat <<'EOF'` / `gh pr create --body "$(cat <<'EOF'` (way ② of the deny message);
            · an unterminated delimiter (`EOF ` / indented `  EOF`).
    """
    try:
        from shelllex import heredoc_regions
    except Exception:
        from .shelllex import heredoc_regions
    return heredoc_regions(cmd, current_shell=True)


def suspicious_backtick_sites(cmd: str,
                              is_command: Optional[Callable[[str], bool]] = None) -> List[dict]:
    """-> **prose backticks** the shell would eat, each `{"text", "line", "where"}` (empty = fine). Never raises.

    `where` ∈ `WHERE_COMMAND` / `WHERE_HEREDOC`; `line` is the line in the original command (from 1).
    `is_command` can be injected (unit tests); default looks up PATH.
    """
    if not cmd or "`" not in cmd:
        return []
    try:
        try:
            from shelllex import strip_regions
        except Exception:
            from .shelllex import strip_regions
        regs = _regions(cmd)
        scan = strip_regions(cmd, regs, keep_lines=True)
        # the body of an unquoted heredoc is **stripped but still substituted by the shell** -> scan separately with heredoc rules.
        bodies = [(r["start"], cmd[r["start"]:r["end"]]) for r in regs if r["expands"]]
    except Exception:
        scan, bodies = cmd, []                       #can't strip: scan the whole string (errs toward false hits, never silent misses;
        #the body is still in scan then, don't scan it again and report twice)
    strict = bool(prose_sinks_invoked(cmd))
    hits: List[dict] = []
    if "`" in scan:
        _collect(scan, _expandable_mask(scan), is_command, hits, strict=strict)
    for start, body in bodies:
        if "`" in body:
            _collect(body, _heredoc_mask(body), is_command, hits, strict=strict,
                     line0=cmd.count("\n", 0, start) + 1, where=WHERE_HEREDOC)
    hits.sort(key=lambda h: h["line"])               #the message reads by line number; order within a line kept (stable sort)
    return hits


def suspicious_backticks(cmd: str,
                         is_command: Optional[Callable[[str], bool]] = None) -> List[str]:
    """-> list of **prose backtick** contents the shell would eat (empty = fine). Never raises.

    = `suspicious_backtick_sites`, contents only (use that one for line / position).
    """
    return [h["text"] for h in suspicious_backtick_sites(cmd, is_command)]


def has_quoted_heredoc(cmd: str) -> bool:
    """Does the command contain a quoted heredoc body **this gate excluded whole** (lets `explain` decide whether to say so). Never raises."""
    try:
        return any(not r["expands"] for r in _regions(cmd or ""))
    except Exception:
        return False


def unpaired_backticks(text: str) -> bool:
    """-> in text that **already reached the tool**, are backticks **unpaired** (odd count).

    ★ Don't confuse with `suspicious_backticks` (different reach, both needed):
        · `suspicious_backticks` judges the **command** (**before** the Bash call), the real defence: the words are still there.
        · this judges the **received field value** (**after**). What was eaten is gone and unrecoverable,
            **but** "only one of a pair was eaten" leaves an observable **odd count**: that is all this catches, not a whole
            pair being eaten. So it is only an **advisory warning**, never a hard gate.
    Honest limit: a body legitimately holding one backtick (rare) warns once: one line of hint, acceptable.
    """
    return bool(text) and text.count("`") % 2 == 1


def prose_warnings(sections: dict) -> List[str]:
    """For capture: check each section for signs of shell corruption; returns plain warnings (empty = nothing seen).

    **The real fix is `@file`** (see `lib/atfile.py`): this only **speaks up** when something was already eaten,
    don't treat it as a defence.
    """
    out: List[str] = []
    for name, val in sorted((sections or {}).items()):
        if unpaired_backticks(str(val or "")):
            out.append("section '%s' has an **unpaired backtick** (odd count): probably its other half and the content were"
                       " eaten by the shell as command substitution. Resend this section in single quotes or with `--%s @<file>`."
                       % (name, name.lower().replace(" ", "-")))
    return out


def _site_label(h) -> str:
    """One hit -> its snippet in the message. `h` is an entry (dict) of `suspicious_backtick_sites` or a legacy plain string."""
    if not isinstance(h, dict):
        return "`%s`" % str(h)[:60]
    where = "unquoted heredoc body" if h.get("where") == WHERE_HEREDOC else "command itself"
    return "line %s (%s) `%s`" % (h.get("line"), where, str(h.get("text", ""))[:60])


def explain(hits, sinks=(), quoted_heredoc: bool = False) -> str:
    """Block message for the agent (exact and actionable; no essays).

    `hits` = `suspicious_backtick_sites(cmd)` (with line + where; the hook uses this) or a legacy list of content strings.
    `sinks` = result of `prose_sinks_invoked(cmd)`. **When non-empty it must be said**: that tier blocks content that
    "looks like a real command"; unexplained, the agent just thinks the gate is broken (it does allow the same content
    when no body-taking tool is in the command). ⛔ Callers must not omit it: omitted = blocked without saying why.
    `quoted_heredoc` = `has_quoted_heredoc(cmd)`. When true it **must** say "quoted heredoc bodies were excluded whole":
    in real commands with a quoted heredoc plus backticks, the hits are all **outside** the body (e.g. a double-quoted
    line after it); listing contents without location makes a session think the gate misblocked the heredoc
    and file it as a bug.
    """
    shown = ", ".join(_site_label(h) for h in hits[:6])
    more = "" if len(hits) <= 6 else " (%d more)" % (len(hits) - 6)
    if quoted_heredoc:
        more += ("\n   (bodies of heredocs with a quoted delimiter (`<<'EOF'` / `<<\"EOF\"` / `<<\\EOF`) are **excluded whole**,"
                 " none of the above is inside one;\n    likely backticks in a double-quoted line after the heredoc: find them by line number)")
    why = ""
    if sinks:
        why = (
            "\n★ This command calls **%s**, which takes the body **as argv**, and the shell replaces the backtick text\n"
            "   before the tool gets it (the tool cannot notice, rc is still 0). So for these tools **every expandable\n"
            "   backtick is blocked**, even if it looks like a real command: a command quoted in prose **is** one.\n"
            "   E.g. quoting <backtick>git add -- X && git commit -m …<backtick> in a body would really run that git add,\n"
            "   and the passage would vanish from what gets stored.\n"
            "   ⇒ **Send long bodies to these tools as `@<file>`** (all support it; Write to the scratchpad, pass the path).\n"
            % "/".join(sorted(sinks)))
    # ★ don't forget to substitute the hits into the template (an unformatted %s%s once hid them, while an assertion
    #   stayed green because the fix example held the same name: a false green from assertion and target sharing a source).
    return (
        "⛔ The shell will **run the backticks in this command as command substitution** and eat the text inside:\n"
        "   " + shown + more + "\n"
        + why +
        "\n"
        "Seen for real: the body of a findings capture lost a whole load-bearing detail and **was stored without an error**;\n"
        "a delivery report DM lost 6 identifiers and had to be resent. **The tool cannot see this**: the text is gone first.\n"
        "\n"
        "Fixes (pick one):\n"
        "  · Wrap long bodies in **single quotes**: --summary '… <backtick>identifier<backtick> …' (literal inside single quotes)\n"
        "  · Writing a file by heredoc → **single-quote the delimiter**: `cat > f.md <<'EOF'` (a quoted heredoc gets no\n"
        "    substitution at all). ⚠ An unquoted `<<EOF` **still runs** backticks in the body:\n"
        "    <backtick>echo SUBSTITUTED<backtick> lands on disk as `see SUBSTITUTED here`. Add the two quotes.\n"
        "  · Or write a file and pass it: Write to the scratchpad, then --markdown @file / --fields @file\n"
        "  · Really want substitution → use $(...), not backticks\n"
        "  · Need a literal backtick in the text → write \\`\n"
    )
