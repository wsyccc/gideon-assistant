"""ego TaskSpace wrap-up gate: before the session ends, Mac ego lite TaskSpaces opened / claimed by **this session**
must be task.finish-ed.

The Stop hook (the stop event in `hooks.py`) calls `decide_stop(payload)`:
1. Read this session's transcript (payload `transcript_path`, plus `subagents/*.jsonl` in the same-named dir) and find
   spaces opened / claimed by `ego-browser nodejs` scripts that actually ran (`session_claims`, pure rule `fold_claims`);
   none -> pass without even listing ego.
2. Only then list `listTaskSpaces()` locally and block only spaces **attributable to this session** that still have
   `ownership == "agent"`, naming the finish command.

Why: other agents use ego too (sibling harness / work sessions); the old rule "block if any agent space exists on this
machine" blamed their spaces on the Gideon main session and blocked it repeatedly. Spaces of other sessions are never
blocked or closed; this gate never finishes any space itself.
Claim rules (aligned with a sibling harness's literal-based `egospaces.model`, plus "read-only viewing does not count";
when unsure, under-attribute rather than mis-attribute):
- `taskSpace("name")` / `claimTaskSpace(…)` / `takeOverTaskSpace(…)` = open / claim; arguments recognized as literals or `const X = literal`.
- `taskSpace(id)` = resume: counts only for ids this session claimed; peeking at someone else's space is not a claim (same
  for id-like variables such as `entry.id` / `SPACE_ID`); claim / takeOver calls sitting next to `taskSpace(same id)` in
  a skill template are untaken branches and also count as viewing.
- A script with an open / claim call -> the `taskSpaceId` / `spaceId` it prints belongs to this session (not when it
  viewed others by id or connected to more than one instance).
- Spaces this session finished are removed from claims; a name paired with an id is pinned to that id (someone else
  reopening the same name / ego reusing ids after restart does not count).
- Not counted: `--ego-server-name=<name>` named instances, runs via `ssh` on another machine, text shown inside another
  command's heredoc, commands blocked by hooks / permissions that never ran.
ego-browser not installed / transcript unreadable / listing fails -> pass (cannot prove it, so do not lock anyone out).
`stop_hook_active` grants no exemption. Docs: `docs/design/headless-gate.md` ("ego TaskSpace wrap-up").
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, NamedTuple

LIST_JS = "console.log(JSON.stringify(await listTaskSpaces()))"
TIMEOUT_S = 20
AGENT = "agent"
#: Fixed prefix of the block message; `denyledger.GATES` identifies this gate by it (change both together; locked by `tests/test_denyledger.py`).
GATE_TAG = "ego wrap-up gate: "
#: Max bytes read from a referenced script file (read at Stop; never slurp large files).
MAX_SCRIPT_BYTES = 256 * 1024
#: Script mtime later than the command result by this many seconds = "modified after it ran".
MTIME_SLACK_S = 2

#: `ego-browser` (optionally with a path) in command position followed by `nodejs`; optional `--ego-server-name=<name>` in between (group 1). Same as the sibling harness `_EGO_CMD_RE`.
_EGO_CMD_RE = re.compile(r"(?:^|[\s;&|(`/])ego-browser\s+(?:--ego-server-name=(\S*)\s+)?nodejs\b")
_STR = r"\"((?:[^\"\\\n]|\\.)*)\"|'((?:[^'\\\n]|\\.)*)'|`([^`$\\\n]*)`"
_IDENT = r"[A-Za-z_$][\w$]*"
#: Claim call: function name + argument (string literal / integer / single identifier / paren-free expression / other).
_CALL_RE = re.compile(r"\b(taskSpace|claimTaskSpace|takeOverTaskSpace)\s*\(\s*"
                      r"(?:" + _STR + r"|(\d+)\s*\)|(" + _IDENT + r")\s*\)|([^\s\"'\\(][^()\n]{0,200}?)\s*\)|([^\s\"'\\]))")
#: `ssh` (optionally with a path) as a word: an `ego-browser` after it runs on another machine (attributing its ids locally would collide).
_SSH_RE = re.compile(r"(?:^|[\s;&|(/])ssh\s")
#: heredoc start `<<EOF` / `<<-'EOF'` / `<< "EOF"` (group 1 is `-`, group 3 is the delimiter).
_HEREDOC_RE = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][\w-]*)\2")
#: Simple binding `const|let|var X = integer / string / null` (skill template `const SPACE_ID = 7;`).
_BIND_RE = re.compile(r"\b(?:const|let|var)\s+(" + _IDENT + r")\s*=\s*(?:(\d+)|" + _STR + r"|(null|undefined))\s*[;\n,]")
#: Space ids printed in output (skill docs `taskSpaceId: task.spaceId`, finish receipt `"spaceId":N`).
_OUT_ID_RE = re.compile(r"\b(?:taskSpaceId|spaceId|space_id)\b[\"']?\s*[:=]\s*(\d+)")
#: finish receipt `{"spaceId":N,"closedSpace":…}` (ego's own receipt): printing it means N is already finished.
_RECEIPT_RE = re.compile(r"\bspaceId\b[\"']?\s*:\s*(\d+)\s*,\s*[\"']?closedSpace\b")
_FINISH_RE = re.compile(r"\.finish\s*\(")
_FILE_REDIRECT_RE = re.compile(r"<\s*(['\"]?)(/[^\s'\";|&<>]+\.m?js)\1")
_FILE_IMPORT_RE = re.compile(r"import\(\s*['\"]file://(/[^'\"]+)['\"]\s*\)")
#: Bash results that ran but exited non-zero start with this; any other is_error (hook block / permission denied / tool_use_error) = never ran.
RAN_ERROR_PREFIX = "Exit code "


class Decision(NamedTuple):
    block: bool
    message: str


class Claims(NamedTuple):
    """Spaces claimed by this session. `id_names`: id -> name at claim time (ignored if ego reuses the id after restart
    and the name no longer matches); `pins`: name -> id from the latest claim (other spaces with the same name do not count)."""
    names: list[str]
    ids: list[int]
    id_names: dict[int, str]
    pins: dict[str, int]


class Invocation(NamedTuple):
    at: str               # ordering time: the result time when there is one (claims / finishes take effect when the run completes), else the start time
    command: str
    output: str
    script: str = ""      # content of the script referenced via `<` / `import('file://…')` (empty if unreadable / modified after the run)
    failed: bool = False  # ran but exited non-zero: finishes inside it do not count as wrapped up
    ran: bool = True      # has a result (interrupted with no result = False: finishes do not count, literal claims still do)


# ── list spaces (IO) ─────────────────────────────────────────────────────────────────────────────────

def find_cli() -> str | None:
    p = shutil.which("ego-browser")
    if p:
        return p
    alt = os.path.expanduser("~/.local/bin/ego-browser")
    return alt if os.access(alt, os.X_OK) else None


def parse_spaces(out: str) -> list[dict] | None:
    """The CLI prints update notices etc. first; take the last line that parses as a JSON array. Unreadable -> None."""
    for line in reversed((out or "").splitlines()):
        line = line.strip()
        if line.startswith("["):
            try:
                j = json.loads(line)
            except ValueError:
                continue
            if isinstance(j, list):
                return [x for x in j if isinstance(x, dict)]
    return None


def list_spaces(cli: str | None = None) -> list[dict] | None:
    cli = cli or find_cli()
    if not cli:
        return None
    try:
        r = subprocess.run([cli, "nodejs", "-e", LIST_JS], capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    # Measured (Mac ego lite 0.6.2.5): without a TTY, console.log output lands on stderr and stdout is empty -> parse both
    return parse_spaces((r.stdout or "") + "\n" + (r.stderr or "")) if r.returncode == 0 else None


# ── claim rules (pure functions) ─────────────────────────────────────────────────────────────────────

def _display_spans(text: str) -> list[tuple[int, int]]:
    """heredoc bodies of other commands (`cat > x <<'EOF'`, `git commit -m "$(cat <<'EOF'`…): an `ego-browser nodejs` inside is text, not execution.
    `ego-browser nodejs <<'EOF'`'s own heredoc is the script and does not count."""
    spans = []
    for m in _HEREDOC_RE.finditer(text):
        line_start = text.rfind("\n", 0, m.start()) + 1
        if _EGO_CMD_RE.search(text[line_start:m.start()]):
            continue
        body = text.find("\n", m.end())
        if body < 0:
            continue
        end = len(text)
        pos = body + 1
        while pos < len(text):
            nl = text.find("\n", pos)
            line = text[pos:] if nl < 0 else text[pos:nl]
            if (line.lstrip("\t") if m.group(1) else line) == m.group(3):
                end = pos
                break
            if nl < 0:
                break
            pos = nl + 1
        spans.append((body, end))
    return spans


