# -*- coding: utf-8 -*-
"""Hard gate: every use of an LLM / agent must go through src/gideon/agents/runner.py (order Qwen -> codex_auto -> Claude).

Scans three kinds of bypasses:
1. Python spawning claude / codex / codex_auto / agy as an executable (AST-based; mentions in comments and strings don't count);
2. shell scripts calling claude / codex / codex_auto directly;
3. direct model HTTP APIs (api.anthropic.com, api.openai.com, /chat/completions).
Exceptions only via ALLOW: file -> (reason, backlog id). New code using a model -> `from gideon.agents.runner import AgentTask, run_agent`.

A second check (design decision: Gideon's features must not depend on a sibling harness's tooling): runtime code
referencing that harness's account tools (`codex_auto` / `account-failover` / `account-token` / `claude-token-pull`), the
`.oauth-token` it pulls, or its repo path (`dev_harness`) -> red. Comments, docstrings, .md and test files don't count; exceptions only via ALLOW_DEV_HARNESS.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGENT_EXES = {"claude", "codex", "codex_auto", "claude_alex", "agy"}     # agy: runner's read-only consult backend
NAME_HINT = re.compile(r"claude|codex|(?<![a-z])agy", re.I)
SPAWN_FUNCS = {"run", "Popen", "check_output", "check_call", "call", "run_"}
#: inference APIs (management APIs such as quota / OAuth don't count as using a model)
HTTP_RE = re.compile(r"/v1/messages|/chat/completions|/v1/responses")
SHELL_RE = re.compile(r"^\s*(?:exec\s+)?(?:\"?\$\{?(?:CLAUDE_BIN|CODEX\w*)\}?\"?|claude|codex_auto|codex)\s", re.M)

ALLOW = {
    "src/gideon/agents/runner.py": ("the single entry point itself", ""),
    "src/gideon/gateway/llm.py": ("Qwen's OpenAI-compatible client, used only by runner / the gateway", ""),
    "src/gideon/gateway/plainclient.py": ("client for any OpenAI-compatible model server, used only by the gateway's LLM client", ""),
    "src/gideon/dev/relay.py": ("resumes **dev sessions** with `claude --resume` after rate limits; not using a model for a task", ""),
    "src/gideon/dev/dispatch.py": ("starts `claude -p --agent gideon-dev` **dev sessions** at the repo root (must load the expert definition and rules write gate hooks), "
                                   "not using a model for a task; same as relay", "bl-edd849bc"),
    "src/gideon/dev/ask.py": ("starts `claude -p --agent <expert>` **expert sessions** at the repo root (must load the expert definition and rules write gate hooks), "
                              "not using a model for a task; same as dispatch / relay", "bl-8d7bf516"),
    "src/gideon/dev/codexdev.py": ("codex engine of dispatch / relay: starts `codex exec` **dev sessions** in a worktree (through all gates in .codex/hooks.json"
                                   "), not using a model for a task; accounts / cooldowns reuse runner tier 2's source of truth; same as dispatch / relay", "bl-6806f897"),
    "src/gideon/dev/agydev.py": ("agy engine of dispatch / relay / ask: starts `agy --agent <expert> -p` **dev / expert sessions** (through all gates in .agents/hooks.json"
                                 "), not using a model for a task; slots come from the account pool's agy slots (same as runner's agy tier); same as codexdev", "bl-e7e4d67e"),
    "src/gideon/agents/agy.py": ("runner's agy tier (read-only consult backend), part of runner itself", "bl-800ee4de"),
    "src/gideon/agents/claude.py": ("runner's Claude tier, part of runner itself", ""),
    "src/gideon/agents/codex.py": ("runner's Codex tier, part of runner itself", ""),
    "src/gideon/agents/openai_api.py": ("runner's openai_api tier (calls the Responses API directly on gifted credit), part of runner itself", "bl-70623a93"),
    "src/gideon/connectors/feishu.py": ("Feishu IM API paths collide with the model API regex; not a model call; model turns go through gateway.agent", "bl-e8ec9010"),
    "services/feishu_bot/test_bot.py": ("tests asserting Feishu IM API paths; not a model call", "bl-e8ec9010"),
}


def _exe_of(call: ast.Call) -> str | None:
    if not call.args:
        return None
    first = call.args[0]
    if isinstance(first, (ast.List, ast.Tuple)) and first.elts:
        first = first.elts[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        name = Path(first.value.split()[0]).name if first.value.strip() else ""
        return name if name in AGENT_EXES else None
    if isinstance(first, ast.Name) and NAME_HINT.search(first.id):
        return first.id
    if isinstance(first, ast.Attribute) and NAME_HINT.search(first.attr):
        return first.attr
    return None


def _is_agent_ref(node) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.strip():
        return Path(node.value.split()[0]).name in AGENT_EXES
    if isinstance(node, ast.Name):
        return bool(NAME_HINT.search(node.id))
    if isinstance(node, ast.Attribute):
        return bool(NAME_HINT.search(node.attr))
    return False


def python_spawns(path: Path) -> list[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return []
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            fname = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
            if fname in SPAWN_FUNCS:
                exe = _exe_of(node)
                if exe:
                    hits.append(f"line {node.lineno}: spawns {exe}")
            # looking an agent executable up by name: which("agy", …) / shutil.which("claude")
            if fname == "which" and node.args and isinstance(node.args[0], ast.Constant) \
                    and isinstance(node.args[0].value, str) and node.args[0].value in AGENT_EXES:
                hits.append(f"line {node.lineno}: looks up agent executable {node.args[0].value}")
        # building argv first and handing it to another function: [claude_bin, "-p", …] / ["codex_auto", …]
        if isinstance(node, ast.List) and len(node.elts) >= 2 and _is_agent_ref(node.elts[0]):
            hits.append(f"line {node.lineno}: builds an agent command line")
        # executable path as a constant: CLAUDE = "/…/claude"
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str) \
                and "/" in node.value.value and Path(node.value.value).name in AGENT_EXES:
            hits.append(f"line {node.lineno}: hard-codes an agent path")
    return sorted(set(hits))


#: the sibling harness's account tools / the token file it pulls / its repo path (appearing in runtime code = a runtime dependency on that harness)
DEV_HARNESS_RE = re.compile(r"codex_auto|CODEX_AUTO|account[-_]failover|ACCOUNT_FAILOVER|account-token|claude-token-pull"
                       r"|\.oauth-token|\bdev_harness\b")
ALLOW_DEV_HARNESS: dict[str, tuple[str, str]] = {
    # probes of the dev-harness cut-over: they must know the dev-harness directory name to judge "gone = stop following"; nothing inside is read, written or run
    "src/gideon/devharnesscut.py": ("only uses the directory name to judge whether a path lies inside dev-harness (swscan handoff entry / drills)", "bl-7634eed1"),
    # orphan judgement in the global Claude checks: keeps the original directory-name exemption, compares path segments only, never reads or calls dev-harness
    "src/gideon/node/claude_checks/lib/orphanjob.py": ("only uses the directory name to mark the team-repo exemption; remove after retirement", "bl-eada8ae4"),
}


def _docstring_nodes(tree) -> set[int]:
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                out.add(id(first.value))
    return out


def dev_harness_refs(path: Path) -> list[str]:
    """References to the sibling harness's account tools / paths in runtime code. Python: names, attributes, non-docstring strings in the AST; others: non-comment lines."""
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []
    hits = []
    if path.suffix == ".py":
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return []
        docs = _docstring_nodes(tree)
        for node in ast.walk(tree):
            s = ""
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
                s = node.value
            elif isinstance(node, ast.Name):
                s = node.id
            elif isinstance(node, ast.Attribute):
                s = node.attr
            m = DEV_HARNESS_RE.search(s) if s else None
            if m:
                hits.append(f"line {getattr(node, 'lineno', '?')}: references {m.group(0)}")
        return sorted(set(hits))
    for i, line in enumerate(text.splitlines(), 1):
        st = line.strip()
        if st.startswith(("#", "//")) and not st.startswith("#!"):
            continue
        m = DEV_HARNESS_RE.search(line)
        if m:
            hits.append(f"line {i}: references {m.group(0)}")
    return hits


