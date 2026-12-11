# -*- coding: utf-8 -*-
"""Antigravity (agy) hook adapter (wired via .agents/hooks.json). All logic reuses hooks.py / bggate.py / egogate.py.

Differences from Claude / Codex / Qwen are protocol-level only:
- stdin input is camelCase JSON (`conversationId` / `toolCall.{name,args}` / `workspacePaths` / `fullyIdle`…)
  and contains no `agent_type`;
- Identity (`agyproc.inspect_agy_process`, real argv, see `agyproc.py`):
  · `--agent <X>` → `agent_type = X` (`agy --agent gideon-dev` may edit code dirs, domain experts go through domain gates, bare `agy` = main session);
  · `-p` / `--print` / `--prompt` (or `GIDEON_AGY_HEADLESS=1` set by a launcher), or undecidable argv → headless;
  · agy sessions never get mainsession privileges (subagent and main-session hook input are indistinguishable, see `mainsession.is_interactive_main`).
- PreToolUse receives every tool (`.agents/hooks.json` matcher `.*`): write / command tools share the same logic, `PASS_TOOLS` pass,
  everything else (tools agy adds later) is blocked until classified (fail-closed).
- stdout output is agy JSON (rc always 0):
  · SessionStart → `{"injectSteps": [{"systemMessage": {"systemMessage": ...}}]}`
  · PreToolUse   → `{"decision": "allow"}` or `{"decision": "deny", "reason": ...}`
  · PostToolUse  → `{}`
  · Stop         → `{}` or `{"decision": "continue", "reason": ...}`
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Mapping

from .. import config as C
from . import bggate as BG
from . import gen
from . import hooks as H
from .agyproc import AgyProc, inspect_agy_process

#: agy tool name → Gideon / Claude canonical tool name. -p and interactive runs were observed using run_command / write_file / edit_file / read_file;
#: write_to_file / replace_file_content / multi_replace_file_content / view_file are IDE-version names (not verified, still gated).
TOOL_MAP: dict[str, str] = {
    "run_command": "Bash",
    "write_file": "Write",
    "write_to_file": "Write",
    "edit_file": "Edit",
    "replace_file_content": "Edit",
    "multi_replace_file_content": "Edit",
    "read_file": "Read",
    "view_file": "Read",
    "invoke_subagent": "Agent",
    "define_subagent": "Agent",
}
#: Tools that run no local command and write no file: allowed. Source = the tool list agy 1.5.18 `-p` reports + tools actually used in 26 local
#: agy session transcripts: manage_task only seen with status / kill / list (never feeds input to background processes); call_mcp_tool skips Gideon hooks, as in Claude.
#: ⛔ Any tool not in TOOL_MAP, not here, and not starting with `PASS_PREFIXES` is blocked (verify whether a new tool runs commands / writes files before classifying it).
PASS_TOOLS = frozenset({
    "read_file", "view_file", "search_web", "send_message", "ask_question", "update_steps", "manage_task", "schedule",
    "list_resources", "read_resource", "call_mcp_tool", "invoke_subagent", "define_subagent",
})
PASS_PREFIXES = ("browser_",)

#: `manage_subagents` action classes (verified against the agy binary and real transcripts):
#: - read-only: Action=list (lists active subagents, no side effects);
#: - side effect: Action=kill (requires ConversationIds) / kill_all (terminates this session's subagents; writes no repo files / runs no commands);
#: - anything else / missing Action / kill without ConversationIds: fail-closed block (so new agy actions with execution power cannot slip through).
MANAGE_SUBAGENTS_TOOL = "manage_subagents"
MANAGE_SUBAGENTS_READ = frozenset({"list"})
MANAGE_SUBAGENTS_SIDE_EFFECT = frozenset({"kill", "kill_all"})


def _valid_conversation_ids(val: Any) -> bool:
    if isinstance(val, str):
        return bool(_unwrap_str(val).strip())
    if isinstance(val, list) and val:
        return all(isinstance(x, str) and bool(_unwrap_str(x).strip()) for x in val)
    return False


def classify_manage_subagents(args: Any) -> tuple[str, str]:
    """Classify `manage_subagents` args → `("read"|"side_effect"|"unknown", reason)`."""
    if not isinstance(args, Mapping):
        return "unknown", "args are not an object"
    raw_action = args.get("Action")
    if not isinstance(raw_action, str) or not raw_action.strip():
        return "unknown", "missing Action argument (only list / kill / kill_all are recognized)"
    action = _unwrap_str(raw_action).strip()
    if action in MANAGE_SUBAGENTS_READ:
        return "read", ""
    if action == "kill_all":
        return "side_effect", ""
    if action == "kill":
        if not _valid_conversation_ids(args.get("ConversationIds")):
            return "unknown", "Action=kill lacks valid ConversationIds"
        return "side_effect", ""
    return "unknown", f"unclassified Action={action!r} (only list / kill / kill_all are recognized)"


def _unwrap_str(val: Any) -> str:
    """Unwrap a path / command arg that is occasionally wrapped in an extra layer of JSON double quotes (a real path never both starts and ends with `"`); other values become str.
    ⛔ Only for paths and commands: file content / Target / Replacement stay verbatim (`'"gideon-ha"'` is a valid TOML fragment;
    unwrapping it would make regowner compute the post-edit content from the wrong text). Observed hook input values were never wrapped."""
    if isinstance(val, str) and len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        try:
            dec = json.loads(val)
            if isinstance(dec, str):
                return dec
        except ValueError:
            pass
    return str(val or "")


def _raw_str(val: Any) -> str:
    return val if isinstance(val, str) else str(val or "")


#: Target path keys of write tools (`Path` verified in -p mode; `TargetFile` of interactive tools `write_to_file` / `replace_file_content` not verified).
PATH_KEYS = ("Path", "TargetFile", "AbsolutePath", "file_path")
COMMAND_KEYS = ("CommandLine", "command")
#: Marker in the canonical tool_input: the raw args contain no known path / command key (did agy rename args?) → handle_pre blocks as unrecognized.
UNKNOWN_ARGS = "_agy_unknown_args"


def _first(src: Mapping[str, Any], keys: tuple[str, ...]) -> tuple[bool, Any]:
    for k in keys:
        if k in src:
            return True, src[k]
    return False, None


def resolve_cwd(payload: Mapping[str, Any]) -> str:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return cwd.strip()
    ws = payload.get("workspacePaths")
    if isinstance(ws, list):
        for item in ws:
            if isinstance(item, str) and item.strip():
                return item.strip()
    return ""


def map_tool_call(tool_call: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(tool_call, Mapping):
        return "", {}
    orig = str(tool_call.get("name") or "")
    args = tool_call.get("args")
    src = dict(args) if isinstance(args, Mapping) else {}
    name = TOOL_MAP.get(orig, orig)
    if name == "Bash":
        out = dict(src)
        has, cmd = _first(src, COMMAND_KEYS)
        out["command"] = _unwrap_str(cmd)
        if not has:
            out[UNKNOWN_ARGS] = True
        if isinstance(src.get("Cwd"), str) and src["Cwd"].strip():
            out["cwd"] = _unwrap_str(src["Cwd"]).strip()
        if src.get("IsDaemon"):
            out["run_in_background"] = True
        return name, out
    if name in ("Write", "Edit", "Read"):
        out = dict(src)
        has, path = _first(src, PATH_KEYS)
        out["file_path"] = _unwrap_str(path)
        if not has or not out["file_path"].strip():
            out[UNKNOWN_ARGS] = True
    if name == "Write":
        if "Content" in src:
            out["content"] = _raw_str(src["Content"])
        elif "CodeContent" in src:
            out["content"] = _raw_str(src["CodeContent"])
        return name, out
    if name == "Edit":
        if "Target" in src:
            out["old_string"] = _raw_str(src["Target"])
        elif "TargetContent" in src:
            out["old_string"] = _raw_str(src["TargetContent"])
        if "Replacement" in src:
            out["new_string"] = _raw_str(src["Replacement"])
        elif "ReplacementContent" in src:
            out["new_string"] = _raw_str(src["ReplacementContent"])
        return name, out
    if name == "Read":
        if any(src.get(k) not in (None, "", 0) for k in ("StartLine", "EndLine", "ByteOffset")):
            out["offset"] = 1
        return name, out
    if name == "Agent":
        out = dict(src)
        if "TypeName" in src:
            out["subagent_type"] = _unwrap_str(src["TypeName"])
        if "Prompt" in src:
            out["prompt"] = _unwrap_str(src["Prompt"])
        return name, out
    return name, src


def _abs_target(data: Mapping[str, Any], ti: Mapping[str, Any]) -> str:
    """Target of read / write tools: relative paths resolve against the workspace (`cwd`). `_repo_rel` resolves against the repo root, so with the
    workspace in a subdirectory it would pick a same-named file under the root (gates check the wrong path, receipts credit the wrong file). Shared by pre / post."""
    target = str(ti.get("file_path") or "")
    if target and not os.path.isabs(target) and data.get("cwd"):
        target = os.path.normpath(os.path.join(str(data["cwd"]), target))
    return target


def is_known_tool(name: str) -> bool:
    return bool(name) and (
        name in TOOL_MAP or name in PASS_TOOLS or name == MANAGE_SUBAGENTS_TOOL or name.startswith(PASS_PREFIXES)
    )


def unknown_tool_message(name: str) -> str:
    return (f"⛔ Gideon agy hook: `{name or '(empty)'}` is not a classified agy tool (write / command tools `TOOL_MAP`, allowed `PASS_TOOLS`)"
            " — unknown whether it runs commands or writes files, so it is blocked (fail-closed).\n"
            "Most likely a tool agy just added: report to the owner / have gideon-dev verify it and classify it in `src/gideon/dev/agyhooks.py`; ⛔ do not switch tools to get around it.")


def unknown_args_message(payload: Mapping[str, Any]) -> str:
    tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), Mapping) else {}
    args = tc.get("args") if isinstance(tc.get("args"), Mapping) else {}
    return (f"⛔ Gideon agy hook: unrecognized write target / command for `{tc.get('name')}` (arg keys {sorted(args)}, known path keys "
            f"{list(PATH_KEYS)}, command keys {list(COMMAND_KEYS)}) — undecidable, so not allowed (fail-closed).\n"
            "Most likely agy renamed its args: report to the owner / have gideon-dev add the mapping in `src/gideon/dev/agyhooks.py`; ⛔ do not switch tools to get around it.")


# ── agy transcript → ego claims (egogate only reads Claude JSONL; this translates agy's format into the same Invocation) ──────────
#: Verified on agy 1.5.18 (`transcriptPath` = brain/<session>/.system_generated/logs/transcript_full.jsonl): one step per line;
#: `PLANNER_RESPONSE` carries `tool_calls: [{name, args}]` (no call id), followed by one `GENERIC` result per call, in order;
#: blocked by hook / denied by permission = `status: ERROR` + `error` (command did not run); ran = `status: DONE`, content contains
#: "Command exited with code N." followed by "Command output:".
_EXIT_RE = re.compile(r"Command exited with code (-?\d+)\.")


def agy_invocations(lines, read: Callable[[str, str], str] | None = None) -> list:
    from . import egogate as EGO
    read = read or EGO.read_script
    queue: list[tuple[str, str]] = []                 # calls awaiting results: (start time, ego command; "" placeholder for non-ego calls)
    out: list = []

    def _inv(at: str, cmd: str, output: str = "", failed: bool = False, ran: bool = True):
        files = EGO.script_files("\n".join(EGO.default_pieces(cmd)))
        script = "\n".join(read(f, at if ran else "") for f in files)
        return EGO.Invocation(at, cmd, output, script, failed, ran)

    def _flush():
        for at, cmd in queue:                          # no result arrived (interrupted): literal claims still count, finish is not treated as done
            if cmd:
                out.append(_inv(at, cmd, ran=False))
        queue.clear()

    for line in lines:
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if not isinstance(j, dict):
            continue
        at = str(j.get("created_at") or "")
        calls = j.get("tool_calls")
        if isinstance(calls, list) and calls:
            _flush()
            for c in calls:
                cmd = ""
                if isinstance(c, Mapping) and c.get("name") == "run_command":
                    args = c.get("args") if isinstance(c.get("args"), Mapping) else {}
                    cmd = _unwrap_str(_first(args, COMMAND_KEYS)[1])
                    cmd = cmd if EGO.default_pieces(cmd) else ""
                queue.append((at, cmd))
            continue
        if j.get("type") != "GENERIC" or not queue:
            continue
        started, cmd = queue.pop(0)
        if not cmd or j.get("status") == "ERROR":     # not an ego command / blocked by hook or permission, did not run
            continue
        content = str(j.get("content") or "")
        m = _EXIT_RE.search(content)
        out.append(_inv(at or started, cmd, content, failed=bool(m and m.group(1) != "0")))
    _flush()
    return out


def agy_session_claims(payload: Mapping[str, Any]):
    """ego claims of an agy session (for `egogate.decide_stop(claims_of=…)`); no / unreadable transcript → None (undecidable).
    The transcript layout of agy subagents is unverified; only the main transcript is read."""
    from . import egogate as EGO
    tp = str((payload or {}).get("transcript_path") or "")
    if not tp or not os.path.isfile(tp):
        return None
    try:
        with open(tp, encoding="utf-8", errors="replace") as fh:
            return EGO.fold_claims(agy_invocations(fh))
    except OSError:
        return None


def normalize(
    payload: Mapping[str, Any],
    *,
    hook_event: str = "",
    proc: AgyProc | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Translate agy hook stdin JSON into the canonical dict hooks.py understands."""
    p = proc if proc is not None else inspect_agy_process(env=env)
    env = os.environ if env is None else env
    sid = str(payload.get("conversationId") or payload.get("session_id") or env.get("ANTIGRAVITY_CONVERSATION_ID") or "")
    out: dict[str, Any] = {
        "hook_event_name": hook_event or str(payload.get("hookEventName") or ""),
        "session_id": sid,
        "cwd": resolve_cwd(payload),
        "transcript_path": str(payload.get("transcriptPath") or ""),
        "_agy_native": True,
        "_agy_headless": p.headless,
    }
    if p.agent:
        out["agent_type"] = p.agent
    if "continuationActive" in payload:
        out["stop_hook_active"] = bool(payload.get("continuationActive"))
    if "fullyIdle" in payload:
        out["_agy_fully_idle"] = bool(payload.get("fullyIdle"))
    if "toolCall" in payload:
        tname, tinput = map_tool_call(payload.get("toolCall"))
        out["tool_name"] = tname
        out["tool_input"] = tinput
    return out