def _occurrences(command: str) -> list[tuple[re.Match, str]]:
    """Each `ego-browser nodejs` in a command -> (match, kind): local (default local instance) / named / remote (ssh before it) / display (heredoc text)."""
    text = command or ""
    spans = _display_spans(text)
    out = []
    for m in _EGO_CMD_RE.finditer(text):
        if any(a <= m.start() < b for a, b in spans):
            kind = "display"
        elif _SSH_RE.search(text, 0, m.start() + 1):
            kind = "remote"
        else:
            kind = "named" if m.group(1) else "local"
        out.append((m, kind))
    return out


def default_pieces(command: str) -> list[str]:
    """The slice of the command for each `ego-browser nodejs` hitting the **default local instance** (up to the next one; the first includes the prefix).
    Named instances, anything after an `ssh` (remote, incl. `ssh h 'a; ego-browser …'`) and heredoc text of other commands are dropped — under-attribute rather than mis-attribute."""
    text = command or ""
    occ = _occurrences(text)
    out = []
    for k, (m, kind) in enumerate(occ):
        if kind != "local":
            continue
        start = 0 if k == 0 else m.start()
        end = occ[k + 1][0].start() if k + 1 < len(occ) else len(text)
        out.append(text[start:end])
    return out


def mixed_instances(command: str) -> bool:
    """Besides the default local instance this command also hits a named instance / remote: output is shared, so printed ids cannot be attributed (no guessing)."""
    kinds = {k for _m, k in _occurrences(command)}
    return "local" in kinds and bool(kinds & {"named", "remote"})