def _runtime_files():
    for d in ("src", "services", "bin", "githooks"):
        for p in (ROOT / d).rglob("*"):
            rel = str(p.relative_to(ROOT))
            if not p.is_file() or "__pycache__" in rel or p.suffix in (".png", ".json", ".md", ".pyc", ".jpg"):
                continue
            if "/tests/" in rel or p.name.startswith("test_") or p.name == "conftest.py":
                continue
            yield rel, p


def dev_harness_violations() -> dict[str, list[str]]:
    return {rel: h for rel, p in _runtime_files() if (h := dev_harness_refs(p))}


def violations() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    files = [p for d in ("src", "services", "bin", "githooks") for p in (ROOT / d).rglob("*") if p.is_file()]
    for p in files:
        rel = str(p.relative_to(ROOT))
        if "__pycache__" in rel or p.suffix in (".png", ".json", ".md", ".pyc"):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        hits = python_spawns(p) if p.suffix == ".py" else []
        if p.suffix == ".sh" or text.startswith("#!/bin/bash") or text.startswith("#!/usr/bin/env bash"):
            hits += [f"shell calls directly: {m.group(0).strip()}" for m in SHELL_RE.finditer(text)]
        if HTTP_RE.search(text):
            hits.append("connects to a model HTTP API directly")
        if hits:
            out[rel] = hits
    return out


