# -*- coding: utf-8 -*-
"""PostToolUse / Stop logic for Codex hooks (wired via `.codex/hooks.json` → `hook codex-post` / `hook codex-stop`).

Verified on codex 0.172 (docs/design/codex-dev.md "Hooks"): hook input matches Claude — `session_id` / `cwd` / `tool_name`
(`Bash` / `apply_patch`) / `tool_input.command` / `tool_response` (raw output string for Bash); Stop carries `stop_hook_active`.

- `post`: **full-read receipts** (mirrors Claude's post-read): for an in-repo file named in the Bash command, if its **entire** body (trimmed,
  ≤ MAX_RECEIPT_BYTES) appears verbatim in this output → record a receipt keyed by the hash of the compared content. `cat F` counts; `sed -n 1,80p F` (partial), `cat -n` (line numbers)
  and truncated output do not (not seen in full = not read). apply_patch counts only when **applied** (result is Success): editing a feature card = read, editing `config/*.toml` triggers `gen` (same as Claude post-edit).
- `stop`: **dispatch wrap-up gate**: a dispatch session (`GIDEON_DISPATCH_SESSION`) is ending a round, relay has no done / blocked marker yet,
  and this is not the round continued by the Stop hook (`stop_hook_active`) → `{"decision":"block"}` to keep working or wrap up; pushed only once.
"""
from __future__ import annotations

import hashlib
import os
import shlex
from pathlib import Path

from .. import config as C
from . import relay as R

SHELL_TOOLS = ("Bash", "exec_command", "shell", "local_shell")
MAX_RECEIPT_BYTES = 20_000
STOP_REASON = (
    "[Gideon dispatch wrap-up gate] This round is ending but there is no wrap-up marker yet (relay done / block). "
    "If the backlog item is not finished, keep working; if it is, wrap up per the dispatch prompt first (commit and push, read back with `bin/gideon-dev landed HEAD`, then backlog done with the pushed commit id / evidence / knowledge), "
    "then run: {done_cmd}\nIf the owner must decide / you cannot fix it, run: {block_cmd}\n⛔ Do not stop with just a text reply."
)


def _response_text(resp) -> str:
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        return "\n".join(str(v) for k, v in resp.items() if isinstance(v, str))
    if isinstance(resp, list):
        return "\n".join(_response_text(x) for x in resp)
    return ""


def _words(cmd: str) -> list[str]:
    try:
        return shlex.split(cmd, comments=False)
    except ValueError:
        return cmd.split()


def read_receipts(cmd: str, output: str, cwd: str | None, root: Path | None = None) -> list[tuple[str, str]]:
    """Which in-repo files this shell command read in full → [(relative path, sha256 of the compared content)]. The receipt records
    that content's hash instead of re-reading disk (the file could be swapped between comparison and receipt, crediting an unseen version)."""
    root = Path(root or C.REPO_ROOT)
    base = Path(cwd) if cwd else root
    out: list[str] = []
    text = output.replace("\r\n", "\n")
    for w in _words(cmd):
        if not w or w.startswith("-") or len(w) > 400:
            continue
        p = Path(w) if Path(w).is_absolute() else base / w
        try:
            rel = str(p.resolve().relative_to(root.resolve()))
            if not p.is_file() or p.stat().st_size > MAX_RECEIPT_BYTES * 4:
                continue
            raw = p.read_bytes()
            body = raw.decode("utf-8").replace("\r\n", "\n").strip()
        except (ValueError, OSError, UnicodeDecodeError):
            continue
        if rel.startswith((".git/", ".venv", ".rules-gate")) or any(rel == r for r, _ in out):
            continue
        if body and len(body.encode("utf-8")) <= MAX_RECEIPT_BYTES and body in text:
            out.append((rel, hashlib.sha256(raw).hexdigest()))
    return out


def patch_applied(resp) -> bool:
    """Whether apply_patch actually wrote (codex 0.172: `Exit code: 0 … Success. Updated the following files:`)."""
    t = _response_text(resp)
    return "Success. Updated the following files" in t or t.lstrip().startswith("Exit code: 0")


def post(data: dict) -> int:
    from . import hooks as H
    from . import rules as RL
    session = str(data.get("session_id") or "")
    ti = data.get("tool_input") or {}
    cmd = H._cmd_text(ti)
    is_patch = str(data.get("tool_name") or "") == "apply_patch"
    files = RL.patch_files(cmd) if cmd and is_patch else []
    if is_patch and not patch_applied(data.get("tool_response")):
        return 0                                  # patch not applied (or patch text merely shown): no card edit, no gen
    if files:                                     # apply_patch actually wrote: same as Claude post-edit
        changed_cfg = False
        for f in files:
            H._mark_edited_card(session, f)
            rel = H._repo_rel(f)
            changed_cfg = changed_cfg or bool(rel and rel.startswith("config/") and rel.endswith(".toml"))
        if changed_cfg:
            from . import gen
            try:
                gen.generate()
            except C.ConfigError as e:
                import sys
                print(f"config validation failed, generated files were not updated:\n{e}", file=sys.stderr)   # marker parsed by denyledger (same as hooks.py); keep text
                return 2
        return 0
    if str(data.get("tool_name") or "") in SHELL_TOOLS and cmd and session:
        cwd = data.get("cwd") or (ti.get("workdir") if isinstance(ti, dict) else None)
        hits = read_receipts(cmd, _response_text(data.get("tool_response")), cwd)
        if hits:
            rec = RL.Receipts(C.REPO_ROOT, session)
            for rel, digest in hits:
                rec.mark(rel, digest)
    return 0


def stop(data: dict, env=None) -> dict | None:
    """Block → Stop hook output (`{"decision":"block","reason":…}`); allow → None."""
    env = os.environ if env is None else env
    if data.get("stop_hook_active"):
        return None                               # already pushed once: let it stop, relay keeps watching
    sid = str(env.get(R.DISPATCH_ENV) or "")
    if not sid or R.marker(R.session_dir(sid)):
        return None
    exe = Path(__file__).resolve().parents[3] / "bin" / "gideon-dev"
    done = f"{exe} relay done --session {sid} --note '<one-line summary>'"
    block = f"{exe} relay block --session {sid} --reason '<what the user needs to decide>'"
    return {"decision": "block", "reason": STOP_REASON.format(done_cmd=done, block_cmd=block)}