def handle_session_start(
    payload: Mapping[str, Any],
    *,
    proc: AgyProc | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    data = normalize(payload, hook_event="SessionStart", proc=proc, env=env)
    H.note_session_role(data)
    ctx = H.session_context(H._context_is_dev(data), who=H._context_dev_expert(data) or H.DEV_AGENT)
    return {"injectSteps": [{"systemMessage": {"systemMessage": ctx}}]}


def handle_pre(
    payload: Mapping[str, Any],
    *,
    proc: AgyProc | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    env = os.environ if env is None else env
    data = normalize(payload, hook_event="PreToolUse", proc=proc, env=env)
    H.note_session_role(data)
    session = str(data.get("session_id") or "")
    tname = str(data.get("tool_name") or "")
    ti = data.get("tool_input") or {}
    orig = str((payload.get("toolCall") or {}).get("name") or "") if isinstance(payload.get("toolCall"), Mapping) else ""
    if not is_known_tool(orig):
        return {"decision": "deny", "reason": unknown_tool_message(orig)}
    if orig == MANAGE_SUBAGENTS_TOOL:
        kind, why = classify_manage_subagents(ti)
        if kind == "unknown":
            return {
                "decision": "deny",
                "reason": (
                    f"⛔ Gideon agy hook: `manage_subagents` action unclassified or invalid args ({why}) — side effects undecidable, blocked (fail-closed).\n"
                    "Correct path: Action=list for read-only, Action=kill (with ConversationIds) / kill_all to terminate subagents; verify and register new actions first."
                ),
            }
        return {"decision": "allow"}
    if tname in ("Bash", "Write", "Edit") and ti.get(UNKNOWN_ARGS):
        return {"decision": "deny", "reason": unknown_args_message(payload)}
    if tname == "Bash":
        cmd = str(ti.get("command") or "")
        if ti.get("cwd"):                       # run_command carries its own working dir: resolve relative write targets against it, ⛔ not the workspace root
            base = str(data.get("cwd") or "")
            data = dict(data, cwd=os.path.normpath(os.path.join(base, ti["cwd"])) if base else ti["cwd"])
        why = H.bash_violation(cmd, data.get("cwd"), data)
        if why:
            return {"decision": "deny", "reason": f"⛔ Gideon hook blocked: {why}. When a hook errors, fix the error itself; if you truly cannot, stop and report to the owner."}
        rc, msg = H.bash_pre_write(session, cmd, data.get("cwd"), data=data)
        if rc:
            return {"decision": "deny", "reason": msg}
        if data.get("_agy_headless") and ti.get("IsDaemon") and not BG.is_waived(env.get(BG.WAIVER_ENV)):
            return {
                "decision": "deny",
                "reason": (
                    "⛔ Gideon background-work gate: headless agy sessions may not use `run_command(IsDaemon=true)` (the process exits when the turn ends, leaving an unattended orphan).\n"
                    f"Correct path: drop IsDaemon and run it synchronously in the foreground, or manage its lifecycle explicitly before wrapping up; if a launcher really needs it → set {BG.WAIVER_ENV}=1."
                ),
            }
        return {"decision": "allow"}
    if tname in ("Write", "Edit"):
        target = _abs_target(data, ti)
        ti = dict(ti, file_path=target)
        rc, msg = H.coord_gate(data, [target], edit=ti)
        if not rc:
            rc, msg = H.pre_write(session, [target])
        if rc:
            return {"decision": "deny", "reason": msg}
        return {"decision": "allow"}
    return {"decision": "allow"}


def handle_post(
    payload: Mapping[str, Any],
    *,
    proc: AgyProc | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    data = normalize(payload, hook_event="PostToolUse", proc=proc, env=env)
    session = str(data.get("session_id") or "")
    tname = str(data.get("tool_name") or "")
    ti = data.get("tool_input") or {}
    if tname == "Read":
        from . import rules as RL
        rel = H._repo_rel(_abs_target(data, ti))
        if rel and not ti.get("offset") and not ti.get("limit"):
            RL.Receipts(C.REPO_ROOT, session).mark(rel)
        return {}
    if tname in ("Write", "Edit"):
        path = _abs_target(data, ti)
        H._mark_edited_card(session, path)
        cfg = str(C.REPO_ROOT / "config")
        if path.startswith(cfg) and path.endswith(".toml"):
            try:
                gen.generate()
            except C.ConfigError:
                pass
        return {}
    return {}


def handle_stop(
    payload: Mapping[str, Any],
    *,
    proc: AgyProc | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    env = os.environ if env is None else env
    data = normalize(payload, hook_event="Stop", proc=proc, env=env)
    if data.get("_agy_headless") and data.get("_agy_fully_idle") is False and not BG.is_waived(env.get(BG.WAIVER_ENV)):
        return {
            "decision": "continue",
            "reason": (
                "⛔ Gideon background-work gate: headless agy session still has background tasks or subagents running (`fullyIdle: false`); it cannot end like this.\n"
                "Correct path: wait for all background tasks and subagents to finish (`manage_task` / `manage_subagents`) before wrapping up."
            ),
        }
    from . import egogate as EG
    e = EG.decide_stop(data, claims_of=agy_session_claims)
    if e.block:
        return {"decision": "continue", "reason": e.message}
    return {}