def test_agent_use_goes_through_runner():
    # Red when: new code bypasses runner and spawns claude / codex directly (account switching, ordering and auth sources would each be duplicated)
    bad = {f: h for f, h in violations().items() if f not in ALLOW}
    assert not bad, "these places bypass the unified agent call (use gideon.agents.runner.run_agent, or add to ALLOW with a backlog id):\n" + \
        "\n".join(f"  {f}: {h}" for f, h in bad.items())


def backlog_known(item_id: str) -> bool:
    """The backlog id looks valid; if this machine has a backlog cache (planning/backlog/, gitignored) it must be in it too. The
    source of truth is the NAS DB, which tests must not connect to — clones like server that never ran backlog commands have no cache (this used to go red there and block pushes)."""
    from gideon.dev.backlogdb import ID_RE
    cache = ROOT / "planning" / "backlog"
    return bool(ID_RE.match(item_id)) and (not any(cache.glob("bl-*.toml")) or (cache / f"{item_id}.toml").exists())


def test_allowlist_entries_are_real_and_justified():
    found = violations()
    for f, (why, backlog) in ALLOW.items():
        assert (ROOT / f).exists(), f"{f} in ALLOW no longer exists; delete the entry"
        assert why
        if backlog:
            assert backlog_known(backlog), f"backlog item {backlog} of {f} doesn't exist"
    stale = [f for f in ALLOW if f not in found and f not in ("src/gideon/agents/runner.py", "src/gideon/gateway/llm.py")]
    assert not stale, f"these exceptions no longer bypass runner; remove them from ALLOW: {stale}"


def test_runtime_code_does_not_use_dev_harness_account_tools():
    # Red when: runtime code calls codex_auto / account-failover again, or reads the .oauth-token / repo path of the sibling harness
    # (design decision: Gideon does its own account layer, see docs/design/agents.md)
    bad = {f: h for f, h in dev_harness_violations().items() if f not in ALLOW_DEV_HARNESS}
    assert not bad, "this runtime code depends on the sibling harness's account tools (use gideon.agents.runner, or add to ALLOW_DEV_HARNESS with a backlog id):\n" + \
        "\n".join(f"  {f}: {h}" for f, h in bad.items())


def test_dev_harness_allowlist_is_real_and_justified():
    found = dev_harness_violations()
    for f, (why, backlog) in ALLOW_DEV_HARNESS.items():
        assert why and backlog and backlog_known(backlog)
        assert f in found, f"{f} no longer depends on the sibling harness; remove it from ALLOW_DEV_HARNESS"