def script_files(text: str) -> list[str]:
    """ego script files referenced by the command (absolute paths; `<` redirect / `import('file://…')`), deduplicated in order."""
    found = [m.group(2) for m in _FILE_REDIRECT_RE.finditer(text or "")]
    found += [m.group(1) for m in _FILE_IMPORT_RE.finditer(text or "")]
    return list(dict.fromkeys(found))


def _unescape(s: str) -> str:
    return re.sub(r"\\(.)", r"\1", s).strip()


def _str_of(m: re.Match, base: int) -> str | None:
    for g in (base, base + 1, base + 2):
        if m.group(g) is not None:
            return _unescape(m.group(g))
    return None


def idlike(expr: str) -> bool:
    """Does the argument expression look like a space id (`entry.id` / `SPACE_ID` / `spaceId` / `ids[0]`)? Yes = touching a space by id, not opening a new one by name."""
    e = re.sub(r"(\[[^\]]*\])+$", "", re.sub(r"\s+", "", expr or ""))
    return bool(re.search(r"(?:^|[^A-Za-z0-9])(?:id|Id|ID)s?$", e) or re.search(r"[a-z0-9]Ids?$", e))


def _bindings(text: str) -> dict[str, object]:
    """`const X = 7` / `= "name"` / `= null` -> {X: 7 / "name" / None}; the same name bound to different values -> unresolvable (left out)."""
    out: dict[str, object] = {}
    bad: set[str] = set()
    for m in _BIND_RE.finditer(text or ""):
        name = m.group(1)
        v: object = int(m.group(2)) if m.group(2) is not None else _str_of(m, 3)
        if m.group(6) is not None:
            v = None
        if name in out and out[name] != v:
            bad.add(name)
        out[name] = v
    return {k: v for k, v in out.items() if k not in bad}


