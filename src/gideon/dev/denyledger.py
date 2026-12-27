# -*- coding: utf-8 -*-
"""Gate deny ledger: every Gideon hook block is recorded (session, gate, target); repeated blocks by the same gate in the same session escalate.

- From the STOP_AT-th block: append "stop and think / report" to the block message — do not retry with a different phrasing; bypassing only gets blocked again.
- At the FILE_AT-th block: automatically `backlog add` a gap item (false positive, or the right path is unclear), once per (session, gate).
- Ledger `.rules-gate/deny-ledger/<session>.jsonl` (worktree-local, not committed); unrecognized session id -> record only, no escalation.
- Recording / filing failures never change the block verdict (fail-open, the original block stands); errors go to `.rules-gate/errors.log`.

Wired in exactly one place: `hooks.main` collects each event's result (rc=2 or Stop decision=block) and passes it to
`on_deny`, so every hook of all three CLIs (Claude / Codex / Qwen) and any future gate is recorded automatically. Docs `docs/design/deny-ledger.md`.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

STOP_AT = 3
FILE_AT = 5
LEDGER_DIR = ".rules-gate/deny-ledger"
_SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_TARGET_MAX = 160
_LINE_BREAKS = ("\x85", "\u2028", "\u2029")
FULL_MAX = 2000                    # full-command cap for replay (the 160-char cut left most blocks impossible to replay)

#: Gate identification: fixed fragment of the block message -> gate id (matched in order, specific before broad). The
#: message constants live in each gate module; tests/test_denyledger.py uses the real messages to lock "every gate is recognized, none falls to other".
GATES: tuple[tuple[str, str, str], ...] = (
    ("Gideon main session only coordinates", "coord", "main-session coordination gate"),
    ("Gideon coordination gate:", "domain-coord", "domain coordination gate"),
    ("Gideon expert reading gate:", "expert-reading", "expert required-reading gate"),
    ("Gideon rules write gate", "rules-write", "rules write gate"),
    ("rules file or feature card is malformed", "rules-broken", "rules / feature card format"),
    ("shell discipline gate", "shell-gate", "shell discipline gate"),
    ("git stash is forbidden", "stash", "dead-command gate (git stash)"),
    ("--no-verify is forbidden", "dead-command", "dead-command gate"),
    ("git commit -n is forbidden", "dead-command", "dead-command gate"),
    ("force-push to main is forbidden", "dead-command", "dead-command gate"),
    ("background work gate: headless sessions may not", "bg-agent", "background work gate (background Agent)"),
    ("background work gate: headless session still has", "bg-stop", "background work gate (ending the turn)"),
    ("ego wrap-up gate:", "ego-stop", "ego TaskSpace wrap-up gate"),        # = egogate.GATE_TAG
    ("config validation failed", "config-check", "config validation"),
    ("config 校验失败", "config-check", "config validation"),     # legacy marker still printed by codexgate.py
)
OTHER = "other"


def classify(message: str) -> tuple[str, str]:
    """Block message -> (gate id, label); unrecognized -> other. Look at the first line only first (gate names lead the
    message; later text may contain space names / commands that happen to mention another gate), then the full text."""
    for text in ((message or "").split("\n", 1)[0], message or ""):
        for needle, gid, label in GATES:
            if needle in text:
                return gid, label
    return OTHER, "unrecognized gate"


def target_of(data: dict, cwd_rel: Callable[[str], str | None] | None = None, *, limit: int = _TARGET_MAX) -> str:
    """Target of the block from the hook input: file path / command / Agent description / ending the turn. limit: command cut length (FULL_MAX for replay)."""
    ti = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    for k in ("file_path", "notebook_path", "absolute_path"):
        if ti.get(k):
            p = str(ti[k])
            return (cwd_rel(p) if cwd_rel else None) or p
    c = ti.get("command")
    if c:
        from .mainsession import redact
        s = " ".join(map(str, c)) if isinstance(c, list) else str(c)
        s = redact(s, limit=len(s) + 1)    # redact before cutting: a cut between a password and @ / before a private key END would leak
        if limit > _TARGET_MAX:        # replay: keep newlines / whitespace as is, only cut length
            return s if len(s) <= limit else s[:limit] + "…"
        s = " ".join(s.split())
        return s if len(s) <= limit else s[:limit] + "…"
    if ti.get("description") or ti.get("prompt"):
        return "agent: " + str(ti.get("description") or ti.get("prompt"))[:_TARGET_MAX]
    if data.get("hook_event_name") == "Stop" or "stop_hook_active" in data:
        return "(end of turn)"
    return str(data.get("tool_name") or "?")


def _ledger_file(root: Path, session: str) -> Path:
    name = session if _SID_RE.match(session or "") else "_nosession"
    return root / LEDGER_DIR / f"{name}.jsonl"


def entries(root: Path, session: str) -> list[dict]:
    f = _ledger_file(root, session)
    if not f.is_file():
        return []
    out = []
    for line in f.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue                       # half line (concurrent write) skipped, so a damaged ledger never takes the hook down
    return out


def _append(root: Path, session: str, rec: dict) -> None:
    f = _ledger_file(root, session)
    f.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(rec, ensure_ascii=False)
    for ch in _LINE_BREAKS:          # line breaks splitlines() knows (the ones json doesn't escape): written raw they would split a line on read
        line = line.replace(ch, f"\\u{ord(ch):04x}")
    with f.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


#: filer(title, acceptance, notes) -> backlog id; injection point (fake in tests, default_filer in hooks).
Filer = Callable[[str, list[str], str], str]


def default_filer(root: Path) -> Filer:
    def file(title: str, acceptance: list[str], notes: str) -> str:
        from ..coord import filing
        from . import backlog as B
        bl = B.Backlog(root)
        m = re.search(r"gate ([\w.\-]+),", notes)     # one open item per gate's gap (unrecognized gates are not merged this way)
        it = filing.file(bl, title, kind="bug", priority="P2", expert="gideon-dev", acceptance=acceptance, notes=notes,
                         source=f"gate {m[1]}," if m and m[1] != OTHER else "")
        return it.id + ("" if it.created else " (already filed; note added)") + (f" ({bl.notice})" if bl.notice else "")
    return file


def stop_text(label: str, n: int) -> str:
    return "\n".join([
        f"⚠ Gideon gate deny ledger: this session has been blocked by the \"{label}\" {n} times. Stop — do not retry with a different phrasing; bypassing only gets blocked again.",
        "  1. Re-read the block message above and the card it points to; understand why the gate blocks and what the right path is, then follow it;",
        "  2. Right path doesn't work / you believe the gate is wrong -> stop and report: dispatched sessions run `bin/gideon-dev backlog block <item> --text '…'`"
        " then relay block; interactive sessions tell the owner directly.",
        f"  (on the {FILE_AT}th block by the same gate a gap item is filed automatically; ledger {LEDGER_DIR}/, docs docs/design/deny-ledger.md)",
    ])


def on_deny(root: Path, session: str, event: str, message: str, target: str, *,
            filer: Filer | None = None, now: str | None = None, full: str = "", cwd: str = "",
            cmd: bool | None = None) -> str:
    """Record one block; return escalation text to append to the block message (empty below STOP_AT).
    full: the whole command (redacted, <= FULL_MAX, longer ones cut with "…"), recorded only if it differs from target; cwd: directory the hook judged;
    cmd: whether the target is a command — `bin/gideon-dev gate replay` re-judges with these. target / full are redacted first
    (`mainsession.redact`: secret-shaped values become ***), since the ledger is synced to the NAS by logship."""
    from .mainsession import redact
    gid, label = classify(message)
    at = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    first = (message.strip().splitlines() or [""])[0][:_TARGET_MAX]
    target = redact(target, limit=_TARGET_MAX + 1)
    rec = {"type": "deny", "at": at, "session": session, "event": event, "gate": gid, "target": target, "message": first}
    full = redact(full, limit=len(full) + 1) if full else ""     # caller's full command: redact before cutting, so redaction can't eat the "…"
    if len(full) > FULL_MAX:
        full = full[:FULL_MAX] + "…"
    if full and full != target:
        rec["full"] = full
    if cwd:
        rec["cwd"] = str(cwd)[:_TARGET_MAX]
    if cmd is not None:
        rec["cmd"] = bool(cmd)
    _append(root, session, rec)
    if not _SID_RE.match(session or ""):
        return ""                          # unrecognized session: different sessions would be counted together, so record only, no escalation
    recs = [r for r in entries(root, session) if r.get("gate") == gid]
    n = sum(1 for r in recs if r.get("type") == "deny")
    if n < STOP_AT:
        return ""
    out = stop_text(label, n)
    if n >= FILE_AT and not any(r.get("type") == "filed" for r in recs):
        targets = [r.get("target", "") for r in recs if r.get("type") == "deny"][-FILE_AT:]
        title = f"Gate gap: one session blocked by the \"{label}\" {n} times in a row ({session[:8]})"
        acc = ["Determine whether the gate is wrong (fix the rule + regression test) or the right path is unclear (fix the block message / card)",
               "The blocked session can get through via the right path; locked by tests"]
        notes = (f"Filed automatically by the gate deny ledger. Session {session}, gate {gid}, event {event}. "
                 f"Recently blocked targets: {' | '.join(targets)}. First line of message: {first}")
        try:
            bid = (filer or default_filer(root))(title, acc, notes)
        except Exception as e:  # noqa: BLE001 — failing to file never changes the block; retried on the next block
            out += f"\n  ⚠ Auto-filing the gap item failed ({type(e).__name__}: {e}); run bin/gideon-dev backlog add manually."
        else:
            _append(root, session, {"type": "filed", "at": at, "session": session, "gate": gid, "backlog": bid})
            out += f"\n  Gap item filed automatically: {bid}: {title}."
    return out