def test_dev_harness_detector_catches_samples(tmp_path):
    p = tmp_path / "x.py"
    p.write_text('"""mentioning codex_auto in a docstring does not count."""\nimport shutil\n# account-failover in a comment does not count\n'
                 'exe = shutil.which("codex_auto")\nP = "/home/k/dev_harness/bin/x"\n'
                 'tok = (home / ".claude_all" / ".oauth-token")\nACCOUNT_FAILOVER_BIN = 1\n')
    assert {h.split(":")[0] for h in dev_harness_refs(p)} == {"line 4", "line 5", "line 6", "line 7"}
    q = tmp_path / "y.sh"
    q.write_text("#!/bin/bash\n# codex_auto in a comment does not count\n~/dev_harness/bin/account-failover switch\n")
    assert [h.split(":")[0] for h in dev_harness_refs(q)] == ["line 3"]


def test_detector_catches_samples(tmp_path):
    p = tmp_path / "x.py"
    p.write_text('import subprocess, shutil\nsubprocess.run(["claude", "-p", "hi"])\n'
                 'CLAUDE = shutil.which("claude")\nsubprocess.run([CLAUDE, "-p", "x"])\n'
                 '# subprocess.run(["claude"]) in a comment does not count\nname = "claude"\n')
    lines = {h.split(":")[0] for h in python_spawns(p)}
    assert lines == {"line 2", "line 3", "line 4"}                  # comment (line 5) and plain string (line 6) don't count; line 3 looks claude up by name
    q = tmp_path / "y.py"
    q.write_text('X = "/Users/rusty/.local/bin/claude_alex"\ncmd = [self.claude_bin, "-p", "x"]\n')
    assert {h.split(":")[0] for h in python_spawns(q)} == {"line 1", "line 2"}
    # agy bypass guard: looking agy up by name then spawning it under a variable name that does not look like an agent; [agy_bin, …] counts too
    a = tmp_path / "a.py"
    a.write_text('import shutil, subprocess\nexe = shutil.which("agy")\nsubprocess.run([exe, "-p", "x"])\n'
                 'argv = [self.agy_bin, "--agent", "gideon-dev", "-p", "x"]\nsubprocess.run(["agy", "-p", "x"])\n'
                 'which("claude", "CLAUDE_BIN")\nwhich("python3", "PY")\n')
    assert {h.split(":")[0] for h in python_spawns(a)} == {"line 2", "line 4", "line 5", "line 6"}
    assert SHELL_RE.search('#!/bin/bash\n"$CLAUDE_BIN" -p hi\n') and SHELL_RE.search("codex_auto --cwd x\n")
    assert not SHELL_RE.search("echo claude config\n")


@pytest.mark.rule_fixture("safety.agent-via-runner")
def test_gate_catches_direct_agent_spawns(tmp_path):
    # Deliberate violation: a call site spawning claude -p / codex exec itself, building argv and handing it off, or hard-coding
    # the executable path -> the gate must go red; the normal runner path doesn't count
    bad = tmp_path / "bad.py"
    bad.write_text('import subprocess\nsubprocess.run(["claude", "-p", "summarize"])\nargv = [codex_bin, "exec", "x"]\n'
                   'CLAUDE = "/usr/local/bin/claude"\n', encoding="utf-8")
    hits = python_spawns(bad)
    assert any("claude" in h for h in hits) and any("builds an agent command line" in h for h in hits) and any("hard-codes an agent path" in h for h in hits)
    good = tmp_path / "good.py"
    good.write_text("from gideon.agents.runner import AgentTask, run_agent\nrun_agent(AgentTask(name='t', prompt='p'))\n", encoding="utf-8")
    assert python_spawns(good) == []
    # agy is a model CLI too: a call site spawning `agy -p` / building [agy_bin, …] itself is red as well (only runner's consult chain is allowed)
    agy = tmp_path / "agy_direct.py"
    agy.write_text('import subprocess\nsubprocess.run(["agy", "-p", "what does this word mean"])\ncmd = [agy_bin, "-p", "x"]\n', encoding="utf-8")
    assert {h.split(":")[0] for h in python_spawns(agy)} == {"line 2", "line 3"}
    assert not python_spawns(tmp_path / "good.py") and not NAME_HINT.search("stagy_x")