def script_calls(text: str) -> list[tuple[str, str, object]]:
    """Claim calls in a script -> [(function, kind, value)]; kind: name (value = name) / id (value = id) / idexpr (id-like variable, value unknown) /
    none (bound to null) / opaque (unresolvable, treated as opening a new one by name)."""
    binds = _bindings(text)
    out: list[tuple[str, str, object]] = []
    for m in _CALL_RE.finditer(text or ""):
        fn = m.group(1)
        s = _str_of(m, 2)
        expr = m.group(6) or m.group(7)
        if s is not None:
            out.append((fn, "name", s) if s else (fn, "none", None))     # empty string: not a claim (most likely a text fragment)
        elif m.group(5) is not None:
            out.append((fn, "id", int(m.group(5))))
        elif m.group(6) is not None and m.group(6) in binds:
            v = binds[m.group(6)]
            out.append((fn, "none", None) if v is None else (fn, "id", v) if isinstance(v, int)
                       else (fn, "name", v) if v else (fn, "opaque", None))
        elif expr is not None and idlike(expr):
            out.append((fn, "idexpr", None))
        else:
            out.append((fn, "opaque", None))
    return out


def ids_from_output(text: str) -> list[int]:
    return list(dict.fromkeys(int(m.group(1)) for m in _OUT_ID_RE.finditer(text or "")))


def _release(c: Claims, history: set[int], rid: set[int], rname: set[str]) -> None:
    """Spaces this session finished are removed from claims (later takeovers / same-name reopens by others no longer count). ids stay in history: resuming them again in this session still counts."""
    rname |= {c.id_names[i] for i in rid if i in c.id_names}
    rid |= {i for i, n in c.id_names.items() if n in rname}
    c.names[:] = [n for n in c.names if n not in rname]
    c.ids[:] = [i for i in c.ids if i not in rid]
    for n in rname:
        c.pins.pop(n, None)
    history |= rid


