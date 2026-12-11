#!/usr/bin/env python3
# PreToolUse hard gate: before editing a **non-doc** file under android_checkin, this session must have Read two docs:
#   1) android_checkin/AGENT.md        -- feature index for agents (what exists, where the details are)
#   2) android_checkin/REVIEW_GUIDE.md -- coding rules (how to write, which docs to update afterwards)
# Missing either -> Write/Edit/MultiEdit/NotebookEdit -> exit 2 (stderr says which doc is missing).
#
# Why a code gate: a "must read" line in docs does not stop an agent from retrying from stale memory; enforcing it
# at the tool layer means no edits without reading the index and rules, which prevents repeat mistakes and token burn.
#
# Contract (Claude Code PreToolUse): stdin JSON {tool_name, tool_input:{file_path}, transcript_path}.
#   allow = exit 0; block = exit 2 + stderr (fed back to the agent as the reason).
# Design:
#   - Enforced only when the target file is inside ROOT and is code/config (not a doc).
#   - **Doc files are exempt** (basename AGENT.md / REVIEW_GUIDE.md, or under docs/) so docs can always be updated.
#   - "Read" = the session transcript contains a Read of that doc (or a Bash command containing its path).
#   - A doc that does not exist is not required.
#   - Fail open: no transcript / any exception -> allow; the hook itself must never lock the agent out.
import json
import os
import sys

# Resolve relative to this file (no hard-coded machine path): .../android_checkin/auto_checkin/.claude/hooks/ -> android_checkin
ROOT = os.environ.get("ANDROID_DOCS_ROOT") or os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
DOCS = [
    ("AGENT.md (feature index)", os.path.join(ROOT, "AGENT.md")),
    ("REVIEW_GUIDE.md (coding rules)", os.path.join(ROOT, "REVIEW_GUIDE.md")),
]


def allow():
    sys.exit(0)


def deny(msg: str):
    sys.stderr.write(msg)
    sys.exit(2)


def is_doc(fp: str) -> bool:
    """Doc files are exempt from the gate (must always be writable)."""
    try:
        rp = os.path.realpath(fp)
    except Exception:
        rp = fp
    base = os.path.basename(fp)
    return base in ("AGENT.md", "REVIEW_GUIDE.md") or (os.sep + "docs" + os.sep) in rp


def read_docs_in_transcript(tp: str) -> set:
    """Return the realpaths of docs this session has read (via the Read tool, or a Bash command containing the path)."""
    seen = set()
    want = {os.path.realpath(p) for _, p in DOCS if os.path.isfile(p)}
    try:
        with open(tp, encoding="utf-8", errors="replace") as f:
            for line in f:
                if "AGENT.md" not in line and "REVIEW_GUIDE.md" not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                content = (obj.get("message") or {}).get("content")
                if not isinstance(content, list):
                    continue
                for b in content:
                    if not isinstance(b, dict) or b.get("type") != "tool_use":
                        continue
                    inp = b.get("input") or {}
                    if b.get("name") == "Read":
                        try:
                            rp = os.path.realpath(str(inp.get("file_path", "")))
                        except Exception:
                            rp = ""
                        if rp in want:
                            seen.add(rp)
                    elif b.get("name") == "Bash":
                        cmd = str(inp.get("command", ""))
                        for _, p in DOCS:
                            if p in cmd or os.path.realpath(p) in cmd:
                                seen.add(os.path.realpath(p))
    except Exception:
        return None  # parse error -> caller fails open
    return seen


def main():
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except Exception:
        allow()

    if (data.get("tool_name") or "") not in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        allow()

    fp = (data.get("tool_input") or {}).get("file_path") or ""
    try:
        in_root = bool(fp) and os.path.realpath(fp).startswith(os.path.realpath(ROOT) + os.sep)
    except Exception:
        in_root = False
    if not in_root:
        allow()
    if is_doc(fp):
        allow()  # writing docs is always allowed

    required = [(label, os.path.realpath(p)) for label, p in DOCS if os.path.isfile(p)]
    if not required:
        allow()  # neither doc exists -> not enforced

    tp = data.get("transcript_path") or ""
    if not tp or not os.path.isfile(tp):
        allow()  # fail open
    seen = read_docs_in_transcript(tp)
    if seen is None:
        allow()  # parse error -> fail open

    missing = [label for label, rp in required if rp not in seen]
    if not missing:
        allow()

    deny(
        "⛔ Read the docs before writing code (missing: " + ", ".join(missing) + ")\n"
        f"You are editing {fp} (code/config under android_checkin). This session has not read:\n"
        "  1) android_checkin/AGENT.md -- feature index; read it first to know which sub-doc to read\n"
        "  2) android_checkin/REVIEW_GUIDE.md -- coding rules + which docs to update afterwards\n"
        "Read the missing doc(s) with the Read tool, then edit. For a specific sub-project also read its AGENT.md."
    )


if __name__ == "__main__":
    main()