def fold_claims(invocations: Iterable[Invocation]) -> Claims:
    """Fold this session's ego scripts, in time order, into a claim set (rules in the module docstring)."""
    c = Claims([], [], {}, {})
    history: set[int] = set()          # ids this session claimed (incl. finished ones): touching them by id again = resuming its own
    for inv in sorted(invocations, key=lambda i: i.at):
        pieces = default_pieces(inv.command)
        if not pieces:
            continue
        # `-e "…taskSpace(\"x\")…"`: unescape shell escapes inside double quotes first; script file content is used as-is
        text = "\n".join(pieces).replace('\\"', '"') + "\n" + inv.script
        calls = script_calls(text)
        refs = {v for fn, kind, v in calls if kind == "id" and fn == "taskSpace"}
        ref_expr = any(fn == "taskSpace" and kind == "idexpr" for fn, kind, _v in calls)
        owning = False
        blind_peek = False                 # touched a space by an id whose value is unknown: printed ids are attributed to no one
        peeked: set[int] = set()
        touched: set[int] = set()
        script_names: list[str] = []
        for fn, kind, v in calls:
            if kind == "none":
                continue
            if kind == "idexpr":
                if fn == "taskSpace" or ref_expr:
                    blind_peek = True       # skill template has claim / takeOver(SPACE_ID) next to taskSpace(SPACE_ID): untaken branch
                else:
                    owning = True
                continue
            if kind == "id":
                n = int(v)
                touched.add(n)
                if n in c.ids:
                    continue
                if n in history:
                    c.ids.append(n)         # a space this session had before, resumed / reclaimed after finishing
                    continue
                if fn == "taskSpace" or n in refs:
                    peeked.add(n)           # touching by id a space this session never claimed = viewing only (incl. untaken claim branches in templates)
                    continue
                owning = True
                c.ids.append(n)
                history.add(n)
                continue
            owning = True
            if kind == "name":
                script_names.append(str(v))
                if v not in c.names:
                    c.names.append(str(v))
        mixed = mixed_instances(inv.command)
        new: list[int] = []
        if owning and not mixed and not blind_peek:
            new = [i for i in ids_from_output(inv.output) if i not in peeked and i not in c.ids]
            c.ids.extend(new)
            history.update(new)
        if len(set(script_names)) == 1:
            nm = script_names[0]
            if len(new) == 1:
                c.id_names[new[0]] = nm
                c.pins[nm] = new[0]
            else:
                c.pins.pop(nm, None)        # opened / resumed by name again without an id pairing: unpin
        rid = set() if mixed else {int(m.group(1)) for m in _RECEIPT_RE.finditer(inv.output or "")}
        rname: set[str] = set()
        targets, tnames = touched | set(new), set(script_names)
        if (_FINISH_RE.search(text) and inv.ran and not inv.failed and not blind_peek
                and len(targets) <= 1 and len(tnames) <= 1 and (targets or tnames)):
            rid |= targets                  # finish in a script that touched exactly one space and the command did not fail -> that space was finished
            rname |= tnames
        if rid or rname:
            _release(c, history, rid, rname)
    return c


def attributed(spaces: Iterable[dict], claims: Claims) -> list[dict]:
    """Listed spaces that certainly belong to this session: equal name (and, if the name is pinned, equal id); or equal id and (no recorded name or matching name)."""
    out = []
    for s in spaces:
        name = str(s.get("name") or "")
        try:
            sid = int(s.get("id"))
        except (TypeError, ValueError):
            sid = None
        if name and name in claims.names and claims.pins.get(name, sid) == sid:
            out.append(s)
        elif sid is not None and sid in claims.ids and claims.id_names.get(sid, name) == name:
            out.append(s)
    return out


def agent_spaces(spaces: list[dict]) -> list[dict]:
    return [s for s in spaces if s.get("ownership") == AGENT]


# ── read transcript (IO) ─────────────────────────────────────────────────────────────────────────────

def transcript_files(transcript_path: str) -> list[Path]:
    """Main transcript + its subagent transcripts (`<session id>/subagents/*.jsonl`, layout measured on Claude Code 2.1.x)."""
    p = Path(transcript_path)
    return [p] + sorted((p.parent / p.stem / "subagents").glob("*.jsonl"))


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return ""


def _epoch(ts: str) -> float | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def read_script(path: str, not_after: str = "") -> str:
    """Read a referenced script file: open non-blocking, then check it is a regular file via the handle (a named pipe
    could hang Stop); modified after the command result (`not_after`) -> not the version that ran, skip it."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return ""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ""
        t = _epoch(not_after) if not_after else None
        if t is not None and st.st_mtime > t + MTIME_SLACK_S:
            return ""
        return os.read(fd, MAX_SCRIPT_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""
    finally:
        os.close(fd)


def invocations_in(lines: Iterable[str], read: Callable[[str, str], str] = read_script) -> list[Invocation]:
    """Transcript JSONL lines -> ego scripts this session actually ran (Bash tool_use + its tool_result output).
    Only lines containing `ego-browser` and pending result lines are parsed (transcripts reach tens of MB). Hook-blocked / permission-denied (never ran) do not count."""
    pending: dict[str, tuple[str, str]] = {}
    done: dict[str, Invocation] = {}
    for line in lines:
        if "ego-browser" not in line and not any(k in line for k in pending):
            continue
        try:
            j = json.loads(line)
        except ValueError:
            continue
        content = ((j.get("message") or {}).get("content")) if isinstance(j, dict) else None
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and b.get("name") == "Bash":
                cmd = str((b.get("input") or {}).get("command") or "")
                tid = str(b.get("id") or "")
                if tid and tid not in done and default_pieces(cmd):
                    pending[tid] = (str(j.get("timestamp") or ""), cmd)
            elif b.get("type") == "tool_result" and str(b.get("tool_use_id") or "") in pending:
                tid = str(b.get("tool_use_id"))
                at, cmd = pending.pop(tid)
                out = _text_of(b.get("content"))
                err = bool(b.get("is_error"))
                if err and not out.lstrip().startswith(RAN_ERROR_PREFIX):
                    done[tid] = Invocation(at, "", "")      # never ran (hook / permission / tool error): placeholder, no further pairing
                    continue
                end = str(j.get("timestamp") or "") or at
                files = script_files("\n".join(default_pieces(cmd)))
                done[tid] = Invocation(end, cmd, out, "\n".join(read(f, end) for f in files), err)
    for tid, (at, cmd) in pending.items():   # no result (interrupted): literals in the command still count; finish does not count as wrapped up
        files = script_files("\n".join(default_pieces(cmd)))
        done[tid] = Invocation(at, cmd, "", "\n".join(read(f, "") for f in files), False, False)
    return [i for i in done.values() if i.command]


def session_claims(payload: dict, read: Callable[[str, str], str] = read_script) -> Claims | None:
    """Claims of this session (incl. subagents); no / unreadable transcript -> None (undecidable)."""
    tp = str((payload or {}).get("transcript_path") or "")
    if not tp or not os.path.isfile(tp):
        return None
    invs: list[Invocation] = []
    try:
        for f in transcript_files(tp):
            with open(f, encoding="utf-8", errors="replace") as fh:
                invs.extend(invocations_in(fh, read))
    except OSError:
        return None
    return fold_claims(invs)


# ── verdict and message ──────────────────────────────────────────────────────────────────────────────

def finish_command(space_id, created_by: str = AGENT) -> str:
    keep = "[]" if created_by == AGENT else '"all"'     # claimed user space: hand control back only, close no tabs
    return ("ego-browser nodejs -e 'const t = await taskSpace(" + json.dumps(space_id)
            + "); await t.finish({ keep: " + keep + " });'")


def block_message(mine: list[dict]) -> str:
    lines = [f"⛔ {GATE_TAG}ego TaskSpaces opened / claimed by this session are not wrapped up (task.finish them before the session ends, or tabs pile up and memory grows):"]
    for s in mine:
        lines.append(f"- id={s.get('id')} name={s.get('name') or '(unnamed)'}: "
                     f"{finish_command(s.get('id'), str(s.get('createdBy') or AGENT))}")
    lines.append("Finish them, then end (to leave a page open for the owner use finish({ keep: [\"p1\"] })). Only spaces claimed in this session's transcript are named; "
                 "spaces from other sessions / the sibling harness are not blocked by this gate — do not close them either.")
    return "\n".join(lines)


def decide_stop(payload: dict | None = None, lister: Callable[[], list[dict] | None] | None = None,
                claims_of: Callable[[dict], Claims | None] | None = None) -> Decision:
    if lister is None and not find_cli():          # ego-browser not installed (server / rusty): do not even read the transcript
        return Decision(False, "")
    claims = (claims_of or session_claims)(payload or {})
    if claims is None or not (claims.names or claims.ids):
        return Decision(False, "")
    spaces = (lister or list_spaces)()
    if not spaces:
        return Decision(False, "")
    mine = agent_spaces(attributed(spaces, claims))
    return Decision(True, block_message(mine)) if mine else Decision(False, "")
